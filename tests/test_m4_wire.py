"""M4 UDS channel: observe/execute request-response correlation and fail-closed."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

import wire
from app.uds import ChannelError, RunnerChannel

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE = REPO_ROOT / "tests" / "fake_executor.py"


def _pending_channel() -> tuple[RunnerChannel, str, asyncio.Future[dict]]:
    ch = RunnerChannel("/tmp/unused.sock", 1 << 20)
    fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
    mid = wire.new_id()
    ch._pending[mid] = ("execute", fut)  # type: ignore[attr-defined]
    return ch, mid, fut


def _frame(kind: str, method: str, mid: str, params: dict | None = None) -> dict:
    return wire.message(kind, method, params or {}, msg_id=mid)


async def test_correlated_response_resolves() -> None:
    ch, mid, fut = _pending_channel()
    assert ch._handle(_frame("response", "execute", mid, {"status": "succeeded"})) is True  # type: ignore[attr-defined]
    assert fut.result() == {"status": "succeeded"}


async def test_method_mismatch_fails_closed() -> None:
    ch, mid, fut = _pending_channel()
    # response id matches a pending "execute" but method says "observe" → fail closed
    assert ch._handle(_frame("response", "observe", mid, {})) is False  # type: ignore[attr-defined]


async def test_uncorrelated_response_fails_closed() -> None:
    ch, _mid, _fut = _pending_channel()
    assert ch._handle(_frame("response", "execute", wire.new_id(), {})) is False  # type: ignore[attr-defined]


async def test_duplicate_response_fails_closed() -> None:
    ch, mid, fut = _pending_channel()
    assert ch._handle(_frame("response", "execute", mid, {"ok": 1})) is True  # type: ignore[attr-defined]
    # the pending entry is consumed; a second response with the same id is uncorrelated
    assert ch._handle(_frame("response", "execute", mid, {"ok": 1})) is False  # type: ignore[attr-defined]


async def test_fail_pending_on_close() -> None:
    ch, _mid, fut = _pending_channel()
    ch._fail_pending(ChannelError("closed"))  # type: ignore[attr-defined]
    with pytest.raises(ChannelError):
        fut.result()


async def test_request_when_not_connected_raises() -> None:
    ch = RunnerChannel("/tmp/unused.sock", 1 << 20)
    with pytest.raises(ChannelError):
        await ch.request("observe", {}, timeout=1.0)


async def test_request_rejects_unknown_method() -> None:
    ch = RunnerChannel("/tmp/unused.sock", 1 << 20)
    with pytest.raises(ChannelError):
        await ch.request("eval", {}, timeout=1.0)


async def test_execute_and_observe_happy_path(tmp_path: Path) -> None:
    sock = str(tmp_path / "x" / "executor.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    env = dict(os.environ, TASKBWOY_EXECUTOR_SOCK=sock,
               TASKBWOY_HEARTBEAT_SEC="5", PYTHONPATH=str(REPO_ROOT))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(FAKE), "executor", env=env)
    try:
        assert await ch.wait_ready(5.0) is True
        resp = await ch.execute("act1", {"type": "navigate", "url": "https://example.com/"},
                                5.0, timeout=10.0)
        assert resp["status"] == "succeeded"
        assert resp["final_url"] == "https://example.com/"
        assert isinstance(resp["observation"], dict)
        obs = await ch.observe(10.0)
        assert isinstance(obs["observation"], dict)
        await ch.send_shutdown(1)
        assert await asyncio.wait_for(proc.wait(), timeout=5.0) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await ch.close()
