"""M10 migration (0010): fresh apply, M9→M10 upgrade preserving data + checksums,
checksum drift, rollback on failure, and the new webhook_nonces table + index.

M10 adds NO column to operators (telegram_user_id exists from 0009) or approvals
(decided_via='telegram' is permitted by 0006), so the only schema change is the
webhook replay-nonce table.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS

from app.db import Database
from app.errors import MigrationError
from app.migrations import run_migrations

_PRE10 = (
    "0001_foundation.sql", "0002_task_state_core.sql", "0003_runner_lifecycle.sql",
    "0004_browser_executor.sql", "0005_planner_loop.sql", "0006_approvals.sql",
    "0007_skills.sql", "0008_credentials.sql", "0009_operator_ui.sql",
)
_TS = "2026-01-01T00:00:00.000Z"


def _open(tmp_path: Path, name: str = "t.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    return db


def _m9_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "m9"
    mdir.mkdir()
    for fn in _PRE10:
        shutil.copy(REAL_MIGRATIONS / fn, mdir)
    return mdir


def _names(db: Database, kind: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"SELECT name FROM sqlite_master WHERE type='{kind}'")}


def _cols(db: Database, table: str) -> set[str]:
    return {r["name"] for r in db.query_all(f"PRAGMA table_info({table})")}


def test_fresh_applies_m10(tmp_path: Path) -> None:
    db = _open(tmp_path)
    r = run_migrations(db, REAL_MIGRATIONS)
    assert 10 in r.applied and r.schema_version == 10
    assert "webhook_nonces" in _names(db, "table")
    assert _cols(db, "webhook_nonces") == {"nonce", "received_at"}
    assert "idx_webhook_nonces_received" in _names(db, "index")


def test_webhook_nonces_primary_key_rejects_replay(tmp_path: Path) -> None:
    import sqlite3
    db = _open(tmp_path)
    run_migrations(db, REAL_MIGRATIONS)
    db.execute("INSERT INTO webhook_nonces(nonce, received_at) VALUES('n1', ?)", (_TS,))
    with pytest.raises(sqlite3.IntegrityError):  # the one-use guard is the PK
        db.execute("INSERT INTO webhook_nonces(nonce, received_at) VALUES('n1', ?)", (_TS,))


def test_upgrade_from_m9_preserves_data_and_checksums(tmp_path: Path) -> None:
    db = _open(tmp_path, "up.db")
    run_migrations(db, _m9_dir(tmp_path))  # reach v9
    assert "webhook_nonces" not in _names(db, "table")
    # Seed v9 state: an operator (with a telegram id that must survive the upgrade) and
    # a task — nothing M10 should disturb.
    with db.transaction() as c:
        c.execute("INSERT INTO operators(id,display_name,api_token_hash,telegram_user_id,"
                  "created_at) VALUES(1,'op','h',4242,?)", (_TS,))
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at,operator_id) "
                  "VALUES('t0','completed',0,'t','i','api','k0',?,?,1)", (_TS, _TS))
    before = {r["version"]: r["checksum"]
              for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    r = run_migrations(db, REAL_MIGRATIONS)  # upgrade v9 -> v10
    assert r.schema_version == 10 and r.applied == [10]
    assert r.backup_path is not None  # non-empty DB backed up before migrating
    assert Path(r.backup_path).name.startswith("pre-0010-")
    assert "webhook_nonces" in _names(db, "table")
    # Existing data preserved; the enrolled telegram id survives.
    row = db.query_one("SELECT state, operator_id FROM tasks WHERE id='t0'")
    assert row["state"] == "completed" and row["operator_id"] == 1
    op = db.query_one("SELECT telegram_user_id FROM operators WHERE id=1")
    assert op["telegram_user_id"] == 4242  # enrolled telegram id survives the upgrade
    assert len(db.query_all("PRAGMA foreign_key_check")) == 0
    after = {r["version"]: r["checksum"]
             for r in db.query_all("SELECT version,checksum FROM schema_migrations")}
    for v, cs in before.items():
        assert after[v] == cs  # v1..v9 checksums unchanged


def test_m10_checksum_drift_detected(tmp_path: Path) -> None:
    mdir = _m9_dir(tmp_path)
    shutil.copy(REAL_MIGRATIONS / "0010_webhook.sql", mdir)
    db = _open(tmp_path)
    run_migrations(db, mdir)
    (mdir / "0010_webhook.sql").write_text(
        (mdir / "0010_webhook.sql").read_text() + "\n-- drift\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="checksum drift"):
        run_migrations(db, mdir)


def test_failed_m10_rolls_back_to_m9(tmp_path: Path) -> None:
    mdir = _m9_dir(tmp_path)
    (mdir / "0010_webhook.sql").write_text(
        "CREATE TABLE m10_probe (id TEXT PRIMARY KEY);\n"
        "CREATE INDEX idx_bad ON missing_table(col);\n", encoding="utf-8")
    db = _open(tmp_path)
    with pytest.raises(MigrationError):
        run_migrations(db, mdir)
    assert "m10_probe" not in _names(db, "table")
    assert "webhook_nonces" not in _names(db, "table")
    applied = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
    assert 10 not in applied and applied == {1, 2, 3, 4, 5, 6, 7, 8, 9}
