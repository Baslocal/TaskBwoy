"""Coordinator process entry point.

Loads configuration, configures logging, bootstraps the database and service
run, then serves the HTTP app under uvicorn with deterministic SIGTERM handling.
Exit codes: 78 for a configuration problem, 1 for a fatal startup failure, 0 for
a clean run.
"""

from __future__ import annotations

import asyncio
import signal
import socket

import uvicorn

from .config import Config, load_config, resolve_config_path
from .errors import EXIT_CONFIG, EXIT_FATAL, ConfigError, DatabaseError, MigrationError
from .gateway import build_gateway, load_model_api_keys
from .health import AppState, Phase
from .lifecycle import bootstrap, create_app
from .logging import configure_logging, log
from .sdnotify import notify_stopping
from .secrets import require_credential

_SUB = "coordinator"


def exit_code_for(state: AppState) -> int:
    """0 only when the full graceful-shutdown sequence completed; else non-zero."""
    return 0 if state.clean_shutdown else EXIT_FATAL


def _on_signal(state: AppState, server: uvicorn.Server, signame: str) -> None:
    # Flip health to "stopping" at signal receipt, before the drain period.
    # Idempotent: a repeated signal must not duplicate shutdown work.
    if state.phase is Phase.STOPPING:
        return
    state.phase = Phase.STOPPING
    notify_stopping()
    log("sigterm_received", subsystem=_SUB, msg=f"{signame} received, draining", signal=signame)
    server.should_exit = True


def _make_listen_socket(host: str, port: int) -> socket.socket:
    """Bind and listen BEFORE serving, so readiness can never precede a bind.

    A failure here (e.g. the port is occupied) raises ``OSError`` before the
    app's lifespan runs, so ``READY=1`` is never emitted and ``ready_at`` is
    never stamped.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


async def _serve(
    state: AppState, config: Config, ui_session_key: str, *,
    telegram_bot_token: str | None, webhook_hmac_key: str | None,
) -> None:
    app = create_app(state, config, ui_session_key=ui_session_key,
                     telegram_bot_token=telegram_bot_token, webhook_hmac_key=webhook_hmac_key)
    uv_config = uvicorn.Config(
        app,
        host=config.server.bind_host,
        port=config.server.bind_port,
        log_config=None,
        access_log=False,
        lifespan="on",
        timeout_graceful_shutdown=config.shutdown.http_drain_sec,
    )
    server = uvicorn.Server(uv_config)
    # Manage signals ourselves so health flips to "stopping" at signal receipt;
    # setattr avoids uvicorn installing its own handlers.
    setattr(server, "install_signal_handlers", lambda: None)  # noqa: B010

    # Bind first. Only after a successful listen do we hand the socket to
    # uvicorn, whose lifespan then marks the run ready and emits READY=1.
    sock = _make_listen_socket(config.server.bind_host, config.server.bind_port)

    loop = asyncio.get_running_loop()
    for sig, name in ((signal.SIGTERM, "SIGTERM"), (signal.SIGINT, "SIGINT")):
        loop.add_signal_handler(sig, _on_signal, state, server, name)

    try:
        await server.serve(sockets=[sock])
    finally:
        sock.close()


def main() -> int:
    configure_logging("INFO", None)
    log("coordinator_starting", subsystem=_SUB, msg="process starting")

    try:
        config = load_config()
    except ConfigError as exc:
        log(
            "config_invalid",
            subsystem="config",
            level="ERROR",
            msg=str(exc),
            err_type="ConfigError",
            exit_code=EXIT_CONFIG,
        )
        return EXIT_CONFIG

    configure_logging(config.logging.level, config.logging.file)
    log(
        "config_validated",
        subsystem="config",
        msg="configuration valid",
        config_path=resolve_config_path(),
    )

    # M5: load the required model-provider API key(s) via systemd credentials (A1)
    # BEFORE bootstrap, so a missing required secret maps to exit 78 here (the
    # ConfigError path) rather than surfacing later as an uncaught fatal. No
    # provider is contacted; the key is only read into memory.
    #
    # M9: the UI session key (CSRF HMAC) is a required system secret from M9 on —
    # auth is unconditional (docs/03 § Public API). Load it here too so a missing
    # secret is a clean exit 78, never an unauthenticated or half-started server.
    # M10: the Telegram bot token and webhook HMAC key are required system secrets when
    # their feature is enabled (docs/04 § System secrets) — a missing one is a clean
    # exit 78 here, never a half-started or silently-disabled integration.
    api_keys: dict[str, str] = {}
    telegram_bot_token: str | None = None
    webhook_hmac_key: str | None = None
    try:
        if config.models is not None:
            api_keys = load_model_api_keys(config.models)
        ui_session_key = require_credential("ui_session_key")
        if config.telegram is not None and config.telegram.enabled:
            telegram_bot_token = require_credential("telegram_bot_token")
        if config.webhook is not None and config.webhook.enabled:
            webhook_hmac_key = require_credential("webhook_hmac_key")
    except ConfigError as exc:
        log(
            "config_invalid",
            subsystem="config",
            level="ERROR",
            msg=str(exc),
            err_type="ConfigError",
            exit_code=EXIT_CONFIG,
        )
        return EXIT_CONFIG

    try:
        state = bootstrap(config)
    except (DatabaseError, MigrationError) as exc:
        log(
            "startup_fatal",
            subsystem=_SUB,
            level="ERROR",
            msg=str(exc),
            err_type=type(exc).__name__,
            exit_code=EXIT_FATAL,
        )
        return EXIT_FATAL

    # M5: construct the Model Gateway (no provider is contacted here) and attach it
    # to shared state so /v1/health reflects it and the planner loop can reach it.
    if config.models is not None:
        state.model_gateway = build_gateway(state.db, config.models, api_keys=api_keys)

    try:
        asyncio.run(_serve(state, config, ui_session_key,
                           telegram_bot_token=telegram_bot_token,
                           webhook_hmac_key=webhook_hmac_key))
    except OSError as exc:
        log(
            "startup_fatal",
            subsystem=_SUB,
            level="ERROR",
            msg=f"HTTP bind failed: {exc}",
            err_type=type(exc).__name__,
            exit_code=EXIT_FATAL,
        )
        state.db.close()
        return EXIT_FATAL

    # Clean only if the full graceful-shutdown sequence completed. A lifespan
    # startup/shutdown failure that uvicorn consumed leaves clean_shutdown False.
    return exit_code_for(state)


if __name__ == "__main__":
    raise SystemExit(main())
