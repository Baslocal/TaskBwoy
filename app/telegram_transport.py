"""Production Telegram transport backed by aiogram (M10).

This module is imported ONLY lazily, by ``TelegramWorker._build_transport`` in
production (mirroring the M5 model gateway's lazily-imported LiteLLM transport), so the
rest of the application — and the test suite, which injects a fake transport — never
requires aiogram installed. aiogram is treated as untyped by mypy (see pyproject
``[[tool.mypy.overrides]]``); the typed boundary is the :class:`TelegramTransport`
Protocol in :mod:`app.telegram`.

It implements outbound long polling with ``getUpdates`` (full control of the update
offset and a resilient retry/backoff loop), sends messages with inline keyboards, edits
reply markup, and answers callback queries. It holds no task authority and makes no
decisions — it only moves bytes between Telegram and the gateway.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)

from .logging import log
from .telegram import (
    Button,
    InboundCallback,
    InboundMessage,
    OnCallback,
    OnMessage,
    OnStatus,
    OutboundMessage,
)

_SUB = "telegram"
_MAX_BACKOFF_SEC = 30.0


def _markup(buttons: tuple[tuple[Button, ...], ...]) -> Any:
    """Build an aiogram inline keyboard, or ``None`` for no keyboard."""
    if not buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b.text, callback_data=b.data) for b in row]
        for row in buttons
    ])


class AiogramTransport:
    """aiogram-backed :class:`~app.telegram.TelegramTransport`."""

    def __init__(self, bot_token: str) -> None:
        # Constructs the client only (validates the token FORMAT; no network call),
        # so building the worker never blocks startup on the Telegram API.
        self._bot: Any = Bot(bot_token)

    async def send_message(self, msg: OutboundMessage) -> int:
        sent = await self._bot.send_message(
            chat_id=msg.chat_id, text=msg.text,
            link_preview_options=LinkPreviewOptions(is_disabled=msg.disable_preview),
            reply_markup=_markup(msg.buttons))
        return int(sent.message_id)

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, buttons: tuple[tuple[Button, ...], ...],
    ) -> None:
        await self._bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=_markup(buttons))

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await self._bot.answer_callback_query(callback_id, text=text)

    async def poll(
        self, on_message: OnMessage, on_callback: OnCallback, *,
        timeout_sec: int, stop: asyncio.Event, on_status: OnStatus,
    ) -> None:
        """Long-poll ``getUpdates``, dispatching each update to the gateway. The loop
        owns the update offset (so an update is delivered once), survives transient
        errors with capped backoff, and exits when ``stop`` is set or on cancellation."""
        offset: int | None = None
        backoff = 1.0
        while not stop.is_set():
            try:
                updates = await self._bot.get_updates(
                    offset=offset, timeout=timeout_sec,
                    allowed_updates=["message", "callback_query"],
                    request_timeout=timeout_sec + 15)
                on_status(True)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep polling across transient errors
                on_status(False)
                # Do NOT interpolate the exception text: an aiohttp/aiogram error can
                # embed the request URL, which carries the bot token (a system secret,
                # invariant 6). The exception TYPE is enough to diagnose.
                log("telegram_getupdates_error", subsystem=_SUB, level="WARNING",
                    msg="getUpdates failed, retrying", err_type=type(exc).__name__)
                await asyncio.sleep(min(backoff, _MAX_BACKOFF_SEC))
                backoff = min(backoff * 2, _MAX_BACKOFF_SEC)
                continue
            for update in updates:
                offset = int(update.update_id) + 1
                await self._dispatch(update, on_message, on_callback)

    async def _dispatch(
        self, update: Any, on_message: OnMessage, on_callback: OnCallback,
    ) -> None:
        message = getattr(update, "message", None)
        callback = getattr(update, "callback_query", None)
        if message is not None and getattr(message, "text", None):
            sender = getattr(message, "from_user", None)
            await on_message(InboundMessage(
                update_id=int(update.update_id),
                from_id=int(sender.id) if sender is not None else 0,
                chat_id=int(message.chat.id), text=str(message.text)))
        elif callback is not None:
            sender = callback.from_user
            cq_message = getattr(callback, "message", None)
            await on_callback(InboundCallback(
                callback_id=str(callback.id), from_id=int(sender.id),
                chat_id=int(cq_message.chat.id) if cq_message is not None else int(sender.id),
                message_id=int(cq_message.message_id) if cq_message is not None else 0,
                data=str(callback.data or "")))

    async def close(self) -> None:
        await self._bot.session.close()
