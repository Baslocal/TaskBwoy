"""M8 migration (0008): fresh apply, M7→M8 upgrade preserving data + checksums,
checksum drift, rollback on failure, and the new credential_refs / credential_grants
tables plus the actions.credential_ref_id column."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

_REAL = (
    "0001_foundation.sql", "0002_task_state_core.sql", "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql", "0005_planner_loop.sql", "0006_approvals.sql",
    "0007_skills.sql",
)
_TS = "2026-01-01T00:00:00.000Z"


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m7_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m7"
    mdir.mkdir()
    for fn in _REAL:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def test_fresh_applies_m8(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 8 in r.applied and r.schema_version == 10
    assert {"credential_refs", "credential_grants"} <= _names(db, "table")
    assert _cols(db, "credential_refs") == {
        "id", "name", "kind", "bound_origins_json", "broker_key",
        "created_at", "deleted_at", "last_used_at"}
    assert _cols(db, "credential_grants") == {
        "id", "action_id", "credential_ref_id", "runner_session_id", "target_origin",
        "issued_at", "expires_at", "outcome", "finished_at"}
    assert "credential_ref_id" in _cols(db, "actions")
    assert "idx_credential_grants_session" in _names(db, "index")


def test_credential_refs_unique_constraints(tmp_path: Path) -> None:
    import sqlite3
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    with db.transaction() as c:
        c.execute("INSERT INTO credential_refs(id,name,kind,bound_origins_json,broker_key,"
                  "created_at) VALUES('c1','gh','password','[\"https://x\"]','bk1',?)", (_TS,))
    with pytest.raises(sqlite3.IntegrityError):  # duplicate name
        db.execute("INSERT INTO credential_refs(id,name,kind,bound_origins_json,broker_key,"
                   "created_at) VALUES('c2','gh','password','[\"https://y\"]','bk2',?)", (_TS,))
    with pytest.raises(sqlite3.IntegrityError):  # duplicate broker_key
        db.execute("INSERT INTO credential_refs(id,name,kind,bound_origins_json,broker_key,"
                   "created_at) VALUES('c3','gh2','password','[\"https://y\"]','bk1',?)", (_TS,))


def test_upgrade_from_m7_preserves_data_and_checksums(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m7_dir(tmp_path))  # M7 state (v7)
    assert "credential_refs" not in _names(db, "table")
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) "
                  "VALUES('t0','running',0,'t','i','api','k0',?,?)", (_TS, _TS))
    before = {r["version"]: r["checksum"]
              for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade v7 -> v8
    assert r.schema_version == 10 and 8 in r.applied
    assert db.query_one("SELECT state FROM tasks WHERE id='t0'")["state"] == "running"
    # actions.credential_ref_id present; existing data intact.
    assert "credential_ref_id" in _cols(db, "actions")
    after = {r["version"]: r["checksum"]
             for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    for v, cs in before.items():
        assert after[v] == cs  # v1..v7 checksums unchanged


def test_m8_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m7_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0008_credentials.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0008_credentials.sql").write_text(
        (mdir / "0008_credentials.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m8_leaves_m7_schema(tmp_path: Path) -> None:
    mdir = _m7_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0008_credentials.sql", mdir)
    (mdir / "0008_credentials.sql").write_text(
        "CREATE TABLE m8_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    assert "m8_probe" not in _names(db, "table")
    assert "credential_refs" not in _names(db, "table")
    applied = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
    assert 8 not in applied and applied == {1, 2, 3, 4, 5, 6, 7}
