"""Durable task model, persistence, and the task lifecycle operations.

The Coordinator owns task state. All mutations go through this module, which
uses the single-writer :class:`~app.db.Database` with explicit transactions and
optimistic concurrency (``state_version`` compare-and-set). Every state change
and every consequential event commit in the same transaction.

M2 scope: create, get, list, abort (``queued → aborted``), and a
target-authorization registry (materialize + revoke). No execution.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from . import audit, lockdown
from .clock import iso_of, utcnow, utcnow_iso
from .config import BudgetConfig, SystemTarget
from .db import Database
from .errors import (
    AlreadyTerminal,
    DuplicateSubmission,
    IllegalTransition,
    InvalidRequest,
    LockdownActive,
    NoTargets,
    PersistenceConflict,
    TargetNotFound,
    TaskNotFound,
    WebhookReplay,
)
from .skills import PinnedSkill, SkillService
from .state import TaskState, is_legal_transition, is_terminal
from .targets import normalize_url
from .ulid import new_ulid

SOURCE_CHANNELS = frozenset({"api", "web", "telegram", "webhook"})


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


def transition_task_tx(
    conn: Any,
    *,
    task_id: str,
    to: TaskState,
    reason: str,
    event_type: str = "task_state_changed",
    actor: str = "system",
    extra_payload: dict[str, Any] | None = None,
) -> None:
    """Transition a task within the caller's open transaction, reading current
    state fresh on ``conn``. Used where a task transition must commit atomically
    with other rows (e.g. a runner session) and their audit event.

    This is distinct from ``TaskService._transition``, which compares against a
    caller-held snapshot version for optimistic concurrency.
    """
    row = conn.execute("SELECT state, state_version FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise TaskNotFound(f"task not found: {task_id}")
    src = TaskState(row["state"])
    if not is_legal_transition(src, to):
        raise IllegalTransition(f"illegal transition {src.value} -> {to.value}")
    now = utcnow_iso()
    finished_at = now if is_terminal(to) else None
    # M5 wall-clock origin: started_at is stamped once, on queued -> starting
    # (COALESCE never overwrites it). The wall budget measures from here; queued
    # time is excluded. finished_at (set on any terminal entry) stops the timer.
    started_at = now if to is TaskState.STARTING else None
    cur = conn.execute(
        "UPDATE tasks SET state = ?, state_reason = ?, state_version = state_version + 1, "
        "updated_at = ?, started_at = COALESCE(?, started_at), "
        "finished_at = COALESCE(?, finished_at) "
        "WHERE id = ? AND state = ? AND state_version = ?",
        (to.value, reason, now, started_at, finished_at, task_id, src.value,
         row["state_version"]),
    )
    if cur.rowcount != 1:
        raise PersistenceConflict(f"task {task_id} changed concurrently")
    payload: dict[str, Any] = {"from": src.value, "to": to.value, "reason": reason}
    if extra_payload:
        payload.update(extra_payload)
    audit.append(conn, event_type=event_type, actor=actor, task_id=task_id, payload=payload)

    # M6 coupled change (state-machine § Transition Rules): on entry to a terminal
    # state or operator_control, a pending approval is cancelled and its
    # awaiting_approval action settled 'cancelled', in THIS transaction. This is how
    # abort/lockdown/shutdown resolve a task that was awaiting approval — the
    # approval never resumes and nothing uncertain is executed. Already-decided
    # approvals (approved/denied/expired) are untouched; a no-op when there are none.
    if is_terminal(to) or to is TaskState.OPERATOR_CONTROL:
        pending = conn.execute(
            "SELECT id FROM approvals WHERE task_id = ? AND state = 'pending'", (task_id,)
        ).fetchall()
        if pending:
            conn.execute("UPDATE approvals SET state = 'cancelled', decided_at = ? "
                         "WHERE task_id = ? AND state = 'pending'", (now, task_id))
            conn.execute("UPDATE actions SET status = 'cancelled', finished_at = ? "
                         "WHERE task_id = ? AND status = 'awaiting_approval'", (now, task_id))
            for p in pending:
                audit.append(conn, event_type="approval_cancelled", actor=actor, task_id=task_id,
                             payload={"approval_id": p["id"], "reason": reason})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BudgetOverride(_Strict):
    max_wall_sec: int | None = Field(default=None, ge=1)
    max_model_calls: int | None = Field(default=None, ge=1)
    max_cost_micro_usd: int | None = Field(default=None, ge=1)
    max_actions: int | None = Field(default=None, ge=1)


class TaskSubmission(_Strict):
    title: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    source_channel: str
    submission_key: str = Field(min_length=1)
    targets: list[str] = Field(default_factory=list)
    budget: BudgetOverride | None = None
    # M7: optional skill selected at intake. Its active version is pinned atomically
    # at task creation (the task keeps that version for life) and materializes its
    # skill_preauthorized targets, route selection, approval raises, and budget preset.
    skill: str | None = Field(default=None, min_length=1)


@dataclass(frozen=True)
class Budget:
    max_wall_sec: int
    max_model_calls: int
    max_cost_micro_usd: int
    max_actions: int
    used_model_calls: int = 0
    used_cost_micro_usd: int = 0
    used_actions: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "max_wall_sec": self.max_wall_sec,
            "max_model_calls": self.max_model_calls,
            "max_cost_micro_usd": self.max_cost_micro_usd,
            "max_actions": self.max_actions,
            "used_model_calls": self.used_model_calls,
            "used_cost_micro_usd": self.used_cost_micro_usd,
            "used_actions": self.used_actions,
        }


@dataclass(frozen=True)
class TargetAuthorization:
    id: str
    task_id: str
    kind: str
    origin: str
    path_prefix: str
    label: str
    ordinal: int
    granted_at: str
    revoked_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_ref": self.id,
            "kind": self.kind,
            "origin": self.origin,
            "path_prefix": self.path_prefix,
            "label": self.label,
            "ordinal": self.ordinal,
            "granted_at": self.granted_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class Task:
    id: str
    state: TaskState
    state_reason: str | None
    state_version: int
    title: str
    instructions: str
    source_channel: str
    submission_key: str
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None
    budget: Budget
    authorizations: tuple[TargetAuthorization, ...]
    skill_version_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state.value,
            "state_reason": self.state_reason,
            "state_version": self.state_version,
            "title": self.title,
            "instructions": self.instructions,
            "source_channel": self.source_channel,
            "submission_key": self.submission_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "skill_version_id": self.skill_version_id,
            "budget": self.budget.as_dict(),
            "targets": [a.as_dict() for a in self.authorizations if a.revoked_at is None],
            "revoked_targets": [a.as_dict() for a in self.authorizations if a.revoked_at],
        }


# ---------------------------------------------------------------------------
# Target normalization
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Prepared:
    """Everything :meth:`TaskService._prepare` materializes for one submission, so
    :meth:`create` and :meth:`create_webhook` insert identical rows."""

    normalized_targets: list[tuple[str, str]]
    skill_version_id: str | None
    budget: Budget
    # (id, kind, origin, path_prefix, label, actor, skill_version_id) per authorization.
    auths: list[tuple[str, str, str, str, str, str, str | None]]
    auth_ids: list[str]


class TaskService:
    def __init__(
        self, db: Database, budget_config: BudgetConfig, system_targets: list[SystemTarget],
        skills: SkillService | None = None,
    ) -> None:
        self._db = db
        self._budget = budget_config
        self._system_targets = system_targets
        self._skills = skills

    # -- reads ---------------------------------------------------------------

    def get(self, task_id: str) -> Task:
        row = self._db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise TaskNotFound(f"task not found: {task_id}")
        return self._hydrate(row)

    def list_tasks(
        self, *, state: str | None = None, channel: str | None = None,
        skill: str | None = None, since: str | None = None, limit: int = 100,
    ) -> list[Task]:
        """List tasks newest-first, optionally filtered by the Task Board's documented
        facets (docs/05 § Task Board): state, channel, skill, and date (``since``).
        Filtering is done in SQL (not client-side over a truncated page) so a facet
        stays accurate across the whole history, not just the newest ``limit`` rows."""
        if limit < 1 or limit > 1000:
            raise InvalidRequest("limit must be between 1 and 1000")
        clauses: list[str] = []
        params: list[Any] = []
        if state is not None:
            if state not in {s.value for s in TaskState}:
                raise InvalidRequest(f"unknown state filter: {state}")
            clauses.append("state = ?")
            params.append(state)
        if channel is not None:
            if channel not in SOURCE_CHANNELS:
                raise InvalidRequest(f"unknown channel filter: {channel}")
            clauses.append("source_channel = ?")
            params.append(channel)
        if skill is not None:
            # Filter by skill NAME. A task pins a skill_version_id (not the name), so
            # resolve the name to the set of its version ids. An unknown name simply
            # matches nothing (empty result), not an error — skills come and go.
            clauses.append(
                "skill_version_id IN (SELECT sv.id FROM skill_versions sv "
                "JOIN skills s ON s.id = sv.skill_id WHERE s.name = ?)")
            params.append(skill)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self._db.query_all(
            f"SELECT * FROM tasks{where} ORDER BY created_at DESC, id DESC LIMIT ?", params
        )
        return [self._hydrate(r) for r in rows]

    # -- create --------------------------------------------------------------

    def create(self, submission: TaskSubmission) -> tuple[Task, bool]:
        """Create a task, or return the existing one for an idempotent resubmit.

        Returns ``(task, created)`` where ``created`` is False on an idempotent
        hit. A matching key with a materially different submission raises
        ``DuplicateSubmission``.
        """
        prep = self._prepare(submission)
        existing = self._db.query_one(
            "SELECT * FROM tasks WHERE source_channel = ? AND submission_key = ?",
            (submission.source_channel, submission.submission_key),
        )
        if existing is not None:
            return self._resolve_existing(
                existing, submission, prep.normalized_targets, prep.budget,
                prep.skill_version_id), False

        if not prep.auths:
            # Frozen invariant: a task must have at least one active authorization
            # (checked here, after the idempotency resolution above — exact M2 ordering).
            raise NoTargets("a task must have at least one target authorization")
        task_id = new_ulid()
        now = utcnow_iso()
        try:
            with self._db.transaction() as conn:
                self._insert_task_tx(conn, task_id=task_id, now=now, submission=submission,
                                     prep=prep)
        except sqlite3.IntegrityError:
            # A concurrent request inserted the same (source_channel, submission_key)
            # first. Resolve to that task idempotently (or conflict if it differs).
            raced = self._db.query_one(
                "SELECT * FROM tasks WHERE source_channel = ? AND submission_key = ?",
                (submission.source_channel, submission.submission_key),
            )
            if raced is None:
                raise
            return self._resolve_existing(
                raced, submission, prep.normalized_targets, prep.budget,
                prep.skill_version_id), False
        return self.get(task_id), True

    def create_webhook(
        self, submission: TaskSubmission, *, nonce: str, nonce_ttl_sec: int,
    ) -> Task:
        """Create a task from the signed iOS Shortcut webhook (M10), accepting the
        replay nonce ATOMICALLY with the task.

        The ``nonce`` is also ``submission.submission_key`` (docs/05 § Webhook). Unlike
        :meth:`create`, a replayed nonce is an explicit :class:`WebhookReplay`
        rejection (not an idempotent return): the nonce row and the task row are written
        in one transaction, so an accepted nonce always has its task and a failed task
        creation leaves no accepted nonce. The durable ``webhook_nonces`` PRIMARY KEY is
        the authoritative single-use guard; the pre-check gives the common replay a fast,
        specific error. Older nonces are pruned inside the same transaction (safe: a
        stale-ts replay is rejected by the timestamp window and a forged-ts replay cannot
        carry a valid HMAC — enforced by the route before this method runs)."""
        prep = self._prepare(submission)
        if not prep.auths:
            # Reject a no-targets webhook BEFORE touching the nonce, so the rejection
            # leaves no accepted nonce (there is no idempotent-existing path here — a
            # replay is rejected by the nonce, never resolved to an existing task).
            raise NoTargets("a task must have at least one target authorization")
        if self._db.query_one("SELECT 1 FROM webhook_nonces WHERE nonce = ?", (nonce,)) is not None:
            raise WebhookReplay("webhook nonce already used")
        task_id = new_ulid()
        now = utcnow_iso()
        prune_before = iso_of(utcnow() - timedelta(seconds=nonce_ttl_sec))
        try:
            with self._db.transaction() as conn:
                # Accept the nonce and create the task in ONE transaction. The nonce PK
                # is the authoritative replay guard; a concurrent duplicate that slipped
                # past the pre-check fails the PK here and rolls the whole thing back.
                try:
                    conn.execute(
                        "INSERT INTO webhook_nonces(nonce, received_at) VALUES (?, ?)",
                        (nonce, now))
                except sqlite3.IntegrityError as exc:
                    raise WebhookReplay("webhook nonce already used") from exc
                conn.execute(
                    "DELETE FROM webhook_nonces WHERE received_at < ?", (prune_before,))
                self._insert_task_tx(conn, task_id=task_id, now=now, submission=submission,
                                     prep=prep)
        except sqlite3.IntegrityError as exc:
            # The task's UNIQUE(source_channel, submission_key = nonce) raced with a
            # concurrent accepted submission of the same nonce — treat it as a replay
            # (the first submission wins), never a silent second task.
            raise WebhookReplay("webhook nonce already used") from exc
        return self.get(task_id)

    def _prepare(self, submission: TaskSubmission) -> _Prepared:
        """Validate the submission and materialize everything needed to insert the
        task: normalized operator targets, the pinned skill version, the resolved
        budget, and the full ordered authorization set. Shared by :meth:`create` and
        :meth:`create_webhook` so every channel goes through the same Intake."""
        if submission.source_channel not in SOURCE_CHANNELS:
            raise InvalidRequest(f"unknown source_channel: {submission.source_channel}")

        # M9 lockdown: intake is refused while locked (docs/06 M9), on every channel.
        # Checked before any work; queued tasks already in the system stay queued.
        if lockdown.is_locked(self._db):
            raise LockdownActive("operational lockdown is engaged; task intake refused")

        normalized_targets = [normalize_url(u) for u in submission.targets]
        # M7: resolve + pin the selected skill's active version (raises SkillNotFound
        # if unknown / disabled / no active version) BEFORE the idempotency check, so a
        # resubmit that would now pin a different version is a material difference.
        pinned = self._pin_skill(submission.skill)
        skill_version_id = pinned.version_id if pinned is not None else None
        budget = self._resolve_budget(submission.budget, pinned)

        # (id, kind, origin, path_prefix, label, actor, skill_version_id) per auth.
        # Materialization order (= ordinal order, docs/03 § Target Authorization Model):
        # operator_provided (submission order) → skill_preauthorized (manifest order)
        # → system_configured (config order). Refs are generated up front so
        # task_created's authorization_ids is complete.
        auths: list[tuple[str, str, str, str, str, str, str | None]] = [
            (new_ulid(), "operator_provided", o, p, u, "operator", None)
            for (o, p), u in zip(normalized_targets, submission.targets, strict=True)
        ]
        if pinned is not None:
            auths += [
                (new_ulid(), "skill_preauthorized", origin, prefix, label, "system",
                 pinned.version_id)
                for (label, origin, prefix) in pinned.targets
            ]
        auths += [
            (new_ulid(), "system_configured", st.origin, st.path_prefix, st.label, "system", None)
            for st in self._system_targets
        ]
        # The frozen "at least one authorization" invariant (NoTargets) is enforced by
        # the caller AFTER its idempotency/existence resolution, preserving the exact M2
        # create() ordering (a matching resubmit resolves before NoTargets is considered).
        return _Prepared(
            normalized_targets=normalized_targets, skill_version_id=skill_version_id,
            budget=budget, auths=auths, auth_ids=[a[0] for a in auths])

    def _insert_task_tx(
        self, conn: Any, *, task_id: str, now: str, submission: TaskSubmission,
        prep: _Prepared,
    ) -> None:
        """Insert the task, its budget, its authorizations, and the matching audit
        events on the caller's open transaction (so a webhook can add its nonce in the
        same transaction). Identical writes for every channel."""
        conn.execute(
            "INSERT INTO tasks "
            "(id, state, state_reason, state_version, title, instructions, "
            " source_channel, submission_key, created_at, updated_at, skill_version_id, "
            " operator_id) "
            # Bind to the single operator (id=1). From M9 intake is auth-gated, so the
            # operator always exists and this is 1; the subquery yields NULL only when
            # no operator is initialized (never reachable through authenticated intake),
            # which the nullable column accepts rather than violating the foreign key.
            "VALUES (?, 'queued', NULL, 0, ?, ?, ?, ?, ?, ?, ?, "
            " (SELECT id FROM operators WHERE id = 1))",
            (task_id, submission.title, submission.instructions,
             submission.source_channel, submission.submission_key, now, now,
             prep.skill_version_id),
        )
        conn.execute(
            "INSERT INTO task_budgets "
            "(task_id, max_wall_sec, max_model_calls, max_cost_micro_usd, max_actions) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, prep.budget.max_wall_sec, prep.budget.max_model_calls,
             prep.budget.max_cost_micro_usd, prep.budget.max_actions),
        )
        # Insert authorization rows (ordinal = materialization order), then audit:
        # task_created first, then one target_authorized per authorization.
        for ordinal, (aid, kind, origin, prefix, label, _actor, svid) in enumerate(prep.auths):
            conn.execute(
                "INSERT INTO target_authorizations "
                "(id, task_id, kind, origin, path_prefix, label, ordinal, granted_at, "
                " skill_version_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (aid, task_id, kind, origin, prefix, label, ordinal, now, svid),
            )
        audit.append(
            conn, event_type="task_created", actor="operator", task_id=task_id,
            payload={
                "source_channel": submission.source_channel,
                "title": submission.title,
                "budget": prep.budget.as_dict(),
                "authorization_ids": prep.auth_ids,
                "skill_version_id": prep.skill_version_id,
            },
        )
        for aid, kind, origin, prefix, label, actor, svid in prep.auths:
            payload: dict[str, Any] = {"target_ref": aid, "kind": kind, "origin": origin,
                                       "path_prefix": prefix, "label": label}
            if svid is not None:
                payload["skill_version_id"] = svid  # provenance for skill_preauthorized
            audit.append(
                conn, event_type="target_authorized", actor=actor, task_id=task_id,
                payload=payload,
            )

    def _pin_skill(self, name: str | None) -> PinnedSkill | None:
        if name is None:
            return None
        if self._skills is None:  # no skill registry wired (e.g. pre-M7 construction)
            raise InvalidRequest(f"skills are not available: cannot select skill {name!r}")
        return self._skills.pin_for_intake(name)

    def _resolve_existing(
        self, row: Any, submission: TaskSubmission,
        normalized_targets: list[tuple[str, str]], budget: Budget,
        skill_version_id: str | None,
    ) -> Task:
        task = self._hydrate(row)
        if self._matches(task, submission, normalized_targets, budget, skill_version_id):
            return task
        raise DuplicateSubmission(
            f"submission_key {submission.submission_key!r} already used with "
            "a materially different submission"
        )

    # -- abort ---------------------------------------------------------------

    def abort(self, task_id: str, reason_note: str | None = None) -> Task:
        task = self.get(task_id)
        if task.state is TaskState.ABORTED:
            return task  # idempotent
        if is_terminal(task.state):
            raise AlreadyTerminal(f"task {task_id} is already {task.state.value}")
        self._transition(
            task, TaskState.ABORTED, reason="operator_abort",
            event_type="task_state_changed",
            extra_payload={"note": reason_note} if reason_note else {},
        )
        return self.get(task_id)

    # -- targets -------------------------------------------------------------

    def revoke_target(self, task_id: str, target_ref: str) -> TargetAuthorization:
        now = utcnow_iso()
        # Read, conditional update, and audit decision all occur under one
        # transaction, so concurrent/repeated revokes persist one revoked_at and
        # emit exactly one target_revoked event.
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM target_authorizations WHERE id = ? AND task_id = ?",
                (target_ref, task_id),
            ).fetchone()
            if row is None:
                if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                    raise TaskNotFound(f"task not found: {task_id}")
                raise TargetNotFound(f"target_ref not found on task: {target_ref}")
            if row["revoked_at"] is None:
                conn.execute(
                    "UPDATE target_authorizations SET revoked_at = ? "
                    "WHERE id = ? AND revoked_at IS NULL",
                    (now, target_ref),
                )
                audit.append(
                    conn,
                    event_type="target_revoked",
                    actor="operator",
                    task_id=task_id,
                    payload={"target_ref": target_ref, "origin": row["origin"],
                             "path_prefix": row["path_prefix"]},
                )
        revoked = self._db.query_one(
            "SELECT * FROM target_authorizations WHERE id = ?", (target_ref,)
        )
        assert revoked is not None
        return self._row_to_auth(revoked)

    # -- internal transition -------------------------------------------------

    def _transition(
        self,
        task: Task,
        to: TaskState,
        *,
        reason: str,
        event_type: str,
        extra_payload: dict[str, Any] | None = None,
    ) -> None:
        if not is_legal_transition(task.state, to):
            raise IllegalTransition(
                f"illegal transition {task.state.value} -> {to.value}"
            )
        now = utcnow_iso()
        finished_at = now if is_terminal(to) else None
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET state = ?, state_reason = ?, "
                "state_version = state_version + 1, updated_at = ?, "
                "finished_at = COALESCE(?, finished_at) "
                "WHERE id = ? AND state = ? AND state_version = ?",
                (to.value, reason, now, finished_at, task.id, task.state.value, task.state_version),
            )
            if cur.rowcount != 1:
                raise PersistenceConflict(
                    f"task {task.id} changed concurrently (expected version {task.state_version})"
                )
            payload: dict[str, Any] = {
                "from": task.state.value, "to": to.value, "reason": reason
            }
            if extra_payload:
                payload.update(extra_payload)
            audit.append(
                conn, event_type=event_type, actor="operator", task_id=task.id, payload=payload
            )

    # -- helpers -------------------------------------------------------------

    def _resolve_budget(
        self, override: BudgetOverride | None, pinned: PinnedSkill | None = None
    ) -> Budget:
        d = self._budget.defaults
        c = self._budget.ceilings
        values = {
            "max_wall_sec": d.max_wall_sec,
            "max_model_calls": d.max_model_calls,
            "max_cost_micro_usd": d.max_cost_micro_usd,
            "max_actions": d.max_actions,
        }
        ceilings = {
            "max_wall_sec": c.max_wall_sec,
            "max_model_calls": c.max_model_calls,
            "max_cost_micro_usd": c.max_cost_micro_usd,
            "max_actions": c.max_actions,
        }
        # M7: the pinned skill version pre-sets budget within the same ceilings
        # (validated <= ceiling at install; clamped here in case a ceiling was
        # lowered afterwards). A per-submission override then takes precedence.
        if pinned is not None:
            for field, preset in pinned.budget_preset.items():
                values[field] = min(int(preset), ceilings[field])
        if override is not None:
            for field, ceiling in ceilings.items():
                requested = getattr(override, field)
                if requested is not None:
                    if requested > ceiling:
                        raise InvalidRequest(f"{field} {requested} exceeds ceiling {ceiling}")
                    values[field] = requested
        return Budget(**values)

    def _matches(
        self,
        task: Task,
        submission: TaskSubmission,
        normalized: list[tuple[str, str]],
        budget: Budget,
        skill_version_id: str | None,
    ) -> bool:
        """Material submission identity: title, instructions, the ordered
        operator-target scopes, the pinned skill version, and the resolved effective
        budget ceilings (not consumed usage). Order and multiplicity are significant."""
        if task.title != submission.title or task.instructions != submission.instructions:
            return False
        if task.skill_version_id != skill_version_id:
            return False
        # task.authorizations is already in authoritative ordinal order.
        existing_sequence = [
            (a.origin, a.path_prefix)
            for a in task.authorizations
            if a.kind == "operator_provided"
        ]
        if existing_sequence != normalized:
            return False
        return (
            task.budget.max_wall_sec == budget.max_wall_sec
            and task.budget.max_model_calls == budget.max_model_calls
            and task.budget.max_cost_micro_usd == budget.max_cost_micro_usd
            and task.budget.max_actions == budget.max_actions
        )

    def _hydrate(self, row: Any) -> Task:
        budget_row = self._db.query_one(
            "SELECT * FROM task_budgets WHERE task_id = ?", (row["id"],)
        )
        if budget_row is None:
            raise TaskNotFound(f"task {row['id']} has no budget row")
        auth_rows = self._db.query_all(
            "SELECT * FROM target_authorizations WHERE task_id = ? ORDER BY ordinal",
            (row["id"],),
        )
        return Task(
            id=row["id"],
            state=TaskState(row["state"]),
            state_reason=row["state_reason"],
            state_version=int(row["state_version"]),
            title=row["title"],
            instructions=row["instructions"],
            source_channel=row["source_channel"],
            submission_key=row["submission_key"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            skill_version_id=row["skill_version_id"],
            budget=Budget(
                max_wall_sec=int(budget_row["max_wall_sec"]),
                max_model_calls=int(budget_row["max_model_calls"]),
                max_cost_micro_usd=int(budget_row["max_cost_micro_usd"]),
                max_actions=int(budget_row["max_actions"]),
                used_model_calls=int(budget_row["used_model_calls"]),
                used_cost_micro_usd=int(budget_row["used_cost_micro_usd"]),
                used_actions=int(budget_row["used_actions"]),
            ),
            authorizations=tuple(self._row_to_auth(a) for a in auth_rows),
        )

    @staticmethod
    def _row_to_auth(row: Any) -> TargetAuthorization:
        return TargetAuthorization(
            id=row["id"],
            task_id=row["task_id"],
            kind=row["kind"],
            origin=row["origin"],
            path_prefix=row["path_prefix"],
            label=row["label"],
            ordinal=int(row["ordinal"]),
            granted_at=row["granted_at"],
            revoked_at=row["revoked_at"],
        )
