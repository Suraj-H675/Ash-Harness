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


def test_native_supervised_sqlite_actor_reuses_one_process_and_lease(private_directory, monkeypatch):
    from concurrent.futures import Future
    import sys
    import threading

    from ash.core import windows_sqlite_actor as actor
    from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory
    from ash.safety.session_file_lock import _try_windows_handle_lock

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "actor fixture #%.db")
    binding = WindowsSessionCoordinationDirectory(handle, identity)
    cancel = threading.Event()
    uncertainty = threading.Event()
    future = Future()
    expected_base_sha256 = hashlib.sha256(Path(sys._base_executable).read_bytes()).hexdigest()
    operations = []
    original = actor._Transport.request

    def observe_request(self, message, timeout):
        operations.append(message["op"])
        with private.open_private_windows_database_lock(
            handle, f".{file.name}.ash-lock", directory_identity=identity,
        ) as contender:
            release = _try_windows_handle_lock(contender, exclusive=True)
            if release is not None:
                release()
                pytest.fail("SQLite actor did not hold its shared coordination lease")
        with pytest.raises(OSError):
            with file.open("r+b"):
                pytest.fail("SQLite actor main pin permitted ordinary write access")
        return original(self, message, timeout)

    monkeypatch.setattr(actor._Transport, "request", observe_request)

    def supervise():
        try:
            future.set_result(actor.qualify_supervised_readonly_windows_store(
                binding, expected_path=PureWindowsPath(file), expected_identity=staged.identity,
                cancel=cancel, uncertainty=uncertainty, expected_base_sha256=expected_base_sha256,
            ))
        except BaseException as exc:
            future.set_exception(exc)

    owner = threading.Thread(target=supervise, daemon=False)
    owner.start()
    try:
        result = future.result(timeout=30)
    finally:
        cancel.set()
        # The synthetic fixture is borrowed by the supervisor. A timeout
        # cannot permit its teardown while process custody remains unknown.
        # Like the owner, this qualification may block until settlement.
        owner.join()
    assert not uncertainty.is_set()
    assert operations == ["hello", "inspect", "inspect", "close"]
    assert result.pid > 0 and result.identity == staged.identity
    assert result.inspections == (
        {"user_version": 17, "application_id": 1179402561, "tables": ["evidence"]},
    ) * 2
    assert result.settlement.root_signaled and result.settlement.active_processes == 0
    assert result.settlement.root_exit_code == 0
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
    assert {entry.name for entry in directory.iterdir()} == {file.name, f".{file.name}.ash-lock"}
    with private.open_private_windows_database_lock(
        handle, f".{file.name}.ash-lock", directory_identity=identity,
    ) as contender:
        release = _try_windows_handle_lock(contender, exclusive=True)
        assert release is not None
        release()


@pytest.mark.parametrize("fault", ["cancel", "partial-timeout", "worker-refusal"])
def test_native_actor_fault_settles_before_releasing_pin_and_lease(private_directory, monkeypatch, fault):
    from concurrent.futures import Future
    import sys
    import threading

    from ash.core import windows_sqlite_actor as actor
    from ash.core import windows_sqlite_wire as wire
    from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory
    from ash.safety.session_file_lock import _try_windows_handle_lock

    directory, handle, identity, _ = private_directory
    file, staged = _stage_sqlite_image(private_directory, "actor fault #%.db")
    binding = WindowsSessionCoordinationDirectory(handle, identity)
    cancel, uncertainty = threading.Event(), threading.Event()
    future = Future()
    expected_base_sha256 = hashlib.sha256(Path(sys._base_executable).read_bytes()).hexdigest()
    operations, dispatches, terminations, settlements, releases = [], [], [], [], []
    original_request = actor._Transport.request
    original_write = actor._Transport._write
    original_terminate = actor.job.WindowsOwnedJobProcess._request_termination
    original_settle = actor._settle_retained_startup
    original_release = actor._release_settled_startup

    def assert_pin_and_lease():
        with private.open_private_windows_database_lock(handle, f".{file.name}.ash-lock", directory_identity=identity) as contender:
            release = _try_windows_handle_lock(contender, exclusive=True)
            if release is not None:
                release()
                pytest.fail("Actor released its lease before terminal settlement")
        with pytest.raises(OSError):
            with file.open("r+b"):
                pytest.fail("Actor released its read-only pin before terminal settlement")

    def request(self, message, timeout):
        operations.append(message["op"])
        assert_pin_and_lease()
        if message["op"] == "hello":
            return original_request(self, message, timeout)
        assert message["op"] == "inspect" and message["id"] == 1
        if fault == "worker-refusal":
            message = {**message, "id": 2}
        return original_request(self, message, timeout if fault != "partial-timeout" else 0.25)

    def write(self, data, deadline):
        if operations == ["hello", "inspect"] and fault == "partial-timeout":
            # Valid frame header plus incomplete body; fixed worker cannot
            # execute a complete request and waits for remaining bytes.
            partial = data[:5]
            original_write(self, partial, deadline)
            dispatches.append((len(partial), len(data)))
        else:
            original_write(self, data, deadline)
            if operations == ["hello", "inspect"]:
                dispatches.append((len(data), len(data)))
                if fault == "cancel":
                    cancel.set()

    def terminate(self):
        terminations.append(self.pid)
        result = original_terminate(self)
        assert_pin_and_lease()
        return result

    def settle(startup, **options):
        observation = original_settle(startup, **options)
        settlements.append(observation)
        return observation

    def release(startup):
        try:
            assert len(settlements) == 1
            assert settlements[0].root_signaled and settlements[0].active_processes == 0
            assert_pin_and_lease()
            releases.append(startup.owner.pid)
        finally:
            original_release(startup)

    monkeypatch.setattr(actor._Transport, "request", request)
    monkeypatch.setattr(actor._Transport, "_write", write)
    monkeypatch.setattr(actor.job.WindowsOwnedJobProcess, "_request_termination", terminate)
    monkeypatch.setattr(actor, "_settle_retained_startup", settle)
    monkeypatch.setattr(actor, "_release_settled_startup", release)

    def supervise():
        try:
            future.set_result(actor.qualify_supervised_readonly_windows_store(
                binding, expected_path=PureWindowsPath(file), expected_identity=staged.identity,
                cancel=cancel, uncertainty=uncertainty, expected_base_sha256=expected_base_sha256,
            ))
        except BaseException as exc:
            future.set_exception(exc)

    owner = threading.Thread(target=supervise, daemon=False)
    owner.start()
    expected_error = {"cancel": InterruptedError, "partial-timeout": TimeoutError, "worker-refusal": wire.WireError}[fault]
    try:
        with pytest.raises(expected_error):
            future.result(timeout=30)
    finally:
        cancel.set()
        owner.join()
    assert future.done() and isinstance(future.exception(), expected_error)
    assert not uncertainty.is_set()
    assert operations == ["hello", "inspect"] and len(dispatches) == 1
    assert len(releases) == len(settlements) == 1
    assert len(terminations) <= 1
    if fault == "partial-timeout":
        assert dispatches[0][0] == 5 < dispatches[0][1]
    else:
        assert dispatches[0][0] == dispatches[0][1]
    if fault != "worker-refusal":
        assert terminations == releases
    else:
        assert str(future.exception()) == "SQLite actor pipe closed before its reply"
        if not terminations:
            assert settlements[0].root_exit_code == 2
    assert hashlib.sha256(file.read_bytes()).hexdigest() == staged.sha256
    assert {entry.name for entry in directory.iterdir()} == {file.name, f".{file.name}.ash-lock"}
    with private.open_private_windows_database_lock(handle, f".{file.name}.ash-lock", directory_identity=identity) as contender:
        release_lease = _try_windows_handle_lock(contender, exclusive=True)
        assert release_lease is not None
        release_lease()


@pytest.mark.parametrize("scenario", ["success", "partial", "lost-ack"])
def test_native_supervised_session_record_reconciles_without_replay(private_directory, current_session_schema, monkeypatch, scenario):
    from concurrent.futures import Future
    from contextlib import closing, contextmanager
    from datetime import datetime, timezone
    import sqlite3
    import sys
    import threading
    from uuid import uuid4

    from ash.core import session, windows_session_record_actor as actor
    from ash.core import windows_session_record_wire as wire, windows_sqlite_actor as shared
    from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory
    from ash.core.windows_sqlite_wire import WireError
    from ash.safety.session_file_lock import _try_windows_handle_lock

    directory, handle, identity, expected = private_directory
    anchor, store = current_session_schema
    payload = anchor.serialize()
    assert anchor.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    expected_base_sha256 = hashlib.sha256(Path(sys._base_executable).read_bytes()).hexdigest()
    with private.open_private_windows_directory(handle, "record-fixture", directory_identity=identity, expected_parent_path=expected) as child:
        assert child.created
        child_path = directory / "record-fixture"
        child_expected = expected / "record-fixture"
        name = "session record #%.db"
        database_path = child_expected / name
        staged = private.stage_private_windows_bytes(child.handle, name, payload, directory_identity=child.identity, expected_parent_path=child_expected)
        assert staged.sha256 == hashlib.sha256(payload).hexdigest() and staged.size == len(payload)
        synthetic_time = datetime(2027, 1, 2, 1, 2, 3, tzinfo=timezone.utc)
        fields = {"session_id": str(uuid4()), "project_path": session.normalize_project_path(child_path),
                  "created_at": synthetic_time.isoformat(), "updated_at": synthetic_time.isoformat(),
                  "model": "synthetic-model", "permission_mode": "plan", "exclude_discovered_skills": True}
        expected_row = wire.root_insert_row(fields)._asdict()
        # Independent clone through actual SessionStore validation and row
        # construction. The staged database remains empty before dispatch.
        with closing(sqlite3.connect(":memory:")) as clone:
            clone.deserialize(payload)
            clone.row_factory = sqlite3.Row
            monkeypatch.setattr(session, "_utc_now", lambda: synthetic_time)
            with clone:
                store._create_session_record(clone, str(child_path), session_id=fields["session_id"], model=fields["model"],
                                             permission_mode=fields["permission_mode"], exclude_discovered_skills=True)
            row = dict(clone.execute("SELECT * FROM sessions WHERE session_id=?", (fields["session_id"],)).fetchone())
            assert {key: row[key] for key in expected_row} == expected_row
            assert all(row[key] == value for key, value in actor_defaults().items())

        binding = WindowsSessionCoordinationDirectory(child.handle, child.identity)
        cancel, uncertainty = threading.Event(), threading.Event()
        future = Future()
        operations, dispatches, receipts, owners, terminations, child_rows = [], [], [], [], [], []
        original_worker = actor._owned_qualification_worker
        original_request = shared._Transport.request
        original_write = shared._Transport._write
        original_terminate = shared.job.WindowsOwnedJobProcess._request_termination
        lock_name = f".{name}.ash-lock"
        kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True, winmode=0x800)
        create_file = _bind(kernel, "CreateFileW", ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32,
                            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)

        def assert_custody():
            with private.open_private_windows_database_lock(child.handle, lock_name, directory_identity=child.identity) as contender:
                release = _try_windows_handle_lock(contender, exclusive=False)
                if release is not None:
                    release()
                    pytest.fail("Session qualification released exclusive lease while worker custody remained")
            # A DELETE-access open is only a sharing witness; never set a
            # delete disposition or mutate the synthetic database.
            probe = create_file(str(database_path), 0x00010000, 7, None, 3, 0x00200000, None)
            if probe and probe != ctypes.c_void_p(-1).value:
                private._windows_private_api().storage.close(probe)
                pytest.fail("Session qualification main pin permitted delete sharing")
            assert ctypes.get_last_error() == 32

        @contextmanager
        def observe_worker(*args, mode, parse_reply):
            receipt = args[-1]
            if mode == "reconcile":
                assert len(receipts) == 1 and receipts[0][0] == "create" and receipts[0][1].terminal_and_released
                assert_custody()
            try:
                with original_worker(*args, mode=mode, parse_reply=parse_reply) as worker:
                    owners.append(worker[0])
                    assert_custody()
                    yield worker
            finally:
                if receipt.terminal_and_released:
                    assert_custody()
                receipts.append((mode, receipt))

        def request(self, message, timeout):
            op = message["op"]
            operations.append((message.get("mode"), op))
            assert_custody()
            reply = original_request(self, message, 0.5 if scenario == "partial" and op == "create" else timeout)
            if op == "create":
                child_rows.append(reply["row"])
                assert {name + "-wal", name + "-shm"} <= {entry.name for entry in child_path.iterdir()}
                if scenario == "lost-ack":
                    # The worker actually committed and emitted the receipt;
                    # the parent qualification never sees that successful result.
                    raise WireError("Synthetic postcommit lost acknowledgement")
            return reply

        def write(self, data, deadline):
            if operations[-1][1] == "create":
                if scenario == "partial":
                    original_write(self, data[:5], deadline)
                    dispatches.append((5, len(data)))
                    return
                dispatches.append((len(data), len(data)))
            return original_write(self, data, deadline)

        def terminate(self):
            terminations.append(self)
            return original_terminate(self)

        monkeypatch.setattr(actor, "_owned_qualification_worker", observe_worker)
        monkeypatch.setattr(shared._Transport, "request", request)
        monkeypatch.setattr(shared._Transport, "_write", write)
        monkeypatch.setattr(shared.job.WindowsOwnedJobProcess, "_request_termination", terminate)

        def supervise():
            try:
                future.set_result(actor.qualify_supervised_session_record(
                    binding, expected_path=database_path, staged=staged, fields=fields, cancel=cancel,
                    uncertainty=uncertainty, expected_base_sha256=expected_base_sha256,
                ))
            except BaseException as exc:
                future.set_exception(exc)

        supervisor = threading.Thread(target=supervise, daemon=False)
        supervisor.start()
        try:
            result = future.result(timeout=40)
        finally:
            cancel.set()
            supervisor.join()
        assert not uncertainty.is_set()
        assert result.outcome == ("absent" if scenario == "partial" else "committed")
        assert result.row == (None if scenario == "partial" else expected_row)
        assert result.create_acknowledged is (scenario == "success")
        assert result.session_id == fields["session_id"]
        assert [mode for mode, _ in receipts] == ["create", "reconcile"]
        assert all(receipt.terminal_and_released for _, receipt in receipts)
        assert len(owners) == 2 and owners[0] is not owners[1]
        assert result.write_pid == owners[0].pid and result.reconcile_pid == owners[1].pid
        assert operations.count((None, "create")) == 1 and len(dispatches) == 1
        assert operations.count(("create", "hello")) == operations.count(("reconcile", "hello")) == 1
        assert operations.count((None, "read")) == (2 if scenario == "success" else 1)
        assert operations.count((None, "close")) == (2 if scenario == "success" else 1)
        assert terminations == ([] if scenario == "success" else [owners[0]])
        assert child_rows == ([] if scenario == "partial" else [expected_row])
        if scenario == "partial":
            assert dispatches[0][0] == 5 < dispatches[0][1]
        else:
            assert dispatches[0][0] == dispatches[0][1]
        with private.open_private_windows_database_lock(child.handle, lock_name, directory_identity=child.identity) as contender:
            release = _try_windows_handle_lock(contender, exclusive=True)
            assert release is not None
            release()
        assert {entry.name for entry in child_path.iterdir()} <= {name, lock_name, name + "-wal", name + "-shm"}
        assert {entry.name for entry in directory.iterdir()} == {"record-fixture"}
        assert anchor.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def actor_defaults():
    from ash.core.windows_session_record_worker import _DEFAULTS

    return _DEFAULTS


def test_installed_wheel_native_session_history(private_directory, current_session_schema, monkeypatch):
    """Explicit offline installed-wheel qualification; regular suites do not install wheels."""
    from concurrent.futures import Future
    from contextlib import closing, contextmanager
    import sqlite3
    import sys
    import threading

    import ash
    from ash.commands.sessions import render_session_summaries
    from ash.core import session, windows_session_history_actor as actor
    from ash.core.installed_worker_provenance import InstalledWheelQualification
    from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory, WindowsSessionFileLease
    from ash.safety.session_file_lock import _try_windows_handle_lock
    from ash.safety.windows_anchored_read import _FILE_STANDARD_INFO, _FileStandardInfo
    from ash.sqlite_utils import configure_sqlite_journal_mode

    wheel_value = os.environ.get("ASH_TEST_HISTORY_WHEEL")
    if not wheel_value:
        pytest.skip("explicit offline installed-wheel history qualification")
    wheel_path = Path(wheel_value).resolve(strict=True)
    trusted_sha = os.environ["ASH_TEST_HISTORY_WHEEL_SHA256"]
    target = Path(os.environ["ASH_TEST_HISTORY_TARGET"]).resolve(strict=True)
    assert hashlib.sha256(wheel_path.read_bytes()).hexdigest() == trusted_sha
    assert Path(ash.__file__).resolve(strict=True) == target / "ash/__init__.py"
    assert Path(actor.__file__).resolve(strict=True) == target / "ash/core/windows_session_history_actor.py"
    assert Path(session.__file__).resolve(strict=True) == target / "ash/core/session.py"
    assert Path(sys._base_executable).resolve(strict=True).is_file()
    expected_base_sha256 = hashlib.sha256(Path(sys._base_executable).read_bytes()).hexdigest()
    directory, handle, identity, expected = private_directory
    anchor, store = current_session_schema
    with private.open_private_windows_directory(handle, "history-fixture", directory_identity=identity, expected_parent_path=expected) as child:
        assert child.created
        child_path = directory / "history-fixture"
        child_expected = expected / "history-fixture"
        project = session.normalize_project_path(child_path)
        other = session.normalize_project_path(directory / "other-project")
        root = store.create_session(project, model="synthetic/model")
        old = store.create_session(project, model="synthetic/old")
        foreign = store.create_session(other, model="synthetic/other")
        with closing(store._connect()) as connection, connection:
            branch = store._create_session_record(connection, project, parent_session_id=root.session_id,
                                                  fork_message_count=0, branch_name="branch")
            for session_id, title, timestamp in (
                (root.session_id, "root history", "2027-01-02T02:00:00+00:00"),
                (old.session_id, "old history", "2027-01-02T01:00:00+00:00"),
                (branch.session_id, "branch history", "2027-01-02T03:00:00+00:00"),
                (foreign.session_id, "foreign history", "2027-01-02T04:00:00+00:00"),
            ):
                connection.execute("UPDATE sessions SET title=?, updated_at=? WHERE session_id=?",
                                   (title, timestamp, session_id)).close()
            connection.execute("INSERT INTO messages(session_id, role, content) VALUES (?, 'user', 'synthetic history')",
                               (root.session_id,)).close()
        expected_rows = store.list_sessions(project_path=project, limit=2)
        assert [row.session_id for row in expected_rows] == [branch.session_id, root.session_id]
        assert expected_rows[0].parent_session_id == root.session_id and expected_rows[1].message_count == 1
        name = "installed history #%.db"
        database_path = child_expected / name
        payload = anchor.serialize()
        initial = private.stage_private_windows_bytes(child.handle, name, payload, directory_identity=child.identity,
                                                     expected_parent_path=child_expected)
        binding = WindowsSessionCoordinationDirectory(child.handle, child.identity)
        lock_name = f".{name}.ash-lock"
        # Fixture setup only: convert the staged synthetic image to current
        # WAL policy under its exclusive lease and main pin. History worker
        # itself has no schema creation, migration, or SQL write operation.
        lease = WindowsSessionFileLease(str(database_path), binding, exclusive=True)
        try:
            lease.acquire()
            with private.pin_private_windows_database_main(child.handle, directory_identity=child.identity,
                                                           expected_path=database_path) as pinned:
                api = private._windows_private_api()
                assert pinned.identity == initial.identity and api.read_bounded_file_digest(pinned.handle, initial.size) == initial.sha256
                with closing(sqlite3.connect(database_path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=1.0)) as connection:
                    assert configure_sqlite_journal_mode(connection) == "WAL"
                assert private.inspect_private_windows_database_sidecars(child.handle, directory_identity=child.identity,
                                                                        database=pinned, expected_path=database_path) == ()
                size = api.storage._query_as(pinned.handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                staged = private.WindowsPrivateStagedFile(pinned.identity, size, api.read_bounded_file_digest(pinned.handle, size))
                assert api.read_database_header(pinned.handle)[18:20] == b"\x02\x02"
        finally:
            lease.close()

        cancel, uncertainty = threading.Event(), threading.Event()
        future = Future()
        receipts = []
        original = actor._owned_qualification_worker
        kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True, winmode=0x800)
        create_file = _bind(kernel, "CreateFileW", ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32,
                            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)

        def assert_custody():
            with private.open_private_windows_database_lock(child.handle, lock_name, directory_identity=child.identity) as contender:
                release = _try_windows_handle_lock(contender, exclusive=False)
                if release is not None:
                    release()
                    pytest.fail("Installed history lost its exclusive lease")
            probe = create_file(str(database_path), 0x00010000, 7, None, 3, 0x00200000, None)
            if probe and probe != ctypes.c_void_p(-1).value:
                private._windows_private_api().storage.close(probe)
                pytest.fail("Installed history main pin permitted delete sharing")
            assert ctypes.get_last_error() == 32

        @contextmanager
        def observe_worker(*args, **kwargs):
            receipt = args[-1]
            assert kwargs["mode"] == "history" and kwargs["installed"].sha256 == trusted_sha
            with original(*args, **kwargs) as worker:
                assert_custody()
                yield worker
            assert receipt.terminal_and_released
            assert_custody()
            receipts.append(receipt)

        monkeypatch.setattr(actor, "_owned_qualification_worker", observe_worker)

        def supervise():
            try:
                future.set_result(actor.qualify_installed_session_history(
                    binding, expected_path=database_path, staged=staged, installed=InstalledWheelQualification(wheel_path, trusted_sha),
                    limit=2, cancel=cancel, uncertainty=uncertainty, expected_base_sha256=expected_base_sha256,
                ))
            except BaseException as exc:
                future.set_exception(exc)

        owner = threading.Thread(target=supervise, daemon=False)
        owner.start()
        try:
            result = future.result(timeout=40)
        finally:
            cancel.set()
            owner.join()
        assert not uncertainty.is_set() and len(receipts) == 1 and result.pid > 0
        assert result.wheel_sha256 == trusted_sha and list(result.sessions) == expected_rows
        assert result.human == render_session_summaries(expected_rows)
        assert result.json == render_session_summaries(expected_rows, json_output=True)
        assert "branch history" in result.human and "root history" in result.human and "foreign history" not in result.human
        assert hashlib.sha256(Path(database_path).read_bytes()).hexdigest() == staged.sha256
        with private.open_private_windows_database_lock(child.handle, lock_name, directory_identity=child.identity) as contender:
            released = _try_windows_handle_lock(contender, exclusive=True)
            assert released is not None
            released()
        assert {entry.name for entry in child_path.iterdir()} <= {name, lock_name, name + "-wal", name + "-shm"}
        assert {entry.name for entry in directory.iterdir()} == {"history-fixture"}


def test_native_existing_profile_database_requires_existing_lock_and_holds_exact_chain(private_directory):
    from ash.core.windows_profile_admission import open_existing_windows_profile_database
    from ash.safety.session_file_lock import _try_windows_handle_lock

    directory, handle, identity, expected = private_directory
    with private.open_private_windows_directory(handle, ".ash", directory_identity=identity, expected_parent_path=expected) as state:
        with private.open_private_windows_directory(state.handle, "db", directory_identity=state.identity,
                                                   expected_parent_path=expected / ".ash") as db:
            db_path = expected / ".ash" / "db"
            payload = b"synthetic existing database image"
            staged = private.stage_private_windows_bytes(db.handle, "sessions.db", payload,
                                                         directory_identity=db.identity, expected_parent_path=db_path)
            lock_name = ".sessions.db.ash-lock"
            with pytest.raises(FileNotFoundError):
                with open_existing_windows_profile_database("default", Path(db_path), home=directory):
                    pytest.fail("Missing existing lock must not be created")
            assert {entry.name for entry in Path(db_path).iterdir()} == {"sessions.db"}
            with private.open_private_windows_database_lock(db.handle, lock_name, directory_identity=db.identity):
                pass
            with open_existing_windows_profile_database("default", Path(db_path), home=directory) as admitted:
                assert admitted.directory.identity == db.identity
                assert admitted.database.identity == staged.identity
                assert admitted.path == db_path / "sessions.db"
                admitted.verify()
                with private.open_private_windows_database_lock(db.handle, lock_name, directory_identity=db.identity) as contender:
                    release = _try_windows_handle_lock(contender, exclusive=False)
                    if release is not None:
                        release()
                        pytest.fail("Existing profile admission did not hold an exclusive lock")
                assert private._windows_private_api().read_bounded_file_digest(admitted.database.handle, len(payload)) == staged.sha256
            with private.open_private_windows_database_lock(db.handle, lock_name, directory_identity=db.identity) as contender:
                release = _try_windows_handle_lock(contender, exclusive=True)
                assert release is not None
                release()
            assert {entry.name for entry in Path(db_path).iterdir()} == {"sessions.db", lock_name}
            # Synthetic ordinary inherited sidecars; inspect their real HANDLE
            # metadata without opening SQLite or changing the main image.
            for suffix, data in (("-wal", b""), ("-shm", bytes(32768))):
                with (Path(db_path) / ("sessions.db" + suffix)).open("xb") as file:
                    assert file.write(data) == len(data)
            with open_existing_windows_profile_database("default", Path(db_path), home=directory) as admitted:
                present = admitted.verify()
                assert {item.suffix: item.size for item in present} == {"-wal": 0, "-shm": 32768}
                for item in present:
                    path = Path(db_path) / ("sessions.db" + item.suffix)
                    assert item.identity.file_id == path.stat().st_ino.to_bytes(16, "little")
                assert private._windows_private_api().read_bounded_file_digest(admitted.database.handle, len(payload)) == staged.sha256
            assert (Path(db_path) / "sessions.db").read_bytes() == payload


def test_native_existing_profile_admission_refuses_wrong_path_and_redirect(private_directory, monkeypatch):
    from ash.core.windows_profile_admission import open_existing_windows_profile_database
    from ash.safety.windows_workspace_read import _workspace_read_api

    directory, _handle, _identity, _expected = private_directory
    outside = directory / "outside"
    outside.mkdir()
    junction = directory / ".ash"
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    created = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                             capture_output=True, timeout=10, check=False)
    assert created.returncode == 0 and junction.is_junction()
    api = _workspace_read_api()
    opened = []
    original = api.open_child

    def observe(parent, name):
        opened.append(name)
        return original(parent, name)

    monkeypatch.setattr(api, "open_child", observe)
    try:
        with pytest.raises(ValueError):
            with open_existing_windows_profile_database("QA", directory / "other", home=directory):
                pytest.fail("Nonconventional profile path must refuse")
        assert not opened
        with pytest.raises(OSError):
            with open_existing_windows_profile_database("QA", junction / "profiles" / "qa" / "db", home=directory):
                pytest.fail("Profile junction must refuse")
        assert opened[-1] == ".ash" and "profiles" not in opened
        assert not list(outside.iterdir())
    finally:
        junction.rmdir()


def test_native_existing_profile_admission_does_not_repair_inherited_db_acl(private_directory):
    from ash.core.windows_profile_admission import open_existing_windows_profile_database

    directory, handle, identity, expected = private_directory
    with private.open_private_windows_directory(handle, ".ash", directory_identity=identity, expected_parent_path=expected):
        db = directory / ".ash" / "db"
        db.mkdir()  # Inherited rather than explicitly protected private ACL.
        with pytest.raises(OSError, match="owner or ACL"):
            with open_existing_windows_profile_database("default", db, home=directory):
                pytest.fail("Inherited ACL must not be repaired or admitted")
        assert list(db.iterdir()) == []


def _run_installed_cli_without_force(executable, arguments, cwd, environment):
    """Observe the real installed launcher Job, never kill a live custodian."""
    import threading
    import time
    import signal
    from concurrent.futures import Future

    from ash.core.windows_sqlite_actor import _observe_retained_startup, _release_settled_startup, _settle_retained_startup
    from ash.core.windows_session_list_cli import _wait_for_supervisor
    from ash.sandbox import windows_job_process as job

    future = Future()
    completion = threading.Event()

    def supervise():
        try:
            with job._capture_pipes() as pipes:
                startup = job._prepare_owned_job(str(executable), arguments, str(cwd), environment)
                primary = None
                finished = None
                output = {"stdout": bytearray(), "stderr": bytearray()}
                eof = set()
                deadline = time.monotonic() + 40
                try:
                    startup.start(pipes)
                except BaseException as exc:
                    primary = exc
                    if startup.owner is None:
                        # Exact startup contract: no resume was dispatched.
                        finished = _settle_retained_startup(startup, graceful=False, uncertainty=threading.Event(), timeout=5)
                while True:
                    for name in ("stdout", "stderr"):
                        if name in eof:
                            continue
                        reader = getattr(pipes, name)
                        if reader is None:
                            eof.add(name)
                            continue
                        try:
                            chunk = os.read(reader.fd, 4096)
                            if not chunk:
                                eof.add(name)
                            elif len(output[name]) + len(chunk) <= 256 * 1024:
                                output[name].extend(chunk)
                            elif primary is None:
                                primary = OSError("Installed CLI output exceeded its limit")
                        except BlockingIOError:
                            pass
                        except BaseException as exc:
                            if primary is None:
                                primary = exc
                            eof.add(name)
                    if finished is None:
                        try:
                            finished = _observe_retained_startup(startup)
                        except BaseException as exc:
                            if primary is None:
                                primary = exc
                    if finished is not None and len(eof) == 2:
                        break
                    if time.monotonic() >= deadline and primary is None:
                        primary = TimeoutError("Installed CLI settlement exceeded qualification deadline")
                    # A timeout is NOT permission to stop the outer Job:
                    # its nested native history custodian may still be live.
                    try:
                        time.sleep(0.01)
                    except BaseException as exc:
                        if primary is None:
                            primary = exc
                assert finished is not None
                try:
                    _release_settled_startup(startup)
                except BaseException as exc:
                    if primary is None:
                        primary = exc
                    else:
                        primary.add_note("Outer installed CLI handle release failed")
                if primary is not None:
                    raise primary
                assert finished.root_signaled and finished.active_processes == 0
            future.set_result((finished.root_exit_code, output["stdout"].decode("utf-8"), output["stderr"].decode("utf-8")))
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            completion.set()

    interrupted = False

    def on_interrupt(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, on_interrupt)
    try:
        if interrupted:
            raise InterruptedError("Installed CLI fixture cancelled before dispatch")
        owner = threading.Thread(target=supervise, daemon=False)
        owner.start()
        if _wait_for_supervisor(completion, threading.Event(), threading.Event(), lambda: None,
                                interruption_requested=lambda: interrupted) or interrupted:
            raise InterruptedError("Installed CLI fixture interrupted after owner settlement")
    finally:
        signal.signal(signal.SIGINT, previous)
    return future.result()


def test_installed_windows_ash_session_list(private_directory, current_session_schema):
    from contextlib import ExitStack, closing
    import sqlite3

    import ash
    from ash.commands.sessions import render_session_summaries
    from ash.core import session
    from ash.core.windows_profile_admission import open_existing_windows_profile_database
    from ash.core.windows_session_history_actor import _require_history_sidecars
    from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory, WindowsSessionFileLease
    from ash.safety.windows_anchored_read import _FILE_STANDARD_INFO, _FileStandardInfo
    from ash.sqlite_utils import configure_sqlite_journal_mode

    venv_value = os.environ.get("ASH_TEST_NATIVE_LIST_VENV")
    if not venv_value:
        pytest.skip("explicit installed native CLI qualification")
    venv = Path(venv_value).resolve(strict=True)
    executable = venv / "Scripts/ash.exe"
    assert hashlib.sha256(executable.read_bytes()).hexdigest() == os.environ["ASH_TEST_NATIVE_LIST_EXE_SHA256"]
    assert Path(ash.__file__).resolve(strict=True) == venv / "Lib/site-packages/ash/__init__.py"
    assert Path(session.__file__).resolve(strict=True) == venv / "Lib/site-packages/ash/core/session.py"
    directory, handle, identity, expected = private_directory
    workspace = directory / "workspace"
    workspace.mkdir()
    temp = directory / "temp"
    temp.mkdir()
    appdata = directory / "AppData/Roaming"
    localappdata = directory / "AppData/Local"
    appdata.mkdir(parents=True)
    localappdata.mkdir()
    project = session.normalize_project_path(workspace)
    anchor, store = current_session_schema
    root = store.create_session(project, model="synthetic/model")
    old = store.create_session(project, model="synthetic/old")
    foreign = store.create_session(str(directory / "foreign-workspace"), model="synthetic/foreign")
    with closing(store._connect()) as connection, connection:
        branch = store._create_session_record(connection, project, parent_session_id=root.session_id,
                                              fork_message_count=0, branch_name="branch")
        for session_id, title, updated in (
            (old.session_id, "old session", "2027-01-02T01:00:00+00:00"),
            (root.session_id, "root session", "2027-01-02T02:00:00+00:00"),
            (branch.session_id, "branch session", "2027-01-02T03:00:00+00:00"),
            (foreign.session_id, "foreign session", "2027-01-02T04:00:00+00:00"),
        ):
            connection.execute("UPDATE sessions SET title=?, updated_at=? WHERE session_id=?", (title, updated, session_id)).close()
        connection.execute("INSERT INTO messages(session_id, role, content) VALUES (?, 'user', 'synthetic message')", (root.session_id,)).close()
    expected_rows = store.list_sessions(project_path=project, limit=2)
    assert [row.session_id for row in expected_rows] == [branch.session_id, root.session_id]
    assert expected_rows[0].parent_session_id == root.session_id and expected_rows[1].message_count == 1
    payload = anchor.serialize()
    system = os.environ["SystemRoot"]
    environment = {"SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32"),
                   "HOME": str(directory), "USERPROFILE": str(directory), "TEMP": str(temp), "TMP": str(temp),
                   "APPDATA": str(appdata), "LOCALAPPDATA": str(localappdata), "ASH_WORKSPACE_ROOT": str(workspace)}

    # Fixture only: create strict synthetic conventional profile roots and a
    # clean WAL image with an existing coordination lock. Close fixture
    # SQLite before actual CLI custody begins.
    with ExitStack() as setup:
        state = setup.enter_context(private.open_private_windows_directory(handle, ".ash", directory_identity=identity, expected_parent_path=expected))
        state_path = expected / ".ash"
        profiles = setup.enter_context(private.open_private_windows_directory(state.handle, "profiles", directory_identity=state.identity, expected_parent_path=state_path))
        profiles_path = state_path / "profiles"
        qa = setup.enter_context(private.open_private_windows_directory(profiles.handle, "qa", directory_identity=profiles.identity, expected_parent_path=profiles_path))
        qa_path = profiles_path / "qa"
        db = setup.enter_context(private.open_private_windows_directory(qa.handle, "db", directory_identity=qa.identity, expected_parent_path=qa_path))
        db_path = qa_path / "db"
        database = db_path / "sessions.db"
        lock_name = ".sessions.db.ash-lock"
        initial = private.stage_private_windows_bytes(db.handle, "sessions.db", payload, directory_identity=db.identity, expected_parent_path=db_path)
        lease = WindowsSessionFileLease(str(database), WindowsSessionCoordinationDirectory(db.handle, db.identity), exclusive=True)
        try:
            lease.acquire()
            with private.pin_private_windows_database_main(db.handle, directory_identity=db.identity, expected_path=database) as pinned:
                api = private._windows_private_api()
                assert pinned.identity == initial.identity and api.read_bounded_file_digest(pinned.handle, initial.size) == initial.sha256
                with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=1.0)) as connection:
                    assert configure_sqlite_journal_mode(connection) == "WAL"
                assert private.inspect_private_windows_database_sidecars(db.handle, directory_identity=db.identity, database=pinned, expected_path=database) == ()
                size = api.storage._query_as(pinned.handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                digest = api.read_bounded_file_digest(pinned.handle, size)
                assert api.read_database_header(pinned.handle)[18:20] == b"\x02\x02"
        finally:
            lease.close()
        missing = setup.enter_context(private.open_private_windows_directory(profiles.handle, "missing", directory_identity=profiles.identity, expected_parent_path=profiles_path))
        missing_path = profiles_path / "missing"
        missing_db = setup.enter_context(private.open_private_windows_directory(missing.handle, "db", directory_identity=missing.identity, expected_parent_path=missing_path))
        missing_db_path = missing_path / "db"
        missing_image = private.stage_private_windows_bytes(missing_db.handle, "sessions.db", payload, directory_identity=missing_db.identity, expected_parent_path=missing_db_path)

    # If this Windows route were to load actual profile configuration, the
    # deliberately invalid TOML prevents success. Neither file is a real key.
    (Path(qa_path) / "ash.toml").write_text("[synthetic INVALID\n", encoding="utf-8")
    (Path(qa_path) / ".env").write_text("ASH_WORKSPACE_ROOT=C:\\NONEXISTENT_SYNTHETIC\n", encoding="utf-8")
    observed_sidecars = {}

    def verify_settled_history():
        with open_existing_windows_profile_database("qa", Path(db_path), home=directory) as admitted:
            present = admitted.verify()
            assert {sidecar.suffix: sidecar.size for sidecar in present} in ({}, {"-wal": 0, "-shm": 32768})
            _require_history_sidecars(present, settled=True, observed=observed_sidecars)
            assert {entry.name for entry in Path(db_path).iterdir()} == {
                "sessions.db", lock_name, *("sessions.db" + sidecar.suffix for sidecar in present),
            }
            assert admitted.database.identity == initial.identity
            assert private._windows_private_api().read_bounded_file_digest(admitted.database.handle, size) == digest

    prefix = ["--profile", "qa", "--db-directory", str(db_path), "sessions", "list", "--limit", "2"]
    code, stdout, stderr = _run_installed_cli_without_force(executable, prefix, workspace, environment)
    assert code == 0 and not stderr and stdout.replace("\r\n", "\n").rstrip("\n") == render_session_summaries(expected_rows), (code, stdout, stderr)
    verify_settled_history()
    code, stdout, stderr = _run_installed_cli_without_force(executable, [*prefix, "--json"], workspace, environment)
    assert code == 0 and not stderr and stdout.replace("\r\n", "\n").rstrip("\n") == render_session_summaries(expected_rows, json_output=True), (code, stdout, stderr)
    verify_settled_history()
    for arguments in (
        [*prefix, "--query", "SYNTHETIC_PRIVATE_CANARY"],
        ["--prompt", "synthetic unsupported runtime"],
        ["--profile", "qa", "--db-directory", str(missing_db_path), "sessions", "list"],
        ["--profile", "missing", "--db-directory", str(missing_db_path), "sessions", "list"],
    ):
        code, stdout, stderr = _run_installed_cli_without_force(executable, arguments, workspace, environment)
        assert code == 2 and "Native Windows" in stderr and "SYNTHETIC_PRIVATE_CANARY" not in stdout + stderr
        assert not stdout
    assert hashlib.sha256(Path(database).read_bytes()).hexdigest() == digest
    assert hashlib.sha256((Path(missing_db_path) / "sessions.db").read_bytes()).hexdigest() == missing_image.sha256
    assert {entry.name for entry in Path(missing_db_path).iterdir()} == {"sessions.db"}
    verify_settled_history()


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


@pytest.mark.parametrize("case", ["success", "collision", "uncertain", "already-exists"])
def test_supervised_private_create_no_replace(private_directory, monkeypatch, case):
    from concurrent.futures import Future
    import hashlib
    import sys
    import threading

    from ash.safety import windows_private_publication as publication
    from ash.sandbox.windows_job_process import WindowsJobObservation
    from ash.core.windows_session_list_cli import _wait_for_supervisor

    directory, handle, identity, expected = private_directory
    leaf = "module.py"
    target = directory / leaf
    payload = b"def answer():\n    return 42\n"
    foreign = b"foreign bytes must never be replaced"
    launch = publication._launch_publication_worker
    calls = []
    collision_before = []

    def dispatch(stage, **kwargs):
        calls.append(stage)
        if case == "collision":
            with target.open("xb") as file:
                file.write(foreign)
            api = private._windows_private_api()
            collision_before.append((
                api.local_ntfs_path(stage), api.storage.info(stage).identity.file_id,
                api.read_bounded_file_digest(stage, len(payload)),
                target.stat().st_ino, hashlib.sha256(target.read_bytes()).hexdigest(),
            ))
        if case == "uncertain":
            return WindowsJobObservation(4, True, 0)
        return launch(stage, **kwargs)

    monkeypatch.setattr(publication, "_launch_publication_worker", dispatch)
    if case == "already-exists":
        target.write_bytes(foreign)
    cancel, uncertainty, completion = threading.Event(), threading.Event(), threading.Event()
    future = Future()
    digest = hashlib.sha256(Path(sys._base_executable).resolve(strict=True).read_bytes()).hexdigest()

    def supervise():
        try:
            result = publication.qualify_supervised_private_windows_create(
                handle, directory_identity=identity, expected_parent=expected, leaf=leaf, payload=payload,
                expected_base_sha256=digest, cancel=cancel, uncertainty=uncertainty,
            )
            future.set_result(result)
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            completion.set()

    owner = threading.Thread(target=supervise, daemon=False)
    owner.start()
    try:
        if case == "success":
            receipt = future.result(timeout=30)
            assert target.read_bytes() == payload
            assert receipt.sha256 == hashlib.sha256(payload).hexdigest()
            assert receipt.identity.file_id == target.stat().st_ino.to_bytes(16, "little")
            assert list(directory.iterdir()) == [target] and len(calls) == 1
        elif case in {"collision", "already-exists"}:
            errors = (FileExistsError, publication.WindowsPublicationUncertain) if case == "collision" else FileExistsError
            with pytest.raises(errors):
                future.result(timeout=30)
            assert target.read_bytes() == foreign
            stages = list(directory.glob(".ash-stage-*"))
            if case == "collision":
                assert len(stages) == 1 and stages[0].read_bytes() == payload and len(calls) == 1
                assert len(collision_before) == 1
                stage_path, stage_id, stage_digest, foreign_id, foreign_digest = collision_before[0]
                assert PureWindowsPath(stages[0]) == stage_path
                assert stages[0].stat().st_ino.to_bytes(16, "little") == stage_id
                assert hashlib.sha256(stages[0].read_bytes()).hexdigest() == stage_digest == hashlib.sha256(payload).hexdigest()
                assert target.stat().st_ino == foreign_id
                assert hashlib.sha256(target.read_bytes()).hexdigest() == foreign_digest == hashlib.sha256(foreign).hexdigest()
            else:
                assert not stages and not calls
        else:
            with pytest.raises(publication.WindowsPublicationUncertain):
                future.result(timeout=30)
            stages = list(directory.glob(".ash-stage-*"))
            assert not target.exists() and len(stages) == 1 and stages[0].read_bytes() == payload and len(calls) == 1
    finally:
        cancel.set()
        # Never tear down the fixture while native child custody is uncertain.
        _wait_for_supervisor(completion, cancel, uncertainty, lambda: None)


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
