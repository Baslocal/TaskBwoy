"""M2 HTTP API: task create/list/get/abort, target revoke, audit read/verify.

Loopback only (no authentication in M2 — deferred to M9). Routes are registered
onto the FastAPI app built in ``app/lifecycle.py``. Domain errors are rendered
to a stable ``{"error": {"code", "message"}}`` body.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from . import approvals, audit
from .clock import utcnow_iso
from .errors import DomainError, InvalidRequest
from .health import AppState, apply_audit_result
from .targets import normalize_url
from .tasks import TaskService, TaskSubmission


class _AbortRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None


class _ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = None


class _StageSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest_yaml: str


class _ConfirmSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activate: bool = False


class _ActivateSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str


class _StoreCredentialRequest(BaseModel):
    # The credential-ingress body. `value` is transient: forwarded to the Broker and
    # never persisted/logged. extra="forbid" so no stray field smuggles anything.
    model_config = ConfigDict(extra="forbid")
    name: str
    kind: str
    bound_origins: list[str]
    value: str


def _approval_row_view(row: Any) -> dict[str, Any]:
    """Render one approval row for the task-detail API."""
    return {
        "approval_id": row["id"], "action_id": row["action_id"], "kind": row["kind"],
        "reason": row["reason"], "state": row["state"],
        "requested_origin": row["requested_origin"], "requested_prefix": row["requested_prefix"],
        "requested_at": row["requested_at"], "expires_at": row["expires_at"],
        "decided_at": row["decided_at"], "decided_via": row["decided_via"],
    }


def _error_body(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _origin_of(url: str | None) -> str | None:
    """Canonical ``scheme://host[:port]`` of a stored observation URL, or None for a
    non-http(s)/malformed one. Reuses the authority layer's ``normalize_url`` so the
    board's origin derivation matches target authorization exactly — host lower-cased,
    default ports dropped, userinfo rejected (never surfaced), and only the origin
    (no path or query, which could carry sensitive tokens) is returned."""
    if not url:
        return None
    try:
        origin, _ = normalize_url(url)
    except InvalidRequest:
        return None
    return origin


def _latest_origins(db: Any, task_ids: list[str]) -> dict[str, str]:
    """The current page ORIGIN (not full URL) of each given task, from its latest
    stored observation. Used only for the Task Board's live-task context; a page
    URL path is never exposed on the board. Defensive: any failure (e.g. a pre-M5
    DB without ``obs_seq``) yields no origins rather than failing the list."""
    if not task_ids:
        return {}
    placeholders = ",".join("?" for _ in task_ids)
    try:
        rows = db.query_all(
            "SELECT o.task_id AS task_id, o.url AS url FROM observations o "
            "JOIN (SELECT task_id, MAX(obs_seq) AS mx FROM observations "
            f"WHERE task_id IN ({placeholders}) GROUP BY task_id) m "
            "ON m.task_id = o.task_id AND m.mx = o.obs_seq",
            list(task_ids),
        )
    except Exception:  # noqa: BLE001 - the board must render even if this derivation fails
        return {}
    out: dict[str, str] = {}
    for r in rows:
        origin = _origin_of(r["url"])
        if origin is not None:
            out[r["task_id"]] = origin
    return out


def _observation_view(task_id: str, obs: Any) -> dict[str, Any]:
    """Render a stored observation for the task-detail API: the sanitized content
    (parsed), its authorization coverage, and a screenshot URL when one exists."""
    try:
        sanitized = json.loads(obs.sanitized_json)
    except (ValueError, TypeError):
        sanitized = None
    return {
        "id": obs.id,
        "url": obs.url,
        "title": obs.title,
        "covering_target_ref": obs.covering_target_ref,
        "obs_seq": obs.obs_seq,
        "action_id": obs.action_id,
        "created_at": obs.created_at,
        "sanitized": sanitized,
        "screenshot_url": (
            f"/v1/tasks/{task_id}/observations/{obs.id}/screenshot"
            if obs.screenshot_path else None
        ),
    }


def _model_call_view(row: Any) -> dict[str, Any]:
    """Render one model_calls row for Task Detail (docs/05 § Task Detail → Model
    calls). Prompts/completions are never stored, so none are exposed."""
    return {
        "id": row["id"], "purpose": row["purpose"], "route": row["route"],
        "provider": row["provider"], "model": row["model"], "outcome": row["outcome"],
        "input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"],
        "cost_micro_usd": row["cost_micro_usd"], "latency_ms": row["latency_ms"],
        "created_at": row["created_at"], "settled_at": row["settled_at"],
    }


def _action_view(row: Any) -> dict[str, Any]:
    """Render one action row for the task-detail API (no page content / secrets —
    only the typed proposal, Gate decision, and outcome)."""
    try:
        params = json.loads(row["params_json"])
    except (ValueError, TypeError):
        params = None
    return {
        "id": row["id"], "seq": row["seq"], "action_type": row["action_type"],
        "gate_decision": row["gate_decision"], "gate_reason": row["gate_reason"],
        "status": row["status"], "target_authorization_id": row["target_authorization_id"],
        "observation_id": row["observation_id"], "params": params,
        "proposed_at": row["proposed_at"], "finished_at": row["finished_at"],
    }


def register_api(app: FastAPI, state: AppState, service: TaskService) -> None:
    @app.exception_handler(DomainError)
    async def _domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_body(exc.code, exc.message)
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Map FastAPI's 422/{"detail":...} to TaskBwoy's 400 invalid_request envelope.
        details = [
            {"loc": [str(p) for p in err.get("loc", [])],
             "msg": str(err.get("msg", "")),
             "type": str(err.get("type", ""))}
            for err in exc.errors()
        ]
        body = _error_body("invalid_request", "request validation failed")
        body["error"]["details"] = details
        return JSONResponse(status_code=400, content=body)

    @app.post("/v1/tasks")
    async def create_task(submission: TaskSubmission) -> JSONResponse:
        if not state.audit_ok:
            return JSONResponse(
                status_code=503,
                content=_error_body("audit_unavailable", "audit chain unverified; intake refused"),
            )
        task, created = service.create(submission)
        return JSONResponse(status_code=201 if created else 200, content=task.as_dict())

    @app.get("/v1/tasks")
    async def list_tasks(
        state_filter: str | None = None,
        channel: str | None = None,
        skill: str | None = None,
        since: str | None = None,
        limit: int = 100,
    ) -> JSONResponse:
        tasks = service.list_tasks(
            state=state_filter, channel=channel, skill=skill, since=since, limit=limit)
        bodies = [t.as_dict() for t in tasks]
        # Task Board live-task context (docs/05 § Task Board): the current page origin
        # for tasks that have (or had) a live browser. Derived at the route layer from
        # the latest observation, like `runner` on the detail route — not part of the
        # frozen Task model. Queued waiting reasons and browser ownership are derived
        # by the client from /v1/status and task state (no per-task field exists).
        live = [b["id"] for b in bodies
                if b["state"] in ("running", "awaiting_approval", "operator_control")]
        origins = _latest_origins(state.db, live)
        for b in bodies:
            origin = origins.get(b["id"])
            if origin is not None:
                b["current_origin"] = origin
        return JSONResponse(content={"tasks": bodies})

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str) -> JSONResponse:
        body = service.get(task_id).as_dict()
        row = state.db.query_one(
            "SELECT id, pod_name, started_at, ready_at, ended_at, exit_reason "
            "FROM runner_sessions WHERE task_id = ? ORDER BY started_at DESC, id DESC LIMIT 1",
            (task_id,),
        )
        if row is not None:
            derived = ("ended" if row["ended_at"]
                       else "ready" if row["ready_at"] else "provisioning")
            body["runner"] = {
                "runner_id": row["id"], "pod_name": row["pod_name"], "state": derived,
                "started_at": row["started_at"], "ready_at": row["ready_at"],
                "ended_at": row["ended_at"], "exit_reason": row["exit_reason"],
            }
        if state.observations is not None:
            body["observations"] = [
                _observation_view(task_id, obs)
                for obs in state.observations.list_for_task(task_id)
            ]
        # M5: the planner's actions (present once the actions table exists).
        action_rows = state.db.query_all(
            "SELECT id, seq, action_type, gate_decision, gate_reason, status, "
            "target_authorization_id, observation_id, params_json, proposed_at, finished_at "
            "FROM actions WHERE task_id = ? ORDER BY seq",
            (task_id,),
        )
        if action_rows:
            body["actions"] = [_action_view(r) for r in action_rows]
        # M6: the task's approvals (present once the approvals table exists).
        approval_rows = state.db.query_all(
            "SELECT id, action_id, kind, reason, state, requested_origin, requested_prefix, "
            "requested_at, expires_at, decided_at, decided_via FROM approvals "
            "WHERE task_id = ? ORDER BY requested_at, id", (task_id,))
        if approval_rows:
            body["approvals"] = [_approval_row_view(r) for r in approval_rows]
        # M9 Task Detail: the model-call ledger (present once model_calls exists).
        mc_rows = state.db.query_all(
            "SELECT id, purpose, route, provider, model, outcome, input_tokens, "
            "output_tokens, cost_micro_usd, latency_ms, created_at, settled_at "
            "FROM model_calls WHERE task_id = ? ORDER BY created_at, id", (task_id,))
        if mc_rows:
            body["model_calls"] = [_model_call_view(r) for r in mc_rows]
        # M9 Task Detail: completion-verification verdict(s).
        cc_rows = state.db.query_all(
            "SELECT verdict, reason, created_at FROM completion_checks "
            "WHERE task_id = ? ORDER BY created_at, id", (task_id,))
        if cc_rows:
            body["completion_checks"] = [
                {"verdict": r["verdict"], "reason": r["reason"], "created_at": r["created_at"]}
                for r in cc_rows]
        # M9 Task Detail: the verified result (tasks.result_json), when present.
        result_row = state.db.query_one(
            "SELECT result_json FROM tasks WHERE id = ?", (task_id,))
        if result_row is not None and result_row["result_json"] is not None:
            try:
                body["result"] = json.loads(result_row["result_json"])
            except (ValueError, TypeError):
                body["result"] = None
        return JSONResponse(content=body)

    @app.get("/v1/tasks/{task_id}/observations/{obs_id}/screenshot")
    async def get_screenshot(task_id: str, obs_id: str) -> Any:
        if state.observations is None or state.artifacts is None:
            return JSONResponse(status_code=404,
                                content=_error_body("not_found", "no screenshot"))
        obs = state.observations.get(obs_id)
        # The observation must exist AND belong to this task (no cross-task reads).
        if obs is None or obs.task_id != task_id or not obs.screenshot_path:
            return JSONResponse(status_code=404,
                                content=_error_body("not_found", "screenshot not found"))
        # Path safety is enforced by the artifact store (containment check); a
        # pruned/missing file is a truthful 404.
        path = state.artifacts.resolve(obs.screenshot_path)
        if path is None:
            return JSONResponse(status_code=404,
                                content=_error_body("not_found", "screenshot not available"))
        return FileResponse(str(path), media_type="image/png")

    @app.post("/v1/tasks/{task_id}/abort")
    async def abort_task(task_id: str, body: _AbortRequest | None = None) -> JSONResponse:
        reason = body.reason if body is not None else None
        # If the task has a live runner, the Runner Manager owns the abort
        # (stop + confirm removal + close session + task→aborted). It raises
        # RunnerUnavailable (503) if removal cannot be confirmed.
        mgr = state.runner_manager
        if mgr is not None and mgr.active_session(task_id) is not None:
            await mgr.abort(task_id)
            return JSONResponse(content=service.get(task_id).as_dict())
        return JSONResponse(content=service.abort(task_id, reason).as_dict())

    @app.post("/v1/tasks/{task_id}/targets/{target_ref}/revoke")
    async def revoke_target(task_id: str, target_ref: str) -> JSONResponse:
        return JSONResponse(content=service.revoke_target(task_id, target_ref).as_dict())

    # -- M6 approvals -----------------------------------------------------------

    @app.get("/v1/approvals")
    async def list_approvals_route(request: Request) -> JSONResponse:
        state_filter = request.query_params.get("state", "pending")
        return JSONResponse(
            content={"approvals": approvals.list_approvals(state.db, state=state_filter)})

    @app.post("/v1/approvals/{approval_id}/approve")
    async def approve_route(
        approval_id: str, body: _ApprovalDecisionRequest | None = None,
    ) -> JSONResponse:
        note = body.note if body is not None else None
        # Re-derive the held action's Gate decision with the real credential context
        # (an approved fill_credential must re-pass step 4, not fail closed). Probe the
        # Broker OUTSIDE the writer transaction, mirroring the planner's planning-path.
        creds = state.credentials
        cred_enabled = creds.enabled if creds is not None else False
        broker_ok = (await asyncio.to_thread(creds.broker_healthy)
                     if (creds is not None and creds.enabled) else False)
        result = approvals.approve(state.db, approval_id=approval_id, via="api", note=note,
                                   credentials_enabled=cred_enabled, broker_available=broker_ok)
        payload: dict[str, Any] = {
            "approval_id": result.approval_id, "task_id": result.task_id, "kind": result.kind,
            "action_id": result.action_id, "state": "approved"}
        if result.authorization_id is not None:
            payload["target_ref"] = result.authorization_id
        return JSONResponse(content=payload)

    @app.post("/v1/approvals/{approval_id}/deny")
    async def deny_route(
        approval_id: str, body: _ApprovalDecisionRequest | None = None,
    ) -> JSONResponse:
        note = body.note if body is not None else None
        task_id = approvals.deny(state.db, approval_id=approval_id, via="api", note=note)
        return JSONResponse(
            content={"approval_id": approval_id, "task_id": task_id, "state": "denied"})

    # -- M7 skills --------------------------------------------------------------

    def _skills_unavailable() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content=_error_body("skills_unavailable", "skill registry not configured"))

    @app.get("/v1/skills")
    async def list_skills_route() -> JSONResponse:
        if state.skills is None:
            return _skills_unavailable()
        return JSONResponse(content={"skills": state.skills.list_skills()})

    @app.post("/v1/skills")
    async def stage_skill_route(body: _StageSkillRequest) -> JSONResponse:
        if state.skills is None:
            return _skills_unavailable()
        return JSONResponse(content=state.skills.stage(body.manifest_yaml))

    @app.post("/v1/skills/staged/{token}/confirm")
    async def confirm_skill_route(
        token: str, body: _ConfirmSkillRequest | None = None,
    ) -> JSONResponse:
        if state.skills is None:
            return _skills_unavailable()
        activate = body.activate if body is not None else False
        return JSONResponse(content=state.skills.confirm(token, activate=activate))

    @app.post("/v1/skills/{name}/activate")
    async def activate_skill_route(name: str, body: _ActivateSkillRequest) -> JSONResponse:
        if state.skills is None:
            return _skills_unavailable()
        return JSONResponse(content=state.skills.activate(name, body.version))

    # -- M8 credentials (metadata + ingress; no reveal) -------------------------

    def _credentials_unavailable() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content=_error_body("credentials_unavailable", "credential Broker not configured"))

    @app.get("/v1/credentials")
    async def list_credentials_route() -> JSONResponse:
        if state.credentials is None or not state.credentials.enabled:
            return _credentials_unavailable()
        return JSONResponse(content={"credentials": state.credentials.list_credentials()})

    @app.post("/v1/credentials")
    async def store_credential_route(body: _StoreCredentialRequest) -> JSONResponse:
        # Credential-ingress: the ONLY Coordinator path that accepts a secret value. It
        # is forwarded to the Broker and never persisted, logged, or echoed. The
        # response carries metadata only (never the value).
        if state.credentials is None or not state.credentials.enabled:
            return _credentials_unavailable()
        meta = state.credentials.add(
            name=body.name, kind=body.kind, bound_origins=body.bound_origins, value=body.value)
        return JSONResponse(status_code=201, content=meta)

    @app.delete("/v1/credentials/{name}")
    async def delete_credential_route(name: str) -> JSONResponse:
        if state.credentials is None or not state.credentials.enabled:
            return _credentials_unavailable()
        state.credentials.delete(name)
        return JSONResponse(content={"deleted": name})

    @app.get("/v1/audit/events")
    async def audit_events(
        task_id: str | None = None,
        event_type: str | None = None,
        since: str | None = None,
        limit: int = 200,
    ) -> JSONResponse:
        limit = max(1, min(limit, 1000))
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = state.db.query_all(
            "SELECT id, created_at, task_id, event_type, actor, payload_json, hash "
            f"FROM audit_events{where} ORDER BY id LIMIT ?",
            params,
        )
        events = [
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "task_id": r["task_id"],
                "event_type": r["event_type"],
                "actor": r["actor"],
                "payload": r["payload_json"],
                "hash": r["hash"],
            }
            for r in rows
        ]
        return JSONResponse(content={"events": events})

    @app.post("/v1/audit/verify")
    async def audit_verify() -> JSONResponse:
        result = state.db.readonly(audit.verify_chain)
        # Manual verification updates the authoritative runtime state too, so a
        # broken chain discovered here makes health unhealthy and refuses intake.
        apply_audit_result(state, result)
        if result.ok:
            state.db.execute(
                "UPDATE audit_chain_head SET verified_at = ? WHERE id = 1", (utcnow_iso(),)
            )
        body = {"ok": result.ok, "last_event_id": result.last_event_id, "detail": result.detail}
        return JSONResponse(status_code=200 if result.ok else 409, content=body)
