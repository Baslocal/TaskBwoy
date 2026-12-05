"""M7 Skills — immutable, hash-identified skill versions and their lifecycle.

A skill is a named, operator-reviewed bundle that a task may select at intake:
preauthorized targets, a per-purpose route selection (config-defined routes only),
additive approval raises, budget presets (within the configured ceilings), and
result-field requirements for the verifier's deterministic step.

A YAML manifest is validated, normalized, and reduced to a *canonical JSON* form
whose sha256 is the version's identity (``manifest_sha256``). Canonicalization is
deterministic: object keys are sorted and set-like lists (approval action types /
origins, result required fields) are sorted and de-duplicated, so the same logical
manifest — however it was written — always produces the same hash. Installed
``skill_versions`` rows are insert-only; activation only moves a mutable pointer.

Staging is in-process (the CLI is a thin HTTP client to this same Coordinator): a
``stage`` returns a token + a diff against the active version; a ``confirm`` on that
token installs the immutable row. A staged manifest that is never confirmed is
simply forgotten (it created no state); it does not survive a restart.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import audit
from .clock import utcnow_iso
from .config import BudgetLimits
from .db import Database
from .errors import (
    InvalidManifest,
    SkillNotFound,
    SkillVersionConflict,
    StagedManifestNotFound,
)
from .targets import normalize_url
from .ulid import new_ulid

# Action types a skill's approval.raise may name — the browser action set the Gate
# can hold for approval (fill_credential is M8 and never raised here).
_ALLOWED_RAISE_ACTION_TYPES: frozenset[str] = frozenset(
    {"navigate", "click", "type", "select_option", "press_key",
     "scroll", "wait_for", "extract", "download"}
)
_BUDGET_FIELDS = ("max_wall_sec", "max_model_calls", "max_cost_micro_usd", "max_actions")
# Staging tokens are ULIDs (26 Crockford-base32 chars); the pattern is also the
# path-safety guard — a token is used as a directory name, so nothing but these
# characters is ever accepted (no separators, no traversal).
_TOKEN_RE = re.compile(r"^[0-9A-Z]{26}$")
_STAGED_MANIFEST = "manifest.json"


# ---------------------------------------------------------------------------
# Manifest shape (YAML input) — strict pydantic models
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ManifestTarget(_Strict):
    label: str = Field(min_length=1)
    origin: str = Field(min_length=1)
    path_prefix: str = "/"


class _ManifestRoutes(_Strict):
    planner: str | None = Field(default=None, min_length=1)
    verifier: str | None = Field(default=None, min_length=1)


class _ManifestRaise(_Strict):
    action_types: list[str] = Field(default_factory=list)
    origins: list[str] = Field(default_factory=list)


class _ManifestApproval(_Strict):
    # "raise" is a Python keyword, so the field is `raise_` with the YAML alias.
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    raise_: _ManifestRaise = Field(default_factory=_ManifestRaise, alias="raise")


class _ManifestBudget(_Strict):
    max_wall_sec: int | None = Field(default=None, ge=1)
    max_model_calls: int | None = Field(default=None, ge=1)
    max_cost_micro_usd: int | None = Field(default=None, ge=1)
    max_actions: int | None = Field(default=None, ge=1)


class _ManifestResult(_Strict):
    required_fields: list[str] = Field(default_factory=list)


class _Manifest(_Strict):
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    description: str = ""
    targets: list[_ManifestTarget] = Field(default_factory=list)
    routes: _ManifestRoutes = Field(default_factory=_ManifestRoutes)
    approval: _ManifestApproval = Field(default_factory=_ManifestApproval)
    budget: _ManifestBudget = Field(default_factory=_ManifestBudget)
    result: _ManifestResult = Field(default_factory=_ManifestResult)


# ---------------------------------------------------------------------------
# Compiled (validated + canonicalized) manifest and runtime views
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompiledManifest:
    name: str
    version: str
    canonical_json: str
    sha256: str
    canonical: dict[str, Any]  # parsed canonical form (for diffs / runtime views)


@dataclass(frozen=True)
class PinnedSkill:
    """What Intake needs to pin a task to a skill version."""

    version_id: str
    targets: tuple[tuple[str, str, str], ...]  # (label, origin, path_prefix) in declared order
    budget_preset: dict[str, int]              # only the fields the manifest sets


@dataclass(frozen=True)
class SkillExecContext:
    """What the planner loop needs while executing a skill-pinned task."""

    route_planner: str | None
    route_verifier: str | None
    raise_action_types: frozenset[str]
    raise_origins: frozenset[str]
    required_fields: tuple[str, ...]


def _canonical_json(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class SkillService:
    """Owns skill persistence, manifest compilation, and the stage→confirm→activate
    lifecycle. Route validation is against the operator-configured route names; a
    skill can only name a route the operator already defined."""

    def __init__(
        self, db: Database, *, route_names: frozenset[str], ceilings: BudgetLimits,
        staging_dir: Path,
    ) -> None:
        self._db = db
        self._routes = route_names
        self._ceilings = ceilings
        # Durable staging: a staged manifest is written as canonical JSON under
        # ``<staging_dir>/<token>/manifest.json`` (docs/05 § Skills), so a stage →
        # restart → confirm survives a Coordinator restart. Confirmation consumes the
        # token directory. No new table/service — just the filesystem.
        self._staging_dir = Path(staging_dir)

    # -- manifest compilation ------------------------------------------------

    def compile_manifest(self, manifest_yaml: str) -> CompiledManifest:
        """Validate + normalize + canonicalize a YAML manifest, or raise
        :class:`InvalidManifest`. Pure: touches no database and no staging state."""
        try:
            loaded = yaml.safe_load(manifest_yaml)
        except yaml.YAMLError as exc:
            raise InvalidManifest(f"manifest is not valid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise InvalidManifest("manifest must be a YAML mapping")
        try:
            m = _Manifest.model_validate(loaded)
        except ValidationError as exc:
            raise InvalidManifest(_summarize(exc)) from exc

        targets = [self._normalize_target(t) for t in m.targets]
        route_sel = self._validate_routes(m.routes)
        raise_types = self._validate_raise_action_types(m.approval.raise_.action_types)
        raise_origins = [self._normalize_origin(o) for o in m.approval.raise_.origins]
        budget = self._validate_budget(m.budget)
        required_fields = sorted({f for f in m.result.required_fields if f})

        # Canonical form: sorted keys (json), set-like lists sorted + de-duplicated,
        # target order preserved (ordered), only present budget/route keys included.
        canonical: dict[str, Any] = {
            "name": m.name,
            "version": m.version,
            "description": m.description,
            "targets": [
                {"label": label, "origin": origin, "path_prefix": prefix}
                for (label, origin, prefix) in targets
            ],
            "routes": route_sel,
            "approval": {"raise": {
                "action_types": sorted(set(raise_types)),
                "origins": sorted(set(raise_origins)),
            }},
            "budget": budget,
            "result": {"required_fields": required_fields},
        }
        canonical_json = _canonical_json(canonical)
        sha = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        return CompiledManifest(
            name=m.name, version=m.version, canonical_json=canonical_json,
            sha256=sha, canonical=json.loads(canonical_json))

    def _normalize_target(self, t: _ManifestTarget) -> tuple[str, str, str]:
        base = t.origin.rstrip("/")
        prefix = t.path_prefix if t.path_prefix.startswith("/") else "/" + t.path_prefix
        try:
            origin, canon_prefix = normalize_url(base + prefix)
        except Exception as exc:  # noqa: BLE001 - normalize raises InvalidRequest; reclass
            raise InvalidManifest(f"target {t.label!r}: {exc}") from exc
        return (t.label, origin, canon_prefix)

    def _normalize_origin(self, raw: str) -> str:
        try:
            origin, _prefix = normalize_url(raw)
        except Exception as exc:  # noqa: BLE001
            raise InvalidManifest(f"approval.raise origin {raw!r}: {exc}") from exc
        return origin

    def _validate_routes(self, routes: _ManifestRoutes) -> dict[str, str]:
        out: dict[str, str] = {}
        for purpose, name in (("planner", routes.planner), ("verifier", routes.verifier)):
            if name is None:
                continue
            if name not in self._routes:
                raise InvalidManifest(
                    f"routes.{purpose} = {name!r} is not a route defined in "
                    f"[models.routes] (defined: {sorted(self._routes)})")
            out[purpose] = name
        return out

    def _validate_raise_action_types(self, action_types: list[str]) -> list[str]:
        bad = sorted({a for a in action_types if a not in _ALLOWED_RAISE_ACTION_TYPES})
        if bad:
            raise InvalidManifest(
                f"approval.raise.action_types has unknown type(s) {bad}; "
                f"allowed: {sorted(_ALLOWED_RAISE_ACTION_TYPES)}")
        return action_types

    def _validate_budget(self, budget: _ManifestBudget) -> dict[str, int]:
        out: dict[str, int] = {}
        for field in _BUDGET_FIELDS:
            value = getattr(budget, field)
            if value is None:
                continue
            ceiling = getattr(self._ceilings, field)
            if value > ceiling:
                raise InvalidManifest(
                    f"budget.{field} {value} exceeds the configured ceiling {ceiling}")
            out[field] = value
        return out

    # -- stage / diff --------------------------------------------------------

    def _token_dir(self, token: str) -> Path:
        """The per-token staging directory, with the token validated as a bare ULID so
        it can never escape the staging root (it is used as a path component)."""
        if not _TOKEN_RE.match(token):
            raise StagedManifestNotFound(f"invalid staging token {token!r}")
        return self._staging_dir / token

    def _write_staged(self, token: str, compiled: CompiledManifest) -> None:
        """Persist the canonical manifest JSON atomically under the token directory."""
        tdir = self._token_dir(token)
        tdir.mkdir(parents=True, exist_ok=True)
        final = tdir / _STAGED_MANIFEST
        tmp = tdir / f".{_STAGED_MANIFEST}.tmp"
        tmp.write_text(compiled.canonical_json, encoding="utf-8")
        os.replace(tmp, final)  # atomic publish of the staged manifest

    def _load_staged(self, token: str) -> CompiledManifest:
        """Reconstruct the staged CompiledManifest from disk, or raise
        :class:`StagedManifestNotFound` for a missing / consumed / corrupted token.
        The stored bytes ARE the reviewed canonical manifest: the sha256 is recomputed
        from them, and a round-trip canonicalization check rejects any tampering."""
        path = self._token_dir(token) / _STAGED_MANIFEST
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StagedManifestNotFound(f"no staged manifest for token {token!r}") from exc
        try:
            canonical = json.loads(raw)
        except ValueError as exc:
            raise StagedManifestNotFound(f"staged manifest for {token!r} is corrupt") from exc
        if not isinstance(canonical, dict) or _canonical_json(canonical) != raw:
            raise StagedManifestNotFound(f"staged manifest for {token!r} is not canonical")
        sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return CompiledManifest(name=str(canonical["name"]), version=str(canonical["version"]),
                                canonical_json=raw, sha256=sha, canonical=canonical)

    def _consume(self, token: str) -> None:
        shutil.rmtree(self._token_dir(token), ignore_errors=True)

    def stage(self, manifest_yaml: str) -> dict[str, Any]:
        """Compile a manifest and stage it durably under a one-time token, returning
        the token and a diff against the skill's active version (if any). The staged
        manifest is written to ``<staging_dir>/<token>/manifest.json`` so it survives a
        Coordinator restart until confirmed."""
        compiled = self.compile_manifest(manifest_yaml)
        token = new_ulid()
        self._write_staged(token, compiled)
        active = self._active_canonical(compiled.name)
        installed = self._db.query_one(
            "SELECT sv.id FROM skill_versions sv JOIN skills s ON s.id = sv.skill_id "
            "WHERE s.name = ? AND sv.manifest_sha256 = ?", (compiled.name, compiled.sha256))
        return {
            "token": token,
            "name": compiled.name,
            "version": compiled.version,
            "sha256": compiled.sha256,
            "already_installed": installed is not None,
            "diff": _diff(active, compiled.canonical),
        }

    # -- confirm (install) ---------------------------------------------------

    def confirm(self, token: str, *, activate: bool = False) -> dict[str, Any]:
        """Install the staged manifest as an immutable ``skill_versions`` row.

        Idempotent on the canonical sha256 (re-confirming identical content returns
        the existing version). A same-version-string, different-content confirm is a
        :class:`SkillVersionConflict` (versions are immutable). The staged token is
        consumed only after a successful install."""
        compiled = self._load_staged(token)
        now = utcnow_iso()
        with self._db.transaction() as conn:
            skill = conn.execute(
                "SELECT id FROM skills WHERE name = ?", (compiled.name,)).fetchone()
            if skill is None:
                conn.execute(
                    "INSERT INTO skills(name, enabled, created_at) VALUES(?, 1, ?)",
                    (compiled.name, now))
                skill_id = int(
                    conn.execute("SELECT id FROM skills WHERE name = ?",
                                 (compiled.name,)).fetchone()["id"])
            else:
                skill_id = int(skill["id"])

            existing = conn.execute(
                "SELECT id, manifest_sha256 FROM skill_versions "
                "WHERE skill_id = ? AND version = ?", (skill_id, compiled.version)).fetchone()
            if existing is not None:
                if existing["manifest_sha256"] != compiled.sha256:
                    raise SkillVersionConflict(
                        f"skill {compiled.name!r} version {compiled.version!r} is already "
                        "installed with different content; versions are immutable")
                version_id = str(existing["id"])  # idempotent re-confirm of identical content
            else:
                version_id = new_ulid()
                conn.execute(
                    "INSERT INTO skill_versions(id, skill_id, version, manifest_sha256, "
                    "manifest_json, installed_at) VALUES(?,?,?,?,?,?)",
                    (version_id, skill_id, compiled.version, compiled.sha256,
                     compiled.canonical_json, now))
                audit.append(conn, event_type="skill_version_installed", actor="operator",
                             task_id=None, payload={"skill": compiled.name,
                                                    "version": compiled.version,
                                                    "sha256": compiled.sha256})
            if activate:
                self._activate_tx(conn, skill_id, compiled.name, version_id, compiled.version,
                                  compiled.sha256)
        self._consume(token)  # install committed: consume the staging token
        return {"skill": compiled.name, "version": compiled.version, "sha256": compiled.sha256,
                "version_id": version_id, "activated": activate}

    # -- activate ------------------------------------------------------------

    def activate(self, name: str, version: str) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT sv.id AS vid, sv.skill_id AS sid, sv.manifest_sha256 AS sha "
                "FROM skill_versions sv JOIN skills s ON s.id = sv.skill_id "
                "WHERE s.name = ? AND sv.version = ?", (name, version)).fetchone()
            if row is None:
                raise SkillNotFound(f"no installed version {version!r} for skill {name!r}")
            self._activate_tx(conn, int(row["sid"]), name, str(row["vid"]), version, row["sha"])
        return {"skill": name, "version": version, "active_version_id": str(row["vid"])}

    def _activate_tx(self, conn: Any, skill_id: int, name: str, version_id: str,
                     version: str, sha: str) -> None:
        conn.execute("UPDATE skills SET active_version_id = ? WHERE id = ?",
                     (version_id, skill_id))
        audit.append(conn, event_type="skill_activated", actor="operator", task_id=None,
                     payload={"skill": name, "version": version, "sha256": sha})

    # -- reads ---------------------------------------------------------------

    def list_skills(self) -> list[dict[str, Any]]:
        skills = self._db.query_all("SELECT id, name, active_version_id, enabled FROM skills "
                                    "ORDER BY name")
        out: list[dict[str, Any]] = []
        for s in skills:
            versions = self._db.query_all(
                "SELECT id, version, manifest_sha256, installed_at FROM skill_versions "
                "WHERE skill_id = ? ORDER BY installed_at, id", (s["id"],))
            active_version = None
            for v in versions:
                if v["id"] == s["active_version_id"]:
                    active_version = v["version"]
            out.append({
                "name": s["name"],
                "enabled": bool(s["enabled"]),
                "active_version": active_version,
                "active_version_id": s["active_version_id"],
                "versions": [
                    {"version": v["version"], "sha256": v["manifest_sha256"],
                     "version_id": v["id"], "installed_at": v["installed_at"]}
                    for v in versions],
            })
        return out

    def pin_for_intake(self, name: str) -> PinnedSkill:
        """Resolve the active version of an enabled skill for task creation, or raise
        :class:`SkillNotFound` (unknown, disabled, or no active version)."""
        skill = self._db.query_one(
            "SELECT id, enabled, active_version_id FROM skills WHERE name = ?", (name,))
        if skill is None:
            raise SkillNotFound(f"unknown skill: {name!r}")
        if not skill["enabled"]:
            raise SkillNotFound(f"skill {name!r} is disabled")
        if skill["active_version_id"] is None:
            raise SkillNotFound(f"skill {name!r} has no active version")
        row = self._db.query_one(
            "SELECT id, manifest_json FROM skill_versions WHERE id = ?",
            (skill["active_version_id"],))
        if row is None:  # pragma: no cover - FK guarantees presence
            raise SkillNotFound(f"skill {name!r} active version missing")
        canonical = json.loads(row["manifest_json"])
        targets = tuple(
            (t["label"], t["origin"], t["path_prefix"]) for t in canonical.get("targets", []))
        budget = {k: int(v) for k, v in canonical.get("budget", {}).items()}
        return PinnedSkill(version_id=str(row["id"]), targets=targets, budget_preset=budget)

    def execution_context(self, task_id: str) -> SkillExecContext | None:
        """The pinned skill's runtime view for a task, or None when the task used no
        skill. Read fresh from the pinned version — never the (mutable) active one."""
        task = self._db.query_one("SELECT skill_version_id FROM tasks WHERE id = ?", (task_id,))
        if task is None or task["skill_version_id"] is None:
            return None
        row = self._db.query_one(
            "SELECT manifest_json FROM skill_versions WHERE id = ?", (task["skill_version_id"],))
        if row is None:  # pragma: no cover - FK guarantees presence
            return None
        return exec_context_from_canonical(json.loads(row["manifest_json"]))

    # -- internal ------------------------------------------------------------

    def _active_canonical(self, name: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT sv.manifest_json AS mj FROM skills s "
            "JOIN skill_versions sv ON sv.id = s.active_version_id WHERE s.name = ?", (name,))
        return json.loads(row["mj"]) if row is not None else None


def exec_context_from_canonical(canonical: dict[str, Any]) -> SkillExecContext:
    routes = canonical.get("routes", {})
    raise_block = canonical.get("approval", {}).get("raise", {})
    return SkillExecContext(
        route_planner=routes.get("planner"),
        route_verifier=routes.get("verifier"),
        raise_action_types=frozenset(raise_block.get("action_types", [])),
        raise_origins=frozenset(raise_block.get("origins", [])),
        required_fields=tuple(canonical.get("result", {}).get("required_fields", [])),
    )


def _diff(active: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """A reviewable diff of the staged manifest against the active version. Shows the
    operator exactly what installing this version changes in authority and policy."""
    def targets(c: dict[str, Any] | None) -> set[tuple[str, str, str]]:
        return {(t["label"], t["origin"], t["path_prefix"]) for t in (c or {}).get("targets", [])}

    def raises(c: dict[str, Any] | None, key: str) -> set[str]:
        return set((c or {}).get("approval", {}).get("raise", {}).get(key, []))

    at, it = targets(active), targets(incoming)
    ab, ib = raises(active, "action_types"), raises(incoming, "action_types")
    ao, io = raises(active, "origins"), raises(incoming, "origins")
    arf = set((active or {}).get("result", {}).get("required_fields", []))
    irf = set(incoming.get("result", {}).get("required_fields", []))
    return {
        "is_new_skill": active is None,
        "targets": {
            "added": sorted(f"{o}{p} ({label})" for (label, o, p) in it - at),
            "removed": sorted(f"{o}{p} ({label})" for (label, o, p) in at - it)},
        "routes": {"from": (active or {}).get("routes", {}), "to": incoming.get("routes", {})},
        "approval_raise": {
            "action_types": {"added": sorted(ib - ab), "removed": sorted(ab - ib)},
            "origins": {"added": sorted(io - ao), "removed": sorted(ao - io)}},
        "budget": {"from": (active or {}).get("budget", {}), "to": incoming.get("budget", {})},
        "result_required_fields": {"added": sorted(irf - arf), "removed": sorted(arf - irf)},
    }


def _summarize(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        parts.append(f"{loc}: {err['type']}")
    return "invalid manifest: " + "; ".join(parts[:6])
