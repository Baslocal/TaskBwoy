# 01 — Project Scope

> This document controls scope. Downstream documents must not silently expand it.
> If a later document requires a capability not listed here, scope must be amended here first.
>
> Revision 2 (2026-10-06): reconciliation pass. The planner loop now lives in the Coordinator and runners are executors only. Target authority, credential handling, TLS posture and human handoff were corrected. Undecided product choices are now marked OPEN instead of frozen.

---

## Product Purpose

**TaskBwoy** is a self-hosted, single-operator AI browser-agent platform. The operator issues natural-language tasks. TaskBwoy performs them by driving a real Chromium browser through Playwright inside an isolated rootless container.

The **Coordinator** runs the task. Each planning cycle, a model (Claude by default, reached through LiteLLM) proposes exactly one next action. A deterministic **Action Gate** decides whether that action may run. The **runner** executes the action and returns an observation. The Coordinator sanitizes that observation and plans the next step. When the model claims the task is done, an independent completion check runs before the task is marked complete.

TaskBwoy is **not** a general-purpose agent framework, **not** a SaaS, **not** multi-tenant, and **not** publicly reachable. It is a personal operational tool, built with enterprise-grade engineering discipline, deployed on a home-lab Linux server.

---

## Engineering Priorities

In order: **Deliverability → Availability/Stability → State Integrity → Extensibility → Security.**

Security is part of the foundation, but TaskBwoy is not a security research exercise. Do not add architecture only to cover theoretical attack classes. Do not remove an established boundary when doing so would force a later redesign.

---

## Primary Operator

A single human operator owns the host. The operator:

- Submits tasks, approves gated actions, and takes over the browser when needed.
- Owns all credentials, model keys, skills, and target authorizations.
- Receives all task results and audit output.
- Is the only identity with authority to lift lockdown, install skills, or manage secrets.

No multi-user capability exists in v1.

---

## First Complete Use Case

The canonical v1 end-to-end flow:

1. The operator submits a task, for example "Check the latest release notes at https://github.com/owner/repo/releases and summarize breaking changes".
2. **Intake** normalizes the submission into a canonical task record. Each operator-supplied URL becomes an **operator-provided target authorization**.
3. The Coordinator persists the task in state `queued`.
4. The host-pressure governor permits a spawn. The **Runner Manager** launches a rootless Podman runner containing the Playwright/Chromium **executor**.
5. The Coordinator has the executor navigate to the first authorized target and return an **observation**.
6. The Coordinator sanitizes the observation and asks the planner model for **one** `next_action`.
7. The **Action Gate** validates the action deterministically: schema, target authorization, approval policy and budget.
8. Allowed actions are dispatched to the executor. Each result returns as a new observation, and the cycle repeats.
9. When the planner returns `finish`, an independent **completion verification** step accepts or rejects the claimed result.
10. On acceptance the task becomes `completed`, the result is delivered on the originating channel, and the runner is destroyed.

A task that completes this flow without data loss, credential leakage, duplicate execution, or audit-chain break is a successful v1 execution.

---

## v1 Capabilities (In Scope)

- **Task ingestion** via Web UI, HTTP API/CLI, Telegram bot, and HTTP webhook (iOS Shortcuts).
- **Task normalization** by Intake, producing operator-provided target authorizations.
- **Coordinator-owned planning loop**: one structured `next_action` per cycle; the model has no execution authority.
- **Deterministic Action Gate**: typed-action validation, target authorization, approval policy, budget.
- **Target authorization registry** with exactly four authorization kinds: operator-provided, skill-preauthorized, operator-approved discovered, and system-configured.
- **Isolated browser execution** in rootless Podman runners. The runner is an executor only: it runs Playwright/Chromium and returns observations.
- **Observation sanitization** before any web-derived content reaches a model.
- **Independent completion verification** before a task is marked `completed`.
- **Deterministic model routing** through LiteLLM using operator-configured named routes.
- **Per-task budgets**: wall clock, model calls, model cost (integer micro-USD), and action count.
- **Host-pressure governor**: refuses new runner spawns when host CPU, memory, or IO exceed thresholds.
- **Operator approvals** for gated actions and discovered targets. The approval surface is an OPEN decision; see below.
- **Credential Broker**: a dedicated process that stores browser credentials. A per-runner Injector consumes one-use grants to fill credentials into the page. No raw credential reaches a model, log, audit record, the Coordinator's normal paths, or the runner's executor.
- **Human browser handoff**: the operator temporarily takes control of the live browser session, then returns control to automation.
- **Hash-chained append-only audit log** of consequential events, verified at startup.
- **Skills** as immutable, hash-identified skill versions installed only after operator diff review.
- **Optional persistent browser profiles** with an exclusive lease. The default is an ephemeral profile. Whether persistent profiles ship in v1 needs operator acknowledgement (OPEN-ACK).
- **System health and lockdown**, including a single "stop all" control.
- **TLS on LAN** terminated by Caddy, using Caddy's local CA by default or an operator-supplied certificate.
- **Structured JSON operational logging** with secret redaction.
- **Backup and restore** via a documented CLI command.

---

## Non-Goals (Explicitly Out of Scope for v1)

Any proposal to add these during v1 triggers a scope amendment.

- **No multi-tenancy.** Single operator only.
- **No public internet ingress.** LAN, or an optional private tunnel, only.
- **No role-based access control.**
- **No native mobile applications.** iOS Shortcuts via webhook is the mobile surface.
- **No plugin marketplace.** Skills are installed locally with operator diff review.
- **No multi-action planning and no autonomous planning inside the runner.**
- **No generalized policy language.** Approval and target rules are code plus small, typed configuration.
- **No generalized routing DSL** for models.
- **No generalized resource-arbitration framework.** Ownership is handled by concrete mechanisms: the profile lease, browser-control ownership during handoff, and listener ownership.
- **No distributed scheduling, Kubernetes, or multi-node runners.**
- **No event sourcing.** Relational state is authoritative. The audit log supplements it.
- **No Postgres in v1.**
- **No private certificate-authority daemon** (step-ca or similar).
- **No VNC/noVNC/Kasm browser streaming stack.** Handoff uses the existing Chromium/CDP path through a restricted relay.
- **No remote exposure of raw CDP.**
- **No public SaaS mode, billing, or third-party telemetry.**
- **No cross-browser support.** Chromium via Playwright only.

---

## Supported Deployment Model

- **Single Linux host**: Debian 12 or Ubuntu 24.04 LTS.
- **Rootless Podman** 4.x or later as container runtime.
- **systemd** for service management.
- **Caddy 2.x** as reverse proxy and TLS terminator, restricted to internal CIDRs. Certificates come from Caddy's internal CA (`tls internal`) by default, or from an operator-supplied certificate.
- **Private tunnel (optional)** for off-LAN access. The choice is OPEN: none, WireGuard, or Tailscale. There is no port forwarding and no public DNS.
- **SQLite WAL** as the primary data store on local disk.
- **Network isolation**: the Coordinator binds `127.0.0.1`, and Caddy fronts it. Runners reach the public web only, never host-local services or private networks.

---

## Core Technology Stack

| Layer | Choice | Status |
|---|---|---|
| Language runtime | Python 3.12 | **Frozen** |
| HTTP framework | FastAPI on uvicorn | **Frozen** |
| Concurrency model | asyncio, single Coordinator process | **Frozen** |
| Browser automation | Playwright (Chromium) | **Frozen** |
| Container runtime | Rootless Podman | **Frozen** |
| Datastore | SQLite WAL, no ORM | **Frozen** (Postgres deferred) |
| Model gateway | LiteLLM | **Frozen** |
| Telegram SDK | aiogram | **Frozen** (Telegram as intake + notifications) |
| Reverse proxy / TLS | Caddy 2.x, internal CA or custom cert | **Frozen** |
| Non-secret config format | TOML | **Frozen** |
| Audit chain hash | SHA-256 | **Frozen** |
| Private tunnel | none / WireGuard / Tailscale | **OPEN** |
| Web UI framework | SvelteKit / React+Tailwind | **OPEN** |
| Broker credential store encryption | age file / libsodium secretbox file / SQLCipher | **DECIDED (2026-10-11): libsodium secretbox file** (D5; M8) |
| System secret delivery to the Coordinator | systemd credentials (recommended) | **OPEN-ACK** |
| Approval surface | Web UI only / Web UI + Telegram | **OPEN** |
| Scheduled tasks | v1 or post-v1 | **OPEN** |
| In-flight tasks on Coordinator restart | terminate safely (A6 default) | **ACK 2026-10-07** |

OPEN items are decided by the operator. OPEN-ACK items have a recorded recommendation that needs operator acknowledgement. `02_SYSTEM_ARCHITECTURE.md § Decision Register` names the milestone each one blocks.

---

## Definition of v1 Success

TaskBwoy v1 is complete when **all** of the following are demonstrably true on a clean deployment:

1. An operator can submit a task via Web UI, API/CLI, Telegram, and iOS Shortcut webhook, and each produces an identically shaped canonical task record.
2. A submitted task runs to completion through the Coordinator-owned plan → gate → execute → observe loop, inside a rootless Podman runner driving Playwright/Chromium.
3. A completed task passed completion verification. Its result is delivered on the originating channel.
4. No browser action executed without referencing an active target authorization that covers its target.
5. Every consequential event is recorded in the hash-chained audit log, and `verify` on that chain passes.
6. No credential value appears in any log, prompt, model payload, audit record, Coordinator database row, or executor message.
7. A gated action pauses the task, is surfaced on the selected approval surface, and resumes only on an explicit operator decision.
8. The operator can take control of a live task's browser, act in it, and return control. The planner then resumes from a fresh observation.
9. The system survives `SIGTERM` cleanly. In-flight tasks end safely (A6 default: `aborted` with reason `shutdown`), on-disk state is consistent, and restart needs no manual repair.
10. The system survives `SIGKILL` of the Coordinator without SQLite corruption or audit-chain break. On restart, in-flight tasks end safely (A6 default: `aborted` with reason `unexpected_shutdown`). No action with an unknown outcome is re-executed.
11. Host-pressure thresholds refuse new runner spawns, and the refusal is visible in `/v1/health`.
12. A full backup → wipe → restore cycle reproduces system state.
13. A skill version, once installed, is immutable. Changing a skill means installing a new version after diff review.
14. The system is reachable only from internal CIDRs or the optional private tunnel.

---

## Intentionally Deferred (Post-v1)

- Postgres migration path.
- Multi-operator identities, roles, permissions, OIDC/SSO.
- Native iOS / Android applications.
- Plugin marketplace or signed third-party skill distribution.
- Distributed runners across multiple hosts.
- VNC/noVNC/Kasm streaming handoff.
- Advanced analytics, trend dashboards, cost forecasting.
- Zero-downtime upgrades.
- Dedicated metrics exporters (Prometheus, OpenTelemetry).
- A generalized resource-arbitration framework, to be extracted only if a fourth concrete use case appears.
- Scheduled and recurring tasks, unless the operator moves them into v1 (OPEN).

---

## Scope Change Procedure

Any proposed addition to v1 scope must:

1. Be written as an amendment to this document.
2. Identify the concrete v1 problem it solves.
3. Identify the realistic failure it prevents.
4. Estimate the implementation and operational complexity it adds.
5. Be reviewed and explicitly accepted before any code is written.

If the first two answers are weak and the third is substantial, the amendment is rejected and the item becomes a post-v1 candidate.
