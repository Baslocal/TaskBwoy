"""M9 Operator Web UI backend routes.

Login/logout and session introspection (``/v1/session``), operational lockdown
(``/v1/system/lockdown`` and ``/unlock``), authenticated SSE change
notifications (``/v1/events``), and the audit NDJSON export
(``/v1/audit/export``). These are registered alongside the M2+ API; the auth
middleware (``app.authmw``) has already authenticated every request here except
the login POST, which is exempt because it is the act of authenticating.

The SSE stream emits only change *hints* keyed by the monotonic
``audit_events.id`` cursor; the client refetches authoritative state. It is not a
second event store and never holds the database writer lock for the life of the
connection.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from . import audit, auth, lockdown
from .db import Database
from .errors import Unauthorized
from .health import AppState
from .logging import log

_SSE_POLL_SEC = 1.0
_SSE_BATCH = 200
_EXPORT_PAGE = 500


class _LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str


class _LockdownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None


class _UnlockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str


def _operator_display(db: Database) -> str | None:
    row = db.query_one("SELECT display_name FROM operators WHERE id = 1")
    return str(row["display_name"]) if row is not None else None


async def engage_lockdown(state: AppState, *, reason: str | None) -> tuple[bool, bool]:
    """Engage operational lockdown and stop running work (the M9 mechanism, shared).

    Sets the durable ``system_state`` flag FIRST (so the dispatcher admits nothing
    more), then stops running work by reusing ``RunnerManager.stop_all('lockdown')``:
    every open-runner task is aborted (reason ``lockdown``, cancelling its pending
    approval in the terminal transition); queued tasks have no runner session and stay
    queued. Returns ``(changed, runners_cleanly_stopped)``; unconfirmed pod removal is
    reported honestly, never as success. Used by ``POST /v1/system/lockdown`` (M9) and
    the Telegram ``/lockdown`` confirm (M10) — one engage path, not two."""
    changed = await asyncio.to_thread(
        lockdown.set_lockdown, state.db, locked=True, reason=reason, actor="operator")
    runners_clean = True
    mgr = state.runner_manager
    if mgr is not None:
        try:
            runners_clean = await mgr.stop_all("lockdown")
        except Exception as exc:  # noqa: BLE001 - report, never pretend clean
            runners_clean = False
            log("lockdown_stop_all_error", subsystem="coordinator", level="ERROR",
                msg=f"stop_all during lockdown failed: {exc}", err_type=type(exc).__name__)
    return changed, runners_clean


def _audit_login(db: Database) -> None:
    with db.transaction() as conn:
        audit.append(conn, event_type="operator_authenticated", actor="operator",
                     payload={"channel": "web"})


def register_ui_api(
    app: FastAPI, state: AppState, *, ui_session_key: str, session_ttl_days: int
) -> None:
    db = state.db
    max_age = session_ttl_days * 86400

    # -- sessions ---------------------------------------------------------------

    @app.post("/v1/session")
    async def login(body: _LoginRequest) -> JSONResponse:
        # Exempt from the auth middleware: unauthenticated token submission is how
        # a session is established. An invalid token is a 401 and sets no cookie.
        if not await asyncio.to_thread(auth.verify_api_token, db, body.token):
            raise Unauthorized("invalid API token")
        session = await asyncio.to_thread(
            auth.create_session, db, ui_session_key=ui_session_key, ttl_days=session_ttl_days)
        await asyncio.to_thread(_audit_login, db)
        display = await asyncio.to_thread(_operator_display, db)
        resp = JSONResponse(content={
            "csrf_token": session.csrf, "expires_at": session.expires_at,
            "display_name": display})
        # HttpOnly (no script access), Secure (HTTPS only, via Caddy), SameSite=Strict
        # (not sent on cross-site requests). The value is the opaque session token.
        resp.set_cookie(
            auth.SESSION_COOKIE, session.raw_token, max_age=max_age, httponly=True,
            secure=True, samesite="strict", path="/")
        return resp

    @app.get("/v1/session")
    async def whoami(request: Request) -> JSONResponse:
        # The middleware already authenticated this request. Hand the SPA its
        # display name and (for a cookie session) the CSRF token it must echo on
        # mutations — this is how the SPA re-bootstraps CSRF after a reload.
        display = await asyncio.to_thread(_operator_display, db)
        payload: dict[str, Any] = {"authenticated": True, "display_name": display}
        raw = request.cookies.get(auth.SESSION_COOKIE)
        if raw:
            sid = await asyncio.to_thread(auth.resolve_session, db, raw, session_ttl_days)
            if sid is not None:
                payload["csrf_token"] = auth.csrf_token(sid, ui_session_key)
        return JSONResponse(content=payload)

    @app.delete("/v1/session")
    async def logout(request: Request) -> JSONResponse:
        raw = request.cookies.get(auth.SESSION_COOKIE)
        if raw:
            await asyncio.to_thread(auth.revoke_session, db, raw)
        resp = JSONResponse(content={"logged_out": True})
        resp.delete_cookie(auth.SESSION_COOKIE, path="/")
        return resp

    # -- lockdown ---------------------------------------------------------------

    @app.post("/v1/system/lockdown")
    async def enter_lockdown(body: _LockdownRequest | None = None) -> JSONResponse:
        reason = body.reason if body is not None else None
        changed, runners_clean = await engage_lockdown(state, reason=reason)
        return JSONResponse(content={
            "lockdown": True, "changed": changed, "runners_cleanly_stopped": runners_clean})

    @app.post("/v1/system/unlock")
    async def exit_lockdown(body: _UnlockRequest) -> JSONResponse:
        # Unlock requires token re-entry even with a valid session/cookie
        # (docs/03 § Public API). Re-verify the raw operator token from the body.
        if not await asyncio.to_thread(auth.verify_api_token, db, body.token):
            raise Unauthorized("operator token re-verification failed")
        changed = await asyncio.to_thread(
            lockdown.set_lockdown, db, locked=False, reason=None, actor="operator")
        return JSONResponse(content={"lockdown": False, "changed": changed})

    # -- SSE change notifications ----------------------------------------------

    @app.get("/v1/events")
    async def events(request: Request) -> StreamingResponse:
        # Cursor = the monotonic audit_events.id. EventSync reconnect resumes from
        # Last-Event-ID; an explicit ?cursor= overrides; default is the current
        # head so only subsequent changes stream. We emit change *hints* only and
        # the client refetches the authoritative state it cares about.
        start = _resolve_cursor(db, request)

        async def gen() -> AsyncIterator[bytes]:
            cursor = start
            yield b": connected\n\n"
            idle = 0
            while True:
                if await request.is_disconnected():
                    break
                rows = await asyncio.to_thread(_events_since, db, cursor)
                if rows:
                    idle = 0
                    for row in rows:
                        cursor = int(row["id"])
                        yield _sse_hint(cursor, row["event_type"], row["task_id"])
                else:
                    idle += 1
                    if idle >= 15:  # periodic keepalive comment (~15s)
                        idle = 0
                        yield b": ping\n\n"
                await asyncio.sleep(_SSE_POLL_SEC)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    # -- audit NDJSON export ----------------------------------------------------

    @app.get("/v1/audit/export")
    async def audit_export(
        task_id: str | None = None, since: str | None = None
    ) -> StreamingResponse:
        async def gen() -> AsyncIterator[bytes]:
            after = 0
            while True:
                rows = await asyncio.to_thread(_export_page, db, task_id, since, after)
                if not rows:
                    break
                for row in rows:
                    after = int(row["id"])
                    rec = {
                        "id": row["id"], "created_at": row["created_at"],
                        "task_id": row["task_id"], "event_type": row["event_type"],
                        "actor": row["actor"], "payload": json.loads(row["payload_json"]),
                        "prev_hash": row["prev_hash"], "hash": row["hash"]}
                    yield (json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n").encode()
                if len(rows) < _EXPORT_PAGE:
                    break

        return StreamingResponse(gen(), media_type="application/x-ndjson", headers={
            "Content-Disposition": "attachment; filename=taskbwoy-audit.ndjson"})


def _sse_hint(event_id: int, event_type: str, task_id: str | None) -> bytes:
    """Format one SSE change hint. The client refetches authoritative state; the
    hint carries only the cursor id and what changed, never state itself."""
    hint = {"id": event_id, "event_type": event_type, "task_id": task_id}
    return (f"id: {event_id}\nevent: change\n"
            f"data: {json.dumps(hint, separators=(',', ':'))}\n\n").encode()


def _resolve_cursor(db: Database, request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get("cursor")
    if raw is not None:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    row = db.query_one("SELECT last_event_id FROM audit_chain_head WHERE id = 1")
    return int(row["last_event_id"]) if row is not None else 0


def _events_since(db: Database, cursor: int) -> list[Any]:
    return db.query_all(
        "SELECT id, event_type, task_id FROM audit_events WHERE id > ? ORDER BY id LIMIT ?",
        (cursor, _SSE_BATCH))


def _export_page(db: Database, task_id: str | None, since: str | None, after: int) -> list[Any]:
    clauses = ["id > ?"]
    params: list[Any] = [after]
    if task_id is not None:
        clauses.append("task_id = ?")
        params.append(task_id)
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(since)
    params.append(_EXPORT_PAGE)
    return db.query_all(
        "SELECT id, created_at, task_id, event_type, actor, payload_json, prev_hash, hash "
        f"FROM audit_events WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?", params)
