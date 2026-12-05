# TaskBwoy

Self-hosted, single-operator AI browser-agent platform. See `docs/01`–`docs/06`
for the architecture and `ARCHITECTURE_SUMMARY.md` for the digest.

**Status.** Milestones **M1 (Coordinator Foundation)**, **M2 (Task & State
Core)**, and **M3 (Runner Lifecycle)** are closed and published. **M4 (Browser
Executor)** is **closed and published** (technically accepted): the per-task
rootless-Podman
runner now runs pinned Playwright + Chromium (non-root, Chromium sandbox
enabled), the Coordinator drives one initial authorized navigation and stores a
sanitized observation + screenshot, and runners gain **egress isolation** and
**host-pressure admission**. There are still no model calls, planner, Action
Gate, approvals, credentials, Telegram, or Web UI — those arrive in M5+. This
README is an operational quickstart; the architecture lives in `docs/01`–`docs/06`
(runtime and operations detail in `docs/04`).

---

## Requirements

- Linux (Debian 12 or Ubuntu 24.04 LTS for the supported deployment).
- **Python 3.12** (frozen by the architecture).
- [`uv`](https://docs.astral.sh/uv/) for dependency management and the Python
  toolchain. If Python 3.12 is not present system-wide, `uv` provisions it in
  user space without touching the system interpreter:

  ```sh
  uv python install 3.12
  ```

## Runner host prerequisites (M3 + M4)

From M3 the Coordinator provisions one rootless-Podman pod per task. The
Coordinator runs as the unprivileged `taskbwoy` user, so that account needs
rootless Podman working. On Debian 12 the operator (root) sets this up once —
**these are not performed by TaskBwoy and are not part of the source build**:

```sh
sudo apt-get install -y podman uidmap
# Subordinate UID/GID ranges for rootless user namespaces. taskbwoy needs a
# free, non-overlapping range in each of /etc/subuid and /etc/subgid, normally
# at least 65536 ids. Inspect what is already assigned first, and preserve any
# valid existing taskbwoy assignment:
grep -E '^(taskbwoy|[^:]+):' /etc/subuid
grep -E '^(taskbwoy|[^:]+):' /etc/subgid
# If taskbwoy has no valid assignment, add a free 65536-id range. The range
# below is an EXAMPLE, correct only when 100000-165535 is free on this host:
sudo usermod \
  --add-subuids 100000-165535 \
  --add-subgids 100000-165535 \
  taskbwoy
# A user runtime dir that survives having no login session:
sudo loginctl enable-linger taskbwoy
```

The reference deployment is a host (bare metal or a full VM) whose kernel owns
the id ranges above. Nested or unprivileged-container idmap arrangements (for
example rootless Podman inside an unprivileged LXC) are host-specific, require
separately validated subordinate-id delegation, and are not the reference
deployment topology.

The systemd unit sets `HOME=/opt/taskbwoy` and `Delegate=yes` (cgroup v2
delegation for per-runner limits), and leaves `NoNewPrivileges` unset (rootless
Podman needs the setuid `newuidmap`/`newgidmap` helpers). Enabling lingering
(above) is what makes the per-user runtime dir `/run/user/<taskbwoy-uid>` exist;
rootless Podman locates that runtime directory itself for the invoking UID. The
unit deliberately does **not** set `XDG_RUNTIME_DIR` — in a system service the
`%U` specifier is the service-manager UID (root), which would wrongly point
Podman at `/run/user/0`.

**M4 additionally requires** (host setup, not performed by TaskBwoy; full detail
and verification in `docs/04` § *Linux Deployment Assumptions* and § *Runner
Egress Isolation*):

- an **overlay** storage driver — native rootless `overlay`, or `fuse-overlayfs`
  on a minimal base (`apt-get install fuse-overlayfs`). The `vfs` driver copies
  the ~1.3 GB browser image on every pod start and is unsupported;
- `slirp4netns` and `nftables` (`apt-get install -y slirp4netns nftables`);
- a **dedicated rootless runner network** (`sudo -u taskbwoy podman network
  create tb-runner-net`) — M4 runners attach to it, **no longer `--network=none`**;
- the **runner egress firewall**, installed from the committed template and made
  reboot-persistent: substitute the taskbwoy uid into
  `deploy/taskbwoy-runner-egress.nft`, place it at
  `/etc/nftables.d/taskbwoy-runner-egress.nft`, `include` it from
  `/etc/nftables.conf`, and `systemctl enable --now nftables.service`. The
  Coordinator refuses to spawn a networked runner while the dedicated network is
  absent or `nftables.service` is inactive (fail-closed; intake stays available).

The `[runner].image` must be an immutable digest-pinned reference built from
`runner/Containerfile` (build from the repo root so the shared `wire/` is in
context; on a host where the egress firewall is already active, pass
`--dns=1.1.1.1` because the firewall blocks the LAN resolver during the build):

```sh
podman build -f runner/Containerfile --dns=1.1.1.1 -t taskbwoy-runner:m4 .
podman image inspect localhost/taskbwoy-runner:m4 --format '{{.Digest}}'
# then pin that digest into [runner].image as localhost/taskbwoy-runner@sha256:<digest>
```

If Podman is unavailable the Coordinator still starts and serves (runner
subsystem `degraded`); tasks stay `queued` until Podman is usable. M1 itself
does not require Podman.

---

## Install dependencies

For development, from the repository root:

```sh
uv sync            # creates ./.venv and installs the locked dependencies (incl. dev)
```

The lockfile (`uv.lock`) is committed and pins every dependency exactly.

### Production environment at `/opt/taskbwoy/venv`

The systemd unit runs `/opt/taskbwoy/venv/bin/taskbwoy-coordinator`. Place the
project (this repository's contents, including `pyproject.toml` and `uv.lock`)
at `/opt/taskbwoy` and create that exact environment from the committed lockfile,
without dev dependencies:

```sh
cd /opt/taskbwoy
sudo -u taskbwoy env UV_PROJECT_ENVIRONMENT=/opt/taskbwoy/venv \
    uv sync --frozen --no-dev
```

`--frozen` installs exactly what `uv.lock` pins (no re-resolution); `--no-dev`
omits test/lint tooling. This produces the executable named in `ExecStart`:
`/opt/taskbwoy/venv/bin/taskbwoy-coordinator`.

---

## Configuration

Non-secret configuration is a single TOML file. M1 understands exactly four
sections; unknown sections or keys are rejected, and invalid configuration makes
the Coordinator exit with code **78** (`EX_CONFIG`) without a partial boot.

Example (`config/taskbwoy.toml`):

```toml
[server]
bind_host = "127.0.0.1"     # loopback only in M1; any other value is rejected
bind_port = 8080

[database]
path = "/opt/taskbwoy/data/taskbwoy.db"
busy_timeout_ms = 5000
checkpoint_interval_sec = 3600   # 0 disables the periodic passive checkpoint

[logging]
level = "INFO"              # DEBUG | INFO | WARNING | ERROR
file = "/opt/taskbwoy/logs/coordinator.log"

[shutdown]
http_drain_sec = 10
```

The Coordinator reads the path in `TASKBWOY_CONFIG_PATH`, or
`/opt/taskbwoy/config/taskbwoy.toml` by default. The only other honored
environment variable is `TASKBWOY_LOG_LEVEL` (a development override).

---

## Filesystem layout (M1)

```
/opt/taskbwoy/
├── venv/                       # the Python environment (uv-managed)
├── app/                        # application code
├── config/taskbwoy.toml        # non-secret config (0640)
├── data/
│   ├── taskbwoy.db (+ -wal, -shm)
│   └── backups/                # pre-migration safety copies only
└── logs/coordinator.log        # JSON lines
```

M1 creates the database and its parent directory on first start. The `data/`
directory should be `0700`. No secrets are stored on disk in M1.

---

## Service user and directories

The Coordinator runs as an unprivileged `taskbwoy` user:

```sh
sudo useradd --system --home-dir /opt/taskbwoy --shell /usr/sbin/nologin taskbwoy
sudo mkdir -p /opt/taskbwoy/{data,logs,config}
sudo chown -R taskbwoy:taskbwoy /opt/taskbwoy
sudo chmod 0750 /opt/taskbwoy && sudo chmod 0700 /opt/taskbwoy/data
```

Install the application and environment under `/opt/taskbwoy` (copy the source
to `/opt/taskbwoy/app` and create the venv at `/opt/taskbwoy/venv`). A
scripted installer (`install.sh`) is a later milestone; in M1 these steps are
manual.

---

## Running (development)

```sh
TASKBWOY_CONFIG_PATH=./config/taskbwoy.toml uv run taskbwoy-coordinator
```

The Coordinator binds `127.0.0.1:<bind_port>`. Stop it with `Ctrl-C` (SIGINT)
or `SIGTERM`; it drains, checkpoints the database, records a clean stop, and
exits 0.

---

## systemd

The unit is `systemd/taskbwoy-coordinator.service` (`Type=notify`,
`WatchdogSec=30`, graceful `SIGTERM`, `Restart=on-failure`). Install and run:

```sh
sudo cp systemd/taskbwoy-coordinator.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now taskbwoy-coordinator
```

Validate the unit file without installing it:

```sh
systemd-analyze verify systemd/taskbwoy-coordinator.service
```

`NoNewPrivileges` is intentionally not set (rootless Podman in later milestones
relies on the setuid `newuidmap`/`newgidmap` helpers). The unit sets
`RestartPreventExitStatus=78`: an invalid-configuration exit (code 78) leaves the
service failed and is **not** auto-restarted, while real crashes and other fatal
exits still restart under `Restart=on-failure`.

---

## Checking health and status

```sh
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool
curl -s http://127.0.0.1:8080/v1/status | python3 -m json.tool
```

`/v1/health` reports `starting | healthy | unhealthy | stopping` and reflects a
real database probe (HTTP 503 when unhealthy). `/v1/status` reports the version,
uptime, current service-run id, schema version, phase, and whether the previous
run ended uncleanly.

---

## Verifying unclean-restart detection

1. Start the Coordinator and confirm `/v1/health` is `healthy`.
2. Kill it hard to simulate a crash: `kill -9 <pid>` (no clean stop is recorded).
3. Start it again.
4. `GET /v1/status` now shows `"previous_run_unclean": true`, and the crashed
   run's `service_runs` row has a non-null `unclean_detected_at`. The service
   still boots to `healthy` because the database itself is intact.

Under systemd, `Restart=on-failure` restarts the service automatically after an
unclean exit.

---

## Telegram & iOS Shortcut webhook (M10)

Both integrations are **optional and off by default** (no `[telegram]` / `[webhook]`
section → not configured, no change to the Coordinator). Their system secrets are
delivered by systemd credentials (never config, never SQLite, never logs), exactly like
the model key (`docs/04 § System secrets`). A missing secret for an *enabled* feature is
a clean exit 78 — never a silent disable.

### Telegram

```toml
[telegram]
enabled = true
web_base_url = "https://taskbwoy.lan"   # REQUIRED when enabled: the clickable Web UI link
                                        # in /task replies and beside approval context
```

```sh
# Provide the bot token as an encrypted systemd credential (root), then add the
# matching LoadCredentialEncrypted= line to the installed unit (see docs/04 § systemd):
printf '%s' '<telegram-bot-token>' | sudo systemd-creds encrypt --name=telegram_bot_token - \
  /etc/taskbwoy/credentials/telegram_bot_token.cred
# unit: LoadCredentialEncrypted=telegram_bot_token:/etc/taskbwoy/credentials/telegram_bot_token.cred
```

Enroll the single operator's Telegram user id (host-local; an inbound sender can never
claim operator identity). If you don't know the id, message the bot once and read it from
the Coordinator log (`telegram message from unenrolled user_id=…`):

```sh
sudo -u taskbwoy /opt/taskbwoy/venv/bin/taskbwoy telegram enroll <telegram_user_id>
```

Commands (only the enrolled operator is honored; everyone else is ignored):
`/task <text>` (URLs become operator-provided targets), `/status`, `/abort <id>`,
`/lockdown` (asks to confirm; unlock is host-only), `/approvals` (Approve/Deny inline
buttons, D1 = Web UI + Telegram). Notifications: completed (with summary), failed, and
awaiting-approval (with buttons). Commands and callbacks are honored **only in the
operator's private chat** with the bot; a command sent in a group/supergroup is ignored
with no reply, so task, approval, and status information never leak into a shared chat.

### iOS Shortcut webhook

```toml
[webhook]
enabled = true
# nonce_ttl_sec = 300        # replay-cache retention (default 300; floor 120)
# (the ±60 s timestamp window is fixed, per docs/05 § Webhook — not configurable)
```

```sh
printf '%s' '<webhook-hmac-key>' | sudo systemd-creds encrypt --name=webhook_hmac_key - \
  /etc/taskbwoy/credentials/webhook_hmac_key.cred
# unit: LoadCredentialEncrypted=webhook_hmac_key:/etc/taskbwoy/credentials/webhook_hmac_key.cred
```

Build an iOS Shortcut that **POSTs** to `https://<taskbwoy-host>/v1/webhook/shortcut`
(through Caddy TLS, from inside the LAN/allowed CIDR — the webhook is **not** public
ingress). The request is authenticated by HMAC, not the operator token:

- **Body** (JSON):

  ```json
  {
    "title": "Check release notes for owner/repo",
    "instructions": "Summarize breaking changes in the latest release.",
    "targets": [ { "url": "https://github.com/owner/repo/releases", "label": "releases" } ],
    "skill": "web_summarize",
    "budget": { "max_wall_sec": 300, "max_cost_micro_usd": 500000 },
    "nonce": "<unique per request, e.g. a UUID>",
    "ts": "<current UTC time, ISO-8601 with Z>"
  }
  ```

- **Header**: `X-Taskbwoy-Signature: v1=<hex HMAC-SHA256(webhook_hmac_key, raw_body)>`
  — the HMAC is computed over the **exact raw request bytes** with the secret value
  (UTF-8) as the key.

The Coordinator verifies the signature, enforces the fixed ±60 s timestamp window (not
configurable; see docs/05 § Webhook), and accepts the `nonce` once (durable replay
protection; the nonce is the task `submission_key`). The request body is size-capped as
it streams in (before HMAC), so an oversized payload cannot force unbounded buffering. It
returns the canonical task record, or a specific error:
`webhook_signature_invalid` (401), `webhook_timestamp_invalid` (400), `webhook_replay`
(409), `invalid_request` (400, malformed payload / profile), `locked_down` (403).
Rejected requests create no task and are not audited.

---

## Tests and quality gates

```sh
uv run pytest --cov=app --cov-report=term-missing   # suite + coverage (>= 85%)
uv run ruff check app tests
uv run mypy
```
