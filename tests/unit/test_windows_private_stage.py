"""Real native NTFS private staging, never workspace publication."""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
from pathlib import Path, PureWindowsPath

import pytest

from ash.safety import windows_private_file as private
from ash.safety.windows_anchored_read import _bind

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows private staging")


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("descriptor", ctypes.c_void_p),
        ("inherit_handle", ctypes.c_int32),
    ]


@pytest.fixture
def private_directory(tmp_path):
    """Create only a synthetic directory with the exact owner/System ACL."""
    api = private._windows_private_api()
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True, winmode=0x800)
    create_dir = _bind(
        kernel, "CreateDirectoryW", ctypes.c_int32, ctypes.c_wchar_p,
        ctypes.POINTER(_SecurityAttributes),
    )
    create_file = _bind(
        kernel, "CreateFileW", ctypes.c_void_p, ctypes.c_wchar_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    )
    directory = tmp_path / "private-stage"
    with api.private_security() as security:
        sid_text = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        try:
            api._require_success(api._sid_text(security.user, ctypes.byref(sid_text)))
            sid = ctypes.wstring_at(sid_text)
            sddl = f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})"
            api._require_success(
                api._text_sd(sddl, 1, ctypes.byref(descriptor), None)
            )
            attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, 0)
            api._require_success(create_dir(str(directory), ctypes.byref(attrs)))
        finally:
            if descriptor.value:
                api._local_free(descriptor)
            if sid_text.value:
                api._local_free(sid_text)
    handle = create_file(
        str(directory), 0x00120089, 3, None, 3, 0x02200000, None
    )
    assert handle and handle != ctypes.c_void_p(-1).value
    try:
        identity = api.storage.info(handle).identity
        expected = PureWindowsPath(directory)
        private.verify_private_windows_database_directory(
            handle, directory_identity=identity, expected_path=expected
        )
        yield directory, handle, identity, expected
    finally:
        api.storage.close(handle)


def test_native_private_directory_create_reopen_and_stage(private_directory):
    directory, handle, identity, expected = private_directory
    target = expected / "session-data"
    with private.open_private_windows_directory(
        handle, "session-data", directory_identity=identity, expected_parent_path=expected,
    ) as created:
        assert created.created
        private.verify_private_windows_database_directory(
            created.handle, directory_identity=created.identity, expected_path=target,
        )
        staged = private.stage_private_windows_bytes(
            created.handle, "image.bin", b"private synthetic",
            directory_identity=created.identity, expected_parent_path=target,
        )
        assert staged.size == len(b"private synthetic")
        # A file created by a future SQLite VFS must inherit the exact private
        # owner/System entries, not merely pass the explicit stage DACL.
        inherited = directory / "session-data" / "inherited.bin"
        inherited.write_bytes(b"synthetic inherited data")
        api = private._windows_private_api()
        with api.private_security() as security:
            with api.open_database_sidecar_relative(
                created.handle, inherited.name.encode("utf-16-le"), security,
            ) as sidecar:
                api.verify_inherited_sidecar_acl(sidecar, security)
    with private.open_private_windows_directory(
        handle, "session-data", directory_identity=identity, expected_parent_path=expected,
    ) as reopened:
        assert not reopened.created and reopened.identity == created.identity
        with private.open_private_windows_directory(
            reopened.handle, "nested", directory_identity=reopened.identity,
            expected_parent_path=target,
        ) as nested:
            assert nested.created and nested.identity != reopened.identity
    assert (directory / "session-data" / "image.bin").read_bytes() == b"private synthetic"
    assert (directory / "session-data" / "nested").is_dir()


def test_native_private_directory_refuses_existing_unprotected_or_file(private_directory):
    directory, handle, identity, expected = private_directory
    weak = directory / "inherited"
    weak.mkdir()
    foreign = directory / "file"
    foreign.write_bytes(b"unchanged")
    for name in (weak.name, foreign.name):
        with pytest.raises(OSError):
            with private.open_private_windows_directory(
                handle, name, directory_identity=identity, expected_parent_path=expected,
            ):
                pytest.fail("existing unqualified entry must not be admitted")
    assert weak.is_dir() and foreign.read_bytes() == b"unchanged"


def test_native_private_directory_refuses_junction_and_wrong_parent(private_directory):
    directory, handle, identity, expected = private_directory
    outside = directory / "outside"
    outside.mkdir()
    junction = directory / "linked"
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    created = subprocess.run(
        [str(cmd), "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, timeout=10, check=False,
    )
    assert created.returncode == 0 and junction.is_junction()
    try:
        with pytest.raises(OSError):
            with private.open_private_windows_directory(
                handle, "linked", directory_identity=identity, expected_parent_path=expected,
            ):
                pytest.fail("junction must not qualify")
        with pytest.raises(OSError):
            with private.open_private_windows_directory(
                handle, "never-created", directory_identity=identity,
                expected_parent_path=expected / "wrong",
            ):
                pytest.fail("wrong parent must refuse before creation")
        assert not (directory / "never-created").exists()
        assert not list(outside.iterdir())
    finally:
        junction.rmdir()


def test_native_private_directory_uncertain_create_retains_entry(private_directory, monkeypatch):
    directory, handle, identity, expected = private_directory
    api = private._windows_private_api()
    original = api._open_relative_private

    def interrupt_after_actual_create(*args, **kwargs):
        original(*args, **kwargs)
        if kwargs["purpose"] is private._PrivateOpen.NEW_PRIVATE_DIRECTORY:
            raise OSError("synthetic error after native directory creation")

    with monkeypatch.context() as patch:
        patch.setattr(api, "_open_relative_private", interrupt_after_actual_create)
        with pytest.raises(private.WindowsPrivateDirectoryUncertain, match="entry may remain"):
            with private.open_private_windows_directory(
                handle, "uncertain", directory_identity=identity, expected_parent_path=expected,
            ):
                pytest.fail("uncertain creation must not yield a handle")
    assert (directory / "uncertain").is_dir()
    with private.open_private_windows_directory(
        handle, "uncertain", directory_identity=identity, expected_parent_path=expected,
    ) as reopened:
        assert not reopened.created


def test_native_coordinated_wal_commits_rolls_back_and_reopens(private_directory):
    import sqlite3
    from contextlib import contextmanager

    from ash.core.windows_session_coordination import (
        WindowsSessionCoordinationDirectory,
        WindowsSessionFileLease,
    )
    from ash.safety.session_file_lock import _try_windows_handle_lock
    from ash.sqlite_utils import configure_sqlite_journal_mode, preferred_sqlite_journal_mode

    @contextmanager
    def settle(close):
        primary = None
        try:
            yield
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                close()
            except BaseException:
                if primary is None:
                    raise
                primary.add_note("Synthetic WAL fixture cleanup also failed.")

    def query(connection, statement, parameters=()):
        cursor = connection.execute(statement, parameters)
        with settle(cursor.close):
            return cursor.fetchall()

    directory, handle, identity, expected = private_directory
    assert preferred_sqlite_journal_mode() == "WAL", "qualification needs a WAL-safe SQLite build"
    with private.open_private_windows_directory(
        handle, "wal-fixture", directory_identity=identity, expected_parent_path=expected,
    ) as child:
        assert child.created
        child_path = directory / "wal-fixture"
        child_expected = expected / "wal-fixture"
        name = "wal fixture #%.db"
        database_path = child_expected / name
        staged = private.stage_private_windows_bytes(
            child.handle, name, b"", directory_identity=child.identity,
            expected_parent_path=child_expected,
        )
        lock_name = f".{name}.ash-lock"
        lease = WindowsSessionFileLease(
            str(database_path), WindowsSessionCoordinationDirectory(child.handle, child.identity),
            exclusive=True,
        )

        def assert_lease_held():
            with private.open_private_windows_database_lock(
                child.handle, lock_name, directory_identity=child.identity,
            ) as competitor:
                release = _try_windows_handle_lock(competitor, exclusive=True)
                if release is not None:
                    release()
                    pytest.fail("WAL qualification lost its exclusive coordination lease")

        with settle(lease.close):
            lease.acquire()
            with private.pin_private_windows_database_main(
                child.handle, directory_identity=child.identity,
                expected_path=database_path, create=False,
            ) as pinned:
                assert pinned.identity == staged.identity and pinned.initial_size == staged.size == 0

                def observe_sidecars():
                    present = private.inspect_private_windows_database_sidecars(
                        child.handle, directory_identity=child.identity,
                        database=pinned, expected_path=database_path,
                    )
                    assert {entry.name for entry in child_path.iterdir()} == (
                        {name, lock_name} | {name + suffix for suffix in present}
                    )
                    assert_lease_held()
                    return present

                assert observe_sidecars() == ()
                uri = database_path.as_uri() + "?mode=rw"

                def verify_vfs_path(connection):
                    rows = query(connection, "PRAGMA database_list")
                    assert len(rows) == 1 and rows[0][:2] == (0, "main")
                    assert PureWindowsPath(rows[0][2]).parts == database_path.parts

                connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)
                with settle(connection.close):
                    verify_vfs_path(connection)
                    assert configure_sqlite_journal_mode(connection) == "WAL"
                    query(connection, "PRAGMA synchronous=NORMAL")
                    query(connection, "PRAGMA foreign_keys=ON")
                    query(connection, "PRAGMA trusted_schema=OFF")
                    assert query(connection, "PRAGMA foreign_keys") == [(1,)]
                    assert query(connection, "PRAGMA trusted_schema") == [(0,)]
                    query(connection, "BEGIN IMMEDIATE")
                    query(connection, "CREATE TABLE evidence (value TEXT NOT NULL)")
                    query(connection, "INSERT INTO evidence VALUES (?)", ("committed",))
                    query(connection, "COMMIT")
                    assert observe_sidecars() == ("-wal", "-shm")
                    query(connection, "BEGIN IMMEDIATE")
                    query(connection, "INSERT INTO evidence VALUES (?)", ("rolled-back",))
                    query(connection, "ROLLBACK")
                    assert observe_sidecars() == ("-wal", "-shm")
                observe_sidecars()
                reopened = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)
                with settle(reopened.close):
                    verify_vfs_path(reopened)
                    assert query(reopened, "PRAGMA journal_mode") == [("wal",)]
                    assert query(reopened, "SELECT value FROM evidence") == [("committed",)]
                    assert query(reopened, "PRAGMA quick_check(1)") == [("ok",)]
                    assert observe_sidecars() == ("-wal", "-shm")
                observe_sidecars()
        with private.open_private_windows_database_lock(
            child.handle, lock_name, directory_identity=child.identity,
        ) as competitor:
            release = _try_windows_handle_lock(competitor, exclusive=True)
            assert release is not None
            release()


def test_stage_private_bytes_creates_verified_exact_content(private_directory):
    directory, handle, identity, expected = private_directory
    payload = bytes(range(256)) * 8193
    result = private.stage_private_windows_bytes(
        handle, "staged.bin", payload, directory_identity=identity,
        expected_parent_path=expected,
    )
    actual = directory / "staged.bin"
    assert result.size == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.identity.volume_serial_number == identity.volume_serial_number
    assert result.identity != identity
    assert actual.read_bytes() == payload
    assert result.identity.file_id == actual.stat().st_ino.to_bytes(16, "little")

    with pytest.raises(FileExistsError):
        private.stage_private_windows_bytes(
            handle, "staged.bin", b"do not overwrite", directory_identity=identity,
            expected_parent_path=expected,
        )
    assert actual.read_bytes() == payload


def test_stage_private_bytes_preflight_has_no_effect(private_directory):
    directory, handle, identity, expected = private_directory
    with pytest.raises(ValueError, match="exceeds"):
        private.stage_private_windows_bytes(
            handle, "large.bin", b"x" * (16 * 1024 * 1024 + 1),
            directory_identity=identity, expected_parent_path=expected,
        )
    with pytest.raises(ValueError):
        private.stage_private_windows_bytes(
            handle, "bad:stream", b"x", directory_identity=identity,
            expected_parent_path=expected,
        )
    with pytest.raises(TypeError, match="immutable bytes"):
        private.stage_private_windows_bytes(
            handle, "mutable.bin", bytearray(b"x"), directory_identity=identity,
            expected_parent_path=expected,
        )
    with pytest.raises(OSError, match="parent path"):
        private.stage_private_windows_bytes(
            handle, "wrong-parent.bin", b"x", directory_identity=identity,
            expected_parent_path=expected.with_name("different-parent"),
        )
    assert list(directory.iterdir()) == []


def test_stage_refuses_actual_unprotected_directory_before_creating(private_directory):
    from ash.safety import windows_workspace_read as workspace_read

    directory, _, _, _ = private_directory
    inherited = directory / "unprotected"
    inherited.mkdir()
    api = workspace_read._workspace_read_api()
    child = api._create(str(inherited), 0x00120089, 3, None, 3, 0x02200000, None)
    assert child and child != workspace_read._INVALID_HANDLE
    try:
        identity = api.info(child).identity
        with pytest.raises(OSError, match="owner or ACL"):
            private.stage_private_windows_bytes(
                child, "must-not-exist.bin", b"data",
                directory_identity=identity, expected_parent_path=PureWindowsPath(inherited),
            )
        assert list(inherited.iterdir()) == []
    finally:
        api.close(child)


def test_empty_stage_has_exact_eof_and_hash(private_directory):
    directory, handle, identity, expected = private_directory
    result = private.stage_private_windows_bytes(
        handle, "empty.bin", b"", directory_identity=identity,
        expected_parent_path=expected,
    )
    assert result.size == 0 and result.sha256 == hashlib.sha256(b"").hexdigest()
    assert (directory / "empty.bin").read_bytes() == b""


@pytest.mark.parametrize("failure", ["zero-write", "partial-write", "flush", "readback", "close"])
def test_stage_failure_never_acknowledges_or_deletes_artifact(private_directory, monkeypatch, failure):
    directory, handle, identity, expected = private_directory
    api = private._windows_private_api()
    payload = b"x" * (1024 * 1024 + 17)
    actual = directory / "uncertain.bin"
    if failure in {"zero-write", "partial-write"}:
        original = api._write
        attempts = 0

        def fail_write(handle, buffer, size, count, overlapped):
            nonlocal attempts
            attempts += 1
            if failure == "zero-write":
                return 1
            if attempts == 2:
                raise OSError("injected partial-write failure")
            return original(handle, buffer, size, count, overlapped)

        monkeypatch.setattr(api, "_write", fail_write)
    elif failure == "flush":
        def fail_flush(handle):
            raise OSError("injected flush failure")

        monkeypatch.setattr(api, "_flush", fail_flush)
    elif failure == "readback":
        original = api._read

        def changed_read(handle, buffer, size, count, overlapped):
            result = original(handle, buffer, size, count, overlapped)
            if result and ctypes.cast(count, ctypes.POINTER(ctypes.c_uint32)).contents.value:
                buffer[0] = b"z"
            return result

        monkeypatch.setattr(api, "_read", changed_read)
    else:
        original = api._close_open_slot

        def fail_after_close(slot, *, primary):
            original(slot, primary=primary)
            raise OSError("injected close failure after actual owner closed")

        monkeypatch.setattr(api, "_close_open_slot", fail_after_close)
    with pytest.raises(private.WindowsPrivateStagingUncertain, match="artifact may remain"):
        private.stage_private_windows_bytes(
            handle, actual.name, payload, directory_identity=identity,
            expected_parent_path=expected,
        )
    # All owned handles were closed. The exact observed artifact is retained.
    expected_size = 0 if failure == "zero-write" else (
        1024 * 1024 if failure == "partial-write" else len(payload)
    )
    assert actual.read_bytes() == payload[:expected_size]


def test_stage_interruption_preserves_original_and_notes_possible_artifact(
    private_directory, monkeypatch
):
    directory, handle, identity, expected = private_directory
    api = private._windows_private_api()
    interruption = KeyboardInterrupt("synthetic interruption")
    original = api._write

    def interrupt_after_write(handle, buffer, size, count, overlapped):
        assert original(handle, buffer, size, count, overlapped)
        raise interruption

    monkeypatch.setattr(api, "_write", interrupt_after_write)
    with pytest.raises(KeyboardInterrupt) as caught:
        private.stage_private_windows_bytes(
            handle, "interrupted.bin", b"partial", directory_identity=identity,
            expected_parent_path=expected,
        )
    assert caught.value is interruption
    assert any("artifact may remain" in note for note in caught.value.__notes__)
    assert (directory / "interrupted.bin").read_bytes() == b"partial"


def _stage_sqlite_image(private_directory, name: str, *, wal_header: bool = False):
    import sqlite3

    directory, handle, identity, expected = private_directory
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA user_version = 17")
        connection.execute("PRAGMA application_id = 1179402561")
        connection.execute("CREATE TABLE evidence (value TEXT)")
        connection.execute("INSERT INTO evidence VALUES ('synthetic')")
        connection.commit()
        payload = connection.serialize()
    finally:
        connection.close()
    assert payload[:16] == b"SQLite format 3\x00" and payload[18:20] == b"\x01\x01"
    if wal_header:
        payload = payload[:18] + b"\x02\x02" + payload[20:]
    result = private.stage_private_windows_bytes(
        handle, name, payload,
        directory_identity=identity, expected_parent_path=expected,
    )
    return directory / name, result


def test_native_private_sqlite_metadata_uses_actual_readonly_vfs(private_directory, monkeypatch):
    import sqlite3

    from ash.safety.windows_sqlite_readonly import inspect_private_windows_sqlite

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "fixture #%.db")
    original = sqlite3.connect
    calls = []

    def observe_vfs(database_uri, **kwargs):
        calls.append(database_uri)
        assert database_uri.endswith("?mode=ro") and kwargs["uri"] is True
        # Ordinary write opens must be denied throughout SQLite admission.
        with pytest.raises(OSError):
            with file.open("r+b"):
                pytest.fail("write access granted during read-only database pin")
        return original(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe_vfs)
    observed = inspect_private_windows_sqlite(
        handle, directory_identity=identity, expected_path=PureWindowsPath(file)
    )
    assert observed.identity == staged.identity
    assert observed.user_version == 17 and observed.application_id == 1179402561
    assert observed.tables == ("evidence",)
    assert len(calls) == 1
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256


@pytest.mark.parametrize("fail_close", [False, True])
def test_native_coordinated_sqlite_holds_real_lock_through_vfs_close(
    private_directory, monkeypatch, fail_close,
):
    import sqlite3

    from ash.core.windows_session_coordination import (
        WindowsSessionCoordinationDirectory,
        inspect_coordinated_private_windows_sqlite,
    )
    from ash.safety.session_file_lock import _try_windows_handle_lock

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "coordinated.db")
    lock_name = f".{file.name}.ash-lock"
    owner = WindowsSessionCoordinationDirectory(handle, identity)
    original = sqlite3.connect
    observed = []

    def assert_busy(phase):
        with private.open_private_windows_database_lock(
            handle, lock_name, directory_identity=identity,
        ) as contender:
            release = _try_windows_handle_lock(contender, exclusive=True)
            if release is not None:
                release()
                pytest.fail("independent HANDLE acquired a live coordination lease")
        observed.append(phase)

    class ObservedConnection(sqlite3.Connection):
        def close(self):
            assert_busy("before-close")
            super().close()
            assert_busy("after-close")
            if fail_close:
                raise OSError("synthetic error after actual connection close")

    def observe_vfs(database_uri, **kwargs):
        assert_busy("connect")
        return original(database_uri, factory=ObservedConnection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe_vfs)
    if fail_close:
        with pytest.raises(OSError, match="synthetic error after actual connection close"):
            inspect_coordinated_private_windows_sqlite(owner, expected_path=PureWindowsPath(file))
    else:
        result = inspect_coordinated_private_windows_sqlite(owner, expected_path=PureWindowsPath(file))
        assert result.identity == staged.identity and result.tables == ("evidence",)
    assert observed == ["connect", "before-close", "after-close"]
    with private.open_private_windows_database_lock(
        handle, lock_name, directory_identity=identity,
    ) as contender:
        release = _try_windows_handle_lock(contender, exclusive=True)
        assert release is not None
        release()
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
    assert {entry.name for entry in directory.iterdir()} == {file.name, lock_name}


def test_native_coordinated_sqlite_refuses_busy_lease_before_vfs(private_directory, monkeypatch):
    import errno
    import sqlite3

    from ash.core.windows_session_coordination import (
        WindowsSessionCoordinationDirectory,
        inspect_coordinated_private_windows_sqlite,
    )
    from ash.safety import session_file_lock

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "busy.db")
    lock_name = f".{file.name}.ash-lock"
    owner = WindowsSessionCoordinationDirectory(handle, identity)
    monkeypatch.setattr(session_file_lock, "_WINDOWS_COORDINATION_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("VFS must not open"))
    with private.open_private_windows_database_lock(
        handle, lock_name, directory_identity=identity,
    ) as contender:
        release = session_file_lock._try_windows_handle_lock(contender, exclusive=True)
        assert release is not None
        try:
            with pytest.raises(OSError) as caught:
                inspect_coordinated_private_windows_sqlite(owner, expected_path=PureWindowsPath(file))
            assert caught.value.errno == errno.ETIMEDOUT
        finally:
            release()
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
    assert {entry.name for entry in directory.iterdir()} == {file.name, lock_name}


def test_native_private_sqlite_vfs_failure_releases_pin(private_directory, monkeypatch):
    import sqlite3

    from ash.safety.windows_sqlite_readonly import inspect_private_windows_sqlite

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "failed.db")

    def fail_open(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic VFS failure")

    monkeypatch.setattr(sqlite3, "connect", fail_open)
    with pytest.raises(sqlite3.OperationalError, match="synthetic VFS failure"):
        inspect_private_windows_sqlite(
            handle, directory_identity=identity, expected_path=PureWindowsPath(file)
        )
    with file.open("r+b"):
        pass
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
    assert list(directory.iterdir()) == [file]
    assert list(directory.iterdir()) == [file]
    # Connection and its owner pins have been released.
    with file.open("r+b"):
        pass


@pytest.mark.parametrize("case", ["wal-header", "sidecar"])
def test_native_private_sqlite_refuses_before_vfs_open(private_directory, monkeypatch, case):
    import sqlite3

    from ash.safety.windows_sqlite_readonly import inspect_private_windows_sqlite

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(
        private_directory, "refused.db", wal_header=case == "wal-header"
    )
    if case == "sidecar":
        (directory / "refused.db-journal").write_bytes(b"synthetic sidecar")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("VFS must not open"))
    with pytest.raises(OSError):
        inspect_private_windows_sqlite(
            handle, directory_identity=identity, expected_path=PureWindowsPath(file)
        )
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
