"""CLI argument routing and exit codes (HTTP layer stubbed)."""

from __future__ import annotations

from typing import Any

import pytest

import app.cli as cli


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    recorded: list[tuple[str, str, Any]] = []

    def fake_request(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        recorded.append((method, path, body))
        return 200, {"ok": True}

    monkeypatch.setattr(cli, "_request", fake_request)
    return recorded


def test_task_submit_routing(calls: list[tuple[str, str, Any]]) -> None:
    rc = cli.main([
        "task", "submit", "--title", "T", "--instructions", "I",
        "--submission-key", "k1", "--target", "https://github.com/o/r",
    ])
    assert rc == 0
    method, path, body = calls[0]
    assert method == "POST" and path == "/v1/tasks"
    assert body["submission_key"] == "k1" and body["targets"] == ["https://github.com/o/r"]


def test_task_list_show_abort(calls: list[tuple[str, str, Any]]) -> None:
    cli.main(["task", "list", "--state", "queued", "--limit", "5"])
    cli.main(["task", "show", "01ABC"])
    cli.main(["task", "abort", "01ABC", "--reason", "stop"])
    assert calls[0][:2] == ("GET", "/v1/tasks?limit=5&state_filter=queued")
    assert calls[1][:2] == ("GET", "/v1/tasks/01ABC")
    assert calls[2][0] == "POST" and calls[2][1] == "/v1/tasks/01ABC/abort"
    assert calls[2][2] == {"reason": "stop"}


def test_target_revoke_and_audit_verify(calls: list[tuple[str, str, Any]]) -> None:
    cli.main(["target", "revoke", "01T", "01REF"])
    cli.main(["audit", "verify"])
    assert calls[0][:2] == ("POST", "/v1/tasks/01T/targets/01REF/revoke")
    assert calls[1][:2] == ("POST", "/v1/audit/verify")


def test_nonzero_exit_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_found(*a: Any, **k: Any) -> tuple[int, Any]:
        return 404, {"error": {"code": "task_not_found"}}

    monkeypatch.setattr(cli, "_request", not_found)
    assert cli.main(["task", "show", "01NOPE"]) == 1


def test_approval_list_approve_deny(calls: list[tuple[str, str, Any]]) -> None:
    cli.main(["approval", "list", "--state", "pending"])
    cli.main(["approval", "approve", "ap1", "--note", "ok"])
    cli.main(["approval", "deny", "ap2"])
    assert calls[0][:2] == ("GET", "/v1/approvals?state=pending")
    assert calls[1][0] == "POST" and calls[1][1] == "/v1/approvals/ap1/approve"
    assert calls[1][2] == {"note": "ok"}
    assert calls[2][:2] == ("POST", "/v1/approvals/ap2/deny") and calls[2][2] == {}
