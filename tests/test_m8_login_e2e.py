"""M8 local-site credential login (docs/06): end-to-end login against a LOCAL
fixture site using the real Credential Broker, the real per-runner Injector, and
real Chromium — authorized credential use, Injector redemption, browser filling,
form submission, and observable login success. Also covers the frozen
wrong-origin Injector refusal and the executor-observation-frame leakage sink.

Requires Playwright + Chromium (skips where absent — the authoritative run is any
environment that actually has them). The fixture login page NEVER displays the
credential values, so any occurrence of a filled value in an observation frame is
an unambiguous leak, not a page echo. No model-provider calls; no containers — it
exercises the existing executor integration boundary with the real Injector/Broker
code, connecting the Injector to the executor's Chromium over the pod-local CDP
port exactly as production does.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "runner"))
import browser  # noqa: E402
import injector  # noqa: E402
from fixture_site import fixture_server  # noqa: E402

from broker.grants import GrantTable  # noqa: E402
from broker.server import BrokerCore, _Server  # noqa: E402
from broker.store import CredentialStore, new_store_key  # noqa: E402


def _ref(obs: dict, **kw: object) -> str | None:
    for e in obs["elements"]:
        if all(e.get(k) == v for k, v in kw.items()):
            return e["ref"]
    return None


class _Broker:
    """A real Broker redemption endpoint over the actual store + grant table."""

    def __init__(self, tmp: Path) -> None:
        self.store = CredentialStore(tmp / "store.sb", new_store_key())
        self.store.open()
        self.grants = GrantTable(self.store)
        self._srv = _Server(str(tmp / "redeem.sock"), BrokerCore(self.store, self.grants),
                            redemption=True, gid=None)
        self.redeem_sock = str(tmp / "redeem.sock")
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    def put(self, kind: str, value: str) -> str:
        bk = f"bk_{secrets.token_hex(6)}"
        self.store.store(bk, kind, value)
        return bk

    def issue(self, bk: str, *, session: str, origin: str, ttl: int = 30) -> str:
        gid, _exp = self.grants.issue(broker_key=bk, task_id="t", runner_session_id=session,
                                      origin=origin, ttl_sec=ttl)
        return gid

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
async def executor():  # type: ignore[no-untyped-def]
    ex = browser.BrowserExecutor()
    try:
        await ex.start()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium unavailable in this environment: {exc}")
    try:
        yield ex
    finally:
        await ex.shutdown()


async def test_local_site_credential_login_succeeds_and_no_leak(
    executor, tmp_path, monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    ex = executor
    user_val = "USR-" + secrets.token_hex(12)
    pw_val = "PWD-" + secrets.token_hex(12)
    broker = _Broker(tmp_path)
    monkeypatch.setattr(injector, "REDEEM_SOCK", broker.redeem_sock)
    monkeypatch.setattr(injector, "SESSION_ID", "sess-1")
    frames: list[dict] = []
    try:
        with fixture_server(login_user=user_val, login_pw=pw_val) as base:
            origin = base  # http://127.0.0.1:<port>
            r = await ex.execute({"type": "navigate", "url": base + "/login"}, 15)
            assert r["status"] == "succeeded"
            obs = r["observation"]
            frames.append(obs)
            user_ref = _ref(obs, tag="input", name="username")
            pw_ref = _ref(obs, tag="input", name="password")
            assert user_ref and pw_ref
            # issue one-use grants bound to the live page origin; the Injector redeems
            # from the real Broker and fills over the pod-local CDP port.
            uk, pk = broker.put("username", user_val), broker.put("password", pw_val)
            g_user = broker.issue(uk, session="sess-1", origin=origin)
            g_pw = broker.issue(pk, session="sess-1", origin=origin)
            fu = await asyncio.to_thread(injector._do_fill, g_user, user_ref)
            fp = await asyncio.to_thread(injector._do_fill, g_pw, pw_ref)
            assert fu["status"] == "filled" and fp["status"] == "filled"
            # post-fill observation frame (re-observe reassigns refs; find submit here)
            obs2 = await ex.observe()
            frames.append(obs2)
            submit_ref = _ref(obs2, tag="button")
            assert submit_ref
            # submit: the form POSTs the filled credentials; the fixture validates them
            # (success ONLY on an exact match), proving login with the stored values.
            r = await ex.execute({"type": "click", "element": submit_ref}, 15)
            assert r["status"] == "succeeded"
            success = await ex.observe()
            frames.append(success)
            blob_s = json.dumps(success)
            assert "LOGIN_OK" in blob_s and "LOGIN_FAILED" not in blob_s
    finally:
        broker.close()
    # Executor-frame leakage sink (randomized values; the fixture never echoes them):
    # no filled credential value appears in ANY executor observation frame.
    blob = json.dumps(frames)
    assert user_val not in blob, "username leaked into an executor observation frame"
    assert pw_val not in blob, "password leaked into an executor observation frame"
    # and no element frame carries a captured value at all (the repaired capture path)
    assert all(e.get("value") is None for f in frames for e in f.get("elements", []))


async def test_injector_refuses_wrong_origin_grant(
    executor, tmp_path, monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    ex = executor
    pw_val = "PWD-" + secrets.token_hex(12)
    broker = _Broker(tmp_path)
    monkeypatch.setattr(injector, "REDEEM_SOCK", broker.redeem_sock)
    monkeypatch.setattr(injector, "SESSION_ID", "sess-2")
    try:
        with fixture_server(login_user="u", login_pw=pw_val) as base:
            r = await ex.execute({"type": "navigate", "url": base + "/login"}, 15)
            obs = r["observation"]
            pw_ref = _ref(obs, tag="input", name="password")
            submit_ref = _ref(obs, tag="button")
            pk = broker.put("password", pw_val)
            # grant bound to a DIFFERENT origin than the live page
            g_bad = broker.issue(pk, session="sess-2", origin="https://attacker.example")
            res = await asyncio.to_thread(injector._do_fill, g_bad, pw_ref)
            assert res["status"] == "fill_failed" and res["error_code"] == "origin_mismatch"
            # the password field was NOT filled -> submit fails the fixture's check
            r = await ex.execute({"type": "click", "element": submit_ref}, 15)
            assert "LOGIN_FAILED" in json.dumps(await ex.observe())
            # the grant is spent on redemption (one-use): a second attempt is refused
            res2 = await asyncio.to_thread(injector._do_fill, g_bad, pw_ref)
            assert res2["status"] == "fill_failed" and res2["error_code"] == "consumed"
    finally:
        broker.close()
