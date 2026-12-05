# 05 — Product Surfaces

> This document defines every surface the operator interacts with: its purpose, the backend capability it controls, and what is out of scope.
> No surface may exist without a backend capability defined in `02_SYSTEM_ARCHITECTURE.md` or `03_DATA_AND_CONTRACTS.md`.
>
> Revision 2 (2026-10-06): reconciliation pass. Approvals over Telegram now depend on decision D1. Handoff is now real browser takeover. Integrations no longer write config or secrets from the UI.

The product footprint is small. The Web UI is the primary administrative surface. API/CLI, Telegram, and the iOS Shortcut webhook are additional channels for submission and status.

---

## Surface Inventory

| Surface | Channel | Purpose | Backend capability | Milestone |
|---|---|---|---|---|
| CLI | Shell on host | Task submit/list/abort, target revoke, audit verify (M2); operator init, approvals, credentials, skills, lockdown, backup/restore added by their milestones | `/v1/*` + local admin commands | M2 onward |
| Login | Web UI | Authenticate a browser session | `/v1/session` | M9 |
| Task Board | Web UI | Overview of tasks | `GET /v1/tasks` | M9 |
| Task Detail | Web UI | One task, its loop, authorizations, observations | `GET /v1/tasks/{id}` | M9 |
| Approvals | Web UI (+ Telegram if D1 = Web UI + Telegram) | Decide gated actions and target requests | `/v1/approvals/*` | M6 API/CLI; M9 UI; M10 Telegram (conditional) |
| Human Handoff | Web UI | Take and return control of the live browser | `/v1/tasks/{id}/handoff*` | M11 |
| Integrations | Web UI | Read-only status of Telegram, webhook, model routes | `/v1/status` | M9 |
| Credentials | Web UI + CLI | Add/delete credentials; view metadata | `/v1/credentials` (credential-ingress route) | M8 CLI; M9 UI |
| Profiles | Web UI + CLI | Manage persistent browser profiles | `/v1/profiles` | M12 (if A2 acknowledged) |
| Skills | Web UI + CLI | Stage, diff, install, activate skill versions | `/v1/skills*` | M7 CLI; M9 UI |
| Schedules | — | OPEN (D2) | — | only if D2 = v1 |
| System Health | Web UI | Is TaskBwoy OK right now? | `/v1/health`, `/v1/status` | M9 |
| Audit | Web UI + CLI | Browse and verify the audit chain | `/v1/audit/*` | M2 CLI; M9 UI |
| Lockdown | Web UI + CLI + Telegram (entry only) | Emergency stop | `/v1/system/lockdown`, `/v1/system/unlock` | M9 API/CLI/UI; M10 Telegram |
| Telegram | Telegram | Submit, status, abort, lockdown, notifications, approvals (conditional) | aiogram worker | M10 |
| Webhook / iOS Shortcut | Shortcut app | Programmatic submission | `POST /v1/webhook/shortcut` | M10 |

---

## 1. CLI

**Channel**: `taskbwoy` command on the host, running as the `taskbwoy` user. It talks to the Coordinator's loopback API with the operator token from a `0600` file.

Subcommands appear with their milestone. **No subcommand ships before the capability it drives exists.**

| Subcommand | Milestone |
|---|---|
| `taskbwoy operator init` (creates the single operator and prints the API token once) | M9 |
| `taskbwoy task submit/list/show/abort`, `taskbwoy target revoke` | M2 |
| `taskbwoy lockdown` / `unlock` | M9 |
| `taskbwoy audit verify` | M2 |
| `taskbwoy orphan-cleanup` | M3 |
| `taskbwoy approval list/approve/deny` | M6 |
| `taskbwoy skill stage/confirm/activate/list` | M7 |
| `taskbwoy credential add/delete/list` (value read from a no-echo prompt) | M8 |
| `taskbwoy profile create/delete/list`, `backup`, `restore`, `upgrade` | M12 |

---

## 2. Login (M9)

- The operator enters the API token once. The Coordinator verifies it (argon2id), creates a `ui_sessions` row, and sets an `HttpOnly; Secure; SameSite=Strict` cookie holding a random session token (stored hashed).
- Default lifetime is 30 days with sliding renewal. Logout revokes the session.
- State-changing requests from the UI need the session cookie and a CSRF header.
- **Out of scope**: passkeys, OIDC, MFA.

---

## 3. Task Board (M9)

- Banners: lockdown (if active) and pending approvals (if any).
- Running tasks: state, elapsed time, cost so far, current page origin, and whether automation or the operator owns the browser.
- Queued tasks, with the reason they are waiting (lockdown, host pressure, or profile lease).
- Recent terminal tasks.
- Filters: state, channel, skill, date.
- Live updates via server-sent events.

---

## 4. Task Detail (M9)

- **Header**: title, state, `state_reason`, channel, timestamps, and an **Abort** button.
- **Target authorizations**: each with kind, origin, prefix, label, and provenance, plus a **Revoke** button.
- **Budget**: limits and usage (cost shown in USD and derived from micro-USD).
- **Loop timeline**: for each cycle, the observation (URL, title, authorized or not, screenshot thumbnail), the proposed `next_action`, the Gate decision and reason, any approval, and the outcome.
- **Model calls**: purpose, route, provider, model, tokens, cost, latency, outcome.
- **Completion checks**: verdict and reason.
- **Result**: the verified result.
- **Take over** button (M11) on `running`/`awaiting_approval` tasks.

---

## 5. Approvals

Decision **D1** is **DECIDED (operator, at M10): Web UI + Telegram** — approvals are decided from both the Web UI (M9) and Telegram inline buttons (M10). In every case, approvals are also available via API/CLI from M6.

**Web UI (M9)**

- A panel lists pending approvals with task context, the proposed action or requested target, the Gate's reason, the current page and screenshot, and the expiry time.
- Buttons: **Approve**, **Deny** (the planner gets the denial as feedback), and **Abort task**.
- For target requests, approval shows the exact origin and prefix that will be authorized.

**Telegram (M10 — D1 = Web UI + Telegram, decided)**

- The bot sends an approval message with an inline keyboard: Approve / Deny (on the
  `/approvals` list and as an awaiting-approval notification).
- The callback is accepted only from the enrolled operator's Telegram user ID, only for a `pending` approval, and only once. The approval id plus a one-use nonce are bound into the callback data (the nonce is an HMAC the Coordinator issued; single-use is the approval's own pending→decided compare-and-set, so no action is dispatched twice).
- The decision goes through the existing M6 approval service with `decided_via = telegram`; approval-time target/action revalidation and exact scope are unchanged.
- Messages set `disable_web_page_preview=True`.
- Inline callbacks travel over the bot's long-poll connection, so approving does not require the phone to be on the LAN or tunnel.

(The alternative — *Web UI only*, where Telegram would send only a notification with a Web UI deep link and no approve/deny control — was not chosen.)

---

## 6. Human Browser Handoff (M11)

**Purpose**: the operator takes control of the actual running browser, for example to solve a CAPTCHA, finish an unusual flow, or correct a stuck state, and then hands it back.

**Flow**

1. The operator clicks **Take over** on a task, or the planner emits `request_handoff` and the operator is notified.
2. The Coordinator waits for any in-flight action to finish, then moves the task to `operator_control`. A pending approval is cancelled.
3. The handoff view opens a WebSocket to `/v1/tasks/{id}/handoff/stream`. It shows the live screencast of the runner's Chromium tab and sends the operator's mouse, keyboard, and text input, plus navigate/back/forward/reload.
4. The operator clicks **Return control**. If the current page origin is not covered by an active authorization, the dialog shows the origin with an **Authorize this origin for the task** checkbox (default unchecked).
5. The executor captures a fresh observation. The task returns to `running`, and the planner replans from that observation.
6. **Abort** remains available throughout.

**Rules**

- No planner action is dispatched while the operator owns the browser.
- The relay passes only screencast frames and the listed input and navigation types. Raw CDP is never exposed outside the runner pod.
- Operator keystrokes are not logged or audited. Only control changes are audited.
- The wall-clock budget keeps running during handoff.

**Out of scope**: VNC/noVNC/Kasm, multi-tab control, file upload through the relay, clipboard sync.

---

## 7. Integrations (M9)

Read-only status:

- **Telegram**: enabled, bot token configured or missing, enrolled operator user ID, last poll status.
- **Webhook**: enabled, HMAC key configured or missing.
- **Model routes**: each route's entries, provider health, and recent errors and latency.

Changes to non-secret config are made in `taskbwoy.toml` followed by a restart. System secrets are set with systemd credentials on the host (`04 § System secrets`). The UI never writes config files and never accepts system secrets.

---

## 8. Credentials (M8 CLI, M9 UI)

- List: name, kind (`username`, `password`, `totp`, `secret_text`), bound origins, created and last-used times.
- **Never** shows a value. There is no "reveal" action. The API has no route that returns a value.
- Add form: name, kind, bound origins, value (no-echo). It submits to the credential-ingress route, and the Coordinator forwards the value to the Broker immediately.
- Delete: removes the credential from the Broker and soft-deletes its metadata. Running tasks cannot obtain new grants for it.

---

## 9. Profiles (M12, if A2 acknowledged)

- List: name, created and last used, leased-by task (if any).
- Create: creates the named Podman volume.
- Delete: refused while leased. Otherwise it removes the volume after confirmation.
- A task submitted with `profile` waits in `queued` until it acquires that profile's exclusive lease.

---

## 10. Skills (M7 CLI, M9 UI)

- List: skills with their active version, all installed versions, and their manifest hashes.
- **Add or update**:
  1. Upload a manifest. It is staged under `skills/staging/<token>/`.
  2. A diff against the active version (if any) shows preauthorized targets, route selections, approval raises, budget presets, and result requirements.
  3. The operator confirms. A new immutable `skill_versions` row is created.
  4. The operator activates the version (it can be the same step). New tasks pin the active version, and running tasks keep their pinned version.
- Versions are never edited or deleted. Rolling back means activating an older version.

---

## 11. Schedules

OPEN (D2). No surface or API exists unless the operator moves scheduled tasks into v1.

---

## 12. System Health (M9)

Overall status, each subsystem with detail, lockdown state, uptime, host-pressure gauges, audit chain last-verified time, active runners, and cost today.

---

## 13. Audit (M2 CLI, M9 UI)

- Paginated events with filters (task, event type, date). Each event shows timestamp, type, actor, payload, and hash.
- **Verify** runs chain verification and shows the result.
- **Export** downloads the filtered slice as NDJSON.

---

## 14. Lockdown (M9 API/CLI/UI, M10 Telegram entry)

**Enter**: intake is refused (`403`) and the scheduler stops. Every task in `starting`/`running`/`awaiting_approval`/`operator_control` is aborted with `lockdown` and its runner removed. Queued tasks remain queued. The change is audited.

**Exit**: requires re-entering the API token (UI) or the token file (CLI). It is not available over Telegram. The change is audited.

---

## 15. Telegram (M10)

| Command | Behavior |
|---|---|
| `/task <text>` | Submit. URLs in the text become operator-provided targets. The reply carries the task id and a Web UI link. |
| `/status` | Health, running count, pending approvals, lockdown. |
| `/abort <id>` | Abort a task. |
| `/lockdown` | Enter lockdown (with a confirm button). Unlock is never available over Telegram. |
| `/approvals` | List pending approvals, each with Approve/Deny buttons (D1 = Web UI + Telegram, decided). |

- Notifications: task completed (with result summary), failed, and awaiting approval (the awaiting-approval notification carries the Approve/Deny buttons). The handoff-requested notification arrives with M11, when handoff exists.
- **Enrollment** is host-local: `taskbwoy telegram enroll <telegram_user_id>` binds `operators.telegram_user_id` directly in the database (like `operator init`), so an inbound Telegram sender can never claim operator identity. Until it is run, the worker only logs the sender id of any message (host log) so the operator can enroll it.
- Messages from any Telegram user other than the enrolled operator are ignored without response.
- `disable_web_page_preview=True` on every message that contains a URL.
- `submission_key` = Telegram `update_id`, so redelivered updates do not create duplicate tasks.

---

## 16. Webhook / iOS Shortcut (M10)

`POST /v1/webhook/shortcut`

```json
{
  "title": "Check release notes for owner/repo",
  "instructions": "Summarize breaking changes in the latest release.",
  "targets": [ { "url": "https://github.com/owner/repo/releases", "label": "releases" } ],
  "skill": "web_summarize",
  "budget": { "max_wall_sec": 300, "max_cost_micro_usd": 500000 },
  "profile": null,
  "nonce": "…",
  "ts": "2026-10-06T12:00:00Z"
}
```

- Header `X-Taskbwoy-Signature: v1=<hex hmac-sha256(body)>`.
- A ±60 s timestamp window plus a nonce cache. `submission_key` = nonce.
- Each target's `label` is advisory (operator convenience in the Shortcut). The stored authorization `label` is the URL — the system-wide convention for every channel; authority is the origin + path prefix, not the label.
- Returns the canonical task record. Rejections carry a specific error code, and each rejection is logged. Rejected submissions are not audited because they created no state.

---

## Workflow-to-Surface Traceability

| Workflow | Surfaces |
|---|---|
| Submit a task | API/CLI, Web UI, Telegram, Shortcut |
| View task progress and result | Web UI (Board, Detail), CLI, Telegram `/status` + notifications |
| Approve/deny a gated action or target request | API/CLI, Web UI; Telegram only if D1 = Web UI + Telegram |
| Take over / return the browser | Web UI |
| Abort a task | API/CLI, Web UI, Telegram |
| Revoke a target authorization | API/CLI, Web UI |
| Add/delete a credential | CLI, Web UI |
| Stage/install/activate a skill | CLI, Web UI |
| Manage profiles | CLI, Web UI (if A2) |
| View/verify audit | CLI, Web UI |
| Enter lockdown | API/CLI, Web UI, Telegram |
| Exit lockdown | API/CLI, Web UI |
| View health | Web UI, `/v1/health` |
| Back up/restore/upgrade | CLI |
| Install | README (M1–M11), `install.sh` (M12) |

No surface exists without a workflow, and no workflow lacks a surface.
