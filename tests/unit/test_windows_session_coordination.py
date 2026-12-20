"""Exercise the SessionStore lock boundary without running Windows or opening a runtime."""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from ash.core import session, windows_session_coordination as windows
from ash.safety.windows_anchored_read import WindowsStorageIdentity

_PATH = r"C:\Ash-fixture\sessions.db"
_ROOT = windows.WindowsSessionCoordinationDirectory(11, WindowsStorageIdentity(7, b"a" * 16))


class _NativeCalls:
    def __init__(self, monkeypatch, *, failure: str | None = None):
        self.calls = []
        self.failure = failure
        self.verifications = 0
        self.interruption = KeyboardInterrupt("synthetic native unlock interruption")
        monkeypatch.setattr(windows, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(windows, "retain_pinned_windows_directory", self.retain_parent)
        monkeypatch.setattr(windows, "verify_private_windows_database_directory", self.verify)
        monkeypatch.setattr(windows, "open_private_windows_database_lock", self.open)
        monkeypatch.setattr(windows, "lock_windows_session_database_handle", self.lock)
        monkeypatch.setattr(session, "os", SimpleNamespace(name="nt"))

    @contextmanager
    def retain_parent(self, handle, *, directory_identity):
        assert (handle, directory_identity) == (11, _ROOT.identity)
        self.calls.append(("retain", 33))
        try:
            yield 33
        finally:
            self.calls.append(("close-parent", 33))

    def verify(self, handle, *, directory_identity, expected_path):
        assert (handle, directory_identity, expected_path) == (
            33, _ROOT.identity, PureWindowsPath(_PATH).parent,
        )
        self.verifications += 1
        self.calls.append(("verify", self.verifications))
        if self.failure == f"verify-{self.verifications}":
            raise OSError("synthetic parent custody refusal")

    @contextmanager
    def open(self, handle, name, *, directory_identity):
        assert (handle, name, directory_identity) == (33, ".sessions.db.ash-lock", _ROOT.identity)
        self.calls.append(("open", 22))
        try:
            yield 22
        finally:
            self.calls.append(("close", 22))

    def lock(self, handle, *, exclusive):
        assert handle == 22
        self.calls.append(("lock", exclusive))
        if self.failure == "lock":
            raise TimeoutError("synthetic contention deadline")

        def unlock():
            self.calls.append(("unlock", 22))
            if self.failure == "unlock":
                raise OSError("synthetic unlock failure")
            if self.failure == "unlock-interrupt":
                raise self.interruption

        return unlock


@pytest.mark.parametrize("exclusive", [False, True])
def test_real_session_coordinator_retains_borrowed_handle_until_release(monkeypatch, exclusive):
    native = _NativeCalls(monkeypatch)
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=exclusive, parent=_ROOT)
    assert native.calls == [("retain", 33), ("verify", 1), ("open", 22), ("verify", 2), ("lock", exclusive), ("verify", 3)]
    release()
    release()
    assert native.calls[-3:] == [("unlock", 22), ("close", 22), ("close-parent", 33)]
    assert native.calls.count(("close", 22)) == 1


@pytest.mark.parametrize("failure, expected", [
    ("verify-1", [("verify", 1)]),
    ("verify-2", [("verify", 1), ("open", 22), ("verify", 2), ("close", 22)]),
    ("lock", [("verify", 1), ("open", 22), ("verify", 2), ("lock", False), ("close", 22)]),
    ("verify-3", [("verify", 1), ("open", 22), ("verify", 2), ("lock", False), ("verify", 3), ("unlock", 22), ("close", 22)]),
    ("unlock", [("verify", 1), ("open", 22), ("verify", 2), ("lock", False), ("verify", 3), ("unlock", 22), ("close", 22)]),
])
def test_native_coordination_refusal_does_not_leak_the_session_reservation(monkeypatch, failure, expected):
    native = _NativeCalls(monkeypatch, failure=failure)
    if failure == "unlock":
        release = session._acquire_database_coordination_from_parent(_PATH, exclusive=False, parent=_ROOT)
        with pytest.raises(session.SessionStorageError, match="Could not release"):
            release()
    else:
        with pytest.raises(OSError, match="synthetic"):
            session._acquire_database_coordination_from_parent(_PATH, exclusive=False, parent=_ROOT)
    assert native.calls == [("retain", 33), *expected, ("close-parent", 33)]

    native.failure = None
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=True, parent=_ROOT)
    release()
    assert native.calls[-5] == ("lock", True)
    assert native.calls[-4][0] == "verify"
    assert native.calls[-3:] == [("unlock", 22), ("close", 22), ("close-parent", 33)]


def test_session_coordinator_closes_the_native_owner_if_caller_is_interrupted_at_handoff(monkeypatch):
    native = _NativeCalls(monkeypatch)
    submitted_error = KeyboardInterrupt("synthetic interruption after native acquire")

    class InterruptedLease(windows.WindowsSessionFileLease):
        def acquire(self):
            super().acquire()
            raise submitted_error

    with monkeypatch.context() as patch:
        patch.setattr(session, "WindowsSessionFileLease", InterruptedLease)
        with pytest.raises(KeyboardInterrupt) as exc:
            session._acquire_database_coordination_from_parent(_PATH, exclusive=False, parent=_ROOT)
    assert exc.value is submitted_error
    assert native.calls[-5:] == [
        ("lock", False), ("verify", 3), ("unlock", 22), ("close", 22), ("close-parent", 33),
    ]
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=True, parent=_ROOT)
    release()


def test_duplicate_windows_and_posix_authority_refused_before_dispatch(monkeypatch):
    native = _NativeCalls(monkeypatch)
    with pytest.raises(session.SessionStorageError, match="Conflicting"):
        session._acquire_database_coordination(
            _PATH, exclusive=True, coordination_parent_descriptor=7, windows_directory=_ROOT,
        )
    assert native.calls == []


@pytest.mark.parametrize("case", ["exact", "wrong-path", "wrong-case", "wrong-identity", "weak-acl"])
def test_actual_private_directory_validator_matches_path_identity_and_inheritable_acl(monkeypatch, case):
    from ash.safety import windows_anchored_read as read
    from ash.safety import windows_private_file as private

    calls = []
    identity = _ROOT.identity

    @contextmanager
    def private_security():
        yield object()

    def info(handle):
        assert handle == 11
        calls.append("identity")
        observed = WindowsStorageIdentity(8, b"b" * 16) if case == "wrong-identity" else identity
        return read._HandleInfo(observed, True, False, False, False, 1)

    def final_path(handle):
        assert handle == 11
        calls.append("physical-path")
        names = {"wrong-path": r"C:\wrong-root", "wrong-case": r"C:\ash-fixture"}
        return PureWindowsPath(names.get(case, r"C:\Ash-fixture"))

    def verify_acl(handle, _security, *, entry_flags):
        assert handle == 11
        calls.append("inheritable-acl")
        ace_flags = 0 if case == "weak-acl" else 3
        private._check_private_dacl(
            user_owns_file=True, control=0x1004, entry_flags=entry_flags,
            entries=[("owner", 0, ace_flags, 0x1F01FF), ("system", 0, ace_flags, 0x1F01FF)],
        )

    api = SimpleNamespace(
        private_security=private_security, storage=SimpleNamespace(info=info),
        local_ntfs_path=final_path, verify_protected_acl=verify_acl,
    )
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)

    def verify():
        private.verify_private_windows_database_directory(
            11, directory_identity=identity, expected_path=PureWindowsPath(_PATH).parent,
        )

    if case == "exact":
        verify()
        assert calls == ["identity", "physical-path", "inheritable-acl", "identity"]
    else:
        with pytest.raises(OSError):
            verify()
        assert calls == {
            "wrong-path": ["identity", "physical-path"],
            "wrong-case": ["identity", "physical-path"],
            "wrong-identity": ["identity"],
            "weak-acl": ["identity", "physical-path", "inheritable-acl"],
        }[case]


@pytest.mark.parametrize("exclusive, flags", [(False, 1), (True, 3)])
def test_raw_windows_lock_uses_exact_borrowed_handle(monkeypatch, exclusive, flags):
    from ash.safety import session_file_lock as lock_api

    calls = []

    def lock(handle, actual_flags, reserved, low, high, _overlapped):
        calls.append(("lock", handle, actual_flags, reserved, low, high))
        return True

    def unlock(handle, reserved, low, high, _overlapped):
        calls.append(("unlock", handle, reserved, low, high))
        return True

    monkeypatch.setattr(lock_api, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(lock_api, "_windows_lock_functions", lambda: (lock, unlock))
    release = lock_api.lock_windows_session_database_handle(22, exclusive=exclusive)
    release()
    assert calls == [("lock", 22, flags, 0, 1, 0), ("unlock", 22, 0, 1, 0)]


def test_reentrant_reader_refuses_case_alias_maintenance_on_same_parent(monkeypatch):
    native = _NativeCalls(monkeypatch)
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=False, parent=_ROOT)
    try:
        alias = r"c:\ash-Fixture\SESSIONS.DB"
        with pytest.raises(session.SessionStorageError, match="current thread holds"):
            session._acquire_database_coordination_from_parent(alias, exclusive=True, parent=_ROOT)
        assert native.calls == [("retain", 33), ("verify", 1), ("open", 22), ("verify", 2), ("lock", False), ("verify", 3)]
    finally:
        release()


@pytest.mark.parametrize("interrupt", [False, True])
def test_native_directory_duplicate_is_owned_before_native_output(monkeypatch, interrupt):
    from ash.safety import windows_anchored_read as read

    api = read._WindowsReadApi.__new__(read._WindowsReadApi)
    closed = []

    def duplicate(source_process, reference, target_process, output, rights, inherit, flags):
        assert (source_process, reference, target_process, rights, inherit, flags) == (8, 11, 8, 0, False, 2)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = 33
        if interrupt:
            raise KeyboardInterrupt("synthetic cancellation after duplicate output")
        return 1

    monkeypatch.setattr(api, "_current_process", lambda: 8, raising=False)
    monkeypatch.setattr(api, "_duplicate", duplicate, raising=False)
    monkeypatch.setattr(api, "close", closed.append)
    if interrupt:
        with pytest.raises(KeyboardInterrupt, match="after duplicate output"):
            with api.own_reference_duplicate(11):
                pytest.fail("interrupted output was yielded")
    else:
        with api.own_reference_duplicate(11) as retained:
            assert retained == 33
            assert closed == []
    assert closed == [33]


def test_native_release_preserves_keyboard_interrupt_after_releasing_reservation(monkeypatch):
    native = _NativeCalls(monkeypatch, failure="unlock-interrupt")
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=False, parent=_ROOT)
    with pytest.raises(KeyboardInterrupt) as exc:
        release()
    assert exc.value is native.interruption
    assert native.calls[-3:] == [("unlock", 22), ("close", 22), ("close-parent", 33)]
    assert native.calls.count(("close", 22)) == 1
    assert native.calls.count(("close-parent", 33)) == 1

    native.failure = None
    release = session._acquire_database_coordination_from_parent(_PATH, exclusive=True, parent=_ROOT)
    assert native.calls[-2] == ("lock", True)
    release()
    assert native.calls[-3:] == [("unlock", 22), ("close", 22), ("close-parent", 33)]
