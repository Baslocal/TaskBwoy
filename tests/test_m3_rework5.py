"""M3 Rework 05 regressions: the THREE remaining shutdown awaits (monitor
cancellation, Phase-A shutdown send, Phase-D channel close) must consume the one
shared runner-shutdown deadline, and the end-of-budget cancellation/reaping must
fit inside a reserve carved OUT of that same budget."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from test_runners import FakePodman, _cfg, _db, _make_task, _manager, _st

import app.runners as runners_mod
from app.podman import PodmanError
from app.runners import RunnerService, _Active

# -- channels with a deliberately slow phase ----------------------------------


class _SlowSendChannel:
    """send_shutdown blocks ~1s; everything else is instant."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        await asyncio.sleep(1.0)

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        return None


class _SlowCloseChannel:
    """close blocks ~1s; send/wait are instant."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        await asyncio.sleep(1.0)


class _FastChannel:
    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        return None


def _seed(db, mgr, fake, key: str, channel, *, monitor=None):  # type: ignore[no-untyped-def]
    svc = RunnerService(db)
    tid = _make_task(db, key)
    session = svc.provision_intent(tid)
    fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                   "taskbwoy.runner_id": session.id,
                                   "taskbwoy.task_id": tid}
    mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
        channel=channel, task_id=tid, pod_name=session.pod_name, monitor=monitor)
    return session, tid


def _ready(db, fake, cfg=None):  # type: ignore[no-untyped-def]
    mgr = _manager(db, fake, cfg or _cfg())
    mgr._available = True  # type: ignore[attr-defined]
    return mgr


# -- Test A — slow shutdown send is bounded -----------------------------------


async def test_slow_shutdown_send_bounded(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.2)
    db = _db(tmp_path)
    fake = FakePodman()
    mgr = _ready(db, fake)
    _session, tid = _seed(db, mgr, fake, "a", _SlowSendChannel())
    mgr.begin_shutdown()

    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    assert elapsed < 0.6, f"stop_all took {elapsed:.2f}s (send should be bounded, not ~1s)"
    assert clean is False
    # No budget was left for forced removal → session not falsely closed.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"


# -- Test B — slow channel close is bounded -----------------------------------


async def test_slow_channel_close_bounded(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.2)
    db = _db(tmp_path)
    fake = FakePodman()  # pod removal is instant → absence established quickly
    mgr = _ready(db, fake)
    _session, _tid = _seed(db, mgr, fake, "b", _SlowCloseChannel())
    mgr.begin_shutdown()

    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    assert elapsed < 0.6, f"stop_all took {elapsed:.2f}s (channel close must not block ~1s)"
    # Local teardown was cut by the deadline → cannot report a clean runner shutdown.
    assert clean is False


# -- Test C — slow monitor cancellation is bounded ----------------------------


async def test_slow_monitor_cancel_bounded(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.2)
    db = _db(tmp_path)
    fake = FakePodman()
    mgr = _ready(db, fake)

    async def _stubborn() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)  # ignores the cancel for a while
            raise

    monitor = asyncio.ensure_future(_stubborn())
    _session, tid = _seed(db, mgr, fake, "c", _FastChannel(), monitor=monitor)
    mgr.begin_shutdown()

    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    assert elapsed < 0.6, f"stop_all took {elapsed:.2f}s (monitor cancel must not extend it)"
    assert clean is False
    # Conservative: budget spent on the stuck monitor → removal unconfirmed, open.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"
    monitor.cancel()
    with pytest.raises((asyncio.CancelledError, Exception)):
        await monitor


# -- Test D — reap reserve: a live Podman child is reaped within the budget ---


async def test_reap_reserve_within_budget(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.4)
    created: list = []  # type: ignore[type-arg]
    real = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):  # type: ignore[no-untyped-def]
        proc = await real(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    class _RealChildRemovePodman(FakePodman):
        async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
            from app.podman import _default_run  # noqa: PLC0415
            # A real long-lived child; the forced-removal deadline will cut this
            # off and _default_run must kill+reap it within the reserve.
            await _default_run([sys.executable, "-c", "import time; time.sleep(300)"],
                               timeout=60.0)

    db = _db(tmp_path)
    fake = _RealChildRemovePodman()
    mgr = _ready(db, fake)
    _session, tid = _seed(db, mgr, fake, "d", _FastChannel())
    mgr.begin_shutdown()

    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start

    assert created, "pod_remove never spawned its child"
    pid = created[0].pid
    assert elapsed < 1.0, f"runner shutdown took {elapsed:.2f}s (reserve is inside the budget)"
    # The child was killed and reaped within the reserve...
    assert created[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    # ...and a timeout is NEVER confirmed absence.
    assert clean is False
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"


# -- Test E — Rework 04 (one shared provision + runner deadline) preserved ----


def test_rework04_shared_deadline_regression_present() -> None:
    import test_m3_rework4 as r4  # noqa: PLC0415

    assert hasattr(r4, "test_shared_deadline_covers_provision_and_runners")
    assert hasattr(r4, "test_provision_consuming_budget_starves_stop_all")


# -- guard: error is never absence (preserved) --------------------------------


async def test_podman_error_not_absence_under_bounds(tmp_path: Path) -> None:
    """A standalone stop_all (no shutdown deadline) with a failing remove still
    treats the result as unconfirmed, not absence."""
    db = _db(tmp_path)

    class _FailRemove(FakePodman):
        async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
            raise PodmanError("rm failed")

    fake = _FailRemove()
    mgr = _ready(db, fake)
    _session, tid = _seed(db, mgr, fake, "e", _FastChannel())
    clean = await mgr.stop_all("shutdown")  # no begin_shutdown → standalone bound
    assert clean is False
    assert RunnerService(db).active_for_task(tid) is not None
