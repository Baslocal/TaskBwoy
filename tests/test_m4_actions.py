"""M4 browser-action integration suite (real Chromium).

Drives the executor's nine typed actions, the element-ref model, stale-ref
rejection, password masking, and redirect final-URL against a loopback fixture
site (docs/03 § 23 — isolation not under test here). Requires Playwright +
Chromium, so it SKIPS where they are absent (e.g. the Coordinator CI env); the
authoritative run is the Debian 12 host acceptance. Imports the runner's
``BrowserExecutor`` directly (no container), launching Chromium however the test
host allows.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.async_api")

# The browser executor lives in runner/, not the app package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "runner"))
import browser  # noqa: E402
from fixture_site import SENTINEL_PASSWORD, fixture_server  # noqa: E402
from playwright.async_api import Error as PlaywrightError  # noqa: E402


def _ref(obs: dict, **kw: object) -> str | None:
    for e in obs["elements"]:
        if all(e.get(k) == v for k, v in kw.items()):
            return e["ref"]
    return None


@pytest.fixture
async def executor():  # type: ignore[no-untyped-def]
    ex = browser.BrowserExecutor()
    try:
        await ex.start()
    except (PlaywrightError, Exception) as exc:  # noqa: BLE001
        pytest.skip(f"Chromium unavailable in this environment: {exc}")
    try:
        yield ex
    finally:
        await ex.shutdown()


async def test_nine_actions_and_refs(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        # navigate
        r = await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        assert r["status"] == "succeeded" and r["final_url"].endswith("/index")
        obs = r["observation"]
        # click a link ref -> /next
        r = await ex.execute({"type": "click", "element": _ref(obs, tag="a", text="Go Next")}, 15)
        assert r["status"] == "succeeded" and r["final_url"].endswith("/next")
        # back to index; type into text field
        await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        obs = await ex.observe()
        r = await ex.execute({"type": "type", "element": _ref(obs, tag="input", name="q"),
                              "text": "hello", "submit": False}, 15)
        assert r["status"] == "succeeded"
        # select_option
        obs = await ex.observe()
        r = await ex.execute({"type": "select_option",
                              "element": _ref(obs, tag="select", name="sel"), "value": "b"}, 15)
        assert r["status"] == "succeeded"
        # press_key (no timeout kwarg regression)
        r = await ex.execute({"type": "press_key", "key": "Enter"}, 15)
        assert r["status"] == "succeeded", r
        # scroll
        r = await ex.execute({"type": "scroll", "direction": "down"}, 15)
        assert r["status"] == "succeeded"
        # wait_for
        r = await ex.execute(
            {"type": "wait_for", "condition": "network_idle", "timeout_sec": 5}, 15)
        assert r["status"] == "succeeded"
        # extract from an interactable element (refs are interactable-only)
        obs = await ex.observe()
        r = await ex.execute({"type": "extract",
                              "element": _ref(obs, tag="a", text="EXTRACT_ME_TEXT")}, 15)
        assert r["status"] == "succeeded" and "EXTRACT_ME_TEXT" in r["result"]["text"]
        # download: size-capped content forwarded
        obs = await ex.observe()
        r = await ex.execute(
            {"type": "download", "element": _ref(obs, tag="a", text="Download")}, 15)
        assert r["status"] == "succeeded"
        assert base64.b64decode(r["result"]["content_b64"]).startswith(b"DOWNLOAD_CONTENT")


async def test_stale_ref_rejected(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        r = await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        stale = _ref(r["observation"], tag="a", text="Go Next")
        # a NEW observation invalidates the prior ref map (observation-scoped refs)
        await ex.observe()
        r = await ex.execute({"type": "click", "element": stale}, 15)
        assert r["status"] == "failed" and r["error_code"] == "element_not_found"


async def test_unknown_ref_fails_closed(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        r = await ex.execute({"type": "click", "element": "o999-e999"}, 15)
        assert r["status"] == "failed" and r["error_code"] == "element_not_found"


async def test_password_value_never_observed(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        obs = await ex.observe()
        await ex.execute({"type": "type", "element": _ref(obs, tag="input", name="pw"),
                          "text": SENTINEL_PASSWORD}, 15)
        obs2 = await ex.observe()
        import json
        assert SENTINEL_PASSWORD not in json.dumps(obs2)
        pw = next(e for e in obs2["elements"] if e.get("is_password"))
        assert pw["value"] is None


async def test_nonpassword_field_value_never_observed(executor) -> None:  # type: ignore[no-untyped-def]
    # M8 regression (credential opacity): a NON-password field value — e.g. a filled
    # username/secret_text credential — must not appear in an executor observation
    # message either. The executor captures no live field value for any field.
    ex = executor
    with fixture_server() as base:
        await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        obs = await ex.observe()
        secret = "USERLIKE-SENTINEL-7q2x"
        await ex.execute({"type": "type", "element": _ref(obs, tag="input", name="q"),
                          "text": secret}, 15)
        obs2 = await ex.observe()
        import json
        assert secret not in json.dumps(obs2)
        assert all(e.get("value") is None for e in obs2["elements"])


async def test_redirect_final_url(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        r = await ex.execute({"type": "navigate", "url": base + "/redirect"}, 15)
        assert r["status"] == "succeeded" and r["final_url"].endswith("/next")


async def test_unknown_action_fails_closed(executor) -> None:  # type: ignore[no-untyped-def]
    ex = executor
    with fixture_server() as base:
        await ex.execute({"type": "navigate", "url": base + "/index"}, 15)
        r = await ex.execute({"type": "frobnicate"}, 15)
        assert r["status"] == "failed" and r["error_code"] == "unknown_action"
