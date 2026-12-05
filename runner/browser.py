"""Browser executor (M4): Playwright + Chromium, driven over the UDS wire.

Runs inside the rootless runner container as non-root uid 1000. Chromium is
launched with its OWN sandbox EXPLICITLY enabled (``chromium_sandbox=True``);
``--no-sandbox`` / ``--disable-seccomp-filter-sandbox`` are never passed and
there is no unsandboxed fallback — a launch failure stays a runner failure. (The
Podman OUTER seccomp profile is relaxed for this container only, so Chromium's
namespace sandbox can initialize under ``--cap-drop ALL``; see
docs/04 § Browser Executor Runtime.)

The executor performs exactly the typed action it is given and returns a result,
the final URL, and a fresh raw observation. It holds no planning logic, makes no
model calls, and never changes task state. Element refs are snapshot-scoped
opaque handles the executor assigns (``data-tb-ref`` on the live DOM); a stale or
unknown ref fails deterministically. Raw observations are bounded here, before
framing, so a hostile page cannot produce an oversized response; the Coordinator
sanitizes and re-caps again before anything is stored.
"""

from __future__ import annotations

import base64
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Download,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)

EXECUTOR_VERSION = "taskbwoy-executor/1"

# M8: a pod-local CDP port so the per-runner Injector (a separate container in the
# SAME pod) can attach and fill a credential by element ref. It binds to loopback
# inside the pod netns — never host-published (the pod publishes no ports) and never
# exposed outside the pod. The executor keeps driving Chromium over Playwright's own
# connection; the Injector attaches as a second CDP client (see docs/02, docs/04).
CDP_PORT = 9222

# Explicit launch kwargs. chromium_sandbox MUST stay True (directive C); a test
# asserts it. No --no-sandbox / --disable-seccomp-filter-sandbox, ever. The two CDP
# args open the Injector-accessible pod-local transport (M8); Chromium's own sandbox
# is unaffected.
LAUNCH_KWARGS: dict[str, Any] = {
    "headless": True,
    "chromium_sandbox": True,
    "args": [f"--remote-debugging-port={CDP_PORT}", "--remote-debugging-address=127.0.0.1"],
}

# Executor-side (first) caps — applied before framing.
MAX_TEXT = 40_000
MAX_ELEMENTS = 300
MAX_ELEMENT_TEXT = 400
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
# A forwarded download is capped so the base64 body still fits the wire frame.
MAX_DOWNLOAD_FORWARD_BYTES = 4 * 1024 * 1024

_ACTION_TYPES = frozenset({
    "navigate", "click", "type", "select_option", "press_key",
    "scroll", "wait_for", "extract", "download",
})
_ALLOWED_KEYS = frozenset({
    "Enter", "Tab", "Escape", "Backspace", "Delete", "Space",
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
    "Home", "End", "PageUp", "PageDown",
})
_WAIT_CONDITIONS = {
    "load": "load", "domcontentloaded": "domcontentloaded",
    "networkidle": "networkidle", "network_idle": "networkidle",
}

_CAPTURE_JS = """
(caps) => {
  for (const e of document.querySelectorAll('[data-tb-ref]')) e.removeAttribute('data-tb-ref');
  const sel = 'a[href], button, input, select, textarea, [role=button], [role=link],'
            + ' [onclick], [contenteditable=""], [contenteditable=true]';
  const out = []; let truncated = false; let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (out.length >= caps.maxElements) { truncated = true; break; }
    i += 1; const ref = caps.token + 'e' + i; el.setAttribute('data-tb-ref', ref);
    const tag = el.tagName.toLowerCase();
    const type = el.getAttribute('type');
    const isPassword = tag === 'input' && (type || '').toLowerCase() === 'password';
    let text = (el.innerText || el.textContent || '').trim();
    if (!text) text = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
                       || el.getAttribute('name') || '').trim();
    if (text.length > caps.maxElText) text = text.slice(0, caps.maxElText);
    // Credential opacity: never place a live field value in an executor
    // observation message. A credential-filled field (e.g. a username) would
    // otherwise leak its value; password fields were already excluded, and this
    // extends that to every field. The Coordinator consumes no field value.
    const value = null;
    out.push({ ref, tag, type: type || null, text,
      name: el.getAttribute('name'), href: tag === 'a' ? el.getAttribute('href') : null,
      value, is_password: isPassword });
  }
  let body = (document.body ? document.body.innerText : '') || '';
  let tt = false;
  if (body.length > caps.maxText) { body = body.slice(0, caps.maxText); tt = true; }
  return { text: body, text_truncated: tt, elements: out, elements_truncated: truncated };
}
"""


class BrowserGoneError(Exception):
    """The browser/page is no longer usable; the runner must self-terminate."""


class BrowserExecutor:
    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._chromium_version: str = "unknown"
        # Per-capture token: each observation gets a fresh prefix so element refs
        # are snapshot-scoped — a ref from a prior observation does not resolve
        # against the current DOM (the prior map is invalidated). docs/03 § 10.
        self._obs_seq = 0

    @property
    def chromium_version(self) -> str:
        return self._chromium_version

    async def start(self) -> None:
        """Launch Chromium with its sandbox enabled and open one page. Any failure
        raises (the runner then reports fatal) — there is no unsandboxed fallback."""
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(**LAUNCH_KWARGS)
        self._chromium_version = self._browser.version
        self._context = await self._browser.new_context(accept_downloads=True)
        self._page = await self._context.new_page()

    def _require_page(self) -> Page:
        if self._page is None or self._browser is None or not self._browser.is_connected():
            raise BrowserGoneError("browser not available")
        return self._page

    # -- observation ---------------------------------------------------------

    async def observe(self, *, screenshot: bool = True) -> dict[str, Any]:
        return await self._capture(screenshot=screenshot)

    async def _capture(self, *, screenshot: bool) -> dict[str, Any]:
        page = self._require_page()
        self._obs_seq += 1
        try:
            snap = await page.evaluate(
                _CAPTURE_JS,
                {"maxText": MAX_TEXT, "maxElements": MAX_ELEMENTS, "maxElText": MAX_ELEMENT_TEXT,
                 "token": f"o{self._obs_seq}-"},
            )
            title = await page.title()
            url = page.url
        except PlaywrightError as exc:
            if self._browser is None or not self._browser.is_connected():
                raise BrowserGoneError(str(exc)) from exc
            raise
        obs: dict[str, Any] = {
            "url": url, "title": title,
            "text": snap.get("text", ""), "text_truncated": bool(snap.get("text_truncated")),
            "elements": snap.get("elements", []),
            "elements_truncated": bool(snap.get("elements_truncated")),
            "screenshot_b64": None, "screenshot_omitted": False,
        }
        if screenshot:
            try:
                png = await page.screenshot(type="png")
            except PlaywrightError:
                obs["screenshot_omitted"] = True
            else:
                if len(png) > MAX_SCREENSHOT_BYTES:
                    obs["screenshot_omitted"] = True
                else:
                    obs["screenshot_b64"] = base64.b64encode(png).decode("ascii")
        return obs

    # -- execute -------------------------------------------------------------

    async def execute(self, action: dict[str, Any], timeout_sec: float) -> dict[str, Any]:
        """Perform one typed action; return {status, error_code?, final_url,
        observation, result?}. Never raises for an ordinary action failure — only
        a genuine browser loss raises BrowserGoneError."""
        page = self._require_page()
        atype = action.get("type")
        if atype not in _ACTION_TYPES:
            return self._failed(page, "unknown_action", screenshot=True)
        timeout_ms = max(1.0, float(timeout_sec)) * 1000.0
        try:
            return await self._dispatch(page, atype, action, timeout_ms)
        except BrowserGoneError:
            raise
        except PlaywrightError as exc:
            if self._browser is None or not self._browser.is_connected():
                raise BrowserGoneError(str(exc)) from exc
            return self._failed(page, _error_code(exc), screenshot=True)

    async def _dispatch(
        self, page: Page, atype: str, action: dict[str, Any], timeout_ms: float
    ) -> dict[str, Any]:
        if atype == "navigate":
            url = str(action.get("url", ""))
            resp = await page.goto(url, wait_until="load", timeout=timeout_ms)
            result = {"http_status": resp.status if resp else None}
            return await self._ok(page, result=result)
        if atype == "press_key":
            key = str(action.get("key", ""))
            if key not in _ALLOWED_KEYS and len(key) != 1:
                return self._failed(page, "invalid_key", screenshot=True)
            await page.keyboard.press(key)  # Keyboard.press takes no timeout kwarg
            return await self._ok(page)
        if atype == "scroll":
            direction = str(action.get("direction", "down"))
            await self._scroll(page, direction)
            return await self._ok(page)
        if atype == "wait_for":
            condition = str(action.get("condition", "load"))
            state = _WAIT_CONDITIONS.get(condition)
            if state is None:
                return self._failed(page, "invalid_condition", screenshot=True)
            await page.wait_for_load_state(state, timeout=timeout_ms)  # type: ignore[arg-type]
            return await self._ok(page)
        # Element-scoped actions.
        ref = str(action.get("element", ""))
        locator = page.locator(f'[data-tb-ref="{_css_escape(ref)}"]')
        if await locator.count() == 0:
            return self._failed(page, "element_not_found", screenshot=True)
        loc = locator.first
        if atype == "click":
            await loc.click(timeout=timeout_ms)
            return await self._ok(page)
        if atype == "type":
            await loc.fill(str(action.get("text", "")), timeout=timeout_ms)
            if bool(action.get("submit")):
                await loc.press("Enter", timeout=timeout_ms)
            return await self._ok(page)
        if atype == "select_option":
            await loc.select_option(str(action.get("value", "")), timeout=timeout_ms)
            return await self._ok(page)
        if atype == "extract":
            text = (await loc.inner_text(timeout=timeout_ms))[:MAX_ELEMENT_TEXT * 4]
            return await self._ok(page, result={"text": text})
        if atype == "download":
            return await self._download(page, loc, timeout_ms)
        return self._failed(page, "unknown_action", screenshot=True)  # pragma: no cover

    async def _scroll(self, page: Page, direction: str) -> None:
        js = {
            "down": "window.scrollBy(0, window.innerHeight)",
            "up": "window.scrollBy(0, -window.innerHeight)",
            "bottom": "window.scrollTo(0, document.body.scrollHeight)",
            "top": "window.scrollTo(0, 0)",
            "left": "window.scrollBy(-window.innerWidth, 0)",
            "right": "window.scrollBy(window.innerWidth, 0)",
        }.get(direction, "window.scrollBy(0, window.innerHeight)")
        await page.evaluate(js)

    async def _download(self, page: Page, loc: Any, timeout_ms: float) -> dict[str, Any]:
        async with page.expect_download(timeout=timeout_ms) as info:
            await loc.click(timeout=timeout_ms)
        download: Download = await info.value
        path = await download.path()
        if path is None:
            return self._failed(page, "download_failed", screenshot=False)
        # Enforce the size cap from the on-disk size BEFORE reading the file into
        # memory, so an oversize download is deleted without being read/forwarded.
        if path.stat().st_size > MAX_DOWNLOAD_FORWARD_BYTES:
            await download.delete()
            return self._failed(page, "download_too_large", screenshot=False)
        data = path.read_bytes()
        result = {
            "filename": download.suggested_filename,
            "size": len(data),
            "content_b64": base64.b64encode(data).decode("ascii"),
        }
        await download.delete()
        # Omit the screenshot from a download response so the frame stays bounded.
        return await self._ok(page, result=result, screenshot=False)

    async def _ok(
        self, page: Page, *, result: dict[str, Any] | None = None, screenshot: bool = True
    ) -> dict[str, Any]:
        obs = await self._capture(screenshot=screenshot)
        out: dict[str, Any] = {"status": "succeeded", "final_url": page.url, "observation": obs}
        if result is not None:
            out["result"] = result
        return out

    def _failed(self, page: Page, error_code: str, *, screenshot: bool) -> dict[str, Any]:
        # Final URL is always reported, even on failure; observation is best-effort
        # but we avoid awaiting a capture in the error path's caller — capture here.
        return {"status": "failed", "error_code": error_code, "final_url": page.url,
                "observation": None, "_needs_capture": screenshot}

    async def finalize_failure(self, failed: dict[str, Any]) -> dict[str, Any]:
        """Attach a best-effort observation to a failure result (kept out of the
        synchronous _failed so a capture error cannot mask the original failure)."""
        if failed.get("observation") is None and failed.pop("_needs_capture", False):
            try:
                failed["observation"] = await self._capture(screenshot=True)
            except (PlaywrightError, BrowserGoneError):
                failed["observation"] = None
        failed.pop("_needs_capture", None)
        return failed

    # -- shutdown ------------------------------------------------------------

    async def shutdown(self) -> None:
        for closer in (
            lambda: self._page.close() if self._page else None,
            lambda: self._context.close() if self._context else None,
            lambda: self._browser.close() if self._browser else None,
            lambda: self._pw.stop() if self._pw else None,
        ):
            try:
                res = closer()
                if res is not None:
                    await res
            except (PlaywrightError, Exception):  # noqa: BLE001 - best-effort teardown
                pass
        self._page = self._context = self._browser = self._pw = None


def _css_escape(ref: str) -> str:
    # Element refs are executor-assigned (e1, e2, …); defensively strip quotes.
    return ref.replace('"', "").replace("\\", "")


def _error_code(exc: PlaywrightError) -> str:
    msg = str(exc).lower()
    if "timeout" in msg:
        return "timeout"
    if "net::" in msg or "err_" in msg:
        return "navigation_failed"
    return "action_failed"
