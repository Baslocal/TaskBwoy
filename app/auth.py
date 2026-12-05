"""M9 operator authentication, Web UI sessions, and CSRF.

From M9 onward every ``/v1`` route except ``/v1/health`` and the login POST
requires a principal (docs/03 § Public API). Two principals reach the
Coordinator, both mapping to the single operator (``operators.id = 1``):

* **API token** — a high-entropy random string the operator holds, presented as
  ``Authorization: Bearer`` by the CLI and automation. Only its argon2id hash is
  stored (``operators.api_token_hash``); it is verified per request.
* **Web UI session** — an opaque, high-entropy random token delivered in an
  ``HttpOnly; Secure; SameSite=Strict`` cookie and stored only as its sha256
  hash (``ui_sessions.token_hash``), with a 30-day sliding expiry; logout
  revokes it. The session token needs no server signing key (it is random and
  matched by hash), so validity is a pure database lookup.

Cookie-authenticated mutations additionally require an ``X-CSRF-Token`` header
equal to ``HMAC-SHA256(ui_session_key, session_id)`` — the one load-bearing use
of the ``ui_session_key`` system secret (docs/02 § System Secrets). Bearer-token
requests carry no ambient browser credential and are CSRF-exempt.

No token value is ever logged. ``operator init`` (host-local) is the only path
that creates the operator row and the only time a freshly generated token is
shown — to the operator, on their own host.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error

from .clock import utcnow_iso
from .db import Database
from .errors import OperatorAlreadyInitialized
from .ulid import new_ulid

SESSION_COOKIE = "tb_session"
CSRF_HEADER = "x-csrf-token"
DEFAULT_SESSION_TTL_DAYS = 30
# Slide the sliding expiry at most this often, so a chatty UI (polling/SSE
# reconnects) does not write to ui_sessions on every request.
_SESSION_RENEW_AFTER_SEC = 3600
_TOKEN_BYTES = 32  # 256 bits of entropy for both the API token and session tokens

# One argon2id hasher with library defaults (time_cost=3, memory=64 MiB,
# parallelism=4): a single operator token, verified occasionally, so the default
# cost is appropriate without tuning.
_HASHER = PasswordHasher()


# -- token hashing and generation -------------------------------------------

def generate_token() -> str:
    """A new high-entropy, URL-safe opaque token (API token or session token)."""
    return secrets.token_urlsafe(_TOKEN_BYTES)


def hash_api_token(token: str) -> str:
    """argon2id hash of an operator API token (for ``operators.api_token_hash``)."""
    return _HASHER.hash(token)


def verify_api_token_hash(token_hash: str, token: str) -> bool:
    """True iff ``token`` matches the stored argon2id hash. Never raises."""
    try:
        return _HASHER.verify(token_hash, token)
    except (Argon2Error, ValueError, TypeError):
        return False


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso_in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )[:-3] + "Z"


# -- CSRF --------------------------------------------------------------------

def csrf_token(session_id: str, key: str) -> str:
    """The CSRF token for a session: ``HMAC-SHA256(ui_session_key, session_id)``."""
    return hmac.new(key.encode("utf-8"), session_id.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_csrf(session_id: str, key: str, presented: str | None) -> bool:
    """Constant-time check of a presented CSRF token against the expected value."""
    if not presented:
        return False
    return hmac.compare_digest(csrf_token(session_id, key), presented)


# -- operator (host-local bootstrap + per-request verification) --------------

def operator_exists(db: Database) -> bool:
    return db.query_one("SELECT 1 FROM operators WHERE id = 1") is not None


def init_operator(db: Database, *, display_name: str, token: str) -> None:
    """Create the single operator (id=1) and backfill existing tasks to it.

    Host-local bootstrap (no HTTP). Raises :class:`OperatorAlreadyInitialized`
    if the operator already exists — it never overwrites an existing token. The
    insert and the ``tasks.operator_id`` backfill share one transaction; the
    backfill satisfies the frozen "existing rows backfill to 1" without a
    migration-time foreign-key violation (the operator now exists).
    """
    now = utcnow_iso()
    token_hash = hash_api_token(token)
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM operators WHERE id = 1").fetchone() is not None:
            raise OperatorAlreadyInitialized("operator is already initialized")
        conn.execute(
            "INSERT INTO operators (id, display_name, api_token_hash, created_at) "
            "VALUES (1, ?, ?, ?)",
            (display_name, token_hash, now),
        )
        conn.execute("UPDATE tasks SET operator_id = 1 WHERE operator_id IS NULL")


def verify_api_token(db: Database, token: str) -> bool:
    """True iff ``token`` is the current operator API token."""
    row = db.query_one("SELECT api_token_hash FROM operators WHERE id = 1")
    if row is None:
        return False
    return verify_api_token_hash(row["api_token_hash"], token)


# -- Web UI sessions ---------------------------------------------------------

@dataclass(frozen=True)
class NewSession:
    session_id: str
    raw_token: str  # goes into the cookie; never stored or logged
    csrf: str
    expires_at: str


def create_session(db: Database, *, ui_session_key: str,
                   ttl_days: int = DEFAULT_SESSION_TTL_DAYS) -> NewSession:
    """Mint a new UI session, storing only the token's sha256 hash."""
    session_id = new_ulid()
    raw_token = generate_token()
    now = utcnow_iso()
    expires_at = _iso_in(ttl_days * 86400)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO ui_sessions (id, token_hash, created_at, last_seen_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, _sha256(raw_token), now, now, expires_at),
        )
    return NewSession(session_id=session_id, raw_token=raw_token,
                      csrf=csrf_token(session_id, ui_session_key), expires_at=expires_at)


def resolve_session(db: Database, raw_token: str,
                    ttl_days: int = DEFAULT_SESSION_TTL_DAYS) -> str | None:
    """Return the session id for a valid cookie token, else ``None``.

    A session is valid when it exists, is not revoked, and has not expired. On a
    valid resolution the sliding expiry is advanced, but at most once per
    ``_SESSION_RENEW_AFTER_SEC`` to avoid a write per request.
    """
    token_hash = _sha256(raw_token)
    row = db.query_one(
        "SELECT id, last_seen_at, expires_at, revoked_at FROM ui_sessions WHERE token_hash = ?",
        (token_hash,),
    )
    if row is None or row["revoked_at"] is not None:
        return None
    now = utcnow_iso()
    if row["expires_at"] <= now:  # ISO-8601 Z strings compare lexicographically
        return None
    session_id = str(row["id"])
    if _stale_enough_to_renew(row["last_seen_at"], now):
        db.execute(
            "UPDATE ui_sessions SET last_seen_at = ?, expires_at = ? "
            "WHERE id = ? AND revoked_at IS NULL",
            (now, _iso_in(ttl_days * 86400), session_id),
        )
    return session_id


def _stale_enough_to_renew(last_seen_at: str, now_iso: str) -> bool:
    try:
        last = datetime.fromisoformat(last_seen_at.replace("Z", "+00:00"))
        now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (now - last).total_seconds() >= _SESSION_RENEW_AFTER_SEC


def revoke_session(db: Database, raw_token: str) -> bool:
    """Revoke the session identified by a cookie token (logout). Idempotent."""
    now = utcnow_iso()
    n = db.execute(
        "UPDATE ui_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
        (now, _sha256(raw_token)),
    )
    return n > 0
