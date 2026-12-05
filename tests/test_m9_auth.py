"""M9 authentication: API-token (Bearer) and Web UI session (cookie) auth, the
/v1/health + login exemptions, CSRF on cookie mutations, session expiry and
revocation, and a route-coverage guard that every /v1 route (bar the exemptions)
is protected — so a new route cannot be accidentally exposed.
"""

from __future__ import annotations

from pathlib import Path

from conftest import TEST_API_TOKEN, TEST_UI_SESSION_KEY, auth_headers
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import auth
from app.config import Config
from app.health import AppState
from app.lifecycle import create_app

_EXEMPT = {("GET", "/v1/health"), ("POST", "/v1/session")}


def _config(tmp_path: Path) -> Config:
    return Config.model_validate({
        "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
        "database": {"path": f"{tmp_path}/x.db", "checkpoint_interval_sec": 0},
        "logging": {"file": f"{tmp_path}/x.log"},
        "shutdown": {"http_drain_sec": 1},
        "audit": {"verify_interval_sec": 0},
    })


def _app(state: AppState, tmp_path: Path) -> object:
    return create_app(state, _config(tmp_path), ui_session_key=TEST_UI_SESSION_KEY)


def test_health_is_exempt(bootstrapped_state: AppState, tmp_path: Path) -> None:
    with TestClient(_app(bootstrapped_state, tmp_path)) as c:
        assert c.get("/v1/health").status_code == 200  # no auth header


def test_protected_route_requires_auth(bootstrapped_state: AppState, tmp_path: Path) -> None:
    with TestClient(_app(bootstrapped_state, tmp_path)) as c:
        assert c.get("/v1/status").status_code == 401
        assert c.get("/v1/status", headers=auth_headers()).status_code == 200


def test_bad_bearer_is_rejected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    with TestClient(_app(bootstrapped_state, tmp_path)) as c:
        assert c.get("/v1/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/v1/status", headers={"Authorization": "Basic x"}).status_code == 401


def test_screenshot_route_is_authenticated(bootstrapped_state: AppState, tmp_path: Path) -> None:
    # Previously unauthenticated; from M9 the central middleware protects it.
    with TestClient(_app(bootstrapped_state, tmp_path)) as c:
        r = c.get("/v1/tasks/t1/observations/o1/screenshot")  # no auth
        assert r.status_code == 401


def test_login_logout_and_cookie_auth(bootstrapped_state: AppState, tmp_path: Path) -> None:
    # https base_url so the Secure cookie round-trips in the test client.
    with TestClient(_app(bootstrapped_state, tmp_path), base_url="https://testserver") as c:
        assert c.post("/v1/session", json={"token": "nope"}).status_code == 401
        r = c.post("/v1/session", json={"token": TEST_API_TOKEN})
        assert r.status_code == 200
        assert auth.SESSION_COOKIE in r.cookies
        body = r.json()
        assert body["csrf_token"] and body["display_name"] == "test-operator"
        # Cookie now authenticates a read.
        assert c.get("/v1/status").status_code == 200
        # whoami returns the CSRF token for the SPA to re-bootstrap.
        who = c.get("/v1/session").json()
        assert who["authenticated"] is True and who["csrf_token"] == body["csrf_token"]
        # Logout revokes; the cookie no longer authenticates.
        resp = c.delete("/v1/session", headers={"x-csrf-token": body["csrf_token"]})
        assert resp.status_code == 200
        assert c.get("/v1/status").status_code == 401


def test_cookie_mutation_requires_csrf(bootstrapped_state: AppState, tmp_path: Path) -> None:
    with TestClient(_app(bootstrapped_state, tmp_path), base_url="https://testserver") as c:
        csrf = c.post("/v1/session", json={"token": TEST_API_TOKEN}).json()["csrf_token"]
        # A cookie-authenticated mutation without the CSRF header is refused.
        assert c.post("/v1/audit/verify").status_code == 403
        assert c.post("/v1/audit/verify", headers={"x-csrf-token": "bad"}).status_code == 403
        # With the correct CSRF token it proceeds.
        assert c.post("/v1/audit/verify", headers={"x-csrf-token": csrf}).status_code == 200


def test_bearer_mutation_is_csrf_exempt(bootstrapped_state: AppState, tmp_path: Path) -> None:
    with TestClient(_app(bootstrapped_state, tmp_path)) as c:
        # Bearer carries no ambient browser credential, so no CSRF header is needed.
        assert c.post("/v1/audit/verify", headers=auth_headers()).status_code == 200


def test_session_expiry_and_revocation(bootstrapped_state: AppState, tmp_path: Path) -> None:
    db = bootstrapped_state.db
    s = auth.create_session(db, ui_session_key=TEST_UI_SESSION_KEY)
    assert auth.resolve_session(db, s.raw_token) == s.session_id
    # Expire it in the past -> invalid.
    db.execute("UPDATE ui_sessions SET expires_at='2000-01-01T00:00:00.000Z' WHERE id=?",
               (s.session_id,))
    assert auth.resolve_session(db, s.raw_token) is None
    # A fresh session, then revoke -> invalid.
    s2 = auth.create_session(db, ui_session_key=TEST_UI_SESSION_KEY)
    assert auth.resolve_session(db, s2.raw_token) == s2.session_id
    assert auth.revoke_session(db, s2.raw_token) is True
    assert auth.resolve_session(db, s2.raw_token) is None
    assert auth.revoke_session(db, s2.raw_token) is False  # idempotent


def test_every_v1_route_is_protected(bootstrapped_state: AppState, tmp_path: Path) -> None:
    """Route-coverage guard: hitting any /v1 route without credentials returns
    401, except the two exemptions. The middleware runs before handlers, so a
    missing body/unknown id still 401s first."""
    app = _app(bootstrapped_state, tmp_path)
    checked = 0
    with TestClient(app) as c:
        for route in app.routes:
            if not isinstance(route, APIRoute) or not route.path.startswith("/v1"):
                continue
            path = route.path.replace("{task_id}", "t1").replace("{obs_id}", "o1") \
                .replace("{target_ref}", "r1").replace("{approval_id}", "a1") \
                .replace("{name}", "n1").replace("{token}", "k1")
            for method in route.methods or set():
                if method in ("HEAD", "OPTIONS"):
                    continue
                if (method, route.path) in _EXEMPT:
                    assert c.request(method, path).status_code != 401
                    continue
                r = c.request(method, path)  # no credentials
                assert r.status_code == 401, f"{method} {route.path} unprotected ({r.status_code})"
                checked += 1
    assert checked >= 10  # sanity: the guard actually exercised the surface
