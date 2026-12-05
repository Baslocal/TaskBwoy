"""M5 next_action discriminated union: every valid variant parses; malformed,
unknown-type, extra-field, and out-of-range inputs are rejected with a safe
structural message (never echoing page content)."""

from __future__ import annotations

import pytest

from app.next_action import (
    BROWSER_ACTION_TYPES,
    CONTROL_ACTION_TYPES,
    ELEMENT_ACTION_TYPES,
    NextActionError,
    TypeAction,
    parse_next_action,
)

VALID = [
    {"type": "navigate", "target_ref": "tgt_1", "url": "https://x/y"},
    {"type": "click", "target_ref": "tgt_1", "observation_id": "obs_1", "element": "e3"},
    {"type": "type", "target_ref": "tgt_1", "observation_id": "obs_1", "element": "e3",
     "text": "hi", "submit": True},
    {"type": "select_option", "target_ref": "tgt_1", "observation_id": "obs_1",
     "element": "e3", "value": "2026"},
    {"type": "press_key", "target_ref": "tgt_1", "key": "Enter"},
    {"type": "scroll", "target_ref": "tgt_1", "direction": "down"},
    {"type": "wait_for", "target_ref": "tgt_1", "condition": "network_idle", "timeout_sec": 10},
    {"type": "extract", "target_ref": "tgt_1", "observation_id": "obs_1", "element": "e3"},
    {"type": "download", "target_ref": "tgt_1", "observation_id": "obs_1", "element": "e3"},
    {"type": "fill_credential", "target_ref": "tgt_1", "observation_id": "obs_1",
     "element": "e3", "credential_ref": "gh_pw"},
    {"type": "finish", "result": {"summary": "done", "data": {"k": 1}}},
    {"type": "give_up", "reason": "stuck"},
    {"type": "request_target", "url": "https://docs/x", "reason": "found"},
    {"type": "request_handoff", "reason": "captcha"},
]


def test_all_14_variants_parse() -> None:
    types = set()
    for obj in VALID:
        act = parse_next_action(obj)
        assert act.type == obj["type"]
        types.add(act.type)
    assert types == BROWSER_ACTION_TYPES | CONTROL_ACTION_TYPES
    assert len(VALID) == 14


def test_note_optional_and_bounded() -> None:
    assert parse_next_action({"type": "give_up", "reason": "x", "note": "ok"}).note == "ok"
    with pytest.raises(NextActionError):
        parse_next_action({"type": "give_up", "reason": "x", "note": "z" * 281})


def test_type_default_submit_false() -> None:
    act = parse_next_action(
        {"type": "type", "target_ref": "t", "observation_id": "o", "element": "e", "text": "x"})
    assert isinstance(act, TypeAction)
    assert act.submit is False


@pytest.mark.parametrize("bad", [
    {"type": "navigate", "target_ref": "t"},  # missing url
    {"type": "navigate", "target_ref": "t", "url": ""},  # empty url
    {"type": "click", "target_ref": "t", "observation_id": "o", "element": "e", "x": 1},  # extra
    {"type": "nope"},  # unknown discriminator
    {},  # no type
    {"type": "scroll", "target_ref": "t", "direction": "sideways"},  # bad enum
    {"type": "wait_for", "target_ref": "t", "condition": "network_idle", "timeout_sec": 0},  # range
    {"type": "finish"},  # missing result
    {"type": "finish", "result": {"data": {}}},  # missing summary
    {"type": "press_key", "target_ref": "t", "key": ""},  # empty key
    "not even an object",
])
def test_invalid_rejected(bad: object) -> None:
    with pytest.raises(NextActionError):
        parse_next_action(bad)


def test_error_message_is_structural_only() -> None:
    # The message must describe the shape, never echo the offending value/content.
    secret = "SUPER_SECRET_PAGE_TEXT"
    try:
        parse_next_action({"type": "type", "target_ref": "t", "observation_id": "o",
                           "element": "e", "text": secret, "mystery": secret})
    except NextActionError as exc:
        assert secret not in str(exc)
        assert "extra_forbidden" in str(exc) or "mystery" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected rejection")


def test_type_sets_are_disjoint_and_cover() -> None:
    assert BROWSER_ACTION_TYPES.isdisjoint(CONTROL_ACTION_TYPES)
    assert ELEMENT_ACTION_TYPES <= BROWSER_ACTION_TYPES
    assert len(BROWSER_ACTION_TYPES) == 10 and len(CONTROL_ACTION_TYPES) == 4
