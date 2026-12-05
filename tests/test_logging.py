"""Structured logging allowlist and JSON shape."""

from __future__ import annotations

import json
from pathlib import Path

from app.logging import configure_logging, log


def _read_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_allowed_field_is_kept(tmp_path: Path) -> None:
    logfile = tmp_path / "log.jsonl"
    configure_logging("INFO", str(logfile))
    log("x", subsystem="coordinator", msg="hello", service_run_id="01ABC")
    record = _read_lines(logfile)[0]
    assert record["event"] == "x"
    assert record["subsystem"] == "coordinator"
    assert record["service_run_id"] == "01ABC"
    assert {"ts", "level", "event", "subsystem", "msg"} <= set(record)


def test_unknown_and_secret_fields_dropped(tmp_path: Path) -> None:
    logfile = tmp_path / "log.jsonl"
    configure_logging("INFO", str(logfile))
    log(
        "x",
        subsystem="coordinator",
        msg="hello",
        password="hunter2",  # secret-looking, not allowlisted
        api_token="abc123",
        arbitrary="value",
    )
    record = _read_lines(logfile)[0]
    assert "password" not in record
    assert "api_token" not in record
    assert "arbitrary" not in record
    assert record["dropped_fields"] == ["api_token", "arbitrary", "password"]
    # The secret value appears nowhere in the serialized line.
    assert "hunter2" not in logfile.read_text(encoding="utf-8")


def test_levels_filtered(tmp_path: Path) -> None:
    logfile = tmp_path / "log.jsonl"
    configure_logging("WARNING", str(logfile))
    log("info_event", subsystem="coordinator", msg="quiet", level="INFO")
    log("warn_event", subsystem="coordinator", msg="loud", level="WARNING")
    events = [r["event"] for r in _read_lines(logfile)]
    assert events == ["warn_event"]


def test_reconfigure_is_idempotent(tmp_path: Path) -> None:
    first = tmp_path / "a.jsonl"
    second = tmp_path / "b.jsonl"
    configure_logging("INFO", str(first))
    configure_logging("INFO", str(second))
    log("x", subsystem="coordinator", msg="only in b")
    # No duplicate handlers: the first file receives nothing after reconfigure.
    assert not first.read_text(encoding="utf-8").strip()
    assert len(_read_lines(second)) == 1
