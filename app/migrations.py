"""Forward-only SQLite migration engine.

Deterministic, ordered, checksum-recorded migrations. Drift in an
already-applied migration is fatal. A database whose schema is newer than the
application is rejected. Each migration applies in its own transaction together
with its ``schema_migrations`` bookkeeping row; a failure rolls the whole
migration back. A pre-migration backup is taken for a non-empty database that
has pending migrations (migration safety only — not a backup product).
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .clock import utcnow_iso
from .db import Database
from .errors import MigrationError

_FILENAME_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str
    checksum: str


def default_migrations_dir() -> Path:
    return _DEFAULT_MIGRATIONS_DIR


def discover(migrations_dir: Path) -> list[Migration]:
    """Return migrations sorted by version, rejecting malformed or duplicate ones."""
    if not migrations_dir.is_dir():
        raise MigrationError(f"migrations directory not found: {migrations_dir}")
    found: dict[int, Migration] = {}
    for file in sorted(migrations_dir.iterdir()):
        if not file.is_file() or file.suffix != ".sql":
            continue
        match = _FILENAME_RE.match(file.name)
        if match is None:
            raise MigrationError(f"malformed migration filename: {file.name}")
        version = int(match.group(1))
        if version in found:
            raise MigrationError(f"duplicate migration version: {version:04d}")
        data = file.read_bytes()
        found[version] = Migration(
            version=version,
            name=match.group(2),
            path=file,
            sql=data.decode("utf-8"),
            checksum=hashlib.sha256(data).hexdigest(),
        )
    return [found[v] for v in sorted(found)]


def _applied(db: Database) -> dict[int, tuple[str, str]]:
    """Map version -> (name, checksum) for applied migrations, or empty if none."""
    try:
        rows = db.query_all("SELECT version, name, checksum FROM schema_migrations")
    except sqlite3.OperationalError:
        return {}  # schema_migrations does not exist yet (first run)
    return {int(r["version"]): (r["name"], r["checksum"]) for r in rows}


def _split_statements(sql: str) -> list[str]:
    """Split a controlled DDL script into statements.

    Migration files are plain DDL with no semicolons inside string literals, so
    comment-stripping and splitting on ``;`` is correct and keeps each migration
    atomic within one explicit transaction.
    """
    no_comments = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    return [stmt.strip() for stmt in no_comments.split(";") if stmt.strip()]


def _db_has_objects(db: Database) -> bool:
    """True if the database already contains user schema objects.

    A database is "non-empty" — and therefore must be backed up before a
    migration touches it — if it holds any user table, index, view, or trigger,
    regardless of whether ``schema_migrations`` exists yet. A freshly created,
    genuinely empty database has no such objects.
    """
    row = db.query_one(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type IN ('table','index','view','trigger') AND name NOT LIKE 'sqlite_%'"
    )
    return row is not None and int(row[0]) > 0


def _fsync_path(path: Path) -> None:
    """Flush a file's contents to stable storage."""
    fd = os.open(str(path), os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup(db: Database, first_pending_version: int) -> Path:
    source = Path(db.path)
    backup_dir = source.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = utcnow_iso().replace(":", "").replace(".", "")
    target = backup_dir / f"pre-{first_pending_version:04d}-{stamp}.db"
    dest = sqlite3.connect(str(target))
    try:
        src = sqlite3.connect(db.path)
        try:
            src.backup(dest)
        finally:
            src.close()
        dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        dest.close()
    _fsync_path(target)  # durable before the migration begins
    return target


@dataclass(frozen=True)
class MigrationResult:
    schema_version: int
    applied: list[int]
    backup_path: str | None


def run_migrations(db: Database, migrations_dir: Path | None = None) -> MigrationResult:
    """Verify applied migrations, apply pending ones, and return the schema version."""
    directory = migrations_dir or default_migrations_dir()
    discovered = discover(directory)
    if not discovered:
        raise MigrationError(f"no migrations found in {directory}")
    by_version = {m.version: m for m in discovered}
    applied = _applied(db)
    max_known = max(by_version)

    # Reject a database whose schema is newer than this application knows about.
    # This takes precedence over the per-migration checks below: an applied
    # migration beyond max_known is the "newer database" case, not drift.
    if applied and max(applied) > max_known:
        raise MigrationError(
            f"database schema version {max(applied):04d} is newer than the "
            f"application (max known {max_known:04d})"
        )

    # Verify every applied migration still matches its on-disk source.
    for version, (name, checksum) in applied.items():
        known = by_version.get(version)
        if known is None:
            raise MigrationError(
                f"applied migration {version:04d} ({name}) is missing from {directory}"
            )
        if known.checksum != checksum:
            raise MigrationError(
                f"checksum drift in applied migration {version:04d} ({name}): "
                "the file changed after it was applied"
            )

    pending = [m for m in discovered if m.version not in applied]
    backup_path: str | None = None
    if pending and _db_has_objects(db):
        # Existing non-empty database with migrations to apply: protect it first.
        backup_path = str(_backup(db, pending[0].version))

    applied_now: list[int] = []
    for migration in pending:
        try:
            with db.transaction() as conn:
                for statement in _split_statements(migration.sql):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    (migration.version, migration.name, migration.checksum, utcnow_iso()),
                )
        except sqlite3.Error as exc:
            raise MigrationError(
                f"migration {migration.version:04d} ({migration.name}) failed and was "
                f"rolled back: {exc}"
            ) from exc
        applied_now.append(migration.version)

    return MigrationResult(
        schema_version=max_known,
        applied=applied_now,
        backup_path=backup_path,
    )
