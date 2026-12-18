"""Sandbox tier selection and execution orchestration.

The :class:`SandboxManager` is the only entry point the rest of the
codebase needs to know about. It probes for available backends at
construction time, picks the highest tier it can use, and exposes a
single :meth:`run` method that always returns a
:class:`SandboxResult` regardless of which tier ran the command.

An isolated command fails closed if its backend becomes unavailable. An
explicit compatibility switch permits scoped fallback for callers that have
already obtained informed consent for unisolated execution.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Sequence, TypedDict

from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.safety.scoped_io import ScopedIOError, open_scoped_directory
from ash.sandbox._base import (
    SANDBOX_TIER_BWRAP,
    SANDBOX_TIER_DOCKER,
    SANDBOX_TIER_SCOPED,
    SandboxBackend,
    SandboxBackendUnavailable,
    SandboxTier,
)
from ash.sandbox.bwrap import BubblewrapSandbox, probe_bwrap
from ash.sandbox.docker import (
    COWORKER_IMAGE,
    COWORKER_WORKER_COMMAND,
    DEFAULT_IMAGE,
    DockerSandbox,
    docker_cli_environment,
    docker_proxy_configuration_present,
    probe_docker,
)
from ash.sandbox.process_utils import (
    ProcessOutputLimitExceeded,
    ProcessStreamCallback,
    ProcessTreePlan,
    ProcessTreeUnavailable,
    communicate_process,
    prepare_process_tree,
    prepare_scoped_process_launch,
    settle_process_tree_after_cancellation,
    spawn_process_tree,
    terminate_process_tree_after_timeout,
)
from ash.safety.environment import resolve_host_executable


# Re-export the tier constants for backwards compatibility with code
# that imports them from sandbox.manager.
__all__ = [
    "SANDBOX_TIER_BWRAP",
    "SANDBOX_TIER_DOCKER",
    "SANDBOX_TIER_SANDBOX_EXEC",
    "SANDBOX_TIER_SCOPED",
    "SandboxBackendUnavailable",
    "SandboxManager",
    "SandboxInvocation",
    "SandboxResult",
    "SandboxTier",
    "has_bwrap",
    "has_docker",
    "has_sandbox_exec",
    "auto_approve_safety_error",
]


# macOS-only tier constant (semantically distinct from bwrap).
SANDBOX_TIER_SANDBOX_EXEC: int = SANDBOX_TIER_BWRAP

# A tier identifies the command-wrapper shape; this capability identifies the
# backends whose current semantics also prevent arbitrary host file reads.
_FULL_ISOLATION_BACKENDS = frozenset({"bubblewrap", "docker"})
_ASH_PLUGIN_VOLUME = re.compile(r"^ash-plugin-[0-9a-f]{24}$")


async def _settle_unexpected_process_failure(
    process: asyncio.subprocess.Process,
    *,
    plan: ProcessTreePlan,
    primary_error: Exception,
    label: str,
) -> None:
    cleanup_error, cleanup_cancelled = await settle_process_tree_after_cancellation(
        process,
        plan=plan,
    )
    if cleanup_error is not None:
        primary_error.add_note(f"Process-tree cleanup failed: {cleanup_error}")
    if cleanup_cancelled:
        cancellation = asyncio.CancelledError()
        cancellation.add_note(
            f"{label} failed before process-tree cleanup was cancelled"
        )
        if cleanup_error is not None:
            cancellation.add_note("Process-tree cleanup also failed")
        raise cancellation from primary_error


@dataclass(frozen=True)
class SandboxResult:
    """Outcome of a sandboxed subprocess run."""

    exit_code: int
    stdout: str
    stderr: str
    tier: SandboxTier
    backend_name: str
    fallback_used: bool = False
    duration_seconds: float = 0.0
    output_truncated: bool = False
    timed_out: bool = False
    outcome_unknown: bool = False


@dataclass(frozen=True)
class SandboxInvocation:
    """A prepared subprocess invocation with its effective isolation metadata."""

    argv: tuple[str, ...]
    cwd: Path | None
    tier: SandboxTier
    backend_name: str
    fallback_used: bool = False
    pass_fds: tuple[int, ...] = ()


class SandboxStatus(TypedDict):
    requested_backend: str
    backend: str
    tier: SandboxTier
    isolated: bool
    filesystem: str
    network: str
    aggregate_resource_limits: bool
    fail_closed: bool
    available: dict[str, bool]
    detail: str
    remediation: str


# --- probe helpers ---------------------------------------------------------


def has_bwrap(workspace_root: Path | None = None) -> bool:
    """Whether ``bwrap`` is on PATH and the host is Linux."""

    return (
        sys.platform.startswith("linux")
        and probe_bwrap(workspace_root=workspace_root) is not None
    )


def has_sandbox_exec(workspace_root: Path | None = None) -> bool:
    """Whether ``sandbox-exec`` is available (macOS only)."""

    if sys.platform != "darwin":
        return False
    return (
        resolve_host_executable(
            "sandbox-exec", workspace_root=workspace_root
        )
        is not None
    )


def has_docker(
    image: str = DEFAULT_IMAGE, *, workspace_root: Path | None = None
) -> bool:
    """Whether Docker's daemon and selected local image are ready."""

    return probe_docker(image=image, workspace_root=workspace_root) is not None


def auto_approve_safety_error(
    manager: "SandboxManager",
    *,
    allow_unsafe: bool,
) -> str | None:
    """Explain why full-auto execution is unsafe, or return ``None``."""

    if allow_unsafe:
        return None
    if manager.require_resource_containment and not manager.has_aggregate_resource_limits():
        return (
            "auto_approve requires aggregate CPU and memory containment; use the "
            "Docker sandbox with non-zero memory/CPU limits, use interactive/auto_edit "
            "mode, or explicitly set ASH_ALLOW_UNSAFE_AUTO_APPROVE=true."
        )
    if manager.is_fully_isolated() and manager.has_aggregate_resource_limits():
        return None
    if manager.is_fully_isolated():
        return (
            "auto_approve requires aggregate CPU and memory containment in addition "
            f"to OS isolation; the active backend is {manager.backend_name}, which "
            "does not enforce both limits. Use the Docker sandbox with non-zero "
            "memory/CPU limits, use interactive/auto_edit mode, or explicitly set "
            "ASH_ALLOW_UNSAFE_AUTO_APPROVE=true."
        )
    return (
        "auto_approve requires an available OS sandbox; "
        f"the active backend is {manager.backend_name}, which does not isolate "
        "filesystem or network access. Use interactive/auto_edit mode, install "
        "a supported sandbox, or explicitly set ASH_ALLOW_UNSAFE_AUTO_APPROVE=true."
    )


# --- the manager -----------------------------------------------------------


@dataclass
class SandboxManager:
    """
    Pick the best available sandbox and execute subprocesses through it.

    Parameters
    ----------
    workspace_root
        Project root the manager will read/write. Required for tier
        2/3; optional for tier 1 (the path-scoped subprocess respects
        the caller's ``cwd``).
    preferred_tier
        The strongest tier the caller is willing to use. Native isolation is
        preferred for host-tool compatibility, with a verified container as
        the portable fallback. Defaults to the maximum (3).
    network
        Whether sandboxed processes may access the network. Defaults
        to ``False`` per the V4 spec.
    timeout_seconds
        Hard timeout for sandboxed subprocesses.
    extra_read_only_paths
        Additional read-only paths to expose to tier-2/3 backends
        (e.g. system libraries).
    workspace_read_only
        Mount the workspace read-only in isolated backends. Direct execution
        cannot enforce this and therefore still requires explicit consent.
    require_read_isolation
        Skip backends that can prevent writes but still expose arbitrary host
        files for reading. Executable extensions enable this requirement.
    """

    workspace_root: Path | None = None
    expected_workspace_identity: tuple[int, int] | None = None
    preferred_tier: SandboxTier = SANDBOX_TIER_DOCKER
    network: bool = False
    timeout_seconds: int = 300
    extra_read_only_paths: tuple[Path, ...] = field(default_factory=tuple)
    workspace_read_only: bool = False
    require_read_isolation: bool = False
    allow_scoped_fallback: bool = False
    backend_preference: str = "auto"
    docker_image: str = DEFAULT_IMAGE
    docker_memory_mb: int = 4096
    docker_cpus: float = 2.0
    require_resource_containment: bool = False
    _selected_backend: str = field(init=False, repr=False, default="scoped")
    _selection_error: str | None = field(init=False, repr=False, default=None)
    _workspace_identity: tuple[int, int] | None = field(
        init=False, repr=False, default=None
    )
    _read_only_identities: tuple[tuple[Path, tuple[int, int]], ...] = field(
        init=False, repr=False, default=()
    )

    def __post_init__(self) -> None:
        if self.preferred_tier not in {
            SANDBOX_TIER_SCOPED,
            SANDBOX_TIER_BWRAP,
            SANDBOX_TIER_DOCKER,
        }:
            raise ValueError("preferred_tier must be 1, 2, or 3")
        self.backend_preference = self.backend_preference.strip().casefold()
        if self.backend_preference not in {"auto", "native", "docker", "direct"}:
            raise ValueError(
                "backend_preference must be auto, native, docker, or direct"
            )
        if not self.docker_image.strip():
            raise ValueError("docker_image must not be empty")
        if (
            self.docker_memory_mb < 0
            or 0 < self.docker_memory_mb < 6
            or self.docker_memory_mb > 1_048_576
        ):
            raise ValueError("docker_memory_mb must be 0 or at least 6 MiB")
        if not 0 <= self.docker_cpus <= 1024:
            raise ValueError("docker_cpus must be between 0 and 1024")
        if self.workspace_root is not None:
            self.workspace_root = Path(self.workspace_root).expanduser().resolve()
            try:
                metadata = self.workspace_root.stat()
            except OSError as exc:
                if self.expected_workspace_identity is not None:
                    raise SandboxBackendUnavailable(
                        "sandbox workspace identity changed"
                    ) from exc
            else:
                observed_identity = (metadata.st_dev, metadata.st_ino)
                if (
                    self.expected_workspace_identity is not None
                    and observed_identity != self.expected_workspace_identity
                ):
                    raise SandboxBackendUnavailable(
                        "sandbox workspace identity changed"
                    )
                self._workspace_identity = (
                    self.expected_workspace_identity
                    if self.expected_workspace_identity is not None
                    else observed_identity
                )
        elif self.expected_workspace_identity is not None:
            raise ValueError(
                "expected_workspace_identity requires a sandbox workspace_root"
            )
        read_only_identities: list[tuple[Path, tuple[int, int]]] = []
        for raw_path in self.extra_read_only_paths:
            resolved = Path(raw_path).expanduser().resolve()
            try:
                metadata = resolved.stat()
            except OSError:
                continue
            read_only_identities.append(
                (resolved, (metadata.st_dev, metadata.st_ino))
            )
        self._read_only_identities = tuple(read_only_identities)
        self._available: dict[str, bool] = {"scoped": True}
        self._tier: SandboxTier = self._detect_tier()

    # --- public API ------------------------------------------------------

    @property
    def tier(self) -> SandboxTier:
        """The active tier (1, 2, or 3)."""

        return self._tier

    @property
    def backend_name(self) -> str:
        """Human-readable name of the active backend."""

        return self._selected_backend

    def require_backend_selection(self) -> None:
        """Enforce a required backend selection without probing or launching."""
        if self._selection_error is not None and not self.allow_scoped_fallback:
            raise SandboxBackendUnavailable(self._selection_error)

    def capabilities(self) -> dict[str, bool]:
        """Return the availability map for every backend."""

        return {
            "scoped": True,
            "bwrap": self._backend_available("bwrap"),
            "sandbox_exec": self._backend_available("sandbox_exec"),
            "docker": self._backend_available("docker"),
        }

    def status(self) -> SandboxStatus:
        """Return stable, user-facing enforcement and backend diagnostics."""

        isolated = self.is_fully_isolated()
        aggregate_resource_limits = self.has_aggregate_resource_limits()
        explicit_unavailable = self._selection_error is not None
        if explicit_unavailable and not self.allow_scoped_fallback:
            filesystem = "unavailable"
            network = "unavailable"
            detail = (
                f"{self._selection_error} Commands are refused until the requested "
                "sandbox becomes available."
            )
        elif explicit_unavailable:
            filesystem = "host"
            network = "host"
            detail = (
                f"{self._selection_error} Explicit scoped fallback is enabled, so "
                "commands may run as the current user without OS isolation."
            )
        elif isolated:
            filesystem = (
                "workspace-read" if self.workspace_read_only else "workspace-write"
            )
            network = "enabled" if self.network else "blocked"
            if self.backend_name == "docker":
                memory = (
                    f"{self.docker_memory_mb} MiB"
                    if self.docker_memory_mb > 0
                    else "unlimited"
                )
                cpus = (
                    f"{self.docker_cpus:g}"
                    if self.docker_cpus > 0
                    else "unlimited"
                )
                detail = (
                    "Commands run inside Docker with host access restricted to the "
                    "workspace bind and temporary storage; network access is "
                    f"{network}. Docker resource policy is memory={memory}, "
                    f"cpus={cpus}, and pids=256. The ordinary mutable workspace bind is resolved by "
                    "the Docker daemon from its host pathname, so this mode assumes "
                    "the local OS account and daemon host are not concurrently "
                    "replacing that path."
                )
            else:
                detail = (
                    "Commands are isolated to the workspace and temporary storage; "
                    f"network access is {network}. This native backend does not "
                    "enforce aggregate CPU or memory limits."
                )
        elif self.backend_name == "sandbox-exec":
            filesystem = (
                "host-read;workspace-read"
                if self.workspace_read_only
                else "host-read;workspace-write"
            )
            network = "enabled" if self.network else "blocked"
            detail = (
                "macOS sandbox-exec contains workspace writes and network access, "
                "but Ash does not restrict host file reads; macOS may still deny "
                "particular paths independently. Full isolation and "
                "aggregate CPU/memory containment are unavailable, so safe "
                "auto-approval is disabled."
            )
        else:
            filesystem = "host"
            network = "host"
            detail = (
                "Commands run as the current user without OS filesystem or network "
                "isolation and require permission-policy control."
            )
        return {
            "requested_backend": self.backend_preference,
            "backend": (
                "unavailable"
                if explicit_unavailable and not self.allow_scoped_fallback
                else self.backend_name
            ),
            "tier": self.tier,
            "isolated": isolated,
            "filesystem": filesystem,
            "network": network,
            "aggregate_resource_limits": aggregate_resource_limits,
            "fail_closed": not self.allow_scoped_fallback,
            "available": self.capabilities(),
            "detail": detail,
            "remediation": (
                ""
                if (
                    (isolated and not self.require_resource_containment)
                    or aggregate_resource_limits
                    or self.backend_preference == "direct"
                )
                else (
                    (
                        "Set sandbox_docker_memory_mb and sandbox_docker_cpus to "
                        "non-zero values for safe auto-approval."
                        if self.backend_name == "docker"
                        else (
                            "Use Docker with non-zero CPU and memory limits for safe "
                            "auto-approval and full filesystem isolation; macOS "
                            "sandbox-exec remains available for approval-gated "
                            "partial containment."
                            if self.backend_name == "sandbox-exec"
                            else _sandbox_remediation(
                                preference=self.backend_preference,
                                docker_image=self.docker_image,
                            )
                        )
                    )
                )
            ),
        }

    def is_fully_isolated(self) -> bool:
        """Whether the active backend prevents arbitrary host file reads."""

        return self._selected_backend in _FULL_ISOLATION_BACKENDS

    def has_aggregate_resource_limits(self) -> bool:
        """Whether the active backend enforces aggregate CPU and memory limits."""

        return (
            self._selected_backend == "docker"
            and self.docker_memory_mb > 0
            and self.docker_cpus > 0
        )

    def require_aggregate_resource_containment(self) -> None:
        """Upgrade this shared manager to a bounded backend or leave it unchanged."""

        if self.has_aggregate_resource_limits():
            self.require_resource_containment = True
            return

        previous = (
            self.require_resource_containment,
            self._selected_backend,
            self._selection_error,
            self._tier,
            dict(self._available),
        )
        self.require_resource_containment = True
        self._selected_backend = "scoped"
        self._selection_error = None
        self._available = {"scoped": True}
        self._tier = self._detect_tier()
        if self.has_aggregate_resource_limits():
            return

        error = self._selection_error or (
            "aggregate CPU/memory containment is unavailable"
        )
        (
            self.require_resource_containment,
            self._selected_backend,
            self._selection_error,
            self._tier,
            available,
        ) = previous
        self._available = available
        raise SandboxBackendUnavailable(error)

    async def run_supervised_process(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        timeout: int,
    ) -> SandboxResult:
        """Run a one-shot child inside the strict Docker process boundary.

        This entry point requires Docker with no external IP networking
        (isolated loopback remains), aggregate resource limits, a read-only
        workspace with nested mounts excluded, no proxy injection, and
        fail-closed backend selection. Cleanup verifies an invocation-specific
        label before removing by container ID on the pinned local endpoint.
        Workspace contents remain visible, and accessible Unix sockets can be
        connected to. It does not authorize an Ash runtime or its capabilities.
        """

        return await self._run_supervised_process(
            command,
            cwd=cwd,
            timeout=timeout,
            state_directory=None,
            max_output_bytes=100_000,
        )

    async def _run_supervised_coworker_worker(
        self,
        *,
        cwd: Path,
        timeout: int,
        state_directory: Path,
    ) -> SandboxResult:
        """Run only the installed offline turn worker with its session database."""

        if self.docker_image != COWORKER_IMAGE:
            raise SandboxBackendUnavailable(
                "coworker turns require the fixed Ash worker image"
            )
        return await self._run_supervised_process(
            COWORKER_WORKER_COMMAND,
            cwd=cwd,
            timeout=timeout,
            state_directory=state_directory,
            max_output_bytes=8_192,
        )

    async def _run_supervised_process(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        timeout: int,
        state_directory: Path | None,
        max_output_bytes: int,
    ) -> SandboxResult:
        """Shared fail-closed lifecycle for supervised Docker processes."""

        if not command:
            raise ValueError("command must be a non-empty sequence")
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be greater than zero")
        if (
            self.backend_name != "docker"
            or not self.has_aggregate_resource_limits()
            or self.network
            or not self.workspace_read_only
            or self.allow_scoped_fallback
            or self.workspace_root is None
        ):
            raise SandboxBackendUnavailable(
                "supervised processes require Docker with non-zero CPU and memory "
                "limits, network disabled, a read-only workspace, and scoped "
                "fallback disabled"
            )
        docker_environment = await self._capture_supervised_docker_environment()
        if docker_proxy_configuration_present(docker_environment):
            raise SandboxBackendUnavailable(
                "supervised processes require Docker proxy injection to be absent"
            )
        supervised_token = secrets.token_hex(16)
        container_name = f"ash-supervised-{supervised_token}"
        try:
            result = await self._run(
                command,
                cwd=cwd,
                timeout=timeout,
                stdin=asyncio.subprocess.DEVNULL,
                env=docker_environment,
                _docker_container_name=container_name,
                _docker_supervised_token=supervised_token,
                _docker_supervised_state_directory=state_directory,
                _max_output_bytes=max_output_bytes,
            )
        except BaseException as primary_error:
            cleanup_task = asyncio.create_task(
                self._remove_supervised_container(
                    container_name, supervised_token, docker_environment
                )
            )
            cleanup_error, cleanup_cancelled = await _settle_cleanup_task(cleanup_task)
            if cleanup_error is not None:
                primary_error.add_note(
                    f"Supervised Docker container cleanup failed: {cleanup_error}"
                )
            if cleanup_cancelled:
                primary_error.add_note(
                    "Supervised Docker container cleanup completed after cancellation"
                )
                if not isinstance(primary_error, asyncio.CancelledError):
                    raise asyncio.CancelledError() from primary_error
            raise
        if (
            result.exit_code != 0
            or result.timed_out
            or result.outcome_unknown
            or result.output_truncated
        ):
            cleanup_task = asyncio.create_task(
                self._remove_supervised_container(
                    container_name, supervised_token, docker_environment
                )
            )
            cleanup_error, cleanup_cancelled = await _settle_cleanup_task(cleanup_task)
            if cleanup_error is not None:
                if cleanup_cancelled:
                    cancellation = asyncio.CancelledError()
                    cancellation.add_note(
                        f"Supervised Docker container cleanup failed: {cleanup_error}"
                    )
                    raise cancellation from cleanup_error
                raise SandboxBackendUnavailable(
                    "supervised Docker process ended ambiguously and its container "
                    "could not be confirmed stopped"
                ) from cleanup_error
            if cleanup_cancelled:
                raise asyncio.CancelledError()
        return result

    async def _capture_supervised_docker_environment(self) -> dict[str, str]:
        docker_environment = docker_cli_environment()
        if docker_environment.get("DOCKER_HOST") or docker_environment.get(
            "DOCKER_CONTEXT"
        ):
            raise SandboxBackendUnavailable(
                "supervised processes require the configured local Docker context "
                "without DOCKER_HOST or DOCKER_CONTEXT overrides"
            )
        docker_path = resolve_host_executable(
            "docker", workspace_root=self.workspace_root
        )
        if docker_path is None:
            raise SandboxBackendUnavailable("Docker executable is unavailable")
        context = await _run_docker_control(
            [docker_path, "context", "show"],
            timeout_seconds=5,
            env=docker_environment,
        )
        context_name = context.decode("utf-8", errors="replace").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", context_name):
            raise SandboxBackendUnavailable("Docker returned an invalid context name")
        endpoint = await _run_docker_control(
            [
                docker_path,
                "context",
                "inspect",
                "--format",
                "{{.Endpoints.docker.Host}}",
                context_name,
            ],
            timeout_seconds=5,
            env=docker_environment,
        )
        endpoint_name = endpoint.decode("utf-8", errors="replace").strip()
        endpoint_pattern = (
            r"npipe:////(?:\.|localhost)/pipe/[A-Za-z0-9_.-]+"
            if os.name == "nt"
            else r"unix:///[^\s\x00]+"
        )
        if re.fullmatch(endpoint_pattern, endpoint_name) is None:
            raise SandboxBackendUnavailable(
                "supervised processes require a local Docker socket endpoint"
            )
        docker_environment["DOCKER_HOST"] = endpoint_name
        docker_environment.pop("DOCKER_CONTEXT", None)
        docker_environment.pop("SSH_AUTH_SOCK", None)
        return docker_environment

    async def _remove_supervised_container(
        self,
        container_name: str,
        supervised_token: str,
        docker_environment: dict[str, str],
    ) -> None:
        docker_path = resolve_host_executable(
            "docker", workspace_root=self.workspace_root
        )
        if docker_path is None:
            raise SandboxBackendUnavailable(
                "Docker executable is unavailable for supervised process cleanup"
            )
        try:
            inspection = await _run_docker_control(
                [
                    docker_path,
                    "inspect",
                    "--format",
                    '{{.Id}} {{index .Config.Labels "ash.supervised.token"}}',
                    container_name,
                ],
                timeout_seconds=15,
                env=docker_environment,
            )
        except SandboxBackendUnavailable as exc:
            if any(
                marker in str(exc)
                for marker in (
                    f"No such object: {container_name}",
                    f"No such container: {container_name}",
                )
            ):
                return
            raise
        fields = inspection.decode("utf-8", errors="replace").strip().split()
        if (
            len(fields) != 2
            or not re.fullmatch(r"[0-9a-f]{12,64}", fields[0])
            or fields[1] != supervised_token
        ):
            raise SandboxBackendUnavailable(
                "refusing to remove a Docker container without the matching "
                "supervisor token"
            )
        try:
            await _run_docker_control(
                [docker_path, "rm", "--force", fields[0]],
                timeout_seconds=15,
                env=docker_environment,
            )
        except SandboxBackendUnavailable as exc:
            if f"No such container: {fields[0]}" in str(exc):
                return
            raise

    async def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: int | None = None,
        stdin: int | BinaryIO | None = None,
        env: dict[str, str] | None = None,
        passthrough_env_names: Sequence[str] = (),
        stream_callback: ProcessStreamCallback | None = None,
        expected_cwd_identity: tuple[int, int] | None = None,
        max_drain_bytes: int | None = None,
    ) -> SandboxResult:
        """
        Run ``command`` (argv list) under the active sandbox.

        Isolated backends fail closed when they become unavailable. Callers
        may explicitly opt into scoped fallback for compatibility; the result
        then reports the actual tier and ``fallback_used=True``.
        """

        return await self._run(
            command,
            cwd=cwd,
            timeout=timeout,
            stdin=stdin,
            env=env,
            passthrough_env_names=passthrough_env_names,
            stream_callback=stream_callback,
            expected_cwd_identity=expected_cwd_identity,
            _max_drain_bytes=max_drain_bytes,
            _docker_container_name=None,
            _docker_supervised_token=None,
        )

    async def _run(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: int | None = None,
        stdin: int | BinaryIO | None = None,
        env: dict[str, str] | None = None,
        passthrough_env_names: Sequence[str] = (),
        stream_callback: ProcessStreamCallback | None = None,
        expected_cwd_identity: tuple[int, int] | None = None,
        _docker_container_name: str | None,
        _docker_supervised_token: str | None,
        _docker_supervised_state_directory: Path | None = None,
        _max_output_bytes: int = 100_000,
        _max_drain_bytes: int | None = None,
    ) -> SandboxResult:
        if not command:
            raise ValueError("command must be a non-empty sequence")

        deadline = timeout if timeout is not None else self.timeout_seconds
        if cwd is not None:
            if expected_cwd_identity is None:
                try:
                    metadata = os.stat(cwd)
                except OSError:
                    pass
                else:
                    expected_cwd_identity = (metadata.st_dev, metadata.st_ino)
            if self.workspace_root is not None:
                lexical_cwd = Path(os.path.abspath(Path(cwd).expanduser()))
                if (
                    lexical_cwd == self.workspace_root
                    and self._workspace_identity is not None
                ):
                    expected_cwd_identity = self._workspace_identity
        with self._prepare_launch(
            command,
            cwd=cwd,
            passthrough_env_names=passthrough_env_names,
            pty=False,
            docker_container_name=_docker_container_name,
            docker_supervised_token=_docker_supervised_token,
            docker_supervised_state_directory=_docker_supervised_state_directory,
        ) as invocation:
            if invocation.tier == SANDBOX_TIER_SCOPED:
                return await _run_scoped(
                    _ScopedBackend(),
                    invocation.argv,
                    invocation.cwd,
                    deadline,
                    workspace_root=self.workspace_root,
                    fallback=invocation.fallback_used,
                    env=env,
                    stdin=stdin,
                    stream_callback=stream_callback,
                    expected_cwd_identity=expected_cwd_identity,
                    expected_workspace_identity=self._workspace_identity,
                    max_output_bytes=_max_output_bytes,
                    max_drain_bytes=_max_drain_bytes,
                )

            return await _run_subprocess(
                list(invocation.argv),
                cwd=invocation.cwd,
                deadline=deadline,
                tier=invocation.tier,
                backend_name=invocation.backend_name,
                workspace_root=self.workspace_root,
                env=env,
                stdin=stdin,
                stream_callback=stream_callback,
                pass_fds=invocation.pass_fds,
                expected_cwd_identity=expected_cwd_identity,
                expected_workspace_identity=(
                    None
                    if invocation.backend_name == "bubblewrap"
                    else self._workspace_identity
                ),
                max_output_bytes=_max_output_bytes,
                max_drain_bytes=_max_drain_bytes,
            )

    @contextmanager
    def prepare_launch(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        passthrough_env_names: Sequence[str] = (),
        pty: bool = False,
    ) -> Iterator[SandboxInvocation]:
        """Prepare one spawn while holding any backend security anchors open."""

        with self._prepare_launch(
            command,
            cwd=cwd,
            passthrough_env_names=passthrough_env_names,
            pty=pty,
            docker_container_name=None,
            docker_supervised_token=None,
            docker_supervised_state_directory=None,
        ) as invocation:
            yield invocation

    @contextmanager
    def _prepare_launch(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None,
        passthrough_env_names: Sequence[str],
        pty: bool = False,
        docker_container_name: str | None,
        docker_supervised_token: str | None,
        docker_supervised_state_directory: Path | None = None,
    ) -> Iterator[SandboxInvocation]:

        if (
            docker_supervised_state_directory is not None
            and docker_supervised_token is None
        ):
            raise SandboxBackendUnavailable(
                "writable coworker state requires a supervised Docker launch"
            )

        if self._selected_backend != "bubblewrap" or self.workspace_root is None:
            if docker_supervised_token is None:
                yield self.prepare(
                    command,
                    cwd=cwd,
                    passthrough_env_names=passthrough_env_names,
                    pty=pty,
                )
            else:
                yield self._prepare(
                    command,
                    cwd=cwd,
                    passthrough_env_names=passthrough_env_names,
                    workspace_fd=None,
                    read_only_fds=None,
                    docker_workspace_volume=None,
                    pty=pty,
                    docker_container_name=docker_container_name,
                    docker_supervised_token=docker_supervised_token,
                    docker_supervised_state_directory=(
                        docker_supervised_state_directory
                    ),
                )
            return

        resolved_cwd = Path(cwd).expanduser().resolve() if cwd is not None else None
        try:
            with ExitStack() as stack:
                _, workspace_fd = stack.enter_context(
                    open_scoped_directory(
                        self.workspace_root,
                        SafetyGuard(
                            self.workspace_root,
                            expected_project_root_identity=self._workspace_identity,
                        ),
                    )
                )
                opened = os.fstat(workspace_fd)
                if self._workspace_identity is not None and (
                    opened.st_dev,
                    opened.st_ino,
                ) != self._workspace_identity:
                    raise SandboxBackendUnavailable(
                        "sandbox workspace identity changed"
                    )
                read_only_fds: list[tuple[int, Path]] = []
                for path, expected_identity in self._read_only_identities:
                    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                    flags |= getattr(os, "O_NOFOLLOW", 0)
                    descriptor = os.open(path, flags)
                    stack.callback(os.close, descriptor)
                    metadata = os.fstat(descriptor)
                    if (metadata.st_dev, metadata.st_ino) != expected_identity:
                        raise SandboxBackendUnavailable(
                            f"sandbox read-only path identity changed: {path}"
                        )
                    read_only_fds.append((descriptor, path))
                invocation = self._prepare(
                    command,
                    cwd=resolved_cwd,
                    passthrough_env_names=passthrough_env_names,
                    workspace_fd=workspace_fd,
                    read_only_fds=tuple(read_only_fds),
                    docker_workspace_volume=None,
                    pty=pty,
                    docker_container_name=docker_container_name,
                    docker_supervised_token=docker_supervised_token,
                    docker_supervised_state_directory=(
                        docker_supervised_state_directory
                    ),
                )
                if invocation.backend_name != "bubblewrap":
                    yield invocation
                    return
                yield SandboxInvocation(
                    invocation.argv,
                    None,
                    invocation.tier,
                    invocation.backend_name,
                    invocation.fallback_used,
                    tuple(
                        dict.fromkeys(
                            (workspace_fd, *(fd for fd, _ in read_only_fds))
                        )
                    ),
                )
        except SandboxBackendUnavailable:
            raise
        except (OSError, SafetyViolation, ScopedIOError) as exc:
            raise SandboxBackendUnavailable(
                f"sandbox workspace could not be pinned: {exc}"
            ) from exc

    def prepare(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        passthrough_env_names: Sequence[str] = (),
        pty: bool = False,
    ) -> SandboxInvocation:
        """Prepare argv without retaining launch-time security anchors.

        Callers that will spawn the returned invocation must use
        :meth:`prepare_launch` so descriptor-backed isolation remains live
        through process creation.
        """

        return self._prepare(
            command,
            cwd=cwd,
            passthrough_env_names=passthrough_env_names,
            workspace_fd=None,
            read_only_fds=None,
            docker_workspace_volume=None,
            pty=pty,
            docker_container_name=None,
            docker_supervised_token=None,
        )

    @contextmanager
    def prepare_docker_volume_launch(
        self,
        command: Sequence[str],
        *,
        workspace_volume: str,
        passthrough_env_names: Sequence[str] = (),
        pty: bool = False,
    ) -> Iterator[SandboxInvocation]:
        """Prepare a Docker launch backed only by a daemon-managed volume."""

        if self._selected_backend != "docker":
            raise SandboxBackendUnavailable("Docker is not the active sandbox backend")
        invocation = self._prepare(
            command,
            cwd=None,
            passthrough_env_names=passthrough_env_names,
            workspace_fd=None,
            read_only_fds=None,
            docker_workspace_volume=workspace_volume,
            pty=pty,
        )
        if invocation.backend_name != "docker":
            raise SandboxBackendUnavailable(
                "Docker staged workspace cannot use scoped fallback"
            )
        yield invocation

    async def stage_docker_workspace(self, archive: BinaryIO) -> str:
        """Create a daemon-managed workspace volume from an immutable tar stream."""

        if self._selected_backend != "docker":
            raise SandboxBackendUnavailable("Docker is not the active sandbox backend")
        backend = self._build_backend(self._tier)
        if not isinstance(backend, DockerSandbox) or backend.docker_path is None:
            raise SandboxBackendUnavailable("Docker backend is unavailable")
        volume_name = f"ash-plugin-{secrets.token_hex(12)}"
        volume_may_exist = False

        def mark_volume_create_started() -> None:
            nonlocal volume_may_exist
            volume_may_exist = True

        try:
            await _run_docker_control(
                [backend.docker_path, "volume", "create", volume_name],
                on_spawn=mark_volume_create_started,
            )
            volume_may_exist = True
            stager = DockerSandbox(
                image=self.docker_image,
                workspace_root=self.workspace_root,
                network=False,
                workspace_read_only=False,
                memory_limit=(
                    f"{self.docker_memory_mb}m"
                    if self.docker_memory_mb > 0
                    else None
                ),
                cpus=self.docker_cpus if self.docker_cpus > 0 else None,
                docker_path=backend.docker_path,
                run_as_host_user=False,
            )
            stage_argv = stager.wrap(
                ["/bin/tar", "-xf", "-", "-C", "/"],
                workspace_volume=volume_name,
            )
            archive.seek(0)
            await _run_docker_control(stage_argv, stdin=archive, timeout_seconds=300)
            return volume_name
        except BaseException as primary:
            if volume_may_exist:
                cleanup_task = asyncio.create_task(
                    self.remove_docker_workspace(volume_name)
                )
                cleanup_error, cleanup_cancelled = await _settle_cleanup_task(
                    cleanup_task
                )
                if cleanup_error is not None:
                    primary.add_note(
                        f"Docker workspace cleanup failed: {cleanup_error}"
                    )
                if cleanup_cancelled:
                    primary.add_note("Docker workspace cleanup was cancelled")
            raise

    async def remove_docker_workspace(self, volume_name: str) -> None:
        """Remove one staged Docker workspace volume created by Ash."""

        if not _ASH_PLUGIN_VOLUME.fullmatch(volume_name):
            raise SandboxBackendUnavailable("refusing to remove foreign Docker volume")
        docker = resolve_host_executable("docker", workspace_root=self.workspace_root)
        if docker is None:
            raise SandboxBackendUnavailable("Docker executable is unavailable")
        await _run_docker_control(
            [docker, "volume", "rm", "--force", volume_name],
            timeout_seconds=60,
        )

    def _prepare(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None,
        passthrough_env_names: Sequence[str],
        workspace_fd: int | None,
        read_only_fds: tuple[tuple[int, Path], ...] | None,
        docker_workspace_volume: str | None,
        pty: bool,
        docker_container_name: str | None = None,
        docker_supervised_token: str | None = None,
        docker_supervised_state_directory: Path | None = None,
    ) -> SandboxInvocation:
        """Prepare argv, optionally binding Bubblewrap to a held workspace FD."""

        if not command:
            raise ValueError("command must be a non-empty sequence")
        if pty and (
            self.backend_preference == "docker"
            or self._selected_backend == "docker"
            or self.require_resource_containment
        ):
            raise SandboxBackendUnavailable(
                "PTY execution is unavailable with the Docker sandbox because "
                "Ash cannot guarantee container cleanup after terminal detach"
            )
        self.require_backend_selection()
        if self._selection_error is not None:
            return SandboxInvocation(
                tuple(command),
                cwd,
                SANDBOX_TIER_SCOPED,
                "scoped",
                fallback_used=True,
            )
        try:
            backend = self._build_backend(self._tier)
        except SandboxBackendUnavailable:
            if not self.allow_scoped_fallback:
                raise
            return SandboxInvocation(
                tuple(command),
                cwd,
                SANDBOX_TIER_SCOPED,
                "scoped",
                fallback_used=True,
            )
        if isinstance(backend, _SandboxExecBackend) and pty:
            raise SandboxBackendUnavailable(
                "PTY execution is unavailable with the macOS sandbox-exec backend "
                "because sandbox-exec does not preserve a controlling terminal"
            )
        try:
            if isinstance(backend, BubblewrapSandbox):
                wrapped = backend.wrap(
                    command,
                    cwd=cwd,
                    passthrough_env_names=passthrough_env_names,
                    workspace_fd=workspace_fd,
                    read_only_fds=read_only_fds,
                    pty=pty,
                )
            elif isinstance(backend, DockerSandbox):
                wrapped = backend.wrap(
                    command,
                    cwd=cwd,
                    passthrough_env_names=passthrough_env_names,
                    workspace_volume=docker_workspace_volume,
                    container_name=docker_container_name,
                    supervised_token=docker_supervised_token,
                    clear_proxy_environment=docker_supervised_token is not None,
                    supervised_state_directory=docker_supervised_state_directory,
                )
            else:
                wrapped = backend.wrap(
                    command,
                    cwd=cwd,
                    passthrough_env_names=passthrough_env_names,
                )
        except SandboxBackendUnavailable:
            if not self.allow_scoped_fallback:
                raise
            return SandboxInvocation(
                tuple(command),
                cwd,
                SANDBOX_TIER_SCOPED,
                "scoped",
                fallback_used=True,
            )
        return SandboxInvocation(
            tuple(wrapped),
            cwd,
            backend.tier,
            backend_name=backend.name,
        )

    # --- tier detection --------------------------------------------------

    def _detect_tier(self) -> SandboxTier:
        """Prefer a compatible native sandbox, then a verified container."""

        if self.backend_preference == "direct":
            self._selected_backend = "scoped"
            return SANDBOX_TIER_SCOPED
        use_native = self.backend_preference in {"auto", "native"}
        use_docker = self.backend_preference in {"auto", "docker"}
        if (
            use_native
            and not self.require_resource_containment
            and self.preferred_tier >= SANDBOX_TIER_BWRAP
        ):
            if sys.platform.startswith("linux") and self._backend_available("bwrap"):
                self._selected_backend = "bubblewrap"
                return SANDBOX_TIER_BWRAP
            if (
                sys.platform == "darwin"
                and not self.require_read_isolation
                and self._backend_available("sandbox_exec")
            ):
                self._selected_backend = "sandbox-exec"
                return SANDBOX_TIER_BWRAP
        if (
            use_docker
            and self.preferred_tier >= SANDBOX_TIER_DOCKER
            and self._backend_available("docker")
        ):
            self._selected_backend = "docker"
            return SANDBOX_TIER_DOCKER
        if self.require_resource_containment:
            self._selection_error = (
                "Aggregate CPU/memory containment requires the Docker sandbox with "
                "non-zero memory and CPU limits, but that backend is unavailable."
            )
        if self.backend_preference in {"native", "docker"}:
            requested = self.backend_preference
            if self._selection_error is None:
                self._selection_error = (
                    f"Requested {requested} sandbox backend is unavailable. "
                    + _sandbox_remediation(
                        preference=requested,
                        docker_image=self.docker_image,
                    )
                )
        self._selected_backend = "scoped"
        return SANDBOX_TIER_SCOPED

    def _backend_available(self, name: str) -> bool:
        cached = self._available.get(name)
        if cached is not None:
            return cached
        probes = {
            "bwrap": lambda: has_bwrap(self.workspace_root),
            "sandbox_exec": lambda: has_sandbox_exec(self.workspace_root),
            "docker": lambda: has_docker(
                self.docker_image, workspace_root=self.workspace_root
            ),
        }
        available = probes[name]()
        self._available[name] = available
        return available

    def _build_backend(self, tier: SandboxTier) -> SandboxBackend:
        if tier == SANDBOX_TIER_DOCKER:
            docker_backend = DockerSandbox(
                workspace_root=self.workspace_root,
                network=self.network,
                image=self.docker_image,
                workspace_read_only=self.workspace_read_only,
                memory_limit=(
                    f"{self.docker_memory_mb}m"
                    if self.docker_memory_mb > 0
                    else None
                ),
                cpus=self.docker_cpus if self.docker_cpus > 0 else None,
            )
            # Docker can disappear after startup (daemon stopped, Desktop
            # restarting, or the configured image removed).  Re-probe here so
            # an unavailable isolation boundary is never reported as an
            # ordinary command failure.
            if not has_docker(
                self.docker_image, workspace_root=self.workspace_root
            ):
                raise SandboxBackendUnavailable(
                    "docker daemon or configured sandbox image is unavailable"
                )
            return docker_backend
        if tier == SANDBOX_TIER_BWRAP:
            if self._selected_backend == "bubblewrap":
                bwrap_backend = BubblewrapSandbox(
                    workspace_root=self.workspace_root,
                    read_only_paths=self.extra_read_only_paths,
                    network=self.network,
                    workspace_read_only=self.workspace_read_only,
                )
                if not bwrap_backend.is_available():
                    raise SandboxBackendUnavailable("bwrap backend unavailable")
                return bwrap_backend
            if self._selected_backend == "sandbox-exec":
                if not has_sandbox_exec(self.workspace_root):
                    raise SandboxBackendUnavailable(
                        "sandbox-exec backend unavailable"
                    )
                if self.require_read_isolation:
                    raise SandboxBackendUnavailable(
                        "sandbox-exec does not isolate host file reads"
                    )
                return _SandboxExecBackend(
                    workspace_root=self.workspace_root,
                    network=self.network,
                    workspace_read_only=self.workspace_read_only,
                )
        return _ScopedBackend()


# --- the path-scoped fallback ----------------------------------------------


@dataclass(frozen=True)
class _ScopedBackend(SandboxBackend):
    """Tier 1 — plain subprocess; the Sprint 4 default."""

    name: str = "scoped"
    tier: SandboxTier = SANDBOX_TIER_SCOPED

    def is_available(self) -> bool:
        return True

    def wrap(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        passthrough_env_names: Sequence[str] = (),
    ) -> list[str]:
        return list(command)


async def _run_scoped(
    backend: "_ScopedBackend",
    command: Sequence[str],
    cwd: Path | None,
    deadline: int,
    *,
    workspace_root: Path | None,
    fallback: bool,
    env: dict[str, str] | None = None,
    stdin: int | BinaryIO | None = None,
    stream_callback: ProcessStreamCallback | None = None,
    expected_cwd_identity: tuple[int, int] | None = None,
    expected_workspace_identity: tuple[int, int] | None = None,
    max_output_bytes: int = 100_000,
    max_drain_bytes: int | None = None,
) -> SandboxResult:
    """Execute the command through the managed subprocess startup path."""

    start = time.monotonic()
    try:
        process_tree_plan = prepare_process_tree(workspace_root=cwd)
    except ProcessTreeUnavailable as exc:
        raise SandboxBackendUnavailable(str(exc)) from exc
    child_env = env if env is not None else {"PATH": os.defpath}
    try:
        guard = SafetyGuard(
            workspace_root or cwd or Path.cwd(),
            expected_project_root_identity=(
                expected_workspace_identity if workspace_root is not None else None
            ),
        )
        with prepare_scoped_process_launch(
            command,
            cwd=cwd,
            guard=guard,
            search_path=child_env.get("PATH"),
            expected_cwd_identity=expected_cwd_identity,
        ) as launch:
            process = await spawn_process_tree(
                process_tree_plan,
                *launch.argv,
                cwd=launch.cwd,
                env=child_env,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=launch.pass_fds or None,
            )
    except (ProcessTreeUnavailable, SafetyViolation, OSError) as exc:
        detail = str(exc)
        if (
            isinstance(exc, SafetyViolation)
            and "Project root identity changed before guard initialization" in detail
        ):
            detail = "working directory identity changed"
        raise SandboxBackendUnavailable(
            f"sandbox cwd became unavailable before launch: {detail}"
        ) from exc
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            communicate_process(
                process,
                stream_callback=stream_callback,
                max_output_bytes=max_output_bytes,
                max_drain_bytes=max_drain_bytes,
                process_tree_plan=process_tree_plan,
            ),
            timeout=deadline,
        )
    except asyncio.TimeoutError:
        cleanup_error = await terminate_process_tree_after_timeout(
            process, plan=process_tree_plan
        )
        cleanup = (
            f" Process-tree cleanup failed: {cleanup_error}."
            if cleanup_error is not None
            else ""
        )
        return SandboxResult(
            exit_code=-1,
            stdout="",
            stderr=f"Command timed out after {deadline} seconds.{cleanup}",
            tier=SANDBOX_TIER_SCOPED,
            backend_name=backend.name,
            fallback_used=fallback,
            duration_seconds=time.monotonic() - start,
            timed_out=True,
        )
    except asyncio.CancelledError as cancellation:
        cleanup_error, cleanup_cancelled = (
            await settle_process_tree_after_cancellation(
                process, plan=process_tree_plan
            )
        )
        if cleanup_error is not None:
            cancellation.add_note(f"Process-tree cleanup failed: {cleanup_error}")
        if cleanup_cancelled:
            cancellation.add_note("Process-tree cleanup was cancelled")
        raise
    except ProcessOutputLimitExceeded as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace")
        if exc.cleanup_error is not None:
            detail = f"process-tree cleanup failed: {exc.cleanup_error}"
            stderr = f"{stderr}; {detail}" if stderr else detail
        return SandboxResult(
            exit_code=(
                process.returncode
                if process.returncode is not None and exc.cleanup_error is None
                else -1
            ),
            stdout=exc.stdout.decode("utf-8", errors="replace"),
            stderr=stderr,
            tier=SANDBOX_TIER_SCOPED,
            backend_name=backend.name,
            fallback_used=fallback,
            duration_seconds=time.monotonic() - start,
            output_truncated=True,
            outcome_unknown=exc.interrupted,
        )
    except Exception as primary_error:
        await _settle_unexpected_process_failure(
            process,
            plan=process_tree_plan,
            primary_error=primary_error,
            label="sandbox command",
        )
        raise
    return SandboxResult(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else "",
        stderr=stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "",
        tier=SANDBOX_TIER_SCOPED,
        backend_name=backend.name,
        fallback_used=fallback,
        duration_seconds=time.monotonic() - start,
    )


async def _run_subprocess(
    argv: list[str],
    *,
    cwd: Path | None,
    deadline: int,
    tier: SandboxTier,
    backend_name: str,
    workspace_root: Path | None,
    env: dict[str, str] | None = None,
    stdin: int | BinaryIO | None = None,
    stream_callback: ProcessStreamCallback | None = None,
    pass_fds: tuple[int, ...] = (),
    expected_cwd_identity: tuple[int, int] | None = None,
    expected_workspace_identity: tuple[int, int] | None = None,
    max_output_bytes: int = 100_000,
    max_drain_bytes: int | None = None,
) -> SandboxResult:
    """Execute a pre-wrapped argv (e.g. bwrap or docker run) directly."""

    start = time.monotonic()
    try:
        process_tree_plan = prepare_process_tree(workspace_root=workspace_root or cwd)
    except ProcessTreeUnavailable as exc:
        raise SandboxBackendUnavailable(str(exc)) from exc
    try:
        guard = SafetyGuard(
            workspace_root or cwd or Path.cwd(),
            expected_project_root_identity=(
                expected_workspace_identity if workspace_root is not None else None
            ),
        )
        with prepare_scoped_process_launch(
            argv,
            cwd=cwd,
            guard=guard,
            search_path=(env or {}).get("PATH"),
            expected_cwd_identity=expected_cwd_identity,
        ) as launch:
            inherited_fds = tuple(dict.fromkeys((*pass_fds, *launch.pass_fds)))
            process = await spawn_process_tree(
                process_tree_plan,
                *launch.argv,
                cwd=launch.cwd,
                env=env,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=inherited_fds or None,
            )
    except (ProcessTreeUnavailable, SafetyViolation, OSError) as exc:
        detail = str(exc)
        if (
            isinstance(exc, SafetyViolation)
            and "Project root identity changed before guard initialization" in detail
        ):
            detail = "working directory identity changed"
        raise SandboxBackendUnavailable(
            f"sandbox cwd became unavailable before launch: {detail}"
        ) from exc
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            communicate_process(
                process,
                stream_callback=stream_callback,
                max_output_bytes=max_output_bytes,
                max_drain_bytes=max_drain_bytes,
                process_tree_plan=process_tree_plan,
            ),
            timeout=deadline,
        )
    except asyncio.TimeoutError:
        cleanup_error = await terminate_process_tree_after_timeout(
            process, plan=process_tree_plan
        )
        cleanup = (
            f" Process-tree cleanup failed: {cleanup_error}."
            if cleanup_error is not None
            else ""
        )
        return SandboxResult(
            exit_code=-1,
            stdout="",
            stderr=f"Command timed out after {deadline} seconds.{cleanup}",
            tier=tier,
            backend_name=backend_name,
            fallback_used=False,
            duration_seconds=time.monotonic() - start,
            timed_out=True,
        )
    except asyncio.CancelledError as cancellation:
        cleanup_error, cleanup_cancelled = (
            await settle_process_tree_after_cancellation(
                process, plan=process_tree_plan
            )
        )
        if cleanup_error is not None:
            cancellation.add_note(f"Process-tree cleanup failed: {cleanup_error}")
        if cleanup_cancelled:
            cancellation.add_note("Process-tree cleanup was cancelled")
        raise
    except ProcessOutputLimitExceeded as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace")
        if exc.cleanup_error is not None:
            detail = f"process-tree cleanup failed: {exc.cleanup_error}"
            stderr = f"{stderr}; {detail}" if stderr else detail
        return SandboxResult(
            exit_code=(
                process.returncode
                if process.returncode is not None and exc.cleanup_error is None
                else -1
            ),
            stdout=exc.stdout.decode("utf-8", errors="replace"),
            stderr=stderr,
            tier=tier,
            backend_name=backend_name,
            fallback_used=False,
            duration_seconds=time.monotonic() - start,
            output_truncated=True,
            outcome_unknown=exc.interrupted,
        )
    except Exception as primary_error:
        await _settle_unexpected_process_failure(
            process,
            plan=process_tree_plan,
            primary_error=primary_error,
            label="sandbox command",
        )
        raise
    return SandboxResult(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else "",
        stderr=stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "",
        tier=tier,
        backend_name=backend_name,
        fallback_used=False,
        duration_seconds=time.monotonic() - start,
    )


async def _settle_cleanup_task(
    task: asyncio.Task[None],
) -> tuple[BaseException | None, bool]:
    """Finish one cleanup task despite caller cancellation."""

    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                cancelled = True
                current.uncancel()
        except BaseException:
            if not task.done():
                raise
    try:
        task.result()
    except BaseException as exc:
        return exc, cancelled
    return None, cancelled


async def _run_docker_control(
    argv: Sequence[str],
    *,
    stdin: BinaryIO | None = None,
    timeout_seconds: float = 60,
    env: dict[str, str] | None = None,
    on_spawn: Callable[[], None] | None = None,
) -> bytes:
    """Run one bounded Docker CLI control command with managed cleanup."""

    if timeout_seconds <= 0:
        raise ValueError("Docker control timeout must be positive")
    try:
        process_tree_plan = prepare_process_tree()
    except ProcessTreeUnavailable as exc:
        raise SandboxBackendUnavailable(
            f"Docker control command was not started: {exc}"
        ) from exc
    try:
        process = await spawn_process_tree(
            process_tree_plan,
            *argv,
            stdin=stdin if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env if env is not None else docker_cli_environment(),
            on_process_ready=(
                (lambda _process: on_spawn()) if on_spawn is not None else None
            ),
        )
    except OSError as exc:
        raise SandboxBackendUnavailable(
            f"Docker control command was not started: {exc}"
        ) from exc
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, stderr = await communicate_process(
                process,
                max_output_bytes=64 * 1024,
                process_tree_plan=process_tree_plan,
            )
    except TimeoutError as exc:
        cleanup_error, cleanup_cancelled = (
            await settle_process_tree_after_cancellation(
                process, plan=process_tree_plan
            )
        )
        detail = f"Docker control command timed out after {timeout_seconds:g} seconds"
        if cleanup_error is not None:
            detail += f"; process-tree cleanup failed: {cleanup_error}"
        if cleanup_cancelled:
            detail += "; process-tree cleanup was cancelled"
        raise SandboxBackendUnavailable(detail) from exc
    except asyncio.CancelledError as cancellation:
        cleanup_error, cleanup_cancelled = (
            await settle_process_tree_after_cancellation(
                process, plan=process_tree_plan
            )
        )
        if cleanup_error is not None:
            cancellation.add_note(
                f"Docker process-tree cleanup failed: {cleanup_error}"
            )
        if cleanup_cancelled:
            cancellation.add_note("Docker process-tree cleanup was cancelled")
        raise
    except ProcessOutputLimitExceeded as exc:
        detail = "Docker control command exceeded the 64 KiB output limit"
        if exc.cleanup_error is not None:
            detail += f"; process-tree cleanup failed: {exc.cleanup_error}"
        raise SandboxBackendUnavailable(detail) from exc
    except Exception as primary_error:
        await _settle_unexpected_process_failure(
            process,
            plan=process_tree_plan,
            primary_error=primary_error,
            label="Docker control command",
        )
        raise
    if process.returncode != 0:
        error = stderr.decode("utf-8", errors="replace").strip()[-4096:]
        detail = f"Docker control command failed with status {process.returncode}"
        if error:
            detail += f": {error}"
        raise SandboxBackendUnavailable(detail)
    return stdout


# --- macOS sandbox-exec ----------------------------------------------------


@dataclass(frozen=True)
class _SandboxExecBackend(SandboxBackend):
    """macOS ``sandbox-exec`` profile-based isolation."""

    name: str = "sandbox-exec"
    tier: SandboxTier = SANDBOX_TIER_BWRAP
    workspace_root: Path | None = None
    network: bool = False
    workspace_read_only: bool = False
    sandbox_exec_path: str | None = None

    def __post_init__(self) -> None:
        if self.sandbox_exec_path is None:
            object.__setattr__(
                self,
                "sandbox_exec_path",
                resolve_host_executable(
                    "sandbox-exec", workspace_root=self.workspace_root
                ),
            )

    def is_available(self) -> bool:
        return sys.platform == "darwin" and self.sandbox_exec_path is not None

    def wrap(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        passthrough_env_names: Sequence[str] = (),
    ) -> list[str]:
        if not self.is_available():
            raise SandboxBackendUnavailable("sandbox-exec not available")
        if self.workspace_root is None:
            raise SandboxBackendUnavailable("sandbox-exec requires a workspace root")
        root = Path(self.workspace_root).resolve()
        if not root.is_dir():
            raise SandboxBackendUnavailable(
                f"workspace root is not a directory: {root}"
            )
        if cwd is not None:
            cwd_path = Path(cwd).resolve()
            try:
                cwd_path.relative_to(root)
            except ValueError as exc:
                raise SandboxBackendUnavailable(
                    f"cwd is outside the sandbox workspace: {cwd_path}"
                ) from exc
            if not cwd_path.is_dir():
                raise SandboxBackendUnavailable(
                    f"sandbox cwd is not a directory: {cwd_path}"
                )
        profile = _sandbox_exec_profile(
            root,
            network=self.network,
            workspace_read_only=self.workspace_read_only,
        )
        return [self.sandbox_exec_path or "sandbox-exec", "-p", profile, *command]


def _sandbox_exec_profile(
    workspace_root: Path,
    *,
    network: bool,
    workspace_read_only: bool = False,
) -> str:
    root = _escape_sandbox_literal(str(workspace_root))
    network_rules = (
        "(allow network*)"
        if network
        else "(deny network-outbound)\n(deny network-inbound)"
    )
    workspace_write_rule = (
        "" if workspace_read_only else f'(allow file-write* (subpath "{root}"))'
    )
    return f"""(version 1)
(deny default)
(allow process-exec)
(allow process-fork)
(allow file-read*)
{workspace_write_rule}
(allow file-write* (subpath \"/tmp\"))
(allow file-write* (subpath \"/private/tmp\"))
(allow sysctl-read)
{network_rules}
"""


def _escape_sandbox_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


# --- helpers --------------------------------------------------------------


def _backend_name(tier: SandboxTier) -> str:
    if tier == SANDBOX_TIER_DOCKER:
        return "docker"
    if tier == SANDBOX_TIER_BWRAP:
        if sys.platform == "darwin":
            return "sandbox-exec"
        return "bubblewrap"
    return "scoped"


def _sandbox_remediation(*, preference: str, docker_image: str) -> str:
    if preference == "docker":
        return (
            "Start Docker and build or provide the configured local image "
            f"{docker_image}."
        )
    if preference == "native":
        if sys.platform.startswith("linux"):
            return "Install and enable bubblewrap."
        if sys.platform == "darwin":
            return "Ensure /usr/bin/sandbox-exec is available."
        return "No native sandbox backend is supported on this platform."
    if sys.platform.startswith("linux"):
        return (
            "Install and enable bubblewrap, or start Docker and provide the "
            f"{docker_image} image."
        )
    if sys.platform == "darwin":
        return (
            "Ensure /usr/bin/sandbox-exec is available, or start Docker and provide "
            f"the {docker_image} image."
        )
    return f"Start Docker and provide the {docker_image} image."
