-- 0001_foundation.sql — M1 Coordinator Foundation.
-- Creates only the two tables M1 requires. The schema_migrations bookkeeping
-- row for this migration is inserted by the migration runner, not here.

CREATE TABLE schema_migrations (
  version     INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  checksum    TEXT NOT NULL,
  applied_at  TEXT NOT NULL
);

CREATE TABLE service_runs (
  id                   TEXT PRIMARY KEY,
  version              TEXT NOT NULL,
  started_at           TEXT NOT NULL,
  ready_at             TEXT,
  clean_stop_at        TEXT,
  unclean_detected_at  TEXT
);
