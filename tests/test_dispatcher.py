"""Dispatcher: claims queued tasks only when spawnable; never fails untouched
queued tasks; never reaches running."""

from __future__ import annotations

from pathlib import Path

from conftest import REAL_MIGRATIONS

from app.db import Database
from app.dispatcher import Dispatcher
from app.migrations import run_migrations
from app.tasks import TaskService, TaskSubmission


class StubManager:
    def __init__(self, available: bool, max_active: int = 1) -> None:
        self._available = available
        self._max = max_active
        self.provisioned: list[str] = []

    @property
    def available(self) -> bool:
        return self._available

    @property
    def active_count(self) -> int:
        return len(self.provisioned)

    def spawn_allowed(self) -> bool:
        return self._available and len(self.provisioned) < self._max

    async def ensure_ready(self) -> None:
        return None

    async def ensure_spawn_prerequisites(self) -> bool:
        # Fresh admission re-check; the stub mirrors its cached spawnability.
        return self.spawn_allowed()

    async def provision(self, task_id: str):  # type: ignore[no-untyped-def]
        self.provisioned.append(task_id)


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "d.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return db


def _queue(db: Database, key: str) -> str:
    svc = TaskService(db, __import__("app.config", fromlist=["BudgetConfig"]).BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=key, targets=["https://github.com/o/r"]))
    return task.id


async def test_claims_when_spawnable(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _queue(db, "a")
    mgr = StubManager(available=True)
    d = Dispatcher(db, mgr)  # type: ignore[arg-type]
    assert await d.run_once() is True
    assert len(mgr.provisioned) == 1


async def test_unhealthy_leaves_queued(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _queue(db, "a")
    mgr = StubManager(available=False)
    d = Dispatcher(db, mgr)  # type: ignore[arg-type]
    assert await d.run_once() is False
    assert mgr.provisioned == []
    # Task untouched — still queued, not failed.
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "queued"


async def test_max_concurrent_enforced(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _queue(db, "a")
    _queue(db, "b")
    mgr = StubManager(available=True, max_active=1)
    d = Dispatcher(db, mgr)  # type: ignore[arg-type]
    assert await d.run_once() is True       # provisions one
    assert await d.run_once() is False      # at capacity
    assert len(mgr.provisioned) == 1


async def test_no_queued_is_noop(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mgr = StubManager(available=True)
    d = Dispatcher(db, mgr)  # type: ignore[arg-type]
    assert await d.run_once() is False
