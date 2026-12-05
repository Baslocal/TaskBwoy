"""M6 migration (0006): fresh apply, M5→M6 upgrade preserving data + checksums,
checksum drift, rollback, and the new approvals constraints (uq_approval_pending,
kind/state CHECKs, target_authorizations.approval_id)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

M1_5 = (
    "0001_foundation.sql",
    "0002_task_state_core.sql",
    "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql",
    "0005_planner_loop.sql",
)
_TS = "2026-01-01T00:00:00.000Z"


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m5_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m5"
    mdir.mkdir()
    for fn in M1_5:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def _seed_task_action(db: Database, *, aid: str = "a1", seq: int = 1) -> None:
    """Minimal FK chain so an approval row can reference a real action."""
    with db.transaction() as c:
        if not c.execute("SELECT 1 FROM tasks WHERE id='t1'").fetchone():
            c.execute(
                "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                "submission_key,created_at,updated_at) "
                "VALUES('t1','running',0,'t','i','api','k',?,?)", (_TS, _TS))
            c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                      "reserved_cost_micro_usd,prompt_sha256,created_at) "
                      "VALUES('mc1','t1','planner','default','anthropic','m','ok',1,'x',?)", (_TS,))
        # status='rejected' (not in-flight) so the per-task uq_action_inflight index
        # does not interfere — these rows only satisfy the approvals.action_id FK
        # while exercising the approvals-table constraints.
        c.execute(
            "INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
            "gate_decision,status,proposed_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, "t1", seq, "mc1", "download", "{}", "approval_required", "rejected", _TS))


def _insert_pending_approval(db: Database, *, apid: str, aid: str) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO approvals(id,task_id,action_id,kind,reason,state,requested_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (apid, "t1", aid, "action", "download requires approval", "pending", _TS,
             "2026-01-01T00:15:00.000Z"))


def test_fresh_applies_m6(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 6 in r.applied and r.schema_version == 10
    assert "approvals" in _names(db, "table")
    ap = _cols(db, "approvals")
    assert {"id", "task_id", "action_id", "kind", "requested_origin", "requested_prefix",
            "reason", "state", "requested_at", "expires_at", "decided_at", "decided_via",
            "decision_note"} == ap
    assert "approval_id" in _cols(db, "target_authorizations")
    idx = _names(db, "index")
    assert {"uq_approval_pending", "idx_approval_task", "idx_approval_state"} <= idx


def test_upgrade_from_m5_preserves_data_and_checksums(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m5_dir(tmp_path))  # M5 state (v5)
    assert "approvals" not in _names(db, "table")
    # Pre-existing M5 data: a task + an operator_provided authorization.
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES('t0','running',0,'t','i','api','k0',?,?)",
            (_TS, _TS))
        c.execute(
            "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,ordinal,"
            "granted_at) VALUES('ta0','t0','operator_provided','https://example.com','/','L',0,?)",
            (_TS,))
    applied_before = {r["version"]: r["checksum"]
                      for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade v5 -> v6
    assert r.schema_version == 10 and 6 in r.applied
    # Existing rows preserved; new column present and NULL for the old authorization.
    assert db.query_one("SELECT state FROM tasks WHERE id='t0'")["state"] == "running"
    row = db.query_one("SELECT approval_id FROM target_authorizations WHERE id='ta0'")
    assert row["approval_id"] is None
    # Applied-migration checksums for v1..v5 are unchanged by the upgrade.
    after = {r["version"]: r["checksum"]
             for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    for v, cs in applied_before.items():
        assert after[v] == cs


def test_m6_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m5_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0006_approvals.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0006_approvals.sql").write_text(
        (mdir / "0006_approvals.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m6_leaves_m5_schema(tmp_path: Path) -> None:
    mdir = _m5_dir(tmp_path)
    (mdir / "0006_approvals.sql").write_text(
        "CREATE TABLE m6_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    assert "m6_probe" not in _names(db, "table")
    assert db.query_one("SELECT MAX(version) v FROM schema_migrations")["v"] == 5


def test_uq_approval_pending_blocks_second(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    _seed_task_action(db, aid="a1", seq=1)
    _seed_task_action(db, aid="a2", seq=2)
    _insert_pending_approval(db, apid="ap1", aid="a1")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending_approval(db, apid="ap2", aid="a2")  # second pending for t1 -> blocked
    # But once the first is decided, a new pending is allowed.
    with db.transaction() as c:
        c.execute("UPDATE approvals SET state='approved', decided_at=? WHERE id='ap1'", (_TS,))
    _insert_pending_approval(db, apid="ap2", aid="a2")
    assert db.query_one("SELECT COUNT(*) n FROM approvals WHERE state='pending'")["n"] == 1


def test_approval_kind_and_state_checks(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    _seed_task_action(db, aid="a1", seq=1)
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        c.execute("INSERT INTO approvals(id,task_id,action_id,kind,reason,state,requested_at,"
                  "expires_at) VALUES('bad','t1','a1','bogus','r','pending',?,?)", (_TS, _TS))
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        c.execute("INSERT INTO approvals(id,task_id,action_id,kind,reason,state,requested_at,"
                  "expires_at) VALUES('bad','t1','a1','action','r','bogus',?,?)", (_TS, _TS))


def test_action_id_unique(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    _seed_task_action(db, aid="a1", seq=1)
    _insert_pending_approval(db, apid="ap1", aid="a1")
    with db.transaction() as c:
        c.execute("UPDATE approvals SET state='approved', decided_at=? WHERE id='ap1'", (_TS,))
    with pytest.raises(sqlite3.IntegrityError):  # action_id is UNIQUE
        _insert_pending_approval(db, apid="ap2", aid="a1")
