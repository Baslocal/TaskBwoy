"""M10 signed iOS Shortcut webhook — ``POST /v1/webhook/shortcut``.

This is the one ``/v1`` route authenticated by HMAC rather than the operator Bearer
token or a UI session (docs/03 § Public API); the auth middleware exempts exactly this
path (``app.authmw``) and the route authenticates itself:

1. **Signature** — ``X-Taskbwoy-Signature: v1=<hex HMAC-SHA256(raw body)>`` verified
   over the *raw* request bytes with the ``webhook_hmac_key`` system secret, in
   constant time, before the body is parsed.
2. **Timestamp** — the payload ``ts`` must be within the configured ± window.
3. **Replay** — the ``nonce`` is the task ``submission_key`` and is accepted durably
   and ATOMICALLY with the task (``TaskService.create_webhook``); a reused nonce is a
   specific ``webhook_replay`` rejection, not a duplicate task.

Accepted submissions flow through the existing Intake / task service unchanged. Every
rejection carries a specific error code and is logged; a rejected request creates no
state, so it is never audited as a created task (docs/05 § Webhook).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .clock import parse_iso, utcnow
from .config import WebhookConfig
from .errors import (
    DomainError,
    InvalidRequest,
    WebhookSignatureInvalid,
    WebhookTimestampInvalid,
)
from .health import AppState
from .logging import log
from .tasks import BudgetOverride, TaskService, TaskSubmission

_SUB = "webhook"
_SOURCE_CHANNEL = "webhook"
# The ±timestamp window is FROZEN at 60 s (docs/05 § Webhook) — a hard constant, not a
# config knob.
_WINDOW_SEC = 60
# This is the one /v1 route reachable without an operator token, so cap the body read:
# a Shortcut submission is tiny, and an oversized unauthenticated payload is rejected as
# it streams in (so it never fully buffers) — before HMAC verification. Defense-in-depth
# on top of the loopback bind + Caddy TLS + internal-CIDR gate.
_MAX_BODY_BYTES = 65536


class _WebhookTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1)
    label: str | None = None


class _WebhookPayload(BaseModel):
    """The frozen iOS Shortcut submission shape (docs/05 § Webhook)."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    targets: list[_WebhookTarget] = Field(default_factory=list)
    skill: str | None = Field(default=None, min_length=1)
    budget: BudgetOverride | None = None
    # Persistent profiles are M12; the field is accepted (the frozen payload carries
    # it) but must be null until M12 — never silently ignored.
    profile: str | None = None
    nonce: str = Field(min_length=1)
    ts: str = Field(min_length=1)


def _verify_signature(raw: bytes, header: str | None, key: bytes) -> None:
    """Constant-time verify ``X-Taskbwoy-Signature: v1=<hex HMAC-SHA256(raw)>``.

    Raises :class:`WebhookSignatureInvalid` on a missing/malformed header or a
    mismatch. Never logs the header, the key, or the body."""
    if not header:
        raise WebhookSignatureInvalid("missing X-Taskbwoy-Signature header")
    scheme, sep, hexsig = header.partition("=")
    if scheme != "v1" or not sep or not hexsig:
        raise WebhookSignatureInvalid("malformed X-Taskbwoy-Signature header (expected v1=<hex>)")
    expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(hexsig.strip().lower(), expected):
        raise WebhookSignatureInvalid("signature mismatch")


def _check_timestamp(ts: str, skew_sec: int) -> None:
    """Enforce the ±``skew_sec`` window around the server clock."""
    try:
        when = parse_iso(ts)
    except ValueError as exc:
        raise WebhookTimestampInvalid(f"malformed timestamp {ts!r}") from exc
    delta = abs((utcnow() - when).total_seconds())
    if delta > skew_sec:
        raise WebhookTimestampInvalid(
            f"timestamp is {int(delta)}s from now, outside the ±{skew_sec}s window")


async def _read_capped_body(request: Request, limit: int) -> bytes:
    """Read the request body, enforcing ``limit`` DURING stream consumption.

    The cap is applied as chunks arrive, independently of any ``Content-Length`` header
    (which may be absent on a chunked request, or may understate the real size): the read
    aborts the moment the accumulated size exceeds ``limit``, so an unauthenticated client
    cannot force the application to buffer an unbounded body before HMAC verification.
    Raises :class:`InvalidRequest` when the body exceeds the cap."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise InvalidRequest("webhook body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def register_webhook(
    app: FastAPI, state: AppState, service: TaskService, *,
    hmac_key: str, config: WebhookConfig,
) -> None:
    """Register ``POST /v1/webhook/shortcut`` (only when the webhook is enabled and a
    key is provided; otherwise the path is unroutable → 404)."""
    key_bytes = hmac_key.encode("utf-8")
    ttl = config.nonce_ttl_sec

    @app.post("/v1/webhook/shortcut")
    async def shortcut(request: Request) -> JSONResponse:
        try:
            # Reject an oversized unauthenticated body. A declared Content-Length over the
            # cap is rejected cheaply up front; the stream read then enforces the SAME cap
            # DURING consumption (independent of Content-Length — a chunked request carries
            # none, and a declared length can lie), so the body can never force unbounded
            # buffering before HMAC. The body is authenticated over the RAW bytes before
            # any parsing.
            declared = request.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > _MAX_BODY_BYTES:
                raise InvalidRequest("webhook body too large")
            raw = await _read_capped_body(request, _MAX_BODY_BYTES)
            _verify_signature(raw, request.headers.get("X-Taskbwoy-Signature"), key_bytes)
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise InvalidRequest("webhook body is not valid JSON") from exc
            try:
                payload = _WebhookPayload.model_validate(data)
            except ValidationError as exc:
                raise InvalidRequest(
                    f"webhook payload failed validation: {exc.error_count()} error(s)") from exc
            _check_timestamp(payload.ts, _WINDOW_SEC)
            if payload.profile is not None:
                raise InvalidRequest("persistent profiles are not available (M12)")
            # The per-target `label` is advisory (operator convenience in the Shortcut);
            # the stored authorization label is the URL, the system-wide convention for
            # every channel (docs/05 § Webhook) — authority is origin + path prefix, not
            # the label. So only the URL is threaded into Intake.
            submission = TaskSubmission(
                title=payload.title, instructions=payload.instructions,
                source_channel=_SOURCE_CHANNEL, submission_key=payload.nonce,
                targets=[t.url for t in payload.targets], budget=payload.budget,
                skill=payload.skill)
            # Nonce acceptance + task creation are atomic (TaskService.create_webhook).
            task = await asyncio.to_thread(
                service.create_webhook, submission, nonce=payload.nonce, nonce_ttl_sec=ttl)
        except DomainError as exc:
            # Every rejection is logged with its specific code; the body/signature/key
            # are never logged. A rejected request creates no state (no audit).
            log("webhook_rejected", subsystem=_SUB, level="WARNING",
                msg=f"webhook rejected: {exc.message}", err_code=exc.code,
                err_type=type(exc).__name__)
            raise  # rendered by the global DomainError handler as {"error": {...}}
        return JSONResponse(status_code=201, content=task.as_dict())
