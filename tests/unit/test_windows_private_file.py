"""Exclusive-empty private-file contract before Windows runtime integration."""

from __future__ import annotations

import ctypes
import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from ash.safety import windows_anchored_read as read
from ash.safety import windows_private_file as private


_PARENT = read.WindowsStorageIdentity(7, b"p" * 16)
_CHILD = read.WindowsStorageIdentity(7, b"f" * 16)
_DIR = read._HandleInfo(_PARENT, True, False, False, False, 1)
_FILE = read._HandleInfo(_CHILD, False, False, False, False, 1)
_SECURITY = private._PrivateSecurity(111, 222, 333)


class _FakeApi:
    def __init__(self, *, directory=_DIR, child=_FILE, failure: OSError | None = None) -> None:
        self.directory, self.child, self.failure = directory, child, failure
        self.storage = self
        self.calls: list[tuple[str, object]] = []
        self.entered = False

    @contextmanager
    def private_security(self):
        self.entered = True
        self.calls.append(("subject", True))
        try:
            yield _SECURITY
        finally:
            self.entered = False
            self.calls.append(("subject", False))

    def info(self, handle):
        assert self.entered
        self.calls.append(("handle", handle))
        return self.directory if handle == 11 else self.child

    def require_local_ntfs(self, handle):
        self.calls.append(("local-ntfs", handle))

    def require_owner(self, handle, owner):
        self.calls.append(("owner", (handle, owner)))

    def create_relative(self, handle, name, security):
        self.calls.append(("new-file", (handle, name, security)))
        if isinstance(self.failure, FileExistsError):
            raise self.failure
        return 22

    def verify_file(self, handle, security):
        self.calls.append(("private-acl-empty", (handle, security)))
        if self.failure is not None:
            raise self.failure

    def close(self, handle):
        self.calls.append(("close", handle))


def test_new_private_handle_is_verified_and_scope_owns_only_that_handle(monkeypatch):
    api = _FakeApi()
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)
    with private.create_empty_private_windows_child(11, "fixture-β.bin", directory_identity=_PARENT) as result:
        assert result == 22
        assert api.calls == [
            ("subject", True),
            ("handle", 11),
            ("local-ntfs", 11),
            ("owner", (11, _SECURITY.user)),
            ("new-file", (11, "fixture-β.bin".encode("utf-16-le"), _SECURITY)),
            ("handle", 22),
            ("private-acl-empty", (22, _SECURITY)),
            ("handle", 11),
        ]
    assert api.calls[-2:] == [("close", 22), ("subject", False)]


@pytest.mark.parametrize("info", [
    replace(_DIR, identity=_CHILD), replace(_DIR, directory=False),
    replace(_DIR, reparse=True), replace(_DIR, inheritable=True),
])
def test_unverified_parent_does_not_create(monkeypatch, info):
    api = _FakeApi(directory=info)
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)
    with pytest.raises(OSError, match="could not be verified"):
        with private.create_empty_private_windows_child(11, "fixture.bin", directory_identity=_PARENT):
            pytest.fail("unsafe root yielded a private file")
    assert api.calls == [("subject", True), ("handle", 11), ("subject", False)]


@pytest.mark.parametrize("problem", ["collision", "bad ACL", "cross-volume", "reparse"])
def test_failure_has_no_retry_no_handout_and_closes_only_owned_handle(monkeypatch, problem):
    child = _FILE
    failure = None
    if problem == "collision":
        failure = FileExistsError("already exists")
    elif problem == "bad ACL":
        failure = OSError("invalid private ACL")
    elif problem == "cross-volume":
        child = replace(_FILE, identity=read.WindowsStorageIdentity(8, b"f" * 16))
    elif problem == "reparse":
        child = replace(_FILE, reparse=True)
    api = _FakeApi(child=child, failure=failure)
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)
    with pytest.raises(OSError):
        with private.create_empty_private_windows_child(11, "fixture.bin", directory_identity=_PARENT):
            pytest.fail("unverified file escaped the API")
    assert [operation for operation, _ in api.calls].count("new-file") == 1
    assert [call for call in api.calls if call[0] == "close"] == (
        [] if problem == "collision" else [("close", 22)]
    )


@pytest.mark.parametrize("owner, control, acl", [
    (False, 0x1004, [("owner", 0, 0, 0x1F01FF), ("system", 0, 0, 0x1F01FF)]),
    (True, 0x04, [("owner", 0, 0, 0x1F01FF), ("system", 0, 0, 0x1F01FF)]),
    (True, 0x1004, [("unexpected", 0, 0, 0x1F01FF), ("system", 0, 0, 0x1F01FF)]),
    (True, 0x1004, [("owner", 0, 0x10, 0x1F01FF), ("system", 0, 0, 0x1F01FF)]),
])
def test_wrong_owner_or_dacl_is_refused(owner, control, acl):
    with pytest.raises(OSError, match="owner or ACL"):
        private._check_private_dacl(user_owns_file=owner, control=control, entries=acl)
    private._check_private_dacl(user_owns_file=True, control=0x1004,
                               entries=[("system", 0, 0, 0x1F01FF), ("owner", 0, 0, 0x1F01FF)])


def test_create_native_uses_only_supported_exclusive_regular_flags(monkeypatch):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    checks = []

    def create(out, access, attributes, status, allocation, flags, share, disposition, options, ea, ea_size):
        assert checks == ["thread"]
        oa = ctypes.cast(attributes, ctypes.POINTER(read._ObjectAttributes)).contents
        value = oa.object_name.contents
        assert (oa.root_directory, oa.attributes, oa.security_descriptor) == (11, 0x40, 333)
        assert ctypes.string_at(value.buffer, value.length) == b"f\x00"
        assert (access, allocation, flags, share, disposition, options, ea, ea_size) == (
            0x120080, None, 0x80, 3, 2, 0x00200060, None, 0,
        )
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        ctypes.cast(status, ctypes.POINTER(read._IoStatusBlock)).contents.information = 2
        return 0

    monkeypatch.setattr(api, "require_no_thread_token", lambda: checks.append("thread"))
    monkeypatch.setattr(api, "_nt_create", create, raising=False)
    assert api.create_relative(11, b"f\x00", _SECURITY) == 22
    assert checks == ["thread"]


def test_native_collision_is_file_exists_and_not_another_open(monkeypatch):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    calls = []

    def collision(*arguments):
        calls.append(arguments[7])
        return private._STATUS_OBJECT_NAME_COLLISION

    monkeypatch.setattr(api, "require_no_thread_token", lambda: None)
    monkeypatch.setattr(api, "_nt_create", collision, raising=False)
    with pytest.raises(FileExistsError):
        api.create_relative(11, b"f\x00", _SECURITY)
    assert calls == [2]


def test_elevated_native_token_is_closed_before_any_user_or_create_query(monkeypatch):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    closed = []

    def open_token(process, access, output):
        assert (process, access) == (77, 8)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        return 1

    def info(token, category, output, size, returned):
        assert (token.value, category, size) == (22, 20, 4)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_uint32)).contents.value = 1
        ctypes.cast(returned, ctypes.POINTER(ctypes.c_uint32)).contents.value = 4
        return 1

    class Storage:
        close = staticmethod(closed.append)

    checks = []
    monkeypatch.setattr(api, "require_no_thread_token", lambda: checks.append("thread"))
    monkeypatch.setattr(api, "storage", Storage(), raising=False)
    monkeypatch.setattr(api, "_process", lambda: 77, raising=False)
    monkeypatch.setattr(api, "_open_token", open_token, raising=False)
    monkeypatch.setattr(api, "_token_info", info, raising=False)
    with pytest.raises(OSError, match="requires an unelevated token"):
        with api.private_security():
            pytest.fail("elevated token was accepted")
    assert closed == [22]
    assert checks == ["thread"]


@pytest.mark.parametrize(("returned", "error", "out", "message", "closed"), [
    (False, 1008, None, None, []),
    (False, 5, None, "could not be verified", []),
    (False, 1008, 22, "could not be verified", []),
    (True, 0, 22, "does not support thread impersonation", [22]),
    (True, 0, None, "does not support thread impersonation", []),
])
def test_only_explicit_absence_of_thread_token_is_accepted(monkeypatch, returned, error, out, message, closed):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    closed_handles = []

    def open_thread_token(thread, access, as_self, output):
        assert (thread, access, as_self) == (77, 8, False)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = out
        return returned

    class Storage:
        close = staticmethod(closed_handles.append)

    monkeypatch.setattr(api, "storage", Storage(), raising=False)
    monkeypatch.setattr(api, "_thread", lambda: 77, raising=False)
    monkeypatch.setattr(api, "_open_thread_token", open_thread_token, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    if message is None:
        api.require_no_thread_token()
    else:
        with pytest.raises(OSError, match=message):
            api.require_no_thread_token()
    assert closed_handles == closed


def test_token_ambiguity_never_reaches_kernel_create(monkeypatch):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)

    def refused():
        raise OSError("unknown effective thread token")

    monkeypatch.setattr(api, "require_no_thread_token", refused)
    monkeypatch.setattr(api, "_nt_create", lambda *_: pytest.fail("kernel create dispatched"), raising=False)
    with pytest.raises(OSError, match="unknown effective thread token"):
        api.create_relative(11, b"f\x00", _SECURITY)


@pytest.mark.skipif(os.name == "nt", reason="non-Windows boundary")
def test_non_windows_host_refuses_private_creation():
    with pytest.raises(OSError, match="is unavailable"):
        with private.create_empty_private_windows_child(11, "fixture.bin", directory_identity=_PARENT):
            pytest.fail("unavailable platform created a native private file")


@pytest.mark.parametrize("completion", [1, 2, 3, "interrupted"])
def test_native_lock_open_if_has_one_handle_owner(monkeypatch, completion):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    observed: list[tuple[int, ...]] = []
    closed: list[int] = []

    def open_lock(out, access, attrs, status, allocation, flags, share, disposition, options, ea, size):
        parent = ctypes.cast(attrs, ctypes.POINTER(read._ObjectAttributes)).contents
        leaf = parent.object_name.contents
        assert (parent.root_directory, parent.attributes, parent.security_descriptor) == (11, 0x40, 333)
        assert ctypes.string_at(leaf.buffer, leaf.length) == ".sessions.db.ash-lock".encode("utf-16-le")
        assert (allocation, ea, size) == (None, None, 0)
        observed.append((access, flags, share, disposition, options))
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        if completion == "interrupted":
            raise KeyboardInterrupt("injected interruption after native output")
        ctypes.cast(status, ctypes.POINTER(read._IoStatusBlock)).contents.information = completion
        return 0

    admission = []
    monkeypatch.setattr(api, "require_no_thread_token", lambda: admission.append("thread"))
    monkeypatch.setattr(api, "_nt_create", open_lock, raising=False)
    monkeypatch.setattr(api, "storage", SimpleNamespace(close=closed.append), raising=False)
    leaf = ".sessions.db.ash-lock".encode("utf-16-le")
    if completion in (3, "interrupted"):
        error = KeyboardInterrupt if completion == "interrupted" else OSError
        with pytest.raises(error):
            with api.open_coordination_lock_relative(11, leaf, _SECURITY):
                pytest.fail("unsettled native open yielded a handle")
    else:
        with api.open_coordination_lock_relative(11, leaf, _SECURITY) as handle:
            assert handle == 22
            assert closed == []
    assert admission == ["thread"]
    assert observed == [(0x120089, 0x80, 1, 3, 0x00200060)]
    assert closed == [22]


@pytest.mark.parametrize("case", ["pass", "bad-name", "bad-acl", "foreign", "reparse", "consumer"])
def test_coordination_lock_borrows_only_verified_handle(monkeypatch, case):
    class Api(_FakeApi):
        @contextmanager
        def open_coordination_lock_relative(self, directory, leaf, security):
            assert (directory, leaf, security) == (11, ".sessions.db.ash-lock".encode("utf-16-le"), _SECURITY)
            self.calls.append(("open-if", directory))
            try:
                yield 22
            finally:
                self.close(22)

    info = _FILE
    if case == "foreign":
        info = replace(_FILE, identity=read.WindowsStorageIdentity(27, b"f" * 16))
    elif case == "reparse":
        info = replace(_FILE, reparse=True)
    api = Api(child=info, failure=OSError("bad ACL") if case == "bad-acl" else None)
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)
    name = "unrelated.bin" if case == "bad-name" else ".sessions.db.ash-lock"

    def inspect():
        with private.open_private_windows_database_lock(11, name, directory_identity=_PARENT) as handle:
            assert handle == 22
            assert ("private-acl-empty", (22, _SECURITY)) in api.calls
            assert ("close", 22) not in api.calls
            if case == "consumer":
                raise KeyboardInterrupt("injected consumer interruption")

    if case == "pass":
        inspect()
    else:
        error = {"bad-name": ValueError, "consumer": KeyboardInterrupt}.get(case, OSError)
        with pytest.raises(error):
            inspect()
    assert [call for call in api.calls if call[0] == "close"] == (
        [] if case == "bad-name" else [("close", 22)]
    )
    if case == "bad-name":
        assert api.calls == []


@pytest.mark.parametrize(("create", "completion"), [
    (False, "opened"), (False, "missing"), (False, "created"),
    (True, "opened"), (True, "created"), (True, "interrupted"),
])
def test_main_open_native_slot_is_nontruncating_and_compatible_with_sqlite_writers(
    monkeypatch, create, completion,
):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    opened = []
    closed = []
    admission = []
    interrupt = KeyboardInterrupt("injected after the owned slot receives the native handle")

    def open_main(out, access, attrs, status, allocation, flags, share, disposition, options, ea, size):
        parent = ctypes.cast(attrs, ctypes.POINTER(read._ObjectAttributes)).contents
        leaf = parent.object_name.contents
        assert (parent.root_directory, parent.attributes, parent.security_descriptor) == (
            11, 0, 333 if create else None,
        )
        assert ctypes.string_at(leaf.buffer, leaf.length) == "sessions-β.db".encode("utf-16-le")
        assert (allocation, ea, size) == (None, None, 0)
        assert admission == ["thread"]
        opened.append((access, flags, share, disposition, options))
        if completion == "missing":
            return ctypes.c_int32(0xC0000034).value  # STATUS_OBJECT_NAME_NOT_FOUND
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        if completion == "interrupted":
            raise interrupt
        ctypes.cast(status, ctypes.POINTER(read._IoStatusBlock)).contents.information = (
            2 if completion == "created" else 1
        )
        return 0

    monkeypatch.setattr(api, "require_no_thread_token", lambda: admission.append("thread"))
    monkeypatch.setattr(api, "_nt_create", open_main, raising=False)
    monkeypatch.setattr(api, "_dos_error", lambda _status: 2, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: FileNotFoundError(code, "missing"), raising=False)
    monkeypatch.setattr(api, "storage", SimpleNamespace(close=closed.append), raising=False)

    def borrow():
        with api.open_database_relative(
            11, "sessions-β.db".encode("utf-16-le"), _SECURITY, create=create,
        ) as handle:
            assert handle == 22 and closed == []
            return handle

    if completion == "missing":
        with pytest.raises(FileNotFoundError):
            borrow()
    elif completion == "interrupted":
        with pytest.raises(KeyboardInterrupt) as error:
            borrow()
        assert error.value is interrupt
    elif completion == "created" and not create:
        with pytest.raises(OSError, match="did not open synchronously"):
            borrow()
    else:
        assert borrow() == 22
    assert opened == [(0x120089, 0x80, 0x03, 3 if create else 1, 0x00200060)]
    assert closed == ([] if completion == "missing" else [22])


@pytest.mark.parametrize("case", [
    "nonempty", "empty", "parent-path", "parent-acl", "parent-post",
    "main-case-only", "main-acl", "hard-link", "foreign-volume", "reparse", "invalid-size", "consumer",
])
def test_main_file_metadata_and_lifetime_are_bound_to_the_verified_actual_handle(monkeypatch, case):
    expected = PureWindowsPath(r"C:\Ash-fixture\sessions-β.db")
    interrupt = KeyboardInterrupt("consumer interrupted while main HANDLE still owned")

    class Api(_FakeApi):
        parent_checks = 0

        def local_ntfs_path(self, handle):
            if handle == 11:
                self.parent_checks += 1
                if case == "parent-path" or (case == "parent-post" and self.parent_checks == 2):
                    return PureWindowsPath(r"C:\Other-fixture")
                return expected.parent
            assert handle == 22
            return expected.with_name("Sessions-β.db") if case == "main-case-only" else expected

        def verify_protected_acl(self, handle, security, *, entry_flags=0):
            assert security == _SECURITY
            self.calls.append(("acl", (handle, entry_flags)))
            if (handle, case) in {(11, "parent-acl"), (22, "main-acl")}:
                raise OSError("failed required private ACL")

        @contextmanager
        def open_database_relative(self, handle, leaf, security, *, create):
            assert (handle, leaf, security, create) == (
                11, expected.name.encode("utf-16-le"), _SECURITY, case == "empty",
            )
            self.calls.append(("main-open", True))
            try:
                yield 22
            finally:
                self.close(22)

        def _query_as(self, handle, info_type, structure):
            assert (handle, info_type, structure) == (22, read._FILE_STANDARD_INFO, read._FileStandardInfo)
            assert ("acl", (22, 0)) in self.calls
            value = read._FileStandardInfo()
            value.end_of_file = {"empty": 0, "invalid-size": -1}.get(case, 4096)
            return value

    changed = {
        "foreign-volume": replace(_FILE, identity=read.WindowsStorageIdentity(8, b"f" * 16)),
        "reparse": replace(_FILE, reparse=True),
        "hard-link": replace(_FILE, link_count=2),
    }
    api = Api(child=changed.get(case, _FILE))
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)

    def inspect():
        with private.pin_private_windows_database_main(
            11, directory_identity=_PARENT, expected_path=expected, create=case == "empty",
        ) as pinned:
            assert pinned == private.WindowsPinnedDatabaseFile(
                22, _CHILD, 0 if case == "empty" else 4096,
            )
            assert not any(name == "close" for name, _ in api.calls)
            assert [event for event in api.calls if event[0] == "acl"] == [
                ("acl", (11, 0x03)), ("acl", (22, 0)), ("acl", (11, 0x03)),
            ]
            if case == "consumer":
                raise interrupt

    if case in {"empty", "nonempty"}:
        inspect()
    elif case == "consumer":
        with pytest.raises(KeyboardInterrupt) as error:
            inspect()
        assert error.value is interrupt
    else:
        with pytest.raises(OSError):
            inspect()
    relevant = [call for call in api.calls if call[0] in {"main-open", "close"}]
    assert relevant == ([] if case in {"parent-path", "parent-acl"} else [
        ("main-open", True), ("close", 22),
    ])


@pytest.mark.parametrize("path", [
    r"C:sessions.db", r"\\Server\Share\sessions.db", r"C:\fixture\NUL.db",
])
def test_main_file_rejects_unsupported_names_before_loading_windows_api(monkeypatch, path):
    monkeypatch.setattr(private, "_windows_private_api", lambda: pytest.fail("opened unsupported path"))
    with pytest.raises(ValueError):
        with private.pin_private_windows_database_main(
            11, directory_identity=_PARENT, expected_path=PureWindowsPath(path),
        ):
            pytest.fail("unsupported path was accepted")


@pytest.mark.parametrize(("ntstatus", "writes_output", "missing"), [
    (0, True, False), (0xC0000034, False, True), (0xC0000034, True, False),
    (0xC000003A, False, False), (0xC0000022, False, False),
])
def test_sidecar_native_probe_never_creates_or_collapses_other_failures_into_missing(
    monkeypatch, ntstatus, writes_output, missing,
):
    api = private._WindowsPrivateFileApi.__new__(private._WindowsPrivateFileApi)
    observed = []
    closed = []

    def open_existing(out, access, attributes, status, allocation, flags, share, disposition, options, ea, size):
        root = ctypes.cast(attributes, ctypes.POINTER(read._ObjectAttributes)).contents
        leaf = root.object_name.contents
        assert (root.root_directory, root.attributes, root.security_descriptor) == (11, 0, None)
        assert ctypes.string_at(leaf.buffer, leaf.length) == "session.db-journal".encode("utf-16-le")
        assert (allocation, ea, size) == (None, None, 0)
        observed.append((access, flags, share, disposition, options))
        if writes_output:
            ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        ctypes.cast(status, ctypes.POINTER(read._IoStatusBlock)).contents.information = 1
        return ctypes.c_int32(ntstatus).value

    monkeypatch.setattr(api, "require_no_thread_token", lambda: None)
    monkeypatch.setattr(api, "_nt_create", open_existing, raising=False)
    monkeypatch.setattr(api, "_dos_error", lambda code: ctypes.c_uint32(code).value, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "ordinary native error"), raising=False)
    monkeypatch.setattr(api, "storage", SimpleNamespace(close=closed.append), raising=False)

    def probe():
        with api.open_database_sidecar_relative(11, "session.db-journal".encode("utf-16-le"), _SECURITY) as handle:
            assert handle == 22 and closed == []

    if ntstatus:
        with pytest.raises(OSError) as error:
            probe()
        assert isinstance(error.value, private._MissingDatabaseSidecar) is missing
    else:
        probe()
    assert observed == [(0x120080, 0x80, 0x07, 1, 0x00200060)]
    assert closed == ([22] if writes_output else [])


@pytest.mark.parametrize(("control", "flags", "outsider", "valid"), [
    (0x0404, 0x10, False, True), (0x1404, 0x10, False, False),
    (0x0404, 0x00, False, False), (0x0404, 0x18, False, False),
    (0x0404, 0x10, True, False),
])
def test_expected_sqlite_sidecar_acl_is_effective_and_private(control, flags, outsider, valid):
    entries = [
        ("owner", 0, flags, 0x1F01FF),
        ("unexpected" if outsider else "system", 0, flags, 0x1F01FF),
    ]
    if valid:
        private._check_private_dacl(
            user_owns_file=True, control=control, entries=entries, inherited_sidecar=True,
        )
    else:
        with pytest.raises(OSError, match="private file owner or ACL"):
            private._check_private_dacl(
                user_owns_file=True, control=control, entries=entries, inherited_sidecar=True,
            )


@pytest.mark.parametrize("case", [
    "all", "all-missing", "no-journal", "main-drift", "main-post-drift", "acl",
    "hard-link", "reparse", "same-as-main", "case-only", "other-error", "unsafe-parent",
])
def test_stock_sidecar_admission_has_no_mutation_or_live_sidecar_handles(monkeypatch, case):
    expected = PureWindowsPath(r"C:\Ash-fixture\sessions.db")
    snapshot = private.WindowsPinnedDatabaseFile(22, _CHILD, 4096)
    paths = dict(zip((30, 31, 32), (
        expected.with_name(expected.name + suffix) for suffix in ("-journal", "-wal", "-shm")
    ), strict=True))
    sequence = []
    held = set()

    class Api(_FakeApi):
        main_checks = 0

        def local_ntfs_path(self, handle):
            if handle == 11:
                return expected.parent
            if handle == 22:
                return expected
            assert handle in held
            if handle == 30 and case == "case-only":
                return expected.with_name("Sessions.db-journal")
            return paths[handle]

        def info(self, handle):
            if handle == 11:
                return replace(_DIR, reparse=case == "unsafe-parent")
            if handle == 22:
                self.main_checks += 1
                if case == "main-drift" or (case == "main-post-drift" and self.main_checks == 2):
                    return replace(_FILE, identity=read.WindowsStorageIdentity(7, b"m" * 16))
                return _FILE
            assert handle in held
            if handle == 30 and case == "same-as-main":
                return _FILE
            return replace(
                _FILE,
                identity=read.WindowsStorageIdentity(7, bytes((handle,)) * 16),
                link_count=2 if case == "hard-link" and handle == 30 else 1,
                reparse=case == "reparse" and handle == 30,
            )

        def verify_protected_acl(self, handle, security, *, entry_flags=0):
            assert handle in {11, 22} and security == _SECURITY
            assert entry_flags == (3 if handle == 11 else 0)

        def verify_inherited_sidecar_acl(self, handle, security):
            assert held == {handle} and security == _SECURITY
            if handle == 30 and case == "acl":
                raise OSError("unexpected sidecar ACL")

        @contextmanager
        def open_database_sidecar_relative(self, handle, leaf, security):
            assert (handle, security, held) == (11, _SECURITY, set())
            exact = next(key for key, path in paths.items() if path.name.encode("utf-16-le") == leaf)
            sequence.append(("observe", exact))
            if case == "all-missing" or (case == "no-journal" and exact == 30):
                raise private._MissingDatabaseSidecar()
            if case == "other-error":
                raise FileNotFoundError("not the exact native absent classification")
            held.add(exact)
            try:
                yield exact
            finally:
                held.remove(exact)
                sequence.append(("close", exact))

    api = Api()
    monkeypatch.setattr(private, "_windows_private_api", lambda: api)

    def inspect():
        return private.inspect_private_windows_database_sidecars(
            11, directory_identity=_PARENT, database=snapshot, expected_path=expected,
        )

    success = {
        "all": ("-journal", "-wal", "-shm"),
        "all-missing": (),
        "no-journal": ("-wal", "-shm"),
    }
    if case in success:
        assert inspect() == success[case]
    else:
        with pytest.raises(OSError):
            inspect()
    assert held == set()
    checked = [handle for action, handle in sequence if action == "observe"]
    closed = [handle for action, handle in sequence if action == "close"]
    assert checked == (
        [30, 31, 32] if case in {*success, "main-post-drift"}
        else [] if case in {"main-drift", "unsafe-parent"} else [30]
    )
    assert closed == (
        checked[1:] if case == "no-journal"
        else [] if case in {"all-missing", "other-error"} else checked
    )
