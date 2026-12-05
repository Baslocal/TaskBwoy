"""Rework 02: audit hash algorithm, no-target invariant, validation contract,
injected-failure atomicity."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS, auth_headers
from fastapi.testclient import TestClient

import app.audit as audit_mod
from app.audit import GENESIS_HASH, verify_chain
from app.config import BudgetConfig, Config, SystemTarget
from app.db import Database
from app.errors import NoTargets
from app.health import AppState
from app.lifecycle import create_app
from app.migrations import run_migrations
from app.tasks import TaskService, TaskSubmission


def _sub(key: str, targets: list[str] | None = None) -> TaskSubmission:
    return TaskSubmission(
        title="t", instructions="i", source_channel="api",
        submission_key=key, targets=targets if targets is not None else ["https://github.com/o/r"],
    )


def _no_system_service(tmp_path: Path) -> tuple[TaskService, Database]:
    db = Database(str(tmp_path / "t.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    return TaskService(db, BudgetConfig(), []), db


# -- §2 independent hash vector ----------------------------------------------


def _independent_hash(prev_hash: str, row: dict[str, object]) -> str:
    """Architecture hash computed WITHOUT the production _event_hash."""
    material = json.dumps(
        {
            "id": row["id"],
            "created_at": row["created_at"],
            "task_id": row["task_id"],
            "event_type": row["event_type"],
            "actor": row["actor"],
            "payload": json.loads(row["payload_json"]),  # type: ignore[arg-type]
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(bytes.fromhex(prev_hash) + material.encode("utf-8")).hexdigest()


def test_stored_hash_matches_independent_vector(tmp_path: Path) -> None:
    svc, db = _no_system_service(tmp_path)
    svc.create(_sub("k"))
    rows = db.query_all(
        "SELECT id, created_at, task_id, event_type, actor, payload_json, prev_hash, hash "
        "FROM audit_events ORDER BY id"
    )
    prev = GENESIS_HASH
    for r in rows:
        d = dict(r)
        assert r["prev_hash"] == prev  # chain linkage
        expected = _independent_hash(prev, d)
        assert r["hash"] == expected  # stored == independently computed
        prev = r["hash"]
    # First event hashes against 32 zero bytes (64 hex zeros).
    assert rows[0]["prev_hash"] == "0" * 64


def test_hash_includes_event_id(tmp_path: Path) -> None:
    svc, db = _no_system_service(tmp_path)
    svc.create(_sub("k"))
    row = dict(db.query_one("SELECT * FROM audit_events WHERE id = 1"))
    # Recompute with a different id → different hash, proving id is covered.
    altered = _independent_hash(GENESIS_HASH, {**row, "id": 999})
    assert altered != row["hash"]
    assert _independent_hash(GENESIS_HASH, row) == row["hash"]


@pytest.mark.parametrize(
    ("col", "val"),
    [
        ("event_type", "x"),
        ("actor", "system"),
        ("payload_json", '{"z":1}'),
        ("prev_hash", "ab" * 32),
    ],
)
def test_tamper_vector_detected(tmp_path: Path, col: str, val: str) -> None:
    svc, db = _no_system_service(tmp_path)
    t, _ = svc.create(_sub("k"))
    svc.abort(t.id)
    assert db.readonly(verify_chain).ok is True  # clean chain verifies
    db.execute(f"UPDATE audit_events SET {col} = ? WHERE id = 2", (val,))
    assert db.readonly(verify_chain).ok is False  # tamper detected


def test_head_mismatch_detected(tmp_path: Path) -> None:
    svc, db = _no_system_service(tmp_path)
    svc.create(_sub("k"))
    db.execute("UPDATE audit_chain_head SET last_hash = ? WHERE id = 1", ("ab" * 32,))
    assert db.readonly(verify_chain).ok is False


# -- §3 at-least-one-target invariant ----------------------------------------


def test_no_targets_rejected_service(tmp_path: Path) -> None:
    svc, db = _no_system_service(tmp_path)
    with pytest.raises(NoTargets):
        svc.create(_sub("k", targets=[]))
    # Nothing persisted.
    assert db.query_one("SELECT COUNT(*) c FROM tasks")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM task_budgets")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM target_authorizations")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM audit_events")["c"] == 0


def test_operator_target_only_accepted(tmp_path: Path) -> None:
    svc, _ = _no_system_service(tmp_path)
    task, created = svc.create(_sub("k", targets=["https://github.com/o/r"]))
    assert created and len(task.authorizations) == 1


def test_system_target_only_accepted(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "s.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    svc = TaskService(db, BudgetConfig(), [SystemTarget(label="s", origin="https://ex.com")])
    task, created = svc.create(_sub("k", targets=[]))
    assert created and [a.kind for a in task.authorizations] == ["system_configured"]


def _api_config(tmp_path: object) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "audit": {"verify_interval_sec": 0},
    })


def test_no_targets_rejected_api(bootstrapped_state: AppState, tmp_path: Path) -> None:
    app = create_app(bootstrapped_state, _api_config(tmp_path))
    with TestClient(app, headers=auth_headers()) as client:
        r = client.post("/v1/tasks", json={
            "title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": "k", "targets": [],
        })
        assert r.status_code == 400 and r.json()["error"]["code"] == "no_targets"


# -- §4 validation contract --------------------------------------------------


def test_validation_contract(bootstrapped_state: AppState, tmp_path: Path) -> None:
    app = create_app(bootstrapped_state, _api_config(tmp_path))
    with TestClient(app, headers=auth_headers()) as client:
        # missing fields
        r = client.post("/v1/tasks", json={"title": "t"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
        assert "details" in r.json()["error"]
        # invalid typed budget field
        r = client.post("/v1/tasks", json={
            "title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": "k", "targets": ["https://github.com/o/r"],
            "budget": {"max_cost_micro_usd": "lots"},
        })
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
        # invalid query parameter type
        r = client.get("/v1/tasks?limit=notanint")
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
        # domain error (bad target) stays 400 invalid_request
        r = client.post("/v1/tasks", json={
            "title": "t", "instructions": "i", "source_channel": "api",
            "submission_key": "k2", "targets": ["ftp://nope"],
        })
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
        # not-found stays 404
        assert client.get("/v1/tasks/01NOPE").status_code == 404


# -- §6 injected audit-failure rollback --------------------------------------


def test_injected_audit_failure_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(str(tmp_path / "r.db"), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    svc = TaskService(db, BudgetConfig(), [SystemTarget(label="s", origin="https://ex.com")])

    head_before = dict(db.query_one("SELECT last_event_id, last_hash FROM audit_chain_head"))
    calls = {"n": 0}
    real_append = audit_mod.append

    def flaky_append(conn: object, **kw: object) -> int:
        calls["n"] += 1
        if calls["n"] == 2:  # fail during the second audit append (a target_authorized)
            raise RuntimeError("injected audit failure")
        return real_append(conn, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr("app.tasks.audit.append", flaky_append)

    with pytest.raises(RuntimeError, match="injected audit failure"):
        svc.create(_sub("k", targets=["https://github.com/o/r"]))

    # The whole creation rolled back.
    assert db.query_one("SELECT COUNT(*) c FROM tasks")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM task_budgets")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM target_authorizations")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM audit_events")["c"] == 0
    head_after = dict(db.query_one("SELECT last_event_id, last_hash FROM audit_chain_head"))
    assert head_after == head_before  # chain head unchanged
    assert db.readonly(verify_chain).ok is True  # chain still verifies (empty)
