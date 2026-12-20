"""Owned noninteractive Windows processes with no shell or PID-based cleanup.

A Job Object provides process ownership, not filesystem or network isolation. This
primitive is not wired to the Windows CLI or to an isolation backend.
"""

from __future__ import annotations

import ctypes as c
import math
import ntpath
import os
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cache
from typing import Any, TypeGuard


_DWORD, _BOOL, _HANDLE, _SIZE = c.c_uint32, c.c_int32, c.c_void_p, c.c_size_t
_INVALID_HANDLE = c.c_void_p(-1).value
_WAIT_TIMEOUT = 0x102
_KILL_ON_JOB_CLOSE = 0x2000
_JOB_LIST = 0x0002000D
_HANDLE_LIST = 0x00020002
_START_FLAGS = 0x00080000 | 0x00000400 | 0x00000004 | 0x08000000
_CANCEL_EXIT = 1
_ERROR_NO_TOKEN = 1008
_TOKEN_QUERY = 8
_TOKEN_ELEVATION = 20


class WindowsJobError(OSError):
    """A Windows process or its owned job could not be acquired or settled."""


class WindowsJobSettlementUnconfirmed(WindowsJobError):
    """A termination request or the subsequent job observation is unconfirmed."""


@dataclass(frozen=True)
class WindowsJobObservation:
    """The held root signaled and the job reported this active-process count.

    The count is aggregate job accounting, not a wait on individual
    descendant handles or a theorem about cleanup wall-clock duration.
    """

    root_exit_code: int
    root_signaled: bool
    active_processes: int


class _BasicLimits(c.Structure):
    _fields_ = [
        ("per_process_time", c.c_int64), ("per_job_time", c.c_int64), ("flags", _DWORD),
        ("min_working_set", _SIZE), ("max_working_set", _SIZE), ("active_limit", _DWORD),
        ("affinity", _SIZE), ("priority", _DWORD), ("scheduling_class", _DWORD),
    ]


class _IoCounters(c.Structure):
    _fields_ = [
        (name, c.c_uint64) for name in ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")
    ]


class _ExtendedLimits(c.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io", _IoCounters),
        ("process_memory_limit", _SIZE), ("job_memory_limit", _SIZE),
        ("peak_process_memory", _SIZE), ("peak_job_memory", _SIZE),
    ]


class _Accounting(c.Structure):
    _fields_ = [
        ("total_user", c.c_int64), ("total_kernel", c.c_int64),
        ("period_user", c.c_int64), ("period_kernel", c.c_int64),
        ("page_faults", _DWORD), ("total", _DWORD), ("active", _DWORD), ("terminated", _DWORD),
    ]


class _StartupInfo(c.Structure):
    _fields_ = [
        ("size", _DWORD), ("reserved", _HANDLE), ("desktop", _HANDLE), ("title", _HANDLE),
        *((name, _DWORD) for name in ("x", "y", "width", "height", "cols", "rows", "fill", "flags")),
        ("show", c.c_uint16), ("reserved_size", c.c_uint16), ("reserved_data", _HANDLE),
        ("stdin", _HANDLE), ("stdout", _HANDLE), ("stderr", _HANDLE),
    ]


class _StartupInfoEx(c.Structure):
    _fields_ = [("info", _StartupInfo), ("attributes", _HANDLE)]


class _ProcessInformation(c.Structure):
    _fields_ = [("process", _HANDLE), ("thread", _HANDLE), ("pid", _DWORD), ("tid", _DWORD)]


class _SecurityAttributes(c.Structure):
    _fields_ = [("size", _DWORD), ("descriptor", _HANDLE), ("inherit", _BOOL)]


def _api(kernel: Any, name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(kernel, name)
    function.argtypes, function.restype = arguments, result
    return function


def _last_failure(action: str) -> WindowsJobError:
    return WindowsJobError(f"Windows Job Object {action} failed ({getattr(c, 'get_last_error')()})")


def _require(result: int, action: str) -> None:
    if not result:
        raise _last_failure(action)


def _valid_handle(value: int | None) -> TypeGuard[int]:
    return value not in (None, 0, _INVALID_HANDLE)


class _WindowsJobApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise WindowsJobError("native Windows Job Objects are unavailable")
        load = getattr(c, "WinDLL")
        options = {"use_last_error": True, "winmode": 0x800}
        kernel = load("kernel32", **options)
        security = load("advapi32", **options)
        h, d, b, z, p = _HANDLE, _DWORD, _BOOL, _SIZE, c.POINTER
        self._process = _api(kernel, "GetCurrentProcess", h)
        self._thread = _api(kernel, "GetCurrentThread", h)
        self._open_process_token = _api(security, "OpenProcessToken", b, h, d, p(h))
        self._open_thread_token = _api(security, "OpenThreadToken", b, h, d, b, p(h))
        self._token_info = _api(security, "GetTokenInformation", b, h, d, h, d, p(d))
        self._create_job = _api(kernel, "CreateJobObjectW", h, h, c.c_wchar_p)
        self._set_job = _api(kernel, "SetInformationJobObject", b, h, c.c_int, h, d)
        self._query_job = _api(kernel, "QueryInformationJobObject", b, h, c.c_int, h, d, p(d))
        self._is_member = _api(kernel, "IsProcessInJob", b, h, h, p(b))
        self._kill_job = _api(kernel, "TerminateJobObject", b, h, d)
        self._kill_process = _api(kernel, "TerminateProcess", b, h, d)
        self._wait = _api(kernel, "WaitForSingleObject", d, h, d)
        self._exit_code = _api(kernel, "GetExitCodeProcess", b, h, p(d))
        self._close = _api(kernel, "CloseHandle", b, h)
        self._init_attributes = _api(kernel, "InitializeProcThreadAttributeList", b, h, d, d, p(z))
        self._update_attribute = _api(kernel, "UpdateProcThreadAttribute", b, h, d, z, h, z, h, p(z))
        self._delete_attributes = _api(kernel, "DeleteProcThreadAttributeList", None, h)
        self._create = _api(
            kernel, "CreateProcessW", b, c.c_wchar_p, h, h, h, b, d, h, c.c_wchar_p,
            p(_StartupInfoEx), p(_ProcessInformation),
        )
        self._file = _api(kernel, "CreateFileW", h, c.c_wchar_p, d, d, p(_SecurityAttributes), d, d, h)
        self._file_type = _api(kernel, "GetFileType", d, h)
        self._handle_information = _api(kernel, "GetHandleInformation", b, h, p(d))
        self._resume = _api(kernel, "ResumeThread", d, h)

    def require_no_thread_token(self) -> None:
        token = _HANDLE()
        # CreateProcessW uses the primary token, not a potentially restricted
        # thread caller. Refuse an impersonating caller before dispatch.
        if self._open_thread_token(self._thread(), _TOKEN_QUERY, False, c.byref(token)):
            handle = token.value
            if _valid_handle(handle):
                self.close(handle)
            raise WindowsJobError("Windows Job Object launch does not support thread impersonation")
        if getattr(c, "get_last_error")() != _ERROR_NO_TOKEN or token.value is not None:
            raise WindowsJobError("Windows Job Object launch could not verify the current thread token")

    def require_primary_caller(self) -> None:
        self.require_no_thread_token()
        token = _HANDLE()
        _require(
            self._open_process_token(self._process(), _TOKEN_QUERY, c.byref(token)),
            "caller token query",
        )
        handle = token.value
        if not _valid_handle(handle):
            raise WindowsJobError("Windows Job Object launch could not verify the primary token")
        try:
            elevated, length = _DWORD(), _DWORD()
            _require(self._token_info(
                token, _TOKEN_ELEVATION, c.byref(elevated), c.sizeof(elevated), c.byref(length),
            ), "caller elevation query")
            if length.value != c.sizeof(elevated) or elevated.value != 0:
                raise WindowsJobError("Windows Job Object launch requires an unelevated primary token")
        finally:
            self.close(handle)

    def create_job(self) -> int:
        job = self._create_job(None, None)
        if not _valid_handle(job):
            raise _last_failure("creation")
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = _KILL_ON_JOB_CLOSE  # No breakaway flags.
            _require(self._set_job(job, 9, c.byref(limits), c.sizeof(limits)), "kill-on-close setup")
        except BaseException as original:
            _finish((lambda: self.close(job),), primary=original)
            raise
        return job

    def _null(self, *, readable: bool, owned: ExitStack) -> int:
        attributes = _SecurityAttributes(c.sizeof(_SecurityAttributes), None, True)
        handle = self._file("NUL", 0x80000000 if readable else 0x40000000, 3, c.byref(attributes), 3, 0, None)
        if not _valid_handle(handle):
            raise _last_failure("standard stream setup")
        owned.callback(self.close, handle)
        flags = _DWORD()
        _require(self._handle_information(handle, c.byref(flags)), "standard stream verification")
        if self._file_type(handle) != 2 or flags.value & 1 != 1:
            raise WindowsJobError("Windows Job Object requires an inheritable character-device stream")
        return handle

    def create_suspended(
        self, job: int, executable: str, command_line: str, cwd: str, environment: str,
        process: _ProcessInformation,
    ) -> None:
        # The caller owns the output structure before this call; even teardown
        # failure after CreateProcess cannot hide the suspended child handles.
        with ExitStack() as owned:
            incoming = self._null(readable=True, owned=owned)
            outgoing = self._null(readable=False, owned=owned)
            size = _SIZE()
            if self._init_attributes(None, 2, 0, c.byref(size)):
                raise WindowsJobError("unexpected Windows startup attribute sizing result")
            if getattr(c, "get_last_error")() != 122 or not 0 < size.value < 65536:
                raise _last_failure("startup attribute sizing")
            attributes = c.create_string_buffer(size.value)
            _require(self._init_attributes(attributes, 2, 0, c.byref(size)), "startup attribute initialization")
            owned.callback(self._delete_attributes, attributes)
            jobs, handles = (_HANDLE * 1)(job), (_HANDLE * 2)(incoming, outgoing)
            _require(self._update_attribute(
                attributes, 0, _JOB_LIST, jobs, c.sizeof(jobs), None, None,
            ), "atomic job assignment")
            _require(self._update_attribute(
                attributes, 0, _HANDLE_LIST, handles, c.sizeof(handles), None, None,
            ), "standard stream allowlist")
            startup = _StartupInfoEx()
            startup.info.size = c.sizeof(startup)
            startup.info.flags = 0x100  # STARTF_USESTDHANDLES
            startup.info.stdin, startup.info.stdout, startup.info.stderr = incoming, outgoing, outgoing
            startup.attributes = c.addressof(attributes)
            args, env = c.create_unicode_buffer(command_line), c.create_unicode_buffer(environment)
            self.require_no_thread_token()
            _require(self._create(
                executable, args, None, None, True, _START_FLAGS, env, cwd,
                c.byref(startup), c.byref(process),
            ), "suspended process creation")

    def verify_member(self, process: int, job: int) -> None:
        member = _BOOL()
        _require(self._is_member(process, job, c.byref(member)), "process membership query")
        if not member.value:
            raise WindowsJobError("Windows process is not a member of its owned job")

    def resume(self, thread: int) -> None:
        previous = self._resume(thread)
        if previous == 0xFFFFFFFF:
            raise _last_failure("process resume")
        if previous != 1:
            raise WindowsJobError("Windows process did not have the expected single suspension")

    def active(self, job: int) -> int:
        counts = _Accounting()
        _require(self._query_job(job, 1, c.byref(counts), c.sizeof(counts), None), "active-process query")
        return counts.active

    def root_exited(self, process: int, milliseconds: int = 0) -> bool:
        answer = self._wait(process, milliseconds)
        if answer not in (0, _WAIT_TIMEOUT):
            raise _last_failure("process wait")
        return answer == 0

    def exit_code(self, process: int) -> int:
        result = _DWORD()
        _require(self._exit_code(process, c.byref(result)), "exit-code query")
        return result.value

    def stop_job(self, job: int) -> None:
        _require(self._kill_job(job, _CANCEL_EXIT), "termination")

    def stop_unresumed_root(self, process: int) -> None:
        if not self.root_exited(process):
            _require(self._kill_process(process, _CANCEL_EXIT), "unresumed-root termination")
        if not self.root_exited(process, 1000):
            raise WindowsJobError("unresumed Windows process could not be confirmed stopped")

    def close(self, handle: int) -> None:
        _require(self._close(handle), "handle close")


@cache
def _windows_job_api() -> _WindowsJobApi:
    return _WindowsJobApi()


def _finish(actions: Sequence[Callable[[], None]], *, primary: BaseException | None = None) -> None:
    """Run every owned cleanup without replacing a primary exception."""
    first: BaseException | None = None
    for action in actions:
        try:
            action()
        except BaseException as error:
            earlier = primary if primary is not None else first
            if earlier is None:
                first = error
            elif isinstance(error, WindowsJobSettlementUnconfirmed):
                earlier.add_note("Windows job cancellation settlement is unconfirmed; job close is not confirmation")
            else:
                earlier.add_note(f"Additional Windows owned-process cleanup failed: {type(error).__name__}")
    if first is not None:
        raise first


def _bounded_seconds(seconds: float) -> float:
    if not math.isfinite(seconds) or not 0 < seconds <= 600:
        raise ValueError("Windows job timeout must be positive and at most 600 seconds")
    return seconds


def _ordinary_local_path(value: str) -> bool:
    drive, tail = ntpath.splitdrive(value)
    return (
        len(drive) == 2 and drive[0].isascii() and drive[0].isalpha() and drive[1] == ":"
        and tail.startswith("\\") and "\x00" not in value and ntpath.normpath(value) == value
    )


def _environment_block(environment: Mapping[str, str]) -> str:
    names: set[str] = set()
    entries = []
    for key, value in environment.items():
        normalized = key.casefold()
        if not key or "=" in key or "\x00" in key + value or normalized in names:
            raise ValueError("Windows child environment is invalid or ambiguous")
        names.add(normalized)
        entries.append(f"{key}={value}")
    if "systemroot" not in names:
        raise ValueError("Windows child environment must explicitly include SystemRoot")
    # create_unicode_buffer adds the second terminating NUL.
    return "\x00".join(sorted(entries, key=str.casefold)) + "\x00"


class WindowsOwnedJobProcess:
    """One root handle and an owned noninherited job; use only in its context."""

    def __init__(self, api: _WindowsJobApi, job: int, process: int, pid: int) -> None:
        self._api, self._job, self._process, self.pid = api, job, process, pid
        self._termination_requested = False

    def wait(self, timeout: float) -> WindowsJobObservation:
        """Observe a signaled root and zero job accounting with bounded polling."""
        if self._job == 0:
            raise WindowsJobError("Windows owned job is already closed")
        deadline = time.monotonic() + _bounded_seconds(timeout)
        while True:
            active = self._api.active(self._job)
            if active == 0 and self._api.root_exited(self._process):
                return WindowsJobObservation(self._api.exit_code(self._process), True, active)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Windows job empty-accounting/root-exit observation was not confirmed")
            time.sleep(min(0.025, remaining))

    def terminate(self, timeout: float) -> WindowsJobObservation:
        """Request job termination once, then try to observe the root and count."""
        _bounded_seconds(timeout)
        if self._job == 0:
            raise WindowsJobError("Windows owned job is already closed")
        try:
            if not self._termination_requested and self._api.active(self._job):
                self._termination_requested = True
                self._api.stop_job(self._job)
            return self.wait(timeout)
        except OSError as error:
            raise WindowsJobSettlementUnconfirmed(
                "Windows job cancellation settlement is unconfirmed"
            ) from error

    def _close(self, timeout: float) -> None:
        if self._job == 0:
            return
        job, process = self._job, self._process
        try:
            self.terminate(timeout)
        except BaseException as original:
            # Last-handle close asks Windows to kill job members; it never
            # supplies completion evidence when the preceding observation failed.
            _finish((lambda: self._api.close(job), lambda: self._api.close(process)), primary=original)
            raise
        else:
            _finish((lambda: self._api.close(job), lambda: self._api.close(process)))
        finally:
            self._job = self._process = 0


@contextmanager
def open_windows_owned_job_process(
    executable: str,
    arguments: Sequence[str],
    *,
    cwd: str,
    environment: Mapping[str, str],
    cleanup_timeout: float = 2.0,
) -> Iterator[WindowsOwnedJobProcess]:
    """Launch a trusted executable with NUL stdio and owned process lifetime.

    The caller establishes executable/cwd safety and supplies a sanitized
    environment. This does not isolate filesystem/network access or invoke
    a shell implicitly. It uses bounded blocking waits; callers on an event
    loop must arrange cancellation-safe worker handoff and must not access
    the owner concurrently with context teardown. Polling has a deadline;
    Windows kernel calls themselves do not provide a wall-clock cleanup
    guarantee. The caller must retain a
    stable token; an elevated or impersonating caller is refused, rather
    than letting CreateProcessW switch to an unexpected authority.
    """

    _bounded_seconds(cleanup_timeout)
    if not _ordinary_local_path(executable) or not executable.lower().endswith(".exe"):
        raise ValueError("Windows Job Object launch requires an absolute local executable")
    if not _ordinary_local_path(cwd) or any("\x00" in argument for argument in arguments):
        raise ValueError("Windows Job Object launch has invalid cwd or arguments")
    command = subprocess.list2cmdline([executable, *arguments])
    block = _environment_block(environment)
    api = _windows_job_api()
    api.require_primary_caller()
    job = api.create_job()
    process = _ProcessInformation()
    owner = None
    try:
        api.create_suspended(job, executable, command, cwd, block, process)
        if not _valid_handle(process.process) or not _valid_handle(process.thread) or not process.pid:
            raise WindowsJobError("Windows Job Object startup returned incomplete process ownership")
        api.verify_member(process.process, job)
        owner = WindowsOwnedJobProcess(api, job, process.process, process.pid)
        api.resume(process.thread)
        thread, process.thread = process.thread, None
        api.close(thread)
        yield owner
    except BaseException as original:
        actions = []
        if _valid_handle(process.thread):
            actions.append(lambda: api.close(process.thread))
        if owner is not None:
            actions.append(lambda: owner._close(cleanup_timeout))
        else:
            if _valid_handle(process.process):
                # No resume was allowed before membership was verified.
                actions.extend((lambda: api.stop_unresumed_root(process.process), lambda: api.close(process.process)))
            actions.append(lambda: api.close(job))
        _finish(actions, primary=original)
        raise
    else:
        owner._close(cleanup_timeout)
