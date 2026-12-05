"""M5 model_gateway health subsystem: unconfigured does not degrade overall;
a healthy gateway is healthy; a degraded provider degrades (never 503s)."""

from __future__ import annotations

from typing import Any

from app.health import AppState, Phase, flag_planner_fault, health_payload


class _GwStub:
    def __init__(self, status: str) -> None:
        self._status = status

    def subsystem_status(self) -> dict[str, Any]:
        return {"status": self._status, "routes": {"default": {"entries": 1}}}


def _running(state: AppState) -> AppState:
    state.phase = Phase.RUNNING
    return state


def test_unconfigured_does_not_degrade(bootstrapped_state: AppState) -> None:
    state = _running(bootstrapped_state)
    assert state.model_gateway is None
    body, code = health_payload(state)
    assert body["subsystems"]["model_gateway"] == {"status": "unconfigured", "routes": {}}
    assert body["status"] == "healthy" and code == 200


def test_healthy_gateway(bootstrapped_state: AppState) -> None:
    state = _running(bootstrapped_state)
    state.model_gateway = _GwStub("healthy")
    body, code = health_payload(state)
    assert body["subsystems"]["model_gateway"]["status"] == "healthy"
    assert body["status"] == "healthy" and code == 200


def test_degraded_gateway_degrades_overall_not_503(bootstrapped_state: AppState) -> None:
    state = _running(bootstrapped_state)
    state.model_gateway = _GwStub("degraded")
    body, code = health_payload(state)
    assert body["subsystems"]["model_gateway"]["status"] == "degraded"
    assert body["status"] == "degraded"
    assert code == 200  # degraded is never a 503 / never refuses intake


def test_planner_healthy_by_default(bootstrapped_state: AppState) -> None:
    state = _running(bootstrapped_state)
    body, code = health_payload(state)
    assert body["subsystems"]["planner"] == {"status": "healthy"}
    assert body["status"] == "healthy" and code == 200


def test_planner_persistence_fault_degrades_not_503(bootstrapped_state: AppState) -> None:
    # The fail-closed escalation surfaces as "degraded" (non-silent), never a 503 —
    # availability is preserved while the stranded-task condition is visible.
    state = _running(bootstrapped_state)
    flag_planner_fault(state, "terminal reconciliation unpersistable: task t1 (OSError)")
    body, code = health_payload(state)
    assert body["subsystems"]["planner"]["status"] == "degraded"
    assert "unpersistable" in body["subsystems"]["planner"]["detail"]
    assert body["status"] == "degraded" and code == 200
