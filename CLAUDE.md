# CLAUDE.md — Claude Code Operating Manual for TaskBwoy

> This file is not the architecture. The architecture lives in `docs/01_*` through `docs/06_*`. This file tells Claude Code how to implement it without redesigning it in flight.
>
> **Do not redesign frozen architecture while implementing it. If implementation exposes a contradiction or a missing decision, stop, document it, and ask for a decision instead of inventing one.**

---

## Priorities

**Deliverability → Availability/Stability → State Integrity → Extensibility → Security.**
When a choice serves a later priority at the clear cost of an earlier one, the earlier one wins. Security boundaries already in the architecture are kept. Do not add new security machinery for theoretical attacks.

---

## Authoritative Documents

When documents conflict, the lower number wins.

1. `docs/01_PROJECT_SCOPE.md` — scope; nothing silently expands it.
2. `docs/02_SYSTEM_ARCHITECTURE.md` — components, boundaries, decision register, invariants.
3. `docs/03_DATA_AND_CONTRACTS.md` — schema, state machine, `next_action`, contracts, API.
4. `docs/04_RUNTIME_AND_OPERATIONS.md` — host runtime, lifecycle, recovery, ops.
5. `docs/05_PRODUCT_SURFACES.md` — operator surfaces.
6. `docs/06_IMPLEMENTATION_ROADMAP.md` — milestones and acceptance criteria.
7. This file.

`ARCHITECTURE_SUMMARY.md` is a digest. If it disagrees with 01–06, 01–06 win.

`GIT_WORKFLOW.md` is authoritative for all repository, commit, and GitHub publication operations (see **Git and GitHub** below). It owns only the Git mechanics, not architecture.

---

## Current Phase and Milestone

- **Repository**: initialized; `origin` points at the published GitHub
  repository. The last published milestone and the exact `origin/main` commit are
  determined at publication time and governed by `GIT_WORKFLOW.md`; this file does
  not track a hard-coded remote SHA.
- **M1 — Coordinator Foundation**: CLOSED and published.
- **M2 — Task & State Core**: CLOSED and published (durable tasks, frozen state
  machine, budgets, target registry, hash-chained audit).
- **M3 — Runner Lifecycle**: **CLOSED and published.** Formal real-host acceptance
  PASSED on Debian 12 using accepted source
  `63d764c41b4d5d365ea68c8193e31557faf64ba2`; closed by the `docs(m3)` commit and
  published to `origin/main`. M3 delivered: a real rootless-Podman runner per task;
  durable `runner_sessions`; the frozen UDS protocol
  (`ready`/`heartbeat`/`fatal`/`shutdown`); readiness/heartbeat/liveness with
  `runner_grace_sec`; ownership-verified cleanup; deterministic provision/stop
  ordering and startup/shutdown reconciliation; delegated cgroup-v2 CPU/memory/PID
  limits; `max_concurrent` dispatcher behavior (`queued → starting`);
  `--network=none`; and normal shutdown plus A6 unclean-restart recovery.
- **M4 — Browser Executor**: **CLOSED and published.** Technically accepted
  (implementation PASS) on exact source
  `87a39457c1c3ff63a26293c185b53ad99e208414`; publishing M4 did not authorize M5.
  M4 delivered: the runner gains
  pinned Playwright + Chromium (non-root, Chromium sandbox enabled; Playwright
  drives Chromium over its executor-private CDP pipe, `--remote-debugging-pipe`,
  so M4 opens no CDP TCP listener and publishes no port — the Injector-accessible
  pod-local CDP transport is deferred to M8). The executor implements
  `observe`/`execute` and the nine
  typed browser actions (`navigate`, `click`, `type`, `select_option`, `press_key`,
  `scroll`, `wait_for`, `extract`, `download`). The Coordinator sanitizes raw
  observations and persists them (migration `0004 observations`). `starting →
  running` happens only after the initial authorized observation is durably stored,
  in **one** transaction with its `task_state_changed` audit event. `GET
  /v1/tasks/{id}` exposes observations and a screenshot route serves size-capped
  artifacts. M4 also implements the two items deferred from M3: **runner egress
  isolation** (public web allowed; host/loopback/private/link-local/CGNAT blocked)
  and **host-pressure admission** (`[host_pressure]` thresholds gate new spawns
  without killing running runners). Runners no longer use `--network=none` once the
  browser network is active.
- **M4 explicitly excludes** (these stay absent): model calls / LiteLLM, planner,
  `next_action` generation, the production Action Gate dispatch loop, approvals, the
  `actions` table, skills, credentials/Broker/Injector, Web UI/Caddy, Telegram,
  handoff, persistent profiles, authentication, and lockdown. A production task
  stops at `running` after its initial observation; no planner runs. In production
  M4 the executor's `execute` is driven for exactly **one** Coordinator-directed
  initial navigate (to capture that observation); the rest of the nine-action set
  is exercised only by integration tests until M5. M4 does not implement the M5
  wall-clock Budget Governor loop or M9 lockdown.
- **M5 — Model Gateway & Planner Loop**: **engineering COMPLETE**; **real-host
  operational acceptance PASSED** on Debian 12 at accepted source
  `f0f7bb924235024db641b1d1e54390824c50c2b3`. The canonical release-notes→summary
  task completed with a verifier-accepted result through the real planner → Action
  Gate → Chromium executor → Completion Verifier, a real model provider, correct
  model accounting/budgets, ownership-verified runner cleanup, genuine SIGKILL A6
  no-replay recovery, and a verified audit chain. **M5 is CLOSED and published**
  (operator-authorized, 2026-10-10): accepted engineering source
  `f0f7bb924235024db641b1d1e54390824c50c2b3`, published to `origin/main` by
  fast-forward (release candidate `c5cc3f6`, then this closure commit). M5 delivered:
  durable `model_calls` reservation/settlement + integer micro-USD accounting;
  Model Gateway (LiteLLM) with in-route fallback; Context Builder + `next_action`
  union; Action Gate steps 1–3/5 (schema/state/target-authority/budget, with
  `approval_unavailable`/`credentials_unavailable` fail-closed); one-in-flight-action
  planning loop with write-ahead dispatch and `outcome_unknown` recovery;
  Completion Verifier; migration `0005`. A5 functional screenshot disclosure remains
  deferred (`A5-IMG-001`), not an M5 blocker.
- **M6 — Approvals & Discovered Targets**: **CLOSED and published**
  (A4 acknowledged 2026-10-11). Durable operator approvals; the A4 approval
  policy as Gate step 6 (download, `type` submit on a non-operator target,
  interaction with an operator_approved_discovered target, configured
  `always_require`); `running ⇄ awaiting_approval`; approve dispatches the gated
  action exactly once; deny feeds back to the planner; expiry → `failed
  approval_expired`; `request_target` → operator-approved discovered authorization
  (exact scope); approval API (`/v1/approvals`, approve/deny) + CLI + `/v1/status`
  pending count; migration `0006`. A later targeted correction (2026-10-11) hardened
  two approval-decision paths: the approval deadline is now enforced atomically at
  decision time (`approve()` expires a past-deadline approval with the same
  `approval_expired` semantics instead of granting it, independent of the periodic
  sweep), and action approval re-derives target authority/freshness inside the approve
  transaction before the write-ahead dispatch (a target revoked — or observation
  superseded — while the approval was pending now yields a Gate rejection fed back to
  the planner, never a stale dispatch; no second approval is created). Full suite 562
  passed/1 skipped; ruff + mypy clean.
  **Real-host operational acceptance PASSED** on Debian 12 (staging VM
  <staging-host>) at deployed source `02be6c1`, 2026-10-11. After the operator
  provisioned a valid Anthropic credential via the A1 systemd `LoadCredentialEncrypted`
  mechanism, the canonical two-CLI-approval discovered-download task
  (`01M4MFKM0WTT1TTENRC1G87PDZ`) ran end-to-end through the real planner → Model
  Gateway → Action Gate → approval subsystem → Chromium executor → Completion
  Verifier: `request_target` → operator CLI target approval → `operator_approved_discovered`
  authorization at exact scope (`https://mirrors.kernel.org` `/gnu/hello/`,
  approval-linked) → `navigate` → `download` gated `download_requires_approval` →
  operator CLI download approval (revalidated inside the hardened approve txn) →
  real ~1 MB download dispatched exactly once → Completion Verifier accepted (after
  first rejecting an under-grounded finish) → task `completed`. Runner released
  (`task_finished`), audit hash-chain verified (`ok=True`), approvals pending 0,
  campaign model spend ≈ $0.60 of the $10 budget. (A longer diagnosis step first
  established that GitHub release pages and ftp.gnu.org were unsuitable test vehicles
  — element-window and mirror-redirect environment limits, not M6 defects — before
  the kernel.org mirror vehicle; no code or frozen-contract change was made during
  acceptance.) **M6 is CLOSED and published** under operator authorization on
  2026-10-11: the accepted M6 history was published to `origin/main` by fast-forward
  (accepted engineering source `02be6c1`; published M6 acceptance revision `f524288`,
  final GitHub publication independently verified), followed by this documentation-only
  closure commit. M7 **NOT authorized**.
- **M7 — Skills**: **CLOSED and published** (operator-authorized
  2026-10-11). Migration `0007` adds immutable, hash-identified `skill_versions`
  (sha256 of the canonical manifest JSON), the `skills` row with a mutable
  `active_version_id` pointer, and the `tasks.skill_version_id` /
  `target_authorizations.skill_version_id` pins. A YAML manifest is validated →
  canonicalized → hashed; the stage → diff → confirm → activate flow (API + CLI,
  `/v1/skills*`, `taskbwoy skill …`) installs insert-only versions and moves the
  active pointer. At intake a selected skill's active version is pinned atomically and
  materializes `skill_preauthorized` targets (ordinal order operator_provided →
  skill_preauthorized → system_configured, each carrying its version id for
  provenance), presets budget within `[budget.ceilings]`, and selects per-purpose
  routes (config-defined routes only). Execution applies the pinned version's additive
  approval raises through the existing deterministic Gate (skills only ADD rules), its
  route selection, and its result-field requirements (enforced in the verifier's
  deterministic step before any model call). A later activation never changes an
  existing task's pinned version. Example skill `skills_examples/web_summarize/`.
  New dependency `pyyaml==6.0.3` (manifest parsing; already resolved in the lock).
  Full suite 594 passed/1 skipped; ruff + mypy `--strict` clean; coverage 92%.
  **Real-host operational acceptance PASSED** on Debian 12 (VM <staging-host>) at
  deployed source `4926a19`, 2026-10-11: migration 0007 applied v6→v7 (auto pre-0007
  backup), coordinator healthy at schema 7, model gateway/audit/runners healthy. The
  example skill `web_summarize` was staged, its diff inspected (only `example.com`
  preauthorized — no unexpected authority expansion), confirmed, and activated via the
  CLI; task `01M4MJYR8P1WE8FP42JT4Y257G` then **completed** using the skill's
  `skill_preauthorized` target (provenance-linked to the pinned version), with the
  planner/verifier using the skill-selected routes (`default`/`verify`), the required
  `summary` field enforced, a verifier-accepted grounded result, exactly-once
  settlement, runner released (`task_finished`), and a verified audit chain
  (`verify_chain ok`). Session model spend ≈ $0.007 of the $10 budget. A later
  targeted correction (`519278d`) resolved two independent-review findings: the Model
  Gateway no longer silently substitutes the default route for an absent skill-selected
  route (it fails closed via `model_unavailable`, no cross-route fallback), and skill
  staging is durable on disk at `<root>/skills/staging/<token>/` (survives a restart
  between stage and confirm) — verified on the real host by a stage → restart → confirm
  smoke test (identity preserved, token consumed). Full suite 599 passed/1 skipped;
  ruff + mypy `--strict` clean; coverage 92%. **M7 is CLOSED and published** under
  operator authorization on 2026-10-11: accepted implementation source `4926a19` +
  correction `519278d`, published to `origin/main` by fast-forward through the
  acceptance record `663a1f2`, followed by this documentation-only closure commit;
  the published HEAD was independently verified. M8 **NOT authorized**.
- **M8 — Credentials**: **CLOSED and published** (operator-authorized, formal
  closure 2026-10-11). **D5 = libsodium secretbox file** (PyNaCl); recorded DECIDED in
  `docs/01`/`docs/02`. Migration `0008` delivered (`credential_refs`,
  `credential_grants`, `actions.credential_ref_id`). The dedicated `taskbwoy-broker`
  process holds browser-credential values at rest in the D5 encrypted store and serves
  a control socket (Coordinator: store/delete/issue_grant/revoke_grants/health) and a
  separate redemption socket (Injector: redeem); TOTP is computed inside the Broker.
  The per-runner **Injector** container redeems a one-use grant and fills the element
  over the pod-local CDP port, then discards the value. Satisfied contracts: one-use
  grants bound to credential+task+runner_session+origin+expiry; credential-origin
  binding (Gate step 4); A4 first-use approval composed with the M7 additive raises;
  credential-ingress route + CLI (metadata-only listing); Broker health on
  `/v1/health`; Coordinator-restart recovery that **contacts the Broker** to revoke
  open grants and settles only confirmed sessions (fail-closed otherwise). Accepted
  implementation history (nine commits): `28b668d` Broker/0008/D5 → `213c4a9`
  coordinator cred mgmt/ingress/Gate step 4 → `bcc2679` injector/pod-CDP/grant flow →
  `f640dc2` planner credential context → `6db7041` approval revalidation → `fe6e2df`
  observation-value suppression (credential opacity) → `4c180a9` executor-isolation +
  randomized-leakage regressions → `cf717d1` OS-enforced Broker/Injector redemption
  isolation + Broker-contacting recovery + approval composition → `271c91f` frozen
  test-contract completion (local-site login E2E, injector wrong-origin refusal,
  model-payload/logs leakage sinks, Broker-outage continuity) + Broker install docs.
  **Exact accepted engineering source** = `271c91fe47db5a8fbd3f280e5f366010793fb9e4`.
  Verified: **credential opacity** (no value in the Coordinator DB, logs, audit, model
  payloads, or executor frames — randomized scan); **OS-enforced Broker/Injector
  isolation** on the real host (Coordinator denied at the redeem socket, injector
  redeems, executor has no path); approval and recovery contracts; the **local
  real-Chromium login E2E passed**; the **canonical real-host login acceptance
  passed** (task completed using a stored credential; value only in the Broker store).
  Gates: **654 passed / 0 skipped** (real-Chromium tests executed), ruff + mypy
  `--strict` clean, coverage 89%. **Published to `origin/main` by fast-forward
  (`2592cdd..271c91f`, nine commits) and formally CLOSED** under operator
  authorization on 2026-10-11, followed by this documentation-only closure commit; the
  published HEAD was independently verified. M9 **NOT authorized**.
- **M9 — Operator Web UI & Ingress**: **CLOSED and published** (operator-authorized,
  formal closure 2026-10-12). Engineering complete; independent supervisory review
  returned a PASS; real-host staging acceptance passed and deployed-source
  consistency was verified. **D4 DECIDED
  (operator, at M9): React + TypeScript + Vite + Tailwind** as a pure static SPA
  (Node is build-only; the production host runs no Node), recorded DECIDED in the
  `docs/02 § Decision Register`. Delivered: migration `0009` (schema v9) adding `operators`,
  `system_state`, `ui_sessions`, and `tasks.operator_id` — added NULL-defaulting so
  a schema-v8 upgrade keeps the foreign key under `foreign_keys=ON`, with the frozen
  "backfill to 1" completed by **host-local `taskbwoy operator init`** (argon2id
  token; no usable default token; no login-capable uninitialized operator);
  **unconditional authentication** (argon2id API tokens + opaque hashed UI sessions
  with 30-day sliding expiry + CSRF = `HMAC(ui_session_key, session_id)`), enforced
  by a single pure-ASGI middleware so every `/v1` route but `GET /v1/health` and the
  login POST is protected by default (this closed the formerly unauthenticated
  screenshot and `/v1/status` routes); **operational lockdown** (durable
  `system_state` flag, `/v1/system/lockdown`+`/unlock`, `taskbwoy lockdown/unlock`,
  `lockdown_entered`/`lockdown_exited` audit, intake refusal + dispatcher admission
  gating with queued tasks held, `stop_all("lockdown")` reuse, token-re-entry
  unlock); backend UI support (Task-Detail `model_calls`/`completion`/`result`
  projections, lockdown + read-only Integrations on `/v1/status`, audit NDJSON
  export, authenticated SSE `GET /v1/events` keyed by the monotonic `audit_events.id`
  cursor); the `ui/` **static SPA** (ten operational screens + Login) served by the
  Coordinator via `[ui].static_dir`; and the frozen **Caddy** ingress
  (`deploy/Caddyfile`: tls internal / custom-cert option / CIDR 403 / reverse-proxy
  to the loopback Coordinator). New dependency `argon2-cffi==23.1.0` (pinned).
  Two **M9-FINAL corrections** then landed as local commits: the approval Playwright
  e2e now **PASSES by actual execution** on an isolated deterministic instance
  (`92571c3`), and the host `taskbwoy` CLI authenticates as the service user from a
  default `0600` token file (`9c20269`). A **final contract reconciliation** (this
  change) brought the UI product surfaces into agreement with `docs/05`: the
  **Approvals** screen shows full decision context (task identity, the proposed
  action's parameters or the exact requested target origin/prefix, Gate reason,
  expiry, current page + latest screenshot) and an **Abort task** control, reusing the
  existing task-detail/screenshot/abort APIs (no second approval subsystem); Web UI
  submissions use `source_channel = 'web'`; the **Task Board** gained the documented
  state/channel/skill/date filters (channel + skill applied server-side via a small
  `GET /v1/tasks` extension), the running-task current page origin + browser owner
  (automation this milestone; operator handoff is M11), and queued waiting reasons
  derived from `/v1/status`; **Task Detail** presents the loop in execution-cycle
  order (observation → proposed action parameters → Gate decision/reason → any
  approval → outcome) rather than all observations before all actions.
  Gates (final): Python **693 passed / 0 skipped**, coverage 88%, ruff + mypy
  `--strict` clean; UI **27/27 vitest** and a clean strict `vite build`; **Playwright
  e2e — 6 executed, 0 skipped**: five workflows verified against the **live TLS**
  staging host (submit, revoke target, lockdown/unlock, add credential, install
  skill) and one (**approve**) verified against an **isolated deterministic backend**
  (seeded through the production Gate path; no model, no runner); during final
  reconciliation the **submit-task** workflow was also rerun against the deterministic
  instance to confirm `source_channel = 'web'` end-to-end. **Real-host acceptance
  PASSED** on Debian 12 (VM <staging-host>): migration `0009` applied v8→v9 (existing
  tasks backfilled to operator 1, 0 FK violations), auth enforced over HTTPS through
  Caddy (internal CA), the SPA served, the **CIDR-403 gate verified** (non-internal
  source → 403, internal → 200), and the Broker (M8) preserved; the reconciliation's
  changed surfaces were re-deployed to staging and the **deployed source verified
  byte-for-byte equal to the accepted commit** (all `app/*.py`, migration `0009`,
  `/etc/caddy/Caddyfile`, and the `ui/dist` bundle sha256-match). **Exact accepted
  engineering source = `f0737eb26601e96c49093e4ec00caeb46337f7c8`** — the chain
  `74cc1f4` (backend/migration/auth/lockdown) → `4cfc58f` (Web UI) → `a910bd4`
  (Caddy + ops docs) → `eb47026` (live-TLS E2E) → `9839750` (status) → `92571c3`
  (approve-e2e correction) → `9c20269` (CLI token-file correction) → `f0737eb`
  (final docs/05 product-surface reconciliation). **Published to `origin/main` by
  fast-forward (`04400ed..f0737eb`, eight commits) and formally CLOSED** under
  operator authorization on 2026-10-12, followed by this documentation-only closure
  commit; the published HEAD was independently verified. M10 **NOT authorized**.
- **M10 — Telegram & Webhook**: **CLOSED and published** (operator-authorized,
  2026-10-12): staging-DEPLOYED to `<staging-host>` (schema 10), operational acceptance
  PASSED, and the accepted history published to `origin/main` by fast-forward.
  Implemented on top of `ef8da54`. **D1 DECIDED (operator, at M10): Web UI + Telegram** (recorded in
  `docs/02 § Decision Register`), so Telegram carries inline Approve/Deny buttons; this
  does not amend the M6 approval authority/expiry/exact-scope/exactly-once rules.
  Migration `0010` (schema v10) adds `webhook_nonces`; M10 adds no column to
  `operators` (`telegram_user_id` is from 0009) or `approvals` (`decided_via='telegram'`
  is from 0006). An aiogram long-poll worker runs inside the Coordinator (startup step
  9; stopped first on shutdown; a worker failure is `degraded`, never fatal) with
  `/task` (Intake, `submission_key = update_id`, URLs → `operator_provided` targets,
  reply + Web UI link), `/status`, `/abort`, `/lockdown` (confirm button, reusing the
  M9 `engage_lockdown`; unlock never over Telegram), `/approvals`, the
  completed/failed/awaiting-approval notifications (derived from the audit cursor,
  starting at head so a restart never re-notifies), and inline Approve/Deny callbacks
  through the existing M6 service (`decided_via='telegram'`, nonce-bound, single-use via
  the approval's own pending→decided compare-and-set — no action dispatched twice). Only
  the enrolled `operators.telegram_user_id` is honored; every other sender is ignored
  without a response. Host-local enrollment: `taskbwoy telegram enroll <id>` (direct DB,
  like `operator init`). The signed webhook `POST /v1/webhook/shortcut` verifies
  HMAC-SHA256 over the raw body + a ±60 s window + a durable nonce accepted ATOMICALLY
  with the task, and is the one `/v1` route the M9 auth middleware exempts from the
  operator token / UI session (it self-authenticates by HMAC; no other route is
  weakened). Config gains optional `[telegram]`/`[webhook]`; the
  `telegram_bot_token`/`webhook_hmac_key` system secrets load via systemd credentials
  (A1; exit 78 if an enabled feature's secret is missing). New dependency
  **`aiogram==3.31.0`** (+ transitive `aiofiles`, `magic-filter`); because aiogram 3.x
  caps pydantic `< 2.14`, **`pydantic` is pinned `2.13.5`** (still Pydantic v2) — the
  minimal, validated consequence of the mandated SDK (full suite green on 2.13.5). aiogram
  is reached only through a lazily-imported transport (`app/telegram_transport.py`); a
  fake transport covers the tests. A final targeted correction then hardened three
  items: webhook request-size enforcement DURING stream consumption (independent of
  `Content-Length`, before HMAC, so an oversized body can't force unbounded buffering);
  Telegram private-chat isolation (a command/callback in a group — even from the enrolled
  operator — is ignored with no reply, so nothing leaks into a shared chat); and a
  REQUIRED absolute Web UI `web_base_url` whenever Telegram is enabled, so `/task` replies
  and the link beside approval context are always clickable (docs/05 §15). Gates after
  the correction (verified by actual test output): Python **758 passed / 0 skipped**,
  coverage 87%, ruff + mypy `--strict` clean. **Staging deployment + operational
  acceptance PASSED on `<staging-host>` (Debian 12) on 2026-10-12**
  (operator-authorized, over the existing dev-box→staging SSH): deployed source
  `25e9d33`; migration `0010` applied 9→10 (pre-migration + full M9 backups taken); all
  subsystems healthy; M9 data/operator preserved. Telegram — the enrolled operator's
  `/task`s completed with results delivered over Telegram, and a genuine `download`
  approval was decided via the inline Telegram button (`decided_via=telegram`,
  dispatched exactly once); the Web UI stayed served via Caddy. Signed webhook — a real
  HMAC-signed Shortcut-format request through the live Caddy HTTPS ingress created one
  `source_channel=webhook` task (replay→409, bad-sig→401, other `/v1`→401). Per operator
  direction the **physical iOS Shortcut test was deferred** and substituted by that
  signed LAN HTTP submission. Narrow deviations: `web_base_url` = `https://<staging-host>`
  (matches the host Caddy `TASKBWOY_SITE`); a staging `webhook_hmac_key` was provisioned;
  the invalid Anthropic model key was re-provisioned by the operator (exposed in chat →
  rotate). **Published to `origin/main` by fast-forward (`ef8da54..4c5b0e1`,
  independently verified) and formally CLOSED 2026-10-12, followed by this
  documentation-only closure commit; accepted engineering source `25e9d33` (RC
  `33f4db4`), staging acceptance record `82ccbf6`, published accepted-history HEAD
  `4c5b0e1`. Final gates: Python 758 passed / 0 skipped, coverage 87%, ruff + mypy
  `--strict` clean. The operator-approved physical-iOS substitution stands — the signed
  webhook was exercised via a signed LAN HTTP request through Caddy HTTPS, not an iOS
  device. M1–M9 remain CLOSED and published. M11 NOT authorized. ADR 0002 /
  `MODEL-AUTH-001` (OAuth model auth) remains deferred — not an M11/M12 requirement.**
- **M11 and later are NOT AUTHORIZED.** Do not begin them until the operator
  authorizes each.
- **Publication**: M1–M10 are CLOSED and published (M9 published to `origin/main`
  by fast-forward on 2026-10-12 — accepted engineering source
  `f0737eb26601e96c49093e4ec00caeb46337f7c8`, eight commits `04400ed..f0737eb`, this
  documentation-only closure commit on top — independently verified; M8 was published
  2026-10-11, accepted source `271c91f`). **M10 is CLOSED and published 2026-10-12** —
  the accepted history fast-forwarded to `origin/main` (`ef8da54..4c5b0e1`, four commits)
  with this documentation-only closure commit on top; independently verified. Future
  milestone commits are not pushed
  until a separate explicit operator publication authorization; closing or completing
  a milestone does not authorize a push (`GIT_WORKFLOW.md`). The exact published
  `origin/main` commit is determined from Git / `GIT_WORKFLOW.md`, not duplicated here.
- **Pending operator decisions**: D2, D3 and A2 in
  `docs/02 § Decision Register` (D1 decided at M10, D4 at M9, D5 at M8; A1, A3, A4, A5,
  A6 acknowledged); none block M10. Before
  starting a milestone, check whether any decision it lists under **Requires** is
  still open; if so, stop and ask.

Update this section when a milestone completes or a decision is made.

---

## Repository Conventions

- **Paths appear with their milestone.** Create only the files and directories the current milestone needs. No empty packages, placeholder modules, or scaffolding for later milestones. Each milestone in `docs/06` names its paths.
- Python 3.12. The enforced quality gates are `ruff check` (lint), `mypy --strict`
  (over `app/` and `wire/`), and `pytest` with coverage ≥ 85%. `ruff` is also the
  formatter, but `ruff format --check` is **not** an enforced passing gate: the
  repository is hand-formatted in places, so preserve the existing formatting and do
  not run a mass reformat unless a separately authorized formatting migration is
  performed.
- All public functions and module APIs are typed. Use `X | None`, never implicit Optional.
- Data crossing a module boundary is a Pydantic model or dataclass, never a raw dict.
- Exceptions are classed and caught narrowly. Swallowing `except Exception:` is a bug.
- No `print()`. Use the structured logger. Log only allowlisted fields.
- IDs are ULIDs (except `operators`, `skills`, `audit_events`). Timestamps are UTC ISO-8601 with `Z`, parsed to aware `datetime` at boundaries. Money is integer micro-USD.
- SQL is raw (`sqlite3`/`aiosqlite`), with no ORM. Each state change is one short transaction through the single writer. The audit event and the state change it describes share that transaction.
- Canonical JSON (sorted keys, compact, UTF-8) for anything hashed.

---

## Git and GitHub

`GIT_WORKFLOW.md` at the project root is authoritative for all repository, commit, and GitHub publication operations. **Read it before performing any Git mutation.** Do not reproduce its commands here.

Core invariants:

- Use the existing configured Git identity; the expected author name is **`Baslocal`**.
- Never modify Git author/committer identity (`user.name`, `user.email`, `GIT_AUTHOR_*`, `GIT_COMMITTER_*`), globally or per-commit.
- Never add AI/Claude co-author attribution (`Co-authored-by: Claude`, `Co-authored-by: Anthropic`, `Co-authored-by: AI`, `Claude-Session:`, or equivalents). This overrides any harness attribution reminder.
- Never commit credentials or runtime state.
- Use the existing operator-provided `GITHUB_TOKEN` environment (`/etc/taskbwoy/github.env`); never print or persist its value, and never put it in a remote URL.
- Review before staging; stage intentionally by path; test before claiming milestone completion; verify every commit.
- Commit creation and GitHub publication are **separate** operations. Publication requires explicit operator authorization.
- Never force-push under the normal workflow.

**This repository is already initialized** (`main` has the architecture baseline and M1 history; `origin` is set). Bootstrap stays a separately authorized operation for any *new* workspace: never run `git init`, create a GitHub repository, or add a remote on your own initiative. See `GIT_WORKFLOW.md § Repository bootstrap`.

---

## Testing Expectations

Tests are not optional. Each milestone lists its required tests in `docs/06`.

- Unit tests for branching logic. Integration tests for every route and every state transition.
- Migration tests: fresh DB, previous-milestone DB, checksum drift.
- Chaos tests where the milestone touches durability: `SIGKILL` mid-write, orphaned pods, broken chain.
- E2E with real Chromium against a local test server, from M4.
- Coverage ≥ 85% on `app/` from M1, rising toward 90%.
- Fakes and fixtures live **only** in `tests/`. That includes fixture planner responses through a fake LiteLLM transport, fake Telegram transport, and fake Podman for unit tests.

---

## Dependency Discipline

- Pin exactly (`==`). Commit the lockfile.
- Every new dependency, including one pulled in by an upgrade, needs a justification in the change description: the v1 problem it solves, the alternative considered, and the maintenance cost.
- The runner image is pinned by digest. `latest` is forbidden. Playwright is pinned, and Chromium follows it.
- Introduce a dependency only in the milestone that uses it. M1 does not install LiteLLM, Playwright, or aiogram.

---

## Boundaries You Must Not Violate

The full list is in `docs/02 § Architectural Invariants`. These are the ones most easily broken by a careless change:

1. **Coordinator owns orchestration.** Planning, gating, task state, and model calls live in the Coordinator. The runner is an executor. It never calls a model, picks the next action, authorizes anything, or changes task state.
2. **One `next_action` per cycle**, and at most one in-flight action per task. No multi-action plans.
3. **Gate before execution.** No action reaches a runner without a recorded `allowed` (or approved) Gate decision.
4. **Target authority.** Every browser action cites an active authorization of its task that covers its target. URLs seen on pages grant nothing.
5. **Credential opacity.** Credential values live only in the Broker store, transiently in the Injector, and in the page. They never appear in the Coordinator DB, logs, audit, prompts, or executor frames. The credential-ingress route forwards and forgets.
6. **System secrets are not browser credentials.** Keep the two stores and paths separate.
7. **Runner isolation.** No path from a runner to host services or private networks.
8. **Insert-only tables.** No `UPDATE`/`DELETE` on `audit_events` or `skill_versions` (convention-tested).
9. **Explicit state transitions.** Only the transitions in `docs/03`. Illegal transitions raise.
10. **No duplicate execution.** A dispatched action with an unknown outcome becomes `outcome_unknown` and is never retried. Restart handling of in-flight tasks follows A6.
11. **No silent degradation.** Report it on `/v1/health` or refuse to start.
12. **No generalized frameworks** for policy, routing, or resource arbitration. Use the concrete mechanisms in the docs.

A change that would relax any of these is rejected. Relaxation requires amending the architecture document first, with operator approval.

---

## No Fake Production Implementations

- No `TODO` returns, `pass`-bodied production functions, `raise NotImplementedError`, mock modes, or synthetic results in production code.
- No production module whose only purpose is to be replaced later.
- When a later capability is absent, the current code must do something **real and permanent**. Example: before M6 there is no approval mechanism, so the Gate *rejects* actions that need approval with `approval_unavailable`. That rule stays true forever. It does not pretend to approve.
- If a milestone cannot deliver a feature for real, the feature is not in that milestone.

---

## Stop-on-Contradiction Rule

Stop and ask if you find any of these:

- a contradiction between documents,
- a requirement that cannot be satisfied,
- an open decision (D*/A*) blocking the current work,
- a failure that cannot be fixed within the current design.

Write a short note in `docs/ADRs/NNNN-<slug>.md` (create the directory when first needed). Describe the problem in one paragraph, each option in one paragraph, and your recommendation if you have one. Then ask the operator. Do not pick the easier option because it unblocks you.

---

## Session Definition of Done

A session ends only when all of these hold:

1. Code imports cleanly; ruff and mypy `--strict` pass.
2. Tests pass locally.
3. Migrations apply forward on a fresh DB and on the previous milestone's DB.
4. The Coordinator starts, reports `healthy`, accepts `SIGTERM`, and restarts cleanly after `SIGKILL`.
5. Docs touched by the milestone are updated in the same change, including this file's **Current Phase and Milestone**.
6. No TODOs, stubs, or placeholder returns in production code touched this session.
7. The targeted slice of the milestone's acceptance criteria is demonstrably met.
