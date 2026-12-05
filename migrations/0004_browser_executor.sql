-- 0004_browser_executor.sql — M4 Browser Executor.
-- One sanitized snapshot of the browser state per capture. The Coordinator
-- writes a row only after sanitizing the raw executor observation; the raw
-- observation and any screenshot bytes never land in SQLite (screenshot_path
-- points at a size-capped artifact file under data/artifacts/<task_id>/).
-- covering_target_ref is NULL when no active authorization covers the final URL
-- (the page is unauthorized). The M5 action_id column is added by a later
-- migration, not here.

CREATE TABLE observations (
  id                   TEXT PRIMARY KEY,                       -- ULID; planner (M5) references element refs by observation id
  task_id              TEXT NOT NULL REFERENCES tasks(id),
  runner_session_id    TEXT NOT NULL REFERENCES runner_sessions(id),
  url                  TEXT NOT NULL,                          -- final URL after redirects, as observed
  title                TEXT,
  covering_target_ref  TEXT REFERENCES target_authorizations(id),  -- NULL ⇒ page unauthorized
  sanitized_json       TEXT NOT NULL CHECK (json_valid(sanitized_json)),  -- size-capped, Coordinator-sanitized
  screenshot_path      TEXT,                                   -- under data/artifacts/<task_id>/, or NULL
  created_at           TEXT NOT NULL
);

CREATE INDEX idx_obs_task ON observations(task_id, created_at);
