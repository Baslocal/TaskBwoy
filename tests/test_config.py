"""Configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import write_config

from app.config import load_config
from app.errors import ConfigError


def test_valid_config(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, port=9000)))
    assert config.server.bind_host == "127.0.0.1"
    assert config.server.bind_port == 9000
    assert config.database.busy_timeout_ms == 5000  # default applied
    assert config.shutdown.http_drain_sec == 2


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(str(tmp_path / "nope.toml"))


def test_malformed_toml(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text("[server\nbind_host = ", encoding="utf-8")
    with pytest.raises(ConfigError, match="malformed TOML"):
        load_config(str(path))


def test_unknown_key_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path, port=9000, extra='\n[server]\nrogue = true\n')
    # Put the rogue key inside an existing section instead:
    path.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port=9000\nrogue=true\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="rogue"):
        load_config(str(path))


def test_unknown_section_rejected(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port=9000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n'
        '[bogus]\nkey="x"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bogus"):
        load_config(str(path))


def test_missing_required_value(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    # database.path missing
    path.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port=9000\n'
        '[database]\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="database.path"):
        load_config(str(path))


def test_type_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port="not-a-number"\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bind_port"):
        load_config(str(path))


def test_port_out_of_range(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\nbind_host="127.0.0.1"\nbind_port=70000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bind_port"):
        load_config(str(path))


def test_loopback_enforced_rejects_wildcard(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\nbind_host="0.0.0.0"\nbind_port=9000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bind_host"):
        load_config(str(path))


def test_loopback_enforced_rejects_other_host(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\nbind_host="192.168.1.10"\nbind_port=9000\n'
        '[database]\npath="/tmp/x.db"\n[logging]\nfile="/tmp/x.log"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="bind_host"):
        load_config(str(path))


def test_env_log_level_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TASKBWOY_LOG_LEVEL", "DEBUG")
    config = load_config(str(write_config(tmp_path, port=9000)))
    assert config.logging.level == "DEBUG"


def test_env_log_level_invalid_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TASKBWOY_LOG_LEVEL", "LOUD")
    with pytest.raises(ConfigError, match="level"):
        load_config(str(write_config(tmp_path, port=9000)))


def test_approval_defaults(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, port=9000)))
    assert config.approval.timeout_sec == 900  # A4 default
    assert config.approval.always_require == []


def test_approval_valid_always_require(tmp_path: Path) -> None:
    path = write_config(
        tmp_path, port=9000,
        extra='\n[approval]\ntimeout_sec = 120\nalways_require = ["download", "type"]\n')
    config = load_config(str(path))
    assert config.approval.timeout_sec == 120
    assert config.approval.always_require == ["download", "type"]


def test_approval_rejects_unknown_action_type(tmp_path: Path) -> None:
    path = write_config(tmp_path, port=9000,
                        extra='\n[approval]\nalways_require = ["download", "bogus"]\n')
    with pytest.raises(ConfigError, match="unknown action type"):
        load_config(str(path))
