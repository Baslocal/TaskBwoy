# 06 — Implementation Roadmap

> This document breaks TaskBwoy v1 into small vertical milestones. Every milestone delivers one real capability, leaves the repository working, and is independently testable.
> Processes, tables, routes, CLI commands, config sections, and repository paths appear **only** in the milestone that needs them.
>
> Revision 2 (2026-10-06): reconciliation pass. Fake supervisors, synthetic runners, and stub-execution milestones were removed. M1 is now the boring foundation only.

---

## Guiding Rules

1. Implement milestones in order. Do not start one until the previous milestone's acceptance criteria are met.
2. Every milestone ends with the Coordinator able to start, pass its tests, answer `/v1/health`, accept `SIGTERM`, and restart cleanly after an unclean stop.
3. **Production code implements real contracts from the moment it first appears.** There is no production code that returns canned results, no "synthetic" runner behavior, no planner that always says `complete`, and no module that exists only to be replaced.
4. Tests may inject fixture planner responses and fake external adapters (fake LiteLLM transport, fake Telegram transport, fake Podman for unit tests). These live only under `tests/`.
5. A capability that a milestone cannot deliver for real is not part of that milestone.
6. Where a later capability is absent, the earlier behavior must be complete and correct in its own right. Example: before M5, a `running` task has no planner. It stays `running` until abort, wall-clock budget, lockdown, or shutdown. That is the real behavior of those paths and not a placeholder. M5 adds a driver for the loop.
7. Dependencies are pinned, and each new one is justified in the change description.
8. No silent scope expansion. If a milestone needs something not in `01_PROJECT_SCOPE.md`, stop and ask.

---

## Milestone Index

| # | Milestone | Real capability delivered |
|---|---|---|
| M1 | Coordinator Foundation | A boring service: boots, owns its DB, reports health, stops cleanly, restarts safely. |
| M2 | Task & State Core | Operator can submit, list, inspect, and abort tasks. State machine, budgets, target registry, audit chain. (Auth and lockdown deferred to M9.) |
| M3 | Runner Lifecycle | Real rootless Podman runner pod with UDS, heartbeat/liveness, ownership-verified reaping, orphan cleanup, `--network=none`. (Host pressure + egress deferred to M4.) |
| M4 | Browser Executor | Runner runs Playwright/Chromium. Coordinator obtains real observations of authorized targets; observation sanitization. |
| M5 | Model Gateway & Planner Loop | End-to-end autonomous task: plan → gate (schema, target, budget) → execute → observe → completion verification. |
| M6 | Approvals & Discovered Targets | Approval policy, `awaiting_approval`, decisions via API/CLI, `request_target` → operator-approved discovered authorizations. |
| M7 | Skills | Immutable skill versions with preauthorized targets, route selection, approval raises, budget presets, and the diff-review install flow. |
| M8 | Credentials | Broker service, per-runner Injector, one-use grants, `fill_credential`, credential-ingress route. |
| M9 | Operator Web UI & Ingress | Caddy TLS, UI sessions, Web UI for every surface implemented so far. |
| M10 | Telegram & Webhook | Telegram intake, status, notifications, lockdown entry, approvals if D1 = Web UI + Telegram; signed iOS Shortcut webhook. |
| M11 | Human Handoff | Operator takes and returns control of the live browser through the restricted CDP relay. |
| M12 | Persistent Profiles & Operations | Profiles with exclusive lease (if A2), backup/restore, `install.sh`, upgrade with rollback. |

### Ordering rationale (operational dependencies only)

- **Target authorization and the core Gate are in M5, not deferred.** No model-proposed action may execute without a target check (invariant 5), so the first milestone that executes model-proposed actions must include it. M6 adds the parts that depend on human decisions (approvals, discovered targets).
- **Completion verification is in M5.** Without it, the first end-to-end milestone would mark tasks `completed` on an unverified claim. The `completed` state must mean the same thing from its first use.
- **Skills (M7) come before credentials (M8).** A skill's approval raises and preauthorized targets are inputs the credential Gate rules read. Skills need nothing from credentials.
- **The Web UI (M9) comes after credentials.** The UI is a client of the API, and building it once over the full core API avoids re-touching every screen. The core is exercised via API/CLI before that.
- **Handoff (M11) needs the Web UI** (the operator's browser surface) and the M4 executor's CDP session.
- **Telegram/webhook (M10) come after the UI** because the D1 decision shapes Telegram approvals, and notification deep links point into the UI.

---

## M1 — Coordinator Foundation

**Objective**: TaskBwoy is a boring service that boots correctly, owns its database correctly, tells us whether it is healthy, shuts down correctly, and restarts without damaging state.

**In scope**

- Python project and package setup: `pyproject.toml`, pinned dependencies, committed lockfile (choose `uv` or `pip-tools` and lock it), ruff + ruff format, mypy `--strict` on `app/`, pytest + pytest-asyncio.
- Configuration loading and validation: TOML → Pydantic v2 (`extra="forbid"`), sections `[server]`, `[database]`, `[logging]`, `[shutdown]` only. Invalid config → exit 78.
- SQLite connection lifecycle: open, pragmas, `quick_check`, single writer with serialized short transactions, periodic and shutdown checkpoints, close.
- Migration runner: ordered files, checksum verification (drift is fatal), pre-migration backup for non-empty DBs, one transaction per migration.
- `migrations/0001_foundation.sql`: `schema_migrations`, `service_runs`. Nothing else.
- Structured JSON operational logging with the field allowlist.
- Coordinator process lifecycle: uvicorn on `127.0.0.1`, startup sequence, `sd_notify` `READY=1`/`STOPPING=1`/watchdog, `service_runs` bookkeeping.
- `GET /v1/health` (`starting|healthy|unhealthy|stopping`, subsystems `config`, `database`) and `GET /v1/status` (version, uptime, service run id, schema version, last unclean stop).
- Graceful `SIGTERM` shutdown (drain, checkpoint, `clean_stop_at`, exit 0).
- Restart after an unclean stop: detect it via `service_runs`, record it, and boot normally.
- `systemd/taskbwoy-coordinator.service` and README manual-install steps.
- Test harness proving all of the above.

**Repository paths introduced**: `pyproject.toml`, lockfile, `app/` (`main.py`, `config.py`, `db.py`, `migrations.py`, `logging.py`, `health.py`, `lifecycle.py` — names may be adjusted, but keep them this small), `migrations/0001_foundation.sql`, `systemd/taskbwoy-coordinator.service`, `tests/`, `README.md`.

**Explicitly excluded**: models, Playwright, Podman, Telegram, Web UI, Caddy, credentials and secrets, skills, handoff, tasks, audit chain (no consequential events exist yet), operator auth, any CLI subcommand, backup/restore UX, `install.sh`, generalized resource ownership, penetration testing.

**Tests required**

- Config: valid; missing required; wrong type; unknown key → exit 78 with a specific message.
- Migrations: fresh DB applies 0001; re-run is a no-op; modified applied file → fatal checksum error; pre-migration backup is created for a non-empty DB and not for an empty one; a failing migration leaves the DB at the previous version.
- DB: pragmas set; `quick_check` failure on a corrupted file → refuse to start.
- Lifecycle (subprocess): start → `/v1/health` healthy → `SIGTERM` → exit 0, `clean_stop_at` set, WAL truncated.
- Chaos: `SIGKILL` during a write burst → restart → `quick_check` ok, previous run stamped `unclean_detected_at`, health healthy.
- Logging: a context object with an unknown or secret-looking field never emits that field.
- Unit file passes `systemd-analyze verify`.

**Acceptance criteria**

- All tests pass; coverage ≥ 85% on `app/`.
- On a Debian 12 / Ubuntu 24.04 host, `systemctl start` → healthy; `systemctl stop` → clean; `kill -9` → automatic restart → healthy.
- No TODOs, stubs, or placeholder returns in production code.

---

## M2 — Task & State Core

**Requires**: A3 acknowledged; A6 acknowledged. (Both acknowledged 2026-10-07.)

**Objective**: The Coordinator is a real task server. The operator submits, lists, inspects, and aborts tasks over the loopback API and CLI. State transitions are enforced, and consequential events are hash-chained.

**Operator decisions applied to M2**: API-token authentication and operational lockdown are **deferred to M9** (operator-surface/ingress). The M2 loopback server is unauthenticated. The target-authorization **registry** is in M2 (storage, materialization, revoke); Action Gate enforcement is later.

**In scope**

- Migration `0002`: `tasks`, `task_budgets`, `target_authorizations`, `audit_events`, `audit_chain_head`. (No `operators`/`system_state` — deferred to M9; `tasks` has no `operator_id` yet.)
- Intake: canonical submission → task + budget (defaults, ceilings) + `operator_provided` and `system_configured` authorizations, with per-channel `submission_key` idempotency.
- State machine module with the full transition table from `03`. The only transition reachable by a real M2 trigger is `queued → aborted` (operator abort); the rest are present, unit-tested for legality, and raise if called illegally.
- Audit writer and verifier (startup and periodic, A3). Verification failure → `unhealthy` and intake refused (read/verify still available).
- Routes: `/v1/tasks` (GET, POST), `/v1/tasks/{id}`, `/abort`, target revoke, `/v1/audit/events`, `/v1/audit/verify`.
- CLI (`taskbwoy`): `task submit/list/show/abort`, `target revoke`, `audit verify`.
- Recovery step: non-terminal tasks on unclean restart (only `queued` exists now; they stay queued).

**Tests required**: every route's happy and error paths; every legal transition succeeds and every illegal one raises and rolls back; each transition writes exactly one `task_state_changed` event in the same transaction; tampering with any field of an event (payload or metadata) is detected at the right id; 50 concurrent submissions keep the chain valid; concurrent conflicting transitions resolve to one winner; duplicate `submission_key` is idempotent; conflicting duplicate rejected; target URL normalization (case, IDNA, default ports, path prefix); budget ceilings enforced at intake; a real restart (graceful and SIGKILL) preserves queued tasks and the chain verifies.

**Acceptance**: `curl` against `127.0.0.1` submits, lists, shows, and aborts a task; `taskbwoy audit verify` passes; coverage ≥ 85%.

**Excluded**: runners, models, approvals, authentication, lockdown, Caddy/TLS (loopback only for now).

---

## M3 — Runner Lifecycle

**Requires**: A6 acknowledged.

**Operator decisions applied to M3**: host-pressure admission and runner egress/nftables isolation are **deferred to M4** (they belong with real browser workloads and external network access). M3 runners use `--network=none`. Wall-clock Budget Governor behavior is deferred to later budget enforcement; M3 enforces only runner lifecycle bounds. Lockdown remains M9.

**Objective**: Queued tasks get a real rootless Podman runner pod. The Coordinator owns its lifecycle completely.

**In scope**

- Migration `0003`: `runner_sessions` (+ one-open-runner-per-task index).
- Runner image built from `runner/` with a browser-free executor entrypoint speaking the frozen UDS envelope: events `ready`/`heartbeat`/`fatal`, request `shutdown`. `--network=none`. The image grows in M4.
- Shared stdlib-only `wire` protocol (frozen envelope `{v,id,kind,method,params,ts}`, size cap, full validation); Coordinator-side `RunnerChannel`.
- Podman adapter (narrow `subprocess`, timeouts, no shell/Docker socket); pod-level `--userns keep-id` mapping.
- Runner Manager: ownership-verified pod create/stop/remove (labels `taskbwoy.managed`/`runner_id`/`task_id`), readiness + heartbeat liveness, `runner_grace_sec` before forced removal, deterministic provision/stop side-effect ordering, startup/shutdown reconciliation + `taskbwoy orphan-cleanup` (`ExecStopPost=`, Podman-only).
- Dispatcher: `queued → starting` when spawnable and `active < max_concurrent`; bounded preflight retry recovers a transient Podman outage without a restart.
- Runner lifecycle bounds: provision/readiness timeout, heartbeat/liveness, stop grace, per-runner CPU/memory/PID limits, `max_concurrent`.
- Shutdown and A6 recovery paths for tasks with runners.

**Behavior at end**: a submitted task reaches `starting` and stays `starting` until abort, shutdown, or a runner failure/loss. `starting → running` requires an initial observation, which arrives in M4 — a ready runner does not make the task `running`. Every exit path confirms the owned pod is gone and closes the session with the correct `exit_reason`. Runner-infra unavailability leaves tasks `queued` and never blocks intake.

**Tests**: migration (fresh + M2→M3 + backup + checksums + one-open-runner index); UDS envelope validation + fail-closed + executor self-termination; Podman adapter argv/parsing (fake subprocess); provision→ready; ready-timeout and runner-loss → task failed; abort (incl. cleanup-failure → not terminal); ownership-verified destruction (same-name unrelated pod survives); reconcile removal-failure leaves session/task open with no false audit; transient-Podman recovery; readiness only after startup decision; shutdown fail-closed. Real rootless-Podman behavior is a separate host-acceptance pass.

**Acceptance**: unit/integration suite green without a container runtime; host-acceptance (separately authorized) proves real rootless-Podman create/ready/stop/reconcile/orphan-safety and that no pod remains after `systemctl stop` or recovery.

---

## M4 — Browser Executor

**Status**: CLOSED and published — technically accepted (implementation PASS) on exact source `87a39457c1c3ff63a26293c185b53ad99e208414`. The scope, tests, and acceptance criteria below are unchanged.

**Objective**: The runner is a real Playwright/Chromium executor, and the Coordinator obtains real observations of authorized targets.

**In scope**

- Runner image adds pinned Playwright and Chromium. Playwright drives Chromium over its executor-private CDP pipe (`--remote-debugging-pipe`): M4 opens no CDP TCP listener and publishes no port. (The separate Injector-accessible pod-local CDP transport the credential Injector needs is introduced in M8, not M4.) Chromium keeps its own sandbox (`--no-sandbox` is not used).
- Executor `observe` and `execute` for the full browser action set (`navigate`, `click`, `type`, `select_option`, `press_key`, `scroll`, `wait_for`, `extract`, `download`), returning result, final URL, and observation.
- Element-ref snapshot (text + interactable elements with refs) and screenshot capture.
- Migration: `observations`.
- Observation Sanitizer (Coordinator): caps, text normalization, element list, URL-authorization marking, password-field masking.
- `starting → running`: after `ready`, the Coordinator navigates the executor to the initial authorization (`03 § Target Authorization Model`) and stores the sanitized initial observation. The observation insert, the `starting → running` transition, and its `task_state_changed` audit event commit as **one** transaction. `running` is never exposed without its stored initial observation.
- Artifacts directory, screenshot route, retention by size cap.
- **Runner egress isolation** (deferred to M4 from M3). Runners stop using `--network=none` and attach to a dedicated TaskBwoy runner network; host firewall rules (`04 § Runner Egress Isolation`) enforce the contract. A runner may reach the **public internet** (and public-web subresources, which are unrestricted — isolation is not target authorization); it must **not** reach the host's loopback or local services, host/LAN addresses, RFC 1918, IPv4 link-local, CGNAT (`100.64.0.0/10`), or IPv6 link-local/ULA. If the required network/firewall prerequisite that the Coordinator can verify is absent, a networked runner does **not** spawn (`spawn_allowed=false`, health degraded, queued tasks stay queued, intake continues) — fail closed; never fall back to unrestricted networking.
- **Host-pressure admission** (deferred to M4 from M3). `[host_pressure]` thresholds (`cpu_percent_max=80`, `mem_percent_max=85`, `io_wait_pct_max=20`, `check_interval_s=10`, `03 § Host-Pressure Thresholds`). When any threshold is exceeded, `can_spawn()`/`spawn_allowed` is false: `queued → starting` is withheld, queued tasks stay queued, intake still works, and existing running runners are **not** killed. The runner subsystem / overall health reports `degraded` with a useful reason. Pressure samples are telemetry (health and logs), never audit, never authoritative DB events. When pressure clears, the dispatcher resumes automatically with no restart.

**Behavior at end**: a submitted task reaches `running` with a real observation of its first target, visible via `GET /v1/tasks/{id}`. It then stays `running` until abort, lockdown, shutdown, or wall-clock budget. No planner exists yet, so no further actions run. In production the Coordinator uses the executor's `execute` for exactly ONE action per task — the initial Coordinator-directed `navigate` to the first authorization that produces the initial observation (`03 § Target Authorization Model`; not a model proposal, and not an M5 Action-Gate action). The full nine-action set and the `execute` failure paths are otherwise exercised only by integration tests against a local test server until M5 adds the planner/Gate dispatch loop.

**Tests**: every action type against a local test site; stale/detached element refs rejected; redirect final-URL reporting; sanitizer caps, masking, and authorization marking (including a redirect outside scope yielding `covering_target_ref = NULL`); password-sentinel absent from the DB and logs; oversized screenshot handling; download size cap and filename/path safety; navigation timeout; migration `0004` (fresh + M3→M4 + backup + checksum + rollback + index); the atomic initial-observation/`starting → running`/audit transaction, including that a navigation/observation failure never leaves a task `running` without an observation; host-pressure refusal (each threshold) withholds spawns while intake continues and queued tasks stay queued and running runners are not killed, and recovery resumes the dispatcher when pressure clears; the Podman argv attaches the dedicated runner network (never `--network host`, never a published CDP port) and preserves the M3 `cgroupfs`/`--cgroups=split`/keep-id/read-only/`no-new-privileges`/`cap-drop ALL` properties; a missing egress prerequisite refuses the spawn.

**Acceptance**: a task with target `https://example.com` yields a stored observation with the page title, and the task reaches `running` only after that observation is durable; Chromium runs non-root with its sandbox enabled and exits cleanly on teardown. On the Debian 12 reference host: public-web egress from the browser runner succeeds while egress to the host/loopback, LAN/RFC 1918, link-local, and CGNAT destinations fails (proven by real connection attempts, not configuration inspection); host pressure above a threshold refuses a new spawn without killing a running runner; and the M3 per-runner cgroup limits (`memory.max`, `cpu.max`, `pids.max`) remain enforced on the payload child cgroup.

---

## M5 — Model Gateway & Planner Loop

**Requires**: A1 and A5 acknowledged.

**Objective**: A task runs autonomously end to end: plan one action → gate → execute → observe → … → `finish` → verify → `completed`.

**In scope**

- System secret delivery (A1) for the model API key; `[models]` routes.
- Model Gateway (LiteLLM): purpose → route resolution, in-route fallback, durable pre-call budget reservation + post-call settlement, integer micro-USD accounting.
- Migration: `model_calls`, `actions`, `completion_checks`; `observations.action_id`.
- Context Builder and the `next_action` Pydantic union; invalid-output retry.
- Action Gate steps 1–3 and 5 (schema, state, target authorization, budget). The approval step is not present yet. Any action the M6 approval defaults (A4) would gate is **rejected** with `approval_unavailable` until M6 — in M5 that is `download` (always) and `type` with `submit: true` citing a non-`operator_provided` authorization (e.g. a `system_configured` target); `type submit:true` on an `operator_provided` authorization is allowed. This is a permanent Gate rule ("no approval mechanism → reject"), not a stub.
- Planning loop, one in-flight action per task; write-ahead dispatch (the `allowed` action with `status='dispatched'` and its audit events commit **before** the UDS `execute` frame is sent) with `outcome_unknown` recovery.
- `fill_credential` → rejected with `credentials_unavailable` until M8 (same principle).
- Control actions: `finish` → Completion Verifier; `give_up`; `request_target` and `request_handoff` → rejected with `approval_unavailable` / `handoff_unavailable` until M6/M11 (same principle).
- Completion Verifier: deterministic checks plus verifier model call, bounded rejections.

**Tests** (fixture planner responses via a fake LiteLLM transport in `tests/`): a multi-step task completes; an action citing a foreign or revoked `target_ref` is rejected; a target revoked *after* its covering observation was stored is rejected at the Gate; a navigate outside the scope is rejected; an element action on an unauthorized page is rejected; a stale `observation_id` is rejected; `download` and `type submit:true` on a non-`operator_provided` target are rejected `approval_unavailable`; invalid output is retried, then fails; each budget dimension trips at the right moment (model-call reservation, cost reservation+settlement, actions, wall); in-route fallback occurs and never crosses routes; verifier rejection loops then fails; `SIGKILL` mid-dispatch → `outcome_unknown`, never re-dispatched, and an unsettled `model_calls` reservation → `outcome_unknown` on restart; the full emitted log line — including the free-text `msg` field, not only allowlisted context — contains no prompt, completion, page text, or API key, and the DB stores only `prompt_sha256` plus accounting metadata.

**Acceptance**: the canonical use case (release notes → summary) completes against the real site with a real API key on a developer host, and the audit log reads as a transcript of the decisions.

> **Status — CLOSED 2026-10-10.** Engineering complete; real-host operational acceptance **PASSED** on Debian 12 at accepted source `f0f7bb924235024db641b1d1e54390824c50c2b3`. The canonical task completed with a verifier-accepted result; model accounting/budgets correct; ownership-verified runner cleanup; genuine SIGKILL A6 no-replay recovery; audit chain verified. **Published to `origin/main` by fast-forward** (release candidate `c5cc3f6`, then this documentation-only closure commit) and **formally CLOSED** under operator authorization on 2026-10-10. Scope and acceptance criteria above are unchanged.

> Screenshot disclosure to a model provider (`send_screenshots = true`) is **not** part of M5 and is **not** required for M5 acceptance: M5 is a text planner and the default-off path (`false`, rejecting `true` at config load) is the complete A5 behavior for M5. Functional disclosure is an operator-approved deferral tracked as `A5-IMG-001` in `§ Post-v1 Backlog`; see ADR 0001. This note does not change the acceptance criterion above.

---

## M6 — Approvals & Discovered Targets

**Requires**: A4 acknowledged (operator, 2026-10-11).

**In scope**: migration `approvals` and `target_authorizations.approval_id`; the approval policy (A4) as Gate step 6; `running ⇄ awaiting_approval`; expiry → `failed approval_expired`; denial fed back to the planner; `request_target` → target approval → `operator_approved_discovered` authorization; approval routes and CLI; `/v1/status` pending count.

> **Status — CLOSED 2026-10-11.** Engineering complete; the two approval-path corrections accepted; required local regression tests passed (full suite 562 passed/1 skipped; ruff + mypy `--strict` clean; the Tests below all implemented). Real-host operational acceptance **PASSED** on Debian 12 — the canonical task requiring a download and a discovered domain completed after exactly two CLI approvals (one discovered-target approval, one download approval), with exactly-once approved-action dispatch, a genuine Completion Verifier verdict, a verified audit hash-chain, and ownership-verified runner cleanup. Accepted engineering source `02be6c1`; published M6 acceptance revision `f524288` (final GitHub publication independently verified). **Published to `origin/main` by fast-forward and formally CLOSED** under operator authorization on 2026-10-11. Scope, Tests, and acceptance criteria above are unchanged.

**Tests**: each policy rule; approve dispatches exactly once; deny returns to the planner; expiry; abort while pending; concurrency (double approve → one dispatch); discovered-target approval creates exactly the requested scope; a seen URL without approval is never actionable.

**Acceptance**: a task that needs a download and a discovered domain completes after two CLI approvals.

---

## M7 — Skills

> **Status — CLOSED 2026-10-11.** Engineering complete; migration `0007` (schema v7): `skills`, insert-only `skill_versions`, `tasks.skill_version_id`, `target_authorizations.skill_version_id`. Stage→diff→confirm→activate over API + CLI; intake pins the active version and materializes `skill_preauthorized` targets, route selection, approval raises, and budget presets; the verifier's deterministic step enforces result requirements. New dependency `pyyaml==6.0.3`. Two independent-review findings were resolved (`519278d`): explicit route-selection failure (no silent cross-route fallback) and durable on-disk skill staging (`<root>/skills/staging/<token>/`). Full suite 599 passed/1 skipped; ruff + mypy `--strict` clean; coverage 92%. **Real-host operational acceptance PASSED** on Debian 12 (2026-10-11): the `web_summarize` example skill installed through diff review and task `01M4MJYR8P1WE8FP42JT4Y257G` completed using the skill's preauthorized target with its selected routes, required-field enforcement, a verifier-accepted result, verified audit chain, and runner cleanup; a focused stage → restart → confirm smoke test confirmed durable staging. Accepted implementation source `4926a19` + correction `519278d`; **published to `origin/main` by fast-forward and formally CLOSED** under operator authorization on 2026-10-11 (publication independently verified). Scope, Manifest shape, Tests, and Acceptance below are unchanged.

**In scope**: migration `skills`, `skill_versions`, and `tasks.skill_version_id`, `target_authorizations.skill_version_id`; manifest schema (YAML input → canonical JSON → sha256); staging, diff, confirm, and activate flows (API + CLI); at task creation, pin the active version and materialize `skill_preauthorized` authorizations; route-name selection (config-defined routes only); approval raises; budget presets within ceilings; result requirements for the verifier's deterministic step. Example skill: `skills_examples/web_summarize/manifest.yaml`.

**Manifest shape**

```yaml
name: web_summarize
version: 0.2.0
description: Summarize a web page's main content.
targets:                      # skill_preauthorized
  - { label: "GitHub releases", origin: "https://github.com", path_prefix: "/" }
routes:                       # must name routes defined in taskbwoy.toml
  planner: default
  verifier: verify
approval:
  raise:
    action_types: [download]
    origins: ["https://github.com"]
budget:
  max_wall_sec: 300
  max_cost_micro_usd: 500000
result:
  required_fields: [summary]
```

**Tests**: canonicalization stability; an unknown route name is rejected at staging; skills cannot lower approval rules; versions are immutable (convention test plus API has no edit); running tasks keep their pinned version after activation of a new one.

**Acceptance**: the example skill installs through diff review, and a task using it completes with its preauthorized target.

---

## M8 — Credentials

> **Status — CLOSED 2026-10-11.** Engineering complete; **D5 = libsodium secretbox file** (PyNaCl). Migration `0008` (schema v8): `credential_refs`, `credential_grants`, `actions.credential_ref_id`. The dedicated `taskbwoy-broker` process holds browser-credential values in the D5 encrypted store behind separate control (Coordinator) and redemption (Injector) sockets, with TOTP computed in-Broker; the per-runner Injector container redeems a one-use grant and fills over the pod-local CDP port, then discards the value. One-use grants bound to credential+task+runner_session+origin+expiry; credential-origin binding (Gate step 4) composed with the A4 first-use approval and the M7 additive raises; credential-ingress route + CLI (metadata-only listing); Broker health on `/v1/health`; Coordinator-restart recovery contacts the Broker to revoke open grants (fail-closed on unconfirmed). **OS-enforced Broker/Injector redemption isolation** verified on the real host (the Coordinator identity is denied at the redeem socket; only the injector — via its mapped supplementary group — can redeem; the executor has no path). **Credential opacity** verified by a randomized scan over the Coordinator DB, logs, audit, model payloads, and executor frames; the corrected observation capture/sanitizer and the digest-pinned corrected runner image were verified, and the pre-fix historical observation exposure was remediated. Full suite **654 passed/0 skipped** (the local real-Chromium login E2E executed, not skipped); ruff + mypy `--strict` clean; coverage 89%. **Real-host operational acceptance PASSED** on Debian 12: the canonical task completed using a stored credential through the real planner → Gate → two first-use approvals → Injector fills → Completion Verifier, with the value existing only in the Broker store, a verified audit chain, and ownership-verified runner/injector cleanup. Accepted engineering source `271c91fe47db5a8fbd3f280e5f366010793fb9e4` (nine commits `2592cdd..271c91f`); **published to `origin/main` by fast-forward and formally CLOSED** under operator authorization on 2026-10-11 (publication independently verified). Scope, Tests, and Acceptance below are unchanged.

**Requires**: D5 decided.

**In scope**: `taskbwoy-broker` service (store per D5, control and redemption sockets, in-memory grants, TOTP computation); injector entrypoint and container in the runner pod; migration `credential_refs`, `credential_grants`, `actions.credential_ref_id`; credential-ingress route and CLI; Gate step 4 and the `fill_credential` approval rule; the grant flow; Broker health in `/v1/health`; recovery revokes open grants.

**Tests**: end-to-end login against a local test site; a grant is single-use; expired, wrong-runner, and wrong-origin grants are refused; an executor container cannot connect to the Broker; a leakage scan finds no value in the DB, logs, audit, model payloads, or executor frames, across a randomized run; Broker down → `credentials_unavailable`, other work continues; deleting a credential blocks new grants.

**Acceptance**: a login task completes using a stored credential, and the value exists only in the Broker store.

---

## M9 — Operator Web UI & Ingress

> **Status — CLOSED and published 2026-10-12.** Engineering complete; independent
> supervisory review returned a PASS; real-host staging acceptance passed and the
> deployed source was verified byte-for-byte equal to the accepted commit. **D4
> DECIDED: React + TypeScript + Vite + Tailwind** static SPA (Node build-only).
> Migration `0009`
> (schema v9): `operators`, `system_state`, `ui_sessions`, `tasks.operator_id` (added
> NULL-defaulting; the frozen backfill-to-1 runs in host-local `taskbwoy operator
> init`, FK-safe on a v8 upgrade). Unconditional argon2id/API-token + opaque-hashed
> UI-session auth behind one pure-ASGI middleware (every `/v1` route protected except
> `GET /v1/health` and login; CSRF = `HMAC(ui_session_key, session_id)` on cookie
> mutations); operational lockdown reusing `stop_all` (queued stays queued); backend
> support (Task-Detail model-call/completion/result projections, `/v1/status`
> integrations+lockdown, audit NDJSON export, authenticated SSE `/v1/events`); the
> `ui/` static SPA (10 screens + Login) served by the Coordinator; and the Caddy
> ingress (`deploy/Caddyfile`: tls internal / custom cert / CIDR 403 / loopback
> reverse-proxy).
>
> **Testing evidence (final).** Distinguish live-host from isolated integration
> testing: **Playwright e2e — 6 executed, 0 skipped.** Five workflows run against the
> **live TLS staging host** `https://<staging-host>` (submit-task, revoke-target,
> lockdown/unlock, add-credential, install-skill); one (**approve**) runs against an
> **isolated deterministic instance** seeded through the production Gate path
> (`tests/e2e_seed_approval.py`, no model/runner, the live DB untouched), because a
> pending approval arises only from the Gate during planning; during final
> reconciliation the **submit-task** workflow was also rerun against the deterministic
> instance to confirm `source_channel = 'web'` end-to-end. Python **693 passed/0
> skipped**, coverage 88%, ruff + mypy `--strict` clean; UI **27/27 vitest** + clean
> `vite build`.
>
> **Real-host acceptance PASSED** on VM <staging-host>: `0009` applied v8→v9 (existing
> tasks backfilled to operator 1, 0 FK violations), auth enforced over HTTPS through
> Caddy (internal CA), SPA served, the **CIDR-403 ingress gate verified**, Broker (M8)
> preserved.
>
> **M9-FINAL corrections (local commits).** (1) the approval Playwright e2e now PASSES
> by actual execution on the deterministic instance; (2) the host `taskbwoy` CLI
> authenticates as the service user from a default `0600` token file (docs/05 § CLI).
> **Final contract reconciliation (this change):** the Approvals screen now shows full
> decision context (task identity, proposed action parameters or the exact requested
> target origin/prefix, Gate reason, expiry, current page + latest screenshot) and an
> **Abort task** control, reusing the existing task-detail/screenshot/abort APIs; Web
> UI submissions use `source_channel = 'web'`; the Task Board gained the documented
> state/channel/skill/date filters (channel + skill filtered server-side via a small
> `GET /v1/tasks` extension), running-task current page origin and browser-owner
> (automation this milestone), and queued waiting reasons derived from `/v1/status`;
> Task Detail presents the loop in execution-cycle order (observation → proposed
> action parameters → Gate decision/reason → any approval → outcome) instead of all
> observations before all actions. The reconciliation's changed surfaces were
> re-deployed to the authorized staging host and the deployed source verified equal to
> the accepted commit (all `app/*.py`, migration `0009`, `/etc/caddy/Caddyfile`, and
> the `ui/dist` bundle sha256-match).
>
> **Exact accepted engineering source = `f0737eb26601e96c49093e4ec00caeb46337f7c8`** —
> the chain `74cc1f4` → `4cfc58f` → `a910bd4` → `eb47026` → `9839750` → `92571c3` →
> `9c20269` → `f0737eb` (final docs/05 product-surface reconciliation). **Published to
> `origin/main` by fast-forward (`04400ed..f0737eb`, eight commits) and formally
> CLOSED** under operator authorization on 2026-10-12, followed by this
> documentation-only closure commit; the published HEAD was independently verified. New
> dep `argon2-cffi==23.1.0`. **M10 NOT authorized.** Scope, Tests, and Acceptance below
> are unchanged.

**Requires**: D4 decided. D3 needed only for off-LAN testing.

**In scope**: Caddy config (`tls internal` default, custom-cert option, CIDR restriction); migration adds `operators`, `system_state`, `ui_sessions`, and `tasks.operator_id` (backfilled to 1); **API-token authentication (argon2id) and `taskbwoy operator init`** (deferred here from M2 — the loopback server was unauthenticated before M9); **operational lockdown** (`system_state`, `/v1/system/lockdown` and `/unlock`, `taskbwoy lockdown/unlock`, `lockdown_entered`/`lockdown_exited` audit events, intake refused while locked); login/logout, CSRF; `ui/` with the chosen framework; screens for Board, Detail, Approvals, Integrations (read-only), Credentials, Skills, Health, Audit, and Lockdown; SSE live updates; static assets served by the Coordinator or Caddy.

**Tests**: component tests on critical paths; Playwright e2e (submit, approve, revoke target, lockdown/unlock, add credential, install skill); non-internal source → `403`; no response ever contains a credential value.

**Acceptance**: every workflow implemented so far is doable from the Web UI over TLS on the LAN.

---

## M10 — Telegram & Webhook

**Requires**: D1 decided. **D1 DECIDED (operator, at M10): Web UI + Telegram** — so Telegram carries inline Approve/Deny buttons (not notify-and-link).

> **Status — CLOSED and published 2026-10-12** (operator-authorized): staging-DEPLOYED
> to `<staging-host>` (schema 10), operational acceptance PASSED, and the accepted history
> published to `origin/main` by fast-forward (`ef8da54..4c5b0e1`, independently verified).
> Delivered on top of `ef8da54`: migration `0010` (schema v10) adds
> `webhook_nonces` (M10 adds no column to `operators`/`approvals` — `telegram_user_id`
> exists from 0009 and `decided_via='telegram'` from 0006). The aiogram long-poll
> worker runs inside the Coordinator (started at startup step 9, stopped first at
> shutdown; a start/runtime failure is `degraded`, never fatal) and implements
> `/task` (Intake, `submission_key = update_id`, URLs → `operator_provided` targets,
> reply with id + Web UI link), `/status`, `/abort` (existing task/runner lifecycle),
> `/lockdown` (confirm button, reusing the M9 `engage_lockdown`; unlock never over
> Telegram), `/approvals`, the completed/failed/awaiting-approval notifications, and
> inline Approve/Deny callbacks through the existing M6 service (`decided_via='telegram'`,
> nonce-bound, single-use by the approval's own pending→decided CAS). Only the enrolled
> `operators.telegram_user_id` is honored (host-local `taskbwoy telegram enroll`); every
> other sender is ignored without a response. The signed webhook `POST /v1/webhook/shortcut`
> verifies HMAC-SHA256 over the raw body, the ±60 s window, and a durable nonce accepted
> ATOMICALLY with the task; it is the one route the M9 auth middleware exempts from the
> operator token / UI session. Config gains optional `[telegram]`/`[webhook]`; the
> `telegram_bot_token`/`webhook_hmac_key` system secrets load via systemd credentials
> (A1, exit 78 if an enabled feature's secret is missing). New dependency
> **`aiogram==3.31.0`** (+ transitive `aiofiles`, `magic-filter`); it caps pydantic
> `< 2.14`, so `pydantic` is pinned to `2.13.5` (still Pydantic v2) — validated by the
> full regression suite. A final targeted correction then hardened three items: webhook
> request-size enforcement DURING stream consumption (independent of `Content-Length`,
> before HMAC); Telegram private-chat isolation (a command/callback in a group is ignored
> with no reply); and a REQUIRED absolute `web_base_url` whenever Telegram is enabled, so
> the `/task` reply and the link beside approval context are always clickable (docs/05
> §15). Gates after the correction (verified by actual test output): Python **758 passed /
> 0 skipped**, coverage 87%, ruff + mypy `--strict` clean; aiogram is reached only through
> a lazily-imported transport and a fake transport covers the tests. **Staging deployment
> + operational acceptance PASSED on `<staging-host>` (Debian 12) on 2026-10-12**
> (operator-authorized): deployed source `25e9d33`; migration `0010` applied 9→10
> (pre-migration + full M9 backups); the enrolled operator's Telegram `/task`s completed
> with results delivered over Telegram, and a real `download` approval was decided via
> the inline Telegram button (`decided_via=telegram`, dispatched exactly once); a signed
> Shortcut-format request through the live Caddy HTTPS ingress created one
> `source_channel=webhook` task (replay→409, bad-sig→401, other `/v1`→401). Per operator
> direction the **physical iOS Shortcut test is deferred**, substituted by that signed LAN
> HTTP submission (see Acceptance). Deviations: `web_base_url` set to the host Caddy site
> IP; a staging `webhook_hmac_key` provisioned; the invalid Anthropic key re-provisioned
> by the operator. **Published to `origin/main` by fast-forward (`ef8da54..4c5b0e1`,
> independently verified) and formally CLOSED 2026-10-12, followed by this
> documentation-only closure commit; accepted engineering source `25e9d33` (RC
> `33f4db4`), staging acceptance record `82ccbf6`. Final gates: 758 passed / 0 skipped,
> coverage 87%, ruff + mypy `--strict` clean. The operator-approved physical-iOS
> substitution stands (signed LAN HTTP through Caddy HTTPS, not an iOS device). M1–M9
> remain CLOSED; M11 NOT authorized; ADR 0002 / `MODEL-AUTH-001` remains deferred, not an
> M11/M12 requirement.**

**In scope**: system secrets `telegram_bot_token` and `webhook_hmac_key`; operator Telegram enrollment; aiogram worker with commands, notifications, and lockdown entry; approval buttons **only if D1 = Web UI + Telegram**, otherwise notify-and-link; migration `webhook_nonces`; `POST /v1/webhook/shortcut` with HMAC, time window, and nonce; README Shortcut setup section.

**Tests**: fake Telegram transport; non-operator user IDs are ignored; duplicate update → one task; callback replay, wrong user, and already-decided cases; `disable_web_page_preview` on every message with a URL; webhook signature, skew, and replay cases.

**Acceptance**: a task is submitted and its result delivered over Telegram; a task is submitted from an iOS Shortcut over LAN.

> **Operator-directed acceptance adjustment (2026-10-12).** For the M10 staging operational-acceptance baseline, the *physical iOS Shortcut* demonstration is **deferred** and substituted by a correctly **signed Shortcut-format HTTP request issued from a LAN client through the live Caddy HTTPS ingress** to the running `POST /v1/webhook/shortcut` route — creating one canonical task and enforcing the existing HMAC, ±60 s timestamp, and nonce-replay contracts. This is an acceptance-evidence substitution only: the backend webhook capability, payload schema, endpoint, and security constraints are unchanged, and physical iOS Shortcut device setup may be revisited later without further backend work. The original requirement (iOS Shortcut over LAN) is retained above for history.

---

## M11 — Human Handoff

**In scope**: migration `handoff_sessions` and `target_authorizations.handoff_id`; executor `handoff_begin`/`input`/`end` (screencast and input via the existing CDP session); the Coordinator's restricted WebSocket relay (allowlisted message types, size and rate caps); `running/awaiting_approval → operator_control → running`; `request_handoff` becomes accepted; the return-control origin grant; the UI handoff view; notifications for planner-requested handoff.

**Tests**: no planner dispatch while the operator owns the browser; message types outside the allowlist are dropped and the connection closed; return without a grant leaves the page unauthorized; return with a grant creates exactly one `operator_provided` authorization; abort during handoff; runner loss during handoff; keystrokes appear in no log or audit record.

**Acceptance**: the operator solves a CAPTCHA-style interstitial on a local test site through the UI, returns control, and the task completes.

---

## M12 — Persistent Profiles & Operations

**Requires**: A2 acknowledged (profiles part).

**In scope**: `browser_profiles`, `profile_leases`, `tasks.profile_id`; lease acquisition and release in transitions; the volume mount; profile API, CLI, and UI; `taskbwoy backup`/`restore`; `scripts/install.sh` (idempotent, `--dry-run`); `taskbwoy upgrade` with health-checked rollback.

**Tests**: two tasks on one profile serialize; a lease is released on every terminal path, including recovery; backup → wipe → restore reproduces state; install on a clean VM reaches healthy; an upgrade that fails health checks rolls back.

**Acceptance**: v1 success criteria in `01_PROJECT_SCOPE.md` are all demonstrated.

---

## Conditional Milestone

- **Scheduled tasks**: only if D2 = v1. Added after M12 via a scope amendment that defines the trigger model.

## Post-v1 Backlog (not scheduled)

VNC/noVNC handoff, Postgres, multi-operator, metrics exporters, zero-downtime upgrades, signed third-party skills, generalized resource arbitration (only if a fourth concrete ownership case appears).

### A5-IMG-001 — Optional Model Screenshot Disclosure

- **Status**: DEFERRED — APPROVED, NOT IMPLEMENTED (operator, 2026-10-10).
- **Priority**: Unscheduled; not required for M5 or any other frozen-milestone acceptance.
- **Capability**: Optional, operator-authorized disclosure of browser screenshots to compatible (vision) model providers — the functional `send_screenshots = true` path.
- **Current behavior**: Default-off; `send_screenshots = true` is rejected at configuration load (EX_CONFIG). Screenshots remain captured for operator inspection. No screenshot is disclosed to a provider.
- **Decision authority**: Operator.
- **Reference**: `docs/ADRs/0001-m5-screenshot-disclosure-deferred.md` (authoritative explanation, promotion gate, and the full future implementation plan + acceptance tests). See also `docs/02 § A5` and `docs/03 § Model Routing`.
- **Promotion rule**: Requires a demonstrated use case, a disclosure-boundary review (credential-opacity invariant preserved), explicit operator approval, and a roadmap scope amendment placing the work in a milestone. Not assigned to M6–M12; this entry creates no mandatory milestone. Review triggers and the M8 credential-boundary dependency are recorded in ADR 0001.

### MODEL-AUTH-001 — OAuth / subscription-based model authentication

- **Status**: PROPOSED — DEFERRED, NOT IMPLEMENTED (operator-raised 2026-10-12).
- **Priority**: Unscheduled; not required for any frozen-milestone acceptance.
- **Capability**: An alternative to the raw console API key for Model-Gateway auth — a provider-neutral `bearer`/OAuth mode (optionally with OAuth2 auto-refresh), so an operator can authenticate with a cost-capped subscription/OAuth token source instead of an uncapped pay-as-you-go API key, reducing the financial blast radius of a credential leak (a key exposed by an end user leads to a bounded subscription cost rather than an open-ended bill).
- **Current behavior**: The Model Gateway authenticates with `<provider>_api_key` (console API key) only; this remains the default and fallback.
- **Decision authority**: Operator. Amends the frozen M5 Model-Gateway auth boundary (requires operator approval + a roadmap scope amendment).
- **Reference**: `docs/ADRs/0002-model-auth-oauth.md` (context, options, implementation sketch, promotion gate). See also `docs/02 § A1 (System secrets)` and `docs/03 § Model Routing`.
- **Constraint**: The token source is operator-provided; the implementation must **not** reverse-engineer/clone a provider's first-party OAuth client (circumvention). Credential-opacity invariant preserved.

---

## Session Definition of Done

A Claude Code session on any milestone ends only when **all** of the following hold:

1. The code imports cleanly; ruff and mypy `--strict` pass.
2. The test suite passes locally.
3. Migrations apply forward on a fresh database and on the previous milestone's database.
4. The Coordinator starts, reports `healthy`, accepts `SIGTERM`, and restarts cleanly after `SIGKILL`.
5. Documentation touched by the milestone is updated in the same change.
6. No TODOs, placeholder returns, or `raise NotImplementedError` in production code touched this session.
7. The slice of the milestone's acceptance criteria targeted by the session is demonstrably met.
