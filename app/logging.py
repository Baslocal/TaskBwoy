"""Structured JSON operational logging with a strict field allowlist.

One JSON object per line. Only allowlisted context fields are emitted; any other
key (including anything secret-looking) is dropped and counted, never logged.
This is operational logging only — it is not the consequential audit chain,
which does not exist in M1.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

from .clock import utcnow_iso

# The only context fields permitted beyond the fixed envelope. Everything else
# is discarded before serialization.
ALLOWED_CONTEXT_FIELDS: frozenset[str] = frozenset(
    {
        "service_run_id",
        "schema_version",
        "migration_version",
        "migration_name",
        "pending_count",
        "backup_path",
        "config_path",
        "db_path",
        "bind_host",
        "bind_port",
        "signal",
        "exit_code",
        "duration_ms",
        "previous_run_unclean",
        "previous_run_id",
        "err_type",
        "err_code",
        "dropped_fields",
        # Operational correlation identifiers (04 § Structured Operational Logging).
        # Non-secret ULIDs; used from M3/M4 runner-lifecycle log lines.
        "task_id",
        "runner_session_id",
        # M5 planner-loop correlation + accounting (04 § Structured Operational
        # Logging). All non-secret: ULIDs, state tokens, integer micro-USD cost,
        # and machine reason tokens. Prompt/completion text and API keys are NEVER
        # logged — not here and not in the free-text `msg` field.
        "model_call_id",
        "action_id",
        "state_from",
        "state_to",
        "reason",
        "cost_micro_usd",
    }
)

_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}

_logger = logging.getLogger("taskbwoy")


class _JsonLineHandler(logging.Handler):
    """Serializes each record's pre-built payload dict to one JSON line."""

    def __init__(self, stream: Any) -> None:
        super().__init__()
        self._stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        payload = getattr(record, "payload", None)
        if payload is None:  # pragma: no cover - defensive
            payload = {"ts": utcnow_iso(), "level": record.levelname, "msg": record.getMessage()}
        line = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        self._stream.write(line + "\n")
        self._stream.flush()


def configure_logging(level: str, file_path: str | None) -> None:
    """Install JSON handlers on stdout and, if given, a file. Idempotent."""
    _logger.setLevel(_LEVELS.get(level, logging.INFO))
    _logger.propagate = False
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        handler.close()
    _logger.addHandler(_JsonLineHandler(sys.stdout))
    if file_path:
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _logger.addHandler(_JsonLineHandler(path.open("a", encoding="utf-8")))


def _filter_context(context: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in context.items():
        if key in ALLOWED_CONTEXT_FIELDS:
            kept[key] = value
        else:
            dropped.append(key)
    return kept, sorted(dropped)


def log(
    event: str,
    *,
    subsystem: str,
    msg: str,
    level: str = "INFO",
    **context: Any,
) -> None:
    """Emit one structured operational log record.

    Unknown context keys are dropped (their names, not values, are recorded in
    ``dropped_fields``) so a stray secret-bearing field can never be logged.
    """
    kept, dropped = _filter_context(context)
    payload: dict[str, Any] = {
        "ts": utcnow_iso(),
        "level": level,
        "event": event,
        "subsystem": subsystem,
        "msg": msg,
    }
    payload.update(kept)
    if dropped:
        payload["dropped_fields"] = dropped
    _logger.log(_LEVELS.get(level, logging.INFO), msg, extra={"payload": payload})
