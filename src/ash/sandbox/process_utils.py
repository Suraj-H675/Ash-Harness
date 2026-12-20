"""Cross-platform subprocess group creation and termination helpers."""

from __future__ import annotations

import asyncio
import codecs
import errno
import os
import shutil
import signal
import struct
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, IO, Protocol, TypeVar

from ash.safe_io import descriptor_path
from ash.safety.environment import build_scrubbed_environment, resolve_host_executable
from ash.safety.guard import SafetyGuard
from ash.safety.path_scope import is_relative_to
from ash.safety.scoped_io import open_scoped_directory


ProcessStreamCallback = Callable[[str, str], None]
INHERIT_PROCESS_GROUP_ENV = "ASH_INTERNAL_INHERIT_PROCESS_GROUP"
WINDOWS_TASKKILL_TIMEOUT_SECONDS = 5.0
OUTPUT_LIMIT_NATURAL_EXIT_GRACE_SECONDS = 0.05
PTY_DEFAULT_ROWS = 40
PTY_DEFAULT_COLUMNS = 120
PTY_WRITE_TIMEOUT_SECONDS = 5.0
_KILLPG = getattr(os, "killpg", None)
_SIGKILL = getattr(signal, "SIGKILL", None)
_POSIX_FCNTL: Any = None
_POSIX_TERMIOS: Any = None
if os.name == "posix":
    import fcntl as _fcntl
    import termios as _termios

    _POSIX_FCNTL = _fcntl
    _POSIX_TERMIOS = _termios
_FCHDIR_EXEC = (
    "import os,sys;"
    "fd=int(sys.argv[1]);"
    "argv=sys.argv[2:];"
    "os.fchdir(fd);"
    "os.close(fd);"
    "os.execvpe(argv[0],argv,os.environ)"
)
_PTY_EXEC = (
    "import fcntl,os,sys,termios;"
    "argv=sys.argv[1:];"
    "fcntl.ioctl(0,termios.TIOCSCTTY,0);"
    "os.execvpe(argv[0],argv,os.environ)"
)
_WINDOWS_CWD_EXEC = """\
import os
import subprocess
import sys

expected_dev = int(sys.argv[1])
expected_ino = int(sys.argv[2])
executable = sys.argv[3]
argv = sys.argv[4:]
try:
    observed = os.stat(".")
except OSError:
    sys.stderr.write("working directory identity changed\\n")
    raise SystemExit(126)
if (
    expected_ino == 0
    or observed.st_ino == 0
    or (observed.st_dev, observed.st_ino) != (expected_dev, expected_ino)
):
    sys.stderr.write("working directory identity changed\\n")
    raise SystemExit(126)
try:
    completed = subprocess.run(argv, executable=executable, check=False)
except OSError as exc:
    sys.stderr.write(f"{exc}\\n")
    raise SystemExit(127)
raise SystemExit(completed.returncode)
"""


class ProcessTreeError(RuntimeError):
    """Base error for a managed process-tree lifecycle failure."""


class ProcessTreeUnavailable(ProcessTreeError):
    """A managed process cannot be launched safely on this host."""


def open_process_pty(
    *,
    rows: int = PTY_DEFAULT_ROWS,
    columns: int = PTY_DEFAULT_COLUMNS,
) -> tuple[int, int]:
    """Allocate a bounded POSIX pseudo-terminal pair for a managed process."""

    if sys.platform not in {"linux", "darwin"}:
        raise ProcessTreeUnavailable("PTY execution is supported only on Linux/macOS")
    try:
        master_fd, slave_fd = os.openpty()
        try:
            _POSIX_FCNTL.ioctl(
                slave_fd,
                _POSIX_TERMIOS.TIOCSWINSZ,
                struct.pack("HHHH", rows, columns, 0, 0),
            )
            os.set_blocking(master_fd, False)
        except BaseException:
            os.close(master_fd)
            os.close(slave_fd)
            raise
    except (ImportError, OSError) as exc:
        raise ProcessTreeUnavailable(f"PTY allocation failed: {exc}") from exc
    return master_fd, slave_fd


def pty_process_spawn_options(plan: "ProcessTreePlan") -> dict[str, Any]:
    """Return process-group options compatible with PTY ownership."""

    if sys.platform not in {"linux", "darwin"}:
        raise ProcessTreeUnavailable("PTY execution is supported only on Linux/macOS")
    if plan.spawn_options.get("start_new_session") is not True:
        raise ProcessTreeUnavailable(
            "PTY execution requires an independently owned POSIX process session"
        )
    return dict(plan.spawn_options)


def prepare_pty_process_argv(
    command: Sequence[str],
    *,
    plan: "ProcessTreePlan",
    search_path: str | None,
) -> tuple[str, ...]:
    """Wrap a command in a trusted post-exec controlling-terminal trampoline."""

    pty_process_spawn_options(plan)
    return prepare_pty_command_argv(
        command,
        workspace_root=plan.workspace_root,
        search_path=search_path,
    )


def prepare_pty_command_argv(
    command: Sequence[str],
    *,
    workspace_root: Path,
    search_path: str | None,
) -> tuple[str, ...]:
    """Wrap a command so it claims fd 0 as the controlling terminal after exec."""

    if not command:
        raise ValueError("PTY command must not be empty")
    launcher = _resolve_trusted_python_launcher(
        workspace_root,
        search_path=search_path,
    )
    if launcher is None:
        raise ProcessTreeUnavailable(
            "PTY execution requires a trusted host Python launcher"
        )
    return (launcher, "-I", "-S", "-c", _PTY_EXEC, *command)


def close_pty_fd(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


async def iter_pty_output(master_fd: int) -> AsyncIterator[bytes]:
    """Yield PTY output until the slave side closes."""

    while True:
        try:
            chunk = os.read(master_fd, 4096)
        except BlockingIOError:
            await _wait_fd_ready(master_fd, writable=False)
            continue
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in {errno.EIO, errno.EBADF}:
                return
            raise
        if not chunk:
            return
        yield chunk


async def _wait_fd_ready(fd: int, *, writable: bool) -> None:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def mark_ready() -> None:
        if not ready.done():
            ready.set_result(None)

    add = loop.add_writer if writable else loop.add_reader
    remove = loop.remove_writer if writable else loop.remove_reader
    add(fd, mark_ready)
    try:
        await ready
    finally:
        remove(fd)


async def write_pty_input(
    master_fd: int,
    data: bytes,
    *,
    lock: asyncio.Lock | None = None,
    timeout_seconds: float = PTY_WRITE_TIMEOUT_SECONDS,
) -> None:
    """Write a bounded PTY input payload without blocking the event loop."""

    async def write_all() -> None:
        view = memoryview(data)
        while view:
            try:
                written = os.write(master_fd, view)
            except BlockingIOError:
                await _wait_fd_ready(master_fd, writable=True)
                continue
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError(errno.EIO, "PTY input closed")
            view = view[written:]

    async def bounded_write() -> None:
        await asyncio.wait_for(write_all(), timeout=timeout_seconds)

    if lock is None:
        await bounded_write()
        return
    async with lock:
        await bounded_write()


async def communicate_pty_process(
    process: asyncio.subprocess.Process,
    master_fd: int,
    *,
    stream_callback: ProcessStreamCallback | None = None,
    max_output_bytes: int | None = None,
    max_drain_bytes: int | None = None,
    process_tree_plan: "ProcessTreePlan" | None = None,
    capture_output: bool = True,
) -> bytes:
    """Drain one PTY stream with the same bounded cleanup contract as pipes."""

    if max_output_bytes is not None and max_output_bytes < 1:
        raise ValueError("max_output_bytes must be positive")
    if max_drain_bytes is not None and (
        max_output_bytes is None or max_drain_bytes < max_output_bytes
    ):
        raise ValueError("max_drain_bytes must be at least max_output_bytes")
    captured = bytearray()
    read_total = 0
    output_limit_exceeded = False
    cleanup_error: ProcessTreeError | None = None
    decoder = (
        codecs.getincrementaldecoder("utf-8")("replace")
        if stream_callback is not None
        else None
    )
    async for chunk in iter_pty_output(master_fd):
        read_total += len(chunk)
        if capture_output and (
            max_output_bytes is None or len(captured) < max_output_bytes
        ):
            remaining = (
                len(chunk)
                if max_output_bytes is None
                else max_output_bytes - len(captured)
            )
            captured.extend(chunk[:remaining])
        if stream_callback is not None and decoder is not None:
            try:
                text = decoder.decode(chunk)
                if text:
                    stream_callback("stdout", text)
            except Exception:
                pass
        if max_output_bytes is not None and read_total > max_output_bytes:
            output_limit_exceeded = True
            if max_drain_bytes is None or read_total > max_drain_bytes:
                try:
                    await terminate_process_tree(process, plan=process_tree_plan)
                except ProcessTreeError as exc:
                    cleanup_error = exc
                break
    if stream_callback is not None and decoder is not None:
        trailing = decoder.decode(b"", final=True)
        if trailing:
            try:
                stream_callback("stdout", trailing)
            except Exception:
                pass
    interrupted = max_drain_bytes is None or read_total > max_drain_bytes
    if output_limit_exceeded:
        if not interrupted:
            # PTY EOF can precede the child-watcher's exit notification.
            # A drained, naturally completed process has a known exit status.
            await process.wait()
        raise ProcessOutputLimitExceeded(
            f"subprocess output exceeded {max_output_bytes} bytes",
            stdout=bytes(captured),
            cleanup_error=cleanup_error,
            interrupted=interrupted,
        )
    await process.wait()
    return bytes(captured)


class ProcessTreeTerminationError(ProcessTreeError):
    """A managed process tree could not be confirmed terminated."""


@dataclass(frozen=True)
class ProcessTreePlan:
    """Preflight decision shared by one managed process's launch and cleanup."""

    spawn_options: dict[str, Any]
    taskkill_path: str | None
    workspace_root: Path
    platform: str

    @property
    def is_windows(self) -> bool:
        return self.platform == "win32"


_ProcessTreeResult = TypeVar("_ProcessTreeResult")


async def _drain_process_start_task(
    task: asyncio.Task[_ProcessTreeResult],
) -> bool:
    """Wait for a subprocess-start task despite repeated caller cancellation."""

    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                break
            cancelled = True
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
        except BaseException:
            break
    try:
        task.result()
    except BaseException:
        pass
    return cancelled


async def spawn_process_tree(
    plan: ProcessTreePlan,
    *argv: str,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    limit: int = 2**16,
    pass_fds: Sequence[int] | None = None,
    cleanup_grace_seconds: float = 1.0,
    task_name: str | None = None,
    on_process_ready: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> asyncio.subprocess.Process:
    """Start a plan-owned process and settle its tree if startup is cancelled."""

    startup_started = False

    async def acquire_process() -> asyncio.subprocess.Process:
        nonlocal startup_started
        # This is the coroutine's first step and runs before its first await,
        # so False identifies cancellation before the task began dispatching.
        startup_started = True
        options = dict(plan.spawn_options)
        options.update(
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            limit=limit,
        )
        if pass_fds is not None:
            options["pass_fds"] = tuple(pass_fds)
        return await asyncio.create_subprocess_exec(*argv, **options)

    startup_task = asyncio.create_task(acquire_process(), name=task_name)
    try:
        process = await asyncio.shield(startup_task)
    except asyncio.CancelledError as cancellation:
        current = asyncio.current_task()
        if (
            startup_task.done()
            and (current is None or current.cancelling() == 0)
        ):
            # The launch task itself was cancelled; no caller cancellation is pending.
            raise

        if not startup_started:
            startup_task.cancel()
            repeated_cancellation = await _drain_process_start_task(startup_task)
            if repeated_cancellation:
                cancellation.add_note("Process startup drain absorbed repeated cancellation")
            raise

        repeated_cancellation = await _drain_process_start_task(startup_task)
        try:
            process = startup_task.result()
        except BaseException as startup_error:
            cancellation.add_note(
                "Process startup did not yield a handle after cancellation: "
                f"{type(startup_error).__name__}"
            )
            if repeated_cancellation:
                cancellation.add_note("Process startup drain absorbed repeated cancellation")
            raise cancellation from startup_error

        callback_error: BaseException | None = None
        if on_process_ready is not None:
            try:
                on_process_ready(process)
            except BaseException as exc:
                callback_error = exc
                cancellation.add_note(
                    "Process-ready callback failed during startup cancellation: "
                    f"{type(exc).__name__}"
                )

        cleanup_error, cleanup_cancelled = await settle_process_tree_after_cancellation(
            process,
            plan=plan,
            grace_seconds=cleanup_grace_seconds,
        )
        if cleanup_error is not None:
            cancellation.add_note(f"Process-tree cleanup failed: {cleanup_error}")
        if cleanup_cancelled or repeated_cancellation:
            cancellation.add_note("Process-tree cleanup absorbed repeated cancellation")
        if callback_error is not None:
            cancellation.add_note("Process-ready callback failed; process tree was settled")
        raise

    if on_process_ready is not None:
        try:
            on_process_ready(process)
        except BaseException as callback_error:
            cleanup_error, cleanup_cancelled = await settle_process_tree_after_cancellation(
                process,
                plan=plan,
                grace_seconds=cleanup_grace_seconds,
            )
            if cleanup_error is not None:
                callback_error.add_note(f"Process-tree cleanup failed: {cleanup_error}")
            if cleanup_cancelled:
                cancelled_during_callback = asyncio.CancelledError()
                cancelled_during_callback.add_note(
                    "Process-ready callback failed while process-tree cleanup "
                    "was cancelled"
                )
                if cleanup_error is not None:
                    cancelled_during_callback.add_note(
                        f"Process-tree cleanup failed: {cleanup_error}"
                    )
                raise cancelled_during_callback from callback_error
            raise
    return process


@dataclass(frozen=True)
class ScopedProcessLaunch:
    """A subprocess argv/cwd pair anchored to a held workspace directory."""

    argv: tuple[str, ...]
    cwd: str | None
    pass_fds: tuple[int, ...] = ()


def prepare_process_tree(
    *, workspace_root: str | Path | None = None
) -> ProcessTreePlan:
    """Preflight and prepare a subprocess whose descendants Ash must clean up."""

    workspace = Path(workspace_root or Path.cwd()).expanduser().resolve()
    platform_name = sys.platform
    taskkill_path: str | None = None
    if platform_name == "win32":
        taskkill_path = _resolve_windows_taskkill(workspace)
        if taskkill_path is None:
            raise ProcessTreeUnavailable(
                "reliable Windows descendant cleanup is unavailable: "
                "taskkill was not found"
            )
    return ProcessTreePlan(
        spawn_options=process_group_options(),
        taskkill_path=taskkill_path,
        workspace_root=workspace,
        platform=platform_name,
    )


def _resolve_windows_taskkill(workspace: Path) -> str | None:
    """Resolve the trusted Windows taskkill executable without workspace shadowing."""

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            win_dll: Any = getattr(ctypes, "WinDLL")
            kernel32: Any = win_dll("kernel32", use_last_error=True)
            get_system_directory: Any = kernel32.GetSystemDirectoryW
            get_system_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
            get_system_directory.restype = wintypes.UINT
            buffer = ctypes.create_unicode_buffer(32768)
            length = int(get_system_directory(buffer, len(buffer)))
            if 0 < length < len(buffer):
                candidate = (Path(buffer.value) / "taskkill.exe").resolve()
                if (
                    candidate.is_file()
                    and not is_relative_to(candidate, workspace)
                ):
                    return str(candidate)
        except (AttributeError, OSError, ValueError):
            pass

    return resolve_host_executable(
        "taskkill", workspace_root=workspace, cwd=workspace
    )


class ProcessOutputLimitExceeded(RuntimeError):
    """A managed subprocess exceeded its configured capture budget."""

    def __init__(
        self,
        message: str,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        cleanup_error: ProcessTreeError | None = None,
        interrupted: bool = False,
    ):
        if cleanup_error is not None:
            message += f"; process-tree cleanup failed: {cleanup_error}"
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr
        self.cleanup_error = cleanup_error
        self.interrupted = interrupted


def process_group_options() -> dict[str, Any]:
    """Options that place a child in an independently terminable group."""

    if os.environ.get(INHERIT_PROCESS_GROUP_ENV) == "1":
        return {}
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


@contextmanager
def prepare_scoped_process_launch(
    command: Sequence[str],
    *,
    cwd: str | Path | None,
    guard: SafetyGuard,
    search_path: str | None = None,
    expected_cwd_identity: tuple[int, int] | None = None,
) -> Iterator[ScopedProcessLaunch]:
    """Prepare a subprocess launch whose cwd identity is preserved."""

    if not command:
        raise ValueError("command must not be empty")
    if cwd is None:
        yield ScopedProcessLaunch(
            tuple(command),
            None,
        )
        return
    if os.name == "nt":
        if expected_cwd_identity is None:
            yield ScopedProcessLaunch(tuple(command), str(cwd))
            return
        yield _prepare_windows_cwd_launch(
            cwd,
            command,
            guard=guard,
            search_path=search_path,
            expected_identity=expected_cwd_identity,
        )
        return
    if os.name != "posix":
        yield ScopedProcessLaunch(tuple(command), str(cwd))
        return
    with open_scoped_directory(cwd, guard) as (_, directory_fd):
        opened = os.fstat(directory_fd)
        if expected_cwd_identity is not None and (
            opened.st_dev,
            opened.st_ino,
        ) != expected_cwd_identity:
            raise ProcessTreeUnavailable("working directory identity changed")
        yield _prepare_posix_cwd_launch(
            directory_fd,
            command,
            guard=guard,
            search_path=search_path,
        )


def _prepare_windows_cwd_launch(
    cwd: str | Path,
    command: Sequence[str],
    *,
    guard: SafetyGuard,
    search_path: str | None,
    expected_identity: tuple[int, int],
) -> ScopedProcessLaunch:
    """Verify the actual inherited Windows cwd before running user code."""

    if expected_identity[1] == 0:
        raise ProcessTreeUnavailable("working directory identity is unavailable")
    python = _resolve_trusted_python_launcher(
        guard.project_root,
        search_path=search_path,
    )
    if python is None:
        raise ProcessTreeUnavailable(
            "race-resistant cwd launch requires a trusted host Python interpreter"
        )
    executable = _resolve_windows_launch_executable(command, search_path=search_path)
    return ScopedProcessLaunch(
        (
            python,
            "-I",
            "-S",
            "-c",
            _WINDOWS_CWD_EXEC,
            str(expected_identity[0]),
            str(expected_identity[1]),
            executable,
            *command,
        ),
        str(cwd),
    )


def _resolve_windows_launch_executable(
    command: Sequence[str],
    *,
    search_path: str | None,
) -> str:
    """Resolve argv[0] in Ash's parent context before the cwd trampoline runs."""

    resolved = shutil.which(command[0], path=search_path)
    if resolved is None:
        raise FileNotFoundError(
            errno.ENOENT,
            os.strerror(errno.ENOENT),
            command[0],
        )
    return os.path.abspath(resolved)


def _prepare_posix_cwd_launch(
    directory_fd: int,
    command: Sequence[str],
    *,
    guard: SafetyGuard,
    search_path: str | None,
) -> ScopedProcessLaunch:
    """Select the platform-specific launch form for one held cwd descriptor."""

    if sys.platform.startswith("linux"):
        scoped_cwd = descriptor_path(directory_fd)
        if scoped_cwd is None:
            raise ProcessTreeUnavailable(
                "race-resistant cwd descriptors are unavailable on this platform"
            )
        return ScopedProcessLaunch(tuple(command), scoped_cwd, (directory_fd,))

    python = _resolve_trusted_python_launcher(
        guard.project_root,
        search_path=search_path,
    )
    if python is None:
        raise ProcessTreeUnavailable(
            "race-resistant cwd launch requires a trusted host Python interpreter"
        )
    return ScopedProcessLaunch(
        (
            python,
            "-I",
            "-S",
            "-c",
            _FCHDIR_EXEC,
            str(directory_fd),
            *command,
        ),
        None,
        (directory_fd,),
    )


def _resolve_trusted_python_launcher(
    workspace_root: Path,
    *,
    search_path: str | None,
) -> str | None:
    """Resolve a Python interpreter whose canonical path is outside the workspace."""

    workspace = workspace_root.expanduser().resolve()
    try:
        current = Path(sys.executable).expanduser().resolve()
    except OSError:
        current = None
    if (
        current is not None
        and current.is_file()
        and os.access(current, os.X_OK)
        and not is_relative_to(current, workspace)
    ):
        return str(current)

    names = [Path(sys.executable).name, "python3", "python"]
    for name in dict.fromkeys(names):
        resolved = resolve_host_executable(
            name,
            workspace_root=workspace,
            cwd=workspace,
            search_path=search_path,
        )
        if resolved is not None:
            return resolved
    return None


async def terminate_process_tree(
    process: asyncio.subprocess.Process,
    *,
    grace_seconds: float = 1.0,
    workspace_root: str | Path | None = None,
    plan: ProcessTreePlan | None = None,
) -> None:
    """Terminate a subprocess and descendants, escalating to a hard kill."""

    if not isinstance(process.pid, int) or process.pid <= 0:
        return
    windows = plan.is_windows if plan is not None else sys.platform == "win32"
    if windows:
        if plan is None or not plan.taskkill_path:
            raise ProcessTreeUnavailable(
                "managed Windows process-tree cleanup requires successful preflight"
            )
        await _terminate_windows_process_tree(
            process,
            taskkill_path=plan.taskkill_path,
            grace_seconds=grace_seconds,
        )
        return

    workspace = (
        plan.workspace_root
        if plan is not None
        else Path(workspace_root or Path.cwd()).resolve()
    )
    owned_group = (
        process.pid
        if plan is not None and plan.spawn_options.get("start_new_session") is True
        else None
    )
    descendants = _descendant_pids(process.pid, workspace_root=workspace)
    _signal_posix_processes(
        process.pid,
        descendants,
        signal.SIGTERM,
        owned_group=owned_group,
    )
    await asyncio.gather(
        _wait_for_returncode(process, grace_seconds),
        _wait_for_pids(descendants, grace_seconds),
        _wait_for_process_group(owned_group, grace_seconds),
    )
    survivors = [pid for pid in descendants if _pid_exists(pid)]
    group_alive = _process_group_exists(owned_group)
    if process.returncode is None or survivors or group_alive:
        if _SIGKILL is None:
            raise ProcessTreeUnavailable("POSIX hard-kill signal is unavailable")
        _signal_posix_processes(
            process.pid,
            survivors,
            _SIGKILL,
            owned_group=owned_group,
        )
        await asyncio.gather(
            _wait_for_returncode(process, grace_seconds),
            _wait_for_pids(survivors, grace_seconds),
            _wait_for_process_group(owned_group, grace_seconds),
        )
    remaining = [pid for pid in survivors if _pid_exists(pid)]
    if process.returncode is None or remaining or _process_group_exists(owned_group):
        raise ProcessTreeTerminationError(
            "POSIX process-tree cleanup could not be confirmed"
        )


async def settle_process_tree_after_cancellation(
    process: asyncio.subprocess.Process,
    *,
    plan: ProcessTreePlan | None = None,
    grace_seconds: float = 1.0,
) -> tuple[ProcessTreeError | None, bool]:
    """Finish process cleanup before a caller propagates cancellation."""

    cleanup = asyncio.create_task(
        terminate_process_tree(
            process,
            grace_seconds=grace_seconds,
            plan=plan,
        )
    )
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is None or current.cancelling() == 0:
                break
            cancelled = True
            current.uncancel()
        except Exception:
            break
    try:
        cleanup.result()
    except ProcessTreeError as exc:
        return exc, cancelled
    except asyncio.CancelledError:
        return ProcessTreeTerminationError(
            "managed process-tree cleanup was cancelled"
        ), cancelled
    except Exception as exc:
        return (
            ProcessTreeTerminationError(
                "managed process-tree cleanup raised "
                f"{type(exc).__name__}"
            ),
            cancelled,
        )
    return None, cancelled


async def terminate_process_tree_after_timeout(
    process: asyncio.subprocess.Process,
    *,
    plan: ProcessTreePlan | None = None,
) -> ProcessTreeError | None:
    """Finish timed-out process cleanup even if another cancellation arrives."""

    cleanup_error, cancelled = await settle_process_tree_after_cancellation(
        process, plan=plan
    )
    if cancelled:
        cancellation = asyncio.CancelledError()
        if cleanup_error is not None:
            cancellation.add_note(f"Process-tree cleanup failed: {cleanup_error}")
        raise cancellation
    return cleanup_error


async def _terminate_windows_process_tree(
    process: asyncio.subprocess.Process,
    *,
    taskkill_path: str,
    grace_seconds: float,
) -> None:
    # CPython's Windows asyncio transport owns the Popen instance that keeps
    # the original process object alive.  Keep that owner in a local for the
    # complete PID-based taskkill operation; an integer PID alone is not an
    # adequate identity pin.
    identity_owner = _windows_async_identity_owner(process)
    if process.returncode is not None:
        raise ProcessTreeTerminationError(
            "managed root already exited; descendant cleanup is unconfirmed"
        )

    failure: str | None = None
    killer: asyncio.subprocess.Process | None = None
    try:
        killer = await asyncio.create_subprocess_exec(
            taskkill_path,
            "/PID",
            str(identity_owner.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=build_scrubbed_environment(),
        )
        try:
            status = await asyncio.wait_for(
                killer.wait(), timeout=WINDOWS_TASKKILL_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            failure = "taskkill timed out"
        except OSError as exc:
            failure = f"taskkill could not execute ({type(exc).__name__})"
        else:
            if status != 0:
                failure = f"taskkill exited with status {status}"
    except OSError as exc:
        failure = f"taskkill could not execute ({type(exc).__name__})"

    if failure is not None:
        if killer is not None:
            await _best_effort_async_kill(killer, grace_seconds)
        await _best_effort_async_root_kill(process, grace_seconds)
        raise ProcessTreeTerminationError(
            f"Windows descendant cleanup could not be confirmed: {failure}"
        )

    try:
        root_exited = await _wait_for_returncode(process, grace_seconds)
    except (OSError, ProcessLookupError) as exc:
        await _best_effort_async_root_kill(process, grace_seconds)
        raise ProcessTreeTerminationError(
            "Windows descendant cleanup could not be confirmed: "
            "managed root could not be reaped"
        ) from exc
    if not root_exited:
        await _best_effort_async_root_kill(process, grace_seconds)
        raise ProcessTreeTerminationError(
            "Windows descendant cleanup could not be confirmed: "
            "managed root did not exit"
        )


def _windows_async_identity_owner(
    process: asyncio.subprocess.Process,
) -> subprocess.Popen[Any]:
    """Return the CPython Popen owner that pins an async Windows process."""

    transport = getattr(process, "_transport", None)
    owner = getattr(transport, "_proc", None)
    if not isinstance(owner, subprocess.Popen) or owner.pid != process.pid:
        raise ProcessTreeUnavailable(
            "managed Windows process-tree cleanup requires a pinned "
            "subprocess process handle"
        )
    return owner


async def _best_effort_async_root_kill(
    process: asyncio.subprocess.Process,
    timeout: float,
) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass
    try:
        await _wait_for_returncode(process, timeout)
    except (OSError, ProcessLookupError):
        pass


async def _best_effort_async_kill(
    process: asyncio.subprocess.Process,
    timeout: float,
) -> None:
    """Reap an auxiliary taskkill process after its wait deadline expires."""

    if process.returncode is None:
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except (OSError, ProcessLookupError, asyncio.TimeoutError):
        pass


def terminate_process_tree_sync(
    process: subprocess.Popen[Any],
    *,
    plan: ProcessTreePlan | None = None,
    timeout_seconds: float = WINDOWS_TASKKILL_TIMEOUT_SECONDS,
    workspace_root: str | Path | None = None,
) -> None:
    """Synchronously terminate a managed subprocess and its descendants."""

    if not isinstance(process.pid, int) or process.pid <= 0:
        return
    windows = plan.is_windows if plan is not None else sys.platform == "win32"
    if windows:
        if plan is None or not plan.taskkill_path:
            raise ProcessTreeUnavailable(
                "managed Windows process-tree cleanup requires successful preflight"
            )
        _terminate_windows_process_tree_sync(
            process,
            taskkill_path=plan.taskkill_path,
            timeout_seconds=timeout_seconds,
        )
        return

    options = plan.spawn_options if plan is not None else process_group_options()
    owned_group = (
        process.pid
        if plan is not None and options.get("start_new_session") is True
        else None
    )
    if owned_group is not None:
        _signal_known_process_group(owned_group, signal.SIGTERM)
    elif process.poll() is not None:
        return
    elif options.get("start_new_session") and _signal_process_group(
        process.pid, signal.SIGTERM
    ):
        pass
    else:
        process.terminate()
    if process.poll() is None:
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            pass
    group_alive = _wait_for_process_group_sync(owned_group, timeout_seconds)
    if process.poll() is None or group_alive:
        if owned_group is not None:
            if _SIGKILL is None:
                raise ProcessTreeUnavailable("POSIX hard-kill signal is unavailable")
            _signal_known_process_group(owned_group, _SIGKILL)
        elif (
            process.poll() is None
            and options.get("start_new_session")
            and _SIGKILL is not None
            and _signal_process_group(process.pid, _SIGKILL)
        ):
            pass
        elif process.poll() is None:
            process.kill()
        if process.poll() is None:
            process.wait(timeout=timeout_seconds)
        group_alive = _wait_for_process_group_sync(owned_group, timeout_seconds)
    if process.poll() is None or group_alive:
        raise ProcessTreeTerminationError(
            "POSIX process-tree cleanup could not be confirmed"
        )


def _terminate_windows_process_tree_sync(
    process: subprocess.Popen[Any],
    *,
    taskkill_path: str,
    timeout_seconds: float,
) -> None:
    # Keep the Popen handle owner strongly referenced until taskkill has
    # completed, the root has been reaped, and cleanup has been classified.
    identity_owner = process
    if identity_owner.poll() is not None:
        raise ProcessTreeTerminationError(
            "managed root already exited; descendant cleanup is unconfirmed"
        )
    failure: str | None = None
    try:
        completed = subprocess.run(
            [taskkill_path, "/PID", str(identity_owner.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout_seconds,
            env=build_scrubbed_environment(),
        )
    except subprocess.TimeoutExpired:
        failure = "taskkill timed out"
    except OSError as exc:
        failure = f"taskkill could not execute ({type(exc).__name__})"
    else:
        if completed.returncode != 0:
            failure = f"taskkill exited with status {completed.returncode}"

    if failure is not None:
        _best_effort_sync_root_kill(identity_owner, timeout_seconds)
        raise ProcessTreeTerminationError(
            f"Windows descendant cleanup could not be confirmed: {failure}"
        )
    try:
        identity_owner.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        _best_effort_sync_root_kill(identity_owner, timeout_seconds)
        raise ProcessTreeTerminationError(
            "Windows descendant cleanup could not be confirmed: "
            "managed root did not exit"
        )
    except OSError as exc:
        _best_effort_sync_root_kill(identity_owner, timeout_seconds)
        raise ProcessTreeTerminationError(
            "Windows descendant cleanup could not be confirmed: "
            "managed root could not be reaped"
        ) from exc


def _best_effort_sync_root_kill(
    process: subprocess.Popen[Any],
    timeout_seconds: float,
) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass
    try:
        process.wait(timeout=timeout_seconds)
    except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
        pass


def _signal_process_group(pid: int, signum: int) -> bool:
    """Signal one POSIX process group when the runtime exposes killpg."""

    if _KILLPG is None:
        return False
    try:
        _KILLPG(pid, signum)
    except (OSError, ProcessLookupError):
        return False
    return True


def _signal_posix_processes(
    root: int,
    descendants: list[int],
    signum: int,
    *,
    owned_group: int | None = None,
) -> None:
    getpgrp = getattr(os, "getpgrp", None)
    getpgid = getattr(os, "getpgid", None)
    killpg = getattr(os, "killpg", None)
    if getpgrp is None or getpgid is None or killpg is None:
        return
    own_group = getpgrp()
    groups: set[int] = set()
    individual: list[int] = []
    if owned_group is not None:
        _signal_known_process_group(owned_group, signum)
    for pid in [root, *descendants]:
        try:
            group = getpgid(pid)
        except (OSError, TypeError, ValueError):
            continue
        if group == owned_group:
            continue
        if group == own_group:
            individual.append(pid)
        else:
            groups.add(group)
    for group in groups:
        try:
            killpg(group, signum)
        except ProcessLookupError:
            pass
    for pid in reversed(individual):
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass


def _signal_known_process_group(group: int, signum: int) -> None:
    killpg = getattr(os, "killpg", None)
    if killpg is None:
        raise ProcessTreeUnavailable("POSIX process-group signaling is unavailable")
    try:
        killpg(group, signum)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        raise ProcessTreeTerminationError(
            "POSIX process-group signaling was denied by the operating system"
        ) from exc


def _process_group_exists(group: int | None) -> bool:
    if group is None:
        return False
    killpg = getattr(os, "killpg", None)
    if killpg is None:
        raise ProcessTreeUnavailable("POSIX process-group signaling is unavailable")
    try:
        killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_for_process_group(group: int | None, timeout: float) -> bool:
    if group is None:
        return True
    deadline = asyncio.get_running_loop().time() + timeout
    while _process_group_exists(group):
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def _wait_for_process_group_sync(group: int | None, timeout: float) -> bool:
    """Return whether the group still exists after waiting up to ``timeout``."""

    if group is None:
        return False
    deadline = time.monotonic() + timeout
    while _process_group_exists(group):
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.01)
    return False


def _descendant_pids(
    root: int,
    *,
    workspace_root: str | Path | None = None,
) -> list[int]:
    parents: dict[int, list[int]] = {}
    proc = Path("/proc")
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = (entry / "status").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            pid = ppid = None
            for line in status.splitlines():
                if line.startswith("Pid:"):
                    pid = int(line.split()[1])
                elif line.startswith("PPid:"):
                    ppid = int(line.split()[1])
            if pid is not None and ppid is not None:
                parents.setdefault(ppid, []).append(pid)
    else:
        workspace = Path(workspace_root or Path.cwd()).resolve()
        ps = resolve_host_executable("ps", workspace_root=workspace, cwd=workspace)
        if ps is None:
            completed = None
        else:
            try:
                completed = subprocess.run(
                    [ps, "-axo", "pid=,ppid="],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=2,
                    env=build_scrubbed_environment(),
                )
            except (OSError, subprocess.TimeoutExpired):
                completed = None
        for line in completed.stdout.splitlines() if completed is not None else ():
            fields = line.split()
            if len(fields) == 2 and all(field.isdigit() for field in fields):
                pid, ppid = (int(field) for field in fields)
                parents.setdefault(ppid, []).append(pid)

    descendants: list[int] = []
    pending = list(parents.get(root, ()))
    while pending:
        pid = pending.pop()
        descendants.append(pid)
        pending.extend(parents.get(pid, ()))
    return descendants


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_for_pids(pids: list[int], timeout: float) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while any(_pid_exists(pid) for pid in pids):
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return True


async def _wait_for_returncode(
    process: asyncio.subprocess.Process, timeout: float
) -> bool:
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        pass
    deadline = asyncio.get_running_loop().time() + timeout
    while process.returncode is None and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    return process.returncode is not None


async def communicate_process(
    process: asyncio.subprocess.Process,
    *,
    input_data: bytes | None = None,
    stream_callback: ProcessStreamCallback | None = None,
    max_output_bytes: int | None = None,
    max_drain_bytes: int | None = None,
    process_tree_plan: ProcessTreePlan | None = None,
) -> tuple[bytes, bytes]:
    """Drain pipes without relying on a racy subprocess waiter notification."""

    async def write_stdin() -> None:
        if process.stdin is None:
            return
        primary_error: BaseException | None = None
        try:
            if input_data is not None:
                process.stdin.write(input_data)
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            try:
                process.stdin.close()
                try:
                    await process.stdin.wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            except BaseException as cleanup_error:
                if primary_error is None:
                    raise
                primary_error.add_note(
                    "subprocess stdin cleanup failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )

    async def stop_after_capture_limit() -> bool:
        if process.returncode is None:
            deadline = (
                asyncio.get_running_loop().time()
                + OUTPUT_LIMIT_NATURAL_EXIT_GRACE_SECONDS
            )
            while (
                process.returncode is None
                and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.005)
        if process.returncode is not None and process_tree_plan is None:
            return False
        await terminate_process_tree(process, plan=process_tree_plan)
        return True

    async def wait_for_returncode() -> None:
        # Threaded child watchers can lose a waiter's wakeup in PID namespaces
        # even after the transport records the exit code. Polling avoids that race.
        while process.returncode is None:
            await asyncio.sleep(0.01)


    return await collect_process_streams(
        process.stdout, process.stderr, wait_for_returncode=wait_for_returncode,
        write_stdin=write_stdin, stop_after_capture_limit=stop_after_capture_limit,
        stream_callback=stream_callback, max_output_bytes=max_output_bytes,
        max_drain_bytes=max_drain_bytes,
    )


class ProcessPipeReader(Protocol):
    async def read(self, n: int, /) -> bytes: ...


async def collect_process_streams(
    stdout: ProcessPipeReader | None,
    stderr: ProcessPipeReader | None,
    *,
    wait_for_returncode: Callable[[], Coroutine[Any, Any, None]],
    write_stdin: Callable[[], Coroutine[Any, Any, None]],
    stop_after_capture_limit: Callable[[], Coroutine[Any, Any, bool]],
    stream_callback: ProcessStreamCallback | None = None,
    max_output_bytes: int | None = None,
    max_drain_bytes: int | None = None,
) -> tuple[bytes, bytes]:
    """Capture bounded output and keep the chosen owner's stop semantics."""

    if max_output_bytes is not None and max_output_bytes < 1:
        raise ValueError("max_output_bytes must be positive")
    if max_drain_bytes is not None and (
        max_output_bytes is None or max_drain_bytes < max_output_bytes
    ):
        raise ValueError("max_drain_bytes must be at least max_output_bytes")
    output_limit_exceeded = False
    captured_total = 0
    read_total = 0
    process_tree_interrupted = False

    termination_started = False

    async def terminate_after_output_limit() -> None:
        nonlocal termination_started, process_tree_interrupted
        if termination_started:
            return
        termination_started = True
        try:
            process_tree_interrupted = await stop_after_capture_limit()
        except ProcessTreeError as exc:
            raise ProcessOutputLimitExceeded(
                f"subprocess output exceeded {max_output_bytes} bytes",
                cleanup_error=exc,
                interrupted=True,
            ) from exc

    async def read_stream(
        stream: ProcessPipeReader | None,
        stream_name: str,
    ) -> bytes:
        nonlocal captured_total, output_limit_exceeded, read_total
        if stream is None:
            return b""
        chunks: list[bytes] = []
        decoder = (
            codecs.getincrementaldecoder("utf-8")("replace")
            if stream_callback is not None
            else None
        )
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            read_total += len(chunk)
            if max_output_bytes is None or captured_total < max_output_bytes:
                remaining = (
                    len(chunk)
                    if max_output_bytes is None
                    else max_output_bytes - captured_total
                )
                chunks.append(chunk[:remaining])
                captured_total += min(len(chunk), remaining)
            if max_output_bytes is not None and read_total > max_output_bytes:
                output_limit_exceeded = True
                if max_drain_bytes is None or read_total > max_drain_bytes:
                    await terminate_after_output_limit()
            if stream_callback is not None and decoder is not None:
                try:
                    text = decoder.decode(chunk)
                    if text:
                        stream_callback(stream_name, text)
                except Exception:
                    # Rendering and observer failures must never kill user commands.
                    pass
        if stream_callback is not None and decoder is not None:
            trailing = decoder.decode(b"", final=True)
            if trailing:
                try:
                    stream_callback(stream_name, trailing)
                except Exception:
                    pass
        return b"".join(chunks)

    tasks = [
        asyncio.create_task(read_stream(stdout, "stdout")),
        asyncio.create_task(read_stream(stderr, "stderr")),
        asyncio.create_task(write_stdin()),
        asyncio.create_task(wait_for_returncode()),
    ]
    try:
        gathered = await asyncio.gather(*tasks)
    except BaseException as primary_error:
        for task in tasks:
            if not task.done():
                task.cancel()
        async def settle_children() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)

        cleanup = asyncio.create_task(
            settle_children(),
            name="ash-subprocess-pipe-cleanup",
        )
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                if cleanup.done():
                    continue
                interrupted = True
                current = asyncio.current_task()
                if current is not None:
                    current.uncancel()
            except BaseException as cleanup_error:
                primary_error.add_note(
                    "subprocess pipe cleanup failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )
                break
        if interrupted and not isinstance(primary_error, asyncio.CancelledError):
            cancellation = asyncio.CancelledError()
            cancellation.add_note(
                "subprocess communication failed before pipe cleanup was cancelled"
            )
            raise cancellation from primary_error
        raise
    stdout_bytes, stderr_bytes, _, _ = gathered
    if not isinstance(stdout_bytes, bytes) or not isinstance(stderr_bytes, bytes):
        raise RuntimeError("subprocess stream reader returned invalid data")
    if output_limit_exceeded:
        raise ProcessOutputLimitExceeded(
            f"subprocess output exceeded {max_output_bytes} bytes",
            stdout=stdout_bytes,
            stderr=stderr_bytes,
            interrupted=process_tree_interrupted,
        )
    return stdout_bytes, stderr_bytes
