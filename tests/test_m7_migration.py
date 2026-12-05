"""M7 migration (0007): fresh apply, M6→M7 upgrade preserving data + checksums,
checksum drift, rollback on failure, and the new skills / skill_versions tables plus
the tasks / target_authorizations foreign-key columns."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

M1_6 = (
    "0001_foundation.sql",
    "0002_task_state_core.sql",
    "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql",
    "0005_planner_loop.sql",
    "0006_approvals.sql",
)
_TS = "2026-01-01T00:00:00.000Z"


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m6_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m6"
    mdir.mkdir()
    for fn in M1_6:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def test_fresh_applies_m7(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 7 in r.applied and r.schema_version == 10
    assert {"skills", "skill_versions"} <= _names(db, "table")
    assert _cols(db, "skills") == {"id", "name", "active_version_id", "enabled", "created_at"}
    assert _cols(db, "skill_versions") == {
        "id", "skill_id", "version", "manifest_sha256", "manifest_json", "installed_at"}
    assert "skill_version_id" in _cols(db, "tasks")
    assert "skill_version_id" in _cols(db, "target_authorizations")
    assert "idx_skill_versions_skill" in _names(db, "index")


def test_skill_versions_unique_constraints(tmp_path: Path) -> None:
    import sqlite3
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    with db.transaction() as c:
        c.execute("INSERT INTO skills(id,name,enabled,created_at) VALUES(1,'s',1,?)", (_TS,))
        c.execute("INSERT INTO skill_versions(id,skill_id,version,manifest_sha256,manifest_json,"
                  "installed_at) VALUES('v1',1,'1.0','sha1','{}',?)", (_TS,))
    # Duplicate (skill_id, version) rejected.
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO skill_versions(id,skill_id,version,manifest_sha256,manifest_json,"
                   "installed_at) VALUES('v2',1,'1.0','sha2','{}',?)", (_TS,))
    # Duplicate manifest_sha256 rejected (identity is the hash).
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO skill_versions(id,skill_id,version,manifest_sha256,manifest_json,"
                   "installed_at) VALUES('v3',1,'1.1','sha1','{}',?)", (_TS,))


def test_upgrade_from_m6_preserves_data_and_checksums(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m6_dir(tmp_path))  # M6 state (v6)
    assert "skills" not in _names(db, "table")
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at) VALUES('t0','running',0,'t','i','api','k0',?,?)",
            (_TS, _TS))
        c.execute(
            "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,ordinal,"
            "granted_at) VALUES('ta0','t0','operator_provided','https://example.com','/','L',0,?)",
            (_TS,))
    before = {r["version"]: r["checksum"]
              for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade v6 -> v7
    assert r.schema_version == 10 and 7 in r.applied
    assert db.query_one("SELECT state FROM tasks WHERE id='t0'")["state"] == "running"
    # New columns present and NULL for the pre-existing rows.
    task_row = db.query_one("SELECT skill_version_id FROM tasks WHERE id='t0'")
    assert task_row["skill_version_id"] is None
    auth_row = db.query_one(
        "SELECT skill_version_id FROM target_authorizations WHERE id='ta0'")
    assert auth_row["skill_version_id"] is None
    after = {r["version"]: r["checksum"]
             for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    for v, cs in before.items():
        assert after[v] == cs  # v1..v6 checksums unchanged by the upgrade


def test_m7_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m6_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0007_skills.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0007_skills.sql").write_text(
        (mdir / "0007_skills.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m7_leaves_m6_schema(tmp_path: Path) -> None:
    mdir = _m6_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0007_skills.sql", mdir)
    (mdir / "0007_skills.sql").write_text(
        "CREATE TABLE m7_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    # The whole 0007 rolled back: neither the probe table nor the skills tables exist,
    # and the schema stays at M6 (v6, no 0007 bookkeeping row).
    assert "m7_probe" not in _names(db, "table")
    assert "skills" not in _names(db, "table")
    applied = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
    assert 7 not in applied and applied == {1, 2, 3, 4, 5, 6}
