"""M4 migration (0004): fresh, M3→M4 upgrade, backup, checksums, rollback, index."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

M123 = ("0001_foundation.sql", "0002_task_state_core.sql", "0003_runner_lifecycle.sql")


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m3_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m3"
    mdir.mkdir()
    for fn in M123:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def test_fresh_applies_observations(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 4 in r.applied and r.schema_version == 10  # M10 (0010) is the current head
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='observations'") is not None
    assert db.query_one(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_obs_task'") is not None


def test_no_m5_action_id_column(tmp_path: Path) -> None:
    # Pinned to the M4-only migration set: the M4 observations schema must not
    # carry the M5 columns. (REAL_MIGRATIONS now includes 0005, which adds them.)
    mdir = tmp_path / "m4only"
    mdir.mkdir()
    for fn in (*M123, "0004_browser_executor.sql"):
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    cols = {r["name"] for r in db.query_all("PRAGMA table_info(observations)")}
    assert "action_id" not in cols  # action_id is added by M5 (0005), not M4
    assert "obs_seq" not in cols  # obs_seq is added by M5 (0005), not M4


def test_upgrade_from_m3(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m3_dir(tmp_path))  # M3 state
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='observations'") is None
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade to current head (M4 + M5)
    assert r.applied == [4, 5, 6, 7, 8, 9, 10]
    assert r.backup_path is not None and Path(r.backup_path).name.startswith("pre-0004-")
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='observations'") is not None


def test_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = tmp_path / "m"
    mdir.mkdir()
    for fn in (*M123, "0004_browser_executor.sql"):
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0004_browser_executor.sql").write_text(
        (mdir / "0004_browser_executor.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_migration_leaves_previous_schema(tmp_path: Path) -> None:
    mdir = tmp_path / "m"
    mdir.mkdir()
    for fn in M123:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    (mdir / "0004_browser_executor.sql").write_text(
        "CREATE TABLE observations (id TEXT);\nTHIS IS NOT SQL;\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    # the failed migration rolled back: schema stays at 3, no observations table
    ver = db.query_one("SELECT MAX(version) v FROM schema_migrations")["v"]
    assert ver == 3
    assert db.query_one("SELECT name FROM sqlite_master WHERE name='observations'") is None


def test_observation_fk_and_covering_nullable(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at) VALUES('t','running',0,'t','i','api','k',"
        "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')")
    db.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
               "VALUES('r1','t','tb-r1','x')")
    # covering_target_ref NULL is allowed (unauthorized page)
    db.execute(
        "INSERT INTO observations(id,task_id,runner_session_id,url,sanitized_json,created_at) "
        "VALUES('o1','t','r1','https://x/','{}','2026-01-01T00:00:00Z')")
    assert db.query_one("SELECT covering_target_ref FROM observations WHERE id='o1'"
                        )["covering_target_ref"] is None
    # FK to a non-existent runner session is rejected
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,sanitized_json,created_at) "
            "VALUES('o2','t','nope','https://x/','{}','2026-01-01T00:00:00Z')")
