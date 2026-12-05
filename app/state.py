"""Task state enum and the frozen transition table.

This module is the single domain authority for which task-state transitions are
legal (``docs/03_DATA_AND_CONTRACTS.md § Task State Machine``). It holds no
persistence and no triggers — persistence and transition execution live in
``app/tasks.py``. The full transition table is defined here for all milestones;
in M2 only ``queued → aborted`` is driven by a real trigger (operator abort).
"""

from __future__ import annotations

from enum import Enum


class TaskState(str, Enum):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    OPERATOR_CONTROL = "operator_control"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.FAILED, TaskState.ABORTED}
)

# The frozen set of legal (from -> to) edges. Terminal states have no outgoing
# edges. `queued` is deliberately excepted from lockdown/shutdown/unexpected-
# shutdown aborts elsewhere (a queued task persists); the only queued exit is to
# `aborted` via operator abort, which is the one edge M2 drives.
_LEGAL_EDGES: frozenset[tuple[TaskState, TaskState]] = frozenset(
    {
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
)


def is_terminal(state: TaskState) -> bool:
    return state in TERMINAL_STATES


def is_legal_transition(src: TaskState, dst: TaskState) -> bool:
    return (src, dst) in _LEGAL_EDGES


def legal_targets(src: TaskState) -> frozenset[TaskState]:
    return frozenset(dst for (s, dst) in _LEGAL_EDGES if s == src)
