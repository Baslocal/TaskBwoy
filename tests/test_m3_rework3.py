"""M3 Rework 03 regressions: cancellation safety across ALL post-Transaction-A
provisioning (including during compensation), Podman subprocess reaping on
cancellation, concurrent + globally deadline-bounded external shutdown cleanup,
and the final config bounds."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_runners import FakePodman, _cfg, _db, _make_task, _manager, _ready_manager, _st

import app.runners as runners_mod
from app.config import ShutdownConfig
from app.podman import PodmanError, _default_run
from app.runners import RunnerService, _Active

REPO_ROOT = Path(__file__).resolve().parent.parent


# -- controllable fake Podmans -----------------------------------------------


class _BlockingRemovePodman(FakePodman):
    """pod_remove blocks on an event; then either succeeds or raises. Lets a test
    cancel a provision while compensation is awaiting removal."""

    def __init__(self, *, fail_after_unblock: bool = False) -> None:
        super().__init__(ready=False)  # executor never readies → provision waits
        self.remove_started = asyncio.Event()
        self.allow_remove = asyncio.Event()
        self.fail_after_unblock = fail_after_unblock

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        self.remove_started.set()
        await self.allow_remove.wait()
        if self.fail_after_unblock:
            raise PodmanError("rm failed")
        await super().pod_remove(pod_name)


class _DelayRemovePodman(FakePodman):
    """pod_remove takes a fixed delay — used to show removal runs concurrently."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self._delay = delay

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        await asyncio.sleep(self._delay)
        await super().pod_remove(pod_name)


class _HangingRemovePodman(FakePodman):
    """pod_remove never returns on its own — only cancellation ends it."""

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        await asyncio.sleep(3600)


class _FastChannel:
    """An executor that exits immediately on shutdown (wait_closed returns at once)."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        return None


async def _provision_until_removing(mgr, tid: str, fake) -> asyncio.Task:  # type: ignore[no-untyped-def, type-arg]
    """Start provision; return the task once compensation is blocked inside
    pod_remove (ready_timeout fired → _fail_after_pod → _compensate)."""
    prov = asyncio.create_task(mgr.provision(tid))
    await asyncio.wait_for(fake.remove_started.wait(), timeout=5.0)
    return prov


# -- §6A cancellation during failure compensation (removal eventually confirmed)


async def test_cancel_during_compensation_confirms_removal(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = _BlockingRemovePodman()
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=1))  # quick ready-timeout
    prov = await _provision_until_removing(mgr, tid, fake)
    prov.cancel()                      # cancel WHILE compensation awaits removal
    await asyncio.sleep(0.05)
    assert not prov.done()             # compensation is shielded; still settling
    fake.allow_remove.set()            # let removal complete
    with pytest.raises(asyncio.CancelledError):
        await prov
    # Invariant A: pod confirmed gone, session closed, task terminal, nothing tracked.
    assert fake.pods == {}
    assert _st(db, tid) == "failed"    # ready-timeout settles the task FAILED
    assert mgr.active_count == 0
    assert RunnerService(db).active_for_task(tid) is None


# -- §6A/B compensation remains unconfirmed; repeated cancellation ------------


async def test_cancel_during_compensation_unconfirmed_leaves_open(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = _BlockingRemovePodman(fail_after_unblock=True)
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=1))
    prov = await _provision_until_removing(mgr, tid, fake)
    prov.cancel()
    prov.cancel()                      # §6B: repeated cancellation must not break it
    await asyncio.sleep(0.05)
    fake.allow_remove.set()            # removal now raises → unconfirmed
    with pytest.raises(asyncio.CancelledError):
        await prov
    # Invariant B: session open, task non-terminal, NOT spawnable, pod still present.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"
    assert mgr.spawn_allowed() is False
    assert mgr.available is False
    assert fake.pods != {}


async def test_repeated_cancellation_while_compensating_holds_invariant(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = _BlockingRemovePodman()
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=1))
    prov = await _provision_until_removing(mgr, tid, fake)
    for _ in range(5):                 # hammer cancellation during shielded settlement
        prov.cancel()
        await asyncio.sleep(0.01)
    assert not prov.done()             # settlement is shielded; repeated cancels don't tear it
    fake.allow_remove.set()
    with pytest.raises(asyncio.CancelledError):
        await prov
    # After settlement completes: safe terminal state, never spawnable-over-live-pod.
    assert fake.pods == {}
    assert _st(db, tid) == "failed"
    assert mgr.active_count == 0
    assert RunnerService(db).active_for_task(tid) is None


# -- §6C Podman subprocess cancellation reaps the child -----------------------


async def test_default_run_cancellation_reaps_child(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list = []  # type: ignore[type-arg]
    real = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):  # type: ignore[no-untyped-def]
        proc = await real(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    # A harmless long-lived child; no Podman required, no shell.
    task = asyncio.create_task(_default_run([sys.executable, "-c",
                                             "import time; time.sleep(300)"], timeout=30.0))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if created:
            break
    assert created, "child process never started"
    pid = created[0].pid
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The coroutine reaped the child before propagating: returncode set, PID gone.
    assert created[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# -- §6D concurrent external removal ------------------------------------------


def _seed_sessions(db, mgr, fake, keys: tuple[str, ...]) -> None:  # type: ignore[no-untyped-def]
    svc = RunnerService(db)
    for key in keys:
        tid = _make_task(db, key)
        session = svc.provision_intent(tid)
        fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                       "taskbwoy.runner_id": session.id,
                                       "taskbwoy.task_id": tid}
        mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
            channel=_FastChannel(), task_id=tid, pod_name=session.pod_name, monitor=None)


async def test_external_removal_is_concurrent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = _DelayRemovePodman(delay=0.4)
    mgr = _manager(db, fake, _cfg(max_concurrent=3))
    mgr._available = True  # type: ignore[attr-defined]
    _seed_sessions(db, mgr, fake, ("a", "b", "c"))
    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start
    assert clean is True
    # Three 0.4s removals concurrently ≈ 0.4s; serial would be ≈ 1.2s.
    assert elapsed < 1.0, f"removal took {elapsed:.2f}s (expected ~one 0.4s window)"
    assert fake.pods == {}


# -- §6E forced-cleanup deadline ----------------------------------------------


async def test_forced_cleanup_deadline_leaves_session_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runners_mod, "_FORCED_CLEANUP_DEADLINE_SEC", 0.3)
    db = _db(tmp_path)
    fake = _HangingRemovePodman()
    mgr = _manager(db, fake, _cfg(max_concurrent=1))
    mgr._available = True  # type: ignore[attr-defined]
    _seed_sessions(db, mgr, fake, ("a",))
    tid = db.query_one("SELECT task_id FROM runner_sessions LIMIT 1")["task_id"]
    start = time.monotonic()
    clean = await mgr.stop_all("shutdown")
    elapsed = time.monotonic() - start
    # Bounded by the deadline, not the 3600s hang.
    assert clean is False
    assert elapsed < 2.0, f"stop_all took {elapsed:.2f}s (expected ~deadline 0.3s)"
    # Session open, task non-terminal, subsystem not spawnable → shutdown not clean.
    assert RunnerService(db).active_for_task(tid) is not None
    assert _st(db, tid) == "starting"
    assert mgr.available is False


# -- §6F final config bounds --------------------------------------------------


def test_final_config_bounds() -> None:
    ShutdownConfig(http_drain_sec=30, runner_grace_sec=30)   # sum 60: at the combined bound
    with pytest.raises(ValidationError):
        ShutdownConfig(runner_grace_sec=31)                   # grace above 30
    with pytest.raises(ValidationError):
        ShutdownConfig(http_drain_sec=40, runner_grace_sec=30)  # sum 70 > 60
