"""Coordinator side of the per-runner Unix-domain-socket channel.

The Coordinator listens on a per-runner socket; the executor connects and speaks
the frozen ``wire`` envelope. Inbound in M3: events ``ready``/``heartbeat``/
``fatal`` and a ``response`` to ``shutdown``; anything else fails closed.
Outbound: a ``shutdown`` request. Liveness uses the Coordinator's own receipt
time, initialized when ``ready`` arrives (so a runner that never heartbeats is
still detected as lost).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from pathlib import Path
from typing import Any

import wire

_INBOUND_EVENTS = frozenset({"ready", "heartbeat", "fatal"})
# Correlated request methods the executor answers with one response (M4).
_REQUEST_METHODS = frozenset({"observe", "execute"})


class ChannelError(Exception):
    """A correlated request could not be completed (timeout, closed, or fatal)."""


class RunnerChannel:
    def __init__(self, socket_path: str, max_frame_bytes: int) -> None:
        self._path = socket_path
        self._max = max_frame_bytes
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None

        self._ready = asyncio.Event()
        self._closed = asyncio.Event()
        self._fatal = asyncio.Event()
        self._fatal_reason: str | None = None
        self._last_activity: float | None = None  # set on ready, refreshed by heartbeat
        self._peak_mem_mb: int | None = None
        self._shutdown_id: str | None = None
        self._shutdown_acked = False
        self._executor_version: str | None = None
        self._chromium_version: str | None = None
        # Correlated observe/execute requests awaiting their response.
        self._pending: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}

    @property
    def peak_mem_mb(self) -> int | None:
        return self._peak_mem_mb

    @property
    def shutdown_acked(self) -> bool:
        """True once a correctly correlated shutdown response has been seen."""
        return self._shutdown_acked

    @property
    def fatal_reason(self) -> str | None:
        return self._fatal_reason

    @property
    def executor_version(self) -> str | None:
        return self._executor_version

    @property
    def chromium_version(self) -> str | None:
        return self._chromium_version

    def is_ready(self) -> bool:
        return self._ready.is_set()

    async def start(self) -> None:
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._path)
        self._server = await asyncio.start_unix_server(self._on_connect, path=self._path)
        os.chmod(self._path, 0o600)

    async def _on_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self._writer is not None:
            writer.close()
            return
        self._writer = writer
        self._reader_task = asyncio.create_task(self._read_loop(reader))

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                try:
                    frame = await wire.read_frame(reader, self._max)
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                except wire.FrameError:
                    self._set_fatal("protocol_error")
                    break
                if not self._handle(frame):
                    self._set_fatal("protocol_violation")
                    break
        finally:
            self._closed.set()
            self._fail_pending(ChannelError("runner channel closed"))

    def _set_fatal(self, reason: str) -> None:
        self._fatal_reason = self._fatal_reason or reason
        self._fatal.set()
        self._fail_pending(ChannelError(f"runner channel fatal: {reason}"))

    def _fail_pending(self, exc: Exception) -> None:
        for _method, fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    def _handle(self, frame: dict[str, Any]) -> bool:
        """Return False on an unexpected message (fail closed)."""
        kind, method, params = frame["kind"], frame["method"], frame["params"]
        if kind == "event" and method in _INBOUND_EVENTS:
            if method == "ready":
                self._last_activity = time.monotonic()
                ev = params.get("executor_version")
                cv = params.get("chromium_version")
                self._executor_version = str(ev) if isinstance(ev, str) else None
                self._chromium_version = str(cv) if isinstance(cv, str) else None
                self._ready.set()
            elif method == "heartbeat":
                self._last_activity = time.monotonic()
                mem = params.get("mem_mb")
                if isinstance(mem, int) and mem >= 0:
                    self._peak_mem_mb = (mem if self._peak_mem_mb is None
                                         else max(self._peak_mem_mb, mem))
            else:  # fatal
                reason = params.get("reason")
                self._set_fatal(str(reason) if reason else "fatal")
            return True
        # A response is accepted only when it is correlated to a request we
        # actually sent. An observe/execute response resolves its pending future
        # (exact id, matching method, seen once). The shutdown response keeps its
        # frozen {"ok": true} schema. An unsolicited response, a wrong/duplicate
        # id, or a method mismatch is a protocol violation and fails closed.
        if kind == "response":
            pending = self._pending.pop(frame["id"], None)
            if pending is not None:
                exp_method, fut = pending
                if method != exp_method:
                    return False
                if not fut.done():
                    fut.set_result(params)
                return True
            if method == "shutdown":
                if self._shutdown_id is None or frame["id"] != self._shutdown_id:
                    return False
                if self._shutdown_acked:  # a duplicate is never silently accepted
                    return False
                if params.get("ok") is not True or set(params) != {"ok"}:
                    return False
                self._shutdown_acked = True
                return True
        return False

    async def request(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        """Send a correlated request and await its single response. Raises
        :class:`ChannelError` on timeout, or if the channel closes/goes fatal
        before the response arrives."""
        if method not in _REQUEST_METHODS:
            raise ChannelError(f"unsupported request method: {method}")
        if self._writer is None or self._writer.is_closing():
            raise ChannelError("runner channel not connected")
        if self.has_fatal() or self.is_closed():
            raise ChannelError("runner channel unavailable")
        msg = wire.message("request", method, params)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg["id"]] = (method, fut)
        try:
            self._writer.write(wire.encode(msg))
            await self._writer.drain()
        except (ConnectionError, OSError) as exc:
            self._pending.pop(msg["id"], None)
            raise ChannelError(f"failed to send {method}: {exc}") from exc
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(msg["id"], None)
            raise ChannelError(f"{method} timed out after {timeout}s") from exc

    async def observe(self, timeout: float) -> dict[str, Any]:
        """Request a fresh observation. Returns the response params ``{observation}``."""
        return await self.request("observe", {}, timeout)

    async def execute(
        self, action_id: str, action: dict[str, Any], action_timeout_sec: float, *,
        timeout: float,
    ) -> dict[str, Any]:
        """Request one typed browser action. ``timeout`` bounds the Coordinator's
        wait (set it above ``action_timeout_sec`` so the executor's own bound wins)."""
        return await self.request(
            "execute",
            {"action_id": action_id, "action": action, "timeout_sec": action_timeout_sec},
            timeout,
        )

    async def wait_ready(self, timeout: float) -> bool:
        waits = [asyncio.create_task(e.wait())
                 for e in (self._ready, self._closed, self._fatal)]
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waits:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        return self._ready.is_set() and self._fatal_reason is None

    def seconds_since_activity(self) -> float | None:
        if self._last_activity is None:
            return None
        return time.monotonic() - self._last_activity

    def is_closed(self) -> bool:
        return self._closed.is_set()

    def has_fatal(self) -> bool:
        return self._fatal.is_set()

    async def send_shutdown(self, grace_sec: int) -> None:
        if self._writer is None or self._writer.is_closing():
            return
        msg = wire.message("request", "shutdown", {"grace_sec": grace_sec})
        self._shutdown_id = msg["id"]
        with contextlib.suppress(ConnectionError, OSError):
            self._writer.write(wire.encode(msg))
            await self._writer.drain()

    async def wait_closed(self, timeout: float) -> bool:
        """Wait up to ``timeout`` for the executor to disconnect. True if closed."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._closed.wait(), timeout=timeout)
        return self._closed.is_set()

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await self._writer.wait_closed()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._path)
