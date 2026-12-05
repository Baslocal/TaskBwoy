"""M4 API: observations in task detail and the screenshot route (path-safe)."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import register_api
from app.artifacts import ArtifactStore
from app.config import BudgetConfig
from app.health import AppState
from app.observations import ObservationStore, SanitizedObservation
from app.runners import RunnerService
from app.tasks import TaskService, TaskSubmission
from app.ulid import new_ulid

PNG = b"\x89PNG\r\n\x1a\n" + b"fakepng" * 10


def _app(state: AppState) -> TestClient:
    app = FastAPI()
    service = TaskService(state.db, BudgetConfig(), [])
    register_api(app, state, service)
    return TestClient(app)


def _running_task_with_obs(
    state: AppState, tmp_path: Path, *, with_shot: bool = True
) -> tuple[str, str]:
    svc = TaskService(state.db, BudgetConfig(), [])
    task, _ = svc.create(TaskSubmission(title="t", instructions="i", source_channel="api",
                                        submission_key=new_ulid(), targets=["https://example.com/"]))
    session = RunnerService(state.db).provision_intent(task.id)
    store = ObservationStore(state.db)
    artifacts = ArtifactStore(str(tmp_path / "artifacts"))
    artifacts.ensure_root()
    obs_id = new_ulid()
    shot_rel = artifacts.write_screenshot(task.id, obs_id, PNG) if with_shot else None
    store.promote_running(obs_id=obs_id, task_id=task.id, runner_session_id=session.id,
                          sanitized=SanitizedObservation(url="https://example.com/", title="T",
                                                         text="hello", element_count=0,
                                                         has_screenshot=with_shot),
                          cited_target_ref=None, screenshot_path=shot_rel)
    state.observations = store
    state.artifacts = artifacts
    return task.id, obs_id


def test_task_detail_includes_observations(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, obs_id = _running_task_with_obs(bootstrapped_state, tmp_path)
    client = _app(bootstrapped_state)
    body = client.get(f"/v1/tasks/{tid}").json()
    assert body["state"] == "running"
    assert len(body["observations"]) == 1
    obs = body["observations"][0]
    assert obs["id"] == obs_id
    assert obs["url"] == "https://example.com/"
    assert obs["sanitized"]["text"] == "hello"
    assert obs["screenshot_url"] == f"/v1/tasks/{tid}/observations/{obs_id}/screenshot"


def test_screenshot_happy_path(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, obs_id = _running_task_with_obs(bootstrapped_state, tmp_path)
    client = _app(bootstrapped_state)
    r = client.get(f"/v1/tasks/{tid}/observations/{obs_id}/screenshot")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == PNG


def test_screenshot_wrong_task_404(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, obs_id = _running_task_with_obs(bootstrapped_state, tmp_path)
    client = _app(bootstrapped_state)
    r = client.get(f"/v1/tasks/{new_ulid()}/observations/{obs_id}/screenshot")
    assert r.status_code == 404


def test_screenshot_missing_obs_404(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, _ = _running_task_with_obs(bootstrapped_state, tmp_path)
    client = _app(bootstrapped_state)
    r = client.get(f"/v1/tasks/{tid}/observations/{new_ulid()}/screenshot")
    assert r.status_code == 404


def test_screenshot_pruned_file_404(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, obs_id = _running_task_with_obs(bootstrapped_state, tmp_path)
    # delete the artifact file (simulate retention pruning), the row remains
    resolved = bootstrapped_state.artifacts.resolve(f"{tid}/{obs_id}.png")
    assert resolved is not None
    resolved.unlink()
    client = _app(bootstrapped_state)
    r = client.get(f"/v1/tasks/{tid}/observations/{obs_id}/screenshot")
    assert r.status_code == 404


def test_screenshot_no_screenshot_404(bootstrapped_state: AppState, tmp_path: Path) -> None:
    tid, obs_id = _running_task_with_obs(bootstrapped_state, tmp_path, with_shot=False)
    client = _app(bootstrapped_state)
    r = client.get(f"/v1/tasks/{tid}/observations/{obs_id}/screenshot")
    assert r.status_code == 404
