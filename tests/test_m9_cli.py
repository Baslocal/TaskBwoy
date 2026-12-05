"""M9 CLI: operator-token sourcing precedence and host-local `operator init`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import write_config

from app import auth, cli
from app.db import Database


def test_api_token_env_and_file_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TASKBWOY_API_TOKEN", raising=False)
    monkeypatch.delenv("TASKBWOY_API_TOKEN_FILE", raising=False)
    assert cli._api_token() is None
    f = tmp_path / "tok"
    f.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setenv("TASKBWOY_API_TOKEN_FILE", str(f))
    assert cli._api_token() == "file-token"
    monkeypatch.setenv("TASKBWOY_API_TOKEN", "env-token")  # env wins over file
    assert cli._api_token() == "env-token"


def test_operator_init_generates_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write_config(tmp_path, port=8080)
    monkeypatch.setenv("TASKBWOY_CONFIG_PATH", str(cfg))

    assert cli.main(["operator", "init", "--display-name", "me"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["operator_initialized"] is True and out["display_name"] == "me"
    token = out["api_token"]
    assert token and len(token) >= 20

    # The token verifies against the stored argon2id hash.
    db = Database(str(tmp_path / "taskbwoy.db"), busy_timeout_ms=5000)
    db.open()
    try:
        assert auth.operator_exists(db)
        assert auth.verify_api_token(db, token)
        assert not auth.verify_api_token(db, "wrong")
    finally:
        db.close()

    # The token was written to the default 0600 file so the taskbwoy-user CLI can
    # authenticate from it (docs/05 § CLI); the output names the path, not the token.
    token_file = tmp_path / "operator_token"
    assert out["token_file"] == str(token_file)
    assert token_file.read_text() == token
    assert (token_file.stat().st_mode & 0o777) == 0o600
    # With no env override, _api_token() resolves the default file.
    monkeypatch.delenv("TASKBWOY_API_TOKEN", raising=False)
    monkeypatch.delenv("TASKBWOY_API_TOKEN_FILE", raising=False)
    assert cli._api_token() == token
    assert cli._default_token_file() == token_file

    # Re-init is refused (never overwrites the token) with exit code 1.
    assert cli.main(["operator", "init"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "operator_already_initialized"


def test_operator_init_token_stdin_prints_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write_config(tmp_path, port=8080)
    monkeypatch.setenv("TASKBWOY_CONFIG_PATH", str(cfg))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("supplied-operator-token\n"))
    assert cli.main(["operator", "init", "--token-stdin"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["operator_initialized"] is True
    assert "api_token" not in out  # operator supplied it; nothing secret is echoed
    db = Database(str(tmp_path / "taskbwoy.db"), busy_timeout_ms=5000)
    db.open()
    try:
        assert auth.verify_api_token(db, "supplied-operator-token")
    finally:
        db.close()
