"""M10 signed iOS Shortcut webhook: HMAC signature, ±timestamp window, durable nonce
replay protection accepted atomically with the task, malformed/profile rejections,
lockdown refusal, the auth-middleware exemption (only this route), and that every other
/v1 route still requires operator auth.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from conftest import TEST_UI_SESSION_KEY, auth_headers
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import lockdown
from app.clock import iso_of, utcnow
from app.config import BudgetConfig, Config
from app.errors import InvalidRequest, WebhookReplay
from app.health import AppState
from app.lifecycle import create_app
from app.tasks import TaskService, TaskSubmission
from app.webhook import _MAX_BODY_BYTES, _read_capped_body

HMAC_KEY = "test-webhook-hmac-key-0123456789"


def _config(tmp_path: Path, *, enabled: bool = True) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "shutdown": {"http_drain_sec": 1},
        "audit": {"verify_interval_sec": 0},
        "webhook": {"enabled": enabled},
    })


def _client(state: AppState, tmp_path: Path, *, enabled: bool = True,
            with_key: bool = True) -> TestClient:
    app = create_app(
        state, _config(tmp_path, enabled=enabled),
        ui_session_key=TEST_UI_SESSION_KEY,
        webhook_hmac_key=(HMAC_KEY if with_key else None))
    return TestClient(app)  # NOTE: no default auth header — the webhook needs none


def _sign(body: bytes) -> str:
    return "v1=" + hmac.new(HMAC_KEY.encode(), body, hashlib.sha256).hexdigest()


def _payload(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "title": "Check release notes",
        "instructions": "Summarize the latest release.",
        "targets": [{"url": "https://github.com/owner/repo/releases", "label": "releases"}],
        "nonce": "nonce-abc-123",
        "ts": iso_of(utcnow()),
    }
    base.update(over)
    return base


def _post(client: TestClient, payload: dict[str, object], *, sign: bool = True,
          sig: str | None = None):  # type: ignore[no-untyped-def]
    body = json.dumps(payload).encode()
    headers = {"content-type": "application/json"}
    if sig is not None:
        headers["X-Taskbwoy-Signature"] = sig
    elif sign:
        headers["X-Taskbwoy-Signature"] = _sign(body)
    return client.post("/v1/webhook/shortcut", content=body, headers=headers)


def test_valid_webhook_creates_task(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload())
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["source_channel"] == "webhook"
    assert body["submission_key"] == "nonce-abc-123"
    assert [t["origin"] for t in body["targets"]] == ["https://github.com"]
    # The nonce is recorded for replay protection.
    assert bootstrapped_state.db.query_one(
        "SELECT 1 FROM webhook_nonces WHERE nonce='nonce-abc-123'") is not None


def test_missing_signature_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(), sign=False)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "webhook_signature_invalid"


def test_wrong_signature_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(), sig="v1=" + "0" * 64)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "webhook_signature_invalid"
    # A rejected request creates no task.
    assert bootstrapped_state.db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE source_channel='webhook'")["n"] == 0


def test_stale_timestamp_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    from datetime import timedelta
    stale = iso_of(utcnow() - timedelta(hours=1))
    r = _post(client, _payload(ts=stale))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "webhook_timestamp_invalid"


def test_future_timestamp_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    from datetime import timedelta
    future = iso_of(utcnow() + timedelta(minutes=5))  # well beyond the ±60 s window
    r = _post(client, _payload(ts=future))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "webhook_timestamp_invalid"


def test_timestamp_within_window_accepted(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    from datetime import timedelta
    recent = iso_of(utcnow() - timedelta(seconds=30))  # inside ±60 s
    r = _post(client, _payload(ts=recent))
    assert r.status_code == 201, r.text


def test_malformed_timestamp_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(ts="not-a-timestamp"))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "webhook_timestamp_invalid"


def test_malformed_json_rejected_after_valid_signature(
    bootstrapped_state: AppState, tmp_path: Path,
) -> None:
    client = _client(bootstrapped_state, tmp_path)
    body = b"{ not valid json"
    r = client.post("/v1/webhook/shortcut", content=body,
                    headers={"X-Taskbwoy-Signature": _sign(body)})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"


def test_profile_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(profile="work"))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"


def test_replay_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path)
    assert _post(client, _payload()).status_code == 201
    r2 = _post(client, _payload())  # same nonce
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "webhook_replay"
    # Exactly one task for that nonce (no duplicate).
    assert bootstrapped_state.db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE submission_key='nonce-abc-123'")["n"] == 1


def test_rejection_leaves_no_nonce_and_no_task(
    bootstrapped_state: AppState, tmp_path: Path,
) -> None:
    # A submission with no targets (and no system targets) is rejected by Intake
    # BEFORE the nonce/task transaction — so it leaves neither an accepted nonce nor a
    # task: the atomic accept-nonce-with-task contract never half-commits.
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(nonce="nonce-empty", targets=[]))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "no_targets"
    db = bootstrapped_state.db
    assert db.query_one("SELECT 1 FROM webhook_nonces WHERE nonce='nonce-empty'") is None
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE submission_key='nonce-empty'")["n"] == 0


def test_nonce_accept_and_task_are_atomic(bootstrapped_state: AppState) -> None:
    # Drive the in-transaction guard directly: a task already holds this
    # (source_channel='webhook', submission_key=nonce), but there is NO nonce row yet
    # (e.g. created via a different path). create_webhook inserts the nonce, then the
    # task INSERT violates the UNIQUE(source_channel, submission_key) — the whole
    # transaction rolls back. The result must be a replay rejection AND the just-inserted
    # nonce must be rolled back (no accepted-nonce-without-task), with exactly one task.
    db = bootstrapped_state.db
    service = TaskService(db, BudgetConfig(), [])
    service.create(TaskSubmission(
        title="pre", instructions="i", source_channel="webhook", submission_key="race-nonce",
        targets=["https://example.com/"]))
    assert db.query_one("SELECT 1 FROM webhook_nonces WHERE nonce='race-nonce'") is None

    sub = TaskSubmission(
        title="dup", instructions="i", source_channel="webhook", submission_key="race-nonce",
        targets=["https://example.com/"])
    with pytest.raises(WebhookReplay):
        service.create_webhook(sub, nonce="race-nonce", nonce_ttl_sec=300)
    # Atomic rollback: the nonce the transaction tried to accept is NOT left behind...
    assert db.query_one("SELECT 1 FROM webhook_nonces WHERE nonce='race-nonce'") is None
    # ...and there is still exactly one task for that key (no duplicate).
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE source_channel='webhook' "
        "AND submission_key='race-nonce'")["n"] == 1


def test_service_level_replay_rejected(bootstrapped_state: AppState) -> None:
    # The durable nonce is the one-use guard: a second create_webhook with the same
    # nonce is a WebhookReplay, and only one task exists.
    db = bootstrapped_state.db
    service = TaskService(db, BudgetConfig(), [])
    sub = TaskSubmission(
        title="t", instructions="i", source_channel="webhook", submission_key="one-use",
        targets=["https://example.com/"])
    service.create_webhook(sub, nonce="one-use", nonce_ttl_sec=300)
    with pytest.raises(WebhookReplay):
        service.create_webhook(sub, nonce="one-use", nonce_ttl_sec=300)
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE submission_key='one-use'")["n"] == 1


def test_lockdown_refuses_webhook_intake(bootstrapped_state: AppState, tmp_path: Path) -> None:
    lockdown.set_lockdown(bootstrapped_state.db, locked=True, reason="z", actor="operator")
    client = _client(bootstrapped_state, tmp_path)
    r = _post(client, _payload(nonce="nonce-locked"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "locked_down"
    # No nonce accepted while locked.
    assert bootstrapped_state.db.query_one(
        "SELECT 1 FROM webhook_nonces WHERE nonce='nonce-locked'") is None


def test_webhook_exempt_but_other_routes_still_require_auth(
    bootstrapped_state: AppState, tmp_path: Path,
) -> None:
    client = _client(bootstrapped_state, tmp_path)
    # The webhook is reachable with NO operator token (HMAC only).
    assert _post(client, _payload(nonce="n-exempt")).status_code == 201
    # Every other /v1 route still requires auth — the exemption is this one route only.
    assert client.get("/v1/tasks").status_code == 401
    assert client.get("/v1/status").status_code == 401
    # And with a token the normal API still works.
    assert client.get("/v1/tasks", headers=auth_headers()).status_code == 200


def test_disabled_webhook_not_served(bootstrapped_state: AppState, tmp_path: Path) -> None:
    client = _client(bootstrapped_state, tmp_path, enabled=False)
    r = _post(client, _payload())
    assert r.status_code == 404  # route not registered when disabled


# -- request-size enforcement ---------------------------------------------------


def test_oversized_body_with_content_length_rejected(
    bootstrapped_state: AppState, tmp_path: Path,
) -> None:
    # An honest client sends a (correctly) declared oversized Content-Length. The route
    # rejects it, and — critically — creates NO nonce and NO task.
    client = _client(bootstrapped_state, tmp_path)
    payload = _payload(nonce="nonce-big", instructions="x" * (_MAX_BODY_BYTES + 4096))
    body = json.dumps(payload).encode()
    assert len(body) > _MAX_BODY_BYTES
    r = client.post("/v1/webhook/shortcut", content=body,
                    headers={"content-type": "application/json",
                             "X-Taskbwoy-Signature": _sign(body)})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"
    db = bootstrapped_state.db
    assert db.query_one("SELECT 1 FROM webhook_nonces WHERE nonce='nonce-big'") is None
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE submission_key='nonce-big'")["n"] == 0


def _streaming_request(chunks: list[bytes], *, content_length: str | None = None) -> Request:
    """A minimal Starlette ``Request`` that streams ``chunks`` via its receive channel,
    with NO Content-Length header unless given — so the body cap is exercised purely on
    the stream, the way a chunked request (which carries no Content-Length) arrives."""
    headers: list[tuple[bytes, bytes]] = []
    if content_length is not None:
        headers.append((b"content-length", content_length.encode()))
    scope = {"type": "http", "method": "POST", "path": "/v1/webhook/shortcut",
             "headers": headers, "query_string": b""}
    state = {"i": 0}

    async def receive() -> dict[str, object]:
        i = state["i"]
        if i < len(chunks):
            state["i"] += 1
            return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)  # type: ignore[arg-type]


async def test_oversized_body_without_content_length_rejected() -> None:
    # No Content-Length header (as on a chunked transfer); the body streams in chunks that
    # exceed the cap. The read must abort DURING consumption — before the whole body is
    # buffered — so an unauthenticated client cannot force unbounded buffering ahead of
    # HMAC verification. (The 100 KB total overshoots the 64 KB cap partway through.)
    chunks = [b"x" * 20000 for _ in range(5)]
    req = _streaming_request(chunks)
    with pytest.raises(InvalidRequest, match="too large"):
        await _read_capped_body(req, _MAX_BODY_BYTES)


async def test_body_within_limit_is_read_whole() -> None:
    # A body within the cap is returned verbatim (the exact raw bytes later HMAC'd).
    req = _streaming_request([b"hello ", b"world"])
    assert await _read_capped_body(req, _MAX_BODY_BYTES) == b"hello world"
