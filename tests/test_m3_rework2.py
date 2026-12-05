"""M3 Rework 02 regressions: cancellation-safe provision, bounded dispatcher
shutdown, reconcile decoupled from spawnability, strict ExecStopPost ownership,
correlated shutdown-response, stricter envelope, and bounded concurrent stop."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_runners import (
    FakePodman,
    _cfg,
    _db,
    _make_task,
    _manager,
    _ready_manager,
    _st,
)

import wire
from app.config import ShutdownConfig
from app.dispatcher import Dispatcher
from app.runners import RunnerManager, RunnerService, _Active, orphan_cleanup_external
from app.uds import RunnerChannel

REPO_ROOT = Path(__file__).resolve().parent.parent


async def _connect(path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    for _ in range(50):
        try:
            return await asyncio.open_unix_connection(path)
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.02)
    raise AssertionError("socket never appeared")


# -- §7 stricter envelope validation -----------------------------------------


def _valid_envelope() -> dict:  # type: ignore[type-arg]
    return {"v": 1, "id": "0" * 26, "kind": "event", "method": "ready",
            "params": {}, "ts": wire.now_ts()}


def test_valid_envelope_with_ts_passes() -> None:
    assert wire.validate_envelope(_valid_envelope())["ts"].endswith("Z")


def test_envelope_missing_ts_rejected() -> None:
    obj = _valid_envelope()
    del obj["ts"]
    with pytest.raises(wire.FrameError, match="ts"):
        wire.validate_envelope(obj)


@pytest.mark.parametrize("ts", ["", "not-a-ts", "2026-10-07T12:00:00Z", 12345,
                                "2026-10-07 12:00:00.000Z"])
def test_envelope_malformed_ts_rejected(ts: object) -> None:
    obj = _valid_envelope()
    obj["ts"] = ts
    with pytest.raises(wire.FrameError, match="ts"):
        wire.validate_envelope(obj)


def test_envelope_unknown_top_level_key_rejected() -> None:
    obj = _valid_envelope()
    obj["extra"] = 1
    with pytest.raises(wire.FrameError, match="unexpected envelope keys"):
        wire.validate_envelope(obj)


# -- §6 correlated shutdown response ------------------------------------------


@pytest.mark.parametrize("via", ["shutdown"])
async def test_real_executor_shutdown_ack_correlated(tmp_path: Path, via: str) -> None:
    sock = str(tmp_path / "x" / "executor.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    env = dict(os.environ, TASKBWOY_EXECUTOR_SOCK=sock,
               TASKBWOY_HEARTBEAT_SEC="0.2", PYTHONPATH=str(REPO_ROOT))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(REPO_ROOT / "tests" / "fake_executor.py"), "executor", env=env)
    try:
        assert await ch.wait_ready(5.0) is True
        await ch.send_shutdown(1)
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
        assert rc == 0
        for _ in range(50):
            if ch.shutdown_acked or ch.has_fatal():
                break
            await asyncio.sleep(0.02)
        assert ch.shutdown_acked is True
        assert ch.fatal_reason is None  # a correctly correlated ack is not a violation
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await ch.close()


async def _ready_client(tmp_path: Path) -> tuple[RunnerChannel, asyncio.StreamReader,
                                                 asyncio.StreamWriter]:
    sock = str(tmp_path / "e.sock")
    ch = RunnerChannel(sock, 1 << 20)
    await ch.start()
    reader, writer = await _connect(sock)
    writer.write(wire.encode(wire.message("event", "ready", {})))
    await writer.drain()
    assert await ch.wait_ready(2.0) is True
    return ch, reader, writer


async def test_unsolicited_shutdown_response_fails_closed(tmp_path: Path) -> None:
    ch, _r, writer = await _ready_client(tmp_path)
    # No shutdown was ever requested → any shutdown response is unsolicited.
    writer.write(wire.encode(wire.message("response", "shutdown", {"ok": True})))
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "protocol_violation"
    assert ch.shutdown_acked is False
    writer.close()
    await ch.close()


async def test_wrong_id_shutdown_response_fails_closed(tmp_path: Path) -> None:
    ch, reader, writer = await _ready_client(tmp_path)
    await ch.send_shutdown(1)
    await asyncio.wait_for(wire.read_frame(reader, 1 << 20), timeout=2.0)  # the request
    writer.write(wire.encode(wire.message("response", "shutdown", {"ok": True})))  # new id
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "protocol_violation"
    assert ch.shutdown_acked is False
    writer.close()
    await ch.close()


@pytest.mark.parametrize("params", [{}, {"ok": False}, {"ok": True, "extra": 1}])
async def test_malformed_shutdown_params_fail_closed(tmp_path: Path, params: dict) -> None:  # type: ignore[type-arg]
    ch, reader, writer = await _ready_client(tmp_path)
    await ch.send_shutdown(1)
    req = await asyncio.wait_for(wire.read_frame(reader, 1 << 20), timeout=2.0)
    writer.write(wire.encode(wire.message("response", "shutdown", params, msg_id=req["id"])))
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.fatal_reason == "protocol_violation"
    assert ch.shutdown_acked is False
    writer.close()
    await ch.close()


async def test_duplicate_shutdown_response_fails_closed(tmp_path: Path) -> None:
    ch, reader, writer = await _ready_client(tmp_path)
    await ch.send_shutdown(1)
    req = await asyncio.wait_for(wire.read_frame(reader, 1 << 20), timeout=2.0)
    ack = wire.encode(wire.message("response", "shutdown", {"ok": True}, msg_id=req["id"]))
    writer.write(ack)   # accepted exactly once
    writer.write(ack)   # duplicate → not silently accepted
    await writer.drain()
    await asyncio.sleep(0.05)
    assert ch.shutdown_acked is True             # the first was honoured
    assert ch.fatal_reason == "protocol_violation"  # the duplicate failed closed
    writer.close()
    await ch.close()


# -- §2 cancellation-safe provision -------------------------------------------


async def _provision_in_flight(mgr: RunnerManager, tid: str, fake: FakePodman) -> asyncio.Task:  # type: ignore[type-arg]
    prov = asyncio.create_task(mgr.provision(tid))
    for _ in range(200):  # wait until the pod exists (provision is now in wait_ready)
        await asyncio.sleep(0.02)
        if fake.pods:
            return prov
    prov.cancel()
    raise AssertionError("provision never created a pod")


async def test_provision_cancellation_compensates(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman(ready=False)  # executor never readies → provision waits
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30))
    prov = await _provision_in_flight(mgr, tid, fake)
    prov.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prov
    # Invariant restored: pod confirmed gone, session closed, task aborted/shutdown,
    # nothing tracked, spawning still allowed (clean compensation).
    assert fake.pods == {}
    assert _st(db, tid) == "aborted"
    assert db.query_one("SELECT state_reason FROM tasks WHERE id=?", (tid,))["state_reason"] \
        == "shutdown"
    assert mgr.active_count == 0
    assert RunnerService(db).active_for_task(tid) is None


async def test_provision_cancellation_unconfirmed_leaves_open(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman(ready=False)
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30))
    prov = await _provision_in_flight(mgr, tid, fake)
    fake.remove_fails = True  # cleanup cannot be confirmed during cancellation
    prov.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prov
    # Never a vanished session over a possibly-live pod: session open, task
    # non-terminal, spawning disabled so reconcile retries.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"
    assert mgr.spawn_allowed() is False
    fake.remove_fails = False  # let teardown remove the (processless) pod cleanly


# -- §3 bounded dispatcher shutdown during in-flight provision ----------------


async def test_dispatcher_stop_bounds_inflight_provision(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)  # a queued task the dispatcher will claim
    fake = FakePodman(ready=False)
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30))
    disp = Dispatcher(db, mgr, poll_sec=0.05)
    loop_task = asyncio.create_task(disp.loop())
    for _ in range(200):
        await asyncio.sleep(0.02)
        if fake.pods:
            break
    assert fake.pods, "dispatcher never began provisioning"
    disp.stop()
    # Must finish well inside ready_timeout (30s): the in-flight provision is
    # cancelled and compensated, not waited out.
    await asyncio.wait_for(loop_task, timeout=5.0)
    assert fake.pods == {}
    assert _st(db, tid) == "aborted"


# -- §4 reconcile decoupled from image/runtime spawnability -------------------


class _NoImagePodman(FakePodman):
    async def image_exists(self, image_ref: str, timeout: float = 10.0) -> bool:
        return False


async def test_reconcile_runs_even_when_image_missing(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = _NoImagePodman()
    mgr = _manager(db, fake)
    # Simulate a prior run that left an open session + its owned live pod.
    session = RunnerService(db).provision_intent(tid)
    fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                   "taskbwoy.runner_id": session.id,
                                   "taskbwoy.task_id": tid}
    await mgr.startup()
    # Reconciliation happened although the configured image is absent...
    assert session.pod_name not in fake.pods
    assert _st(db, tid) == "aborted"
    assert mgr._podman_ok is True  # type: ignore[attr-defined]
    # ...but spawning stays disabled because the image is missing.
    assert mgr.available is False and mgr.spawn_allowed() is False


# -- §5 strict ExecStopPost ownership -----------------------------------------


async def test_orphan_cleanup_requires_full_ownership() -> None:
    fake = FakePodman()
    fake.pods = {
        "tb-good": {"taskbwoy.managed": "true", "taskbwoy.runner_id": "good",
                    "taskbwoy.task_id": "t"},
        "tb-notask": {"taskbwoy.managed": "true", "taskbwoy.runner_id": "notask"},
        "tb-norunner": {"taskbwoy.managed": "true", "taskbwoy.task_id": "t"},
        "tb-other": {"taskbwoy.managed": "true", "taskbwoy.runner_id": "x",
                     "taskbwoy.task_id": "t"},  # name != tb-x → mismatch
        "tb-unmanaged": {"taskbwoy.runner_id": "u", "taskbwoy.task_id": "t"},  # not listed
    }
    removed = await orphan_cleanup_external(fake)  # type: ignore[arg-type]
    assert removed == 1
    assert set(fake.pods) == {"tb-notask", "tb-norunner", "tb-other", "tb-unmanaged"}


async def test_orphan_cleanup_unconfirmed_not_counted() -> None:
    fake = FakePodman()
    fake.pods = {"tb-good": {"taskbwoy.managed": "true", "taskbwoy.runner_id": "good",
                             "taskbwoy.task_id": "t"}}
    fake.remove_fails = True  # removal raises → never counted, pod left in place
    assert await orphan_cleanup_external(fake) == 0  # type: ignore[arg-type]
    assert "tb-good" in fake.pods


# -- §8 grace bound + bounded concurrent stop_all -----------------------------


def test_runner_grace_upper_bound() -> None:
    ShutdownConfig(http_drain_sec=30, runner_grace_sec=30)  # at the combined bound (sum 60): ok
    with pytest.raises(ValidationError):
        ShutdownConfig(runner_grace_sec=31)  # above the final 30s grace bound
    with pytest.raises(ValidationError):
        ShutdownConfig(http_drain_sec=40, runner_grace_sec=30)  # sum 70 > combined bound 60


class _SlowChannel:
    """A channel whose executor ignores shutdown: wait_closed burns the whole
    grace window. Used to prove stop_all waits ONE window for N runners."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        await asyncio.sleep(timeout)
        return False

    async def close(self) -> None:
        return None


async def test_stop_all_waits_single_grace_window(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    mgr = _manager(db, fake, _cfg(max_concurrent=3))  # ShutdownConfig grace = 1s
    mgr._available = True  # type: ignore[attr-defined]
    svc = RunnerService(db)
    for key in ("a", "b", "c"):
        tid = _make_task(db, key)
        session = svc.provision_intent(tid)
        fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                       "taskbwoy.runner_id": session.id,
                                       "taskbwoy.task_id": tid}
        mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
            channel=_SlowChannel(), task_id=tid, pod_name=session.pod_name, monitor=None)
    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start
    assert clean is True
    # Three runners, 1s grace each. Concurrent ≈ 1s; serial would be ≈ 3s.
    assert elapsed < 2.0, f"stop_all took {elapsed:.2f}s (expected ~1 grace window)"
    assert fake.pods == {}
    for key in ("a", "b", "c"):
        assert db.query_one("SELECT state FROM tasks t JOIN runner_sessions r ON r.task_id=t.id "
                            "WHERE t.submission_key=?", (key,))["state"] == "aborted"
