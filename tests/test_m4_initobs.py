"""M4 initial-observation failure classification and egress fail-closed admission.

Uses the browserless fake executor's env knobs to drive each failure path through
RunnerManager.provision and asserts the task/session land in truthful states.
"""

from __future__ import annotations

from pathlib import Path

from test_runners import FakePodman, _db, _make_task, _manager, _ready_manager

from app.runners import RunnerService


def _state(db: object, tid: str) -> str:
    return db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"]  # type: ignore[attr-defined]


def _reason(db: object, tid: str) -> str | None:
    return db.query_one("SELECT state_reason FROM tasks WHERE id=?", (tid,))["state_reason"]  # type: ignore[attr-defined]


async def test_navigation_failure_fails_task_not_runner_lost(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    fake.exec_env = {"TASKBWOY_FAKE_NAV_FAIL": "1"}  # runner alive, page won't load
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    assert _state(db, tid) == "failed"
    assert _reason(db, tid) == "initial_observation_failed"  # NOT runner_lost
    s = RunnerService(db).get(session.id)
    assert s is not None and s.exit_reason == "spawn_failed" and s.ended_at is not None
    assert fake.pods == {}  # pod removed


async def test_bad_observation_fails_task(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    fake.exec_env = {"TASKBWOY_FAKE_BAD_OBS": "1"}  # succeeded but malformed observation
    mgr = _ready_manager(db, fake)
    await mgr.provision(tid)
    assert _state(db, tid) == "failed"
    assert _reason(db, tid) == "initial_observation_failed"


async def test_browser_loss_during_init_is_runner_lost(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _make_task(db)
    fake = FakePodman()
    fake.exec_env = {"TASKBWOY_FAKE_DIE_ON_EXEC": "1"}  # channel dies mid-action
    mgr = _ready_manager(db, fake)
    session = await mgr.provision(tid)
    assert _state(db, tid) == "failed"
    assert _reason(db, tid) == "runner_lost"
    s = RunnerService(db).get(session.id)
    assert s is not None and s.exit_reason in ("heartbeat_lost", "oom")


async def test_missing_runner_network_is_fail_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    fake.network_ok = False  # the dedicated egress network is absent
    mgr = _manager(db, fake)  # NOT _ready_manager: run the real startup/preflight
    await mgr.startup()
    assert mgr.available is False
    assert mgr.spawn_allowed() is False
    assert mgr.detail is not None and "network" in mgr.detail


async def test_network_present_allows_spawn(tmp_path: Path) -> None:
    db = _db(tmp_path)
    fake = FakePodman()
    fake.network_ok = True
    mgr = _manager(db, fake)
    await mgr.startup()
    assert mgr.available is True and mgr.spawn_allowed() is True
