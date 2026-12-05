"""M5 [models] configuration validation: strict shape, route/purpose resolution,
route-level send_screenshots, and bounded retry knobs."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import ModelPurposes, ModelsConfig, load_config
from app.errors import ConfigError

_BASE = """
[server]
bind_host = "127.0.0.1"
bind_port = 8080
[database]
path = "/tmp/x.db"
[logging]
file = "/tmp/x.log"
"""

_MODELS = """
[models]
max_attempts = 2
max_invalid_output_retries = 1
[models.routes.default]
send_screenshots = false
entries = [ { provider = "anthropic", model = "m-plan", max_call_cost_micro_usd = 200000 } ]
[models.routes.verify]
send_screenshots = false
entries = [ { provider = "anthropic", model = "m-verify", max_call_cost_micro_usd = 50000 } ]
[models.purposes]
planner = "default"
verifier = "verify"
"""


def _write(tmp_path: Path, body: str) -> str:
    p = tmp_path / "taskbwoy.toml"
    p.write_text(body, encoding="utf-8")
    return str(p)


def test_models_absent_is_valid_and_none(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, _BASE))
    assert cfg.models is None  # planner feature simply not enabled


def test_models_valid(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, _BASE + _MODELS))
    assert cfg.models is not None
    assert cfg.models.max_attempts == 2 and cfg.models.max_invalid_output_retries == 1
    assert set(cfg.models.routes) == {"default", "verify"}
    assert cfg.models.routes["default"].send_screenshots is False
    assert cfg.models.routes["verify"].send_screenshots is False
    assert cfg.models.purposes.planner == "default"
    assert cfg.models.routes["default"].entries[0].max_call_cost_micro_usd == 200000


def test_defaults_for_retry_knobs(tmp_path: Path) -> None:
    body = _BASE + (
        '\n[models.routes.default]\nentries = [ { provider = "a", model = "m", '
        "max_call_cost_micro_usd = 1 } ]\n"
        "[models.purposes]\nplanner='default'\nverifier='default'\n"
    )
    cfg = load_config(_write(tmp_path, body))
    assert cfg.models is not None
    assert cfg.models.max_attempts == 3 and cfg.models.max_invalid_output_retries == 2
    assert cfg.models.routes["default"].send_screenshots is False  # default off (A5)


def test_purpose_names_unknown_route_rejected(tmp_path: Path) -> None:
    body = _BASE + _MODELS.replace('verifier = "verify"', 'verifier = "nope"')
    with pytest.raises(ConfigError, match="names a route not defined"):
        load_config(_write(tmp_path, body))


def test_route_send_screenshots_true_rejected(tmp_path: Path) -> None:
    # M5 fix #7: route-level send_screenshots=true is explicitly refused (not a
    # silent no-op). Functional screenshot disclosure is a deferred operator scope.
    body = _BASE + _MODELS.replace(
        "[models.routes.default]\nsend_screenshots = false",
        "[models.routes.default]\nsend_screenshots = true")
    with pytest.raises(ConfigError, match="not supported in M5|send_screenshots"):
        load_config(_write(tmp_path, body))


def test_entry_send_screenshots_rejected(tmp_path: Path) -> None:
    # send_screenshots is route-level only (A5); an entry-level key is an unknown
    # field under extra='forbid'.
    body = _BASE + _MODELS.replace(
        'max_call_cost_micro_usd = 200000 }',
        'max_call_cost_micro_usd = 200000, send_screenshots = true }')
    with pytest.raises(ConfigError, match="not permitted|forbidden"):
        load_config(_write(tmp_path, body))


def test_empty_route_entries_rejected(tmp_path: Path) -> None:
    body = _BASE + (
        "\n[models.routes.default]\nentries = []\n"
        "[models.purposes]\nplanner='default'\nverifier='default'\n")
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, body))


def test_no_routes_rejected() -> None:
    with pytest.raises(ValidationError, match="at least one route"):
        ModelsConfig(routes={}, purposes=ModelPurposes(planner="d", verifier="d"))


def test_unknown_models_key_rejected(tmp_path: Path) -> None:
    body = _BASE + _MODELS.replace("max_attempts = 2", "max_attempts = 2\nmystery = 1")
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, body))
