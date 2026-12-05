-- 0003_runner_lifecycle.sql — M3 Runner Lifecycle.
-- One durable record per runner the Coordinator provisions for a task. Derived
-- runner states (provisioning / ready / ended) come from the timestamps; there
-- is no separate state column. No browser/session columns (those are M4+).

CREATE TABLE runner_sessions (
  id            TEXT PRIMARY KEY,                       -- ULID, authoritative identity
  task_id       TEXT NOT NULL REFERENCES tasks(id),
  pod_name      TEXT NOT NULL UNIQUE,                   -- deterministic tb-<id>
  started_at    TEXT NOT NULL,                          -- provisioning intent recorded
  ready_at      TEXT,                                   -- executor reported ready
  ended_at      TEXT,                                   -- lifecycle end
  exit_reason   TEXT CHECK (exit_reason IN (
                  'task_finished','spawn_failed','ready_timeout','heartbeat_lost','oom',
                  'operator_abort','lockdown','shutdown','unexpected_shutdown')),
  peak_mem_mb   INTEGER,
  CHECK (peak_mem_mb IS NULL OR peak_mem_mb >= 0),
  CHECK ((ended_at IS NULL AND exit_reason IS NULL)
      OR (ended_at IS NOT NULL AND exit_reason IS NOT NULL))
);

-- At most one open (not-yet-ended) runner session per task.
CREATE UNIQUE INDEX uq_runner_active ON runner_sessions(task_id) WHERE ended_at IS NULL;

CREATE INDEX idx_runner_task ON runner_sessions(task_id);
