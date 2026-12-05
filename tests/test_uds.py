"""UDS wire protocol and executor self-termination."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

import wire
from app.uds import RunnerChannel

REPO_ROOT = Path(__file__).resolve().parent.parent


async def _connect(path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    for _ in range(50):
        try:
            return await asyncio.open_unix_connection(path)
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.02)
    raise AssertionError("socket never appeared")


async def test_ready_heartbeat_fatal(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    reader, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write(wire.encode(wire.message("event", "ready", {})))
    writer.write(wire.encode(wire.message("event", "heartbeat", {"mem_mb": 7})))
    await writer.drain()
    assert await ch.wait_ready(2.0) is True
    await asyncio.sleep(0.05)
    assert ch.peak_mem_mb == 7
    writer.write(wire.encode(wire.message("event", "fatal", {"reason": "boom"})))
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "boom"
    writer.close()
    await ch.close()


async def test_wait_ready_timeout(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    assert await ch.wait_ready(0.2) is False  # nobody connects
    await ch.close()


async def test_oversized_frame_rejected(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), max_frame_bytes=16)
    await ch.start()
    _reader, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write((999).to_bytes(4, "big") + b"x" * 999)  # declares 999 > 16
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "protocol_error"  # fail closed
    writer.close()
    await ch.close()


async def test_truncated_and_bad_json(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    _r, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write((5).to_bytes(4, "big") + b"nojson")  # not valid JSON / wrong len
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.is_closed() or ch.fatal_reason is not None
    writer.close()
    await ch.close()


async def test_shutdown_sent(tmp_path: Path) -> None:
    ch = RunnerChannel(str(tmp_path / "e.sock"), 1 << 20)
    await ch.start()
    reader, writer = await _connect(str(tmp_path / "e.sock"))
    writer.write(wire.encode(wire.message("event", "ready", {})))
    await writer.drain()
    await ch.wait_ready(2.0)
    await ch.send_shutdown(1)
    frame = await asyncio.wait_for(wire.read_frame(reader, 1 << 20), timeout=2.0)
    assert frame["method"] == "shutdown"
    writer.close()
    await ch.close()


@pytest.mark.parametrize("via", ["shutdown", "socket_loss"])
async def test_real_executor_lifecycle(tmp_path: Path, via: str) -> None:
    # Uses the browserless fake executor (tests/fake_executor.py), which speaks the
    # same wire handshake as runner/entrypoint.py. The real Playwright executor
    # needs a browser and is validated by the Debian 12 host acceptance.
    sock = str(tmp_path / "x" / "executor.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    env = dict(os.environ, TASKBWOY_EXECUTOR_SOCK=sock,
               TASKBWOY_HEARTBEAT_SEC="0.2", PYTHONPATH=str(REPO_ROOT))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(REPO_ROOT / "tests" / "fake_executor.py"), "executor", env=env
    )
    try:
        assert await ch.wait_ready(5.0) is True
        assert ch.chromium_version == "fake-chromium/1"
        if via == "shutdown":
            await ch.send_shutdown(1)
        else:
            await ch.close()  # coordinator disappears → executor must self-terminate
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
        assert rc == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await ch.close()
