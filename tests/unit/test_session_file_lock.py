"""Session lock lifetime and precise Win32 result handling."""

from __future__ import annotations

import ctypes
import errno
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ash.core.session import SessionStorageError, SessionStore
from ash.safety import session_file_lock
from ash.safety.anchored_fs import AnchoredDirectory


@pytest.mark.skipif(os.name not in {"posix", "nt"}, reason="needs a native file-lock API")
def test_session_lock_excludes_another_process_until_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "session.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    release = None
    child = """
import os
import sys
from ash.safety.session_file_lock import close_session_lock_file, try_lock_session_file

descriptor = os.open(sys.argv[1], os.O_RDWR)
release = None
try:
    release = try_lock_session_file(descriptor)
    print("acquired" if release is not None else "busy")
finally:
    close_session_lock_file(descriptor, release)
"""

    def attempt() -> str:
        return subprocess.run(
            [sys.executable, "-B", "-c", child, str(lock_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()

    try:
        release = session_file_lock.try_lock_session_file(descriptor)
        assert release is not None
        assert attempt() == "busy"
    finally:
        session_file_lock.close_session_lock_file(descriptor, release)

    assert attempt() == "acquired"
    assert lock_path.read_bytes() == b""


@pytest.mark.skipif(os.name != "posix", reason="requires the anchored session store")
def test_session_lock_identity_failure_releases_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(project_path=str(tmp_path))
    original = AnchoredDirectory.same_entry
    rejected: list[int] = []

    def refuse_first_lock(parent: AnchoredDirectory, name: str, descriptor: int) -> bool:
        if ".session-" in name and not rejected:
            assert original(parent, name, descriptor)
            rejected.append(descriptor)
            return False
        return original(parent, name, descriptor)

    monkeypatch.setattr(AnchoredDirectory, "same_entry", refuse_first_lock)
    with pytest.raises(SessionStorageError, match="changed while it was being acquired"):
        store.acquire_session_runtime_lease(session.session_id)
    assert len(rejected) == 1
    with pytest.raises(OSError):
        os.fstat(rejected[0])

    lease = store.acquire_session_runtime_lease(session.session_id)
    lease.close()
    lease.close()


@pytest.mark.parametrize("exclusive", [True, False])
@pytest.mark.parametrize("error", [None, 33, 5, 997])
def test_win32_only_lock_violation_means_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int | None, exclusive: bool,
) -> None:
    calls: list[tuple[str, tuple[int, ...]]] = []
    handle = 123

    def record(kind, pointer, *arguments):
        overlapped = ctypes.cast(pointer, ctypes.POINTER(session_file_lock._Overlapped))
        assert (
            overlapped.contents.internal,
            overlapped.contents.internal_high,
            overlapped.contents.offset,
            overlapped.contents.offset_high,
            overlapped.contents.event,
        ) == (0, 0, 0, 0, None)
        calls.append((kind, arguments))

    def lock(h, flags, reserved, low, high, pointer):
        record("lock", pointer, h, flags, reserved, low, high)
        return error is None

    def unlock(h, reserved, low, high, pointer):
        record("unlock", pointer, h, reserved, low, high)
        return True

    lock_file = tmp_path / "win32.lock"
    with lock_file.open("xb") as stream:
        fd = stream.fileno()

        def get_osfhandle(actual_fd):
            assert actual_fd == fd
            return handle

        monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=get_osfhandle))
        monkeypatch.setattr(session_file_lock, "_windows_lock_functions", lambda: (lock, unlock))
        monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
        monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "native error"), raising=False)
        if error is None:
            release = session_file_lock._try_windows_lock(fd, exclusive=exclusive)
            assert release is not None
            release()
        elif error == 33:
            assert session_file_lock._try_windows_lock(fd, exclusive=exclusive) is None
        else:
            with pytest.raises(OSError) as exc:
                session_file_lock._try_windows_lock(fd, exclusive=exclusive)
            assert exc.value.errno == error

    expected = [("lock", (handle, 3 if exclusive else 1, 0, 1, 0))]
    if error is None:
        expected.append(("unlock", (handle, 0, 1, 0)))
    assert calls == expected


@pytest.mark.parametrize("case", ["success", "deadline", "hard_error"])
def test_win32_database_lock_waits_only_for_known_contention(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    now = 0.0
    attempts: list[tuple[int, bool]] = []
    sleeps: list[float] = []
    failure = OSError(errno.EACCES, "synthetic native refusal")

    def release() -> None:
        pass

    def try_lock(fd: int, *, exclusive: bool):
        attempts.append((fd, exclusive))
        if case == "hard_error":
            raise failure
        return release if case == "success" and len(attempts) == 2 else None

    def sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    monkeypatch.setattr(session_file_lock, "_try_windows_lock", try_lock)
    monkeypatch.setattr(session_file_lock, "_WINDOWS_COORDINATION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(
        session_file_lock, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep),
    )

    if case == "success":
        assert session_file_lock._wait_windows_database_lock(7, exclusive=False) is release
        assert attempts == [(7, False), (7, False)]
        assert sleeps == [0.025]
    else:
        with pytest.raises(OSError) as exc:
            session_file_lock._wait_windows_database_lock(7, exclusive=True)
        if case == "deadline":
            assert exc.value.errno == errno.ETIMEDOUT
            assert attempts == [(7, True), (7, True)]
            assert sleeps == [0.025, 0.025]
        else:
            assert exc.value is failure
            assert attempts == [(7, True)]
            assert sleeps == []


def test_session_lock_close_still_closes_descriptor_on_unlock_error(tmp_path: Path) -> None:
    path = tmp_path / "session.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    failure = OSError("unlock failure")
    calls = 0

    def release() -> None:
        nonlocal calls
        calls += 1
        assert os.fstat(descriptor).st_size == 0
        raise failure

    with pytest.raises(OSError) as exc:
        session_file_lock.close_session_lock_file(descriptor, release)
    assert exc.value is failure
    assert calls == 1
    with pytest.raises(OSError):
        os.fstat(descriptor)
