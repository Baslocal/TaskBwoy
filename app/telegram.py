"""M10 Telegram integration — an aiogram long-poll worker inside the Coordinator.

This module is the transport-agnostic core: :class:`TelegramGateway` turns inbound
messages/callbacks into task-service / approval / lockdown actions and sends replies
through a :class:`TelegramTransport`, and :class:`TelegramWorker` drives the long-poll
(inbound) loop plus an audit-cursor (outbound notification) loop. The aiogram-backed
transport lives in :mod:`app.telegram_transport` and is imported lazily, so this module
— and the test suite's fake transport — never requires aiogram installed.

Design constraints (docs/02 § Integrations, docs/05 § Telegram, docs/03 § Approval):
* The worker integrates with the existing Coordinator — it adds **no** second task
  authority, approval state machine, lockdown path, or database. ``/task`` goes through
  Intake (``TaskService``), approvals through the M6 ``approvals`` service
  (``decided_via='telegram'``), and ``/lockdown`` reuses the M9 ``engage_lockdown``.
* Only the enrolled ``operators.telegram_user_id`` is honored; every other sender is
  ignored without a response. Enrollment is host-local (``taskbwoy telegram enroll``),
  so an inbound sender can never claim operator identity.
* Inline approval callbacks bind the approval id + a one-use HMAC nonce; single-use is
  the M6 approval's own pending→decided compare-and-set (no action dispatched twice).
* Every message that contains a URL sets ``disable_web_page_preview`` (computed from
  the text by :meth:`OutboundMessage.build`).
* Notifications are derived from the durable audit chain starting at the current head,
  so a restart or poll retry never re-sends a past notification.
* No system secret, browser-credential value, or model prompt/completion is ever sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from . import approvals, audit
from .api_ui import engage_lockdown
from .config import TelegramConfig
from .db import Database
from .errors import DomainError, InvalidRequest
from .health import AppState, health_payload, status_payload
from .logging import log
from .tasks import TaskService, TaskSubmission

_SUB = "telegram"
_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
_NOTIFY_BATCH = 200
_NOTIFY_POLL_SEC = 1.0
_CALLBACK_INFO = b"taskbwoy-telegram-callback-v1"

_HELP = (
    "TaskBwoy commands:\n"
    "/task <what to do> — submit a task (include any URLs)\n"
    "/status — health, task counts, pending approvals, lockdown\n"
    "/abort <task_id> — abort a task\n"
    "/lockdown — engage emergency lockdown (asks to confirm)\n"
    "/approvals — list pending approvals with Approve/Deny"
)


# -- wire dataclasses (transport-agnostic) --------------------------------------


@dataclass(frozen=True)
class InboundMessage:
    update_id: int
    from_id: int
    chat_id: int
    text: str


@dataclass(frozen=True)
class InboundCallback:
    callback_id: str
    from_id: int
    chat_id: int
    message_id: int
    data: str


@dataclass(frozen=True)
class Button:
    text: str
    data: str


@dataclass(frozen=True)
class OutboundMessage:
    chat_id: int
    text: str
    disable_preview: bool
    buttons: tuple[tuple[Button, ...], ...] = ()

    @classmethod
    def build(
        cls, chat_id: int, text: str, buttons: tuple[tuple[Button, ...], ...] = (),
    ) -> OutboundMessage:
        """Construct a message, setting ``disable_preview`` whenever the text carries a
        URL (the frozen rule: no web-page preview on any message with a URL)."""
        preview_off = "http://" in text or "https://" in text
        return cls(chat_id=chat_id, text=text, disable_preview=preview_off, buttons=buttons)


OnMessage = Callable[[InboundMessage], Awaitable[None]]
OnCallback = Callable[[InboundCallback], Awaitable[None]]
OnStatus = Callable[[bool], None]


class TelegramTransport(Protocol):
    """The minimal Telegram Bot API surface the worker needs. The production impl
    (aiogram) is in :mod:`app.telegram_transport`; tests inject a fake."""

    async def send_message(self, msg: OutboundMessage) -> int: ...

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, buttons: tuple[tuple[Button, ...], ...],
    ) -> None: ...

    async def answer_callback(self, callback_id: str, text: str) -> None: ...

    async def poll(
        self, on_message: OnMessage, on_callback: OnCallback, *,
        timeout_sec: int, stop: asyncio.Event, on_status: OnStatus,
    ) -> None: ...

    async def close(self) -> None: ...


# -- host-local enrollment ------------------------------------------------------


def enroll_operator_telegram(db: Database, telegram_user_id: int) -> None:
    """Bind the enrolled operator's Telegram user id (``operators.telegram_user_id``).

    Host-local admin only: the CLI calls this with a direct database handle (like
    ``operator init``), so an inbound Telegram sender can never claim operator
    identity. Requires the operator (id=1) to already exist. Audited as
    ``telegram_enrolled`` in the same transaction as the write."""
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM operators WHERE id = 1").fetchone() is None:
            raise InvalidRequest("operator is not initialized; run `taskbwoy operator init` first")
        conn.execute(
            "UPDATE operators SET telegram_user_id = ? WHERE id = 1", (telegram_user_id,))
        audit.append(conn, event_type="telegram_enrolled", actor="operator",
                     payload={"telegram_user_id": telegram_user_id})


# -- gateway (pure logic) -------------------------------------------------------


class TelegramGateway:
    """Transport-agnostic Telegram logic. Every method takes the transport to send
    through, so it is fully testable with a fake transport and no aiogram."""

    def __init__(
        self, *, db: Database, state: AppState, service: TaskService,
        config: TelegramConfig, callback_key: bytes,
    ) -> None:
        self._db = db
        self._state = state
        self._service = service
        self._config = config
        self._callback_key = callback_key
        self._seen_unenrolled: set[int] = set()

    # -- identity -----------------------------------------------------------

    def enrolled_operator_id(self) -> int | None:
        row = self._db.query_one("SELECT telegram_user_id FROM operators WHERE id = 1")
        if row is None or row["telegram_user_id"] is None:
            return None
        return int(row["telegram_user_id"])

    # -- callback signing (one-use nonce bound to a token) ------------------

    def _sign(self, token: str) -> str:
        return hmac.new(self._callback_key, token.encode("utf-8"), hashlib.sha256).hexdigest()[:16]

    def _verify(self, token: str, nonce: str) -> bool:
        return hmac.compare_digest(self._sign(token), nonce)

    # -- inbound: messages --------------------------------------------------

    async def on_message(self, transport: TelegramTransport, m: InboundMessage) -> None:
        if not _is_private_chat(m.chat_id, m.from_id):
            # TaskBwoy is a private, single-operator bot. A command in a
            # group/supergroup/channel — even from the enrolled operator — is ignored
            # WITHOUT any reply, so task, approval, status, or other private information
            # can never be emitted into a shared chat (docs/05 § Telegram). This is
            # checked before enrollment so a group message never even triggers the
            # bootstrap-discovery host log.
            return
        enrolled = self.enrolled_operator_id()
        if enrolled is None:
            # Bootstrap discovery: no operator enrolled yet. Log the sender id to the
            # HOST log once (never a reply) so the operator can enroll it. This is not
            # a response to the sender.
            if m.from_id not in self._seen_unenrolled:
                if len(self._seen_unenrolled) > 100:
                    self._seen_unenrolled.clear()
                self._seen_unenrolled.add(m.from_id)
                log("telegram_unenrolled", subsystem=_SUB, msg=(
                    f"telegram message from unenrolled user_id={m.from_id}; run "
                    f"`taskbwoy telegram enroll {m.from_id}` to enroll this operator"))
            return
        if m.from_id != enrolled:
            return  # any other user is ignored without a response (docs/05 § Telegram)
        cmd, rest = _parse_command(m.text)
        if cmd == "task":
            await self._cmd_task(transport, m, rest)
        elif cmd == "status":
            await self._cmd_status(transport, m)
        elif cmd == "abort":
            await self._cmd_abort(transport, m, rest)
        elif cmd == "lockdown":
            await self._cmd_lockdown(transport, m)
        elif cmd == "approvals":
            await self._cmd_approvals(transport, m)
        else:
            await self._reply(transport, m.chat_id, _HELP)

    async def _cmd_task(self, transport: TelegramTransport, m: InboundMessage, rest: str) -> None:
        text = rest.strip()
        if not text:
            await self._reply(transport, m.chat_id,
                              "Usage: /task <what to do> (include any URLs to visit).")
            return
        urls = _URL_RE.findall(text)
        first_line = text.splitlines()[0].strip()
        title = (first_line or text)[:80]
        # submission_key = the Telegram update_id, so a redelivered update (e.g. after a
        # restart before the offset advanced) resolves idempotently to the same task.
        submission = TaskSubmission(
            title=title, instructions=text, source_channel="telegram",
            submission_key=str(m.update_id), targets=urls)
        try:
            task, created = await asyncio.to_thread(self._service.create, submission)
        except DomainError as exc:
            await self._reply(transport, m.chat_id, f"Could not submit the task: {exc.message}")
            return
        verb = "Submitted" if created else "Already submitted"
        await self._reply(
            transport, m.chat_id, f"{verb} task {task.id}\n{self._task_link(task.id)}")

    async def _cmd_status(self, transport: TelegramTransport, m: InboundMessage) -> None:
        health, _ = health_payload(self._state)
        st = status_payload(self._state)
        counts: dict[str, int] = dict(st["tasks"])
        lock = bool(st["lockdown"]["active"])
        pending = int(st["approvals"]["pending"])
        running = counts.get("running", 0) + counts.get("awaiting_approval", 0)
        counts_line = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
        lines = [
            f"TaskBwoy: {health['status']}",
            f"Lockdown: {'ON' if lock else 'off'}",
            f"Running/awaiting: {running}",
            f"Pending approvals: {pending}",
            f"Tasks by state: {counts_line}",
        ]
        await self._reply(transport, m.chat_id, "\n".join(lines))

    async def _cmd_abort(self, transport: TelegramTransport, m: InboundMessage, rest: str) -> None:
        parts = rest.split()
        if not parts:
            await self._reply(transport, m.chat_id, "Usage: /abort <task_id>")
            return
        task_id = parts[0]
        mgr = self._state.runner_manager
        try:
            if mgr is not None and mgr.active_session(task_id) is not None:
                # A live runner: the Runner Manager owns the abort (stop + confirm +
                # close session + task→aborted), exactly as the HTTP abort route.
                await mgr.abort(task_id)
                task = await asyncio.to_thread(self._service.get, task_id)
            else:
                task = await asyncio.to_thread(self._service.abort, task_id)
        except DomainError as exc:
            await self._reply(transport, m.chat_id, f"Could not abort {task_id}: {exc.message}")
            return
        await self._reply(transport, m.chat_id, f"Task {task_id} is now {task.state.value}.")

    async def _cmd_lockdown(self, transport: TelegramTransport, m: InboundMessage) -> None:
        # Lockdown requires an explicit confirm button (docs/05 § Telegram). Unlock is
        # NOT available over Telegram (docs/05 § Lockdown) — there is no unlock command.
        nonce = self._sign("lockdown")
        buttons = ((Button("⛔ Confirm lockdown", f"lk:{nonce}"), Button("Cancel", "lkx")),)
        await self._send(transport, OutboundMessage.build(
            m.chat_id,
            "Engage operational lockdown? Running tasks are aborted and new intake is "
            "refused. Unlock is only available on the host.", buttons))

    async def _cmd_approvals(self, transport: TelegramTransport, m: InboundMessage) -> None:
        pending = await asyncio.to_thread(approvals.list_approvals, self._db)
        if not pending:
            await self._reply(transport, m.chat_id, "No pending approvals.")
            return
        for ap in pending:
            await self._send_approval(transport, m.chat_id, ap)

    # -- inbound: callbacks -------------------------------------------------

    async def on_callback(self, transport: TelegramTransport, c: InboundCallback) -> None:
        if c.from_id != self.enrolled_operator_id() or not _is_private_chat(c.chat_id, c.from_id):
            # Only the enrolled operator, and only in their own private chat, may decide;
            # a callback from anyone else, or pressed in a group/channel, is ignored
            # silently (no decision, no reply) — defense-in-depth with private-chat
            # isolation (docs/05 § Telegram).
            return
        data = c.data or ""
        if data == "lkx":
            await transport.edit_reply_markup(c.chat_id, c.message_id, ())
            await transport.answer_callback(c.callback_id, "Lockdown cancelled.")
            return
        kind, _, rest = data.partition(":")
        if kind == "lk":
            if not self._verify("lockdown", rest):
                await transport.answer_callback(c.callback_id, "Invalid button.")
                return
            changed, clean = await engage_lockdown(self._state, reason="telegram")
            await transport.edit_reply_markup(c.chat_id, c.message_id, ())
            answer = "Lockdown engaged." if changed else "Already locked down."
            if not clean:
                answer += " (some runners not confirmed stopped)"
            await transport.answer_callback(c.callback_id, answer)
            return
        if kind in ("ap", "dn"):
            approval_id, _, nonce = rest.partition(":")
            if not approval_id or not self._verify(approval_id, nonce):
                await transport.answer_callback(c.callback_id, "Invalid or expired button.")
                return
            await self._decide(transport, c, approval_id, approve=(kind == "ap"))
            return
        await transport.answer_callback(c.callback_id, "Unknown action.")

    async def _decide(
        self, transport: TelegramTransport, c: InboundCallback, approval_id: str, *,
        approve: bool,
    ) -> None:
        """Approve/deny through the M6 approval service (``decided_via='telegram'``).

        The approval's own pending→decided compare-and-set is the single-use guard:
        a replayed/double-clicked button finds it no longer pending (ApprovalNotPending)
        and dispatches nothing twice. For approve, the credential context (Broker
        reachability) is probed OUTSIDE the writer transaction, exactly as the HTTP
        approve route does, so an approved fill_credential re-passes Gate step 4."""
        try:
            if approve:
                creds = self._state.credentials
                cred_enabled = bool(creds.enabled) if creds is not None else False
                broker_ok = (await asyncio.to_thread(creds.broker_healthy)
                             if (creds is not None and creds.enabled) else False)
                await asyncio.to_thread(
                    lambda: approvals.approve(
                        self._db, approval_id=approval_id, via="telegram",
                        credentials_enabled=cred_enabled, broker_available=broker_ok))
                answer = "Approved."
            else:
                await asyncio.to_thread(
                    lambda: approvals.deny(self._db, approval_id=approval_id, via="telegram"))
                answer = "Denied."
        except DomainError as exc:
            answer = exc.message
        await transport.edit_reply_markup(c.chat_id, c.message_id, ())
        await transport.answer_callback(c.callback_id, answer)

    # -- outbound: notifications (driven by the audit cursor) ---------------

    async def notify(
        self, transport: TelegramTransport, *, event_type: str, task_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        """Send the notification (if any) for one audit event to the enrolled operator.

        Only completed/failed task transitions and approval requests notify; handoff
        (M11) is intentionally absent. No-op when no operator is enrolled."""
        chat_id = self.enrolled_operator_id()
        if chat_id is None:
            return  # no operator enrolled → no one to notify
        if event_type == "task_state_changed" and task_id is not None:
            to = payload.get("to")
            if to == "completed":
                summary = self._result_summary(task_id)
                text = f"✅ Completed — {self._task_title(task_id)}"
                if summary:
                    text += f"\n{summary}"
                text += f"\n{self._task_link(task_id)}"
                await self._send(transport, OutboundMessage.build(chat_id, text))
            elif to == "failed":
                reason = payload.get("reason") or "failed"
                text = (f"❌ Failed — {self._task_title(task_id)}\nReason: {reason}\n"
                        f"{self._task_link(task_id)}")
                await self._send(transport, OutboundMessage.build(chat_id, text))
        elif event_type == "approval_requested":
            ap = self._load_pending_approval(payload.get("approval_id"))
            if ap is not None:
                await self._send_approval(transport, chat_id, ap)

    # -- shared rendering ---------------------------------------------------

    async def _send_approval(
        self, transport: TelegramTransport, chat_id: int, ap: dict[str, Any],
    ) -> None:
        approval_id = str(ap["approval_id"])
        nonce = self._sign(approval_id)
        buttons = ((Button("✅ Approve", f"ap:{approval_id}:{nonce}"),
                    Button("❌ Deny", f"dn:{approval_id}:{nonce}")),)
        await self._send(
            transport, OutboundMessage.build(chat_id, self._approval_text(ap), buttons))

    def _approval_text(self, ap: dict[str, Any]) -> str:
        header = f"⏳ Approval needed — {self._task_title(ap['task_id'])}"
        if ap["kind"] == "target":
            scope = f"{ap.get('requested_origin') or ''}{ap.get('requested_prefix') or ''}"
            body = f"Authorize discovered target (exact scope):\n{scope}"
        else:
            body = f"Proposed action: {ap.get('action_type') or 'action'}"
        # The task-detail link uses the same operator-configured Web UI base URL as /task
        # replies (docs/05 §15) so the operator can open the full approval context.
        return "\n".join([
            header, body, f"Reason: {ap['reason']}", f"Expires: {ap['expires_at']}",
            self._task_link(str(ap["task_id"]))])

    def _task_title(self, task_id: str) -> str:
        row = self._db.query_one("SELECT title FROM tasks WHERE id = ?", (task_id,))
        return str(row["title"]) if row is not None else task_id

    def _result_summary(self, task_id: str) -> str | None:
        row = self._db.query_one("SELECT result_json FROM tasks WHERE id = ?", (task_id,))
        if row is None or row["result_json"] is None:
            return None
        try:
            data = json.loads(row["result_json"])
        except (ValueError, TypeError):
            return None
        if isinstance(data, dict) and isinstance(data.get("summary"), str):
            return str(data["summary"])[:500]
        return None

    def _load_pending_approval(self, approval_id: Any) -> dict[str, Any] | None:
        if not approval_id:
            return None
        row = self._db.query_one(
            "SELECT ap.id AS approval_id, ap.task_id AS task_id, ap.kind AS kind, "
            "ap.reason AS reason, ap.state AS state, ap.requested_origin AS requested_origin, "
            "ap.requested_prefix AS requested_prefix, ap.expires_at AS expires_at, "
            "a.action_type AS action_type FROM approvals ap JOIN actions a ON a.id = ap.action_id "
            "WHERE ap.id = ?", (approval_id,))
        if row is None or row["state"] != "pending":
            return None
        return {k: row[k] for k in (
            "approval_id", "task_id", "kind", "reason", "requested_origin",
            "requested_prefix", "expires_at", "action_type")}

    def _task_link(self, task_id: str) -> str:
        # web_base_url is REQUIRED whenever Telegram is enabled (config validation), so an
        # enabled integration always yields an absolute, clickable URL (docs/05 §15). The
        # base is operator-configured — never inferred from an incoming message. The
        # defensive branch avoids emitting a broken relative "/tasks/<id>" link.
        base = self._config.web_base_url
        return f"{base}/tasks/{task_id}" if base else task_id

    async def _reply(self, transport: TelegramTransport, chat_id: int, text: str) -> None:
        await self._send(transport, OutboundMessage.build(chat_id, text))

    async def _send(self, transport: TelegramTransport, msg: OutboundMessage) -> None:
        await transport.send_message(msg)


def _is_private_chat(chat_id: int, from_id: int) -> bool:
    """True when a message/callback originates in the sender's OWN private chat with the
    bot. Telegram sets a private chat's ``chat.id`` equal to the user's id, whereas a
    group/supergroup/channel has a distinct (negative) chat id. TaskBwoy acts on and
    replies to the operator only in their private chat (docs/05 § Telegram), so it never
    emits task/approval/status information into a shared chat."""
    return chat_id == from_id


def _parse_command(text: str) -> tuple[str | None, str]:
    """Return ``(command, rest)`` for a ``/command args`` message (command lower-cased,
    any ``@botname`` suffix stripped), or ``(None, "")`` for non-command text."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None, ""
    parts = stripped.split(maxsplit=1)
    cmd = parts[0][1:].split("@", 1)[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    return (cmd or None), rest


# -- worker (owns the transport + loops) ----------------------------------------


class TelegramWorker:
    """Owns the transport and the two background loops. Constructed when ``[telegram]``
    is enabled and a bot token is available; a start/runtime failure is ``degraded``,
    never fatal (docs/04 § System Startup Order, step 9)."""

    def __init__(
        self, *, db: Database, state: AppState, service: TaskService,
        config: TelegramConfig, bot_token: str,
        transport_factory: Callable[[], TelegramTransport] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._bot_token = bot_token
        self._transport_factory = transport_factory
        callback_key = hmac.new(bot_token.encode("utf-8"), _CALLBACK_INFO, hashlib.sha256).digest()
        self._gateway = TelegramGateway(
            db=db, state=state, service=service, config=config, callback_key=callback_key)
        self._transport: TelegramTransport | None = None
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._status = "starting"
        self._notify_cursor = 0

    def _build_transport(self) -> TelegramTransport:
        if self._transport_factory is not None:
            return self._transport_factory()
        from .telegram_transport import AiogramTransport  # lazy: aiogram only in prod
        return AiogramTransport(self._bot_token)

    async def start(self) -> None:
        """Build the transport and launch the loops. Never blocks readiness on the
        Telegram network: the transport is constructed (no network) and the loops
        connect in the background. A construction failure (e.g. a malformed token) is
        logged and leaves the worker ``degraded`` — it does not raise."""
        try:
            self._transport = self._build_transport()
        except Exception as exc:  # noqa: BLE001 - degraded, never fatal
            self._status = "degraded"
            # Never interpolate the exception text here or in any transport-adjacent log:
            # an aiogram/aiohttp error can embed the token-bearing request URL (a system
            # secret, invariant 6). The exception TYPE suffices.
            log("telegram_start_failed", subsystem=_SUB, level="ERROR",
                msg="telegram worker could not start", err_type=type(exc).__name__)
            return
        self._notify_cursor = await asyncio.to_thread(self._current_head)
        self._tasks = [
            asyncio.create_task(self._run_inbound()),
            asyncio.create_task(self._run_outbound()),
        ]
        log("telegram_started", subsystem=_SUB, msg="telegram worker started (long-poll)")

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._transport is not None:
            with contextlib.suppress(Exception):
                await self._transport.close()
        self._status = "stopped"
        log("telegram_stopped", subsystem=_SUB, msg="telegram worker stopped")

    def _health(self) -> str:
        # "starting" (just launched, not yet failed) and "healthy" do not degrade
        # overall health; only a real connect/poll failure (or a stopped worker during
        # shutdown, which the phase masks anyway) is "degraded".
        return "healthy" if self._status in ("starting", "healthy") else "degraded"

    def subsystem_status(self) -> dict[str, Any]:
        return {"status": self._health()}

    def integration_status(self) -> dict[str, Any]:
        return {
            "status": self._health(),
            "enabled": True,
            "bot_token_configured": True,
            "enrolled_user_id": self._gateway.enrolled_operator_id(),
            "last_poll_status": self._status,
        }

    def _current_head(self) -> int:
        row = self._db.query_one("SELECT last_event_id FROM audit_chain_head WHERE id = 1")
        return int(row["last_event_id"]) if row is not None else 0

    def _events_since(self, cursor: int) -> list[Any]:
        return self._db.query_all(
            "SELECT id, event_type, task_id, payload_json FROM audit_events "
            "WHERE id > ? ORDER BY id LIMIT ?", (cursor, _NOTIFY_BATCH))

    async def _run_inbound(self) -> None:
        assert self._transport is not None
        self._status = "healthy"

        def on_status(ok: bool) -> None:
            self._status = "healthy" if ok else "degraded"

        try:
            await self._transport.poll(
                self._on_message, self._on_callback,
                timeout_sec=self._config.poll_timeout_sec, stop=self._stop, on_status=on_status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a dead poll loop is degraded, not fatal
            self._status = "degraded"
            log("telegram_poll_error", subsystem=_SUB, level="ERROR",
                msg="telegram polling stopped", err_type=type(exc).__name__)

    async def _on_message(self, m: InboundMessage) -> None:
        assert self._transport is not None
        try:
            await self._gateway.on_message(self._transport, m)
        except Exception as exc:  # noqa: BLE001 - one bad update must not kill the loop
            log("telegram_message_error", subsystem=_SUB, level="ERROR",
                msg="error handling telegram message", err_type=type(exc).__name__)

    async def _on_callback(self, c: InboundCallback) -> None:
        assert self._transport is not None
        try:
            await self._gateway.on_callback(self._transport, c)
        except Exception as exc:  # noqa: BLE001
            log("telegram_callback_error", subsystem=_SUB, level="ERROR",
                msg="error handling telegram callback", err_type=type(exc).__name__)

    async def _run_outbound(self) -> None:
        assert self._transport is not None
        while not self._stop.is_set():
            try:
                rows = await asyncio.to_thread(self._events_since, self._notify_cursor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log("telegram_notify_read_error", subsystem=_SUB, level="ERROR",
                    msg=f"could not read audit events: {exc}", err_type=type(exc).__name__)
                rows = []
            for row in rows:
                # Advance the cursor BEFORE sending so a send failure (best-effort
                # notification) never causes a re-send on the next pass.
                self._notify_cursor = int(row["id"])
                try:
                    payload = json.loads(row["payload_json"])
                    await self._gateway.notify(
                        self._transport, event_type=row["event_type"],
                        task_id=row["task_id"], payload=payload)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - notifications are best-effort
                    log("telegram_notify_error", subsystem=_SUB, level="WARNING",
                        msg="notification send failed", err_type=type(exc).__name__)
            await asyncio.sleep(_NOTIFY_POLL_SEC)
