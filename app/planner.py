"""M5 Planner Loop — the Coordinator-owned driver of running tasks.

One cycle per running task that has no in-flight action: build context → model
call (planner) → parse → Gate+write-ahead dispatch (atomic) → execute → observe,
or finish → completion verification. This is the ONLY driver of running tasks; the
M3/M4 Dispatcher still owns queued → starting provisioning and runs beside it.

All blocking DB / artifact work is offloaded with ``asyncio.to_thread`` so a cycle
never stalls the event loop or the UDS heartbeat reader. The gateway's own reserve
/ settle transactions are already offloaded internally.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from . import approvals, dispatch
from .artifacts import ArtifactStorageError
from .clock import utcnow_iso
from .config import ApprovalConfig, ModelsConfig
from .context import build_planner_messages
from .credentials import CredentialService
from .db import Database
from .errors import CredentialNotFound, CredentialsUnavailable
from .gate import SkillRaise, wall_exceeded
from .gateway import (
    ModelBudgetExceededError,
    ModelCallCancelledError,
    ModelGateway,
    ModelUnavailableError,
)
from .injector_client import InjectorUnavailableError
from .logging import log
from .next_action import (
    AnyNextAction,
    FillCredentialAction,
    FinishAction,
    NextActionError,
    parse_next_action,
)
from .observations import (
    ObservationSanitizer,
    ObservationStore,
    RawObservation,
    StoredObservation,
)
from .skills import SkillExecContext, SkillService
from .state import TaskState, is_terminal
from .uds import ChannelError
from .ulid import new_ulid
from .verifier import CompletionVerifier

_SUB = "planner"
_POLL_SEC = 0.5


def _skill_raise(exec_ctx: SkillExecContext | None) -> SkillRaise | None:
    """The pinned skill's additive approval raises for the Gate, or None (no skill)."""
    if exec_ctx is None:
        return None
    return SkillRaise(action_types=exec_ctx.raise_action_types,
                      origins=exec_ctx.raise_origins)


def _extract_json(text: str) -> object:
    """Parse the first top-level JSON object out of a model completion, tolerating
    surrounding prose or a ```-fence. Raises ``NextActionError`` if none is found."""
    s = text.strip()
    if s.startswith("```"):
        s = s[3:]
        if s[:4].lower() == "json":
            s = s[4:]
        s = s.split("```", 1)[0]
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise NextActionError("no JSON object in planner output")
    try:
        return json.loads(s[start:end + 1])
    except (ValueError, TypeError) as exc:
        raise NextActionError(f"planner output is not valid JSON: {type(exc).__name__}") from exc


class PlannerLoop:
    def __init__(
        self,
        db: Database,
        manager: object,  # RunnerManager (Any to avoid an import cycle)
        gateway: ModelGateway,
        models: ModelsConfig,
        artifacts: object,  # ArtifactStore
        observations: ObservationStore,
        *,
        action_timeout_sec: float,
        approval: ApprovalConfig | None = None,
        skills: SkillService | None = None,
        credentials: CredentialService | None = None,
        grant_ttl_sec: int = 30,
        poll_sec: float = _POLL_SEC,
        on_persistence_fault: Callable[[str], None] | None = None,
    ) -> None:
        self._db = db
        self._manager = manager
        self._gateway = gateway
        self._models = models
        self._approval = approval or ApprovalConfig()
        self._always_require = frozenset(self._approval.always_require)
        # M7: the skill registry. When a task pinned a skill version, its execution
        # context (route selection, additive approval raises, result requirements)
        # is loaded per cycle and applied to that task's planning / gating / verify.
        self._skills = skills
        # M8: the credential service (Broker client). fill_credential gates against it
        # and, once approved, fills via the per-runner Injector against a one-use grant.
        self._credentials = credentials
        self._grant_ttl = grant_ttl_sec
        self._artifacts = artifacts
        self._observations = observations
        # Fail-closed escalation: invoked only when the authoritative writer cannot
        # persist a required terminal reconciliation (see _execute_dispatched). The
        # lifecycle wires this to the health surface so the fault is non-silent.
        self._on_persistence_fault = on_persistence_fault
        self._sanitizer = ObservationSanitizer()
        self._verifier = CompletionVerifier(
            gateway, max_invalid_output_retries=models.max_invalid_output_retries)
        self._action_timeout_sec = float(action_timeout_sec)
        self._poll = poll_sec
        self._stop = asyncio.Event()
        self._current: asyncio.Task[bool] | None = None

    # -- selection --------------------------------------------------------------

    def _claim_runnable(self) -> tuple[str, str] | None:
        # A running task is claimable when it has no awaiting_approval action (those
        # sit in the awaiting_approval STATE and are excluded anyway). A running task
        # that carries a 'dispatched' action is an approved action to RESUME: the
        # cycle executes it (see _resume_dispatched_action). Between normal cycles a
        # running task never carries a dispatched action (it is settled in-cycle;
        # a crash leftover is reconciled to outcome_unknown by A6 before the loop).
        rows = self._db.query_all(
            "SELECT id, instructions FROM tasks WHERE state = 'running' AND id NOT IN "
            "(SELECT task_id FROM actions WHERE status = 'awaiting_approval') "
            "ORDER BY created_at, id LIMIT 20"
        )
        for row in rows:
            # Resume only a task whose runner is LIVE. A crash-orphaned running task
            # (DB session but no live executor channel after an unclean restart) is
            # left to A6 runner reconciliation to abort — never resumed here, so it
            # cannot be falsely completed from stale observations or burn budget.
            if self._manager.has_live_session(row["id"]):  # type: ignore[attr-defined]
                return (row["id"], row["instructions"])
        return None

    async def run_once(self) -> bool:
        """Advance at most one running task by one cycle. Returns True if it did."""
        # Expire overdue pending approvals first: each fails its task
        # (approval_expired, terminal) and its runner is released so the slot frees.
        expired = await asyncio.to_thread(
            lambda: approvals.sweep_expired(self._db, now_iso=utcnow_iso()))
        for tid in expired:
            try:
                await self._manager.release(tid)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - loop survives; health reflects state
                log("planner_runner_release_error", subsystem=_SUB, level="ERROR",
                    msg=f"runner release failed for {tid}: {exc}", task_id=tid,
                    err_type=type(exc).__name__)
        claimed = await asyncio.to_thread(self._claim_runnable)
        if claimed is None:
            return bool(expired)
        task_id, instructions = claimed
        try:
            await self._cycle(task_id, instructions)
        except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the loop
            log("planner_cycle_error", subsystem=_SUB, level="ERROR",
                msg=f"planner cycle failed for {task_id}: {exc}", task_id=task_id,
                err_type=type(exc).__name__)
        # The planner owns runner teardown for tasks it drives to a terminal state:
        # once the task is terminal, release its runner so the max_concurrent slot
        # frees. Without this a completed/failed task strands an idle runner that
        # starves every subsequent task until a restart. A release failure must not
        # kill the loop (it already degrades the runner subsystem for /v1/health).
        if await asyncio.to_thread(self._task_is_terminal, task_id):
            # M8: on terminal runner cleanup, revoke any outstanding credential grants
            # for this task's session (defensive — grants are one-use + short-lived).
            if self._credentials is not None:
                sess = await asyncio.to_thread(self._manager.active_session, task_id)  # type: ignore[attr-defined]
                if sess is not None:
                    await asyncio.to_thread(self._credentials.revoke_session_grants, sess.id)
            try:
                await self._manager.release(task_id)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - loop survives; health reflects state
                log("planner_runner_release_error", subsystem=_SUB, level="ERROR",
                    msg=f"runner release failed for {task_id}: {exc}", task_id=task_id,
                    err_type=type(exc).__name__)
        return True

    # -- one cycle --------------------------------------------------------------

    async def _cycle(self, task_id: str, instructions: str) -> None:
        now = utcnow_iso()
        if await asyncio.to_thread(self._wall_exceeded, task_id, now):
            await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                    reason="budget_wall_exceeded", actor="gate")
            return
        # M6 resume: an approved action was dispatched (write-ahead) by the operator's
        # approval; execute it now — exactly once — instead of planning a new one.
        resume = await asyncio.to_thread(self._resume_dispatched_action, task_id)
        if resume is not None:
            action_obj, action_id, cited = resume
            await self._execute_dispatched(task_id, action_obj, action_id, cited)
            return
        # M7: the pinned skill's execution context (route selection, approval raises,
        # result requirements) for THIS task, or None when it used no skill.
        exec_ctx = await asyncio.to_thread(self._skill_exec_context, task_id)
        latest = await asyncio.to_thread(self._observations.latest_for_task, task_id)
        # M8: surface available credential METADATA (names/kinds/origins — never
        # values) so the planner can cite credential_ref for a fill_credential.
        creds = None
        if self._credentials is not None and self._credentials.enabled:
            creds = await asyncio.to_thread(self._credentials.list_credentials)
        messages = await asyncio.to_thread(
            build_planner_messages, self._db, task_id=task_id, instructions=instructions,
            latest_observation=latest, available_credentials=creds,
        )

        action = None
        planner_call_id = ""
        for _ in range(self._models.max_invalid_output_retries + 1):
            # Wall budget is checked before EVERY model call (incl. each retry).
            if await asyncio.to_thread(self._wall_exceeded, task_id, utcnow_iso()):
                await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                        reason="budget_wall_exceeded", actor="gate")
                return
            try:
                call = await self._gateway.complete(
                    task_id=task_id, purpose="planner", messages=messages,
                    route_override=exec_ctx.route_planner if exec_ctx else None)
            except ModelCallCancelledError:
                # The task left 'running' (e.g. operator abort) before this attempt
                # was reserved: no call was made and no budget reserved. The task has
                # already transitioned under its own path — abandon the cycle; do NOT
                # fabricate a budget/model failure on an already-terminal task.
                return
            except ModelBudgetExceededError as exc:
                await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                        reason=exc.reason, actor="planner")
                return
            except ModelUnavailableError:
                await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                        reason="model_unavailable", actor="planner")
                return
            planner_call_id = call.model_call_id
            try:
                action = parse_next_action(_extract_json(call.text))
                break
            except NextActionError as exc:
                await asyncio.to_thread(self._gateway.mark_invalid_output, call.model_call_id)
                action = None
                # Re-request with the error note so the retry can correct itself.
                messages = [*messages, {"role": "user", "content":
                            f"Your previous response was not a valid next_action ({exc}). "
                            "Return exactly one valid next_action JSON object."}]
        if action is None:
            await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                    reason="planner_invalid_output", actor="planner")
            return

        cred_enabled = self._credentials.enabled if self._credentials else False
        broker_ok = False
        if cred_enabled and isinstance(action, FillCredentialAction) and self._credentials:
            # Only probe Broker health when it matters (a fill_credential this cycle).
            broker_ok = await asyncio.to_thread(self._credentials.broker_healthy)
        commit = await asyncio.to_thread(
            dispatch.gate_and_commit, self._db, task_id=task_id, action=action,
            planner_call_id=planner_call_id, now_iso=utcnow_iso(),
            always_require=self._always_require,
            approval_timeout_sec=self._approval.timeout_sec,
            skill_raise=_skill_raise(exec_ctx),
            credentials_enabled=cred_enabled, broker_available=broker_ok,
        )
        # task_not_running / in_flight: the task was aborted or already has an
        # in-flight action between claim and this atomic gate txn — abandon the cycle.
        # awaiting_approval: the Gate (step 6) or request_target suspended the task on
        # a durable approval; it is now in the awaiting_approval STATE and _claim_runnable
        # will not pick it up until an operator decision resumes it.
        if commit.kind in ("rejected", "give_up", "budget_failed", "task_not_running",
                           "in_flight", "awaiting_approval"):
            return
        if commit.kind == "finish" and isinstance(action, FinishAction):
            await self._verify_finish(task_id, instructions, action, commit.action_id or "",
                                      exec_ctx)
        elif (commit.kind == "dispatched" and commit.action_id is not None
              and commit.decision is not None):
            await self._execute_dispatched(task_id, action, commit.action_id,
                                           commit.decision.target_authorization_id)

    # -- execution --------------------------------------------------------------

    async def _execute_dispatched(
        self, task_id: str, action: object, action_id: str, cited_target_ref: str | None,
    ) -> None:
        session = await asyncio.to_thread(self._manager.active_session, task_id)  # type: ignore[attr-defined]
        if session is None:
            await self._runner_lost(task_id, action_id)
            return
        if isinstance(action, FillCredentialAction):
            # M8: an approved fill_credential is executed by the per-runner Injector
            # against a one-use grant (NOT the executor), then the page is re-observed.
            resp = await self._fill_credential(task_id, action, action_id, session,
                                               cited_target_ref)
            if resp is None:
                return  # already settled on a credential/injector failure path
        else:
            exec_action = dispatch.executor_action(action)  # type: ignore[arg-type]
            try:
                resp = await self._manager.execute_action(  # type: ignore[attr-defined]
                    task_id, action_id, exec_action, action_timeout_sec=self._action_timeout_sec)
            except ChannelError:
                await self._runner_lost(task_id, action_id)
                return

        assert resp is not None  # both branches set a dict (fill path returns early on None)
        final_url = resp.get("final_url")
        observation = resp.get("observation")
        if not isinstance(observation, dict):
            await self._record_no_observation(task_id, action_id, final_url, resp.get("error_code"))
            return
        try:
            result = self._sanitizer.sanitize(RawObservation.model_validate(observation))
        except Exception as exc:  # noqa: BLE001 - untrusted executor payload; record failure
            log("observation_rejected", subsystem=_SUB, level="WARNING",
                msg=f"post-action observation rejected: {type(exc).__name__}", task_id=task_id,
                action_id=action_id, err_type=type(exc).__name__)
            await self._record_no_observation(task_id, action_id, final_url, "observation_rejected")
            return

        obs_id = new_ulid()
        screenshot_path: str | None = None
        if result.screenshot_bytes is not None:
            try:
                screenshot_path = await asyncio.to_thread(
                    self._artifacts.write_screenshot, task_id, obs_id,  # type: ignore[attr-defined]
                    result.screenshot_bytes)
            except (ArtifactStorageError, OSError):
                screenshot_path = None  # store the observation without the screenshot (truthful)
        sanitized = result.observation
        if screenshot_path is None and sanitized.has_screenshot:
            sanitized = sanitized.model_copy(update={"has_screenshot": False})
        status = "succeeded" if resp.get("status") == "succeeded" else "failed"
        try:
            stored = await asyncio.to_thread(
                dispatch.record_action_result, self._db, obs_id=obs_id, action_id=action_id,
                task_id=task_id, runner_session_id=session.id, status=status, sanitized=sanitized,
                element_href_urls=result.element_href_urls, cited_target_ref=cited_target_ref,
                screenshot_path=screenshot_path, final_url=final_url)
        except asyncio.CancelledError:
            # The to_thread worker cannot be interrupted mid-write, so the observation
            # (which references this screenshot) may already be durably committed.
            # Do NOT remove the screenshot here — deleting it could dangle a committed
            # observation. Leave any orphan to normal artifact cleanup.
            raise
        except Exception as exc:  # noqa: BLE001 - result persistence failed AFTER execution
            # The action HAS executed but its result could not be durably recorded.
            # Do not leave it permanently 'dispatched'. Retain write-ahead semantics
            # (the uncertain action is NEVER re-executed) by reconciling it to
            # outcome_unknown AND failing the task closed in ONE atomic transaction
            # (no split-txn window, no stale-observation replan).
            if screenshot_path is not None:
                with contextlib.suppress(Exception):
                    self._artifacts.remove(screenshot_path)  # type: ignore[attr-defined]
            log("result_persist_failed", subsystem=_SUB, level="ERROR",
                msg=f"action result persistence failed: {type(exc).__name__}", task_id=task_id,
                action_id=action_id, err_type=type(exc).__name__)
            try:
                await asyncio.to_thread(
                    dispatch.settle_action_and_fail_task, self._db, action_id=action_id,
                    task_id=task_id, running_action_status="outcome_unknown",
                    fail_reason="result_persist_failed")
            except Exception as reconcile_exc:  # noqa: BLE001 - writer could not reconcile
                # The authoritative writer could not even commit the terminal
                # reconciliation. Do NOT silently suppress and strand the task.
                # Fail closed via the existing health architecture (non-silent) and
                # leave the row 'dispatched' for the next-boot A6 recovery backstop
                # (never a new recovery service / retry loop).
                self._report_persistence_fault(task_id, action_id, reconcile_exc)
            return
        if stored is None and screenshot_path is not None:
            # The result was dropped (a late-result / terminal-task race settled the
            # action without storing a fresh observation), so no observation row owns
            # this screenshot: remove the orphan artifact.
            with contextlib.suppress(Exception):
                self._artifacts.remove(screenshot_path)  # type: ignore[attr-defined]

    async def _fill_credential(
        self, task_id: str, action: FillCredentialAction, action_id: str, session: object,
        cited_target_ref: str | None,
    ) -> dict[str, Any] | None:
        """Issue a one-use grant, have the Injector fill the element, settle the grant,
        then re-observe the page so the action settles with a fresh observation (like
        any other action). Returns an executor-shaped resp, or None when it already
        settled the action on a failure path. No credential value is handled here."""
        if self._credentials is None:
            await self._record_no_observation(task_id, action_id, None, "credentials_unavailable")
            return None
        ctx = await asyncio.to_thread(self._fill_context, action_id, cited_target_ref)
        if ctx is None:
            await self._record_no_observation(
                task_id, action_id, None, "credential_context_missing")
            return None
        cred_ref_id, origin = ctx
        sid = session.id  # type: ignore[attr-defined]
        try:
            grant_id = await asyncio.to_thread(
                self._credentials.issue_grant, action_id=action_id, credential_ref_id=cred_ref_id,
                task_id=task_id, runner_session_id=sid, origin=origin, ttl_sec=self._grant_ttl)
        except (CredentialsUnavailable, CredentialNotFound):
            await self._record_no_observation(task_id, action_id, None, "credentials_unavailable")
            return None
        try:
            fill = await self._manager.fill_credential(  # type: ignore[attr-defined]
                task_id, grant_id=grant_id, element=action.element)
        except (ChannelError, InjectorUnavailableError):
            await asyncio.to_thread(self._credentials.settle_grant, action_id=action_id,
                                    task_id=task_id, outcome="fill_failed")
            await self._record_no_observation(task_id, action_id, None, "injector_unavailable")
            return None
        filled = fill.get("status") == "filled"
        await asyncio.to_thread(self._credentials.settle_grant, action_id=action_id,
                                task_id=task_id, outcome="filled" if filled else "fill_failed")
        try:
            obs = await self._manager.observe(  # type: ignore[attr-defined]
                task_id, timeout=float(self._action_timeout_sec) + 15.0)
        except ChannelError:
            await self._runner_lost(task_id, action_id)
            return None
        return {"status": "succeeded" if filled else "failed", "final_url": obs.get("final_url"),
                "observation": obs.get("observation"),
                "error_code": None if filled else fill.get("error_code")}

    def _fill_context(self, action_id: str, cited_target_ref: str | None) -> tuple[str, str] | None:
        """(credential_ref_id, bound origin) for a fill_credential action, read fresh."""
        if cited_target_ref is None:
            return None
        row = self._db.query_one("SELECT credential_ref_id FROM actions WHERE id = ?", (action_id,))
        if row is None or row["credential_ref_id"] is None:
            return None
        auth = self._db.query_one(
            "SELECT origin FROM target_authorizations WHERE id = ?", (cited_target_ref,))
        if auth is None:
            return None
        return (str(row["credential_ref_id"]), str(auth["origin"]))

    async def _runner_lost(self, task_id: str, action_id: str) -> None:
        # Atomic: settle the lost action outcome_unknown AND fail the task closed in
        # ONE transaction (no split-txn strand). If the task is already terminal the
        # action is still settled outcome_unknown and no transition is forced.
        await asyncio.to_thread(
            dispatch.settle_action_and_fail_task, self._db, action_id=action_id,
            task_id=task_id, running_action_status="outcome_unknown", fail_reason="runner_lost")

    async def _record_no_observation(
        self, task_id: str, action_id: str, final_url: str | None, error_code: str | None,
    ) -> None:
        # Fail-closed observation freshness: an execution that produced NO usable
        # observation (missing or sanitizer-rejected) means the Coordinator can no
        # longer vouch for the live browser page — regardless of the reported final
        # URL. It must NOT keep treating the prior observation as current. In ONE
        # atomic transaction the action is settled 'failed' and, if the task is still
        # running, the task is failed closed (observation_lost) — so no crash window
        # lets the next cycle gate a page action against the stale observation. If the
        # task already went terminal or the action was already reconciled (a
        # late-result race), the settlement is 'outcome_unknown'/'dropped' and no
        # failure is forced.
        await asyncio.to_thread(
            dispatch.settle_action_and_fail_task, self._db, action_id=action_id,
            task_id=task_id, running_action_status="failed", fail_reason="observation_lost",
            final_url=final_url, error_code=error_code)

    def _report_persistence_fault(self, task_id: str, action_id: str, exc: Exception) -> None:
        """Deterministic fail-closed response when the authoritative writer cannot
        persist a required terminal reconciliation: log ERROR and escalate to the
        health surface (non-silent). The action row is intentionally left
        ``dispatched`` for next-boot A6 recovery; it is never re-executed."""
        detail = (f"terminal reconciliation unpersistable for task {task_id} "
                  f"action {action_id} ({type(exc).__name__})")
        log("planner_persistence_fault", subsystem=_SUB, level="ERROR",
            msg="authoritative writer could not persist terminal reconciliation; failing "
                "closed (health degraded). Action left dispatched for next-boot recovery.",
            task_id=task_id, action_id=action_id, err_type=type(exc).__name__)
        if self._on_persistence_fault is not None:
            with contextlib.suppress(Exception):
                self._on_persistence_fault(detail)

    # -- completion verification ------------------------------------------------

    async def _verify_finish(
        self, task_id: str, instructions: str, action: FinishAction, finish_action_id: str,
        exec_ctx: SkillExecContext | None = None,
    ) -> None:
        # Wall budget before the verifier model call too (docs/03 § Budget Model).
        if await asyncio.to_thread(self._wall_exceeded, task_id, utcnow_iso()):
            await asyncio.to_thread(
                dispatch.fail_during_verification, self._db, task_id=task_id,
                finish_action_id=finish_action_id, reason="budget_wall_exceeded")
            return
        observations: list[StoredObservation] = await asyncio.to_thread(
            self._observations.list_for_task, task_id)
        try:
            outcome = await self._verifier.verify(
                task_id=task_id, instructions=instructions, result=action.result,
                observations=observations,
                required_fields=exec_ctx.required_fields if exec_ctx else (),
                route_override=exec_ctx.route_verifier if exec_ctx else None)
        except ModelCallCancelledError:
            # The task left 'running' (e.g. operator abort) before a verifier attempt
            # was reserved. The task has already transitioned; do NOT fabricate a
            # verification failure on an already-terminal task. Just free the in-flight
            # finish action (settle outcome_unknown if still dispatched).
            await asyncio.to_thread(dispatch.mark_outcome_unknown, self._db, task_id=task_id,
                                    action_id=finish_action_id)
            return
        except ModelBudgetExceededError as exc:
            await asyncio.to_thread(dispatch.fail_during_verification, self._db, task_id=task_id,
                                    finish_action_id=finish_action_id, reason=exc.reason)
            return
        except ModelUnavailableError:
            await asyncio.to_thread(dispatch.fail_during_verification, self._db, task_id=task_id,
                                    finish_action_id=finish_action_id, reason="model_unavailable")
            return
        result_json = json.dumps({"summary": action.result.summary, "data": action.result.data},
                                 separators=(",", ":"), ensure_ascii=False)
        if outcome.accepted:
            await asyncio.to_thread(
                dispatch.record_completion_accepted, self._db, task_id=task_id,
                finish_action_id=finish_action_id, verifier_call_id=outcome.verifier_call_id,
                result_json=result_json, reason=outcome.reason)
            return
        count = await asyncio.to_thread(
            dispatch.record_completion_rejected, self._db, task_id=task_id,
            finish_action_id=finish_action_id, verifier_call_id=outcome.verifier_call_id,
            reason=outcome.reason)
        if count >= dispatch.MAX_VERIFICATION_REJECTIONS:
            await asyncio.to_thread(dispatch.fail_task, self._db, task_id=task_id,
                                    reason="verification_failed", actor="verifier")

    # -- budget helper ----------------------------------------------------------

    def _wall_exceeded(self, task_id: str, now_iso: str) -> bool:
        return self._db.readonly(lambda c: wall_exceeded(c, task_id, now_iso=now_iso))

    def _task_is_terminal(self, task_id: str) -> bool:
        row = self._db.query_one("SELECT state FROM tasks WHERE id = ?", (task_id,))
        return row is not None and is_terminal(TaskState(row["state"]))

    def _skill_exec_context(self, task_id: str) -> SkillExecContext | None:
        if self._skills is None:
            return None
        return self._skills.execution_context(task_id)

    def _resume_dispatched_action(
        self, task_id: str,
    ) -> tuple[AnyNextAction, str, str | None] | None:
        """An operator-approved browser action was committed 'dispatched'
        (write-ahead) by ``approvals.approve`` but not yet executed. Return it,
        reconstructed from its stored ``params_json``, so the cycle executes it
        exactly once. Returns None in the normal case (no pending dispatch)."""
        row = self._db.query_one(
            "SELECT id, params_json, target_authorization_id FROM actions "
            "WHERE task_id = ? AND status = 'dispatched' AND action_type != 'finish' "
            "ORDER BY seq DESC LIMIT 1", (task_id,))
        if row is None:
            return None
        action = parse_next_action(json.loads(row["params_json"]))
        return (action, row["id"], row["target_authorization_id"])

    # -- loop lifecycle ---------------------------------------------------------

    async def loop(self) -> None:
        while not self._stop.is_set():
            self._current = asyncio.create_task(self.run_once())
            try:
                did_work = await self._current
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001 - run_once logs; the loop must survive
                did_work = False
            finally:
                self._current = None
            if did_work and not self._stop.is_set():
                continue  # keep draining runnable work promptly
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll)

    def stop(self) -> None:
        self._stop.set()
        if self._current is not None and not self._current.done():
            self._current.cancel()
