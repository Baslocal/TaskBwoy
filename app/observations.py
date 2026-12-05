"""Observations: boundary models, Coordinator sanitizer, and durable storage.

The executor returns a *raw* observation (URL, title, bounded text, interactable
elements with opaque refs, and an optional screenshot). The Coordinator NEVER
stores that raw form: :class:`ObservationSanitizer` re-caps text and elements,
masks password-field values, excludes script/style, marks the page's
authorization coverage against the task's active authorizations, and splits the
screenshot off to a size-capped artifact file. Only the sanitized JSON (no
screenshot bytes, no secret values) is written to SQLite.

The initial observation is stored in the SAME transaction as the
``starting → running`` transition and its audit event (:meth:`ObservationStore.
promote_running`), so ``running`` is never visible without its stored observation.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import unicodedata
from dataclasses import dataclass, field
from sqlite3 import Connection
from typing import Any
from urllib.parse import urljoin

from pydantic import BaseModel, ConfigDict, Field

from .clock import utcnow_iso
from .db import Database
from .errors import InvalidRequest
from .state import TaskState
from .targets import normalize_url
from .tasks import transition_task_tx
from .ulid import new_ulid

# -- caps (deliberate constants, documented; NOT operator-tunable knobs) -------
# Coordinator-side (second) cap. The executor caps first, before framing, so a
# huge/hostile page can never produce an oversized wire response; these re-cap
# again before anything is persisted. All comfortably fit under the 8 MiB frame.
# EVERY runner-derived string persisted or used for authority is bounded here or
# strictly validated (ref, tag, type) — the Coordinator never stores an unbounded
# runner-supplied string.
MAX_TEXT_CHARS = 20_000
MAX_ELEMENTS = 200
MAX_ELEMENT_TEXT = 200
MAX_ATTR_CHARS = 300
MAX_TAG_CHARS = 32
MAX_TYPE_CHARS = 32
# The final URL is authority-critical: it is NOT truncated (truncating then
# authorizing against the shortened URL would be a vulnerability). A URL over this
# conservative explicit bound fails sanitization truthfully instead.
MAX_URL_CHARS = 4096
# A screenshot larger than this is rejected (observation stored without one)
# rather than persisted; it is never embedded in SQLite regardless.
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024

# Element refs are minted by our own executor (``o<seq>-e<n>``) — a short,
# fixed-alphabet token. Anything else is malformed/hostile: the element is dropped
# (it could not be actioned anyway), never stored with an unbounded ref.
_REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Tags that are never persisted as interactable elements even if the executor
# sends them (defense in depth; the executor already excludes script/style text).
_EXCLUDED_TAGS = frozenset({"script", "style", "noscript", "template"})


class ObservationSanitizationError(Exception):
    """A raw observation cannot be turned into a durable, bounded, truthful form
    (e.g. its authority-critical final URL exceeds ``MAX_URL_CHARS``). It is
    rejected rather than stored truncated/misleading."""

# Kind priority for initial-navigation selection (03 § Target Authorization Model).
_KIND_PRIORITY = {
    "operator_provided": 0,
    "skill_preauthorized": 1,
    "operator_approved_discovered": 2,
    "system_configured": 3,
}


# -- boundary models -----------------------------------------------------------


class RawElement(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ref: str = ""
    tag: str = ""
    type: str | None = None
    text: str = ""
    name: str | None = None
    value: str | None = None
    href: str | None = None
    is_password: bool = False


class RawObservation(BaseModel):
    """What the executor returns. Untrusted peripheral input: unknown keys are
    ignored and everything is re-bounded by the sanitizer."""

    model_config = ConfigDict(extra="ignore")
    url: str = ""
    title: str | None = None
    text: str = ""
    text_truncated: bool = False
    elements: list[RawElement] = Field(default_factory=list)
    elements_truncated: bool = False
    screenshot_b64: str | None = None
    screenshot_omitted: bool = False


class SanitizedElement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str
    tag: str
    type: str | None = None
    text: str = ""
    name: str | None = None
    href: str | None = None
    # No `value` for password fields (masked). For other fields, a capped value.
    value: str | None = None
    is_password: bool = False
    # Per-visible-URL authorization marking (docs/02 Observation Sanitizer): the
    # active target authorization that covers this element's href, or None when no
    # active authorization covers it (unauthorized / relative-to-unauthorized /
    # non-http(s) / absent). This is INFORMATIONAL observation metadata only — it
    # is NOT durable authority and the M5 Action Gate still revalidates current
    # authorizations at action time. Set by the Coordinator against the same
    # commit-time authorization snapshot as the page-level covering_target_ref; a
    # runner-supplied value can never set it (RawElement has no such field).
    href_target_ref: str | None = None


class SanitizedObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    title: str | None = None
    text: str = ""
    text_truncated: bool = False
    elements: list[SanitizedElement] = Field(default_factory=list)
    elements_truncated: bool = False
    element_count: int = 0
    has_screenshot: bool = False


@dataclass(frozen=True)
class ActiveAuthorization:
    id: str
    kind: str
    origin: str
    path_prefix: str
    ordinal: int


@dataclass(frozen=True)
class SanitizeResult:
    observation: SanitizedObservation
    screenshot_bytes: bytes | None
    screenshot_rejected: bool  # present but over the cap / undecodable
    # Per-element classification inputs, index-aligned with ``observation.elements``:
    # each is the resolved absolute http(s) href to classify for authorization, or
    # None when the element has no classifiable URL. Transient (never stored); the
    # actual coverage match happens transactionally in ``promote_running`` against
    # the current authorization snapshot. Resolved from the FULL raw href (never a
    # truncated/display-capped value), so authority is never decided on a truncated URL.
    element_href_urls: list[str | None] = field(default_factory=list)


def _clean_text(value: str, cap: int) -> tuple[str, bool]:
    """Strip control characters (except tab/newline), NFC-normalize, and cap."""
    if not value:
        return "", False
    cleaned = "".join(
        ch for ch in value
        if ch in ("\t", "\n") or unicodedata.category(ch)[0] != "C"
    )
    cleaned = unicodedata.normalize("NFC", cleaned)
    if len(cleaned) > cap:
        return cleaned[:cap], True
    return cleaned, False


def _cap_attr(value: str | None) -> str | None:
    if value is None:
        return None
    return value[:MAX_ATTR_CHARS]


def _covering_target_ref(
    url: str, auths: list[ActiveAuthorization], cited_target_ref: str | None
) -> str | None:
    """The active authorization whose scope covers ``url``, preferring the cited
    one; ``None`` if the URL is non-http(s) or no authorization covers it.
    A URL merely appearing in page content never confers authority."""
    try:
        origin, path = normalize_url(url)
    except InvalidRequest:
        return None

    def covers(a: ActiveAuthorization) -> bool:
        return a.origin == origin and path.startswith(a.path_prefix)

    if cited_target_ref is not None:
        cited = next((a for a in auths if a.id == cited_target_ref), None)
        if cited is not None and covers(cited):
            return cited.id
    # Deterministic: by kind priority then ordinal.
    matches = sorted(
        (a for a in auths if covers(a)),
        key=lambda a: (_KIND_PRIORITY.get(a.kind, 99), a.ordinal),
    )
    return matches[0].id if matches else None


def _classifiable_href(page_url: str, raw_href: str | None) -> str | None:
    """Resolve a raw (possibly relative) element href against the observation's
    final page URL into an absolute http(s) URL for authorization classification,
    or None if it is absent, unresolvable, non-http(s), or implausibly long.

    Uses the FULL raw href (never the display-capped value) and never truncates,
    so a coverage decision is never made against a shortened URL. Performs no
    fetch, DNS resolution, or navigation — it only normalizes the string. The
    actual coverage match against the authorization snapshot happens later, in
    ``promote_running``."""
    if not raw_href:
        return None
    try:
        absolute = urljoin(page_url, raw_href.strip())
    except ValueError:
        return None
    if not absolute or len(absolute) > MAX_URL_CHARS:
        return None
    try:
        normalize_url(absolute)  # http(s)-only + well-formed; coverage matched later
    except InvalidRequest:
        return None
    return absolute


def _mark_hrefs(
    obs: SanitizedObservation,
    href_urls: list[str | None],
    auths: list[ActiveAuthorization],
) -> SanitizedObservation:
    """Return a copy of ``obs`` with each element's ``href_target_ref`` set to the
    active authorization covering its href (``href_urls`` index-aligned with
    ``obs.elements``), or None when none covers it. Classified against the current
    ``auths`` snapshot (so a target revoked before commit marks nothing authorized),
    and the page's cited authorization is deliberately NOT applied here — a visible
    URL is covered on its own merits, never by inheriting the page's authority."""
    new_elements: list[SanitizedElement] = []
    for i, el in enumerate(obs.elements):
        url = href_urls[i] if i < len(href_urls) else None
        ref = _covering_target_ref(url, auths, None) if url else None
        new_elements.append(el.model_copy(update={"href_target_ref": ref}))
    return obs.model_copy(update={"elements": new_elements})


class ObservationSanitizer:
    """Turns a raw executor observation into the bounded, secret-free form that
    is stored and (from M5) shown to the planner."""

    def sanitize(self, raw: RawObservation) -> SanitizeResult:
        """Bound every runner-derived field, mask credential values, and split off
        the screenshot. Authority (``covering_target_ref``) is NOT decided here:
        it is determined transactionally against the CURRENT authorizations in
        :meth:`ObservationStore.promote_running`, never from a pre-navigation
        snapshot. Raises :class:`ObservationSanitizationError` if an authority-
        critical field (the final URL) exceeds its hard bound."""
        # The final URL is never truncated: a truncated URL must never reach an
        # authorization check. Reject truthfully when it is implausibly long.
        if len(raw.url) > MAX_URL_CHARS:
            raise ObservationSanitizationError(
                f"final URL exceeds {MAX_URL_CHARS} chars ({len(raw.url)})")

        text, text_trunc = _clean_text(raw.text, MAX_TEXT_CHARS)

        elements: list[SanitizedElement] = []
        element_href_urls: list[str | None] = []  # index-aligned with `elements`
        elements_truncated = raw.elements_truncated
        for el in raw.elements:
            tag = el.tag.strip().lower()
            # Drop excluded tags and any element whose ref is not a well-formed,
            # bounded executor token (a malformed ref could never be actioned).
            if tag in _EXCLUDED_TAGS or not _REF_RE.match(el.ref):
                continue
            if len(elements) >= MAX_ELEMENTS:
                elements_truncated = True
                break
            el_text, _ = _clean_text(el.text, MAX_ELEMENT_TEXT)
            el_type = (el.type or "").strip().lower()[:MAX_TYPE_CHARS] or None
            # The Coordinator DERIVES password classification; it never trusts the
            # runner's is_password flag to be LESS restrictive. A password-typed
            # input is always masked; a runner's is_password=true can only ADD
            # masking, never remove it.
            is_password = el.is_password or (tag == "input" and el_type == "password")
            # Credential opacity (docs/02 Invariant 6; "masks values of credential-
            # filled and password fields"): a credential-filled field (username,
            # secret_text, totp) is indistinguishable here from a benign one, and its
            # live value IS a credential value. The planner/Gate never consume a field
            # value, so the Coordinator emits NO input value into a persisted/model-
            # facing observation — not a password's, and not any other field's.
            value = None
            elements.append(SanitizedElement(
                ref=el.ref, tag=tag[:MAX_TAG_CHARS], type=el_type, text=el_text,
                name=_cap_attr(el.name), href=_cap_attr(el.href),
                value=value, is_password=is_password,
            ))
            # Resolve the FULL raw href (not the capped display value) for later,
            # transactional authorization classification. href_target_ref stays
            # None here; promote_running fills it from the current auth snapshot.
            element_href_urls.append(_classifiable_href(raw.url, el.href))

        screenshot_bytes: bytes | None = None
        screenshot_rejected = False
        if raw.screenshot_b64:
            try:
                decoded = base64.b64decode(raw.screenshot_b64, validate=True)
            except (binascii.Error, ValueError):
                screenshot_rejected = True
            else:
                if len(decoded) > MAX_SCREENSHOT_BYTES:
                    screenshot_rejected = True
                else:
                    screenshot_bytes = decoded

        title, _ = _clean_text(raw.title or "", MAX_ATTR_CHARS) if raw.title else ("", False)
        observation = SanitizedObservation(
            url=raw.url,
            title=title or None,
            text=text,
            text_truncated=raw.text_truncated or text_trunc,
            elements=elements,
            elements_truncated=elements_truncated,
            element_count=len(elements),
            has_screenshot=screenshot_bytes is not None,
        )
        return SanitizeResult(
            observation=observation,
            screenshot_bytes=screenshot_bytes,
            screenshot_rejected=screenshot_rejected,
            element_href_urls=element_href_urls,
        )


@dataclass(frozen=True)
class StoredObservation:
    id: str
    task_id: str
    runner_session_id: str
    url: str
    title: str | None
    covering_target_ref: str | None
    sanitized_json: str
    screenshot_path: str | None
    created_at: str
    # M5: the action that produced this observation (NULL for the initial /
    # post-handoff capture), and the durable per-task insertion counter that
    # defines the "latest" observation (MAX(obs_seq)) deterministically.
    action_id: str | None = None
    obs_seq: int = 0


_ACTIVE_AUTH_SQL = (
    "SELECT id, kind, origin, path_prefix, ordinal FROM target_authorizations "
    "WHERE task_id = ? AND revoked_at IS NULL ORDER BY ordinal"
)


def _rows_to_auths(rows: list[Any]) -> list[ActiveAuthorization]:
    return [ActiveAuthorization(id=r["id"], kind=r["kind"], origin=r["origin"],
                                path_prefix=r["path_prefix"], ordinal=int(r["ordinal"]))
            for r in rows]


def load_active_authorizations(db: Database, task_id: str) -> list[ActiveAuthorization]:
    """A point-in-time snapshot of the task's active authorizations. Used only to
    CHOOSE where to navigate; durable authority is re-derived transactionally in
    :meth:`ObservationStore.promote_running`, never from this snapshot."""
    return _rows_to_auths(db.query_all(_ACTIVE_AUTH_SQL, (task_id,)))


def _active_authorizations_tx(conn: Connection, task_id: str) -> list[ActiveAuthorization]:
    """The task's CURRENT active authorizations, read inside the caller's
    transaction so authority reflects any revocation committed before this
    transaction began (the single-writer model serializes revoke vs. promote)."""
    return _rows_to_auths(conn.execute(_ACTIVE_AUTH_SQL, (task_id,)).fetchall())


def select_initial_authorization(
    auths: list[ActiveAuthorization],
) -> ActiveAuthorization | None:
    """First active authorization in frozen creation/priority order
    (operator_provided → skill_preauthorized → operator_approved_discovered →
    system_configured, then by durable ``ordinal``)."""
    if not auths:
        return None
    return sorted(auths, key=lambda a: (_KIND_PRIORITY.get(a.kind, 99), a.ordinal))[0]


def initial_navigation_url(auth: ActiveAuthorization) -> str:
    """Concrete starting URL from an authorization's normalized scope."""
    prefix = auth.path_prefix if auth.path_prefix.startswith("/") else "/" + auth.path_prefix
    return auth.origin + prefix


def insert_observation_tx(
    conn: Connection,
    *,
    obs_id: str,
    task_id: str,
    runner_session_id: str,
    sanitized: SanitizedObservation,
    element_href_urls: list[str | None] | None,
    cited_target_ref: str | None,
    screenshot_path: str | None,
    action_id: str | None,
) -> tuple[str, str | None]:
    """Insert one observation inside the caller's transaction and return
    ``(obs_id, covering_target_ref)``.

    Authority is derived HERE against the task's CURRENT active authorizations
    (never a pre-navigation snapshot): ``cited_target_ref`` is preferred only if
    still active and covering the final URL, else another currently-covering
    authorization by kind/ordinal, else NULL (a truthful unauthorized page). Each
    visible href is marked from the SAME snapshot (informational only). ``obs_seq``
    is the next durable per-task counter; ``action_id`` is the producing action
    (NULL for the initial / post-handoff capture). Shared by the initial-observation
    promotion and the post-action dispatch result so both derive authority the same
    way in one transaction."""
    now = utcnow_iso()
    auths = _active_authorizations_tx(conn, task_id)
    covering = _covering_target_ref(sanitized.url, auths, cited_target_ref)
    marked = _mark_hrefs(sanitized, element_href_urls or [], auths)
    payload = json.dumps(marked.model_dump(), separators=(",", ":"), ensure_ascii=False)
    conn.execute(
        "INSERT INTO observations(id, task_id, runner_session_id, url, title, "
        "covering_target_ref, sanitized_json, screenshot_path, created_at, action_id, obs_seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "(SELECT COALESCE(MAX(obs_seq), 0) + 1 FROM observations WHERE task_id = ?))",
        (obs_id, task_id, runner_session_id, marked.url, marked.title, covering, payload,
         screenshot_path, now, action_id, task_id),
    )
    return obs_id, covering


class ObservationStore:
    """Coordinator-authoritative observation persistence."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def promote_running(
        self,
        *,
        obs_id: str | None = None,
        task_id: str,
        runner_session_id: str,
        sanitized: SanitizedObservation,
        element_href_urls: list[str | None] | None = None,
        cited_target_ref: str | None = None,
        screenshot_path: str | None,
    ) -> str:
        """Insert the initial observation AND transition ``starting → running``
        AND write the ``task_state_changed`` audit event in ONE transaction.

        Authority (``covering_target_ref``) is determined INSIDE this transaction
        against the task's CURRENT active authorizations, never a pre-navigation
        snapshot: ``cited_target_ref`` is preferred only if it is still active and
        covers the sanitized final URL; otherwise another currently-active covering
        authorization is chosen deterministically (kind priority, then ordinal);
        otherwise coverage is NULL. An unauthorized page is a truthful state with
        NULL authority — it is never a reason to fail.

        Each visible element href (``element_href_urls``, index-aligned with
        ``sanitized.elements``) is independently marked with its covering
        authorization (``href_target_ref``) using this SAME snapshot — informational
        observation metadata only, never durable authority. Returns the observation
        id (caller may pass one so a screenshot artifact can be named first). If
        anything fails, nothing commits and the task stays ``starting`` (never
        ``running`` without its observation)."""
        obs_id = obs_id or new_ulid()
        with self._db.transaction() as conn:
            # The initial observation has no producing action (action_id NULL).
            insert_observation_tx(
                conn, obs_id=obs_id, task_id=task_id, runner_session_id=runner_session_id,
                sanitized=sanitized, element_href_urls=element_href_urls,
                cited_target_ref=cited_target_ref, screenshot_path=screenshot_path,
                action_id=None,
            )
            transition_task_tx(conn, task_id=task_id, to=TaskState.RUNNING,
                               reason="initial_observation")
        return obs_id

    def latest_for_task(self, task_id: str) -> StoredObservation | None:
        # "Latest" is the greatest durable obs_seq (not created_at/id: the clock is
        # millisecond-precision and ULIDs are not monotonic within a millisecond).
        row = self._db.query_one(
            "SELECT * FROM observations WHERE task_id = ? ORDER BY obs_seq DESC LIMIT 1",
            (task_id,))
        return _row_to_obs(row) if row is not None else None

    def list_for_task(self, task_id: str, limit: int = 50) -> list[StoredObservation]:
        rows = self._db.query_all(
            "SELECT * FROM observations WHERE task_id = ? ORDER BY obs_seq LIMIT ?",
            (task_id, limit))
        return [_row_to_obs(r) for r in rows]

    def get(self, obs_id: str) -> StoredObservation | None:
        row = self._db.query_one("SELECT * FROM observations WHERE id = ?", (obs_id,))
        return _row_to_obs(row) if row is not None else None


def _row_to_obs(r: Any) -> StoredObservation:
    keys = r.keys()
    return StoredObservation(
        id=r["id"], task_id=r["task_id"], runner_session_id=r["runner_session_id"],
        url=r["url"], title=r["title"], covering_target_ref=r["covering_target_ref"],
        sanitized_json=r["sanitized_json"], screenshot_path=r["screenshot_path"],
        created_at=r["created_at"],
        # Tolerate a pre-0005 row shape in case a caller selects an M4 projection.
        action_id=r["action_id"] if "action_id" in keys else None,
        obs_seq=int(r["obs_seq"]) if "obs_seq" in keys else 0,
    )
