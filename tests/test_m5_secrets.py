"""M5 system-secret loading via systemd credentials ($CREDENTIALS_DIRECTORY).

Covers: load returns the value (trailing newline stripped); absent dir / absent
file → None; required-but-missing → ConfigError (exit 78); invalid names rejected;
a present-but-unreadable credential fails loudly rather than reading as absent.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.errors import ConfigError
from app.secrets import credentials_dir, load_credential, require_credential


def _set_creds_dir(monkeypatch: pytest.MonkeyPatch, path: Path | None) -> None:
    if path is None:
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    else:
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(path))


def test_no_credentials_dir_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_creds_dir(monkeypatch, None)
    assert credentials_dir() is None
    assert load_credential("anthropic_api_key") is None


def test_load_present_strips_single_newline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "anthropic_api_key").write_text("sk-abc123\n", encoding="utf-8")
    _set_creds_dir(monkeypatch, tmp_path)
    assert load_credential("anthropic_api_key") == "sk-abc123"


def test_absent_file_returns_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _set_creds_dir(monkeypatch, tmp_path)
    assert load_credential("missing_key") is None


def test_require_missing_raises_configerror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_creds_dir(monkeypatch, tmp_path)
    with pytest.raises(ConfigError, match="required system secret 'anthropic_api_key'"):
        require_credential("anthropic_api_key")


def test_require_present_returns_value(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "k").write_text("v", encoding="utf-8")
    _set_creds_dir(monkeypatch, tmp_path)
    assert require_credential("k") == "v"


def test_empty_credential_treated_as_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "k").write_text("\n", encoding="utf-8")  # only a newline -> empty
    _set_creds_dir(monkeypatch, tmp_path)
    assert load_credential("k") == ""
    with pytest.raises(ConfigError):
        require_credential("k")


@pytest.mark.parametrize("name", ["../etc/passwd", "a/b", "", ".hidden", "a b"])
def test_invalid_names_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    _set_creds_dir(monkeypatch, tmp_path)
    with pytest.raises(ConfigError, match="invalid system-credential name"):
        load_credential(name)


def test_present_but_unreadable_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if os.geteuid() == 0:  # pragma: no cover - root bypasses mode bits
        pytest.skip("cannot test unreadable file as root")
    secret = tmp_path / "locked"
    secret.write_text("v", encoding="utf-8")
    secret.chmod(0o000)
    _set_creds_dir(monkeypatch, tmp_path)
    try:
        with pytest.raises(ConfigError, match="cannot read system credential"):
            load_credential("locked")
    finally:
        secret.chmod(0o600)
