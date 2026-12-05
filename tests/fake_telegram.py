"""Deterministic fake Telegram transport for M10 tests (docs/06 § M10 test contract).

Implements the :class:`app.telegram.TelegramTransport` Protocol without aiogram or any
network: it records every outbound message, reply-markup edit, and callback answer so a
test can drive :class:`~app.telegram.TelegramGateway`/``TelegramWorker`` and assert on
exactly what the operator would see. ``poll`` can replay a scripted list of inbound
updates and then wait for ``stop`` (for worker-level tests); gateway-level tests call the
gateway's ``on_message``/``on_callback``/``notify`` directly with this transport.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from app.telegram import (
    Button,
    InboundCallback,
    InboundMessage,
    OnCallback,
    OnMessage,
    OnStatus,
    OutboundMessage,
)


class FakeTelegramTransport:
    def __init__(self, updates: Sequence[object] | None = None) -> None:
        self.sent: list[OutboundMessage] = []
        self.edited: list[tuple[int, int, tuple[tuple[Button, ...], ...]]] = []
        self.answered: list[tuple[str, str]] = []
        self.closed = False
        self.status: list[bool] = []
        self._updates = list(updates or [])
        self._next_id = 100

    async def send_message(self, msg: OutboundMessage) -> int:
        self.sent.append(msg)
        self._next_id += 1
        return self._next_id

    async def edit_reply_markup(
        self, chat_id: int, message_id: int, buttons: tuple[tuple[Button, ...], ...],
    ) -> None:
        self.edited.append((chat_id, message_id, buttons))

    async def answer_callback(self, callback_id: str, text: str) -> None:
        self.answered.append((callback_id, text))

    async def poll(
        self, on_message: OnMessage, on_callback: OnCallback, *,
        timeout_sec: int, stop: asyncio.Event, on_status: OnStatus,
    ) -> None:
        on_status(True)
        self.status.append(True)
        for update in self._updates:
            if isinstance(update, InboundMessage):
                await on_message(update)
            elif isinstance(update, InboundCallback):
                await on_callback(update)
        await stop.wait()

    async def close(self) -> None:
        self.closed = True

    # -- assertions helpers -----------------------------------------------------

    def texts(self) -> list[str]:
        return [m.text for m in self.sent]

    @property
    def last(self) -> OutboundMessage:
        return self.sent[-1]
