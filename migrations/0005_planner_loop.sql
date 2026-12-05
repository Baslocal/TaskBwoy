-- 0005_planner_loop.sql — M5 Model Gateway & Planner Loop.
-- Adds the planner's durable state:
--   * model_calls: one row per PROVIDER ATTEMPT, with a durable pre-call
--     reservation (outcome='reserved', reserved_cost_micro_usd) that is settled
--     after the call (terminal outcome, actual cost_micro_usd, latency, settled_at).
--     Prompts/completions are NEVER stored; only prompt_sha256 + accounting.
--   * actions: one row per planner-proposed next_action, its Gate decision and
--     its outcome. A browser action goes straight to status='dispatched' once the
--     Gate allows it (write-ahead: committed before the UDS execute frame).
--   * completion_checks: one row per finish verification (accepted/rejected).
-- Also extends M4 observations with action_id (the action a post-initial
-- observation resulted from; NULL for the initial / post-handoff capture) and a
-- durable per-task obs_seq. obs_seq is the authoritative "latest observation"
-- order (MAX(obs_seq)); created_at is millisecond-precision and ULIDs are not
-- monotonic within a millisecond, so neither is relied on (cf. ordinal in 0002).
-- No table rebuild: obs_seq is added NOT NULL with a transient DEFAULT 0, then
-- backfilled per task in (created_at, id) order and made unique per task by index.

CREATE TABLE model_calls (
  id                      TEXT PRIMARY KEY,                    -- ULID
  task_id                 TEXT NOT NULL REFERENCES tasks(id),
  purpose                 TEXT NOT NULL CHECK (purpose IN ('planner','verifier')),
  route                   TEXT NOT NULL,                       -- named route from config
  provider                TEXT NOT NULL,
  model                   TEXT NOT NULL,
  outcome                 TEXT NOT NULL CHECK (outcome IN (
                            'reserved','ok','provider_error','invalid_output','timeout','outcome_unknown')),
  reserved_cost_micro_usd INTEGER NOT NULL,                    -- reserved before the call (route entry cap)
  input_tokens            INTEGER NOT NULL DEFAULT 0,
  output_tokens           INTEGER NOT NULL DEFAULT 0,
  cost_micro_usd          INTEGER NOT NULL DEFAULT 0,          -- actual, settled after the call (rounded up)
  latency_ms              INTEGER,                             -- NULL until settled
  prompt_sha256           TEXT NOT NULL,                       -- prompts/completions are NOT stored
  created_at              TEXT NOT NULL,                       -- reservation time
  settled_at              TEXT                                 -- NULL while outcome='reserved'
);

CREATE INDEX idx_mc_task ON model_calls(task_id);

CREATE TABLE actions (
  id                       TEXT PRIMARY KEY,                   -- ULID
  task_id                  TEXT NOT NULL REFERENCES tasks(id),
  seq                      INTEGER NOT NULL,                   -- per-task monotonic planning order
  planner_call_id          TEXT NOT NULL REFERENCES model_calls(id),
  observation_id           TEXT REFERENCES observations(id),   -- observation the action was planned against
  action_type              TEXT NOT NULL CHECK (action_type IN (
                             'navigate','click','type','select_option','press_key','scroll',
                             'wait_for','extract','download','fill_credential',
                             'finish','give_up','request_target','request_handoff')),
  params_json              TEXT NOT NULL CHECK (json_valid(params_json)),  -- typed; never a secret
  target_authorization_id  TEXT REFERENCES target_authorizations(id),      -- required for browser actions
  gate_decision            TEXT NOT NULL CHECK (gate_decision IN ('allowed','rejected','approval_required')),
  gate_reason              TEXT,
  status                   TEXT NOT NULL CHECK (status IN (
                             'rejected','awaiting_approval','denied','expired','cancelled',
                             'dispatched','succeeded','failed','outcome_unknown','accepted')),
  proposed_at              TEXT NOT NULL,
  dispatched_at            TEXT,
  finished_at              TEXT,
  result_json              TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  UNIQUE (task_id, seq)
);

-- At most one in-flight action per task (a dispatched browser action, or a finish
-- while its verification runs). M5 never writes 'awaiting_approval' (that is M6).
CREATE UNIQUE INDEX uq_action_inflight ON actions(task_id)
  WHERE status IN ('awaiting_approval','dispatched');

CREATE TABLE completion_checks (
  id                TEXT PRIMARY KEY,                          -- ULID
  task_id           TEXT NOT NULL REFERENCES tasks(id),
  finish_action_id  TEXT NOT NULL UNIQUE REFERENCES actions(id),
  verifier_call_id  TEXT REFERENCES model_calls(id),           -- NULL if deterministic checks failed first
  verdict           TEXT NOT NULL CHECK (verdict IN ('accepted','rejected')),
  reason            TEXT NOT NULL,
  created_at        TEXT NOT NULL
);

-- Extend M4 observations. action_id is a nullable FK to the new actions table;
-- obs_seq is a durable per-task insertion counter.
ALTER TABLE observations ADD COLUMN action_id TEXT REFERENCES actions(id);
ALTER TABLE observations ADD COLUMN obs_seq INTEGER NOT NULL DEFAULT 0;

-- Backfill obs_seq per task as a 1-based rank in (created_at, id) order. The
-- transient DEFAULT 0 permits adding the NOT NULL column to a non-empty table;
-- after this backfill no row is 0 (each task's observations are 1..N). M4 tasks
-- hold exactly one observation, so this is simply 1.
UPDATE observations SET obs_seq = (
  SELECT COUNT(*) FROM observations o2
  WHERE o2.task_id = observations.task_id
    AND (o2.created_at < observations.created_at
         OR (o2.created_at = observations.created_at AND o2.id <= observations.id))
);

CREATE UNIQUE INDEX uq_obs_seq ON observations(task_id, obs_seq);
