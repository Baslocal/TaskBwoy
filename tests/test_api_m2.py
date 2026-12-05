"""M2 HTTP API via TestClient: routes, status codes, error model."""

from __future__ import annotations

from conftest import auth_headers
from fastapi.testclient import TestClient

from app.config import Config
from app.health import AppState
from app.lifecycle import create_app


def _config(tmp_path: object) -> Config:
    return Config.model_validate(
        {
            "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
            "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
            "logging": {"file": f"{tmp_path}/x.log"},
            "shutdown": {"http_drain_sec": 1},
            "audit": {"verify_interval_sec": 0},
        }
    )


def _client(state: AppState, tmp_path: object) -> TestClient:
    return TestClient(create_app(state, _config(tmp_path)), headers=auth_headers())


def _submit(client: TestClient, key: str = "k1", **over: object) -> dict:  # type: ignore[type-arg]
    body = {
        "title": "t",
        "instructions": "i",
        "source_channel": "api",
        "submission_key": key,
        "targets": ["https://github.com/owner/repo/releases"],
    }
    body.update(over)
    return client.post("/v1/tasks", json=body)  # type: ignore[return-value]


def test_create_list_get(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        r = _submit(client)
        assert r.status_code == 201
        tid = r.json()["id"]
        assert r.json()["state"] == "queued"
        assert client.get("/v1/tasks").json()["tasks"][0]["id"] == tid
        assert client.get(f"/v1/tasks/{tid}").json()["state"] == "queued"
        assert client.get("/v1/tasks/01NOPE").status_code == 404


def test_idempotent_and_conflict(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        a = _submit(client)
        b = _submit(client)  # same key, same body
        assert a.json()["id"] == b.json()["id"]
        assert b.status_code == 200  # idempotent (not 201)
        c = _submit(client, title="DIFFERENT")  # same key, different body
        assert c.status_code == 409
        assert c.json()["error"]["code"] == "duplicate_submission_conflict"


def test_abort_and_idempotent(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        tid = _submit(client).json()["id"]
        r = client.post(f"/v1/tasks/{tid}/abort")
        assert r.status_code == 200 and r.json()["state"] == "aborted"
        assert client.post(f"/v1/tasks/{tid}/abort").status_code == 200  # idempotent


def test_revoke_target(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        task = _submit(client).json()
        ref = next(t["target_ref"] for t in task["targets"] if t["kind"] == "operator_provided")
        r = client.post(f"/v1/tasks/{task['id']}/targets/{ref}/revoke")
        assert r.status_code == 200 and r.json()["revoked_at"] is not None
        assert client.post(f"/v1/tasks/{task['id']}/targets/01NOPE/revoke").status_code == 404


def test_audit_events_and_verify(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        tid = _submit(client).json()["id"]
        client.post(f"/v1/tasks/{tid}/abort")
        events = client.get("/v1/audit/events").json()["events"]
        assert [e["event_type"] for e in events] == [
            "task_created", "target_authorized", "task_state_changed"
        ]
        v = client.post("/v1/audit/verify")
        assert v.status_code == 200 and v.json()["ok"] is True


def test_invalid_body_rejected(bootstrapped_state: AppState, tmp_path) -> None:  # type: ignore[no-untyped-def]
    with _client(bootstrapped_state, tmp_path) as client:
        # missing required fields -> TaskBwoy 400 invalid_request
        r0 = client.post("/v1/tasks", json={"title": "t"})
        assert r0.status_code == 400 and r0.json()["error"]["code"] == "invalid_request"
        # bad target scheme -> domain InvalidRequest 400
        r = _submit(client, key="bad", targets=["ftp://example.com"])
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_request"
