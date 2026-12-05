"""M9 authentication middleware (pure ASGI).

Enforcement is centralized here so a newly added route is protected by default
— there is no per-route opt-in to forget (docs/06 M9: "centralize authentication
enforcement so existing routes … cannot be accidentally exposed"). The
middleware inspects only request headers and cookies, never the body, so it is
transparent to streaming responses (SSE) and to handlers that read the body.

Exempt from Bearer/UI-session authentication:
* ``GET /v1/health`` — the frozen health exception (docs/03 § Public API);
* ``POST /v1/session`` — login, the act of authenticating;
* ``POST /v1/webhook/shortcut`` — the M10 iOS Shortcut webhook, which uses HMAC
  authentication instead (docs/03 § Public API). It is exempt here from the operator
  token / UI session ONLY; the route itself verifies the HMAC signature, timestamp
  window, and nonce. No other ``/v1`` route's authentication is weakened.
* any non-``/v1`` path — the static SPA shell, which exposes no data (all data
  is under ``/v1``).

Everything else requires an operator API token (``Authorization: Bearer``) or a
valid UI session cookie; cookie-authenticated mutations also require a valid
``X-CSRF-Token`` header. Bearer requests are CSRF-exempt (no ambient browser
credential).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import auth
from .db import Database

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _is_protected(path: str) -> bool:
    return path == "/v1" or path.startswith("/v1/")


def _is_exempt(path: str, method: str) -> bool:
    if path == "/v1/health":
        return True
    if path == "/v1/session" and method == "POST":
        return True
    # M10: the iOS Shortcut webhook authenticates by HMAC, not the operator token /
    # UI session (docs/03 § Public API). Exactly this one path+method is exempt here;
    # the route verifies the signature, timestamp, and nonce itself.
    return path == "/v1/webhook/shortcut" and method == "POST"


class AuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        db: Database,
        ui_session_key: str,
        session_ttl_days: int = auth.DEFAULT_SESSION_TTL_DAYS,
    ) -> None:
        self.app = app
        self._db = db
        self._key = ui_session_key
        self._ttl_days = session_ttl_days

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if not _is_protected(path) or _is_exempt(path, method):
            await self.app(scope, receive, send)
            return
        request = Request(scope)  # headers/cookies only; the body is left untouched
        rejection = await self._authenticate(request, method)
        if rejection is not None:
            await rejection(scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def _authenticate(self, request: Request, method: str) -> JSONResponse | None:
        """Return a rejection response, or ``None`` when the request may proceed."""
        header = request.headers.get("authorization")
        if header is not None:
            # An explicit Authorization header must be a valid Bearer token; a
            # malformed or wrong token is 401, never a fall-through to the cookie.
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "bearer" or not token:
                return _error("unauthorized", "malformed Authorization header", 401)
            if not await _run(auth.verify_api_token, self._db, token):
                return _error("unauthorized", "invalid API token", 401)
            return None  # Bearer: authenticated, CSRF-exempt

        raw_cookie = request.cookies.get(auth.SESSION_COOKIE)
        if raw_cookie:
            session_id = await _run(auth.resolve_session, self._db, raw_cookie, self._ttl_days)
            if session_id is None:
                return _error("unauthorized", "invalid or expired session", 401)
            if method in _MUTATING_METHODS:
                presented = request.headers.get(auth.CSRF_HEADER)
                if not auth.verify_csrf(session_id, self._key, presented):
                    return _error("csrf_failed", "missing or invalid CSRF token", 403)
            return None

        return _error("unauthorized", "authentication required", 401)


async def _run(fn: Callable[..., Any], *args: Any) -> Any:
    """Offload a synchronous, possibly CPU-heavy (argon2) DB call off the loop."""
    coro: Awaitable[Any] = asyncio.to_thread(fn, *args)
    return await coro
