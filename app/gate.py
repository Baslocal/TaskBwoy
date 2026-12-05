"""M5 Action Gate — deterministic decision on a proposed ``next_action``.

In M5 the Gate implements steps 1–3 and 5 of ``02 § Action Gate`` (schema is
already enforced by :func:`app.next_action.parse_next_action`; credential use and
approval are deferred to M8/M6 and fail closed here). It is a pure decision over
the task's CURRENT state read on the caller's transaction ``conn`` — authority is
re-derived against the live ``target_authorizations`` snapshot (never the
observation's stored ``covering_target_ref``), so a target revoked after its
covering observation was stored is rejected. The caller (the planner loop) writes
the ``actions`` row with this decision and, on the allowed path, applies the
budget check before dispatching.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Connection

from .errors import InvalidRequest
from .next_action import (
    AnyNextAction,
    ClickAction,
    DownloadAction,
    ExtractAction,
    FillCredentialAction,
    FinishAction,
    GiveUpAction,
    NavigateAction,
    PressKeyAction,
    RequestHandoffAction,
    RequestTargetAction,
    SelectOptionAction,
    TypeAction,
)
from .observations import (
    ActiveAuthorization,
    StoredObservation,
    _active_authorizations_tx,
    _covering_target_ref,
    _row_to_obs,
)
from .targets import normalize_url

# The complete set of machine ``gate_reason`` tokens a rejection can carry.
GATE_REASONS: frozenset[str] = frozenset({
    "foreign_target",          # authorization not active here / does not cover the page
    "target_revoked",          # cites an authorization that exists but was revoked
    "navigate_out_of_scope",   # navigate URL falls outside the cited authorization's scope
    "page_unauthorized",       # the current page is covered by no active authorization
    "stale_observation",       # observation_id is not the latest observation
    "unknown_element",         # element ref is not in the latest observation
    "no_observation",          # no observation exists yet for the page action
    "credentials_unavailable", # Broker down/not configured (fail closed, M8)
    "credential_not_found",    # fill_credential names no non-deleted credential (M8)
    "credential_origin_mismatch",  # the credential's bound origins exclude the page (M8)
    "handoff_unavailable",     # request_handoff before M11
    "invalid_target_url",      # request_target.url is not a valid http(s) URL
})

# M6 Gate step 6 (Approval Policy, A4). A matched rule yields a non-allowed,
# non-rejected decision (approval_required) carrying one of these reason tokens,
# shown to the operator on the approval. Skills may add rules at M7; never lower.
APPROVAL_REASONS: frozenset[str] = frozenset({
    "download_requires_approval",                   # every download
    "submit_requires_approval",                     # type submit on a non-operator target
    "discovered_target_requires_approval",          # interaction with a discovered target
    "always_require",                               # action type in [approval].always_require
    "request_target",                               # request_target: approve a discovered URL
    "skill_requires_approval",                      # M7: the pinned skill's approval.raise
    "credential_requires_approval",                 # M8 (A4): first use of a credential in a task
})


@dataclass(frozen=True)
class SkillRaise:
    """The pinned skill version's additive approval raises (M7). A matching action
    type OR a cited authorization whose origin is listed holds the action for
    approval. Skills ADD requirements only; they never remove the fixed rules."""

    action_types: frozenset[str] = frozenset()
    origins: frozenset[str] = frozenset()


# Element actions carry observation_id + element and need freshness/membership checks.
# fill_credential (M8) is one too — it fills a located element via the Injector.
_ELEMENT_ACTIONS = (ClickAction, TypeAction, SelectOptionAction, ExtractAction, DownloadAction,
                    FillCredentialAction)
# The discovered-target interaction rule applies to these element/key action types.
_DISCOVERED_GATED = (ClickAction, TypeAction, SelectOptionAction, PressKeyAction)


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str | None  # GATE_REASONS / APPROVAL_REASONS token; None when allowed
    target_authorization_id: str | None
    observation_id: str | None
    approval_required: bool = False
    approval_kind: str | None = None      # 'action' | 'target' when approval_required
    requested_origin: str | None = None   # approval_kind == 'target'
    requested_prefix: str | None = None   # approval_kind == 'target'
    credential_ref_id: str | None = None  # M8 fill_credential: the resolved credential

    @property
    def gate_decision(self) -> str:
        if self.approval_required:
            return "approval_required"
        return "allowed" if self.allowed else "rejected"


def _reject(reason: str) -> GateDecision:
    return GateDecision(allowed=False, reason=reason, target_authorization_id=None,
                        observation_id=None)


def _approval_action(base: GateDecision, reason: str) -> GateDecision:
    """An otherwise-allowed browser action that Gate step 6 holds for approval.
    Keeps the resolved authorization/observation so the approved action dispatches
    exactly as the gate validated it."""
    return GateDecision(
        allowed=False, reason=reason, target_authorization_id=base.target_authorization_id,
        observation_id=base.observation_id, approval_required=True, approval_kind="action",
        credential_ref_id=base.credential_ref_id)


def _approval_target(origin: str, prefix: str) -> GateDecision:
    """A request_target: a discovered URL the operator must authorize. Grants no
    authority by itself (origin/prefix are only the REQUESTED scope)."""
    return GateDecision(
        allowed=False, reason="request_target", target_authorization_id=None,
        observation_id=None, approval_required=True, approval_kind="target",
        requested_origin=origin, requested_prefix=prefix)


def _latest_observation_tx(conn: Connection, task_id: str) -> StoredObservation | None:
    row = conn.execute(
        "SELECT * FROM observations WHERE task_id = ? ORDER BY obs_seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return _row_to_obs(row) if row is not None else None


def _element_refs(obs: StoredObservation) -> set[str]:
    import json

    try:
        data = json.loads(obs.sanitized_json)
    except (ValueError, TypeError):
        return set()
    return {str(e.get("ref")) for e in data.get("elements", []) if e.get("ref")}


def _membership_reason(
    conn: Connection, task_id: str, ref: str, active_ids: set[str]
) -> str | None:
    """None if ``ref`` is an active authorization of the task; else the precise
    rejection token (distinguishing a revoked ref from a foreign one)."""
    if ref in active_ids:
        return None
    revoked = conn.execute(
        "SELECT 1 FROM target_authorizations WHERE id = ? AND task_id = ? "
        "AND revoked_at IS NOT NULL",
        (ref, task_id),
    ).fetchone()
    return "target_revoked" if revoked is not None else "foreign_target"


def evaluate_action(
    conn: Connection, task_id: str, action: AnyNextAction, *,
    always_require: frozenset[str] = frozenset(),
    skill_raise: SkillRaise | None = None,
    credentials_enabled: bool = False,
    broker_available: bool = False,
) -> GateDecision:
    """Decide whether ``action`` may proceed, reading current state on ``conn``.
    Returns allowed, rejected, or (M6/M7/M8) approval_required.

    ``credentials_enabled``/``broker_available`` (M8) are passed by the caller (which
    holds the credential service / Broker handle): a ``fill_credential`` fails closed
    with ``credentials_unavailable`` when the Broker is not configured or unreachable.
    """
    # Control actions and later-milestone capabilities.
    if isinstance(action, FinishAction | GiveUpAction):
        return GateDecision(True, None, None, None)
    if isinstance(action, RequestHandoffAction):
        return _reject("handoff_unavailable")
    if isinstance(action, RequestTargetAction):
        # The planner asks to authorize a newly DISCOVERED url. Its observation of
        # that page granted no authority; the operator decides (origin/prefix below
        # are only the REQUESTED scope, materialized on approval).
        try:
            origin, prefix = normalize_url(action.url)
        except InvalidRequest:
            return _reject("invalid_target_url")
        return _approval_target(origin, prefix)

    # Browser actions (navigate + element/page incl. download), all cite target_ref.
    auths = _active_authorizations_tx(conn, task_id)
    auth_by_id = {a.id: a for a in auths}
    active_ids = set(auth_by_id)
    target_ref = action.target_ref

    if isinstance(action, NavigateAction):
        reason = _membership_reason(conn, task_id, target_ref, active_ids)
        if reason is not None:
            return _reject(reason)
        covering = _covering_target_ref(action.url, auths, cited_target_ref=target_ref)
        if covering != target_ref:
            return _reject("navigate_out_of_scope")
        base = GateDecision(True, None, target_ref, None)
        return _apply_step6(action, auth_by_id[target_ref], base, always_require, skill_raise)

    # Page actions operate on the latest observation of the current page.
    latest = _latest_observation_tx(conn, task_id)
    if latest is None:
        return _reject("no_observation")

    observation_id_out: str | None = None
    if isinstance(action, _ELEMENT_ACTIONS):
        if action.observation_id != latest.id:
            return _reject("stale_observation")
        if action.element not in _element_refs(latest):
            return _reject("unknown_element")
        observation_id_out = latest.id

    reason = _membership_reason(conn, task_id, target_ref, active_ids)
    if reason is not None:
        return _reject(reason)
    covering = _covering_target_ref(latest.url, auths, cited_target_ref=target_ref)
    if covering is None:
        return _reject("page_unauthorized")
    if covering != target_ref:
        return _reject("foreign_target")

    base = GateDecision(True, None, target_ref, observation_id_out)
    if isinstance(action, FillCredentialAction):
        # Gate step 4 (credential use): authority + freshness have passed above; now
        # the credential must exist, be bound to this page's origin, and the Broker
        # must be reachable — else fail closed. First use in the task needs approval.
        step4 = _apply_step4(conn, task_id, action, auth_by_id[target_ref], base,
                             credentials_enabled=credentials_enabled,
                             broker_available=broker_available)
        # Compose with step 6: a rejection or the A4 first-use approval is terminal for
        # this action (fail-closed precedence, single approval). Otherwise the fixed
        # credential checks passed, so the step-6 raises (M7 skill action/origin raises,
        # [approval].always_require) still apply to a SUBSEQUENT credential use — the
        # M7 additive policy is never bypassed. step 6 holds the action for at most one
        # approval and carries the resolved credential_ref_id through.
        if not step4.allowed:
            return step4
        return _apply_step6(action, auth_by_id[target_ref], step4, always_require,
                            skill_raise)
    return _apply_step6(action, auth_by_id[target_ref], base, always_require, skill_raise)


def _apply_step4(
    conn: Connection, task_id: str, action: FillCredentialAction, auth: ActiveAuthorization,
    base: GateDecision, *, credentials_enabled: bool, broker_available: bool,
) -> GateDecision:
    """Gate step 4 for ``fill_credential``. The current page is covered by ``auth``
    (checked above), so ``auth.origin`` is the live page origin. Skills can only ADD
    approval; this never lowers the fixed credential rules."""
    import json

    if not credentials_enabled:
        return _reject("credentials_unavailable")  # no Broker configured: fail closed
    cred = conn.execute(
        "SELECT id, bound_origins_json FROM credential_refs WHERE name = ? AND deleted_at IS NULL",
        (action.credential_ref,),
    ).fetchone()
    if cred is None:
        return _reject("credential_not_found")
    bound = set(json.loads(cred["bound_origins_json"]))
    if auth.origin not in bound:
        return _reject("credential_origin_mismatch")
    if not broker_available:
        return _reject("credentials_unavailable")  # Broker outage: fail closed
    cred_id = str(cred["id"])
    resolved = GateDecision(
        allowed=True, reason=None, target_authorization_id=base.target_authorization_id,
        observation_id=base.observation_id, credential_ref_id=cred_id)
    # A4: the FIRST use of each credential within a task requires operator approval. A
    # prior grant for this (task, credential) means it was already approved+used.
    prior = conn.execute(
        "SELECT 1 FROM credential_grants g JOIN actions a ON a.id = g.action_id "
        "WHERE a.task_id = ? AND g.credential_ref_id = ? LIMIT 1", (task_id, cred_id),
    ).fetchone()
    if prior is None:
        return _approval_action(resolved, "credential_requires_approval")
    return resolved


def _apply_step6(
    action: AnyNextAction, auth: ActiveAuthorization, base: GateDecision,
    always_require: frozenset[str], skill_raise: SkillRaise | None,
) -> GateDecision:
    """Gate step 6 (Approval Policy, A4) on an otherwise-allowed browser action.
    Returns ``base`` (allowed) or an approval_required decision. The authority and
    freshness checks (steps 3–4) have already passed; step 6 only decides whether a
    valid action is held for operator approval. Skills add rules at M7; never lower."""
    kind = auth.kind
    if isinstance(action, DownloadAction):
        return _approval_action(base, "download_requires_approval")
    if isinstance(action, TypeAction) and action.submit and kind != "operator_provided":
        return _approval_action(base, "submit_requires_approval")
    if isinstance(action, _DISCOVERED_GATED) and kind == "operator_approved_discovered":
        return _approval_action(base, "discovered_target_requires_approval")
    if action.type in always_require:
        return _approval_action(base, "always_require")
    # M7: the pinned skill version's additive approval raises — a listed action type
    # OR a cited authorization whose origin is listed. Additive only (never lowers).
    if skill_raise is not None and (
        action.type in skill_raise.action_types or auth.origin in skill_raise.origins
    ):
        return _approval_action(base, "skill_requires_approval")
    return base


def _parse_iso(ts: str) -> datetime:
    cleaned = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def check_dispatch_budget(conn: Connection, task_id: str, *, now_iso: str) -> str | None:
    """Terminal budget check applied on the allowed → dispatch path (Gate step 5).

    Returns a ``budget_actions_exceeded`` / ``budget_wall_exceeded`` token when
    dispatching one more action would exceed the task budget, else ``None``. These
    are terminal task failures (not planner feedback); the caller fails the task.
    """
    budget = conn.execute(
        "SELECT used_actions, max_actions, max_wall_sec FROM task_budgets WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if budget is None:
        return None
    if budget["used_actions"] + 1 > budget["max_actions"]:
        return "budget_actions_exceeded"
    task = conn.execute("SELECT started_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
    started_at = task["started_at"] if task is not None else None
    if started_at is not None:
        elapsed = (_parse_iso(now_iso) - _parse_iso(started_at)).total_seconds()
        if elapsed > budget["max_wall_sec"]:
            return "budget_wall_exceeded"
    return None


def wall_exceeded(conn: Connection, task_id: str, *, now_iso: str) -> bool:
    """Wall-clock check applied before a model call / each cycle (Gate step 5)."""
    row = conn.execute(
        "SELECT b.max_wall_sec AS max_wall_sec, t.started_at AS started_at "
        "FROM task_budgets b JOIN tasks t ON t.id = b.task_id WHERE b.task_id = ?",
        (task_id,),
    ).fetchone()
    if row is None or row["started_at"] is None:
        return False
    elapsed = (_parse_iso(now_iso) - _parse_iso(row["started_at"])).total_seconds()
    return bool(elapsed > row["max_wall_sec"])
