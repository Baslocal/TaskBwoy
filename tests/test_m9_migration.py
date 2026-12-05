"""M9 migration (0009): fresh apply, M8→M9 upgrade preserving data + checksums,
checksum drift, rollback on failure, the new operators / system_state / ui_sessions
tables and tasks.operator_id column, the FK-safe backfill, and operator bootstrap.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app import auth
from app.db import Database
from app.errors import MigrationError, OperatorAlreadyInitialized
from app.migrations import run_migrations

_PRE9 = (
    "0001_foundation.sql", "0002_task_state_core.sql", "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql", "0005_planner_loop.sql", "0006_approvals.sql",
    "0007_skills.sql", "0008_credentials.sql",
)
_TS = "2026-01-01T00:00:00.000Z"


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m8_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m8"
    mdir.mkdir()
    for fn in _PRE9:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def test_fresh_applies_m9(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 9 in r.applied and r.schema_version == 10
    assert {"operators", "system_state", "ui_sessions"} <= _names(db, "table")
    assert "operator_id" in _cols(db, "tasks")


def test_m9_table_shapes(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    assert _cols(db, "operators") == {
        "id", "display_name", "api_token_hash", "telegram_user_id",
        "created_at", "token_rotated_at"}
    assert _cols(db, "system_state") == {
        "id", "lockdown", "lockdown_changed_at", "lockdown_reason"}
    assert _cols(db, "ui_sessions") == {
        "id", "token_hash", "created_at", "last_seen_at", "expires_at", "revoked_at"}


def test_system_state_seeded_unlocked(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    rows = db.query_all(
        "SELECT id, lockdown, lockdown_changed_at, lockdown_reason FROM system_state")
    assert len(rows) == 1
    assert rows[0]["id"] == 1 and rows[0]["lockdown"] == 0
    assert rows[0]["lockdown_changed_at"] is None and rows[0]["lockdown_reason"] is None


def test_singleton_checks_enforced(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    with pytest.raises(sqlite3.IntegrityError):  # operators CHECK(id=1)
        db.execute("INSERT INTO operators(id,display_name,api_token_hash,created_at) "
                   "VALUES(2,'x','h',?)", (_TS,))
    with pytest.raises(sqlite3.IntegrityError):  # system_state CHECK(id=1) + already seeded id=1
        db.execute("INSERT INTO system_state(id,lockdown) VALUES(2,0)")
    with pytest.raises(sqlite3.IntegrityError):  # lockdown CHECK IN (0,1)
        db.execute("UPDATE system_state SET lockdown=2 WHERE id=1")


def test_ui_sessions_token_hash_unique(tmp_path: Path) -> None:
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    db.execute("INSERT INTO ui_sessions(id,token_hash,created_at,last_seen_at,expires_at) "
               "VALUES('s1','h1',?,?,?)", (_TS, _TS, _TS))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO ui_sessions(id,token_hash,created_at,last_seen_at,expires_at) "
                   "VALUES('s2','h1',?,?,?)", (_TS, _TS, _TS))


def test_upgrade_from_m8_preserves_data_and_checksums(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m8_dir(tmp_path))  # reach v8
    assert "operators" not in _names(db, "table")
    # An existing task with no operator_id — the R1 upgrade scenario.
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) "
                  "VALUES('t0','completed',0,'t','i','api','k0',?,?)", (_TS, _TS))
    before = {r["version"]: r["checksum"]
              for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade v8 -> v9, foreign_keys=ON
    assert r.schema_version == 10 and 9 in r.applied
    # Existing task preserved; operator_id NULL (no operator yet) — FK not violated.
    row = db.query_one("SELECT state, operator_id FROM tasks WHERE id='t0'")
    assert row["state"] == "completed" and row["operator_id"] is None
    assert len(db.query_all("PRAGMA foreign_key_check")) == 0
    after = {r["version"]: r["checksum"]
             for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    for v, cs in before.items():
        assert after[v] == cs  # v1..v8 checksums unchanged


def test_operator_init_backfills_existing_tasks(tmp_path: Path) -> None:
    db = _open(tmp_path, "init.db")
    run_migrations(db, REAL_MIGRATIONS)
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) "
                  "VALUES('t0','queued',0,'t','i','api','k0',?,?)", (_TS, _TS))
    assert db.query_one("SELECT operator_id FROM tasks WHERE id='t0'")["operator_id"] is None
    assert not auth.operator_exists(db)
    auth.init_operator(db, display_name="op", token="secret-token-xyz")
    assert auth.operator_exists(db)
    # Backfilled to 1; FK satisfied because the operator now exists.
    assert db.query_one("SELECT operator_id FROM tasks WHERE id='t0'")["operator_id"] == 1
    assert len(db.query_all("PRAGMA foreign_key_check")) == 0
    # Idempotency: a second init never overwrites the token.
    with pytest.raises(OperatorAlreadyInitialized):
        auth.init_operator(db, display_name="op2", token="other")
    # The token verifies; a wrong token does not.
    assert auth.verify_api_token(db, "secret-token-xyz")
    assert not auth.verify_api_token(db, "wrong")


def test_m9_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m8_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0009_operator_ui.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0009_operator_ui.sql").write_text(
        (mdir / "0009_operator_ui.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m9_rolls_back_to_m8(tmp_path: Path) -> None:
    mdir = _m8_dir(tmp_path)
    (mdir / "0009_operator_ui.sql").write_text(
        "CREATE TABLE m9_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    assert "m9_probe" not in _names(db, "table")
    assert "operators" not in _names(db, "table")
    applied = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
    assert 9 not in applied and applied == {1, 2, 3, 4, 5, 6, 7, 8}
