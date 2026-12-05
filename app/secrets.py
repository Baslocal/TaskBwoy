"""System-secret loading via systemd credentials (A1, acknowledged).

System secrets (the model-provider API key in M5; later the Telegram token,
webhook HMAC key, UI session key) are delivered by systemd
(``LoadCredentialEncrypted=`` / ``LoadCredential=``) and exposed to the process
at ``$CREDENTIALS_DIRECTORY/<name>``. Values are read on demand, never logged,
never written to SQLite, never placed in the TOML config, and are a separate
class from browser credentials (which live only in the Broker). A secret an
enabled feature requires but cannot find is a startup failure (``ConfigError``
→ exit 78), never a silent disable (docs/04 § System secrets).
"""

from __future__ import annotations

import re
from pathlib import Path

from .errors import ConfigError

_ENV_CREDS_DIR = "CREDENTIALS_DIRECTORY"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def credentials_dir() -> Path | None:
    """The systemd credentials directory, or ``None`` when not running under one."""
    import os

    raw = os.environ.get(_ENV_CREDS_DIR)
    if not raw:
        return None
    return Path(raw)


def _validate_name(name: str) -> None:
    if not _NAME_RE.match(name) or ".." in name:
        raise ConfigError(f"invalid system-credential name: {name!r}")


def load_credential(name: str) -> str | None:
    """Return the named secret's text (one trailing newline stripped), or ``None``.

    ``None`` means the credentials directory or the named credential is absent —
    an *optional* secret that is simply not configured. A present-but-unreadable
    credential raises ``ConfigError`` (it must not be silently treated as absent).
    """
    _validate_name(name)
    directory = credentials_dir()
    if directory is None:
        return None
    path = directory / name
    try:
        data = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:  # present but unreadable — fail loudly, never silently skip
        raise ConfigError(f"cannot read system credential {name!r}: {exc}") from exc
    return data.rstrip("\n")


def require_credential(name: str) -> str:
    """Return a *required* secret's value, or raise ``ConfigError`` (→ exit 78).

    The error names the credential only; the value is never included.
    """
    value = load_credential(name)
    if not value:
        raise ConfigError(
            f"required system secret {name!r} is not available via systemd credentials "
            f"(${_ENV_CREDS_DIR}); provide it with LoadCredentialEncrypted= / LoadCredential= "
            f"before this feature can start"
        )
    return value
