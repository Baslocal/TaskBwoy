"""M4 Podman adapter argv: egress network/DNS, the executor-only seccomp
exception, /dev/shm, and the forbidden flags that must never appear."""

from __future__ import annotations

import contextlib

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


async def test_pod_create_attaches_network_and_dns() -> None:
    a, fake = _adapter()
    await a.pod_create("tb-r1", {"taskbwoy.managed": "true"},
                       userns="keep-id:uid=1000,gid=1000",
                       network="tb-runner-net", dns=["1.1.1.1", "9.9.9.9"])
    argv = fake.calls[0]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "tb-runner-net"
    assert "none" not in argv  # M4 no longer uses --network none
    dns_vals = [argv[i + 1] for i, x in enumerate(argv) if x == "--dns"]
    assert dns_vals == ["1.1.1.1", "9.9.9.9"]
    # seccomp is NOT applied at pod creation
    assert "seccomp=unconfined" not in argv


async def test_run_executor_seccomp_exception_and_hardening() -> None:
    a, fake = _adapter()
    await a.run_executor(
        pod_name="tb-r1", container_name="tb-r1-executor", image_ref="img@sha256:abc",
        limits=RunnerLimits("1.5", 2048, 512), sock_host_path="/h/s.sock",
        sock_container_path="/run/taskbwoy/executor.sock", labels={}, shm_size_mb=256)
    argv = fake.calls[0]
    joined = " ".join(argv)
    # the approved, narrow OCI seccomp exception — ONLY on the executor run
    assert "--security-opt" in argv and "seccomp=unconfined" in argv
    # all other hardening preserved
    assert "no-new-privileges" in argv
    assert "--cap-drop" in argv and "ALL" in argv
    assert "--cgroups=split" in argv
    assert "--read-only" in argv
    assert "--shm-size" in argv and argv[argv.index("--shm-size") + 1] == "256m"
    # forbidden flags must NEVER appear
    for forbidden in ("--privileged", "--cap-add", "SYS_ADMIN", "--network", "--pid", "--ipc"):
        assert forbidden not in argv, forbidden
    assert "host" not in argv
    assert "--no-sandbox" not in joined
    assert "--disable-seccomp-filter-sandbox" not in joined


async def test_global_call_not_unconfined() -> None:
    """The global _call wrapper selects cgroupfs but must NOT make every podman
    invocation seccomp=unconfined — the exception is scoped to the executor run."""
    a, fake = _adapter()
    for call in (
        lambda: a.version(),
        lambda: a.image_exists("img@sha256:abc"),
        lambda: a.network_exists("tb-runner-net"),
        lambda: a.pod_create("tb-r1", {}, userns="keep-id:uid=1000,gid=1000",
                             network="tb-runner-net", dns=["1.1.1.1"]),
        lambda: a.pod_exists("tb-r1"),
        lambda: a.pod_remove("tb-r1"),
        lambda: a.list_managed_pods(),
    ):
        with contextlib.suppress(PodmanError):
            await call()
    for argv in fake.calls:
        assert argv[0] == "/usr/bin/podman"
        assert argv[1] == "--cgroup-manager=cgroupfs"
        assert "seccomp=unconfined" not in argv


async def test_network_exists_tristate() -> None:
    a, fake = _adapter()
    fake.push(0)
    assert await a.network_exists("tb-runner-net") is True
    fake.push(1)
    assert await a.network_exists("tb-runner-net") is False
    fake.push(5, "", "boom")
    with pytest.raises(PodmanError):
        await a.network_exists("tb-runner-net")


async def test_m8_executor_has_no_broker_mount_injector_has_redeem_only() -> None:
    # Frozen M8 requirement: the executor container cannot connect to the Broker.
    # The redeem socket is bind-mounted into the INJECTOR container ONLY; the
    # executor run argv must never reference it.
    redeem = "/run/taskbwoy-broker/redeem.sock"
    a, fake = _adapter()
    await a.run_executor(
        pod_name="tb-r1", container_name="tb-r1-executor", image_ref="img@sha256:abc",
        limits=RunnerLimits("1.5", 2048, 512), sock_host_path="/h/exec.sock",
        sock_container_path="/run/taskbwoy/executor.sock", labels={})
    exec_argv = " ".join(fake.calls[-1])
    assert redeem not in exec_argv and "redeem" not in exec_argv  # no path to the Broker
    assert "control.sock" not in exec_argv

    a2, fake2 = _adapter()
    await a2.run_injector(
        pod_name="tb-r1", container_name="tb-r1-injector", image_ref="img@sha256:abc",
        limits=RunnerLimits("1.5", 2048, 512),
        runner_dir_host="/h/r", runner_dir_container="/run/taskbwoy",
        redeem_host_path=redeem, redeem_container_path=redeem, labels={},
        group_add=["994"])
    inj_argv = fake2.calls[-1]
    inj_joined = " ".join(inj_argv)
    # the injector — and only the injector — gets the redeem socket (read-write)
    assert f"type=bind,src={redeem},dst={redeem},ro=false" in inj_joined
    # OS-enforced redemption isolation: the injector is given the supplementary group
    # the Coordinator lacks, so only it can connect to the group-restricted socket.
    assert "--group-add" in inj_argv and inj_argv[inj_argv.index("--group-add") + 1] == "994"
    # the injector launches no sandboxed browser, so it gets NO seccomp relaxation
    assert "seccomp=unconfined" not in inj_argv
    assert "no-new-privileges" in inj_joined and "ALL" in inj_argv
