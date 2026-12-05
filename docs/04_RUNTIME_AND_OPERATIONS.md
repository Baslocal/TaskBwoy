# 04 — Runtime and Operations

> This document defines how TaskBwoy runs on a real Linux host: deployment assumptions, process topology, filesystem layout, configuration, secrets, lifecycle, failure handling, health, logging, TLS, Podman, installation, upgrades, backup/restore, and dependency pinning.
> The guiding priorities are **availability** and **data integrity**.
> After reading this document a developer must be able to answer:
>
> 1. *"What happens from a clean machine until TaskBwoy is healthy?"*
> 2. *"What happens when something crashes halfway through?"*
>
> Each section notes the milestone that introduces it. Nothing runs before its milestone.
>
> Revision 2 (2026-10-06): reconciliation pass.

---

## Linux Deployment Assumptions

- **OS**: Debian 12 or Ubuntu 24.04 LTS. Other distros are unsupported in v1.
- **Init**: systemd (≥ 250, for `LoadCredentialEncrypted=`).
- **Python**: 3.12.
- **Container runtime**: rootless Podman 4.x+ with crun. The `taskbwoy` user has subordinate UID/GID ranges and **lingering enabled** (`loginctl enable-linger taskbwoy`), so rootless Podman works under a system service.
- **Container storage driver (M4)**: rootless Podman must use an **overlay** storage graph driver — native rootless `overlay` where the kernel supports it, otherwise `fuse-overlayfs` (`apt-get install fuse-overlayfs`). The `vfs` driver is **not** operationally suitable for the browser runner: VFS copies the entire ~1.3 GB Playwright/Chromium image on *every* pod start, which blows the runner start timeout under IO load. This is a host-provisioning requirement, not a code path — TaskBwoy adds no storage abstraction and pins no single driver in architecture. The active driver is visible in `podman info` (`graphDriverName`) during host diagnostics; confirm it is not `vfs` before acceptance.
- **Reverse proxy**: Caddy 2.x (from M9).
- **Private tunnel**: optional; choice OPEN (D3).
- **Filesystem**: ext4 or xfs for `/opt/taskbwoy/data`. ZFS is acceptable. On btrfs, apply `chattr +C` to the DB directory.
- **Disk encryption**: host full-disk encryption is recommended. It is the at-rest protection for persistent browser profiles (A2).
- **Clock**: NTP-synchronized.
- **Memory**: 8 GB minimum for one concurrent runner; 16 GB recommended.
- **Disk**: 20 GB free for `/opt/taskbwoy`.

---

## Process and Service Topology

| Service | Unit | User | Introduced |
|---|---|---|---|
| Coordinator | `taskbwoy-coordinator.service` (system unit, `User=taskbwoy`) | `taskbwoy` | M1 |
| Runner pods | none (one-shot `podman pod` per task, created and reaped by the Coordinator) | `taskbwoy` (rootless) | M3 |
| Credential Broker | `taskbwoy-broker.service` (system unit) | `taskbwoy-broker` | M8 |
| Caddy | `caddy.service` | `caddy` | M9 |
| Private tunnel | per D3 | per choice | when chosen |

A runner is not a service. There is no persistent unit for runners.

---

## Filesystem Layout

Paths appear as their milestone introduces them.

```
/opt/taskbwoy/                         taskbwoy:taskbwoy 0750
├── venv/                              Python virtualenv                         M1
├── app/                               installed application code                M1
├── config/
│   └── taskbwoy.toml                  non-secret config, 0640                   M1
├── data/                              0700                                      M1
│   ├── taskbwoy.db (+ -wal, -shm)
│   ├── backups/pre-NNNN-<ts>.db       pre-migration backups                     M1
│   └── artifacts/<task_id>/           screenshots, downloads (size-capped)      M4
├── logs/                              0750
│   └── coordinator.log                JSON lines                                M1
└── skills/staging/<token>/            uploaded manifests awaiting confirmation  M7

/run/taskbwoy/                         RuntimeDirectory of the Coordinator unit, 0700
└── runners/<runner_session_id>/       executor.sock (M3), injector.sock (M8)

/opt/taskbwoy-broker/                  taskbwoy-broker:taskbwoy-broker 0700      M8
└── store.*                            encrypted credential store (format per D5)
/run/taskbwoy-broker/                  RuntimeDirectory of the Broker unit
├── control.sock                       0600, connectable by taskbwoy (group ACL)
└── redeem.sock                        bind-mounted into injector containers only

/etc/systemd/system/taskbwoy-coordinator.service                                 M1
/etc/systemd/system/taskbwoy-broker.service                                      M8
/etc/taskbwoy/credentials/             root-owned system secrets for LoadCredential (A1)  M5
/etc/caddy/Caddyfile                                                             M9
```

The Coordinator never writes outside `/opt/taskbwoy`, `/run/taskbwoy`, and the `taskbwoy` user's Podman storage. The Coordinator user cannot read `/opt/taskbwoy-broker`.

---

## Configuration Model

### `config/taskbwoy.toml` (non-secret)

Sections are added by the milestone that needs them. Unknown sections or keys are a validation error, so config can't silently drift from code.

```toml
[server]                     # M1
bind_host = "127.0.0.1"
bind_port = 8080

[database]                   # M1
path = "/opt/taskbwoy/data/taskbwoy.db"
busy_timeout_ms = 5000
checkpoint_interval_sec = 3600

[logging]                    # M1
level = "INFO"
file  = "/opt/taskbwoy/logs/coordinator.log"

[shutdown]                   # M1; M3 adds runner_grace_sec
http_drain_sec   = 10        # 0..60; HTTP graceful-drain budget
runner_grace_sec = 30        # M3: 0..30; grace the executor is given to exit before forced removal
#                            # invariant: http_drain_sec + runner_grace_sec <= 60 (validated).
#                            # ALL of M3 runner shutdown (in-flight provision settlement, the
#                            # grace wait, ownership verify/remove/confirm, and Podman reaping)
#                            # then runs under ONE shared deadline <= 40s — runner_grace_sec is
#                            # CONSUMED inside it, not added after. The 40s is a fixed M3
#                            # constant, not an operator knob. HTTP drain (<=60s) + runner
#                            # shutdown (<=40s) leaves ~20s of TimeoutStopSec=120 for DB
#                            # finalization and exit. Any runner unresolved when the deadline
#                            # expires stays open and forces a non-clean stop.

[audit]                      # M2
verify_interval_sec = 21600  # A3; 0 disables periodic verification

[budget.defaults]            # M2
max_wall_sec = 600
max_model_calls = 40
max_cost_micro_usd = 1000000
max_actions = 60

[budget.ceilings]            # M2
max_wall_sec = 3600
max_model_calls = 200
max_cost_micro_usd = 10000000
max_actions = 300

[targets.system]             # M2 — system_configured authorizations (may be empty)
entries = []                 # e.g. [{ label = "search", origin = "https://duckduckgo.com", path_prefix = "/" }]

[runner]                     # M3 (M4 adds network/dns/shm_size_mb/egress_firewall_unit)
image = "localhost/taskbwoy-runner@sha256:<digest>"   # immutable, digest-pinned; tags forbidden
podman_path = "/usr/bin/podman"   # absolute; not an ambient PATH lookup
cpus = "1.5"
memory_limit_mb = 2048
pids_limit = 512
ready_timeout_sec = 60
heartbeat_interval_sec = 5
max_frame_bytes = 8388608
max_concurrent = 1
network = "tb-runner-net"    # M4: dedicated rootless egress network (operator-created)
dns = ["1.1.1.1", "9.9.9.9"] # M4: public resolver(s); runner must not use the host/LAN DNS
shm_size_mb = 256            # M4: bounded private /dev/shm for Chromium (never --ipc=host)
egress_firewall_unit = "nftables.service"  # M4: boot-firewall unit gating networked-runner spawn (must be non-empty; systemd is the v1 runtime)

[host_pressure]              # M4 — see 03 § Host-Pressure Thresholds
cpu_percent_max  = 80
mem_percent_max  = 85
io_wait_pct_max  = 20
check_interval_s = 10

[models]                     # M5 — routes, see 03 § Model Routing
[approval]                   # M6
[telegram]                   # M10
[webhook]                    # M10
```

### Validation

- Parsed into Pydantic v2 models at startup (`extra="forbid"`).
- Any parse or validation failure means the Coordinator logs the specific error and exits with code 78 (`EX_CONFIG`). systemd marks the unit failed. There is no partial boot.
- Environment overrides: only `TASKBWOY_CONFIG_PATH` and `TASKBWOY_LOG_LEVEL`, for development and tests.

### System secrets (from M5; A1)

- Delivered through systemd credentials. The unit declares one `LoadCredentialEncrypted=` (or `LoadCredential=`) line per system secret (`anthropic_api_key`, then later `telegram_bot_token`, `webhook_hmac_key`, `ui_session_key`).
- The Coordinator reads them from `$CREDENTIALS_DIRECTORY` at startup. A missing secret that an enabled feature requires is a startup failure (exit 78). It is never a silent disable.
- System secrets are set by the operator with root (`systemd-creds encrypt` or writing a `0600` root-owned file), not by the Web UI. The UI shows only "configured / missing".
- **No application-managed secrets file exists** (no `secrets.enc`). Browser credentials never use this mechanism. They live only in the Broker.

---

## SQLite Lifecycle and Migrations (M1)

### On open

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous  = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```

Then `PRAGMA quick_check`. A failure is fatal (exit non-zero, `unhealthy` is not reachable because the process does not start).

### Write discipline

- One writer connection owned by the Coordinator. All writes are serialized through it (an asyncio lock around short transactions). Reads may use a separate connection.
- Every multi-row change that represents one state change is one transaction (`BEGIN IMMEDIATE … COMMIT`).

### Migrations

- Files: `migrations/NNNN_<name>.sql`, applied in order. Each file is immutable once applied anywhere.
- At startup, before anything else touches the DB: compare every applied migration's file checksum with `schema_migrations.checksum`. **Drift is fatal.** Then apply pending migrations.
- Before applying any pending migration to an existing, non-empty DB, write a pre-migration backup with the SQLite online backup API to `data/backups/pre-NNNN-<ts>.db`, and `fsync` it.
- Each migration runs in its own transaction together with its `schema_migrations` row.
- Forward-only. Rollback means restoring the pre-migration backup.

### Checkpointing

- `PRAGMA wal_checkpoint(TRUNCATE)` on graceful shutdown, plus a periodic passive checkpoint (`checkpoint_interval_sec`).

---

## System Startup Order

The full v1 sequence is below. Steps marked with a later milestone do not exist before it.

1. systemd starts `taskbwoy-coordinator.service`.
2. Load and validate config. On failure: exit 78.
3. Open SQLite, apply pragmas, run `quick_check`, verify migration checksums, back up, and apply pending migrations. On failure: exit non-zero.
4. Record a new `service_runs` row. Stamp any earlier unfinished run `unclean_detected_at`.
5. **Recovery** (only if an unclean stop was detected, or there are non-terminal tasks):
   - (M2; A6) Tasks in `starting`, `running`, `awaiting_approval`, or `operator_control` → `aborted` with `unexpected_shutdown`. `queued` tasks stay queued.
   - (M5) Actions in `dispatched` → `outcome_unknown`. **They are never re-dispatched.** Unsettled `model_calls` (`outcome='reserved'`) → `outcome_unknown`; the provider call is never re-issued. Both reconciliations are idempotent (only those states match).
   - (M6) Pending approvals of aborted tasks → `cancelled`.
   - (M3) For each open `runner_session`, the external runner is settled **before** its authoritative state is closed: ownership-verify the pod (labels must prove this exact runner), remove it, and confirm it is absent; **only then** close the session (`ended_at = now`, `exit_reason = unexpected_shutdown`) and transition its task. If removal cannot be confirmed, the session is left open, its task stays non-terminal, and spawning stays disabled so reconciliation retries — never a false close over a possibly-live pod. Separately, Podman pods labelled `taskbwoy.managed=true` that match no open session are removed as orphans under the same ownership proof.
   - (M8) Open grants → `revoked`. Ask the Broker to revoke them.
   - (M11) Open handoff sessions → ended `unexpected_shutdown`.
   - (M12) Active profile leases of aborted tasks → released.
   - Each task's recovery is one transaction with its audit events.
6. (M2) Verify the audit chain. On failure: continue booting, but health is `unhealthy` and intake and scheduling are refused.
7. (M5) Load system secrets and initialize the Model Gateway. Providers are not contacted at startup.
8. (M8) Connect to the Broker control socket. If unavailable: `credentials` is `degraded`, and `fill_credential` actions are rejected at the Gate with `credentials_unavailable`.
9. (M10) Start the Telegram worker if enabled. If it fails: `degraded`.
10. Bind HTTP on `127.0.0.1:<port>`. If binding fails: exit non-zero.
11. (M3) Start the runner subsystem (runtime root, Podman preflight, reconciliation) and the dispatcher. (M4) Ensure the artifacts root, clear stale temp artifacts, start host-pressure sampling, and verify the dedicated runner network (spawning stays disabled, fail-closed, if it is absent).
12. Stamp `service_runs.ready_at`, send `sd_notify("READY=1")`, and start the watchdog ping.

No subsystem starts "best effort". Each one either reports a status in `/v1/health` or stops the boot.

---

## Graceful Shutdown

Trigger: `SIGTERM` (systemd `TimeoutStopSec=120`).

1. Send `sd_notify("STOPPING=1")`. Health reports `stopping`.
2. (M2) Stop intake on all channels. The scheduler stops `queued → starting`.
3. (M3+; A6) All of M3 runner shutdown runs under **ONE shared absolute deadline** (`≤ 40s`, a fixed M3 constant armed as teardown begins) — no phase resets it. That single budget covers, in order: the cancellation/settlement of any in-flight provision (it respects the remaining budget; if it cannot prove its pod absent in time, its Podman op is cancelled and reaped, its session stays open, its task non-terminal, and the dispatcher ends) and then, for existing runners, bounded phases, not per-runner: **(A)** send `shutdown` to all active runners concurrently; **(B)** wait a **single** grace window = `min(runner_grace_sec, remaining budget)` (stopping N runners costs ~one grace period, not N×grace — and `runner_grace_sec` is consumed *inside* the shared deadline, never added after it); **(C)** ownership-verify/remove/confirm every remaining pod **concurrently** under whatever of the shared budget is left — a removal still outstanding when the budget expires has its Podman command cancelled and reaped and is treated as **unconfirmed**, never as absence; **(D)** only after external outcomes are known, apply the authoritative SQLite closures serially — each confirmed-gone runner's task transitions to `aborted` with `shutdown` and its session closes. A pod whose removal cannot be confirmed (including any left outstanding at the deadline) keeps its session **open** and its task non-terminal, and makes the shutdown not-clean (recorded, `clean_stop_at` stays NULL, exit non-zero) rather than a falsely-closed session.
4. (M10) Stop Telegram polling.
5. Stop accepting HTTP connections and drain in-flight requests for up to `http_drain_sec`.
6. Run `wal_checkpoint(TRUNCATE)`, stamp `service_runs.clean_stop_at`, and close the DB.
7. Exit 0.

Post-conditions: no task in `starting`/`running`/`awaiting_approval`/`operator_control`, no TaskBwoy pod, no socket left under `/run/taskbwoy` (systemd removes the RuntimeDirectory).

---

## Crash / Restart Behavior

| Scenario | Behavior |
|---|---|
| Coordinator `SIGKILL` / crash | Pods may outlive it briefly. On restart, startup step 5 recovers: in-flight tasks are aborted, unknown-outcome actions are marked and not retried, and orphaned pods are removed. `Restart=on-failure` restarts it. |
| Host power loss | WAL + `synchronous=NORMAL` can lose the last few committed transactions but cannot corrupt the database. Every state change and its audit event share a transaction, so state and chain stay consistent with each other. Recovery as above. |
| Runner crash / heartbeat lost (3 × interval) | Task → `failed` (`runner_lost`). A dispatched action becomes `outcome_unknown`. The pod is removed. |
| Runner OOM | cgroup kill → same as runner lost, with `exit_reason = oom`. |
| Model provider failure | Fall back within the route. If all entries fail, retry with backoff up to `[models].max_attempts`. After that the task fails with `model_unavailable`. Health shows the provider `degraded`. |
| Planner returns invalid output | Re-request with the validation error, up to `[models].max_invalid_output_retries`. After that the task fails with `planner_invalid_output`. |
| Broker down (M8) | `fill_credential` actions are rejected (`credentials_unavailable`). Other work continues. Health shows `degraded`. |
| Audit chain verification fails | `unhealthy`, intake and scheduling refused, and the first divergent id is reported. The operator restores from backup. |
| Migration checksum drift | Fatal at startup. Fix the code or restore. Applied migrations are never edited. |

---

## Health (M1, extended per milestone)

### `/v1/health`

```json
{
  "status": "starting|healthy|degraded|unhealthy|stopping",
  "subsystems": {
    "config":        { "status": "healthy" },
    "database":      { "status": "healthy", "schema_version": 1 },
    "audit_chain":   { "status": "healthy", "verified_at": "…" },
    "runners":       { "status": "healthy", "active": 0, "spawn_allowed": true,     // M3
                       "host_pressure": { "exceeded": false, "cpu_percent": 3.0,    // M4
                                          "mem_percent": 41.0, "io_wait_percent": 0.0 } },
    "model_gateway": { "status": "healthy", "routes": { } },           // M5
    "planner":       { "status": "healthy" },                          // M5
    "credentials":   { "status": "healthy" },
    "telegram":      { "status": "healthy" }
  },
  "lockdown": false,
  "version": "…",
  "uptime_sec": 0
}
```

A subsystem appears only once its milestone exists.

### Rules

- `unhealthy` if the database is unusable or the audit chain is broken.
- `degraded` if any of the following: a model provider in use is unhealthy; Telegram is down; the Broker is unreachable; host pressure is refusing spawns; (M5) the planner latched an unrecoverable persistence fault — the authoritative writer could not commit a required terminal reconciliation, so the stranded action is left `dispatched` for next-boot recovery and the condition is surfaced here rather than silently swallowed (never a 503, so availability is preserved).
- `healthy` otherwise.
- `/v1/status` (M1 basic: version, uptime, service run id, schema version, last unclean stop) gains counts per task state, active runners, and cost today as milestones add them.
- The watchdog (`WatchdogSec=30`) is pinged only when the event loop and a DB round-trip both succeed.

---

## Structured Operational Logging (M1)

- JSON lines to `coordinator.log` and stdout (journal).
- Fields: `ts`, `level`, `event`, `subsystem`, `msg`, plus an **allowlist** of typed context fields (`task_id`, `action_id`, `runner_session_id`, `model_call_id`, `approval_id`, `state_from`, `state_to`, `reason`, `duration_ms`, `cost_micro_usd`, `err_type`, `err_code`).
- Context objects pass through a Pydantic log model with `extra="forbid"`. Unknown fields are dropped and a warning is counted.
- Never logged: prompts, completions, page text, screenshots, handoff input events, system secrets, credential values. Credentials appear by name only.
- Rotation: logrotate, 14 daily, compressed.

---

## Caddy / TLS (M9)

Caddy is the **only** LAN listener; the Coordinator binds loopback only and serves
both the authenticated `/v1` API and the static Web UI bundle, so Caddy is a pure
TLS terminator + LAN access gate + reverse proxy. The committed template is
`deploy/Caddyfile` (installed to `/etc/caddy/Caddyfile`); it is driven by three
optional environment values so it needs no editing per host:

```
https://{$TASKBWOY_SITE:taskbwoy.lan} {
    tls internal                               # default: Caddy internal CA
    # tls /etc/caddy/taskbwoy.crt /etc/caddy/taskbwoy.key   # operator-supplied cert

    @external not remote_ip 127.0.0.1/8 ::1 {$TASKBWOY_LAN_CIDR:192.168.0.0/24}
    respond @external "forbidden" 403 { close }

    encode gzip
    reverse_proxy {$TASKBWOY_UPSTREAM:127.0.0.1:41245}     # = [server].bind_port
}
```

- `tls internal`: Caddy issues and renews from its local CA. The operator installs
  Caddy's root certificate on their devices once. A custom certificate replaces the
  `tls internal` line; renewal of a supplied cert is the operator's responsibility.
- **CIDR gate**: only the internal CIDR (plus loopback for on-host checks) reaches
  the app; every other source gets HTTP `403` from the real ingress.
- `reverse_proxy` targets the Coordinator's actual loopback bind (`[server].bind_port`,
  e.g. `41245`), which serves the SPA (history-mode fallback via `[ui].static_dir`)
  and the API. Caddy performs **no** authentication — the Coordinator authenticates
  every request, so audit events capture the operator.
- No CA daemon is installed. (The M11 WebSocket handoff stream will pass through
  `reverse_proxy` unchanged when that milestone lands.)
- **Cutover order**: start Caddy only AFTER the auth-enforcing Coordinator is running
  on loopback and `taskbwoy operator init` has created the operator — the Coordinator
  must never be exposed unauthenticated (see *Operator Authentication*, below).

---

## Operator Authentication and Bootstrap (M9)

From M9 the loopback API is authenticated: every `/v1` route requires an operator
API token (`Authorization: Bearer`) or a Web UI session cookie, **except**
`GET /v1/health` and the login `POST /v1/session`. Enforcement is centralized in a
single ASGI middleware, so a newly added route is protected by default.

- **Bootstrap** (host-local, once): `taskbwoy operator init` opens the database
  directly (no HTTP), ensures schema v9, creates the single operator (`operators.id=1`,
  argon2id token hash), and backfills existing `tasks.operator_id` to 1. It generates
  a strong random token and prints it **once** — store it then; it is not recoverable.
  `--token-stdin` instead reads an operator-supplied token and prints nothing secret.
  Re-running `init` is refused (it never overwrites the token). Until init runs, no
  principal can authenticate, so the Coordinator is fully fail-closed (only
  `/v1/health` answers).
- **CLI/API token**: the `taskbwoy` command runs as the `taskbwoy` user (docs/05 §
  CLI) and sends the operator token as a Bearer token. It resolves the token from
  `TASKBWOY_API_TOKEN`, then `TASKBWOY_API_TOKEN_FILE`, then the default
  `0600` file `<config-dir>/operator_token` (e.g. `/opt/taskbwoy/config/operator_token`,
  owned by `taskbwoy`). `operator init` writes the generated token to that file (0600)
  so the service-identity CLI authenticates without extra setup; the token value is
  never passed on the command line.
- **Web UI sessions**: `POST /v1/session` with the token establishes an opaque
  server-side session — a random token in an `HttpOnly; Secure; SameSite=Strict`
  cookie, stored only as its sha256 hash, 30-day sliding expiry; logout revokes it.
  Cookie-authenticated mutations also require an `X-CSRF-Token` header equal to
  `HMAC-SHA256(ui_session_key, session_id)`. The `ui_session_key` system secret is
  load-bearing only for CSRF (session validity is a pure hash lookup) and is
  delivered via systemd credentials like other system secrets (a missing
  `ui_session_key` is a startup failure, exit 78).

## Operational Lockdown (M9)

Lockdown is a durable flag in `system_state` (seeded unlocked by migration 0009),
read directly from the database so it survives restarts with no reconciliation.

- **Engage**: `POST /v1/system/lockdown` or `taskbwoy lockdown` audits
  `lockdown_entered`, then stops running work by reusing
  `RunnerManager.stop_all("lockdown")` (unconfirmed pod removal is never reported as
  a clean stop). New intake is refused (`locked_down`) and the dispatcher admits
  nothing; **queued tasks stay queued** (they hold no runner session) and resume on
  unlock. A task mid-provision is caught: the dispatcher re-checks the flag
  immediately before the session-opening transaction, and `stop_all` covers any
  already-open session.
- **Release**: `POST /v1/system/unlock` or `taskbwoy unlock` requires the raw
  operator token to be re-entered (even with a valid session), re-verifies it, then
  audits `lockdown_exited`. Not available via Telegram (M10).

---

## Rootless Podman Runners (M3)

### Pod shape (M4)

```
podman --cgroup-manager=cgroupfs pod create --name tb-<runner_id> \
  --network tb-runner-net \                # M4: dedicated egress network (was --network none in M3)
  --dns 1.1.1.1 --dns 9.9.9.9 \            # M4: public resolver; the runner must not use host/LAN DNS
  --userns keep-id:uid=1000,gid=1000 \     # host taskbwoy uid/gid → container runner uid/gid
  --label taskbwoy.managed=true \
  --label taskbwoy.runner_id=<runner_id> --label taskbwoy.task_id=<task_id>

podman --cgroup-manager=cgroupfs run --detach --pod tb-<runner_id> --name tb-<runner_id>-executor \
  --cgroups=split \                        # payload gets its own child cgroup under the service subtree
  --security-opt seccomp=unconfined \      # M4: executor-ONLY; lets Chromium's own sandbox init (below)
  --read-only --tmpfs /tmp:rw,size=256m --tmpfs /home/runner:rw,size=16m \
  --shm-size 256m \                        # M4: bounded private /dev/shm for Chromium (never --ipc=host)
  --security-opt no-new-privileges --cap-drop ALL \
  --cpus <cpus> --memory <memory_limit_mb>m --pids-limit <pids_limit> \
  --env TASKBWOY_HEARTBEAT_SEC=<n> --env TASKBWOY_MAX_FRAME_BYTES=<n> \
  --mount type=bind,src=/run/taskbwoy/runners/<runner_id>/executor.sock,dst=/run/taskbwoy/executor.sock,ro=false \
  <image@sha256:digest> executor
  # M8 adds an injector container to the same pod; M12 adds a profile volume.
```

- M3's image was browser-free; M4's image carries pinned Playwright + Chromium (built from `runner/`, digest-pinned). The pod gains a network (`--network tb-runner-net`, replacing M3's `--network none`), a public DNS resolver, and a bounded `/dev/shm`; everything else (keep-id userns, `cgroupfs`+`--cgroups=split`, read-only rootfs + tmpfs, `no-new-privileges`, `--cap-drop ALL`, CPU/memory/PID limits) is unchanged from M3.
- `--security-opt seccomp=unconfined` is applied to the **executor container only** — never to `pod create`, inspection, network, or cleanup commands, and never to a future Broker/Injector container. See **Browser Executor Runtime** below.

- M3's image is browser-free (stdlib executor + shared `wire`). Chromium/Playwright arrive in M4, when the image also gains network access and egress isolation.
- **cgroup limits**: the Coordinator is a rootless `User=taskbwoy` system service with `Delegate=yes`. TaskBwoy invokes Podman with the **`cgroupfs`** cgroup manager (consistently, on every call) and runs the executor with **`--cgroups=split`**, so Podman places the conmon/payload in child cgroups **inside the delegated service subtree** (`…/taskbwoy-coordinator.service/libpod-payload-…`). The configured `--cpus`/`--memory`/`--pids-limit` are then real cgroup-v2 hard limits (`cpu.max`/`memory.max`/`pids.max`) on that payload cgroup. (Podman's default systemd cgroup manager cannot create container scopes from a system-service cgroup, so it would leave the payload at the service root unlimited — hence the explicit `cgroupfs` + `split`.)
- The user namespace is established at **pod creation** (`keep-id` mapping the invoking `taskbwoy` uid/gid to the container's non-root runner uid/gid 1000). The executor runs non-root; the per-runner socket is `0600`.
- The image is built from `runner/` and referenced by an immutable digest.

### Reaping (M3)

- Normal/abort/shutdown: send the `shutdown` request with `grace_sec = [shutdown].runner_grace_sec`, allow the executor up to that grace to exit, then force-remove the pod and **confirm absence** before closing authoritative session/task state.
- Destructive removal is **ownership-verified**: TaskBwoy removes a pod only when its labels prove it is the expected `taskbwoy.managed` runner with the matching `runner_id`/`task_id`. A same-named but unowned pod is never removed.
- Orphans: on startup and on `ExecStopPost=`, remove only self-consistent `taskbwoy.managed=true` pods with no open `runner_sessions` row; a removal that cannot be confirmed leaves the subsystem degraded rather than recording a false cleanup.

### Browser Executor Runtime (M4)

- The runner image carries **pinned Playwright + Chromium** (M4 spike: Playwright 1.63.0 → Chromium 153.0.8010.12). The production image is referenced by digest in `[runner].image`; tags are forbidden.
- Chromium runs with **its own sandbox enabled** — the executor launches with the Playwright `chromium_sandbox=True` setting and Chromium is never started with `--no-sandbox` or `--disable-seccomp-filter-sandbox`; a launch failure stays a runner failure (there is no unsandboxed fallback). Renderer processes run in Chromium's user-namespace + seccomp-BPF sandbox.
- **Outer OCI seccomp exception (narrow, documented).** The browser executor container is run with `--security-opt seccomp=unconfined`. Debian 12's Podman 4.3 default OCI seccomp profile gates the namespace/mount syscalls Chromium's non-root sandbox needs (`clone(CLONE_NEW*)`, etc.) on `CAP_SYS_ADMIN`, which TaskBwoy's `--cap-drop ALL` removes — so with the default profile Chromium's own sandbox cannot initialize. Relaxing the **outer** Podman syscall filter (for this container only) lets Chromium's sandbox start; it does **not** disable Chromium's sandbox. This is a narrow M4 browser-runtime compatibility decision, applied only to the executor `run` command, not a general policy any future container inherits, and there is no config knob to toggle container seccomp or browser sandboxing. All other container hardening (non-root keep-id userns, `--cap-drop ALL`, `no-new-privileges`, read-only rootfs + tmpfs, `--cgroups=split` cgroup limits, and the egress isolation below) is preserved.
- **Chromium remote debugging (CDP)** is, in M4, the executor-private pipe only: Playwright drives Chromium over `--remote-debugging-pipe`, so no CDP TCP port is opened and no host port is published. (The pod publishes no ports at all.) This executor-private pipe is intentionally sufficient for M4 automation and for the M11 handoff relay the executor performs itself. The separate **Injector-accessible** pod-local CDP transport — confined to the runner pod and never host-published — is introduced in **M8** with the credential Injector; the executor process never receives credential plaintext. M4 exposes no such Injector endpoint.
- **/dev/shm**: a bounded private tmpfs (`--shm-size`, default 256 MiB); host IPC is never shared.

### Runner Egress Isolation (M4)

The frozen contract (`02 § Trust Boundaries → Runner ↔ Public Internet`): a runner may reach the **public internet** (including ordinary public-web subresources, which are unrestricted — isolation is not target authorization), but must **not** reach the host's loopback/local services, host/LAN addresses, RFC 1918, IPv4 link-local, CGNAT (`100.64.0.0/10`), or IPv6 link-local/ULA.

Concrete mechanism (proven on the Debian 12 reference host with real traffic, not configuration inspection):

- **Dedicated runner network.** The operator creates a rootless Podman network (`[runner].network`, default `tb-runner-net`); the runner pod attaches to it instead of `--network=none`.
- **Public DNS.** The pod uses a public resolver (`[runner].dns`, default `1.1.1.1`/`9.9.9.9`). The runner must not inherit the host's LAN resolver: the firewall below blocks private ranges, which would otherwise break LAN DNS and would also be an avoidable path to a host-local service.
- **Coordinator DNS (M5 model calls).** The Coordinator process runs as the `taskbwoy` uid, so the same uid-matched nftables OUTPUT chain (below) also governs **its own** egress. From M5 the Coordinator makes outbound model-provider calls; the firewall permits public destinations, but the Coordinator must **resolve DNS through a public resolver**, because a host that resolves via a LAN/private DNS server (an RFC1918 address) has that resolver dropped by this chain and the Coordinator cannot resolve the provider. Operational requirement: on a host whose default resolver is a private/LAN address, give the Coordinator a public resolver (e.g. a service-scoped `/etc/resolv.conf` of `1.1.1.1`/`9.9.9.9`, or a host resolver that is itself public). This mirrors the runner's public-DNS rule and introduces no new component.
- **Host nftables policy.** On Podman 4.3 **rootless**, the runner's traffic egresses through the `slirp4netns` userspace helper, which runs as the `taskbwoy` uid; the kernel therefore sees it as `taskbwoy`-owned output, not as packets on a host-visible bridge. Enforcement is accordingly a **host nftables OUTPUT chain matched on the `taskbwoy` uid** (not a forward-chain/interface rule, and not packet-level runner identity — the kernel only sees the rootless helper's uid). It drops egress to loopback-as-non-`lo`/host/private/special ranges and permits the rest:

```
table inet taskbwoy_runner_egress {
  chain output {
    type filter hook output priority filter; policy accept;
    ip  daddr 127.0.0.0/8 accept           # host loopback (Coordinator binds 127.0.0.1)
    ip6 daddr ::1          accept
    meta skuid <taskbwoy-uid> ip  daddr 10.0.0.0/8      counter drop
    meta skuid <taskbwoy-uid> ip  daddr 172.16.0.0/12   counter drop
    meta skuid <taskbwoy-uid> ip  daddr 192.168.0.0/16  counter drop   # incl. the host's own LAN IP
    meta skuid <taskbwoy-uid> ip  daddr 169.254.0.0/16  counter drop
    meta skuid <taskbwoy-uid> ip  daddr 100.64.0.0/10   counter drop
    meta skuid <taskbwoy-uid> ip6 daddr fe80::/10       counter drop
    meta skuid <taskbwoy-uid> ip6 daddr fc00::/7        counter drop
  }
}
```

- **Scope caveat (accurate).** Because enforcement matches the `taskbwoy` uid, it governs **all** `taskbwoy` host-side egress, including the Coordinator's own — not just translated runner traffic. In M4 this is correct and safe: the Coordinator binds loopback only and makes no private/LAN egress, and the `127.0.0.0/8`/`::1` accept rules leave its loopback untouched (verified: the Coordinator stays healthy under the policy). It is documented as uid-scoped rather than per-runner; TaskBwoy does not build a proxy or packet-tagging layer to distinguish Coordinator from runner packets.
- **Fail-closed admission.** A rootless, non-root Coordinator cannot install or read host nftables rules, so the host firewall is **operator-installed host setup** (like subuid/subgid), verified during acceptance by real connection attempts. What the Coordinator *can* verify — and does, failing closed — is that the dedicated runner network exists: if `[runner].network` is absent, a networked runner is **not** spawned (`spawn_allowed=false`, runner subsystem `degraded`, queued tasks stay queued, intake continues). TaskBwoy never silently falls back to unrestricted networking.
- **Reboot persistence (required).** `nft -f` alone loads the policy into the *running* kernel but does **not** survive a reboot — Debian does not re-apply an ad-hoc ruleset on boot. The policy therefore lives in its own operator-owned file, `/etc/nftables.d/taskbwoy-runner-egress.nft` (installed from the committed template `deploy/taskbwoy-runner-egress.nft`), and is loaded on **every** boot by Debian's native `nftables.service`, pulled in by a single `include` line in `/etc/nftables.conf`. This adds the TaskBwoy table alongside — never replacing or flushing — any unrelated operator firewall. TaskBwoy runs no firewall daemon and the Coordinator is never granted root or `CAP_NET_ADMIN`.
- **Boot-firewall fail-safety (fail-closed).** `Wants=`/`After=nftables.service` on the Coordinator unit orders startup after the firewall and pulls it into the boot, but is not by itself sufficient (a `Wants=` dependency may fail activation while the Coordinator still starts). The actual gate is a **runner-spawn prerequisite**: when a browser network is configured (`[runner].network != "none"`), the Coordinator will not spawn a networked runner unless the boot-firewall unit `[runner].egress_firewall_unit` (default `nftables.service`) is **active**. It checks this with an ordinary unprivileged `systemctl is-active` query — no root, no `CAP_NET_ADMIN`, no firewall-policy inspection, and no attempt to resist deliberate root/operator tampering; it is ordinary host-failure safety only. If the unit is not active, runner spawning is `degraded`/paused (`spawn_allowed=false`, shown on `/v1/health` as `runners.firewall_ok=false`) while **intake stays available**; when the unit becomes active again, spawnability recovers on the next preflight with no Coordinator restart. systemd (≥ 250) is the supported v1 runtime, so `egress_firewall_unit` must be a **non-empty** unit name — it is validated at config load (an empty/whitespace value is rejected with `EX_CONFIG`) and there is **no** config value that disables this prerequisite; a deployment that genuinely has no egress uses `network = "none"` instead. **Closure requires that a normal reboot cannot silently lose this isolation**, verified post-reboot during acceptance with no manual `nft -f`.

Operator install/verify (root) — idempotent, reproducible from a clean checkout:

```sh
# 1. dedicated runner network (as the taskbwoy user)
sudo -u taskbwoy podman network create tb-runner-net
# 2. rootless network helper + nftables (if missing on a minimal base)
sudo apt-get install -y slirp4netns nftables
# 3. install the egress policy from the committed template, substituting the
#    host's taskbwoy uid for the @TASKBWOY_UID@ placeholder (uid is host-derived):
sed "s/@TASKBWOY_UID@/$(id -u taskbwoy)/" deploy/taskbwoy-runner-egress.nft \
  | sudo tee /etc/nftables.d/taskbwoy-runner-egress.nft >/dev/null
# 4. load it on EVERY boot via Debian's native mechanism, WITHOUT disturbing any
#    unrelated operator firewall already configured in /etc/nftables.conf — add
#    exactly one include line (idempotent), then enable the boot service:
grep -qxF 'include "/etc/nftables.d/taskbwoy-runner-egress.nft"' /etc/nftables.conf \
  || echo 'include "/etc/nftables.d/taskbwoy-runner-egress.nft"' | sudo tee -a /etc/nftables.conf
sudo nft -c -f /etc/nftables.conf   # validate before enabling
sudo systemctl enable --now nftables.service
# 5. verify with REAL traffic from a throwaway runner-network container:
#    public (1.1.1.1:443) must CONNECT; the host LAN IP, a LAN peer, RFC1918,
#    link-local, and CGNAT must all fail; public DNS + HTTPS must still work.
# 6. reboot and re-verify step 5 WITHOUT running `nft -f`: the policy must already
#    be loaded by nftables.service (`nft list table inet taskbwoy_runner_egress`).
```

### Host-Pressure Admission (M4)

The Coordinator samples CPU, memory, and IO-wait from `/proc` every `[host_pressure].check_interval_s`. When any threshold (`cpu_percent_max`/`mem_percent_max`/`io_wait_pct_max`) is exceeded, `can_spawn()`/`spawn_allowed` is false: `queued → starting` is withheld, queued tasks stay queued, **intake still works**, and existing **running runners are never killed**. The runner subsystem (and overall health) reports `degraded` with the tripping reason. Samples are **telemetry** — health and logs only, never the audit chain, never authoritative DB events. Sampling is fail-closed: if the host state cannot be read (a `/proc` failure, or no CPU delta yet), spawns are refused while intake stays available. When pressure clears, the dispatcher resumes automatically with no Coordinator restart.

> **No longer deferred**: runner egress isolation and host-pressure admission are implemented in M4 (above). M1–M3 ran runners with `--network=none` and needed no host firewall rules.

---

## Credential Broker Service (M8)

- Unit `taskbwoy-broker.service`, `User=taskbwoy-broker`, `RuntimeDirectory=taskbwoy-broker`, `StateDirectory`-style ownership of `/opt/taskbwoy-broker`.
- The store's unlock key is delivered to the Broker by a systemd credential (format per D5). If the store fails to open, the Broker exits non-zero and the Coordinator reports `credentials: degraded`.
- The Broker keeps grants in memory only (short TTL). A Broker restart invalidates all outstanding grants, which is safe because grants are one-use and short-lived.
- The Broker logs grant issue and redemption metadata (grant id, broker key, outcome), never values.
- **Recovery (Coordinator restart):** on startup the Coordinator asks the Broker (control socket) to revoke every open grant's session and settles the durable `credential_grants` rows only for sessions the Broker confirms; a session whose Broker call fails is left open (never falsely revoked) and credential use stays fail-closed (Gate step 4) while the Broker is unreachable.

### OS-enforced redemption isolation (deployment)

The Coordinator and the per-runner injector run under the **same** rootless host UID (keep-id maps the pod to the `taskbwoy` user). The control/redemption split is therefore not enough on its own — a genuine OS boundary is established with a dedicated **redemption group** that the injector holds and the Coordinator does not:

- **Two sockets, two groups.** The Broker creates both sockets in its `RuntimeDirectory` mode `0660`. The **control** socket is group-owned by the runner group (`taskbwoy`, `[broker]`→`BROKER_SOCK_GID`), so the Coordinator can reach the control interface. The **redemption** socket is group-owned by a dedicated redemption group (`BROKER_REDEEM_SOCK_GID`); the Coordinator is **not** a member, so it cannot connect to or redeem through it. If `BROKER_REDEEM_SOCK_GID` is unset the redeem socket keeps the Broker's own private group — fail-closed (the injector cannot redeem), never a widening.
- **Injector membership.** The injector container is run with `--group-add <N>` where `N` = `[runner].injector_redeem_group_add` (a container gid); rootless podman maps it to a **host subgid** of the runner user. That host subgid is the redemption group. The executor container receives **no** redeem-socket mount and no such group.
- **Derive the host subgid — do not hardcode it.** For keep-id, container gid `N` maps to host gid `base + N`, where `base` is the first subgid allocated to the runner user in `/etc/subgid` (e.g. `getent subgid taskbwoy` → `taskbwoy:<base>:<count>`). The redemption group's gid must equal `base + N`. Create a dedicated group at that gid (`groupadd -g $((base+N)) taskbwoy-redeem`), add the Broker to it (`taskbwoy-broker.service`: `SupplementaryGroups=taskbwoy-redeem`), and set the unit's `Environment=BROKER_REDEEM_SOCK_GID=$((base+N))`. Set `[runner].injector_redeem_group_add = N` in the Coordinator config. These values are host-specific; compute them at install time from `/etc/subgid`.
- **Store & key.** `/opt/taskbwoy-broker/` is `0700 taskbwoy-broker:taskbwoy-broker`; the encrypted store (`store.sb`) is `0600`, readable only by the Broker (never by the Coordinator UID). The unlock key is provisioned with `systemd-creds encrypt --name=broker_store_key …` and loaded via the unit's `LoadCredentialEncrypted=`. System secrets and browser credentials stay in separate stores (invariant).
- **Startup / health.** The Broker exits non-zero if the store cannot open; the Coordinator then reports `credentials: degraded`. When healthy, `/v1/health` shows `credentials: healthy`.
- **Access-denial verification (acceptance).** With the real identities: the Coordinator identity connecting to the redeem socket is **denied** (`PermissionError`); the Coordinator reaches the control socket; the injector (with `--group-add N`) redeems a valid grant and fills; the executor has no path to either socket. Sockets are UDS-only (never TCP). `ls -ln /run/taskbwoy-broker/` shows `control.sock` group = runner group and `redeem.sock` group = the redemption subgid.

---

## Installation

- **M1–M8**: README documents manual installation: create the user, enable lingering, set up subuid/subgid for rootless Podman (M3), create directories with modes, set up the venv, install the systemd unit, and run `systemd-creds` for secrets (M5). (M4) ensure an overlay storage driver (`fuse-overlayfs` on a minimal base — see **Linux Deployment Assumptions**); create the dedicated runner network (`podman network create tb-runner-net`), install `slirp4netns` + `nftables`, install the runner-egress nftables policy as `/etc/nftables.d/taskbwoy-runner-egress.nft`, `include` it from `/etc/nftables.conf`, and `systemctl enable --now nftables.service` so it is reboot-persistent (see **Runner Egress Isolation**); build and digest-pin the Playwright/Chromium runner image.
- **M12**: `scripts/install.sh` automates exactly the documented steps. It is idempotent, has `--dry-run`, and finishes by waiting for `/v1/health` = `healthy` within 60 s.

---

## Upgrade (M12)

`taskbwoy upgrade <release>`:

1. Stop the Coordinator (graceful shutdown).
2. Back up `data/` and `config/` to `data/backups/upgrade-<version>-<ts>.tar`.
3. Install the new code to a side directory and swap a symlink.
4. Install pinned dependencies from the lockfile.
5. Verify the new runner image digest is present and update `[runner].image`.
6. Start the Coordinator (migrations run with pre-backup).
7. Poll `/v1/health` for 60 s. On failure, restore the previous symlink and the pre-upgrade DB backup, then start again.

Not zero-downtime.

---

## Backup / Restore (M12)

- `taskbwoy backup`: SQLite online backup of the DB, plus `config/taskbwoy.toml`, the skills staging area (if non-empty), and `data/artifacts/` (optional flag). Writes a tarball under `data/backups/`. System secrets and the Broker store are backed up by the operator with their own procedures, documented in the README. They are never bundled into the TaskBwoy tarball.
- `taskbwoy restore <tarball>`: refuses while the Coordinator is running. Verifies hashes, swaps `data/` and `config/`, then the next start runs migrations (and refuses a DB newer than the code). Non-terminal tasks in the restored DB are aborted with `restored_from_backup` by normal recovery.
- Backup encryption and off-host copy are operator policy, documented but not automated.

---

## Dependency and Version Pinning

- Python dependencies are pinned exactly (`==`). The lockfile is committed and generated by `uv lock` or `pip-compile`, selected and locked in M1.
- Playwright is pinned. Chromium follows the Playwright release.
- The runner image is pinned by digest. The tag `latest` is forbidden in production config.
- Any new dependency, direct or transitive-by-upgrade, needs a written justification in the change description.

---

## systemd Unit (M1; lines added by later milestones are marked)

```
[Unit]
Description=TaskBwoy Coordinator
After=network-online.target
Wants=network-online.target
# M8: Wants=taskbwoy-broker.service / After=taskbwoy-broker.service

[Service]
Type=notify
NotifyAccess=main
User=taskbwoy
Group=taskbwoy
WorkingDirectory=/opt/taskbwoy
ExecStart=/opt/taskbwoy/venv/bin/taskbwoy-coordinator
TimeoutStopSec=120
Restart=on-failure
RestartPreventExitStatus=78    # EX_CONFIG: invalid config must not restart-loop
RestartSec=5
WatchdogSec=30
RuntimeDirectory=taskbwoy
RuntimeDirectoryMode=0700
ProtectSystem=strict
ReadWritePaths=/opt/taskbwoy
PrivateTmp=true
# M3: ReadWritePaths += the taskbwoy user's Podman storage and runtime dirs
# M3: ExecStopPost=/opt/taskbwoy/venv/bin/taskbwoy orphan-cleanup
# M5+: LoadCredentialEncrypted=anthropic_api_key:/etc/taskbwoy/credentials/anthropic_api_key.cred
# M9: LoadCredentialEncrypted=ui_session_key:/etc/taskbwoy/credentials/ui_session_key.cred
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

`NoNewPrivileges=` is **not** set on this unit. Rootless Podman relies on the setuid `newuidmap`/`newgidmap` helpers, and `NoNewPrivileges=true` breaks container creation from M3 onward. Containers themselves run with `no-new-privileges`.

---

## Operational Contract Summary

- The Coordinator either starts cleanly or does not start. A broken audit chain is the one case that boots into `unhealthy`, so the operator can inspect.
- A task is in exactly one state, recorded in the same transaction as its audit event.
- `SIGTERM` yields a consistent on-disk state within `TimeoutStopSec`.
- After `SIGKILL` or power loss, the next boot leaves no in-flight task and no re-executed action.
- No runner outlives the Coordinator's next start.
- No browser credential is ever written anywhere except the Broker store. No system secret is written anywhere except its systemd credential file.
- No TaskBwoy service listens on a non-loopback interface. Caddy is the only LAN listener.
