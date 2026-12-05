"""The ``taskbwoy-broker`` process: two UDS sockets over the encrypted store + grants.

- **Control socket** (Coordinator → Broker): ``store``, ``delete``, ``issue_grant``,
  ``revoke_grants``, ``health``. It can create credentials and issue/revoke grants
  but can NEVER read a value back.
- **Redemption socket** (Injector → Broker): ``redeem`` only, exactly once per grant.

Each socket rejects methods that belong to the other, so the Coordinator cannot
redeem and the Injector cannot store/issue. The Broker never controls a browser,
sees a page, or makes a task decision. Values appear only in the store and in a
redemption response; they are never logged (only metadata is).
"""

from __future__ import annotations

import logging
import os
import socket
import socketserver
import sys
import threading
from datetime import UTC, datetime
from typing import Any

import wire

from . import __version__
from .grants import DEFAULT_TTL_SEC, GrantTable
from .protocol import (
    MAX_VALUE_LEN,
    ProtocolError,
    recv_frame,
    req_int,
    req_str,
    response,
    send_frame,
)
from .store import CredentialStore, StoreError, load_key_from_bytes
from .totp import TOTPError, totp_code

_KINDS = frozenset({"username", "password", "totp", "secret_text"})
_CONTROL_METHODS = frozenset({"store", "delete", "issue_grant", "revoke_grants", "health"})
_REDEEM_METHODS = frozenset({"redeem"})

log = logging.getLogger("taskbwoy-broker")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


class BrokerCore:
    """The Broker's logic: validates and dispatches a request to the store/grants.
    Never logs or returns a value except the one redemption response."""

    def __init__(self, store: CredentialStore, grants: GrantTable) -> None:
        self._store = store
        self._grants = grants

    def handle(self, method: str, params: dict[str, Any], *, redemption: bool) -> dict[str, Any]:
        allowed = _REDEEM_METHODS if redemption else _CONTROL_METHODS
        if method not in allowed:
            # Socket-boundary enforcement: the wrong interface for this method.
            return {"error": "method_not_permitted"}
        handler = getattr(self, f"_m_{method}")
        return handler(params)  # type: ignore[no-any-return]

    # -- control -------------------------------------------------------------

    def _m_store(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = req_str(params, "kind", max_len=32)
        if kind not in _KINDS:
            raise ProtocolError(f"invalid kind: {kind!r}")
        value = req_str(params, "value", max_len=MAX_VALUE_LEN)
        if kind == "totp":
            totp_code(value)  # validate the seed decodes; raises TOTPError otherwise
        broker_key = wire.new_id()
        self._store.store(broker_key, kind, value)
        log.info("credential_stored broker_key=%s kind=%s", broker_key, kind)  # no value
        return {"broker_key": broker_key}

    def _m_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        broker_key = req_str(params, "broker_key")
        ok = self._store.delete(broker_key)
        log.info("credential_deleted broker_key=%s ok=%s", broker_key, ok)
        return {"ok": ok}

    def _m_issue_grant(self, params: dict[str, Any]) -> dict[str, Any]:
        broker_key = req_str(params, "broker_key")
        task_id = req_str(params, "task_id")
        runner_session_id = req_str(params, "runner_session_id")
        origin = req_str(params, "origin")
        ttl_sec = (req_int(params, "ttl_sec", lo=1, hi=300)
                   if "ttl_sec" in params else DEFAULT_TTL_SEC)
        if self._store.get(broker_key) is None:
            return {"error": "unknown_credential"}
        grant_id, expires_at = self._grants.issue(
            broker_key=broker_key, task_id=task_id, runner_session_id=runner_session_id,
            origin=origin, ttl_sec=ttl_sec)
        log.info("grant_issued grant_id=%s broker_key=%s session=%s origin=%s",
                 grant_id, broker_key, runner_session_id, origin)
        return {"grant_id": grant_id, "expires_at": _iso(expires_at)}

    def _m_revoke_grants(self, params: dict[str, Any]) -> dict[str, Any]:
        runner_session_id = req_str(params, "runner_session_id")
        n = self._grants.revoke_by_session(runner_session_id)
        log.info("grants_revoked session=%s n=%d", runner_session_id, n)
        return {"revoked": n}

    def _m_health(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "store_open": self._store.is_open}

    # -- redemption ----------------------------------------------------------

    def _m_redeem(self, params: dict[str, Any]) -> dict[str, Any]:
        grant_id = req_str(params, "grant_id")
        runner_session_id = req_str(params, "runner_session_id")
        result = self._grants.redeem(grant_id=grant_id, runner_session_id=runner_session_id)
        if result.error is not None:
            log.info("grant_redeem grant_id=%s outcome=refused error=%s", grant_id, result.error)
            return {"error": result.error}
        log.info("grant_redeem grant_id=%s outcome=ok", grant_id)  # never the value
        return {"value": result.value, "origin": result.origin}


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        core: BrokerCore = self.server.core  # type: ignore[attr-defined]
        redemption: bool = self.server.redemption  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        try:
            req = recv_frame(sock)
            method = str(req.get("method", ""))
            params = req.get("params", {})
            if not isinstance(params, dict):
                raise ProtocolError("params must be an object")
            try:
                result = core.handle(method, params, redemption=redemption)
            except (ProtocolError, TOTPError) as exc:
                result = {"error": "bad_request", "detail": type(exc).__name__}
            except StoreError as exc:
                result = {"error": "store_error", "detail": type(exc).__name__}
            send_frame(sock, response(str(req.get("id", wire.new_id())), method, result))
        except (ProtocolError, OSError):
            # Malformed/aborted connection: drop it. Nothing partial is acted on.
            return


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, path: str, core: BrokerCore, *, redemption: bool, gid: int | None) -> None:
        if os.path.exists(path):
            os.unlink(path)
        super().__init__(path, _Handler)
        self.core = core
        self.redemption = redemption
        os.chmod(path, 0o660)
        if gid is not None:
            try:
                os.chown(path, -1, gid)  # group access for the Coordinator/Injector (taskbwoy)
            except OSError as exc:
                log.warning("could not set socket group on %s: %s", path, exc)


def _load_key() -> bytes:
    """Load the store unlock key from a systemd credential (fail closed)."""
    explicit = os.environ.get("BROKER_STORE_KEY_FILE")
    if explicit:
        return load_key_from_bytes(open(explicit, "rb").read())
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = os.path.join(cred_dir, "broker_store_key")
        if os.path.exists(path):
            return load_key_from_bytes(open(path, "rb").read())
    raise StoreError("broker store unlock key not provided (no CREDENTIALS_DIRECTORY/"
                     "broker_store_key and no BROKER_STORE_KEY_FILE)")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}')
    store_path = os.environ.get("BROKER_STORE_PATH", "/opt/taskbwoy-broker/store.sb")
    runtime = os.environ.get("RUNTIME_DIRECTORY", "/run/taskbwoy-broker")
    control_sock = os.environ.get("BROKER_CONTROL_SOCK", os.path.join(runtime, "control.sock"))
    redeem_sock = os.environ.get("BROKER_REDEEM_SOCK", os.path.join(runtime, "redeem.sock"))
    gid_env = os.environ.get("BROKER_SOCK_GID")
    gid = int(gid_env) if gid_env and gid_env.isdigit() else None
    # Redeem socket group: a dedicated group the Broker is a member of (via the unit's
    # SupplementaryGroups) whose gid equals the host subgid the injector is mapped into
    # by `--group-add` (165536 + injector_redeem_group_add). The Coordinator is NOT in
    # it, so only the injector can connect. Unset => leave the socket in the Broker's
    # own private group (fail closed: neither Coordinator nor injector can redeem).
    redeem_gid_env = os.environ.get("BROKER_REDEEM_SOCK_GID")
    redeem_gid = int(redeem_gid_env) if redeem_gid_env and redeem_gid_env.isdigit() else None

    try:
        key = _load_key()
        store = CredentialStore(store_path, key)
        store.open()
    except StoreError as exc:
        log.error("broker startup failed (store will not open): %s", exc)
        return 1  # Coordinator will see the Broker as down -> credentials degraded

    grants = GrantTable(store)
    core = BrokerCore(store, grants)
    log.info("broker starting v=%s store=%s control=%s redeem=%s",
             __version__, store_path, control_sock, redeem_sock)
    # Control socket: group BROKER_SOCK_GID (the runner user's group) so the Coordinator
    # can reach the control interface. Redeem socket: group BROKER_REDEEM_SOCK_GID (the
    # injector-only group), so the Coordinator's identity cannot connect and only the
    # injector (run with the matching --group-add) can. If unset it stays in the Broker's
    # own group — fail closed (the injector cannot redeem), never a widening of access.
    control = _Server(control_sock, core, redemption=False, gid=gid)
    redeem = _Server(redeem_sock, core, redemption=True, gid=redeem_gid)
    t = threading.Thread(target=redeem.serve_forever, daemon=True)
    t.start()
    try:
        control.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        control.shutdown()
        redeem.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
