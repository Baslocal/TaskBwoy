"""M7 Skills — manifest canonicalization + identity, the stage→confirm→activate
lifecycle, immutability, task pinning, intake materialization, route selection,
additive approval raises, budget presets, and result-field enforcement.

Covers the frozen M7 tests (docs/06 § M7): canonicalization stability; an unknown
route is rejected at staging; skills cannot lower approval rules; versions are
immutable; a running task keeps its pinned version after a new one is activated.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import REAL_MIGRATIONS
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import register_api
from app.config import (
    BudgetConfig,
    ModelPurposes,
    ModelRoute,
    ModelsConfig,
    RouteEntry,
    SystemTarget,
)
from app.db import Database
from app.errors import InvalidManifest, SkillNotFound, SkillVersionConflict, StagedManifestNotFound
from app.gate import SkillRaise, evaluate_action
from app.gateway import GatewayResult, ModelGateway, ModelUnavailableError
from app.health import AppState
from app.migrations import run_migrations
from app.next_action import DownloadAction, FinishResult, NavigateAction
from app.service_run import start_run
from app.skills import SkillService, exec_context_from_canonical
from app.tasks import BudgetOverride, TaskService, TaskSubmission
from app.verifier import CompletionVerifier

_TS = "2026-01-01T00:00:00.000Z"
_ROUTES = frozenset({"default", "verify"})


def _manifest(
    *, name: str = "web_summarize", version: str = "0.2.0",
    targets: str = '  - { label: "Example", origin: "https://example.com", path_prefix: "/" }',
    routes: str = "  planner: default\n  verifier: verify",
    raise_block: str = "    action_types: [download]\n    origins: [\"https://example.com\"]",
    budget: str = "  max_wall_sec: 300\n  max_cost_micro_usd: 500000",
    required: str = "  required_fields: [summary]",
) -> str:
    return (
        f"name: {name}\n"
        f"version: {version}\n"
        "description: Summarize a web page's main content.\n"
        f"targets:\n{targets}\n"
        f"routes:\n{routes}\n"
        f"approval:\n  raise:\n{raise_block}\n"
        f"budget:\n{budget}\n"
        f"result:\n{required}\n"
    )


def _db(tmp_path: Path, name: str = "s.db") -> Database:
    db = Database(str(tmp_path / name), busy_timeout_ms=5000)
    db.open()
    run_migrations(db, REAL_MIGRATIONS)
    start_run(db, "0.1.0")
    return db


def _svc(db: Database) -> SkillService:
    # Staging lives beside the test DB (tmp) at <db parent>/skills/staging.
    staging = Path(db.path).parent / "skills" / "staging"
    return SkillService(db, route_names=_ROUTES, ceilings=BudgetConfig().ceilings,
                        staging_dir=staging)


def _install_active(svc: SkillService, manifest_yaml: str) -> dict[str, Any]:
    staged = svc.stage(manifest_yaml)
    return svc.confirm(staged["token"], activate=True)


# --------------------------------------------------------------------------- #
# Canonicalization + identity
# --------------------------------------------------------------------------- #


def test_canonicalization_is_stable_across_key_and_list_order(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    raise_a = '    action_types: [download, scroll]\n    origins: ["https://b.ex", "https://a.ex"]'
    raise_b = '    origins: ["https://a.ex", "https://b.ex"]\n    action_types: [scroll, download]'
    a = svc.compile_manifest(_manifest(raise_block=raise_a,
                                       required="  required_fields: [summary, title]"))
    # Same logical manifest, written with reordered set-like lists + whitespace.
    b = svc.compile_manifest(_manifest(raise_block=raise_b,
                                       required="  required_fields: [title, summary]"))
    assert a.canonical_json == b.canonical_json
    assert a.sha256 == b.sha256
    # The canonical form sorts the set-like lists deterministically.
    assert a.canonical["approval"]["raise"]["action_types"] == ["download", "scroll"]
    assert a.canonical["result"]["required_fields"] == ["summary", "title"]


def test_target_origin_is_normalized_in_canonical_form(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    m = svc.compile_manifest(_manifest(
        targets='  - { label: "Up", origin: "HTTPS://Example.COM:443", path_prefix: "/x" }'))
    assert m.canonical["targets"] == [
        {"label": "Up", "origin": "https://example.com", "path_prefix": "/x"}]


# --------------------------------------------------------------------------- #
# Validation at staging
# --------------------------------------------------------------------------- #


def test_unknown_route_rejected_at_staging(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    with pytest.raises(InvalidManifest, match="routes.planner"):
        svc.stage(_manifest(routes="  planner: nope\n  verifier: verify"))


def test_unknown_action_type_rejected(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    with pytest.raises(InvalidManifest, match="action_types"):
        svc.stage(_manifest(raise_block='    action_types: [frobnicate]\n    origins: []'))


def test_budget_above_ceiling_rejected(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    with pytest.raises(InvalidManifest, match="ceiling"):
        svc.stage(_manifest(budget="  max_cost_micro_usd: 99999999999"))


def test_manifest_cannot_express_lowering_approval(tmp_path: Path) -> None:
    # The only approval knob is `raise` (additive). A manifest that tries to lower /
    # allow is rejected (extra keys forbidden) — skills can never weaken the defaults.
    svc = _svc(_db(tmp_path))
    bad = _manifest().replace("approval:\n  raise:", "approval:\n  lower:\n    foo: 1\n  raise:")
    with pytest.raises(InvalidManifest):
        svc.stage(bad)


def test_invalid_yaml_rejected(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    with pytest.raises(InvalidManifest):
        svc.stage("name: x\n  bad: : :\n")


# --------------------------------------------------------------------------- #
# Install / activate / immutability
# --------------------------------------------------------------------------- #


def test_stage_diff_confirm_activate_and_list(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    staged = svc.stage(_manifest())
    assert staged["name"] == "web_summarize" and staged["version"] == "0.2.0"
    assert staged["already_installed"] is False
    assert staged["diff"]["is_new_skill"] is True
    assert any("example.com" in a for a in staged["diff"]["targets"]["added"])
    confirmed = svc.confirm(staged["token"], activate=True)
    assert confirmed["activated"] is True
    # The immutable row exists and is the active version.
    listed = svc.list_skills()
    assert len(listed) == 1
    assert listed[0]["name"] == "web_summarize" and listed[0]["active_version"] == "0.2.0"
    assert listed[0]["versions"][0]["sha256"] == staged["sha256"]
    # Audit recorded both the install and the activation.
    events = [r["event_type"] for r in db.query_all(
        "SELECT event_type FROM audit_events ORDER BY id")]
    assert "skill_version_installed" in events and "skill_activated" in events


def test_confirm_unknown_token_rejected(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    with pytest.raises(StagedManifestNotFound):
        svc.confirm("01NONEXISTENTTOKEN0000000", activate=False)


def test_version_is_immutable_same_version_different_content_conflicts(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    _install_active(svc, _manifest(version="0.2.0"))
    # Same version string, different content (budget changed) -> conflict.
    staged = svc.stage(_manifest(version="0.2.0", budget="  max_wall_sec: 120"))
    with pytest.raises(SkillVersionConflict):
        svc.confirm(staged["token"])


def test_reconfirm_identical_content_is_idempotent(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    first = _install_active(svc, _manifest(version="0.2.0"))
    staged = svc.stage(_manifest(version="0.2.0"))
    assert staged["already_installed"] is True
    second = svc.confirm(staged["token"])
    assert second["version_id"] == first["version_id"]  # same immutable row


def test_no_update_or_delete_of_skill_versions_in_source() -> None:
    # Convention test (docs/03 § M7): skill_versions is insert-only — no production
    # statement UPDATEs or DELETEs it.
    import re
    app_dir = Path(__file__).resolve().parent.parent / "app"
    pattern = re.compile(r"(UPDATE|DELETE\s+FROM)\s+skill_versions", re.IGNORECASE)
    offenders = [p.name for p in app_dir.glob("*.py") if pattern.search(p.read_text())]
    assert offenders == [], f"skill_versions must be insert-only; offenders: {offenders}"


# --------------------------------------------------------------------------- #
# Durable staging (survives a Coordinator restart)
# --------------------------------------------------------------------------- #


def test_staging_is_written_to_the_documented_directory(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    staged = svc.stage(_manifest())
    token = staged["token"]
    path = Path(db.path).parent / "skills" / "staging" / token / "manifest.json"
    assert path.is_file()  # durable on disk, not just in memory
    # The stored bytes ARE the canonical manifest (its sha256 is the identity).
    import hashlib
    assert hashlib.sha256(path.read_text().encode()).hexdigest() == staged["sha256"]


def test_staged_token_survives_restart_and_confirms(tmp_path: Path) -> None:
    db = _db(tmp_path)
    staged = _svc(db).stage(_manifest(version="0.2.0"))
    token, sha = staged["token"], staged["sha256"]
    # Simulate a Coordinator restart: a brand-new service over the same DB + staging
    # dir, with no in-memory state carried over.
    svc2 = _svc(db)
    confirmed = svc2.confirm(token, activate=True)
    assert confirmed["sha256"] == sha  # the reviewed manifest identity is preserved
    row = db.query_one("SELECT manifest_sha256 FROM skill_versions WHERE id = ?",
                       (confirmed["version_id"],))
    assert row["manifest_sha256"] == sha
    assert svc2.execution_context  # sanity: service usable post-restart


def test_consumed_token_cannot_reinstall(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    token = svc.stage(_manifest())["token"]
    svc.confirm(token, activate=True)
    # The token directory is consumed after a successful install.
    assert not (Path(db.path).parent / "skills" / "staging" / token).exists()
    with pytest.raises(StagedManifestNotFound):
        svc.confirm(token)


def test_invalid_or_traversing_token_is_deterministic(tmp_path: Path) -> None:
    svc = _svc(_db(tmp_path))
    for bad in ("../../etc/passwd", "short", "01M4/TRAVERSAL", "lowercase000000000000000000"):
        with pytest.raises(StagedManifestNotFound):
            svc.confirm(bad)


def test_version_conflict_does_not_consume_the_token(tmp_path: Path) -> None:
    # Conflict is raised before the token is consumed, so the staged dir remains.
    db = _db(tmp_path)
    svc = _svc(db)
    _install_active(svc, _manifest(version="0.2.0"))
    staged = svc.stage(_manifest(version="0.2.0", budget="  max_wall_sec: 120"))
    with pytest.raises(SkillVersionConflict):
        svc.confirm(staged["token"])
    assert (Path(db.path).parent / "skills" / "staging" / staged["token"]).exists()


# --------------------------------------------------------------------------- #
# Intake: pinning, materialization, budget
# --------------------------------------------------------------------------- #


def _task_service(db: Database, svc: SkillService) -> TaskService:
    system = [SystemTarget(label="sys", origin="https://sys.example", path_prefix="/")]
    return TaskService(db, BudgetConfig(), system, skills=svc)


def test_intake_materializes_skill_targets_between_operator_and_system(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    _install_active(svc, _manifest())
    ts = _task_service(db, svc)
    task, created = ts.create(TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key="k1",
        targets=["https://op.example/a"], skill="web_summarize"))
    assert created
    auths = task.authorizations
    kinds = [(a.kind, a.origin, a.ordinal) for a in auths]
    assert kinds == [
        ("operator_provided", "https://op.example", 0),
        ("skill_preauthorized", "https://example.com", 1),
        ("system_configured", "https://sys.example", 2),
    ]
    skill_auth = next(a for a in auths if a.kind == "skill_preauthorized")
    # Provenance: the preauthorized row carries the pinned skill version id.
    row = db.query_one("SELECT skill_version_id FROM target_authorizations WHERE id = ?",
                       (skill_auth.id,))
    assert row["skill_version_id"] == task.skill_version_id is not None


def test_intake_pins_active_version_and_running_task_keeps_it_after_activation(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    v1 = _install_active(svc, _manifest(version="0.2.0"))
    ts = _task_service(db, svc)
    task_a, _ = ts.create(TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key="A",
        targets=[], skill="web_summarize"))
    assert task_a.skill_version_id == v1["version_id"]

    # A new version is installed and activated.
    v2 = _install_active(svc, _manifest(version="0.3.0", budget="  max_wall_sec: 200"))
    assert v2["version_id"] != v1["version_id"]
    task_b, _ = ts.create(TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key="B",
        targets=[], skill="web_summarize"))
    assert task_b.skill_version_id == v2["version_id"]

    # The earlier task keeps its pinned version — activation never rewrites it.
    assert ts.get(task_a.id).skill_version_id == v1["version_id"]
    ctx_a = svc.execution_context(task_a.id)
    ctx_b = svc.execution_context(task_b.id)
    assert ctx_a is not None and ctx_b is not None
    # Both resolve their own pinned version (route selection intact per version).
    assert ctx_a.route_planner == "default" and ctx_a.route_verifier == "verify"


def test_budget_preset_applied_within_ceiling_and_override_takes_precedence(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    _install_active(svc, _manifest(budget="  max_wall_sec: 300\n  max_cost_micro_usd: 500000"))
    ts = _task_service(db, svc)
    # Skill preset applied (max_wall_sec 300, below the 600 default), other dims default.
    t1, _ = ts.create(TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key="P1",
        targets=[], skill="web_summarize"))
    assert t1.budget.max_wall_sec == 300
    assert t1.budget.max_cost_micro_usd == 500000
    assert t1.budget.max_model_calls == BudgetConfig().defaults.max_model_calls
    # A per-submission override beats the skill preset (still within ceilings).
    t2, _ = ts.create(TaskSubmission(
        title="t", instructions="i", source_channel="api", submission_key="P2",
        targets=[], skill="web_summarize", budget=BudgetOverride(max_wall_sec=120)))
    assert t2.budget.max_wall_sec == 120


def test_unknown_or_inactive_skill_rejected_at_intake(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    ts = _task_service(db, svc)
    with pytest.raises(SkillNotFound):
        ts.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                 submission_key="U", targets=[], skill="ghost"))
    # Installed but never activated -> not selectable.
    svc.confirm(svc.stage(_manifest())["token"], activate=False)
    with pytest.raises(SkillNotFound):
        ts.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                 submission_key="U2", targets=[], skill="web_summarize"))


def test_resubmit_with_different_skill_version_is_material_conflict(tmp_path: Path) -> None:
    from app.errors import DuplicateSubmission
    db = _db(tmp_path)
    svc = _svc(db)
    _install_active(svc, _manifest(version="0.2.0"))
    ts = _task_service(db, svc)
    sub = TaskSubmission(title="t", instructions="i", source_channel="api",
                         submission_key="S", targets=[], skill="web_summarize")
    first, created = ts.create(sub)
    assert created
    # Idempotent resubmit returns the same task.
    again, created2 = ts.create(sub)
    assert not created2 and again.id == first.id
    # Activating a new version then resubmitting the same key is a material difference.
    _install_active(svc, _manifest(version="0.3.0", budget="  max_wall_sec: 200"))
    with pytest.raises(DuplicateSubmission):
        ts.create(sub)


# --------------------------------------------------------------------------- #
# Gate: additive approval raises
# --------------------------------------------------------------------------- #


def _running_task_with_auth(db: Database) -> str:
    tid = "tg"
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) VALUES(?,'running',0,'t','i','api','kg',"
                  "?,?)", (tid, _TS, _TS))
        c.execute("INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                  "ordinal,granted_at) VALUES('op',?,'operator_provided','https://example.com','/',"
                  "'L',0,?)", (tid, _TS))
    return tid


def test_skill_raise_adds_approval_and_never_lowers(tmp_path: Path) -> None:
    db = _db(tmp_path)
    tid = _running_task_with_auth(db)
    nav = NavigateAction(type="navigate", target_ref="op", url="https://example.com/x")

    # Baseline: a navigate on an operator target is allowed (no raise).
    d0 = db.readonly(lambda c: evaluate_action(c, tid, nav))
    assert d0.allowed and not d0.approval_required

    # A skill raise on the action type holds it for approval (additive).
    d1 = db.readonly(lambda c: evaluate_action(
        c, tid, nav, skill_raise=SkillRaise(action_types=frozenset({"navigate"}))))
    assert d1.approval_required and d1.reason == "skill_requires_approval"

    # A skill raise on the cited authorization's origin also holds it.
    d2 = db.readonly(lambda c: evaluate_action(
        c, tid, nav, skill_raise=SkillRaise(origins=frozenset({"https://example.com"}))))
    assert d2.approval_required and d2.reason == "skill_requires_approval"


def test_fixed_download_rule_intact_regardless_of_skill(tmp_path: Path) -> None:
    # A download is always approval_required (a fixed rule). A skill cannot express a
    # lowering, so even with no raise the download still needs approval — skills never
    # weaken the defaults.
    db = _db(tmp_path)
    tid = _running_task_with_auth(db)
    # Seed a latest observation whose element the download cites.
    import json
    with db.transaction() as c:
        c.execute("INSERT INTO runner_sessions(id,task_id,pod_name,started_at) "
                  "VALUES('rs',?,'pod',?)", (tid, _TS))
        sani = json.dumps({"url": "https://example.com/x",
                           "elements": [{"ref": "e1", "tag": "a", "text": "f"}]})
        c.execute("INSERT INTO observations(id,task_id,runner_session_id,url,title,"
                  "covering_target_ref,sanitized_json,created_at,obs_seq) "
                  "VALUES('o1',?,'rs','https://example.com/x','T','op',?,?,1)", (tid, sani, _TS))
    dl = DownloadAction(type="download", target_ref="op", observation_id="o1", element="e1")
    d = db.readonly(lambda c: evaluate_action(c, tid, dl))
    assert d.approval_required and d.reason == "download_requires_approval"


# --------------------------------------------------------------------------- #
# Gateway route override + verifier result requirements
# --------------------------------------------------------------------------- #


def _models_with_alt() -> ModelsConfig:
    return ModelsConfig(
        max_attempts=3,
        routes={
            "default": ModelRoute(entries=[RouteEntry(
                provider="anthropic", model="plan", max_call_cost_micro_usd=200_000)]),
            "verify": ModelRoute(entries=[RouteEntry(
                provider="anthropic", model="verify", max_call_cost_micro_usd=50_000)]),
            "alt": ModelRoute(entries=[RouteEntry(
                provider="anthropic", model="altmodel", max_call_cost_micro_usd=200_000)]),
        },
        purposes=ModelPurposes(planner="default", verifier="verify"),
    )


class _FakeTransport:
    def __init__(self) -> None:
        self.models: list[str] = []

    async def __call__(self, model: str, messages: list[dict[str, str]], api_key: str,
                       timeout: float) -> Any:
        from app.gateway import GatewayResponse
        self.models.append(model)
        return GatewayResponse(text="ok", input_tokens=1, output_tokens=1, cost_usd=0.0)


async def test_gateway_route_override_uses_defined_route_absent_route_fails_no_fallback(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    with db.transaction() as c:
        c.execute("INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                  "submission_key,created_at,updated_at) VALUES('t1','running',0,'t','i','api','k',"
                  "?,?)", (_TS, _TS))
        c.execute("INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,"
                  "max_cost_micro_usd,max_actions) VALUES('t1',600,40,1000000,60)")
    fake = _FakeTransport()
    gw = ModelGateway(db, _models_with_alt(), api_keys={"anthropic": "k"}, transport=fake)
    # (1) A configured skill route is selected correctly.
    await gw.complete(task_id="t1", purpose="planner", messages=[{"role": "user", "content": "x"}],
                      route_override="alt")
    assert fake.models[-1].endswith("altmodel")  # provider/model form; alt route selected
    # (4) No override -> normal purpose-based route.
    await gw.complete(task_id="t1", purpose="planner", messages=[{"role": "user", "content": "x"}])
    assert fake.models[-1].endswith("plan")
    calls_before = len(fake.models)
    rows_before = db.query_one("SELECT COUNT(*) n FROM model_calls")["n"]
    # (2) An absent skill-selected route fails EXPLICITLY — no silent fallback.
    with pytest.raises(ModelUnavailableError):
        await gw.complete(task_id="t1", purpose="planner",
                          messages=[{"role": "user", "content": "x"}], route_override="undefined")
    # (3) No model call was dispatched through any (default or other) route.
    assert len(fake.models) == calls_before
    assert db.query_one("SELECT COUNT(*) n FROM model_calls")["n"] == rows_before


class _VGateway:
    """Minimal verifier gateway: records the route override and returns a verdict. Its
    ``complete`` RAISES if a deterministic check should have short-circuited it."""

    def __init__(self, *, verdict: str = "accepted", must_not_call: bool = False) -> None:
        self._verdict = verdict
        self._must_not_call = must_not_call
        self.calls: list[str | None] = []

    async def complete(self, *, task_id: str, purpose: str, messages: list[dict[str, str]],
                       route_override: str | None = None) -> GatewayResult:
        if self._must_not_call:
            raise AssertionError("verifier model call must not run after a deterministic failure")
        self.calls.append(route_override)
        text = f'{{"verdict":"{self._verdict}","reason":"ok"}}'
        return GatewayResult(model_call_id="mc", text=text, route="r", provider="p",
                             model="m", input_tokens=1, output_tokens=1, cost_micro_usd=0)

    def mark_invalid_output(self, model_call_id: str) -> None:  # pragma: no cover
        pass


async def test_verifier_missing_required_field_fails_deterministically_no_model_call() -> None:
    gw = _VGateway(must_not_call=True)
    verifier = CompletionVerifier(gw, max_invalid_output_retries=2)  # type: ignore[arg-type]
    result = FinishResult(summary="a real summary", data={})
    outcome = await verifier.verify(
        task_id="t1", instructions="i", result=result, observations=[],
        required_fields=("summary", "report"))  # 'report' absent from data
    assert not outcome.accepted
    assert outcome.reason == "missing_required_field:report"
    assert outcome.verifier_call_id is None


async def test_verifier_present_required_fields_proceeds_with_skill_route() -> None:
    gw = _VGateway(verdict="accepted")
    verifier = CompletionVerifier(gw, max_invalid_output_retries=2)  # type: ignore[arg-type]
    result = FinishResult(summary="s", data={"report": "present"})
    outcome = await verifier.verify(
        task_id="t1", instructions="i", result=result, observations=[],
        required_fields=("summary", "report"), route_override="verify")
    assert outcome.accepted
    assert gw.calls == ["verify"]  # the skill's verifier route was used


def test_exec_context_from_canonical_parses_routes_raises_required() -> None:
    svc_canonical = {
        "routes": {"planner": "default", "verifier": "verify"},
        "approval": {"raise": {"action_types": ["download"], "origins": ["https://x"]}},
        "result": {"required_fields": ["summary"]},
    }
    ctx = exec_context_from_canonical(svc_canonical)
    assert ctx.route_planner == "default" and ctx.route_verifier == "verify"
    assert ctx.raise_action_types == frozenset({"download"})
    assert ctx.raise_origins == frozenset({"https://x"})
    assert ctx.required_fields == ("summary",)


# --------------------------------------------------------------------------- #
# API surface
# --------------------------------------------------------------------------- #


def _client(db: Database, svc: SkillService) -> TestClient:
    import time
    app = FastAPI()
    run = db.query_one("SELECT id FROM service_runs ORDER BY started_at DESC LIMIT 1")
    state = AppState(
        db=db, app_version="0.1.0", schema_version=7,
        service_run_id=run["id"] if run else "r", previous_run_unclean=False,
        previous_run_id=None, started_monotonic=time.monotonic())
    state.skills = svc
    register_api(app, state, TaskService(db, BudgetConfig(), [], skills=svc))
    return TestClient(app)


def test_api_stage_confirm_activate_list_flow(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    client = _client(db, svc)
    r = client.post("/v1/skills", json={"manifest_yaml": _manifest()})
    assert r.status_code == 200
    token = r.json()["token"]
    assert r.json()["diff"]["is_new_skill"] is True
    r2 = client.post(f"/v1/skills/staged/{token}/confirm", json={"activate": True})
    assert r2.status_code == 200 and r2.json()["activated"] is True
    r3 = client.get("/v1/skills")
    assert r3.status_code == 200
    skills = r3.json()["skills"]
    assert skills[0]["name"] == "web_summarize" and skills[0]["active_version"] == "0.2.0"


def test_api_unknown_route_is_400_invalid_manifest(tmp_path: Path) -> None:
    db = _db(tmp_path)
    client = _client(db, _svc(db))
    r = client.post("/v1/skills", json={"manifest_yaml": _manifest(
        routes="  planner: ghost\n  verifier: verify")})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_manifest"


def test_api_version_conflict_is_409(tmp_path: Path) -> None:
    db = _db(tmp_path)
    svc = _svc(db)
    client = _client(db, svc)
    _install_active(svc, _manifest(version="0.2.0"))
    staged = client.post("/v1/skills", json={"manifest_yaml": _manifest(
        version="0.2.0", budget="  max_wall_sec: 120")}).json()
    r = client.post(f"/v1/skills/staged/{staged['token']}/confirm", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "skill_version_conflict"


def test_api_activate_unknown_version_is_404(tmp_path: Path) -> None:
    db = _db(tmp_path)
    client = _client(db, _svc(db))
    r = client.post("/v1/skills/web_summarize/activate", json={"version": "9.9.9"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "skill_not_found"
