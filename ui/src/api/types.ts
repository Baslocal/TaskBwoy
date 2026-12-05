// TypeScript shapes mirroring the TaskBwoy /v1 Coordinator API.
// Field names are taken from app/api.py, app/api_ui.py, app/health.py,
// app/tasks.py, app/approvals.py, app/credentials.py, app/skills.py. Where the
// backend may omit a key (task-detail collections only appear once their table
// exists), the field is optional here.

export interface ErrorEnvelope {
  error: { code: string; message: string; details?: unknown }
}

// -- session / auth ---------------------------------------------------------

export interface LoginResponse {
  csrf_token: string
  expires_at: string
  display_name: string | null
}

export interface WhoAmI {
  authenticated: true
  display_name: string | null
  csrf_token?: string // present for a cookie session (absent for Bearer)
}

// -- tasks ------------------------------------------------------------------

export interface Budget {
  max_wall_sec: number
  max_model_calls: number
  max_cost_micro_usd: number
  max_actions: number
  used_model_calls: number
  used_cost_micro_usd: number
  used_actions: number
}

export interface TargetAuthorization {
  target_ref: string
  kind: string
  origin: string
  path_prefix: string
  label: string
  ordinal: number
  granted_at: string
  revoked_at: string | null
}

export interface RunnerSummary {
  runner_id: string
  pod_name: string | null
  state: 'provisioning' | 'ready' | 'ended'
  started_at: string | null
  ready_at: string | null
  ended_at: string | null
  exit_reason: string | null
}

export interface Observation {
  id: string
  url: string | null
  title: string | null
  covering_target_ref: string | null
  obs_seq: number
  action_id: string | null
  created_at: string
  sanitized: unknown
  screenshot_url: string | null
}

export interface ActionRow {
  id: string
  seq: number
  action_type: string
  gate_decision: string | null
  gate_reason: string | null
  status: string
  target_authorization_id: string | null
  observation_id: string | null
  params: unknown
  proposed_at: string
  finished_at: string | null
}

export interface TaskApproval {
  approval_id: string
  action_id: string
  kind: string
  reason: string
  state: string
  requested_origin: string | null
  requested_prefix: string | null
  requested_at: string
  expires_at: string
  decided_at: string | null
  decided_via: string | null
}

export interface ModelCall {
  id: string
  purpose: string
  route: string | null
  provider: string | null
  model: string | null
  outcome: string
  input_tokens: number | null
  output_tokens: number | null
  cost_micro_usd: number | null
  latency_ms: number | null
  created_at: string
  settled_at: string | null
}

export interface CompletionCheck {
  verdict: string
  reason: string | null
  created_at: string
}

export interface Task {
  id: string
  state: string
  state_reason: string | null
  state_version: number
  title: string
  instructions: string
  source_channel: string
  submission_key: string
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
  skill_version_id: string | null
  budget: Budget
  targets: TargetAuthorization[]
  revoked_targets: TargetAuthorization[]
  // task-list-only extension: the current page origin (scheme://host) of a task
  // with a live browser, derived by the list route from the latest observation.
  current_origin?: string | null
  // task-detail-only extensions
  runner?: RunnerSummary
  observations?: Observation[]
  actions?: ActionRow[]
  approvals?: TaskApproval[]
  model_calls?: ModelCall[]
  completion_checks?: CompletionCheck[]
  result?: unknown
}

export interface TaskListResponse {
  tasks: Task[]
}

// `/v1/tasks` submission body. NOTE: `targets` is a list of URL STRINGS, not
// objects (app/tasks.py TaskSubmission.targets: list[str]).
export interface TaskSubmission {
  title: string
  instructions: string
  source_channel: 'api' | 'web' | 'telegram' | 'webhook'
  submission_key: string
  targets: string[]
  budget?: {
    max_wall_sec?: number
    max_model_calls?: number
    max_cost_micro_usd?: number
    max_actions?: number
  }
  skill?: string
}

// -- approvals --------------------------------------------------------------

export interface Approval {
  approval_id: string
  task_id: string
  action_id: string
  kind: string
  action_type: string | null
  reason: string
  state: string
  requested_origin: string | null
  requested_prefix: string | null
  requested_at: string
  expires_at: string
  decided_at: string | null
  decided_via: string | null
}

export interface ApprovalListResponse {
  approvals: Approval[]
}

// -- credentials ------------------------------------------------------------

export type CredentialKind = 'username' | 'password' | 'totp' | 'secret_text'

export interface CredentialMeta {
  name: string
  kind: CredentialKind
  bound_origins: string[]
  created_at: string
  deleted_at: string | null
  last_used_at: string | null
}

export interface CredentialListResponse {
  credentials: CredentialMeta[]
}

// -- skills -----------------------------------------------------------------

export interface SkillVersion {
  version: string
  sha256: string
  version_id: string
  installed_at: string
}

export interface Skill {
  name: string
  enabled: boolean
  active_version: string | null
  active_version_id: string | null
  versions: SkillVersion[]
}

export interface SkillListResponse {
  skills: Skill[]
}

export interface SkillStageResponse {
  token: string
  name: string
  version: string
  sha256: string
  already_installed: boolean
  diff: unknown
}

// -- health / status --------------------------------------------------------

export interface Subsystem {
  status: string
  [key: string]: unknown
}

export interface Health {
  status: string
  subsystems: {
    config: Subsystem
    database: Subsystem & { schema_version?: number }
    audit_chain: Subsystem & { verified_at?: string | null; detail?: string | null }
    runners: Subsystem
    model_gateway: Subsystem & { routes?: Record<string, unknown> }
    planner: Subsystem
    credentials: Subsystem
  }
  version: string
  uptime_sec: number
}

export interface LockdownState {
  active: boolean
  changed_at: string | null
  reason: string | null
}

export interface Integrations {
  model_routes: { status: string; routes: Record<string, unknown> }
  telegram: { status: string }
  webhook: { status: string }
}

export interface Status {
  version: string
  uptime_sec: number
  service_run_id: string
  schema_version: number
  phase: string
  previous_run_unclean: boolean
  previous_run_id: string | null
  audit_ok: boolean
  lockdown: LockdownState
  integrations: Integrations
  tasks: Record<string, number>
  approvals: { pending: number }
  runners: { available: boolean; active: number; spawn_allowed: boolean }
}

// -- audit ------------------------------------------------------------------

export interface AuditEvent {
  id: number
  created_at: string
  task_id: string | null
  event_type: string
  actor: string
  payload: string // NOTE: raw JSON string on /v1/audit/events (not parsed)
  hash: string
}

export interface AuditEventsResponse {
  events: AuditEvent[]
}

export interface AuditVerifyResponse {
  ok: boolean
  last_event_id: number | null
  detail: string | null
}
