# TaskBwoy — Architecture Stage Summary

Revision 2 (2026-10-06). This summary is regenerated after the reconciliation pass. It records what is frozen, what is open, what is deferred, the first milestone, and the implementation order.

**Do not begin implementation on the basis of this summary alone. Implementation starts only after explicit operator approval.**

---

## 1. Frozen

### Execution architecture
- The **Coordinator** (host, systemd) is the sole orchestration authority. It owns task state, the planning loop, the Action Gate, target authorizations, budgets, model calls, and runner lifecycle.
- Core loop: **ingress → Coordinator → model proposes one `next_action` → deterministic Action Gate → runner executes typed action → observation → sanitization → next cycle → independent completion verification → result.**
- **Runners are executors only.** A runner is a rootless Podman pod per task. Playwright/Chromium returns results and observations. It makes no model calls, no authorization decisions, no next-step choices, and no state changes.
- **The model has no execution authority.** It returns exactly one structured action per cycle.

### Target authority
- A Coordinator-owned **Target Authorization Registry** with exactly four kinds: `operator_provided`, `skill_preauthorized`, `operator_approved_discovered`, `system_configured`.
- Every browser action references an active authorization (`target_ref`) that covers its target. URLs seen in web content grant nothing; they can only be requested (`request_target`) and approved.

### Credentials and secrets
- A dedicated **Credential Broker** process (separate user and store) holds browser credentials. A per-runner **Injector** redeems a **one-use grant** and fills the page via pod-local CDP. Plaintext never transits the Coordinator's normal paths or the executor.
- A credential-ingress route is the only Coordinator path that ever carries a credential value. It forwards immediately to the Broker.
- **System secrets** (model keys, bot token, HMAC key, session key) are a separate class, delivered to the Coordinator by the host. There is no `secrets.enc` and no secrets in config.

### Other boundaries and mechanisms
- Deterministic model routing via operator-defined **named routes**. Fallback stays within a route and never changes disclosure authority. There are no supervisor overrides.
- **Human handoff** is real takeover of the live browser via a restricted CDP screencast/input relay. Raw CDP is never exposed. There is no VNC/Kasm.
- **TLS**: Caddy with its internal CA by default or a custom certificate. There is no step-ca or other CA daemon.
- Concrete ownership mechanisms only: profile lease, browser-control owner, listener ownership. There is no generalized resource framework.

### Stack
Python 3.12 · FastAPI/uvicorn · asyncio · Pydantic v2 · SQLite WAL (raw SQL, no ORM) · LiteLLM · Playwright/Chromium · rootless Podman · aiogram · Caddy 2.x · TOML config · SHA-256 audit chain · ruff · mypy `--strict` · pytest.

### Data and integrity
- **State is authoritative**. The audit chain records consequential events only. Telemetry is excluded. There is no event sourcing.
- Integer **micro-USD** for money. **Immutable skill versions.** Explicit action ↔ task ↔ model call ↔ authorization relationships. At most one in-flight action per task.
- Unknown-outcome actions are marked `outcome_unknown` and never re-executed. Whether in-flight tasks resume or end on restart is A6.
- The audit hash covers event metadata as well as payload. There is a single global chain ordered by id.

### Engineering discipline
- Production code implements real contracts from first appearance. Fakes live only in `tests/`.
- Processes, tables, routes, config sections, and repository paths appear only in the milestone that needs them.
- Stop-on-contradiction rule. Session Definition of Done.

---

## 2. Open — operator decision required

| # | Decision | Options | Blocks |
|---|---|---|---|
| D1 | Approval surface | Web UI only · Web UI + Telegram | M10 |
| D2 | Scheduled tasks | v1 · post-v1 | Final roadmap shape |
| D3 | Private tunnel | none · WireGuard · Tailscale | Off-LAN testing (M9+) |
| D4 | Web UI framework | SvelteKit · React+Tailwind | M9 |
| D5 | Broker credential-store encryption | age file · libsodium secretbox file · SQLCipher | M8 |

## 3. Open-ACK — recommendation recorded, acknowledgement required

| # | Recommendation | Blocks |
|---|---|---|
| A1 | System secrets via systemd credentials (`LoadCredentialEncrypted=` / `LoadCredential=`) | M5 |
| A2 | Persistent profiles in v1, opt-in; ephemeral default; at-rest protection via host disk encryption | M12 |
| A3 | Audit verification at startup + every 6 h | M2 (acknowledged 2026-10-07) |
| A4 | Approval policy default rule set (`03 § Approval Policy`) | M6 |
| A5 | Screenshots not sent to the planner by default (per-route flag) | M5 |
| A6 | In-flight tasks terminate safely on Coordinator restart (aborted, not resumed); queued persists | M3 (acknowledged 2026-10-07) |

None of these block M1.

---

## 4. Deferred (post-v1)

Postgres · multi-operator/RBAC/OIDC/SSO · native mobile apps · plugin marketplace / signed third-party skills · distributed runners · VNC/noVNC/Kasm handoff · metrics exporters · zero-downtime upgrades · analytics dashboards · generalized resource arbitration · public ingress · non-Chromium browsers · automated audit-chain repair tooling · scheduled tasks (unless D2 = v1).

---

## 5. First Implementation Milestone — M1 Coordinator Foundation

**In scope**: Python project/package setup with pinned lockfile and tooling; TOML + Pydantic config validation (fail-fast, exit 78); SQLite connection lifecycle (WAL pragmas, `quick_check`, single writer, checkpoints); migration runner (checksums, drift is fatal, pre-migration backup); `0001_foundation.sql` (`schema_migrations`, `service_runs`); structured JSON logging with field allowlist; Coordinator lifecycle with systemd notify and watchdog; `/v1/health` and basic `/v1/status`; graceful `SIGTERM`; detecting and recording an unclean stop on restart; systemd unit; test harness.

**Excluded**: models, Playwright, Podman, Telegram, Web UI, Caddy, credentials/secrets, skills, handoff, tasks, audit chain, auth, CLI subcommands, backup/restore UX, `install.sh`, generalized resource ownership, penetration testing.

**Exit**: a boring service that boots correctly, owns its database correctly, reports health, shuts down correctly, and restarts without damaging state. Full criteria are in `docs/06_IMPLEMENTATION_ROADMAP.md § M1`.

---

## 6. Implementation Order

| # | Milestone | Capability |
|---|---|---|
| M1 | Coordinator Foundation | Boots, owns DB, health, clean stop, safe restart. |
| M2 | Task & State Core | Task API/CLI, state machine, budgets, target registry, audit chain. (Auth and lockdown deferred to M9.) |
| M3 | Runner Lifecycle | Real rootless Podman runner pods: UDS, heartbeat/liveness, ownership-verified reaping, orphans, `--network=none`. (Host pressure + egress → M4.) |
| M4 | Browser Executor | Playwright/Chromium executor; real observations; sanitizer. |
| M5 | Model Gateway & Planner Loop | Plan → gate → execute → observe → verify, end to end. |
| M6 | Approvals & Discovered Targets | Approval policy; operator-approved discovered targets. |
| M7 | Skills | Immutable versions; preauthorized targets; routes; approval raises. |
| M8 | Credentials | Broker, Injector, one-use grants. |
| M9 | Operator Web UI & Ingress | Caddy TLS, sessions, UI. |
| M10 | Telegram & Webhook | Intake, notifications, conditional approvals; signed Shortcut webhook. |
| M11 | Human Handoff | Live browser takeover and return. |
| M12 | Persistent Profiles & Operations | Profiles + lease, backup/restore, install, upgrade. |

Ordering is driven by operational dependency: no model-proposed action executes without the target Gate (so it lands in M5), skills feed the credential Gate rules, the UI is built once over the full core API, and handoff needs both the UI and the executor's CDP session.

---

## 7. Acknowledgements Needed Before M1 Begins

1. Accept the reconciled architecture package as the baseline. Frozen items change only by amending the relevant document first.
2. Accept the Session Definition of Done, the stop-on-contradiction rule, and the prohibition on fake production implementations.
3. D1–D5 and A1, A2, A4, A5 are pending; A3 and A6 are acknowledged (2026-10-07). None block M1.

---

## Package Inventory

```
CLAUDE.md
ARCHITECTURE_SUMMARY.md
docs/01_PROJECT_SCOPE.md
docs/02_SYSTEM_ARCHITECTURE.md
docs/03_DATA_AND_CONTRACTS.md
docs/04_RUNTIME_AND_OPERATIONS.md
docs/05_PRODUCT_SURFACES.md
docs/06_IMPLEMENTATION_ROADMAP.md
```

No production code, scaffolding, dependencies, or services exist.

## Stop Point

The next action is operator review and explicit approval (or amendment) of this package. Only then does work move to **M1 — Coordinator Foundation**.
