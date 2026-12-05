"""Typed TOML configuration for the Coordinator.

M1 sections: ``[server]``, ``[database]``, ``[logging]``, ``[shutdown]``. M2 adds
``[budget]`` (``defaults``/``ceilings``), ``[targets.system]`` (``entries``), and
``[audit]``. Unknown sections or keys, malformed values, and missing required
values are all rejected. A rejected configuration terminates startup with exit
code 78 (handled by the caller). Configuration is loaded once at startup; the
rest of the runtime receives the typed ``Config`` object.

The only environment overrides honored are ``TASKBWOY_CONFIG_PATH`` (where to
read the file) and ``TASKBWOY_LOG_LEVEL`` (development log-level override).
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .errors import ConfigError, InvalidRequest
from .targets import normalize_url

DEFAULT_CONFIG_PATH = "/opt/taskbwoy/config/taskbwoy.toml"
_ENV_CONFIG_PATH = "TASKBWOY_CONFIG_PATH"
_ENV_LOG_LEVEL = "TASKBWOY_LOG_LEVEL"

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerConfig(_Strict):
    # M1 is loopback-only by architecture. The only accepted value is the
    # loopback address; anything else (e.g. 0.0.0.0) fails validation.
    bind_host: Literal["127.0.0.1"]
    bind_port: int = Field(ge=1, le=65535)


class DatabaseConfig(_Strict):
    path: str = Field(min_length=1)
    busy_timeout_ms: int = Field(default=5000, ge=0)
    checkpoint_interval_sec: int = Field(default=3600, ge=0)


class LoggingConfig(_Strict):
    level: LogLevel = "INFO"
    file: str = Field(min_length=1)


class ShutdownConfig(_Strict):
    http_drain_sec: int = Field(default=10, ge=0, le=60)
    # Grace the executor is given to exit before forced removal. Consumed INSIDE
    # the one shared runner-shutdown deadline (<= 40s), not added after it; with
    # http_drain_sec (<= 60) that keeps the whole stop well inside the unit's
    # TimeoutStopSec=120 with headroom for DB finalization.
    runner_grace_sec: int = Field(default=30, ge=0, le=30)

    @model_validator(mode="after")
    def _within_stop_timeout(self) -> ShutdownConfig:
        if self.http_drain_sec + self.runner_grace_sec > 60:
            raise ValueError("drain + runner grace must be <= 60s (leaves cleanup + DB "
                             "headroom under unit TimeoutStopSec=120)")
        return self


_DIGEST_REF = re.compile(r"^[A-Za-z0-9][\w./:-]*@sha256:[0-9a-f]{64}$")


class RunnerConfig(_Strict):
    # Immutable, digest-pinned reference. The host-acceptance pass replaces the
    # placeholder digest with the real built image. Mutable tags (e.g. :latest)
    # are rejected.
    image: str = Field(default="localhost/taskbwoy-runner@sha256:" + "0" * 64)
    podman_path: str = Field(default="/usr/bin/podman")
    max_concurrent: int = Field(default=1, ge=1, le=64)
    cpus: str = Field(default="1.5")
    memory_limit_mb: int = Field(default=2048, ge=64, le=65536)
    pids_limit: int = Field(default=512, ge=1, le=100000)
    ready_timeout_sec: int = Field(default=60, ge=1, le=600)
    heartbeat_interval_sec: int = Field(default=5, ge=1, le=120)
    max_frame_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    # M5: per-action executor bound (seconds). The executor is given this as its
    # own timeout; the Coordinator waits strictly longer so the executor's bound
    # wins. Distinct from ready_timeout_sec (which bounds spawn/initial navigate).
    action_timeout_sec: int = Field(default=30, ge=1, le=600)
    # M4 browser egress. The runner attaches to this dedicated rootless Podman
    # network (created by the operator; the Coordinator refuses to spawn a
    # networked runner if it is absent — fail closed). Egress is confined to the
    # public internet by host nftables (see docs/04 § Runner Egress Isolation).
    network: str = Field(default="tb-runner-net", min_length=1)
    # Public DNS resolver(s) for the runner. The runner must NOT inherit the
    # host's LAN resolver (host nftables blocks private ranges, which would also
    # break LAN DNS); a public resolver keeps browsing working under the policy.
    dns: list[str] = Field(default_factory=lambda: ["1.1.1.1", "9.9.9.9"])
    # Bounded private /dev/shm for Chromium (never host IPC). MiB.
    shm_size_mb: int = Field(default=256, ge=64, le=4096)
    # M4 egress fail-safety: the host systemd unit that loads the runner egress
    # firewall policy at boot. When a browser network is in use, the Coordinator
    # refuses to spawn a networked runner unless this unit is active (an ordinary
    # unprivileged `systemctl is-active` query — no root, no policy inspection), so
    # an ordinary boot-firewall failure cannot leave a runner spawning without the
    # egress boundary (see docs/04 § Runner Egress Isolation). systemd (>= 250) is
    # the supported v1 runtime, so this MUST be a non-empty unit name; it cannot be
    # emptied to bypass the prerequisite. `network = "none"` (no egress) skips it.
    egress_firewall_unit: str = Field(default="nftables.service")

    @field_validator("dns")
    @classmethod
    def _dns_nonempty(cls, value: list[str]) -> list[str]:
        if not value or any(not v.strip() for v in value):
            raise ValueError("dns must be a non-empty list of resolver addresses")
        return value

    @field_validator("egress_firewall_unit")
    @classmethod
    def _firewall_unit_nonempty(cls, value: str) -> str:
        # systemd >= 250 is the frozen v1 runtime; the fail-closed firewall
        # prerequisite must not be disablable from production config. An empty or
        # whitespace-only value is rejected (EX_CONFIG) rather than silently
        # weakening runner egress isolation. To run with no egress, set
        # [runner].network = "none" instead.
        stripped = value.strip()
        if not stripped:
            raise ValueError(
                "egress_firewall_unit must be a non-empty systemd unit name "
                '(systemd is the supported v1 runtime); use network = "none" to run without egress'
            )
        return stripped

    @field_validator("image")
    @classmethod
    def _image_digest_pinned(cls, value: str) -> str:
        if not _DIGEST_REF.match(value):
            raise ValueError("runner image must be digest-pinned (name@sha256:<64 hex>)")
        return value

    @field_validator("podman_path")
    @classmethod
    def _podman_absolute(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("podman_path must be an absolute path")
        return value

    @field_validator("cpus")
    @classmethod
    def _cpus_positive(cls, value: str) -> str:
        try:
            cpus = float(value)
        except ValueError as exc:
            raise ValueError("cpus must be a number") from exc
        if not (0 < cpus <= 64):
            raise ValueError("cpus must be in (0, 64]")
        return value


class BudgetLimits(_Strict):
    max_wall_sec: int = Field(ge=1)
    max_model_calls: int = Field(ge=1)
    max_cost_micro_usd: int = Field(ge=1)
    max_actions: int = Field(ge=1)


class BudgetConfig(_Strict):
    defaults: BudgetLimits = BudgetLimits(
        max_wall_sec=600, max_model_calls=40, max_cost_micro_usd=1_000_000, max_actions=60
    )
    ceilings: BudgetLimits = BudgetLimits(
        max_wall_sec=3600, max_model_calls=200, max_cost_micro_usd=10_000_000, max_actions=300
    )

    @model_validator(mode="after")
    def _defaults_within_ceilings(self) -> BudgetConfig:
        for dim in ("max_wall_sec", "max_model_calls", "max_cost_micro_usd", "max_actions"):
            if getattr(self.defaults, dim) > getattr(self.ceilings, dim):
                raise ValueError(f"budget default {dim} exceeds its ceiling")
        return self


class SystemTarget(_Strict):
    label: str = Field(min_length=1)
    origin: str = Field(min_length=1)
    path_prefix: str = "/"

    @model_validator(mode="after")
    def _canonicalize(self) -> SystemTarget:
        base = self.origin.rstrip("/")
        prefix = self.path_prefix if self.path_prefix.startswith("/") else "/" + self.path_prefix
        try:
            origin, canon_prefix = normalize_url(base + prefix)
        except InvalidRequest as exc:
            raise ValueError(str(exc)) from exc
        self.origin = origin
        self.path_prefix = canon_prefix
        return self


class SystemTargetsSection(_Strict):
    entries: list[SystemTarget] = Field(default_factory=list)


class TargetsConfig(_Strict):
    system: SystemTargetsSection = Field(default_factory=SystemTargetsSection)


class AuditConfig(_Strict):
    # A3 (acknowledged): verify at startup plus every N seconds; 0 disables periodic.
    verify_interval_sec: int = Field(default=21600, ge=0)


class ApprovalConfig(_Strict):
    # A4 (acknowledged at M6): the approval policy's two operator-tunable knobs.
    # The fixed rule set (download; `type` submit on a non-operator target;
    # interaction with an operator_approved_discovered target) lives in the Gate;
    # `always_require` only ADDS action types the operator wants held for approval
    # (skills may add more at M7; nothing ever lowers a rule). `timeout_sec` is the
    # pending-approval expiry — an expired approval fails the task `approval_expired`.
    timeout_sec: int = Field(default=900, ge=1, le=86400)
    always_require: list[str] = Field(default_factory=list)

    @field_validator("always_require")
    @classmethod
    def _known_action_types(cls, value: list[str]) -> list[str]:
        allowed = {"navigate", "click", "type", "select_option", "press_key",
                   "scroll", "wait_for", "extract", "download"}
        bad = sorted({a for a in value if a not in allowed})
        if bad:
            raise ValueError(
                f"[approval].always_require has unknown action type(s) {bad}; "
                f"allowed: {sorted(allowed)}")
        return value


class HostPressureConfig(_Strict):
    # M4 host-pressure admission (03 § Host-Pressure Thresholds). When any
    # threshold is exceeded, new runner spawns are refused (spawn_allowed=false);
    # running runners are never killed; samples are telemetry, never audited.
    cpu_percent_max: int = Field(default=80, ge=1, le=100)
    mem_percent_max: int = Field(default=85, ge=1, le=100)
    io_wait_pct_max: int = Field(default=20, ge=1, le=100)
    check_interval_s: int = Field(default=10, ge=1, le=3600)


class RouteEntry(_Strict):
    # One provider/model the route may use, with a per-call cost cap that is the
    # reservation amount (docs/03 § Budget Model). send_screenshots is NOT an
    # entry field — it is route-level (A5), so all a route's fallbacks share it.
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    max_call_cost_micro_usd: int = Field(ge=1)


class ModelRoute(_Strict):
    # Per-route disclosure (A5, acknowledged): page screenshots reach this route's
    # providers only when true. Default off; applies to every fallback entry.
    #
    # M5 implements the default (false) only. Setting true is REJECTED at config
    # load rather than silently ignored: functional screenshot disclosure to a model
    # provider is multimodal/vision delivery that falls outside docs/06 M5's
    # text-planner scope and is a separate, operator-authorized capability. This
    # keeps the flag honest (no fake no-op) while preserving A5's default-off.
    send_screenshots: bool = False
    entries: list[RouteEntry] = Field(min_length=1)

    @field_validator("send_screenshots")
    @classmethod
    def _screenshots_disclosure_deferred(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "send_screenshots=true is not supported in M5: disclosing page "
                "screenshots to a model provider (the A5 opt-in) is multimodal "
                "delivery beyond this milestone's text-planner scope and is a "
                "separate, operator-authorized capability. Set send_screenshots=false."
            )
        return value


class ModelPurposes(_Strict):
    planner: str = Field(min_length=1)
    verifier: str = Field(min_length=1)


class ModelsConfig(_Strict):
    # M5 model gateway. max_attempts bounds total provider attempts for one model
    # call across a route's entries and health retries; max_invalid_output_retries
    # bounds planner/verifier re-requests on invalid output before the task fails.
    max_attempts: int = Field(default=3, ge=1, le=10)
    max_invalid_output_retries: int = Field(default=2, ge=0, le=10)
    routes: dict[str, ModelRoute]
    purposes: ModelPurposes

    @model_validator(mode="after")
    def _routes_and_purposes(self) -> ModelsConfig:
        if not self.routes:
            raise ValueError("[models.routes] must define at least one route")
        for name in self.routes:
            if not name.strip():
                raise ValueError("[models.routes] names must be non-empty")
        for purpose, route_name in (("planner", self.purposes.planner),
                                    ("verifier", self.purposes.verifier)):
            if route_name not in self.routes:
                raise ValueError(
                    f"[models.purposes].{purpose} = '{route_name}' names a route "
                    f"not defined in [models.routes]"
                )
        return self


class BrokerConfig(_Strict):
    # M8 Credential Broker. Optional: with no [broker] section the credential feature
    # is not enabled (fill_credential stays rejected `credentials_unavailable`, exactly
    # as before M8) — there is no in-process credential store. When present, the
    # Coordinator connects to the Broker's control socket; the redeem socket is bind-
    # mounted into the per-runner injector container by the Runner Manager.
    control_socket: str = Field(default="/run/taskbwoy-broker/control.sock", min_length=1)
    redeem_socket: str = Field(default="/run/taskbwoy-broker/redeem.sock", min_length=1)
    grant_ttl_sec: int = Field(default=30, ge=1, le=300)
    # OS-enforced redemption isolation (BLOCKER correction): the Coordinator and the
    # injector share the rootless host UID, so the boundary is a supplementary GROUP
    # the injector gets and the Coordinator does not. The injector container is run
    # with `--group-add <this container gid>`, which the rootless userns maps to a host
    # subgid of the runner user; the Broker redeem socket is group-owned by that host
    # subgid (via the Broker runtime directory's setgid bit, set by the root-managed
    # unit), so only the injector — never the Coordinator (control socket only) and
    # never the executor (no redeem mount) — can connect to it.
    injector_redeem_group_add: int = Field(default=994, ge=1, le=65535)


class TelegramConfig(_Strict):
    # M10 Telegram integration (aiogram long-poll worker inside the Coordinator).
    # Optional section: absent → Telegram is not configured (unconfigured on
    # /v1/health and Integrations; no worker starts), exactly as before M10. Present
    # with enabled=true (the default when the section is written) → the
    # `telegram_bot_token` system secret is REQUIRED via systemd credentials (A1) or
    # startup fails with exit 78 (docs/04 § System secrets); a worker failure at
    # runtime is `degraded`, never fatal. `enabled=false` keeps the config but starts
    # no worker (no secret required). No inbound webhook, no public listener, no second
    # task authority (docs/02 § Integrations).
    enabled: bool = True
    # getUpdates long-poll timeout (seconds). 0 = short poll.
    poll_timeout_sec: int = Field(default=30, ge=0, le=60)
    # Absolute Web UI base URL for the clickable deep links in replies/notifications
    # (e.g. "https://taskbwoy.lan"). REQUIRED whenever the integration is enabled:
    # docs/05 §15 mandates that a /task reply (and the task-detail link shown beside
    # approval context) carry a Web UI link, so an enabled integration with no base URL
    # cannot satisfy that contract and is rejected at config load (fail-closed — no
    # silent degradation to a non-clickable relative path). Operator-configured only —
    # never inferred from an incoming message. Never a secret.
    web_base_url: str | None = None

    @field_validator("web_base_url")
    @classmethod
    def _web_base_url_http(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.rstrip("/")
        if not (stripped.startswith("http://") or stripped.startswith("https://")):
            raise ValueError("web_base_url must be an http(s) URL")
        return stripped

    @model_validator(mode="after")
    def _enabled_requires_web_base_url(self) -> TelegramConfig:
        if self.enabled and self.web_base_url is None:
            raise ValueError(
                "web_base_url is required when [telegram] is enabled: the /task reply and "
                "approval-context links must carry an absolute, clickable Web UI link "
                "(docs/05 §15). Set telegram.web_base_url, or enabled = false.")
        return self


class WebhookConfig(_Strict):
    # M10 signed iOS Shortcut webhook (POST /v1/webhook/shortcut). Optional section:
    # absent → the webhook route is not served (unconfigured on Integrations), exactly
    # as before M10. Present with enabled=true (the default) → the `webhook_hmac_key`
    # system secret is REQUIRED via systemd credentials (A1) or startup fails with exit
    # 78. HMAC-SHA256 over the raw body, a ±timestamp window, and durable nonce replay
    # protection (migration 0010) authenticate the route; it is the one /v1 route that
    # uses HMAC rather than the operator Bearer token / UI session (docs/03 § Public API).
    enabled: bool = True
    # Retention for accepted nonces. The ±60 s timestamp window is FROZEN (docs/05 §
    # Webhook), so it is a hard constant in the route (app/webhook.py), not a config
    # knob. This retention is an internal detail (kept tunable); its floor of 120 s
    # comfortably exceeds the 2 × 60 s window a nonce could be replayed within, after
    # which older nonces are pruned (a stale-ts replay is rejected by the window and a
    # forged-ts replay cannot carry a valid HMAC).
    nonce_ttl_sec: int = Field(default=300, ge=120, le=86400)


class UiConfig(_Strict):
    # M9 Operator Web UI. Auth is unconditional from M9 (docs/03 § Public API); the
    # ui_session_key system secret (CSRF HMAC) is delivered via systemd credentials,
    # never config. `static_dir` is the built SPA bundle (ui/dist) the Coordinator
    # serves; absent → the SPA is not served by the Coordinator (Caddy may serve it
    # or it is an API-only run), and all /v1 data remains authenticated regardless.
    session_ttl_days: int = Field(default=30, ge=1, le=365)
    static_dir: str | None = None


class Config(_Strict):
    server: ServerConfig
    database: DatabaseConfig
    logging: LoggingConfig
    shutdown: ShutdownConfig = ShutdownConfig()
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    targets: TargetsConfig = Field(default_factory=TargetsConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    runner: RunnerConfig = Field(default_factory=RunnerConfig)
    host_pressure: HostPressureConfig = Field(default_factory=HostPressureConfig)
    approval: ApprovalConfig = Field(default_factory=ApprovalConfig)  # M6 (A4)
    # M5 model gateway. Optional: with no [models] section the planner feature is
    # not enabled (the gateway reports unconfigured on /v1/health and running
    # tasks have no planner, exactly as in M4) — there is no synthetic default
    # provider. When present, the required model API key must be delivered via
    # systemd credentials (A1) or startup fails with exit 78.
    models: ModelsConfig | None = None
    # M8 credentials. Optional: absent → the credential feature is disabled (M7-style
    # operation). Present → the Credential Broker is used for fill_credential.
    broker: BrokerConfig | None = None
    # M9 Operator Web UI & ingress. Always present (sensible defaults); auth is
    # unconditional from M9 and does not depend on this section being written.
    ui: UiConfig = Field(default_factory=UiConfig)
    # M10 Telegram integration. Optional: absent → not configured (no worker, no
    # regression in existing behavior). When enabled, requires the telegram_bot_token
    # system secret (A1) at startup.
    telegram: TelegramConfig | None = None
    # M10 signed iOS Shortcut webhook. Optional: absent → the route is not served.
    # When enabled, requires the webhook_hmac_key system secret (A1) at startup.
    webhook: WebhookConfig | None = None


def resolve_config_path() -> str:
    return os.environ.get(_ENV_CONFIG_PATH, DEFAULT_CONFIG_PATH)


def load_config(path: str | None = None) -> Config:
    """Load, override, and validate the configuration, or raise ``ConfigError``."""
    config_path = path or resolve_config_path()
    file = Path(config_path)
    if not file.is_file():
        raise ConfigError(f"configuration file not found: {config_path}")
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"malformed TOML in {config_path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {config_path}: {exc}") from exc

    _apply_env_overrides(raw)

    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(config_path, exc)) from exc


def _apply_env_overrides(raw: dict[str, object]) -> None:
    level = os.environ.get(_ENV_LOG_LEVEL)
    if level is not None:
        section = raw.get("logging")
        if not isinstance(section, dict):
            section = {}
            raw["logging"] = section
        section["level"] = level


def _format_validation_error(config_path: str, exc: ValidationError) -> str:
    problems = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "(root)"
        problems.append(f"{location}: {err['msg']}")
    joined = "; ".join(problems)
    return f"invalid configuration in {config_path}: {joined}"
