-- 0002_task_state_core.sql — M2 Task & State Core.
-- Durable tasks with the frozen state machine, per-task budgets, a task-scoped
-- target-authorization registry, and the consequential hash-chained audit log.
-- Authentication (operators) and lockdown (system_state) are deferred to M9, so
-- there is no operator_id column yet (single operator is implicit in M2).

CREATE TABLE tasks (
  id              TEXT PRIMARY KEY,
  state           TEXT NOT NULL CHECK (state IN (
                    'queued','starting','running','awaiting_approval','operator_control',
                    'completed','failed','aborted')),
  state_reason    TEXT,
  state_version   INTEGER NOT NULL DEFAULT 0,
  title           TEXT NOT NULL,
  instructions    TEXT NOT NULL,
  source_channel  TEXT NOT NULL CHECK (source_channel IN ('api','web','telegram','webhook')),
  submission_key  TEXT NOT NULL,
  result_json     TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  started_at      TEXT,
  finished_at     TEXT,
  UNIQUE (source_channel, submission_key)
);

CREATE INDEX idx_tasks_state ON tasks(state);

CREATE INDEX idx_tasks_created ON tasks(created_at);

CREATE TABLE task_budgets (
  task_id              TEXT PRIMARY KEY REFERENCES tasks(id),
  max_wall_sec         INTEGER NOT NULL CHECK (max_wall_sec > 0),
  max_model_calls      INTEGER NOT NULL CHECK (max_model_calls > 0),
  max_cost_micro_usd   INTEGER NOT NULL CHECK (max_cost_micro_usd > 0),
  max_actions          INTEGER NOT NULL CHECK (max_actions > 0),
  used_model_calls     INTEGER NOT NULL DEFAULT 0,
  used_cost_micro_usd  INTEGER NOT NULL DEFAULT 0,
  used_actions         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE target_authorizations (
  id           TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL REFERENCES tasks(id),
  -- The frozen architecture defines four kinds. M2 application code materializes
  -- and accepts only 'operator_provided' and 'system_configured'; the other two
  -- arrive in M6/M7 without a table rebuild. (M6/M7/M11 FK columns are added later.)
  kind         TEXT NOT NULL CHECK (kind IN (
                 'operator_provided','skill_preauthorized',
                 'operator_approved_discovered','system_configured')),
  origin       TEXT NOT NULL,
  path_prefix  TEXT NOT NULL DEFAULT '/',
  label        TEXT NOT NULL,
  -- Durable creation order. ULIDs are not monotonic within a millisecond and
  -- granted_at can tie, so ordinal is the authoritative order for initial
  -- navigation and task-detail. It never changes, including after a revoke.
  ordinal      INTEGER NOT NULL CHECK (ordinal >= 0),
  granted_at   TEXT NOT NULL,
  revoked_at   TEXT,
  UNIQUE (task_id, ordinal)
);

CREATE INDEX idx_tauth_task ON target_authorizations(task_id);

CREATE TABLE audit_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at    TEXT NOT NULL,
  task_id       TEXT REFERENCES tasks(id),
  event_type    TEXT NOT NULL,
  actor         TEXT NOT NULL CHECK (actor IN ('operator','system','planner','gate','executor','verifier')),
  payload_json  TEXT NOT NULL CHECK (json_valid(payload_json)),
  prev_hash     TEXT NOT NULL,
  hash          TEXT NOT NULL
);

CREATE INDEX idx_audit_task ON audit_events(task_id, id);

CREATE TABLE audit_chain_head (
  id             INTEGER PRIMARY KEY CHECK (id = 1),
  last_event_id  INTEGER NOT NULL,
  last_hash      TEXT NOT NULL,
  verified_at    TEXT
);

INSERT INTO audit_chain_head (id, last_event_id, last_hash, verified_at)
  VALUES (1, 0, '0000000000000000000000000000000000000000000000000000000000000000', NULL);
