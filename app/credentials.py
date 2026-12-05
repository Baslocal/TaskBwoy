"""Coordinator credential metadata + the credential-ingress boundary (M8).

The Coordinator stores only METADATA (``credential_refs``) and grant OUTCOMES
(``credential_grants``). A credential VALUE is accepted transiently on exactly one
path — :meth:`CredentialService.add` — and forwarded straight to the Broker; it is
never persisted, logged, audited, or returned. There is no reveal.

Grant lifecycle helpers (issue/settle/revoke) keep the durable ``credential_grants``
metadata in step with the Broker's in-memory grants, with deterministic
compensation when a cross-process step fails (no two-process transaction is assumed).
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from typing import Any

from . import audit
from .broker_client import BrokerClient, BrokerError, BrokerUnavailableError
from .clock import utcnow_iso
from .db import Database
from .errors import (
    CredentialNotFound,
    CredentialsUnavailable,
    DuplicateCredential,
    InvalidRequest,
)
from .targets import normalize_url
from .ulid import new_ulid

CREDENTIAL_KINDS = frozenset({"username", "password", "totp", "secret_text"})


@dataclass(frozen=True)
class CredentialRef:
    id: str
    name: str
    kind: str
    bound_origins: tuple[str, ...]
    broker_key: str
    created_at: str
    deleted_at: str | None
    last_used_at: str | None

    def metadata(self) -> dict[str, Any]:
        # Metadata only — NEVER a value, and never the broker_key (opaque internal id).
        return {
            "name": self.name, "kind": self.kind, "bound_origins": list(self.bound_origins),
            "created_at": self.created_at, "deleted_at": self.deleted_at,
            "last_used_at": self.last_used_at,
        }


class CredentialService:
    def __init__(self, db: Database, broker: BrokerClient | None) -> None:
        self._db = db
        self._broker = broker

    @property
    def enabled(self) -> bool:
        return self._broker is not None

    def _require_broker(self) -> BrokerClient:
        if self._broker is None:
            raise CredentialsUnavailable("credential Broker is not configured")
        return self._broker

    # -- ingress / management ------------------------------------------------

    def add(self, *, name: str, kind: str, bound_origins: list[str], value: str) -> dict[str, Any]:
        """Credential-ingress: validate metadata, forward the value to the Broker, and
        persist only metadata. The value is never stored/logged here. If the metadata
        write fails after the Broker stored the value, the Broker value is deleted
        (compensation) so no orphaned secret lingers."""
        if not name.strip():
            raise InvalidRequest("credential name must be non-empty")
        if kind not in CREDENTIAL_KINDS:
            raise InvalidRequest(f"unknown credential kind: {kind!r}")
        if not value:
            raise InvalidRequest("credential value must be non-empty")
        origins = self._normalize_origins(bound_origins)
        broker = self._require_broker()
        if self._db.query_one("SELECT 1 FROM credential_refs WHERE name = ?", (name,)) is not None:
            raise DuplicateCredential(f"credential {name!r} already exists")
        try:
            broker_key = broker.store(kind=kind, value=value)
        except (BrokerUnavailableError, BrokerError) as exc:
            raise CredentialsUnavailable(f"broker store failed: {exc}") from exc
        cred_id = new_ulid()
        now = utcnow_iso()
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO credential_refs(id, name, kind, bound_origins_json, broker_key, "
                    "created_at) VALUES(?,?,?,?,?,?)",
                    (cred_id, name, kind, json.dumps(origins, separators=(",", ":")),
                     broker_key, now))
                audit.append(conn, event_type="credential_created", actor="operator",
                             task_id=None, payload={"name": name, "kind": kind,
                                                    "bound_origins": origins})
        except Exception:
            # Metadata could not be persisted — delete the just-stored Broker value so
            # no orphaned secret is left (best effort; the metadata is the authority).
            with contextlib.suppress(BrokerUnavailableError, BrokerError):
                broker.delete(broker_key)
            raise
        return {"name": name, "kind": kind, "bound_origins": origins, "created_at": now}

    def list_credentials(self) -> list[dict[str, Any]]:
        rows = self._db.query_all(
            "SELECT * FROM credential_refs WHERE deleted_at IS NULL ORDER BY name")
        return [self._row_to_ref(r).metadata() for r in rows]

    def delete(self, name: str) -> None:
        """Soft-delete the credential (authoritative: it can get no new grant) and
        remove its Broker value (best effort). Idempotent-ish: an unknown/already-
        deleted name is a 404."""
        row = self._db.query_one(
            "SELECT * FROM credential_refs WHERE name = ? AND deleted_at IS NULL", (name,))
        if row is None:
            raise CredentialNotFound(f"credential not found: {name!r}")
        ref = self._row_to_ref(row)
        now = utcnow_iso()
        with self._db.transaction() as conn:
            conn.execute("UPDATE credential_refs SET deleted_at = ? WHERE id = ? "
                         "AND deleted_at IS NULL", (now, ref.id))
            audit.append(conn, event_type="credential_deleted", actor="operator", task_id=None,
                         payload={"name": ref.name, "kind": ref.kind,
                                  "bound_origins": list(ref.bound_origins)})
        if self._broker is not None:
            # soft-delete already blocks usability; value cleanup is best effort
            with contextlib.suppress(BrokerUnavailableError, BrokerError):
                self._broker.delete(ref.broker_key)

    # -- grant lifecycle (fill-time) -----------------------------------------

    def issue_grant(self, *, action_id: str, credential_ref_id: str, task_id: str,
                    runner_session_id: str, origin: str, ttl_sec: int) -> str:
        """Issue a one-use grant for an approved fill_credential action and record its
        durable metadata (never a value). Raises CredentialsUnavailable if the Broker
        is unreachable, or CredentialNotFound if the credential vanished (deleted)."""
        broker = self._require_broker()
        cred = self._db.query_one(
            "SELECT name, broker_key FROM credential_refs WHERE id = ? AND deleted_at IS NULL",
            (credential_ref_id,))
        if cred is None:
            raise CredentialNotFound(f"credential {credential_ref_id!r} not found or deleted")
        try:
            handle = broker.issue_grant(
                broker_key=cred["broker_key"], task_id=task_id,
                runner_session_id=runner_session_id, origin=origin, ttl_sec=ttl_sec)
        except (BrokerUnavailableError, BrokerError) as exc:
            raise CredentialsUnavailable(f"broker issue_grant failed: {exc}") from exc
        now = utcnow_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO credential_grants(id, action_id, credential_ref_id, "
                "runner_session_id, target_origin, issued_at, expires_at) VALUES(?,?,?,?,?,?,?)",
                (handle.grant_id, action_id, credential_ref_id, runner_session_id, origin, now,
                 handle.expires_at))
            audit.append(conn, event_type="credential_grant_issued", actor="system",
                         task_id=task_id, payload={"grant_id": handle.grant_id,
                                                   "credential": cred["name"], "origin": origin})
        return handle.grant_id

    def settle_grant(self, *, action_id: str, task_id: str, outcome: str) -> None:
        """Record a grant's terminal outcome (filled/fill_failed) + audit; touch
        last_used on a successful fill. A no-op if no open grant matches."""
        now = utcnow_iso()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT g.id, g.credential_ref_id, g.target_origin, c.name "
                "FROM credential_grants g "
                "JOIN credential_refs c ON c.id = g.credential_ref_id "
                "WHERE g.action_id = ? AND g.outcome IS NULL", (action_id,)).fetchone()
            if row is None:
                return
            conn.execute("UPDATE credential_grants SET outcome = ?, finished_at = ? "
                         "WHERE id = ? AND outcome IS NULL", (outcome, now, row["id"]))
            if outcome == "filled":
                conn.execute("UPDATE credential_refs SET last_used_at = ? WHERE id = ?",
                             (now, row["credential_ref_id"]))
            audit.append(conn, event_type="credential_grant_finished", actor="system",
                         task_id=task_id, payload={"grant_id": row["id"], "credential": row["name"],
                                                   "origin": row["target_origin"],
                                                   "outcome": outcome})

    def revoke_session_grants(self, runner_session_id: str) -> int:
        """Revoke every open grant for a runner session (on terminal runner cleanup /
        restart recovery): ask the Broker to drop its in-memory grants, then settle the
        durable rows 'revoked'. Returns the number revoked."""
        if self._broker is not None:
            with contextlib.suppress(BrokerUnavailableError, BrokerError):
                self._broker.revoke_grants(runner_session_id)
        now = utcnow_iso()
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT g.id, g.target_origin, c.name, a.task_id FROM credential_grants g "
                "JOIN credential_refs c ON c.id = g.credential_ref_id "
                "JOIN actions a ON a.id = g.action_id "
                "WHERE g.runner_session_id = ? AND g.outcome IS NULL", (runner_session_id,)
            ).fetchall()
            for r in rows:
                conn.execute("UPDATE credential_grants SET outcome = 'revoked', finished_at = ? "
                             "WHERE id = ? AND outcome IS NULL", (now, r["id"]))
                audit.append(conn, event_type="credential_grant_finished", actor="system",
                             task_id=r["task_id"], payload={"grant_id": r["id"],
                                                            "credential": r["name"],
                                                            "origin": r["target_origin"],
                                                            "outcome": "revoked"})
        return len(rows)

    # -- lookups for the Gate ------------------------------------------------

    def lookup_active(self, name: str) -> CredentialRef | None:
        row = self._db.query_one(
            "SELECT * FROM credential_refs WHERE name = ? AND deleted_at IS NULL", (name,))
        return self._row_to_ref(row) if row is not None else None

    def broker_healthy(self) -> bool:
        return self._broker is not None and self._broker.is_healthy()

    # -- helpers -------------------------------------------------------------

    def _normalize_origins(self, origins: list[str]) -> list[str]:
        if not origins:
            raise InvalidRequest("at least one bound origin is required")
        out: list[str] = []
        for raw in origins:
            try:
                origin, _prefix = normalize_url(raw)
            except InvalidRequest as exc:
                raise InvalidRequest(f"invalid bound origin {raw!r}: {exc}") from exc
            if origin not in out:
                out.append(origin)
        return out

    @staticmethod
    def _row_to_ref(row: Any) -> CredentialRef:
        return CredentialRef(
            id=row["id"], name=row["name"], kind=row["kind"],
            bound_origins=tuple(json.loads(row["bound_origins_json"])),
            broker_key=row["broker_key"], created_at=row["created_at"],
            deleted_at=row["deleted_at"], last_used_at=row["last_used_at"])
