"""M5 logging: the new allowlisted context fields pass through, unknown/secret
context fields are dropped (name only in dropped_fields, never the value), and the
full emitted record — including the free-text msg — is asserted."""

from __future__ import annotations

import json
from pathlib import Path

from app.logging import ALLOWED_CONTEXT_FIELDS, configure_logging, log


def _emit_and_read(tmp_path: Path, **kw: object) -> dict[str, object]:
    logfile = tmp_path / "c.log"
    configure_logging("INFO", str(logfile))
    try:
        log("action_finished", subsystem="gate", msg="action finished", **kw)  # type: ignore[arg-type]
    finally:
        configure_logging("INFO", None)
    lines = [ln for ln in logfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_m5_context_fields_are_allowlisted() -> None:
    for field in ("model_call_id", "action_id", "state_from", "state_to", "reason",
                  "cost_micro_usd"):
        assert field in ALLOWED_CONTEXT_FIELDS


def test_m5_fields_pass_and_secret_context_dropped(tmp_path: Path) -> None:
    rec = _emit_and_read(
        tmp_path,
        action_id="act_1", model_call_id="mc_1", state_from="running", state_to="completed",
        reason="verification_failed", cost_micro_usd=123,
        prompt="SECRET_PROMPT", api_key="sk-SECRET",  # unknown -> dropped
    )
    assert rec["action_id"] == "act_1" and rec["model_call_id"] == "mc_1"
    assert rec["state_from"] == "running" and rec["state_to"] == "completed"
    assert rec["reason"] == "verification_failed" and rec["cost_micro_usd"] == 123
    assert "prompt" not in rec and "api_key" not in rec
    assert set(rec["dropped_fields"]) == {"api_key", "prompt"}  # type: ignore[arg-type]
    # Neither secret VALUE survived anywhere in the record.
    assert "SECRET_PROMPT" not in json.dumps(rec) and "sk-SECRET" not in json.dumps(rec)


def test_full_line_includes_msg_verbatim(tmp_path: Path) -> None:
    # msg is NOT allowlist-filtered; the secrecy guarantee relies on callers never
    # putting prompt/completion/secret text in msg. The record carries it verbatim.
    rec = _emit_and_read(tmp_path, action_id="act_2")
    assert rec["msg"] == "action finished"
    assert rec["event"] == "action_finished" and rec["subsystem"] == "gate"
