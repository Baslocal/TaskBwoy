# 02 — System Architecture

> This document defines TaskBwoy's components, how they interact, who owns what, and where the trust boundaries lie.
> It reads downstream from `01_PROJECT_SCOPE.md`. A component that no v1 capability in that document justifies must not appear here.
>
> This document defines **final ownership boundaries**. It does not say when each process starts to exist. `06_IMPLEMENTATION_ROADMAP.md` introduces each process at the milestone that first needs it. No dormant daemons, placeholder services, or production stubs are created ahead of that milestone.
>
> Revision 2 (2026-10-06): reconciliation pass.

---

## Architectural Principle (Frozen)

- A single **Coordinator** process runs on the host as a systemd service. It is the **orchestration authority**: it owns task state, the planning loop, the Action Gate, target authorizations, budgets, model calls, and runner lifecycle.
- **Runners** are rootless Podman pods created on demand, one per task. A runner is an **executor**. It runs Playwright/Chromium and returns results and observations. It never calls models, authorizes actions, decides what happens next, or changes task state.
- The **model is not an execution authority**. Each planning cycle it returns exactly one structured `next_action`, which the Action Gate deterministically allows, rejects, or holds for approval.
- The **Credential Broker** is a separate host process that alone stores browser credentials at rest. Plaintext leaves it only to a per-runner Injector, against a one-use grant.
- The Coordinator is the **only** process that holds both model-gateway handles and runner-lifecycle handles. Runners never hold model API keys, system secrets, audit state, or credential-store access.
- Runners talk to the Coordinator only over Unix domain sockets bind-mounted into the pod. They have no network path to host-local services or private networks.

Any proposal to move planning into the runner, let a runner originate model calls, or make the Broker a browser controller is rejected without further review.

---

## Core Execution Loop

```
Task ingress ─▶ Intake ─▶ Coordinator (task queued)
                              │
                              ▼
                 Runner Manager spawns runner pod
                              │
                              ▼
            executor: navigate to first authorized target ─▶ observation
                              │
      ┌───────────────────────┴──────────────────────────────────────┐
      │  Observation Sanitizer (Coordinator)                          │
      │        ▼                                                      │
      │  Context Builder ─▶ Model Gateway ─▶ planner model            │
      │        ▼                    returns exactly one next_action   │
      │  Action Gate (deterministic)                                  │
      │     ├─ rejected ─────────────▶ recorded; fed back to planner  │
      │     ├─ approval required ────▶ awaiting_approval ─▶ decision  │
      │     └─ allowed ─▶ executor runs typed action ─▶ observation ──┘
      │
      └─ next_action = finish ─▶ Completion Verifier
                                   ├─ accepted ─▶ completed, result delivered
                                   └─ rejected ─▶ feedback to planner (bounded)
```

One cycle runs: **observation → sanitize → plan (one action) → gate → execute → observation**. Every arrow in the loop crosses the Coordinator. The executor sees only typed actions and returns only results and observations.

---

## Component Catalogue

### 1. Coordinator

- Role: the host-side spine and sole orchestration authority.
- Owns: FastAPI HTTP server, Intake, task state machine, planning loop, Context Builder, Observation Sanitizer, Action Gate, Target Authorization Registry, Completion Verifier, Budget Governor, Model Gateway, Runner Manager, audit chain writer, approval handling, handoff relay, notification delivery.
- Binds: `127.0.0.1` only. External traffic arrives through Caddy.
- Process model: one asyncio process. Submodules are Python modules inside it, not separate daemons.
- Failure mode: a bad config, failed database open, or failed migration means the Coordinator refuses to start. A broken audit chain means it starts but reports `unhealthy` and refuses task intake and scheduling until the operator intervenes. There is no partial or silent degraded boot.

### 2. Intake (the "Bouncer")

- Role: converts every inbound submission (API/CLI, Web UI, Telegram, webhook) into one canonical task record.
- Responsibilities: schema validation; extracting operator-supplied URLs and turning them into **operator-provided target authorizations**; attaching source channel and a per-channel submission key for idempotency; rejecting malformed submissions with channel-appropriate errors.
- Intake does not plan, run, or authorize actions.

### 3. Planning Loop, Context Builder, Observation Sanitizer

- **Planning loop**: per running task, an asyncio task that runs one cycle at a time. At most one action per task is in flight.
- **Observation Sanitizer**: turns raw executor observations into a bounded, typed, model-safe form. It extracts readable text with size caps, lists interactable elements with short element refs, marks every visible URL as *not authorized* unless an active authorization covers it, masks values of credential-filled and password fields, and strips script and style content. Sanitized observations are what the planner sees. Raw page content never reaches the model unbounded.
- **Context Builder**: assembles the planner prompt from the task instructions, the list of active target authorizations (as `target_ref` + label + scope), recent action history, and the latest sanitized observation. Web-derived content is delimited and labelled as untrusted data.
- The planner must return exactly one `next_action` that conforms to the action schema in `03_DATA_AND_CONTRACTS.md`. Invalid output is recorded and re-requested with an error note, up to a bounded retry count. After that the task fails with `planner_invalid_output`.

### 4. Action Gate

- Role: deterministically decides whether a proposed `next_action` may execute.
- Checks, in order:
  1. **Schema**: the action is a known type with valid typed parameters.
  2. **Task state**: the task is `running`, the browser is owned by automation, and no action is in flight.
  3. **Target authorization**: the action references a `target_ref` that is active for this task and covers the target. For `navigate`, the URL must fall inside the authorization's scope. For element actions, the current page (as last observed by the Coordinator) must be covered by the referenced authorization.
  4. **Credential use** (`fill_credential`): the credential exists, is bound to the current page's origin, and the policy permits it.
  5. **Budget**: action-count and wall-clock limits.
  6. **Approval policy**: a small fixed rule set (see `03_DATA_AND_CONTRACTS.md § Approval Policy`). Skills may raise approval requirements, never lower them.
- Outcomes: `allowed`, `rejected` (recorded and returned to the planner as feedback), or `approval_required` (task → `awaiting_approval`).
- There is no policy language. The rules are code plus typed config fields.

### 5. Target Authorization Registry

- Role: the Coordinator-owned source of truth for which destinations automation may act on.
- Each authorization is a row with a **kind**, an **origin**, a **path prefix**, and a provenance reference:
  - `operator_provided`: from the operator's submission, or granted by the operator when returning control after a handoff.
  - `skill_preauthorized`: declared by the task's pinned skill version.
  - `operator_approved_discovered`: the planner asked for a URL it found in page content (`request_target`) and the operator approved it.
  - `system_configured`: operator-configured globally in `taskbwoy.toml` (for example, a preferred search engine).
- All authorizations a task may use are materialized as task-scoped rows when the task is created or the authorization is granted. Every action points at exactly one row.
- A URL the model saw in web content grants **no** authority. It can only be the subject of a `request_target`.
- Navigation that lands outside every active authorization (through a redirect or a click) leaves the page **unauthorized**. The Gate then permits only `navigate` to an authorized target, `request_target`, `request_handoff`, `finish`, or `give_up`.

### 6. Completion Verifier

- Role: an independent check that a `finish` claim is supported, before the task becomes `completed`.
- Mechanism: deterministic checks first (result schema; any skill-declared result requirements), then a separate model call (`purpose = verifier`). That call gets a fresh context: the task instructions, the claimed result, and the sanitized observations that support it. It does not see the planner's own reasoning.
- Rejection feeds back to the planner. After a bounded number of rejections (default 2), the task fails with `verification_failed`.

### 7. Model Gateway

- Role: single integration point for model providers, through LiteLLM, in-process to the Coordinator.
- Routing: deterministic. A call has a **purpose** (`planner` or `verifier`) and resolves to a **named route** from `taskbwoy.toml`. A route is an ordered list of provider/model entries. A skill version may select one of the operator-defined route names. It cannot define providers or routes.
- Provider health: when a provider is unhealthy, the gateway may fall back to the next entry **within the same route**. It never falls back outside the route. The route list is the operator's disclosure authorization: task data goes only to providers the operator placed on that route.
- No model overrides routing. "Supervisor overrides" do not exist.
- Accounting: every call is recorded in `model_calls` with tokens, integer micro-USD cost, latency, and outcome, and is counted against the task budget **before** it is made.

### 8. Budget Governor

- Per-task: wall-clock seconds, model calls, model cost (micro-USD), action count. Checked before every model call and every action dispatch.
- Host pressure: refuses new runner spawns when CPU, memory, or IO wait exceed thresholds. This is explicit, surfaced in `/v1/health`, and never kills running tasks.
- Per-runner memory, CPU, and PIDs are hard cgroup limits set at spawn. Exceeding the memory limit kills the runner, and the task fails with `runner_lost` (OOM noted).

### 9. Runner Manager

- Role: Coordinator submodule that owns the runner pod lifecycle: pressure check, spawn, socket setup, readiness, heartbeat, teardown, orphan cleanup.
- Runners are untrusted peripherals. Every message from a runner is schema-validated and size-capped.

### 10. Runner (Executor)

- Container: a rootless Podman **pod** per task, with read-only root filesystem, tmpfs for writable paths, `no-new-privileges`, all capabilities dropped, and cgroup limits.
- **Executor container**: a Python entrypoint that owns Playwright and Chromium. It performs exactly the typed action it receives, then returns a result and an observation (URL, title, DOM-derived snapshot, screenshot). It holds no planning logic and no model access.
- **Injector container** (introduced with credentials, M8): a separate process in the same pod. It connects to Chromium over a **pod-local CDP transport introduced with the Injector at M8** — confined to the pod and never host-published, and distinct from M4's executor-private `--remote-debugging-pipe` — redeems a one-use grant from the Broker, fills the specified element, then discards the value. The executor container cannot reach the Broker socket and never receives credential plaintext.
- Communication: length-prefixed JSON frames over a per-runner UDS (executor ↔ Coordinator) and, when credentials are enabled, a separate per-runner UDS (injector ↔ Coordinator) plus the Broker redemption socket (injector ↔ Broker).
- Egress: public internet only. Traffic to host addresses, loopback, RFC 1918, link-local, and CGNAT ranges is blocked by host firewall rules (see `04_RUNTIME_AND_OPERATIONS.md § Runner Egress Isolation`).

### 11. Credential Broker

- Role: the dedicated boundary for **browser credentials** (usernames, passwords, TOTP seeds, other secret text used to fill web forms).
- Process: a separate systemd service (`taskbwoy-broker`) running as its own unprivileged user. It owns its encrypted store under a directory the Coordinator cannot read.
- Interface:
  - **Control socket** (Coordinator → Broker): store a new credential (secret-ingress forwarding), delete, **issue grant**, revoke grants. Credential metadata lives in the Coordinator DB, so the Broker needs no listing method.
  - **Redemption socket** (Injector → Broker): redeem a grant exactly once.
- A grant is bound to one credential, one task, one runner session, one target origin, and a short expiry (default 30 s). A redeemed, expired, or mismatched grant is refused. For TOTP, the Broker computes the code. The seed never leaves the Broker.
- The Broker never controls a browser, never sees pages, and makes no task decisions. It is not an OAuth-like capability server. A grant is a single-use row with an expiry.

Credential use during a task:

```
planner proposes fill_credential(credential_ref, element_ref, target_ref)
  → Action Gate allows (origin binding + policy + approval if required)
  → Coordinator asks Broker: issue_grant(credential, task, runner_session, origin)
  → Broker returns grant_id (no secret)
  → Coordinator → Injector: fill(grant_id, element locator)
  → Injector → Broker: redeem(grant_id) → plaintext + bound origin (once)
  → Injector checks the page origin equals the bound origin, fills the element via CDP, zeroes its buffer, reports ok/failed
  → Coordinator records outcome (credential name only); grant is consumed
```

Secret ingress: when the operator enters a new credential (Web UI form or CLI), the Coordinator receives it only on the dedicated credential-ingress route. It immediately forwards it to the Broker without storing or logging it and keeps only metadata. No other Coordinator path accepts a secret value.

### 12. System Secrets

- Model-provider API keys, the Telegram bot token, the webhook HMAC key, and the UI session-signing key are **system secrets** used by the Coordinator itself.
- They are delivered to the Coordinator at start through systemd credentials (`LoadCredential=` / `LoadCredentialEncrypted=`). This is recommended and awaits operator acknowledgement. They are not held in an application-managed secrets file and are never written to SQLite or logs.
- System secrets and browser credentials are separate classes in separate stores. The Coordinator can never read the Broker's store.

### 13. Human Handoff

- Role: let the operator temporarily take control of the **live** browser session in the running task's runner.
- Control ownership is explicit: `automation` or `operator`. While the operator owns the browser, the Coordinator dispatches no planner actions.
- Sequence: automation owns → operator requests handoff (or the planner emits `request_handoff`) → in-flight action finishes → task enters `operator_control` → operator uses the browser → operator returns control → executor captures a fresh observation → the planner replans from it.
- Mechanism: a **restricted relay**. The executor uses its existing Playwright CDP session to stream screencast frames (`Page.startScreencast`) and to apply operator input (`Input.dispatchMouseEvent`, `Input.dispatchKeyEvent`, `Input.insertText`, plus navigate/back/forward/reload). The Coordinator relays between an authenticated Web UI WebSocket and the executor UDS, passing only those message types. Raw CDP is never exposed outside the pod.
- Target authority on return: if the current page is not covered by an active authorization, the return-control request may include an operator grant for its origin, recorded as `operator_provided`. Without that grant, the page is unauthorized and the Gate rules above apply.
- Operator input events are not logged or audited by content. Only control-ownership changes are audited.

### 14. Caddy / Ingress

- TLS termination and reverse proxy to `127.0.0.1:<coordinator_port>`.
- Certificate: Caddy internal CA (`tls internal`) by default, whose root the operator installs on their devices once, or an operator-supplied certificate and key.
- Access restricted to configured internal CIDRs (LAN, plus tunnel range if a private tunnel is chosen). Everything else gets `403`.
- Caddy performs no authentication. The Coordinator authenticates, so audit events capture it.
- Caddy is introduced with the operator UI milestone. Before that, the Coordinator is reachable only on loopback.

### 15. Persistence

- Primary store: SQLite in WAL mode at `/opt/taskbwoy/data/taskbwoy.db`. **State is authoritative.**
- Audit chain: an append-only, hash-chained table in the same database for consequential events. It supplements state and does not replace it. There is no event sourcing.
- Operational telemetry (host pressure samples, heartbeats, latency samples, debug detail) goes to logs and health only, never to the audit chain.
- Browser profiles: ephemeral tmpfs by default. Optional named persistent profiles use a named Podman volume with an exclusive lease (OPEN-ACK).

### 16. Integrations

- Telegram: an aiogram worker inside the Coordinator, using long-poll. It handles task intake, status, abort, lockdown entry, and notifications. Approvals over Telegram exist only if the operator selects "Web UI + Telegram".
- iOS Shortcut webhook: `POST /v1/webhook/shortcut`, HMAC-signed, with replay protection.
- Model providers: any provider LiteLLM supports, configured as route entries.

---

## Service and Process Ownership

| Process | Runs as | Managed by | Trust | Introduced |
|---|---|---|---|---|
| `taskbwoy-coordinator` | `taskbwoy` (unprivileged) | systemd system unit, `User=taskbwoy` | Trusted | M1 |
| Runner pod: executor container | `taskbwoy` via rootless Podman | Coordinator → Podman | **Untrusted** | M3 (lifecycle), M4 (browser) |
| Chromium (in executor) | executor | executor | **Untrusted** | M4 |
| `taskbwoy-broker` | `taskbwoy-broker` (unprivileged) | systemd system unit | Trusted (narrow) | M8 |
| Runner pod: injector container | `taskbwoy` via rootless Podman | Coordinator → Podman | Narrow, per-task | M8 |
| Caddy | `caddy` | systemd | Trusted (ingress only) | M9 |
| Private tunnel daemon (optional) | per choice | systemd | Trusted | when chosen |

---

## Trust Boundaries

### Planner (model) ↔ Coordinator

- Model output is a proposal, not a command. It passes schema validation and the Action Gate before anything executes.
- Model input contains only sanitized observations and Coordinator-built context. It never contains secrets, credential values, or raw unbounded page content.

### Host ↔ Runner

- Runners cannot read Coordinator memory, config, SQLite, system secrets, or the Broker store.
- Runners talk to the host only through per-runner UDS bind mounts.
- Runners cannot reach `127.0.0.1` on the host, host LAN addresses, or private ranges.
- Chromium keeps its own sandbox inside the user-namespaced container. `--no-sandbox` is not used unless a specific environment requires it, in which case it is documented explicitly.

### Coordinator ↔ Broker

- The Coordinator can store, delete, request grants, and revoke grants. It cannot read a credential value back.
- The Broker trusts the Coordinator's authorization decision to issue a grant. It enforces only grant binding, single use, and expiry.

### Injector ↔ Broker

- An Injector can only redeem grants. It cannot list, store, or delete.

### Operator ↔ Coordinator

- Access through Caddy over TLS. Authentication uses an API token (API/CLI) or a server-side session (Web UI) established with that token.
- Telegram operator identity is bound to an enrolled Telegram user ID.

### Runner ↔ Public Internet

- Free outbound to the public web within budget. Subresource loads are unrestricted, because that is how browsers work. Target authorization governs actions and top-level navigation, not subresources.
- Downloads land in the pod's tmpfs and are either forwarded as size-capped artifacts or discarded at teardown.

---

## Decision Register

### FROZEN

| Decision | Rationale |
|---|---|
| Coordinator-on-host + executor runners in rootless Podman | Keeps orchestration and secrets in one trusted zone; untrusted browser work is isolated. |
| Planning loop in Coordinator; one `next_action` per cycle | Single orchestration authority; deterministic gate in front of every action. |
| Deterministic Action Gate, no policy language | Predictable and testable. |
| Target Authorization Registry with exactly four kinds | Seen-URLs grant no authority; the mechanism is small. |
| Observation sanitization before model input | Bounds what web content can do to the planner. |
| Independent completion verification | `completed` means verified, not merely claimed. |
| Separate Credential Broker process + per-runner Injector + one-use grants | Credentials never transit the Coordinator's normal paths or the executor. |
| System secrets separate from browser credentials | Avoids collapsing permanent secret storage into Coordinator config. |
| Python 3.12, FastAPI/uvicorn, asyncio, Pydantic v2 | Single mature ecosystem. |
| Playwright + Chromium | Richest automation API; CDP path reused for handoff. |
| Rootless Podman | No daemon; user-namespaced. |
| SQLite WAL, raw SQL, no ORM | Operational simplicity. |
| LiteLLM with deterministic named routes | Provider-agnostic; routing is config, not model authority. |
| aiogram | Mature async Telegram SDK. |
| Caddy with internal CA or custom cert; no CA daemon | Simplest TLS that works on a LAN. |
| No public ingress | Perimeter is LAN or optional private tunnel. |
| Hash-chained append-only audit of consequential events | Tamper-evident record; telemetry excluded. |
| State authoritative; no event sourcing | Integrity with simple recovery. |
| Unknown-outcome actions never re-executed | No duplicate execution. |
| Integer micro-USD for money | No floating-point accounting drift. |
| Immutable skill versions | Runtime immutability by construction. |
| Handoff via restricted CDP screencast/input relay | Real browser takeover without new streaming infrastructure. |
| Concrete ownership mechanisms only (profile lease, browser-control owner, listener ownership) | No generalized resource framework. |

### OPEN (operator decision required)

| # | Decision | Options | Blocks |
|---|---|---|---|
| D1 | Approval surface. **DECIDED 2026-10-12 (operator, at M10): Web UI + Telegram** — gated actions and discovered-target requests are decided both from the Web UI (M9) and from Telegram inline Approve/Deny buttons (M10); the other option (Web UI only) is not used. This enables Telegram approval callbacks; it does **not** amend the M6 approval authority, expiry, exact-scope, or exactly-once rules, and approvals remain available via API/CLI regardless. | Web UI + Telegram (decided) | M10 (Telegram). |
| D2 | Scheduled tasks | v1; post-v1 | Final roadmap shape (adds a milestone after M12 if v1). |
| D3 | Private tunnel | none; WireGuard; Tailscale | Off-LAN access testing (M9 or later). |
| D4 | Web UI framework. **DECIDED 2026-10-11 (operator, at M9): React + TypeScript + Vite + Tailwind**, built as a pure static SPA (Node is build-only; the production host runs no Node, preserving "Caddy is the only LAN listener"). The other option (SvelteKit) is not used. This selects the frontend build tooling only; the frozen architecture (static client of the `/v1` API, no frontend-owned authoritative state, no second auth tier) is unchanged. | React + TypeScript + Vite + Tailwind static SPA (decided) | M9. |
| D5 | Broker credential-store encryption. **DECIDED 2026-10-11 (operator, at M8): libsodium secretbox file** — authenticated encryption via the maintained PyNaCl `nacl.secret.SecretBox`; the other options (age-encrypted file, SQLCipher DB) are not used. This selects the storage mechanism only; the frozen Broker architecture is unchanged. | libsodium secretbox file (decided) | M8. |

### OPEN-ACK (recorded recommendation, operator acknowledgement required)

| # | Default | Blocks |
|---|---|---|
| A1 | System secrets delivered via systemd credentials (`LoadCredentialEncrypted=` where the host supports it, otherwise `LoadCredential=` from root-owned `0600` files). **Acknowledged 2026-10-10.** | M5 (first system secret: model API key). |
| A2 | Persistent browser profiles ship in v1 as opt-in. Default is an ephemeral profile. Profile data at rest is protected by host disk encryption rather than per-volume encryption. | M12. |
| A3 | Audit chain verified at startup plus every 6 h. | M2. **Acknowledged 2026-10-07.** |
| A4 | Approval policy default rule set (`03_DATA_AND_CONTRACTS.md § Approval Policy`): the fixed rules, the 900 s default timeout, denial behavior, and future skill-based raises. **Acknowledged 2026-10-11** (operator, at M6). | M6. |
| A5 | Screenshots are captured for the operator and are **not** sent to the planner by default (per-route flag). **Acknowledged 2026-10-10.** M5 implements only the acknowledged default (`send_screenshots = false`); `send_screenshots = true` is **rejected at config load** (EX_CONFIG), never silently honoured. **Functional screenshot disclosure to a model provider (the `true` path) is DEFERRED beyond M5 — operator-approved 2026-10-10** (ADR 0001; tracked as `A5-IMG-001` in `docs/06 § Post-v1 Backlog`). Promotion requires a use case, a disclosure-boundary review, explicit operator approval, and a roadmap scope amendment; the deferral approval authorizes no milestone. | M5 (default-off path); functional disclosure is an approved, unscheduled deferral (`A5-IMG-001`). |
| A6 | In-flight tasks **terminate safely** on Coordinator restart. `SIGTERM` → `aborted`/`shutdown`, and unclean restart → `aborted`/`unexpected_shutdown`. They are not resumed. In M2 only `queued` is reachable, and queued tasks persist across restart. | M3 (first in-flight states). **Acknowledged 2026-10-07.** |

### DEFERRED

- Postgres migration path.
- Multi-operator identity model, OIDC/SSO.
- VNC/noVNC/Kasm handoff.
- Plugin marketplace or signed third-party skill distribution.
- Distributed runners across hosts.
- Prometheus / OpenTelemetry exporters.
- Zero-downtime upgrades.
- Generalized resource-arbitration framework.

---

## Architectural Invariants

These hold at all times during implementation and operation. Violating one is a design-level bug.

1. **Coordinator exclusivity**: no process other than the Coordinator holds both model-gateway handles and runner-lifecycle handles.
2. **Executor-only runners**: a runner never calls a model, authorizes an action, chooses the next action, or changes task state.
3. **One action per cycle**: the planner yields exactly one `next_action` per cycle, and at most one action per task is in flight.
4. **Gate before execution**: no action reaches a runner without an `allowed` Gate decision (or an approved `approval_required` decision) recorded first.
5. **Target authority**: no browser action executes unless it references an active target authorization for its task that covers its target. Seen URLs confer no authority.
6. **Credential opacity**: no raw credential value appears in a model prompt, audit record, log line, Coordinator database row, executor message, or event payload. Plaintext exists only in the Broker store, transiently in the Injector, and in the page it was filled into.
7. **Runner isolation**: a runner has no path to host-local services or private networks, and no shared state with other runners.
8. **Audit append-only**: no `UPDATE` or `DELETE` on the audit table. The chain verifies at startup.
9. **Skill-version immutability**: no `UPDATE` or `DELETE` on skill versions. A task is pinned to one skill version for its whole life.
10. **Explicit state transitions**: no task state change outside the declared state machine. Illegal transitions raise.
11. **No duplicate execution**: an action is dispatched at most once. An action whose outcome is unknown after a crash is marked `outcome_unknown` and is never automatically retried.
12. **No silent degradation**: a failing subsystem reports `degraded`/`unhealthy` on `/v1/health` or the Coordinator refuses to start.
