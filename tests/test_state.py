"""Frozen transition table: every legal edge, every illegal edge, terminals."""

from __future__ import annotations

import itertools

from app.state import (
    TERMINAL_STATES,
    TaskState,
    is_legal_transition,
    is_terminal,
    legal_targets,
)

# The authoritative legal edge set, restated here independently so the test is a
# real cross-check of app/state.py rather than a tautology.
EXPECTED_LEGAL = {
    (TaskState.QUEUED, TaskState.STARTING),
    (TaskState.QUEUED, TaskState.ABORTED),
    (TaskState.STARTING, TaskState.RUNNING),
    (TaskState.STARTING, TaskState.FAILED),
    (TaskState.STARTING, TaskState.ABORTED),
    (TaskState.RUNNING, TaskState.AWAITING_APPROVAL),
    (TaskState.RUNNING, TaskState.OPERATOR_CONTROL),
    (TaskState.RUNNING, TaskState.COMPLETED),
    (TaskState.RUNNING, TaskState.FAILED),
    (TaskState.RUNNING, TaskState.ABORTED),
    (TaskState.AWAITING_APPROVAL, TaskState.RUNNING),
    (TaskState.AWAITING_APPROVAL, TaskState.OPERATOR_CONTROL),
    (TaskState.AWAITING_APPROVAL, TaskState.FAILED),
    (TaskState.AWAITING_APPROVAL, TaskState.ABORTED),
    (TaskState.OPERATOR_CONTROL, TaskState.RUNNING),
    (TaskState.OPERATOR_CONTROL, TaskState.FAILED),
    (TaskState.OPERATOR_CONTROL, TaskState.ABORTED),
}


def test_every_edge_matches_expected() -> None:
    for src, dst in itertools.product(TaskState, TaskState):
        assert is_legal_transition(src, dst) is ((src, dst) in EXPECTED_LEGAL)


def test_terminal_states_have_no_outgoing() -> None:
    for term in TERMINAL_STATES:
        assert legal_targets(term) == frozenset()
        for dst in TaskState:
            assert not is_legal_transition(term, dst)


def test_terminal_set() -> None:
    assert {TaskState.COMPLETED, TaskState.FAILED, TaskState.ABORTED} == TERMINAL_STATES
    assert is_terminal(TaskState.ABORTED)
    assert not is_terminal(TaskState.QUEUED)


def test_queued_only_reachable_exit_in_m2_is_abort() -> None:
    # queued → starting exists for M3, but queued → aborted is the M2 trigger.
    assert is_legal_transition(TaskState.QUEUED, TaskState.ABORTED)
    assert is_legal_transition(TaskState.QUEUED, TaskState.STARTING)
    assert not is_legal_transition(TaskState.QUEUED, TaskState.RUNNING)
    assert not is_legal_transition(TaskState.QUEUED, TaskState.COMPLETED)
