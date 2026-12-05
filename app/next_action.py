"""The planner's ``next_action`` contract (M5).

The planner model returns exactly one JSON object per cycle. It is validated here
as a Pydantic v2 discriminated union on ``type`` with ``extra='forbid'`` (unknown
fields are rejected). This module is pure schema + validation; it holds no model
access, no gating, and no state. The Action Gate (``app/gate.py``) performs the
deeper checks (target authority, observation freshness, budget) against live
state; this module only guarantees the shape and typed parameters are valid.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError


class NextActionError(Exception):
    """Raised when planner output is not a valid ``next_action`` object.

    The planner loop records this as an ``invalid_output`` model-call outcome and
    re-requests (bounded by ``[models].max_invalid_output_retries``) before the
    task fails ``planner_invalid_output``.
    """


class _ActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Optional, never-trusted operator-facing annotation (logged, not acted on).
    note: str | None = Field(default=None, max_length=280)


# --- Browser actions (require target_ref; gated for authority at the Gate) ------

class NavigateAction(_ActionBase):
    type: Literal["navigate"]
    target_ref: str = Field(min_length=1)
    url: str = Field(min_length=1)


class ClickAction(_ActionBase):
    type: Literal["click"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)


class TypeAction(_ActionBase):
    type: Literal["type"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)
    text: str
    submit: bool = False


class SelectOptionAction(_ActionBase):
    type: Literal["select_option"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)
    value: str


class PressKeyAction(_ActionBase):
    type: Literal["press_key"]
    target_ref: str = Field(min_length=1)
    key: str = Field(min_length=1, max_length=64)


class ScrollAction(_ActionBase):
    type: Literal["scroll"]
    target_ref: str = Field(min_length=1)
    direction: Literal["up", "down"]


class WaitForAction(_ActionBase):
    type: Literal["wait_for"]
    target_ref: str = Field(min_length=1)
    condition: Literal["load", "domcontentloaded", "network_idle"]
    timeout_sec: int = Field(ge=1, le=120)


class ExtractAction(_ActionBase):
    type: Literal["extract"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)


class DownloadAction(_ActionBase):
    type: Literal["download"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)


class FillCredentialAction(_ActionBase):
    type: Literal["fill_credential"]
    target_ref: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    element: str = Field(min_length=1)
    credential_ref: str = Field(min_length=1)


# --- Control actions (no target_ref) -------------------------------------------

class FinishResult(_ActionBase):
    # Reuses the forbid-extra base but is a result payload, not an action; it
    # carries no note semantics (a stray note is simply allowed and ignored).
    summary: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)


class FinishAction(_ActionBase):
    type: Literal["finish"]
    result: FinishResult


class GiveUpAction(_ActionBase):
    type: Literal["give_up"]
    reason: str = Field(min_length=1)


class RequestTargetAction(_ActionBase):
    type: Literal["request_target"]
    url: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class RequestHandoffAction(_ActionBase):
    type: Literal["request_handoff"]
    reason: str = Field(min_length=1)


AnyNextAction = (
    NavigateAction
    | ClickAction
    | TypeAction
    | SelectOptionAction
    | PressKeyAction
    | ScrollAction
    | WaitForAction
    | ExtractAction
    | DownloadAction
    | FillCredentialAction
    | FinishAction
    | GiveUpAction
    | RequestTargetAction
    | RequestHandoffAction
)

NextAction = Annotated[AnyNextAction, Field(discriminator="type")]

_ADAPTER: TypeAdapter[AnyNextAction] = TypeAdapter(NextAction)

# Browser (executor-bound) action types vs control (Coordinator-only) actions.
BROWSER_ACTION_TYPES: frozenset[str] = frozenset(
    {"navigate", "click", "type", "select_option", "press_key",
     "scroll", "wait_for", "extract", "download", "fill_credential"}
)
CONTROL_ACTION_TYPES: frozenset[str] = frozenset(
    {"finish", "give_up", "request_target", "request_handoff"}
)
# Element actions carry an observation_id + element ref the Gate validates for
# freshness and membership.
ELEMENT_ACTION_TYPES: frozenset[str] = frozenset(
    {"click", "type", "select_option", "extract", "download", "fill_credential"}
)


def parse_next_action(data: object) -> AnyNextAction:
    """Validate one planner-proposed action object, or raise ``NextActionError``.

    ``data`` is the already-JSON-decoded object from the model. A raw pydantic
    ``ValidationError`` never escapes; callers get a ``NextActionError`` whose
    message is safe to record (it carries no page content — only the structural
    reason). The planner must not hand prompt/completion text to the logger; this
    message is derived solely from the object's shape.
    """
    try:
        return _ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise NextActionError(_summarize(exc)) from exc


def _summarize(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        parts.append(f"{loc}: {err['type']}")
    return "invalid next_action: " + "; ".join(parts[:6])
