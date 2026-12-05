"""M3 Rework 04 regressions: ONE shared runner-shutdown deadline covering BOTH
in-flight provision cancellation/settlement and stop_all — never two private
windows — plus the lifecycle clean-stop truth on deadline expiry."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

from test_runners import FakePodman, _cfg, _db, _make_task, _ready_manager, _st

import app.runners as runners_mod
from app.runners import RunnerService, _Active

# -- controllable fakes -------------------------------------------------------


class _HangAllRemovePodman(FakePodman):
    """Every pod_remove hangs until cancelled (only the deadline ends it)."""

    def __init__(self) -> None:
        super().__init__(ready=False)

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        await asyncio.sleep(3600)


class _SelectiveHangPodman(FakePodman):
    """pod_remove hangs only for pod names in ``hang``; others remove instantly."""

    def __init__(self) -> None:
        super().__init__(ready=False)
        self.hang: set[str] = set()

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        if pod_name in self.hang:
            await asyncio.sleep(3600)
        await super().pod_remove(pod_name)


class _FastChannel:
    """An already-ready runner whose executor exits at once on shutdown."""

    def __init__(self) -> None:
        self.peak_mem_mb: int | None = None

    async def send_shutdown(self, grace_sec: int) -> None:
        return None

    async def wait_closed(self, timeout: float) -> bool:
        return True

    async def close(self) -> None:
        return None


def _seed_existing(db, mgr, fake, key: str):  # type: ignore[no-untyped-def]
    """Seed one already-ready active runner (DB session + owned pod + _active)."""
    svc = RunnerService(db)
    tid = _make_task(db, key)
    session = svc.provision_intent(tid)
    fake.pods[session.pod_name] = {"taskbwoy.managed": "true",
                                   "taskbwoy.runner_id": session.id,
                                   "taskbwoy.task_id": tid}
    mgr._active[session.id] = _Active(  # type: ignore[attr-defined]
        channel=_FastChannel(), task_id=tid, pod_name=session.pod_name, monitor=None)
    return session, tid


async def _start_provision(mgr, db, key: str, fake):  # type: ignore[no-untyped-def]
    """Start a provision and return (task, pod_name) once its pod exists (it is
    then parked in wait_ready — ready=False — like a provision in flight)."""
    before = set(fake.pods)
    task = asyncio.create_task(mgr.provision(_make_task(db, key)))
    for _ in range(400):
        await asyncio.sleep(0.01)
        new = set(fake.pods) - before
        if new:
            return task, new.pop()
    task.cancel()
    raise AssertionError("provision pod never created")


async def _runner_shutdown(mgr, prov_task) -> bool:  # type: ignore[no-untyped-def]
    """Mirror the lifecycle runner-shutdown block: arm the ONE shared deadline,
    cancel+settle the in-flight provision, then stop_all — all one budget."""
    mgr.begin_shutdown()
    prov_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await prov_task
    return await mgr.stop_all("shutdown")


def _ended_at(db, pod_name: str):  # type: ignore[no-untyped-def]
    return db.query_one("SELECT ended_at FROM runner_sessions WHERE pod_name=?",
                        (pod_name,))["ended_at"]


# -- Test A — in-flight provision + existing runner share ONE deadline --------


async def test_shared_deadline_covers_provision_and_runners(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.6)
    db = _db(tmp_path)
    fake = _HangAllRemovePodman()  # every removal hangs → only the deadline ends shutdown
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30, max_concurrent=3))
    _existing_s, existing_tid = _seed_existing(db, mgr, fake, "existing")
    prov_task, prov_pod = await _start_provision(mgr, db, "prov", fake)

    start = time.monotonic()
    clean = await _runner_shutdown(mgr, prov_task)
    elapsed = time.monotonic() - start

    assert clean is False
    # ONE shared budget: bounded by ~one deadline, NOT settlement window + a fresh
    # stop_all window (and certainly not the 3600s hang).
    assert elapsed < 1.3, f"runner shutdown took {elapsed:.2f}s (expected ~one 0.6s deadline)"
    # Nothing could be confirmed gone → everything stays open, non-terminal.
    assert RunnerService(db).active_for_task(existing_tid) is not None
    assert _ended_at(db, prov_pod) is None
    assert mgr.available is False


# -- Test B — provision consumes the budget; stop_all gets no fresh window ----


async def test_provision_consuming_budget_starves_stop_all(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 0.6)
    db = _db(tmp_path)
    fake = _SelectiveHangPodman()
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30, max_concurrent=3))
    _existing_s, existing_tid = _seed_existing(db, mgr, fake, "existing")  # removable FAST
    prov_task, prov_pod = await _start_provision(mgr, db, "prov", fake)
    fake.hang.add(prov_pod)  # provision settlement will eat the whole shared budget

    start = time.monotonic()
    clean = await _runner_shutdown(mgr, prov_task)
    elapsed = time.monotonic() - start

    assert clean is False
    assert elapsed < 1.3
    # stop_all did NOT receive a fresh window: the fast-removable existing runner
    # is still OPEN and non-terminal because the shared budget was already spent.
    assert RunnerService(db).active_for_task(existing_tid) is not None
    assert _st(db, existing_tid) == "starting"
    assert _ended_at(db, prov_pod) is None


# -- Test C — everything settles inside the budget → clean --------------------


async def test_shared_deadline_all_settle_clean(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(runners_mod, "_RUNNER_SHUTDOWN_DEADLINE_SEC", 5.0)
    db = _db(tmp_path)
    fake = FakePodman(ready=False)  # instant removal
    mgr = _ready_manager(db, fake, _cfg(ready_timeout_sec=30, max_concurrent=3))
    _existing_s, existing_tid = _seed_existing(db, mgr, fake, "existing")
    prov_task, prov_pod = await _start_provision(mgr, db, "prov", fake)

    clean = await _runner_shutdown(mgr, prov_task)

    assert clean is True
    assert fake.pods == {}
    assert RunnerService(db).active_for_task(existing_tid) is None
    assert _st(db, existing_tid) == "aborted"
    assert _ended_at(db, prov_pod) is not None


# -- Test D — lifecycle clean-stop truth on deadline expiry -------------------


async def test_lifecycle_not_clean_on_deadline_expiry(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_m3_rework import _lifecycle_config, _state_for

    from app.db import Database
    from app.lifecycle import create_app

    state, run_id = _state_for(tmp_path)

    async def ok_startup(self) -> None:  # type: ignore[no-untyped-def]
        self._available = False  # degraded is fine for readiness

    async def deadline_stop_all(self, reason):  # type: ignore[no-untyped-def]
        return False  # shared runner deadline expired → cleanup not confirmed

    monkeypatch.setattr(runners_mod.RunnerManager, "startup", ok_startup)
    monkeypatch.setattr(runners_mod.RunnerManager, "stop_all", deadline_stop_all)
    app = create_app(state, _lifecycle_config(tmp_path))
    async with app.router.lifespan_context(app):
        pass  # exit triggers shutdown; stop_all reports not-clean

    assert state.clean_shutdown is False
    verify = Database(str(tmp_path / "r.db"), busy_timeout_ms=1000)
    verify.open()
    assert verify.query_one("SELECT clean_stop_at FROM service_runs WHERE id=?",
                            (run_id,))["clean_stop_at"] is None
    verify.close()


# -- Test E — subprocess cancellation/reaping is preserved --------------------
# The Rework 03 real-child regression (tests/test_m3_rework3.py::
# test_default_run_cancellation_reaps_child) remains the authoritative proof that
# a cancelled Podman command kills and reaps its child. The shared-deadline path
# reaches it: when the deadline expires mid-removal, _settle / _force_remove_all
# cancel the in-flight _verify_and_remove, whose podman._default_run reaps the
# subprocess. Re-asserted here at module level so this pass fails if that test
# is lost.
def test_subprocess_reap_regression_present() -> None:
    import test_m3_rework3 as r3  # noqa: PLC0415

    assert hasattr(r3, "test_default_run_cancellation_reaps_child")
