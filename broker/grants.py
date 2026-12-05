"""In-memory one-use credential grants.

A grant binds one credential (``broker_key``) to one task, one runner session, one
target origin, and a short expiry (default 30 s). It is redeemable exactly once and
only by the bound runner session, before it expires. Grants live only in memory, so
a Broker restart invalidates every outstanding grant — safe, because grants are
one-use and short-lived. Redemption resolves the value from the store (computing the
current code for a TOTP seed); the seed itself never leaves the Broker.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from wire import new_id

from .store import CredentialStore
from .totp import totp_code

DEFAULT_TTL_SEC = 30
_MAX_TTL_SEC = 300


@dataclass
class _Grant:
    broker_key: str
    task_id: str
    runner_session_id: str
    origin: str
    expires_at: float  # epoch seconds
    consumed: bool = False
    revoked: bool = False


@dataclass(frozen=True)
class RedeemResult:
    value: str | None
    origin: str | None
    error: str | None  # None on success; else invalid|expired|consumed|mismatch


class GrantTable:
    """Thread-safe table of outstanding one-use grants, backed by the encrypted store
    for value resolution at redemption time."""

    def __init__(self, store: CredentialStore, *, now: Callable[[], float] | None = None) -> None:
        self._store = store
        self._grants: dict[str, _Grant] = {}
        self._lock = threading.Lock()
        self._now = now or time.time

    def issue(self, *, broker_key: str, task_id: str, runner_session_id: str,
              origin: str, ttl_sec: int) -> tuple[str, float]:
        ttl = max(1, min(int(ttl_sec), _MAX_TTL_SEC))
        grant_id = new_id()
        expires_at = self._now() + ttl
        with self._lock:
            self._grants[grant_id] = _Grant(
                broker_key=broker_key, task_id=task_id, runner_session_id=runner_session_id,
                origin=origin, expires_at=expires_at)
        return grant_id, expires_at

    def redeem(self, *, grant_id: str, runner_session_id: str) -> RedeemResult:
        """Redeem a grant exactly once for the bound runner session. The order of
        checks never leaks why a mismatch failed beyond the typed error token."""
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                return RedeemResult(None, None, "invalid")
            if grant.consumed or grant.revoked:
                return RedeemResult(None, None, "consumed")
            if self._now() > grant.expires_at:
                return RedeemResult(None, None, "expired")
            if grant.runner_session_id != runner_session_id:
                return RedeemResult(None, None, "mismatch")
            row = self._store.get(grant.broker_key)
            if row is None:
                # Credential deleted between issue and redeem: refuse (no value).
                grant.consumed = True
                return RedeemResult(None, None, "invalid")
            # Consume BEFORE handing out the value: a one-use grant is spent on
            # redemption whether or not the subsequent fill succeeds.
            grant.consumed = True
            value = totp_code(row["value"]) if row["kind"] == "totp" else row["value"]
            return RedeemResult(value, grant.origin, None)

    def revoke_by_session(self, runner_session_id: str) -> int:
        with self._lock:
            n = 0
            for grant in self._grants.values():
                if grant.runner_session_id == runner_session_id and not (
                    grant.consumed or grant.revoked
                ):
                    grant.revoked = True
                    n += 1
            return n
