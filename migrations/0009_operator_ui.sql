-- 0009_operator_ui.sql — M9 Operator Web UI & Ingress.
-- Adds operator authentication (operators), the durable lockdown flag
-- (system_state), Web UI login sessions (ui_sessions), and tasks.operator_id.
--
-- The operator ROW is deliberately NOT created here. `taskbwoy operator init`
-- (host-local, direct DB) creates operator id=1 with an argon2id token hash and
-- backfills existing tasks to operator_id=1. Adding operator_id with a NULL
-- default leaves existing rows NULL, which keeps the foreign key satisfied
-- (foreign_keys=ON) on an upgrade without inserting a usable default token or a
-- login-capable uninitialized operator (docs/06 M9; migration + init sequence).
-- Until init runs no principal can authenticate, so no new task is created and
-- no row is left with a NULL operator_id after bootstrap.
--
-- system_state is seeded with lockdown off so the durable lockdown flag exists
-- from the moment schema v9 is reached, on both fresh and upgraded databases.

CREATE TABLE operators (
  id                 INTEGER PRIMARY KEY CHECK (id = 1),   -- single operator, enforced by schema
  display_name       TEXT NOT NULL,
  api_token_hash     TEXT NOT NULL,                        -- argon2id
  telegram_user_id   INTEGER UNIQUE,                       -- set in M10
  created_at         TEXT NOT NULL,
  token_rotated_at   TEXT
);

CREATE TABLE system_state (
  id                   INTEGER PRIMARY KEY CHECK (id = 1),
  lockdown             INTEGER NOT NULL DEFAULT 0 CHECK (lockdown IN (0,1)),
  lockdown_changed_at  TEXT,
  lockdown_reason      TEXT
);

CREATE TABLE ui_sessions (
  id            TEXT PRIMARY KEY,
  token_hash    TEXT NOT NULL UNIQUE,                       -- sha256 of the opaque cookie token
  created_at    TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  revoked_at    TEXT
);

CREATE INDEX idx_ui_sessions_expires ON ui_sessions(expires_at);

ALTER TABLE tasks ADD COLUMN operator_id INTEGER REFERENCES operators(id);

INSERT INTO system_state (id, lockdown) VALUES (1, 0);
