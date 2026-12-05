# 03 — Data Model and Interface Contracts

> This document defines TaskBwoy's data model, the SQLite schema at v1, the task state machine, the `next_action` schema, target authorization, approvals, audit, budgets, model routing, and the contracts between processes.
> It is the authoritative source for every data shape mentioned in `02_SYSTEM_ARCHITECTURE.md`.
>
> Revision 2 (2026-10-06): reconciliation pass.

---

## Principles

- **State is authoritative.** Tables such as `tasks`, `actions`, and `approvals` are the truth. The audit chain records consequential events about them. Nothing is rebuilt from the audit log.
- **Telemetry is not audit.** Host-pressure samples, heartbeats, latency samples, and debug detail go to logs and `/v1/health`, never to the audit chain.
- **Money is integer micro-USD** (`1 USD = 1_000_000`). No `REAL` money columns. LiteLLM's float cost is converted once, at the gateway boundary, rounding **up**.
- **Exact relationships.** Every action belongs to one task, references the model call that proposed it, and references the target authorization that permits it.
- **Immutability by construction**: skill versions and audit events are insert-only.
- **Do not over-normalize.** Typed per-action parameters and small lists live in validated JSON columns. They are not split into tables merely because they could be.
- **Each table is created by the milestone that first needs it.** The SQL below is the v1 end state. Columns referencing later tables are added by that later milestone's migration (`ALTER TABLE … ADD COLUMN … REFERENCES …`). Adding a constraint to an existing table uses SQLite's standard table-rebuild procedure inside the migration.

---

## Domain Entities

| Entity | Purpose | Introduced |
|---|---|---|
| ServiceRun | One Coordinator process lifetime; detects unclean stops. | M1 |
| Operator | The single human principal. | M9 |
| Task | One unit of operator intent, submission to terminal state. | M2 |
| TaskBudget | Per-task limits and usage. | M2 |
| TargetAuthorization | A destination scope that automation may act on, with kind and provenance. | M2 |
| AuditEvent | One immutable, hash-chained consequential event. | M2 |
| SystemState | Lockdown flag. | M9 |
| RunnerSession | One runner pod servicing one task. | M3 |
| Observation | One sanitized snapshot of the browser state. | M4 |
| ModelCall | One provider call with accounting. | M5 |
| Action | One planner-proposed `next_action`, its Gate decision, and its outcome. | M5 |
| CompletionCheck | One verification of a `finish` claim. | M5 |
| Approval | One operator decision on a gated action or a requested target. | M6 |
| Skill / SkillVersion | A named skill and its immutable, hash-identified versions. | M7 |
| CredentialRef | Metadata for a Broker-held credential. Never the value. | M8 |
| CredentialGrant | One one-use grant issued for one action. | M8 |
| UiSession | A Web UI login session. | M9 |
| WebhookNonce | Replay protection for webhook submissions. | M10 |
| HandoffSession | One period of operator browser control. | M11 |
| BrowserProfile / ProfileLease | A named persistent profile and its exclusive lease. | M12 |

---

## Schema v1 (SQLite WAL)

Connection pragmas: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout` from config.
Timestamps: UTC ISO-8601 text with `Z`. IDs: ULIDs (text) except `operators`, `skills`, `audit_events`.
JSON columns are `TEXT` with `CHECK(json_valid(col))` and are validated by Pydantic before write.

### M1 — Foundation

```sql
CREATE TABLE schema_migrations (
  version     INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  checksum    TEXT NOT NULL,          -- sha256 of the migration file bytes
  applied_at  TEXT NOT NULL
);

CREATE TABLE service_runs (
  id                   TEXT PRIMARY KEY,   -- ULID
  version              TEXT NOT NULL,      -- app version
  started_at           TEXT NOT NULL,
  ready_at             TEXT,
  clean_stop_at        TEXT,               -- set as the last write of graceful shutdown
  unclean_detected_at  TEXT                -- set by the next boot if clean_stop_at was never written
);
```

At boot, any earlier `service_runs` row with neither `clean_stop_at` nor `unclean_detected_at` is stamped `unclean_detected_at`, and startup recovery runs. Later milestones extend recovery to tasks, runners, grants, and handoffs.

### M2 — Task & state core

> Auth (`operators`) and lockdown (`system_state`) are deferred to M9, so M2's
> `tasks` has no `operator_id` yet (single operator is implicit); M9 adds the
> `operators` table and the `operator_id` column by `ALTER TABLE`.

```sql
CREATE TABLE tasks (
  id                TEXT PRIMARY KEY,
  state             TEXT NOT NULL CHECK (state IN (
                      'queued','starting','running','awaiting_approval','operator_control',
                      'completed','failed','aborted')),
  state_reason      TEXT,                                  -- machine token, e.g. 'budget_cost_exceeded'
  state_version     INTEGER NOT NULL DEFAULT 0,            -- optimistic concurrency on transitions
  title             TEXT NOT NULL,
  instructions      TEXT NOT NULL,
  source_channel    TEXT NOT NULL CHECK (source_channel IN ('api','web','telegram','webhook')),
  submission_key    TEXT NOT NULL,                         -- per-channel idempotency key
  result_json       TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  started_at        TEXT,
  finished_at       TEXT,
  UNIQUE (source_channel, submission_key)
  -- M9 adds: operator_id INTEGER REFERENCES operators(id)
  -- M7 adds: skill_version_id TEXT REFERENCES skill_versions(id)
  -- M12 adds: profile_id TEXT REFERENCES browser_profiles(id)
);
CREATE INDEX idx_tasks_state   ON tasks(state);
CREATE INDEX idx_tasks_created ON tasks(created_at);

CREATE TABLE task_budgets (
  task_id               TEXT PRIMARY KEY REFERENCES tasks(id),
  max_wall_sec          INTEGER NOT NULL CHECK (max_wall_sec > 0),
  max_model_calls       INTEGER NOT NULL CHECK (max_model_calls > 0),
  max_cost_micro_usd    INTEGER NOT NULL CHECK (max_cost_micro_usd > 0),
  max_actions           INTEGER NOT NULL CHECK (max_actions > 0),
  used_model_calls      INTEGER NOT NULL DEFAULT 0,
  used_cost_micro_usd   INTEGER NOT NULL DEFAULT 0,
  used_actions          INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE target_authorizations (
  id                 TEXT PRIMARY KEY,                     -- exposed to the planner as target_ref
  task_id            TEXT NOT NULL REFERENCES tasks(id),
  kind               TEXT NOT NULL CHECK (kind IN (
                       'operator_provided','skill_preauthorized',
                       'operator_approved_discovered','system_configured')),
  origin             TEXT NOT NULL,                        -- scheme://host[:port], normalized
  path_prefix        TEXT NOT NULL DEFAULT '/',
  label              TEXT NOT NULL,                        -- shown to planner and operator
  ordinal            INTEGER NOT NULL CHECK (ordinal >= 0),-- durable creation order (see below)
  granted_at         TEXT NOT NULL,
  revoked_at         TEXT,
  UNIQUE (task_id, ordinal)
  -- M6 adds: approval_id TEXT REFERENCES approvals(id)          (required when kind='operator_approved_discovered')
  -- M7 adds: skill_version_id TEXT REFERENCES skill_versions(id) (required when kind='skill_preauthorized')
  -- M11 adds: handoff_id TEXT REFERENCES handoff_sessions(id)    (set when granted on handoff return)
);
CREATE INDEX idx_tauth_task ON target_authorizations(task_id);

CREATE TABLE audit_events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at   TEXT NOT NULL,
  task_id      TEXT REFERENCES tasks(id),                  -- NULL for system-scope events
  event_type   TEXT NOT NULL,
  actor        TEXT NOT NULL CHECK (actor IN ('operator','system','planner','gate','executor','verifier')),
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  prev_hash    TEXT NOT NULL,
  hash         TEXT NOT NULL
);
CREATE INDEX idx_audit_task ON audit_events(task_id, id);

CREATE TABLE audit_chain_head (
  id             INTEGER PRIMARY KEY CHECK (id = 1),
  last_event_id  INTEGER NOT NULL,
  last_hash      TEXT NOT NULL,
  verified_at    TEXT
);
```

### M3 — Runner lifecycle

```sql
CREATE TABLE runner_sessions (
  id            TEXT PRIMARY KEY,
  task_id       TEXT NOT NULL REFERENCES tasks(id),
  pod_name      TEXT NOT NULL UNIQUE,
  started_at    TEXT NOT NULL,
  ready_at      TEXT,
  ended_at      TEXT,
  exit_reason   TEXT CHECK (exit_reason IN (
                  'task_finished','spawn_failed','ready_timeout','heartbeat_lost','oom',
                  'operator_abort','lockdown','shutdown','unexpected_shutdown')),
  peak_mem_mb   INTEGER
);
CREATE UNIQUE INDEX uq_runner_active ON runner_sessions(task_id) WHERE ended_at IS NULL;
```

### M4 — Browser executor

```sql
CREATE TABLE observations (
  id                    TEXT PRIMARY KEY,                  -- planner references element refs by observation id
  task_id               TEXT NOT NULL REFERENCES tasks(id),
  runner_session_id     TEXT NOT NULL REFERENCES runner_sessions(id),
  url                   TEXT NOT NULL,
  title                 TEXT,
  covering_target_ref   TEXT REFERENCES target_authorizations(id),   -- NULL ⇒ page unauthorized
  sanitized_json        TEXT NOT NULL CHECK (json_valid(sanitized_json)),  -- size-capped
  screenshot_path       TEXT,                              -- under data/artifacts/<task_id>/
  created_at            TEXT NOT NULL
  -- M5 adds (migration 0005, ALTER TABLE ADD COLUMN + backfill + unique index, no
  --   rebuild): action_id TEXT REFERENCES actions(id) (NULL for initial / post-handoff
  --   observation); obs_seq INTEGER NOT NULL (transient DEFAULT 0, backfilled per task)
  --   with a UNIQUE(task_id, obs_seq) index — a durable per-task insertion counter;
  --   latest observation = MAX(obs_seq).
);
CREATE INDEX idx_obs_task ON observations(task_id, created_at);
```

### M5 — Planner loop

```sql
CREATE TABLE model_calls (
  id                      TEXT PRIMARY KEY,
  task_id                 TEXT NOT NULL REFERENCES tasks(id),
  purpose                 TEXT NOT NULL CHECK (purpose IN ('planner','verifier')),
  route                   TEXT NOT NULL,                       -- named route from config
  provider                TEXT NOT NULL,
  model                   TEXT NOT NULL,
  outcome                 TEXT NOT NULL CHECK (outcome IN (
                            'reserved','ok','provider_error','invalid_output','timeout','outcome_unknown')),
  reserved_cost_micro_usd INTEGER NOT NULL,                    -- reserved before the call (entry cap); durable pre-call reservation
  input_tokens            INTEGER NOT NULL DEFAULT 0,
  output_tokens           INTEGER NOT NULL DEFAULT 0,
  cost_micro_usd          INTEGER NOT NULL DEFAULT 0,          -- actual, settled after the call (rounded up)
  latency_ms              INTEGER,                             -- NULL until settled
  prompt_sha256           TEXT NOT NULL,                       -- prompts/completions are not stored
  created_at              TEXT NOT NULL,                       -- reservation time
  settled_at              TEXT                                 -- NULL while outcome='reserved'
);
CREATE INDEX idx_mc_task ON model_calls(task_id);

CREATE TABLE actions (
  id                        TEXT PRIMARY KEY,
  task_id                   TEXT NOT NULL REFERENCES tasks(id),
  seq                       INTEGER NOT NULL,
  planner_call_id           TEXT NOT NULL REFERENCES model_calls(id),
  observation_id            TEXT REFERENCES observations(id),            -- observation the action was planned against
  action_type               TEXT NOT NULL CHECK (action_type IN (
                              'navigate','click','type','select_option','press_key','scroll',
                              'wait_for','extract','download','fill_credential',
                              'finish','give_up','request_target','request_handoff')),
  params_json               TEXT NOT NULL CHECK (json_valid(params_json)), -- typed; never a secret
  target_authorization_id   TEXT REFERENCES target_authorizations(id),   -- required for browser actions
  gate_decision             TEXT NOT NULL CHECK (gate_decision IN ('allowed','rejected','approval_required')),
  gate_reason               TEXT,
  status                    TEXT NOT NULL CHECK (status IN (
                              'rejected','awaiting_approval','denied','expired','cancelled',
                              'dispatched','succeeded','failed','outcome_unknown','accepted')),
  proposed_at               TEXT NOT NULL,
  dispatched_at             TEXT,
  finished_at               TEXT,
  result_json               TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  UNIQUE (task_id, seq)
  -- M8 adds: credential_ref_id TEXT REFERENCES credential_refs(id)
);
CREATE UNIQUE INDEX uq_action_inflight ON actions(task_id)
  WHERE status IN ('awaiting_approval','dispatched');                  -- at most one in flight per task

CREATE TABLE completion_checks (
  id               TEXT PRIMARY KEY,
  task_id          TEXT NOT NULL REFERENCES tasks(id),
  finish_action_id TEXT NOT NULL UNIQUE REFERENCES actions(id),
  verifier_call_id TEXT REFERENCES model_calls(id),                      -- NULL if deterministic checks failed first
  verdict          TEXT NOT NULL CHECK (verdict IN ('accepted','rejected')),
  reason           TEXT NOT NULL,
  created_at       TEXT NOT NULL
);
```

`status = 'accepted'` applies to control actions (`finish`, `give_up`, `request_target`, `request_handoff`) once the Coordinator has acted on them.

### M6 — Approvals

```sql
CREATE TABLE approvals (
  id                TEXT PRIMARY KEY,
  task_id           TEXT NOT NULL REFERENCES tasks(id),
  action_id         TEXT NOT NULL UNIQUE REFERENCES actions(id),
  kind              TEXT NOT NULL CHECK (kind IN ('action','target')),   -- 'target' ⇐ request_target
  requested_origin  TEXT,                                                -- for kind='target'
  requested_prefix  TEXT,
  reason            TEXT NOT NULL,                                       -- gate reason shown to operator
  state             TEXT NOT NULL CHECK (state IN ('pending','approved','denied','expired','cancelled')),
  requested_at      TEXT NOT NULL,
  expires_at        TEXT NOT NULL,
  decided_at        TEXT,
  decided_via       TEXT CHECK (decided_via IN ('api','cli','web','telegram')),
  decision_note     TEXT
);
CREATE UNIQUE INDEX uq_approval_pending ON approvals(task_id) WHERE state = 'pending';
```

### M7 — Skills

```sql
CREATE TABLE skills (
  id                 INTEGER PRIMARY KEY,
  name               TEXT NOT NULL UNIQUE,
  active_version_id  TEXT REFERENCES skill_versions(id),   -- mutable pointer; versions are not
  enabled            INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  created_at         TEXT NOT NULL
);

CREATE TABLE skill_versions (
  id               TEXT PRIMARY KEY,
  skill_id         INTEGER NOT NULL REFERENCES skills(id),
  version          TEXT NOT NULL,
  manifest_sha256  TEXT NOT NULL UNIQUE,                   -- sha256 of canonical manifest JSON
  manifest_json    TEXT NOT NULL CHECK (json_valid(manifest_json)),   -- canonical form
  installed_at     TEXT NOT NULL,
  UNIQUE (skill_id, version)
);
-- Convention test: no UPDATE/DELETE statement targets skill_versions.
```

### M8 — Credentials (metadata only; values live in the Broker)

```sql
CREATE TABLE credential_refs (
  id                    TEXT PRIMARY KEY,
  name                  TEXT NOT NULL UNIQUE,
  kind                  TEXT NOT NULL CHECK (kind IN ('username','password','totp','secret_text')),
  bound_origins_json    TEXT NOT NULL CHECK (json_valid(bound_origins_json)),  -- origins where fill is permitted
  broker_key            TEXT NOT NULL UNIQUE,              -- opaque Broker identifier
  created_at            TEXT NOT NULL,
  deleted_at            TEXT,
  last_used_at          TEXT
);

CREATE TABLE credential_grants (
  id                  TEXT PRIMARY KEY,                    -- Broker-issued grant id (not a secret on its own)
  action_id           TEXT NOT NULL UNIQUE REFERENCES actions(id),
  credential_ref_id   TEXT NOT NULL REFERENCES credential_refs(id),
  runner_session_id   TEXT NOT NULL REFERENCES runner_sessions(id),
  target_origin       TEXT NOT NULL,
  issued_at           TEXT NOT NULL,
  expires_at          TEXT NOT NULL,
  outcome             TEXT CHECK (outcome IN ('filled','fill_failed','expired','revoked')),
  finished_at         TEXT
);
```

### M9 — Operator UI

```sql
CREATE TABLE operators (
  id                 INTEGER PRIMARY KEY CHECK (id = 1),   -- single operator, enforced by schema
  display_name       TEXT NOT NULL,
  api_token_hash     TEXT NOT NULL,                        -- argon2id
  telegram_user_id   INTEGER UNIQUE,                       -- set in M10
  created_at         TEXT NOT NULL,
  token_rotated_at   TEXT
);
-- M9 also adds operator_id to tasks: ALTER TABLE tasks ADD COLUMN
--   operator_id INTEGER REFERENCES operators(id); existing rows backfill to 1.

CREATE TABLE system_state (
  id                   INTEGER PRIMARY KEY CHECK (id = 1),
  lockdown             INTEGER NOT NULL DEFAULT 0 CHECK (lockdown IN (0,1)),
  lockdown_changed_at  TEXT,
  lockdown_reason      TEXT
);

CREATE TABLE ui_sessions (
  id            TEXT PRIMARY KEY,
  token_hash    TEXT NOT NULL UNIQUE,
  created_at    TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  revoked_at    TEXT
);
```

### M10 — Webhook

```sql
CREATE TABLE webhook_nonces (
  nonce        TEXT PRIMARY KEY,
  received_at  TEXT NOT NULL                     -- pruned after the replay window
);
```

### M11 — Human handoff

```sql
CREATE TABLE handoff_sessions (
  id                  TEXT PRIMARY KEY,
  task_id             TEXT NOT NULL REFERENCES tasks(id),
  runner_session_id   TEXT NOT NULL REFERENCES runner_sessions(id),
  requested_by        TEXT NOT NULL CHECK (requested_by IN ('operator','planner')),
  started_at          TEXT NOT NULL,
  ended_at            TEXT,
  end_reason          TEXT CHECK (end_reason IN ('returned','aborted','runner_lost','shutdown','unexpected_shutdown'))
);
CREATE UNIQUE INDEX uq_handoff_active ON handoff_sessions(task_id) WHERE ended_at IS NULL;
```

Browser-control owner is derived: an open `handoff_sessions` row for the task ⇒ `operator`; otherwise `automation`.

### M12 — Persistent profiles (if A2 is acknowledged)

```sql
CREATE TABLE browser_profiles (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL UNIQUE,
  volume_name   TEXT NOT NULL UNIQUE,            -- taskbwoy_profile_<id>
  created_at    TEXT NOT NULL,
  last_used_at  TEXT,
  deleted_at    TEXT
);

CREATE TABLE profile_leases (
  id                  TEXT PRIMARY KEY,
  profile_id          TEXT NOT NULL REFERENCES browser_profiles(id),
  task_id             TEXT NOT NULL UNIQUE REFERENCES tasks(id),
  acquired_at         TEXT NOT NULL,
  released_at         TEXT
);
CREATE UNIQUE INDEX uq_profile_lease_active ON profile_leases(profile_id) WHERE released_at IS NULL;
```

The lease is acquired in the same transaction as `queued → starting` and released in the same transaction as the task's terminal transition. A task that cannot acquire its profile's lease stays `queued`.

---

## Task State Machine

### States

| State | Meaning |
|---|---|
| `queued` | Accepted; waiting for lockdown-off, host pressure OK, and (if any) profile lease. |
| `starting` | Runner pod being spawned; initial observation pending. |
| `running` | Planning loop active; browser owned by automation. |
| `awaiting_approval` | One pending approval blocks the loop. |
| `operator_control` | Operator owns the browser (handoff). No planner actions are dispatched. |
| `completed` | Terminal. `finish` was accepted by completion verification. |
| `failed` | Terminal. Budget exceeded, give-up, verification exhausted, planner invalid output, runner lost, approval expired, or spawn failure. |
| `aborted` | Terminal. Operator abort, lockdown, graceful shutdown, or unexpected-shutdown recovery. |

There is no `created` state (tasks are inserted as `queued`) and no `expired` task state (an expired approval fails the task with reason `approval_expired`).

### Allowed Transitions

| From | To | Trigger |
|---|---|---|
| `queued` | `starting` | Scheduler: not locked down, `can_spawn()`, lease acquired (if profile). |
| `starting` | `running` | Runner ready and initial observation stored. |
| `starting` | `failed` | `spawn_failed`, `ready_timeout`. |
| `running` | `awaiting_approval` | Gate returned `approval_required` or planner emitted `request_target`. |
| `awaiting_approval` | `running` | Approval approved (action dispatched / authorization granted) or denied (denial fed back to planner). |
| `awaiting_approval` | `failed` | Approval expired (`approval_expired`). |
| `running` | `operator_control` | Handoff begins (operator request, or accepted `request_handoff`). |
| `awaiting_approval` | `operator_control` | Operator takes over instead of deciding; the pending approval becomes `cancelled`. |
| `operator_control` | `running` | Operator returns control; fresh observation stored. |
| `running` | `completed` | Completion verification accepted. |
| `running` | `failed` | `budget_*_exceeded`, `give_up`, `verification_failed`, `planner_invalid_output`, `runner_lost`, `model_unavailable`, `observation_lost` (an executed action returned no usable observation, so the Coordinator can no longer vouch for the live page — fail closed rather than replan on the stale observation), `result_persist_failed` (an executed action's result could not be durably recorded; the action is reconciled `outcome_unknown` and never re-executed). The last two are settled **atomically with the action-status change** in one transaction. |
| `awaiting_approval`, `operator_control`, `starting` | `failed` | `budget_wall_exceeded`, `runner_lost`. |
| any non-terminal | `aborted` | `operator_abort`, `lockdown` (except `queued`, which stays queued), `shutdown`, `unexpected_shutdown` (the last two per A6). |

### Transition Rules

- Any transition not in the table raises an exception. Nothing falls through.
- Terminal states are final.
- A transition is one SQLite transaction. It updates `tasks.state`, `state_reason`, `state_version` (compare-and-set on the old value), and `updated_at`, writes the `task_state_changed` audit event, and makes any coupled row changes (lease, approval, handoff, action status). If any part fails, nothing commits.
- On entry to a terminal state, the runner is torn down. An open handoff is ended, a pending approval is `cancelled`, and a profile lease is released, in the same transaction where they are rows.

---

## `next_action` Schema

The planner returns exactly one JSON object per cycle. Pydantic validates it as a discriminated union on `type`.

```json
{ "type": "navigate",        "target_ref": "tgt_…", "url": "https://github.com/owner/repo/releases" }
{ "type": "click",           "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e12" }
{ "type": "type",            "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e7", "text": "search terms", "submit": false }
{ "type": "select_option",   "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e9", "value": "2026" }
{ "type": "press_key",       "target_ref": "tgt_…", "key": "Enter" }
{ "type": "scroll",          "target_ref": "tgt_…", "direction": "down" }
{ "type": "wait_for",        "target_ref": "tgt_…", "condition": "network_idle", "timeout_sec": 10 }
{ "type": "extract",         "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e3" }
{ "type": "download",        "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e20" }
{ "type": "fill_credential", "target_ref": "tgt_…", "observation_id": "obs_…", "element": "e5", "credential_ref": "github_password" }
{ "type": "finish",          "result": { "summary": "…", "data": { } } }
{ "type": "give_up",         "reason": "…" }
{ "type": "request_target",  "url": "https://docs.example.com/changelog", "reason": "…" }
{ "type": "request_handoff", "reason": "captcha" }
```

Every object may also carry `"note": "<≤ 280 chars>"`. The note is logged for the operator and never trusted.

### Validation Rules (Gate step 1–3)

- **Browser actions** (`navigate` … `fill_credential`) require `target_ref`, which must name an active (`revoked_at IS NULL`) authorization of **this task**.
- `navigate.url` must be `https`, or `http` only when the authorization's origin is `http`. Its origin must equal the authorization's origin, and its path must start with `path_prefix`.
- Element actions require `observation_id` equal to the **latest** observation of the task (the row with the greatest `obs_seq`, the durable per-task counter added by migration 0005 — not `created_at`/`id`, since the clock is millisecond-precision and ULIDs are non-monotonic within a millisecond, exactly as noted for `target_authorizations.ordinal`), and `element` must be an element ref from that observation. Stale refs are rejected.
- Element actions and `press_key`/`scroll`/`wait_for` require that the latest observation's `covering_target_ref` equals `target_ref`. A planner may not act on an unauthorized page, or cite a different authorization than the one that covers the page.
- `fill_credential.credential_ref` must name a non-deleted credential whose `bound_origins` include the current page origin.
- `request_target.url` is recorded as a request. It authorizes nothing until approved.
- Control actions (`finish`, `give_up`, `request_target`, `request_handoff`) carry no `target_ref`.
- Unknown fields are rejected (`extra="forbid"`).

### Navigation outcomes

The executor reports the final URL after each action (after redirects and click-triggered navigation). The Coordinator computes `covering_target_ref` for the new observation by matching that URL against the task's active authorizations, preferring the one the action cited. If none matches, the page is unauthorized. The next cycle's prompt says so and the Gate restricts actions accordingly.

---

## Approval Policy (Gate step 6)

A small fixed rule set. Each rule is a typed config value, not an expression. Recorded default A4, to be acknowledged at M6:

| Rule | Default |
|---|---|
| `download` | approval required |
| `fill_credential` | approval required on first use of each credential within a task |
| Any browser action citing an `operator_approved_discovered` authorization whose `type` is `click`, `type`, `select_option`, or `press_key` | approval required |
| `type` with `submit: true` | approval required unless the authorization is `operator_provided` |
| Action types listed in `[approval].always_require` in config | approval required |
| Skill version `approval.raise` (action types and/or origins) | approval required; skills can only add rules |

Approval expiry: `[approval].timeout_sec` (default 900). Expiry fails the task with `approval_expired`.
Denial returns the task to `running`, and the planner sees the denial as feedback. "Deny and abort" is a separate operator command (`abort`).

The Gate guards *declared intent*. A click the planner did not label as a submission can still submit a form. The hard guarantees in v1 are target authorization, credential origin binding, and approval of discovered-target interaction, not perfect classification of side effects.

---

## Target Authorization Model

- **Scope**: `origin` (scheme + host + port, normalized and lower-cased, IDNA-encoded) plus `path_prefix`. There are no wildcards across hosts. A subdomain is a different origin and needs its own authorization.
- **Materialization**: at task creation, Intake writes one `operator_provided` row per operator URL. It also writes one `system_configured` row per entry in `[targets.system]` config, and (M7) one `skill_preauthorized` row per target declared in the pinned skill version. Discovered targets add a row only on approval (M6). Handoff return may add an `operator_provided` row (M11).
- **At least one authorization**: Intake rejects a submission that would produce no authorization (`no_targets`).
- **Initial navigation**: on `starting → running`, the executor navigates to the first authorization in creation order, preferring `operator_provided`, then `skill_preauthorized`, then `system_configured`.
- **Ordering**: `ordinal` is the durable creation order (`UNIQUE(task_id, ordinal)`), assigned from the materialization sequence — operator-provided targets in submission order, then system-configured in config order (later milestones insert their kinds by the frozen priority). Initial navigation uses the first authorization in this order. ULIDs are not monotonic within a millisecond and `granted_at` can tie, so ordering never relies on them, and the audit log is never used to reconstruct it. `ordinal` never changes; revocation does not renumber or reorder remaining authorizations.
- **Exposure**: the planner sees `target_ref`, `label`, `origin`, and `path_prefix` for every active authorization, in `ordinal` order. Nothing else confers authority.
- **Revocation**: the operator can revoke a task's authorization (sets `revoked_at`, audited). Subsequent actions citing it are rejected.

---

## Budget Model

| Field | Enforcement point | Failure reason |
|---|---|---|
| `max_wall_sec` | Before every model call and dispatch; also a timer while `starting`/`awaiting_approval`/`operator_control` | `budget_wall_exceeded` |
| `max_model_calls` | Before every model call (counted at reservation) | `budget_model_calls_exceeded` |
| `max_cost_micro_usd` | Before every model call: `used + entry.max_call_cost_micro_usd ≤ max` (the route entry about to be called) | `budget_cost_exceeded` |
| `max_actions` | Before every dispatch | `budget_actions_exceeded` |

The counter increment and the `model_calls`/`actions` row are written in one transaction. Defaults come from `[budget.defaults]`, can be overridden per submission within `[budget.ceilings]`, and (M7) are pre-set by the skill version within the same ceilings. Runner memory, CPU, and PIDs are cgroup limits from `[runner]`, not per-task budget fields.

### Model-call accounting and reservation (M5)

A task runs one model call at a time (no in-task concurrency), so accounting is single-writer and needs no separate ledger or service — only `model_calls` and `task_budgets`:

- **One accounted attempt = one provider invocation.** Each route entry tried on fallback, and each invalid-output re-request, is its own provider attempt with its own `model_calls` row; `max_model_calls` counts provider attempts, never logical planning cycles.
- **Durable pre-call reservation (one transaction, before the call).** The Gateway first re-reads the owning task's state, then checks `used_model_calls + 1 ≤ max_model_calls` and `used_cost_micro_usd + reserved ≤ max_cost_micro_usd`, where `reserved = entry.max_call_cost_micro_usd`, all in the same writer transaction. If the task is no longer `running` (e.g. an operator abort committed first), **no attempt is reserved and no provider call is made** — this is a lifecycle *cancellation* that the caller abandons, never a fabricated budget trip. If a budget dimension fails, no call is made and the task fails `budget_model_calls_exceeded` / `budget_cost_exceeded`. Otherwise, in one transaction, it inserts the `model_calls` row (`outcome='reserved'`, `reserved_cost_micro_usd=reserved`, `cost_micro_usd=0`, `prompt_sha256`, `created_at`, `settled_at=NULL`) and increments `used_model_calls += 1` and `used_cost_micro_usd += reserved`. The budget is thus reserved and durable **before** any external call. No SQLite transaction is held open across the provider call. Because every attempt — initial, in-route fallback, and invalid-output retry — flows through this reservation, both the wall-clock limit and the lifecycle check apply before each one.
- **Settlement (one transaction, after the call).** When the call returns, one transaction sets the terminal `outcome`, `cost_micro_usd = actual` (LiteLLM's float converted once, rounding **up**), token counts, `latency_ms`, `settled_at`, and trues up the reservation with `used_cost_micro_usd += (actual − reserved)` (a refund when `actual < reserved`). Settlement is **conservative**: the reserved estimate is kept unless the failure *establishes that no billable inference ran*. A pre-inference rejection (authentication, invalid/bad request, context-window, rate limit, or an HTTP 400/401/403/404/422/429) settles `cost_micro_usd = 0` with `outcome='provider_error'`; a timeout, a 5xx, a dropped connection after the request was sent, an unparseable-but-returned response, or any unrecognised error is *ambiguous* and keeps the reserved estimate (`outcome='timeout'`/`'provider_error'`). If the actual cost cannot be determined for an otherwise-successful call, the reserved estimate is likewise kept rather than assuming zero. Every settled attempt has already consumed one model-call count.
- **Overspend.** If, after settlement, `used_cost_micro_usd > max_cost_micro_usd` (a provider charged above the entry cap), no further model call is made and the task fails `budget_cost_exceeded`. A call is never aborted mid-flight to enforce a budget.
- **Crash + idempotent recovery.** A crash between reservation and settlement leaves the row at `outcome='reserved'`. Startup recovery (A6) reconciles every `reserved` row to `outcome='outcome_unknown'` (`settled_at=now`) and aborts its task `unexpected_shutdown`; the provider call is never re-issued. Because only `reserved` rows match, recovery is idempotent, and there is no reservation to "resume".

### Wall-clock budget origin (M5)

`tasks.started_at` is set once, in the `queued → starting` transition (`COALESCE`, never overwritten). `max_wall_sec` is measured from `started_at`; queued time is excluded. The timer runs across `starting`/`running`/`awaiting_approval`/`operator_control`; the terminal transition's `finished_at` stops it. A recovered task is aborted (A6), so no wall timer resumes.

### Host-Pressure Thresholds

```toml
[host_pressure]
cpu_percent_max  = 80
mem_percent_max  = 85
io_wait_pct_max  = 20
check_interval_s = 10
```

When a threshold is exceeded, `can_spawn()` returns false. Running tasks are not affected. The state appears in `/v1/health` and logs only. It is telemetry and never audited.

---

## Model Routing

```toml
[models]
max_attempts               = 3   # total provider attempts per model call, across route entries + health retries
max_invalid_output_retries = 2   # planner/verifier re-requests after invalid output before the task fails

[models.routes.default]
send_screenshots = false          # per-route disclosure (A5): are page screenshots sent to this route?
entries = [
  { provider = "anthropic", model = "<planner_model>", max_call_cost_micro_usd = 200000 },
]

[models.routes.verify]
send_screenshots = false
entries = [
  { provider = "anthropic", model = "<verifier_model>", max_call_cost_micro_usd = 50000 },
]

[models.purposes]
planner  = "default"
verifier = "verify"
```

- A call resolves `purpose → route name`. A skill version may override the route name per purpose with any route **defined in config**.
- Within a route, entries are tried in order. The gateway moves to the next entry only on a provider-health failure (connection error, 5xx, rate limit, timeout). It never moves to a provider outside the route.
- A single model call makes at most `[models].max_attempts` provider attempts across the route's entries and health retries combined; invalid planner/verifier output is re-requested up to `[models].max_invalid_output_retries`. **Every** attempt writes a `model_calls` row and counts against `max_model_calls` (`§ Budget Model`). A budget trip pre-empts any further attempt; when attempts are exhausted the task fails `model_unavailable` (health) or `planner_invalid_output` (schema).
- `send_screenshots` is a property of the **route**, not of an entry: all of a route's fallback providers receive the same disclosure. Default `false` (A5, acknowledged 2026-10-10). **M5 implements the default only** — `send_screenshots = true` is rejected at config load (EX_CONFIG), because functional screenshot disclosure to a model provider is multimodal delivery beyond M5's text-planner scope and is a separate, operator-authorized capability. It is never silently ignored. Functional disclosure is an operator-approved deferral (2026-10-10), tracked as `A5-IMG-001` in `docs/06 § Post-v1 Backlog`; see ADR 0001 for the promotion gate and future design.
- There is no model-driven routing and no supervisor override.

---

## Audit Model

### Hash chain

- One global chain ordered by `audit_events.id`.
- `prev_hash` of the first event is 64 hex zeros.
- `hash = sha256_hex(prev_hash_bytes || canonical_json({"id","created_at","task_id","event_type","actor","payload"}))`. The hash covers metadata as well as payload.
- Canonical JSON: sorted keys, no insignificant whitespace, UTF-8, no NaN or Infinity.
- The event insert and the `audit_chain_head` update share a transaction with the state change the event describes.

### Consequential event types

| Event | Payload highlights | From |
|---|---|---|
| `task_created` | channel, title, budget, authorization ids | M2 |
| `task_state_changed` | from, to, reason | M2 |
| `target_authorized` / `target_revoked` | authorization id, kind, origin, prefix, provenance | M2 |
| `lockdown_entered` / `lockdown_exited` | reason | M9 |
| `action_gated` | action id, type, target_ref, decision, reason | M5 |
| `action_dispatched` | action id | M5 |
| `action_finished` | action id, status (`succeeded`/`failed`/`outcome_unknown`), final URL | M5 |
| `completion_checked` | verdict, reason | M5 |
| `approval_requested` / `approval_decided` | approval id, kind, decision, via | M6 |
| `skill_version_installed` / `skill_activated` | skill, version, sha256 | M7 |
| `credential_created` / `credential_deleted` | name, kind, bound origins | M8 |
| `credential_grant_issued` / `credential_grant_finished` | grant id, credential **name**, origin, outcome | M8 |
| `operator_authenticated` | channel (UI login only, not every API call) | M9 |
| `handoff_started` / `handoff_ended` | handoff id, requested_by, end_reason | M11 |
| `profile_created` / `profile_deleted` | name | M12 |

Model call accounting lives in `model_calls` (state), not in the audit chain. Host pressure, heartbeats, and latency are telemetry and are not audited. Migrations are recorded in `schema_migrations`.

### Verification

- At startup (after migrations) and periodically (A3: every 6 h), walk `audit_events` by `id`, recompute each hash, and compare the last one with `audit_chain_head`.
- On failure the Coordinator stays up, reports `unhealthy` with the first divergent `id`, and refuses task intake and scheduling. Read-only surfaces and `/v1/health` remain available. `taskbwoy audit verify` reports the same result. Repair is a manual operator procedure (restore from backup). An automated repair tool is not part of v1.

---

## Interface Contracts

### Coordinator ↔ Executor (UDS, M3/M4)

Transport: `/run/taskbwoy/runners/<runner_session_id>/executor.sock`, bind-mounted into the executor container at `/run/taskbwoy/executor.sock`. Frames are 4-byte big-endian length + UTF-8 JSON. Maximum frame size comes from config (default 8 MiB, to fit screenshots). Oversize frames close the connection and mark the runner lost.

Envelope:

```json
{ "v": 1, "id": "<ulid>", "kind": "request|response|event", "method": "…", "params": { }, "ts": "…Z" }
```

Coordinator → Executor (requests; the executor answers each with one response):

| Method | Params | Response |
|---|---|---|
| `execute` | `action_id`, typed browser action with `element` resolved to the executor's element ref, `timeout_sec` | `{status: succeeded|failed, error_code?, final_url, observation}` |
| `observe` | — | `{observation}` |
| `handoff_begin` | `max_fps`, `quality` | `{ok}`, then `screencast_frame` events |
| `handoff_input` | one of: mouse, key, insert_text, navigate, back, forward, reload | `{ok}` |
| `handoff_end` | — | `{observation}` |
| `shutdown` | `grace_sec` | `{ok}` then exit |

Executor → Coordinator:

| Message | Kind | Content |
|---|---|---|
| `ready` | event | executor version, Chromium version |
| `heartbeat` | event | `mem_mb`, `ts` (telemetry only) |
| `screencast_frame` | event | JPEG bytes (base64), size-capped (only during handoff) |
| `fatal` | event | reason, then exit |

The executor never sends an action proposal and never initiates a request. Raw observations (`url`, `title`, DOM snapshot of text and interactable elements with refs, optional screenshot) are sanitized by the Coordinator before storage and planning.

### Coordinator ↔ Injector (UDS, M8)

Transport: `/run/taskbwoy/runners/<runner_session_id>/injector.sock`.

| Method | Params | Response |
|---|---|---|
| `fill` | `grant_id`, element locator (resolved by Coordinator from the observation), `mode: replace` | `{status: filled|fill_failed, error_code?}` |

No message ever contains a credential value.

### Injector ↔ Broker (UDS, M8)

Transport: the Broker's redemption socket, bind-mounted read-write into the injector container only.

| Method | Params | Response |
|---|---|---|
| `redeem` | `grant_id`, `runner_session_id` | `{value, origin}` exactly once; otherwise `{error: invalid|expired|consumed|mismatch}`. The Injector fills only if the page origin equals `origin`, otherwise it reports `fill_failed` / `origin_mismatch`. |

### Coordinator ↔ Broker (UDS control socket, M8)

| Method | Params | Response |
|---|---|---|
| `store` | `kind`, `value` (credential-ingress only) | `{broker_key}` |
| `delete` | `broker_key` | `{ok}` |
| `issue_grant` | `broker_key`, `task_id`, `runner_session_id`, `origin`, `ttl_sec` | `{grant_id, expires_at}` |
| `revoke_grants` | `runner_session_id` | `{revoked: n}` |
| `health` | — | `{ok, store_open}` |

### Coordinator ↔ Model Gateway

In-process LiteLLM calls. Each is tagged with `task_id`, `purpose`, and route, and is budget-reserved before the call.

### Coordinator ↔ Telegram

aiogram long-poll. No inbound webhook.

### Coordinator ↔ Caddy

Loopback HTTP. The Coordinator binds `127.0.0.1`.

---

## Public API (v1)

All routes are under `/v1` and return JSON. The Coordinator binds loopback only. Operator API-token / UI-session authentication is introduced in M9 with Caddy ingress; before M9 the loopback API is unauthenticated. From M9 each route requires an operator API token (`Authorization: Bearer`) or a UI session cookie, except `/v1/health` and `/v1/webhook/shortcut` (HMAC). Routes appear in the milestone that introduces them.

| Route | Methods | Milestone |
|---|---|---|
| `/v1/health` | GET | M1 |
| `/v1/status` | GET (basic in M1; extended as subsystems appear) | M1 |
| `/v1/tasks` | GET, POST | M2 |
| `/v1/tasks/{id}` | GET (state, budget, authorizations; actions, observations, approvals sections appear with their milestones) | M2 |
| `/v1/tasks/{id}/abort` | POST | M2 |
| `/v1/tasks/{id}/targets/{target_ref}/revoke` | POST | M2 |
| `/v1/audit/events` | GET (filter: `task_id`, `event_type`, `since`) | M2 |
| `/v1/audit/verify` | POST | M2 |
| `/v1/system/lockdown` | POST | M9 |
| `/v1/system/unlock` | POST (requires token re-entry; not available via Telegram) | M9 |
| `/v1/tasks/{id}/observations/{obs_id}/screenshot` | GET | M4 |
| `/v1/approvals` | GET (`state=pending`) | M6 |
| `/v1/approvals/{id}/approve` | POST | M6 |
| `/v1/approvals/{id}/deny` | POST | M6 |
| `/v1/skills` | GET, POST (stage → diff) | M7 |
| `/v1/skills/staged/{token}/confirm` | POST | M7 |
| `/v1/skills/{name}/activate` | POST (`version`) | M7 |
| `/v1/credentials` | GET (metadata), POST (**credential-ingress route**) | M8 |
| `/v1/credentials/{name}` | DELETE | M8 |
| `/v1/session` | POST (login), DELETE (logout) | M9 |
| `/v1/webhook/shortcut` | POST (HMAC) | M10 |
| `/v1/tasks/{id}/handoff` | POST (begin) | M11 |
| `/v1/tasks/{id}/handoff/return` | POST (`authorize_current_origin: bool`) | M11 |
| `/v1/tasks/{id}/handoff/stream` | WebSocket (restricted relay) | M11 |
| `/v1/profiles` | GET, POST | M12 |
| `/v1/profiles/{name}` | DELETE | M12 |

### Error shape

```json
{ "error": { "code": "machine_token", "message": "human readable", "details": { } } }
```

Status codes: `400` validation, `401` unauthenticated, `403` lockdown or not permitted, `404`, `409` state conflict, `429` rate limit, `500`, `503` unhealthy.

---

## Conventions

- IDs: ULIDs except `operators`, `skills`, `audit_events`.
- Timestamps: UTC ISO-8601 with `Z`. Stored as text, parsed to `datetime(tzinfo=UTC)` at boundaries.
- Money: integer micro-USD.
- Canonical JSON for anything hashed.
- Migrations: forward-only, checksum-recorded, immutable once applied.
- Insert-only tables (`audit_events`, `skill_versions`): no `UPDATE`/`DELETE`, enforced by a convention test.
