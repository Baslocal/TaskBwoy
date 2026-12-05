"""M5 wall-clock origin: tasks.started_at is stamped once on queued → starting,
never overwritten by later transitions, and finished_at stops the clock."""

from __future__ import annotations

from pathlib import Path

from conftest import REAL_MIGRATIONS

from app.db import Database
from app.migrations import run_migrations
from app.state import TaskState
from app.tasks import transition_task_tx

_TS = "2026-01-01T00:00:00.000Z"


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "s.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES('t1','queued',0,'t','i','api','k',?,?)",
            (_TS, _TS))
    return db


def _row(db: Database) -> dict[str, object]:
    r = db.query_one("SELECT started_at, finished_at FROM tasks WHERE id='t1'")
    return {"started_at": r["started_at"], "finished_at": r["finished_at"]}


def test_started_at_lifecycle(tmp_path: Path) -> None:
    db = _db(tmp_path)
    assert _row(db) == {"started_at": None, "finished_at": None}  # queued: no origin yet

    with db.transaction() as c:
        transition_task_tx(c, task_id="t1", to=TaskState.STARTING, reason="provisioning")
    started = _row(db)["started_at"]
    assert started is not None  # stamped on queued -> starting

    with db.transaction() as c:
        transition_task_tx(c, task_id="t1", to=TaskState.RUNNING, reason="initial_observation")
    assert _row(db)["started_at"] == started  # unchanged across starting -> running

    with db.transaction() as c:
        transition_task_tx(c, task_id="t1", to=TaskState.FAILED, reason="give_up")
    end = _row(db)
    assert end["started_at"] == started and end["finished_at"] is not None  # clock stopped
