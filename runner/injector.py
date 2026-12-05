"""Per-runner credential Injector (M8) — image-local, stdlib + Playwright only.

A separate process in the SAME pod as the executor. It listens on a per-runner UDS
(the Coordinator connects to it) and, on a ``fill`` request, redeems the one-use
grant from the Broker's redemption socket (bind-mounted into THIS container only),
attaches to Chromium over the pod-local CDP port, verifies the live page origin
matches the grant's bound origin, fills the designated element (located by the
executor's ``data-tb-ref``), discards the value, and reports a typed result.

It never controls task state, selects actions, issues grants, invokes models, or
touches the Action Gate — and it never logs the credential value. The executor
container does not get the redemption socket and never sees the value.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import socketserver
import sys
from typing import Any
from urllib.parse import urlsplit

from browser import CDP_PORT  # image-local

import wire  # image-local shared protocol

MAX_FRAME = int(os.environ.get("TASKBWOY_MAX_FRAME_BYTES", str(8 * 1024 * 1024)))
REDEEM_SOCK = os.environ.get("TASKBWOY_REDEEM_SOCK", "/run/taskbwoy-broker/redeem.sock")
INJECTOR_SOCK = os.environ.get("TASKBWOY_INJECTOR_SOCK", "/run/taskbwoy/injector.sock")
SESSION_ID = os.environ.get("TASKBWOY_RUNNER_SESSION_ID", "")
CDP_URL = os.environ.get("TASKBWOY_CDP_URL", f"http://127.0.0.1:{CDP_PORT}")
_DEFAULT_PORTS = {"http": 80, "https": 443}

_FILL_JS = (
    "(el, v) => { el.focus();"
    " if ('value' in el) { el.value = v;"
    "   el.dispatchEvent(new Event('input', {bubbles: true}));"
    "   el.dispatchEvent(new Event('change', {bubbles: true})); }"
    " else { el.textContent = v; } return true; }"
)


def _page_origin(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    origin = f"{scheme}://{host}"
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        origin = f"{origin}:{port}"
    return origin


def _read_exactly(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    left = n
    while left > 0:
        chunk = sock.recv(left)
        if not chunk:
            raise wire.FrameError("closed mid-frame")
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def _recv_frame(sock: socket.socket) -> dict[str, Any]:
    size = int.from_bytes(_read_exactly(sock, 4), "big")
    if size <= 0 or size > MAX_FRAME:
        raise wire.FrameError(f"frame size {size} out of bounds")
    return wire.validate_envelope(json.loads(_read_exactly(sock, size).decode("utf-8")))


def _redeem(grant_id: str) -> dict[str, Any]:
    """Redeem the grant from the Broker (exactly once). Returns {value, origin} or
    {error}. The value is held only in this local variable."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10.0)
        sock.connect(REDEEM_SOCK)
        sock.sendall(wire.encode(wire.message(
            "request", "redeem", {"grant_id": grant_id, "runner_session_id": SESSION_ID})))
        return _recv_frame(sock).get("params", {})


def _do_fill(grant_id: str, element: str) -> dict[str, Any]:
    redeemed = _redeem(grant_id)
    if "error" in redeemed:
        return {"status": "fill_failed", "error_code": str(redeemed["error"])}
    value = redeemed.get("value")
    bound_origin = redeemed.get("origin")
    if not isinstance(value, str) or not isinstance(bound_origin, str):
        return {"status": "fill_failed", "error_code": "invalid_grant_response"}
    from playwright.sync_api import sync_playwright  # lazy: heavy, fill path only
    pw = sync_playwright().start()
    browser = None
    try:
        browser = pw.chromium.connect_over_cdp(CDP_URL)
        page = _active_page(browser)
        if page is None:
            return {"status": "fill_failed", "error_code": "no_page"}
        if _page_origin(page.url) != bound_origin:
            # The page is not where the grant was bound — refuse (never fill elsewhere).
            return {"status": "fill_failed", "error_code": "origin_mismatch"}
        try:
            page.eval_on_selector(f'[data-tb-ref="{_css_escape(element)}"]', _FILL_JS, value)
        except Exception:  # noqa: BLE001 - any locate/fill failure is a typed failure
            return {"status": "fill_failed", "error_code": "element_not_found"}
        return {"status": "filled"}
    finally:
        value = ""  # drop the plaintext from this process promptly (best effort)
        del value
        if browser is not None:
            with contextlib.suppress(Exception):
                browser.close()
        pw.stop()


def _active_page(browser: Any) -> Any:
    for ctx in browser.contexts:
        for page in ctx.pages:
            return page
    return None


def _css_escape(ref: str) -> str:
    return ref.replace("\\", "\\\\").replace('"', '\\"')


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock: socket.socket = self.request
        try:
            req = _recv_frame(sock)
            params = req.get("params", {})
            method = str(req.get("method", ""))
            if method != "fill" or not isinstance(params, dict):
                result = {"status": "fill_failed", "error_code": "bad_request"}
            else:
                grant_id = str(params.get("grant_id", ""))
                element = str(params.get("element", ""))
                if not grant_id or not element:
                    result = {"status": "fill_failed", "error_code": "bad_request"}
                else:
                    result = _do_fill(grant_id, element)
            sock.sendall(wire.encode(wire.message(
                "response", "fill", result, msg_id=str(req.get("id", wire.new_id())))))
        except (wire.FrameError, OSError):
            return


class _Server(socketserver.UnixStreamServer):
    # Single-threaded: fills are serial (one in-flight action per task) and the
    # Playwright sync API is not shared across threads.
    allow_reuse_address = True


def main(argv: list[str] | None = None) -> int:
    if os.path.exists(INJECTOR_SOCK):
        os.unlink(INJECTOR_SOCK)
    os.makedirs(os.path.dirname(INJECTOR_SOCK), exist_ok=True)
    server = _Server(INJECTOR_SOCK, _Handler)
    os.chmod(INJECTOR_SOCK, 0o600)
    sys.stderr.write(f"injector: listening on {INJECTOR_SOCK} cdp={CDP_URL}\n")
    with contextlib.suppress(KeyboardInterrupt):  # pragma: no cover
        server.serve_forever()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
