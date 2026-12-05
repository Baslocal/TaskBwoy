"""Narrow rootless-Podman adapter.

The only place that shells out to ``podman``. Every call is a fixed argv run via
``asyncio.create_subprocess_exec`` (never ``shell=True``, never a Docker socket,
never a Python Podman library) with a timeout and bounded captured output. It
knows nothing about tasks or the database — it manages pods/containers by name
and by the TaskBwoy ownership labels.

Existence/inspection distinguish "exists", "definitely absent", and "runtime
failure": a runtime failure raises ``PodmanError`` rather than being reported as
absence. The subprocess runner is injectable for unit tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

MANAGED_LABEL = "taskbwoy.managed=true"
_MAX_OUTPUT = 64 * 1024
_RC_ABSENT = 1          # `podman pod/container exists` → 1 means not found
_RC_NO_CONTAINER = 125  # `podman container inspect` → 125 means no such container

Runner = Callable[[list[str], float], Awaitable["ProcResult"]]


class PodmanError(Exception):
    """A Podman invocation failed, timed out, or returned unparseable output."""


@dataclass(frozen=True)
class ProcResult:
    returncode: int
    stdout: str
    stderr: str


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """Terminate and reap a child process deterministically, even if the calling
    coroutine is being cancelled again. A killed Podman CLI must never be left
    running in the background mutating external state after we stop waiting."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    while proc.returncode is None:
        with contextlib.suppress(asyncio.CancelledError):
            await proc.wait()


async def _default_run(argv: list[str], timeout: float) -> ProcResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except (FileNotFoundError, OSError) as exc:
        raise PodmanError(f"cannot execute podman: {exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        await _reap(proc)
        raise PodmanError(f"podman timed out after {timeout}s: {' '.join(argv[:3])}…") from None
    except asyncio.CancelledError:
        # Cancellation must not orphan the child: kill, reap, then propagate.
        await _reap(proc)
        raise
    return ProcResult(
        proc.returncode if proc.returncode is not None else -1,
        out[:_MAX_OUTPUT].decode("utf-8", "replace"),
        err[:_MAX_OUTPUT].decode("utf-8", "replace"),
    )


@dataclass(frozen=True)
class RunnerLimits:
    cpus: str
    memory_limit_mb: int
    pids_limit: int


class PodmanAdapter:
    def __init__(self, podman_path: str, run: Runner | None = None) -> None:
        self._podman = podman_path
        self._run = run or _default_run

    async def _call(self, args: list[str], timeout: float) -> ProcResult:
        # M3: TaskBwoy runs as a rootless `User=taskbwoy` system service with
        # Delegate=yes. Podman's default (systemd) cgroup manager cannot create
        # container scopes from a system-service cgroup, so it falls back to
        # cgroupfs WITHOUT a payload child cgroup and the requested CPU/memory/PID
        # limits are not enforced. Select cgroupfs explicitly, as a global option
        # on EVERY call, so runner objects are created, inspected, and removed
        # under one consistent manager (paired with `--cgroups=split` at run).
        return await self._run([self._podman, "--cgroup-manager=cgroupfs", *args], timeout)

    async def version(self, timeout: float = 10.0) -> str:
        res = await self._call(["version", "--format", "{{.Client.Version}}"], timeout)
        if res.returncode != 0:
            raise PodmanError(f"podman version failed: {res.stderr.strip()}")
        return res.stdout.strip()

    async def image_exists(self, image_ref: str, timeout: float = 10.0) -> bool:
        res = await self._call(["image", "exists", image_ref], timeout)
        if res.returncode in (0, _RC_ABSENT):
            return res.returncode == 0
        raise PodmanError(f"image exists check failed (rc={res.returncode}): {res.stderr.strip()}")

    async def network_exists(self, network: str, timeout: float = 10.0) -> bool:
        """True (exists) / False (definitely absent); PodmanError on runtime failure.
        Used for fail-closed admission: a networked runner must not spawn if its
        dedicated egress network is missing."""
        res = await self._call(["network", "exists", network], timeout)
        if res.returncode in (0, _RC_ABSENT):
            return res.returncode == 0
        raise PodmanError(
            f"network exists check failed (rc={res.returncode}): {res.stderr.strip()}")

    async def pod_create(
        self,
        pod_name: str,
        labels: dict[str, str],
        *,
        userns: str | None = None,
        network: str = "none",
        dns: list[str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        # M3 runners used network "none"; M4 browser runners attach to a dedicated
        # egress network (see docs/04 § Runner Egress Isolation) and use a public
        # DNS resolver so DNS does not depend on (and is not blocked with) the
        # host's private/LAN resolver.
        args = ["pod", "create", "--name", pod_name, "--network", network]
        for resolver in dns or []:
            args += ["--dns", resolver]
        if userns is not None:
            # User-namespace mapping is established at POD creation (the executor
            # container joins this pod's namespace).
            args += ["--userns", userns]
        for key, value in labels.items():
            args += ["--label", f"{key}={value}"]
        res = await self._call(args, timeout)
        if res.returncode != 0:
            raise PodmanError(f"pod create failed: {res.stderr.strip()}")

    async def run_executor(
        self,
        *,
        pod_name: str,
        container_name: str,
        image_ref: str,
        limits: RunnerLimits,
        sock_host_path: str,
        sock_container_path: str,
        labels: dict[str, str],
        env: dict[str, str] | None = None,
        shm_size_mb: int = 256,
        entrypoint_arg: str = "executor",
        timeout: float = 30.0,
    ) -> None:
        args = [
            "run", "--detach", "--pod", pod_name, "--name", container_name,
            # Split the delegated service cgroup so the executor payload lands in
            # its own child cgroup where the CPU/memory/PID limits below are
            # actually enforced (NOT --cgroup-parent). userns stays at the pod.
            "--cgroups=split",
            # M4: the default OCI seccomp profile gates the non-root Chromium
            # namespace sandbox's syscalls on CAP_SYS_ADMIN, which --cap-drop ALL
            # removes, so Chromium's own sandbox cannot initialize under it. This
            # relaxes ONLY Podman's outer syscall filter for the browser executor
            # container; Chromium still runs with its own namespace + seccomp-BPF
            # sandbox ENABLED (never --no-sandbox). It is applied nowhere else
            # (see docs/04 § Browser Executor Runtime). Approved, narrow exception.
            "--security-opt", "seccomp=unconfined",
            "--read-only",
            "--tmpfs", "/tmp:rw,size=256m",
            "--tmpfs", "/home/runner:rw,size=16m",
            # Bounded private /dev/shm for Chromium (never --ipc=host).
            "--shm-size", f"{shm_size_mb}m",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
            "--cpus", limits.cpus,
            "--memory", f"{limits.memory_limit_mb}m",
            "--pids-limit", str(limits.pids_limit),
            "--mount",
            f"type=bind,src={sock_host_path},dst={sock_container_path},ro=false",
        ]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        for key, value in labels.items():
            args += ["--label", f"{key}={value}"]
        args += [image_ref, entrypoint_arg]
        res = await self._call(args, timeout)
        if res.returncode != 0:
            raise PodmanError(f"run executor failed: {res.stderr.strip()}")

    async def run_injector(
        self,
        *,
        pod_name: str,
        container_name: str,
        image_ref: str,
        limits: RunnerLimits,
        runner_dir_host: str,
        runner_dir_container: str,
        redeem_host_path: str,
        redeem_container_path: str,
        labels: dict[str, str],
        group_add: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Run the per-runner credential injector as a SECOND container in the pod.

        It gets the runner dir (to create its injector.sock, which the Coordinator
        connects to) and — ONLY here — the Broker redemption socket (read-write). It
        shares the pod netns to reach the executor's pod-local Chromium CDP port. It
        does NOT get ``seccomp=unconfined`` (it launches no sandboxed browser) and it
        never receives the executor's socket or any credential value."""
        args = [
            "run", "--detach", "--pod", pod_name, "--name", container_name,
            "--cgroups=split",
            "--read-only",
            "--tmpfs", "/tmp:rw,size=64m",
            "--tmpfs", "/home/runner:rw,size=16m",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
            "--cpus", limits.cpus,
            "--memory", f"{limits.memory_limit_mb}m",
            "--pids-limit", str(limits.pids_limit),
            # The runner dir (injector creates its UDS here, visible to the Coordinator).
            "--mount", f"type=bind,src={runner_dir_host},dst={runner_dir_container},ro=false",
            # The Broker redemption socket — injector container ONLY, read-write.
            "--mount", f"type=bind,src={redeem_host_path},dst={redeem_container_path},ro=false",
        ]
        # OS-enforced redemption isolation: a supplementary group (mapped by the
        # rootless userns to the host subgid that owns the redeem socket) that the
        # Coordinator's identity does NOT have, so only this injector can connect.
        for gid in group_add or []:
            args += ["--group-add", gid]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        for key, value in labels.items():
            args += ["--label", f"{key}={value}"]
        args += [image_ref, "injector"]
        res = await self._call(args, timeout)
        if res.returncode != 0:
            raise PodmanError(f"run injector failed: {res.stderr.strip()}")

    async def pod_exists(self, pod_name: str, timeout: float = 10.0) -> bool:
        """True (exists) / False (definitely absent); PodmanError on runtime failure."""
        res = await self._call(["pod", "exists", pod_name], timeout)
        if res.returncode in (0, _RC_ABSENT):
            return res.returncode == 0
        raise PodmanError(f"pod exists check failed (rc={res.returncode}): {res.stderr.strip()}")

    async def inspect_pod(self, pod_name: str, timeout: float = 10.0) -> dict[str, Any] | None:
        """Parsed inspect dict if the pod exists; None if definitely absent;
        PodmanError on a runtime failure."""
        if not await self.pod_exists(pod_name, timeout):
            return None
        res = await self._call(["pod", "inspect", pod_name], timeout)
        if res.returncode != 0:
            raise PodmanError(f"pod inspect failed: {res.stderr.strip()}")
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise PodmanError(f"pod inspect returned invalid JSON: {exc}") from exc
        if isinstance(data, list):
            return data[0] if data else None
        return data if isinstance(data, dict) else None

    async def pod_labels(self, pod_name: str, timeout: float = 10.0) -> dict[str, str] | None:
        info = await self.inspect_pod(pod_name, timeout)
        if info is None:
            return None
        labels = info.get("Labels") or info.get("labels") or {}
        return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}

    async def pod_running(self, pod_name: str, timeout: float = 10.0) -> bool:
        info = await self.inspect_pod(pod_name, timeout)
        if info is None:
            return False
        state = str(info.get("State", info.get("Status", ""))).lower()
        return state in ("running", "degraded")

    async def container_exit(
        self, container_name: str, timeout: float = 10.0
    ) -> tuple[int, bool] | None:
        """(exit_code, oom_killed), or None if the container is absent;
        PodmanError on a runtime failure."""
        res = await self._call(
            ["container", "inspect", container_name,
             "--format", "{{.State.ExitCode}} {{.State.OOMKilled}}"],
            timeout,
        )
        if res.returncode == _RC_NO_CONTAINER:
            return None
        if res.returncode != 0:
            raise PodmanError(f"container inspect failed (rc={res.returncode})")
        parts = res.stdout.split()
        if len(parts) != 2:
            raise PodmanError(f"unexpected container inspect output: {res.stdout!r}")
        try:
            return int(parts[0]), parts[1].strip().lower() == "true"
        except ValueError as exc:
            raise PodmanError(f"unparseable exit code: {res.stdout!r}") from exc

    async def list_managed_pods(self, timeout: float = 10.0) -> list[dict[str, Any]]:
        res = await self._call(
            ["pod", "ps", "--filter", f"label={MANAGED_LABEL}", "--format", "json"], timeout
        )
        if res.returncode != 0:
            raise PodmanError(f"pod ps failed: {res.stderr.strip()}")
        text = res.stdout.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PodmanError(f"pod ps returned invalid JSON: {exc}") from exc
        return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []

    async def pod_remove(self, pod_name: str, timeout: float = 40.0) -> None:
        res = await self._call(["pod", "rm", "--force", "--ignore", pod_name], timeout)
        if res.returncode != 0:
            raise PodmanError(f"pod rm failed: {res.stderr.strip()}")
