"""M9 operational lockdown: the durable flag + audit, idempotency, restart-safe
reads, intake refusal, dispatcher admission gating (queued stays queued),
unlock token re-verification, and the system routes with stop_all reuse.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import (
    REAL_MIGRATIONS,
    TEST_API_TOKEN,
    TEST_UI_SESSION_KEY,
    auth_headers,
    seed_operator,
)
from fastapi.testclient import TestClient

from app import lockdown
from app.config import BudgetConfig, Config
from app.db import Database
from app.dispatcher import Dispatcher
from app.errors import LockdownActive
from app.health import AppState
from app.lifecycle import create_app
from app.migrations import run_migrations
from app.tasks import TaskService, TaskSubmission


def _db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "l.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    seed_operator(db)
    return db


def _queue(db: Database, key: str) -> str:
    svc = TaskService(db, BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=key, targets=["https://example.com/"]))
    return task.id


def _events(db: Database, event_type: str) -> list[dict[str, object]]:
    import json
    return [json.loads(r["payload_json"])
            for r in db.query_all("SELECT payload_json FROM audit_events WHERE event_type=?",
                                  (event_type,))]


def test_set_lockdown_audits_and_idempotent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    assert lockdown.is_locked(db) is False
    assert lockdown.set_lockdown(db, locked=True, reason="manual", actor="operator") is True
    assert lockdown.is_locked(db) is True
    assert _events(db, "lockdown_entered") == [{"reason": "manual"}]
    # Idempotent: already locked -> no change, no duplicate audit event.
    assert lockdown.set_lockdown(db, locked=True, reason="again", actor="operator") is False
    assert len(_events(db, "lockdown_entered")) == 1
    # Exit audits once.
    assert lockdown.set_lockdown(db, locked=False, reason=None, actor="operator") is True
    assert lockdown.is_locked(db) is False
    assert len(_events(db, "lockdown_exited")) == 1
    assert lockdown.set_lockdown(db, locked=False, reason=None, actor="operator") is False


def test_lockdown_persists_restart(tmp_path: Path) -> None:
    db = _db(tmp_path)
    lockdown.set_lockdown(db, locked=True, reason="x", actor="operator")
    db.close()
    # Reopen (fresh process view) -> the durable flag is still set.
    db2 = Database(str(tmp_path / "l.db"), busy_timeout_ms=5000)
    db2.open()
    assert lockdown.is_locked(db2) is True


def test_intake_refused_while_locked(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = TaskService(db, BudgetConfig(), [])
    lockdown.set_lockdown(db, locked=True, reason=None, actor="operator")
    with pytest.raises(LockdownActive):
        svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                  submission_key="k1", targets=["https://example.com/"]))
    lockdown.set_lockdown(db, locked=False, reason=None, actor="operator")
    task, created = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                              submission_key="k1", targets=["https://example.com/"]))
    assert created and task.state.value == "queued"


class _StubManager:
    def __init__(self) -> None:
        self.provisioned: list[str] = []

    @property
    def available(self) -> bool:
        return True

    def spawn_allowed(self) -> bool:
        return True

    async def ensure_ready(self) -> None:
        return None

    async def ensure_spawn_prerequisites(self) -> bool:
        return True

    async def provision(self, task_id: str) -> None:
        self.provisioned.append(task_id)


async def test_dispatcher_gated_by_lockdown(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _queue(db, "a")
    mgr = _StubManager()
    disp = Dispatcher(db, mgr)  # type: ignore[arg-type]
    lockdown.set_lockdown(db, locked=True, reason=None, actor="operator")
    assert await disp.run_once() is False
    assert mgr.provisioned == []  # nothing admitted while locked
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "queued"
    # Unlock -> admission resumes.
    lockdown.set_lockdown(db, locked=False, reason=None, actor="operator")
    assert await disp.run_once() is True
    assert mgr.provisioned == [tid]


class _FakeRunners:
    def __init__(self) -> None:
        self.stopped: list[str] = []

    async def stop_all(self, reason: str) -> bool:
        self.stopped.append(reason)
        return True


def _authed_client(state: AppState, tmp_path: Path) -> TestClient:
    config = Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "shutdown": {"http_drain_sec": 1},
        "audit": {"verify_interval_sec": 0},
    })
    app = create_app(state, config, ui_session_key=TEST_UI_SESSION_KEY)
    # No lifespan context -> state.runner_manager stays the fake we set below.
    return TestClient(app, headers=auth_headers())


def test_lockdown_route_stops_runners_and_keeps_queued(
    bootstrapped_state: AppState, tmp_path: Path
) -> None:
    db = bootstrapped_state.db
    tid = _queue(db, "q1")
    fake = _FakeRunners()
    bootstrapped_state.runner_manager = fake
    client = _authed_client(bootstrapped_state, tmp_path)
    r = client.post("/v1/system/lockdown", json={"reason": "panic"})
    assert r.status_code == 200
    body = r.json()
    assert body["lockdown"] is True and body["changed"] is True
    assert body["runners_cleanly_stopped"] is True
    assert fake.stopped == ["lockdown"]  # stop_all reused with the lockdown reason
    assert lockdown.is_locked(db) is True
    # Queued task is untouched by lockdown (it holds no runner session).
    assert db.query_one("SELECT state FROM tasks WHERE id=?", (tid,))["state"] == "queued"
    assert _events(db, "lockdown_entered") == [{"reason": "panic"}]


def test_unlock_requires_token_reentry(bootstrapped_state: AppState, tmp_path: Path) -> None:
    db = bootstrapped_state.db
    lockdown.set_lockdown(db, locked=True, reason=None, actor="operator")
    client = _authed_client(bootstrapped_state, tmp_path)
    # Wrong token (even though the request is authenticated) is refused.
    assert client.post("/v1/system/unlock", json={"token": "wrong"}).status_code == 401
    assert lockdown.is_locked(db) is True
    # Correct token re-entry unlocks.
    r = client.post("/v1/system/unlock", json={"token": TEST_API_TOKEN})
    assert r.status_code == 200 and r.json()["lockdown"] is False
    assert lockdown.is_locked(db) is False
    assert len(_events(db, "lockdown_exited")) == 1
