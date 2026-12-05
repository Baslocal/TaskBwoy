"""M10 config: the optional [telegram] and [webhook] sections, their validation,
and their default-off / disabled semantics."""

from __future__ import annotations

import pytest

from app.config import Config, TelegramConfig, WebhookConfig

_BASE = {
    "server": {"bind_host": "127.0.0.1", "bind_port": 8080},
    "database": {"path": "/tmp/x.db"},
    "logging": {"file": "/tmp/x.log"},
}


def _cfg(**extra: object) -> Config:
    return Config.model_validate({**_BASE, **extra})


def test_sections_absent_by_default() -> None:
    cfg = _cfg()
    assert cfg.telegram is None and cfg.webhook is None


def test_telegram_defaults_enabled() -> None:
    cfg = _cfg(telegram={"web_base_url": "https://taskbwoy.lan"})
    assert cfg.telegram is not None
    assert cfg.telegram.enabled is True
    assert cfg.telegram.poll_timeout_sec == 30
    assert cfg.telegram.web_base_url == "https://taskbwoy.lan"


def test_telegram_enabled_requires_web_base_url() -> None:
    # docs/05 §15: an enabled Telegram integration must emit a clickable Web UI link in
    # the /task reply and beside approval context, so web_base_url is REQUIRED when
    # enabled (fail-closed — no silent degradation to a non-clickable relative path).
    with pytest.raises(ValueError, match="web_base_url is required"):
        _cfg(telegram={})  # enabled defaults True, no base URL
    with pytest.raises(ValueError, match="web_base_url is required"):
        TelegramConfig(enabled=True)


def test_telegram_can_be_disabled() -> None:
    # Disabled → no worker starts and no link is ever emitted, so web_base_url may be
    # omitted (the enabled-requires-url rule does not apply).
    cfg = _cfg(telegram={"enabled": False})
    assert cfg.telegram is not None and cfg.telegram.enabled is False
    assert cfg.telegram.web_base_url is None


def test_telegram_web_base_url_must_be_http() -> None:
    assert _cfg(telegram={"web_base_url": "https://taskbwoy.lan/"}).telegram.web_base_url == (
        "https://taskbwoy.lan")  # trailing slash trimmed
    with pytest.raises(ValueError, match="web_base_url must be an http"):
        TelegramConfig(web_base_url="taskbwoy.lan")


def test_telegram_rejects_unknown_key() -> None:
    with pytest.raises(ValueError):
        _cfg(telegram={"bot_token": "secret"})  # secrets are never config (extra=forbid)


def test_webhook_defaults_enabled() -> None:
    cfg = _cfg(webhook={})
    assert cfg.webhook is not None
    assert cfg.webhook.enabled is True
    assert cfg.webhook.nonce_ttl_sec == 300


def test_webhook_window_is_not_configurable() -> None:
    # The ±60 s window is frozen (docs/05 § Webhook); it is NOT a config key.
    with pytest.raises(ValueError):
        _cfg(webhook={"timestamp_skew_sec": 120})


def test_webhook_nonce_ttl_floor() -> None:
    # Floor is 120 s (2 × the fixed 60 s window) so the replay cache outlives the window.
    with pytest.raises(ValueError):
        WebhookConfig(nonce_ttl_sec=60)
    assert WebhookConfig(nonce_ttl_sec=120).nonce_ttl_sec == 120


def test_webhook_rejects_unknown_key() -> None:
    with pytest.raises(ValueError):
        _cfg(webhook={"hmac_key": "secret"})  # the HMAC key is a system secret, never config
