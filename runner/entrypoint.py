"""TaskBwoy runner executor entrypoint (M4).

Owns Playwright + Chromium and speaks the frozen ``wire`` envelope over the
bind-mounted Unix socket. Sequence: connect → launch the browser (sandbox
ENABLED) → report ``ready`` (with executor + Chromium versions) only once the
browser is operational → serve ``observe``/``execute``/``shutdown`` requests,
emitting periodic ``heartbeat`` events. A browser launch failure or a browser
loss is reported as ``fatal`` and the runner exits — there is NO unsandboxed
fallback. If the Coordinator connection is lost the executor self-terminates, so
a Coordinator crash never leaves an autonomous browser alive. Any unknown or
malformed inbound message fails closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from typing import Any

from browser import EXECUTOR_VERSION, BrowserExecutor, BrowserGoneError  # noqa: I001 (image-local)

import wire

SOCKET_PATH = os.environ.get("TASKBWOY_EXECUTOR_SOCK", "/run/taskbwoy/executor.sock")
HEARTBEAT_INTERVAL_SEC = float(os.environ.get("TASKBWOY_HEARTBEAT_SEC", "5"))
MAX_FRAME_BYTES = int(os.environ.get("TASKBWOY_MAX_FRAME_BYTES", str(8 * 1024 * 1024)))


def _mem_mb() -> int:
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


async def _send(writer: asyncio.StreamWriter, lock: asyncio.Lock, msg: dict[str, Any]) -> None:
    """Serialize all outbound frames (heartbeats and responses share the socket)."""
    async with lock:
        writer.write(wire.encode(msg))
        await writer.drain()


async def _heartbeat_loop(writer: asyncio.StreamWriter, lock: asyncio.Lock) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
        await _send(writer, lock, wire.message("event", "heartbeat", {"mem_mb": _mem_mb()}))


async def _run() -> int:
    try:
        reader, writer = await asyncio.open_unix_connection(SOCKET_PATH)
    except OSError as exc:
        sys.stderr.write(f"executor: cannot connect to {SOCKET_PATH}: {exc}\n")
        return 1

    lock = asyncio.Lock()
    executor = BrowserExecutor()
    try:
        await executor.start()
    except Exception as exc:  # noqa: BLE001 - any launch failure is fatal; no fallback
        sys.stderr.write(f"executor: browser launch failed: {exc}\n")
        with contextlib.suppress(Exception):
            await _send(writer, lock, wire.message(
                "event", "fatal", {"reason": f"browser_launch_failed: {exc}"}))
        writer.close()
        return 1

    await _send(writer, lock, wire.message("event", "ready", {
        "executor_version": EXECUTOR_VERSION,
        "chromium_version": executor.chromium_version,
    }))

    heartbeat = asyncio.create_task(_heartbeat_loop(writer, lock))
    try:
        while True:
            try:
                frame = await wire.read_frame(reader, MAX_FRAME_BYTES)
            except (asyncio.IncompleteReadError, ConnectionError):
                return 0  # Coordinator gone: self-terminate
            except wire.FrameError:
                return 1  # malformed/oversized: fail closed
            if frame["kind"] != "request":
                return 1  # executor only receives requests
            method, params, msg_id = frame["method"], frame["params"], frame["id"]
            if method == "shutdown":
                await executor.shutdown()
                await _send(writer, lock, wire.message(
                    "response", "shutdown", {"ok": True}, msg_id=msg_id))
                return 0
            if method == "observe":
                try:
                    obs = await executor.observe()
                except BrowserGoneError as exc:
                    await _send(writer, lock, wire.message(
                        "event", "fatal", {"reason": f"browser_gone: {exc}"}))
                    return 1
                await _send(writer, lock, wire.message(
                    "response", "observe", {"observation": obs}, msg_id=msg_id))
                continue
            if method == "execute":
                action = params.get("action") if isinstance(params, dict) else None
                timeout_sec = params.get("timeout_sec", 30) if isinstance(params, dict) else 30
                if not isinstance(action, dict):
                    return 1  # malformed execute: fail closed
                try:
                    result = await executor.execute(action, float(timeout_sec))
                    result = await executor.finalize_failure(result)
                except BrowserGoneError as exc:
                    await _send(writer, lock, wire.message(
                        "event", "fatal", {"reason": f"browser_gone: {exc}"}))
                    return 1
                await _send(writer, lock, wire.message(
                    "response", "execute", result, msg_id=msg_id))
                continue
            return 1  # any other/unexpected method: fail closed
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
        with contextlib.suppress(Exception):
            await executor.shutdown()
        writer.close()
        with contextlib.suppress(OSError, ConnectionError):
            await writer.wait_closed()


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "injector":  # M8 per-runner credential injector (separate pod container)
        import injector  # image-local
        return injector.main(args[1:])
    if cmd != "executor":
        sys.stderr.write("usage: entrypoint executor|injector\n")
        return 2
    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:  # pragma: no cover
        return 0


if __name__ == "__main__":
    sys.exit(main())
