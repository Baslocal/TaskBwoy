"""Podman adapter: argv construction and truthful output parsing (fake runner)."""

from __future__ import annotations

import pytest

from app.podman import PodmanAdapter, PodmanError, ProcResult, RunnerLimits


class FakeExec:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.responses: list[ProcResult] = []
        self.default = ProcResult(0, "", "")

    def push(self, rc: int = 0, out: str = "", err: str = "") -> None:
        self.responses.append(ProcResult(rc, out, err))

    async def __call__(self, argv: list[str], timeout: float) -> ProcResult:
        self.calls.append(argv)
        return self.responses.pop(0) if self.responses else self.default


def _adapter() -> tuple[PodmanAdapter, FakeExec]:
    fake = FakeExec()
    return PodmanAdapter("/usr/bin/podman", run=fake), fake


async def test_no_shell_fixed_argv() -> None:
    a, fake = _adapter()
    fake.push(0, "4.9.0")
    await a.version()
    assert fake.calls[0][0] == "/usr/bin/podman"
    # M3: cgroupfs manager is a GLOBAL option, right after the binary.
    assert fake.calls[0][1] == "--cgroup-manager=cgroupfs"
    assert all(isinstance(x, str) for x in fake.calls[0])


async def test_cgroup_manager_global_on_every_command() -> None:
    """Every adapter call must start [podman, --cgroup-manager=cgroupfs, ...] so
    runner objects are created/inspected/removed under one consistent manager.
    argv is recorded before any output parsing, so output-parse errors are
    irrelevant here — only the argv prefix is asserted."""
    import contextlib

    from app.podman import PodmanError
    a, fake = _adapter()
    for call in (
        lambda: a.version(),
        lambda: a.image_exists("img@sha256:abc"),
        lambda: a.pod_create("tb-r1", {"taskbwoy.managed": "true"}),
        lambda: a.pod_exists("tb-r1"),
        lambda: a.pod_labels("tb-r1"),
        lambda: a.pod_running("tb-r1"),
        lambda: a.pod_remove("tb-r1"),
        lambda: a.list_managed_pods(),
        lambda: a.container_exit("c"),
        lambda: a.run_executor(
            pod_name="tb-r1", container_name="tb-r1-executor", image_ref="img@sha256:abc",
            limits=RunnerLimits("1.0", 512, 256), sock_host_path="/h/s.sock",
            sock_container_path="/run/taskbwoy/executor.sock", labels={}),
    ):
        with contextlib.suppress(PodmanError):
            await call()
    assert fake.calls, "no calls recorded"
    for argv in fake.calls:
        assert argv[0] == "/usr/bin/podman"
        assert argv[1] == "--cgroup-manager=cgroupfs", argv


async def test_pod_create_network_none_userns_labels() -> None:
    a, fake = _adapter()
    await a.pod_create("tb-r1", {"taskbwoy.managed": "true", "taskbwoy.task_id": "t"},
                       userns="keep-id:uid=1000,gid=1000")
    argv = fake.calls[0]
    assert argv[:4] == ["/usr/bin/podman", "--cgroup-manager=cgroupfs", "pod", "create"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    # userns mapping is at POD creation, not container run.
    assert "--userns" in argv and argv[argv.index("--userns") + 1] == "keep-id:uid=1000,gid=1000"
    assert "taskbwoy.managed=true" in argv


async def test_run_executor_flags_no_userns_with_env() -> None:
    a, fake = _adapter()
    await a.run_executor(
        pod_name="tb-r1", container_name="tb-r1-executor", image_ref="img@sha256:abc",
        limits=RunnerLimits("1.5", 2048, 512), sock_host_path="/h/s.sock",
        sock_container_path="/run/taskbwoy/executor.sock",
        labels={"taskbwoy.managed": "true"},
        env={"TASKBWOY_HEARTBEAT_SEC": "5", "TASKBWOY_MAX_FRAME_BYTES": "999"},
    )
    argv = fake.calls[0]
    assert argv[:3] == ["/usr/bin/podman", "--cgroup-manager=cgroupfs", "run"]
    # Split the delegated cgroup so limits are enforced in the payload child.
    assert "--cgroups=split" in argv
    assert "--read-only" in argv
    assert "--security-opt" in argv and "no-new-privileges" in argv
    assert "--cap-drop" in argv and "ALL" in argv
    assert "--cpus" in argv and argv[argv.index("--cpus") + 1] == "1.5"
    assert "--memory" in argv and "2048m" in argv
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "512"
    assert "--cgroup-parent" not in argv  # split, not an external parent
    assert "--userns" not in argv  # userns is established at pod level
    assert "--env" in argv and "TASKBWOY_HEARTBEAT_SEC=5" in argv
    assert "TASKBWOY_MAX_FRAME_BYTES=999" in argv
    assert argv[-1] == "executor" and "img@sha256:abc" in argv


async def test_pod_exists_tristate() -> None:
    a, fake = _adapter()
    fake.push(0)
    assert await a.pod_exists("tb-r1") is True
    fake.push(1)
    assert await a.pod_exists("tb-r1") is False
    fake.push(2, "", "runtime error")   # unexpected rc → PodmanError, NOT "absent"
    with pytest.raises(PodmanError):
        await a.pod_exists("tb-r1")


async def test_inspect_running_and_labels() -> None:
    a, fake = _adapter()
    fake.push(0)  # pod_exists → exists
    fake.push(0, '[{"Name":"tb-r1","State":"Running","Labels":{"taskbwoy.managed":"true"}}]')
    assert await a.pod_running("tb-r1") is True
    fake.push(0)  # exists
    fake.push(0, '[{"Name":"tb-r1","Labels":{"taskbwoy.runner_id":"r1"}}]')
    labels = await a.pod_labels("tb-r1")
    assert labels == {"taskbwoy.runner_id": "r1"}
    fake.push(1)  # definitely absent
    assert await a.inspect_pod("tb-r1") is None


async def test_inspect_runtime_failure_raises() -> None:
    a, fake = _adapter()
    fake.push(0)       # pod_exists → exists
    fake.push(7, "", "boom")  # inspect runtime failure
    with pytest.raises(PodmanError):
        await a.inspect_pod("tb-r1")


async def test_container_exit_absent_vs_error() -> None:
    a, fake = _adapter()
    fake.push(0, "137 true\n")
    assert await a.container_exit("c") == (137, True)
    fake.push(125, "", "no such container")
    assert await a.container_exit("c") is None   # absent, not an error
    fake.push(7, "", "runtime error")
    with pytest.raises(PodmanError):
        await a.container_exit("c")


async def test_list_managed_pods_filter_and_parse() -> None:
    a, fake = _adapter()
    fake.push(0, '[{"Name":"tb-r1","Labels":{"taskbwoy.managed":"true"}}]')
    pods = await a.list_managed_pods()
    assert [p["Name"] for p in pods] == ["tb-r1"]
    assert any("label=taskbwoy.managed=true" in arg for arg in fake.calls[0])
    fake.push(0, "")
    assert await a.list_managed_pods() == []
    fake.push(0, "not json")
    with pytest.raises(PodmanError):
        await a.list_managed_pods()


async def test_image_exists_tristate() -> None:
    a, fake = _adapter()
    fake.push(0)
    assert await a.image_exists("img@sha256:abc") is True
    fake.push(1)
    assert await a.image_exists("img@sha256:abc") is False
    fake.push(5, "", "boom")
    with pytest.raises(PodmanError):
        await a.image_exists("img@sha256:abc")
