"""Session and database locks on already anchored, owned file descriptors."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import time
from collections.abc import Callable
from functools import cache
from typing import Any

try:
    import fcntl
except ImportError:  # Windows uses a native file-handle lock instead.
    fcntl = None  # type: ignore[assignment]


_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_ERROR_LOCK_VIOLATION = 33
_WINDOWS_COORDINATION_WAIT_SECONDS = 5.0
_WINDOWS_COORDINATION_POLL_SECONDS = 0.025


class _Overlapped(ctypes.Structure):
    _fields_ = (
        ("internal", ctypes.c_size_t),
        ("internal_high", ctypes.c_size_t),
        ("offset", ctypes.c_uint32),
        ("offset_high", ctypes.c_uint32),
        ("event", ctypes.c_void_p),
    )


@cache
def _windows_lock_functions() -> tuple[Any, Any]:
    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    lock = kernel32.LockFileEx
    unlock = kernel32.UnlockFileEx
    common = [
        ctypes.c_uint32,  # Reserved.
        ctypes.c_uint32,  # Low 32 bits of the byte-range length.
        ctypes.c_uint32,  # High 32 bits of the byte-range length.
        ctypes.POINTER(_Overlapped),
    ]
    lock.argtypes = [ctypes.c_void_p, ctypes.c_uint32, *common]
    unlock.argtypes = [ctypes.c_void_p, *common]
    lock.restype = unlock.restype = ctypes.c_int32
    return lock, unlock


def _try_windows_lock(
    descriptor: int, *, exclusive: bool = True,
) -> Callable[[], None] | None:
    import msvcrt

    if not stat.S_ISREG(os.fstat(descriptor).st_mode) or os.get_inheritable(descriptor):
        raise OSError(errno.EINVAL, "session lock needs a regular, non-inheritable handle")
    handle = getattr(msvcrt, "get_osfhandle")(descriptor)
    return _try_windows_handle_lock(handle, exclusive=exclusive)


def _try_windows_handle_lock(
    handle: int, *, exclusive: bool,
) -> Callable[[], None] | None:
    lock, unlock = _windows_lock_functions()
    # Reserve byte zero of the dedicated lock file, even when the file is empty.
    # Never submit pending overlapped I/O just to wait for another owner.
    flags = _LOCKFILE_FAIL_IMMEDIATELY
    if exclusive:
        flags |= _LOCKFILE_EXCLUSIVE_LOCK
    if not lock(handle, flags, 0, 1, 0, ctypes.byref(_Overlapped())):
        error = getattr(ctypes, "get_last_error")()
        if error == _ERROR_LOCK_VIOLATION:
            return None
        raise getattr(ctypes, "WinError")(error)

    def release() -> None:
        if not unlock(handle, 0, 1, 0, ctypes.byref(_Overlapped())):
            error = getattr(ctypes, "get_last_error")()
            raise getattr(ctypes, "WinError")(error)

    return release


def _release_on_close() -> None:
    # POSIX keeps the existing close-only flock lifetime.
    return None


def try_lock_session_file(descriptor: int) -> Callable[[], None] | None:
    """Return a release callback, or None only for an already-held lease.

    The caller supplies a synchronous, anchored descriptor to the dedicated
    lock file and retains ownership of its lifetime. This backend never opens
    or resolves a path; Windows namespace/ACL protection belongs to the opener.
    """

    if os.name == "nt":
        return _try_windows_lock(descriptor)
    if os.name != "posix" or fcntl is None:
        raise OSError(errno.ENOSYS, "session runtime locking is unavailable on this platform")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    return _release_on_close


def _wait_windows_database_lock(
    descriptor: int, *, exclusive: bool,
) -> Callable[[], None]:
    return _wait_windows_lock(lambda: _try_windows_lock(descriptor, exclusive=exclusive))


def lock_windows_session_database_handle(
    handle: int, *, exclusive: bool,
) -> Callable[[], None]:
    """Lock a borrowed dedicated HANDLE already verified by the Windows opener.

    The original owner must keep the non-inheritable synchronous handle live
    through unlock. This primitive has no ownership transfer or path fallback.
    """

    if os.name != "nt":
        raise OSError(errno.ENOSYS, "Windows database coordination locking is unavailable")
    return _wait_windows_lock(lambda: _try_windows_handle_lock(handle, exclusive=exclusive))


def _wait_windows_lock(
    attempt: Callable[[], Callable[[], None] | None],
) -> Callable[[], None]:
    deadline = time.monotonic() + _WINDOWS_COORDINATION_WAIT_SECONDS
    while time.monotonic() < deadline:
        release = attempt()
        if release is not None:
            return release
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, _WINDOWS_COORDINATION_POLL_SECONDS))
    raise OSError(errno.ETIMEDOUT, "session database coordination lock is busy")


def lock_session_database_file(
    descriptor: int, *, exclusive: bool,
) -> Callable[[], None]:
    """Acquire the separate shared/exclusive database coordination lock.

    The caller must own a new synchronous, non-inheritable descriptor with
    read or write access, already anchored to the dedicated coordination file.
    This does not open or approve a namespace. On Windows only lock contention
    is retried, bounded to a small wait; POSIX keeps its blocking flock.
    """

    if os.name == "nt":
        return _wait_windows_database_lock(descriptor, exclusive=exclusive)
    posix_lock = fcntl
    if os.name != "posix" or posix_lock is None:
        raise OSError(errno.ENOSYS, "session database coordination locking is unavailable")
    posix_lock.flock(descriptor, posix_lock.LOCK_EX if exclusive else posix_lock.LOCK_SH)

    def release() -> None:
        posix_lock.flock(descriptor, posix_lock.LOCK_UN)

    return release


def close_session_lock_file(
    descriptor: int,
    release: Callable[[], None] | None,
) -> None:
    """Release through the original handle before closing its descriptor."""

    try:
        if release is not None:
            release()
    finally:
        os.close(descriptor)
