"""M5 migration (0005): fresh, M4→M5 upgrade, backup, checksum drift, rollback,
indexes, obs_seq backfill (incl. same-millisecond tie), and the new-table
constraints (uq_action_inflight, uq_obs_seq, model_calls reservation outcomes)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

M1234 = (
    "0001_foundation.sql",
    "0002_task_state_core.sql",
    "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql",
)


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m4_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m4"
    mdir.mkdir()
    for fn in M1234:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def test_fresh_applies_m5(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 5 in r.applied and r.schema_version == 10
    tables = _names(db, "table")
    assert {"model_calls", "actions", "completion_checks"} <= tables
    obs = _cols(db, "observations")
    assert "action_id" in obs and "obs_seq" in obs
    mc = _cols(db, "model_calls")
    assert {"reserved_cost_micro_usd", "settled_at", "outcome"} <= mc
    idx = _names(db, "index")
    assert {"idx_mc_task", "uq_action_inflight", "uq_obs_seq"} <= idx


def test_upgrade_from_m4_backfills_obs_seq(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m4_dir(tmp_path))  # M4 state
    assert "action_id" not in _cols(db, "observations")
    # Two observations for one task stored in the SAME millisecond: obs_seq must
    # still rank them deterministically (by id tiebreak) across the upgrade.
    ts = "2026-01-01T00:00:00.000Z"
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES"
            "('t1','running',0,'t','i','api','k',?,?)", (ts, ts))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (ts,))
        for oid in ("obA", "obB"):
            c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,"
                      "sanitized_json,created_at) VALUES(?,?,?,?,?,?)",
                      (oid, "t1", "rs1", f"https://{oid}", "{}", ts))
    r = run_migrations(db, REAL_MIGRATIONS)
    assert r.applied == [5, 6, 7, 8, 9, 10]
    assert r.backup_path is not None and Path(r.backup_path).name.startswith("pre-0005-")
    rows = db.query_all("SELECT id, obs_seq FROM observations ORDER BY obs_seq")
    assert [(row["id"], row["obs_seq"]) for row in rows] == [("obA", 1), ("obB", 2)]


def test_m5_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m4_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0005_planner_loop.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0005_planner_loop.sql").write_text(
        (mdir / "0005_planner_loop.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m5_leaves_m4_schema(tmp_path: Path) -> None:
    mdir = _m4_dir(tmp_path)
    # First statement succeeds, second fails at apply (index on a missing table):
    # the whole migration transaction must roll back, leaving the M4 schema intact.
    (mdir / "0005_planner_loop.sql").write_text(
        "CREATE TABLE m5_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n",
        encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    # The whole 0005 rolled back: probe table absent, schema still at 4.
    assert "m5_probe" not in _names(db, "table")
    assert db.query_one("SELECT MAX(version) v FROM schema_migrations")["v"] == 4


def test_uq_action_inflight_blocks_second(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    ts = "2026-01-01T00:00:00.000Z"
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES('t1','running',0,'t','i','api','k',?,?)",
            (ts, ts))
        c.execute("INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                  "reserved_cost_micro_usd,prompt_sha256,created_at) "
                  "VALUES('mc1','t1','planner','default','anthropic','m','ok',1,'h',?)", (ts,))

    def _ins_action(aid: str, seq: int, status: str) -> None:
        with db.transaction() as c:
            c.execute(
                "INSERT INTO actions(id,task_id,seq,planner_call_id,action_type,params_json,"
                "gate_decision,status,proposed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, "t1", seq, "mc1", "navigate", "{}", "allowed", status, ts))

    _ins_action("a1", 1, "dispatched")
    with pytest.raises(sqlite3.IntegrityError):
        _ins_action("a2", 2, "dispatched")  # second in-flight blocked
    _ins_action("a3", 3, "succeeded")  # terminal status does not collide


def test_obs_seq_unique_per_task(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    ts = "2026-01-01T00:00:00.000Z"
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES('t1','running',0,'t','i','api','k',?,?)",
            (ts, ts))
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs1','t1','pod1',?)", (ts,))
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,sanitized_json,"
                  "created_at,obs_seq) VALUES('o1','t1','rs1','https://a','{}',?,1)", (ts,))
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,sanitized_json,"
                  "created_at,obs_seq) VALUES('o2','t1','rs1','https://b','{}',?,1)", (ts,))
