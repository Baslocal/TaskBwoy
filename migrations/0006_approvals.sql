-- 0006_approvals.sql — M6 Approvals & Discovered Targets.
-- Adds durable operator approvals and the discovered-target authorization link:
--   * approvals: one row per gated action (kind='action') or requested target
--     (kind='target' <= request_target). A pending approval blocks the task
--     (tasks.state='awaiting_approval'); at most one pending per task
--     (uq_approval_pending). Decisions (approved/denied/expired/cancelled) are
--     terminal and timestamped; expiry fails the task with 'approval_expired'.
--   * target_authorizations.approval_id: links an 'operator_approved_discovered'
--     authorization to the 'target' approval that granted it (required for that
--     kind; enforced in application code since SQLite ALTER cannot add a
--     conditional CHECK). NULL for the other three kinds.
-- The M5 actions schema already provisions the M6 action statuses
-- (awaiting_approval/denied/expired/cancelled) and gate_decision='approval_required',
-- and uq_action_inflight already counts 'awaiting_approval' — so actions is unchanged.
-- Forward-only; no table rebuild; preserves existing data and applied checksums.

CREATE TABLE approvals (
  id                TEXT PRIMARY KEY,                                    -- ULID
  task_id           TEXT NOT NULL REFERENCES tasks(id),
  action_id         TEXT NOT NULL UNIQUE REFERENCES actions(id),         -- the gated action / request_target action
  kind              TEXT NOT NULL CHECK (kind IN ('action','target')),   -- 'target' <= request_target
  requested_origin  TEXT,                                                -- for kind='target' (normalized scheme://host[:port])
  requested_prefix  TEXT,                                                -- for kind='target'
  reason            TEXT NOT NULL,                                       -- gate reason shown to the operator
  state             TEXT NOT NULL CHECK (state IN ('pending','approved','denied','expired','cancelled')),
  requested_at      TEXT NOT NULL,
  expires_at        TEXT NOT NULL,
  decided_at        TEXT,
  decided_via       TEXT CHECK (decided_via IN ('api','cli','web','telegram')),
  decision_note     TEXT
);

-- At most one pending approval per task (a pending approval blocks the loop).
CREATE UNIQUE INDEX uq_approval_pending ON approvals(task_id) WHERE state = 'pending';
CREATE INDEX idx_approval_task ON approvals(task_id);
CREATE INDEX idx_approval_state ON approvals(state);

-- Link a discovered-target authorization to the 'target' approval that granted it.
-- Required when kind='operator_approved_discovered' (enforced in application code);
-- NULL for operator_provided / skill_preauthorized / system_configured.
ALTER TABLE target_authorizations ADD COLUMN approval_id TEXT REFERENCES approvals(id);
