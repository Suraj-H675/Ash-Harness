"""Synthetic verification before any Windows CLI wiring or launch."""

from __future__ import annotations

import asyncio
import ctypes as c
import errno
import os

import pytest

from ash.sandbox import windows_job_process as native


_EXE = r"C:\synthetic\worker.exe"
_CWD = r"C:\synthetic\owned"
_ENV = {"SystemRoot": r"C:\Windows", "ASH_TEST_FIXTURE": "1"}


class _FakeApi:
    def __init__(self, *, root_exited=False, fail_on=None):
        self.events = []
        self.members = 2
        self.root_gone = root_exited
        self.fail_on = fail_on

    def require_primary_caller(self):
        self.events.append(("caller-admission", None))
        if self.fail_on == "caller":
            raise native.WindowsJobError("unverified effective caller")

    def create_job(self):
        self.events.append(("job", 11))
        return 11

    def create_suspended(self, job, exe, args, cwd, env, out):
        self.events.append(("suspended", job))
        assert (exe, args, cwd) == (_EXE, _EXE + ' "one argument"', _CWD)
        assert env == "ASH_TEST_FIXTURE=1\0SystemRoot=C:\\Windows\0"
        out.process, out.thread, out.pid = 22, 33, 101
        if self.fail_on == "startup_cleanup":
            raise OSError("fixture startup teardown error")

    def verify_member(self, process, job):
        self.events.append(("membership", (process, job)))
        if self.fail_on == "membership":
            raise native.WindowsJobError("not assigned to the job")

    def resume(self, thread):
        self.events.append(("resume", thread))
        if self.fail_on == "resume":
            raise native.WindowsJobError("fixture resume failed")

    def active(self, job):
        self.events.append(("active", job))
        if self.fail_on == "query":
            raise native.WindowsJobError("fixture query failed")
        return self.members

    def root_exited(self, process, milliseconds=0):
        assert milliseconds == 0
        self.events.append(("root", process))
        return self.root_gone

    def exit_code(self, process):
        self.events.append(("status", process))
        return 9

    def stop_job(self, job):
        self.events.append(("stop-job", job))
        self.members, self.root_gone = 0, True

    def stop_unresumed_root(self, process):
        self.events.append(("stop-suspended-root", process))

    def close(self, handle):
        self.events.append(("close", handle))


def _open():
    return native.open_windows_owned_job_process(_EXE, ["one argument"], cwd=_CWD, environment=_ENV)


def test_descendants_are_stopped_by_job_even_if_root_has_exited(monkeypatch):
    api = _FakeApi(root_exited=True)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with _open() as process:
        assert process.pid == 101
        assert api.events[:6] == [
            ("caller-admission", None), ("job", 11), ("suspended", 11), ("membership", (22, 11)),
            ("resume", 33), ("close", 33),
        ]
        assert process.terminate(1) == native.WindowsJobObservation(9, True, 0)
        assert api.members == 0
    assert [event for event in api.events if event[0] == "stop-job"] == [("stop-job", 11)]
    assert ("stop-suspended-root", 22) not in api.events
    assert api.events[-2:] == [("close", 11), ("close", 22)]
    with pytest.raises(native.WindowsJobError, match="already closed"):
        process.wait(1)


@pytest.mark.parametrize("where", ["startup_cleanup", "membership", "resume"])
def test_failed_launch_never_yields_and_cleans_only_owned_handles(monkeypatch, where):
    api = _FakeApi(fail_on=where)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with pytest.raises(OSError):
        with _open():
            pytest.fail("unverified or unresumed process escaped")
    assert {event[1] for event in api.events if event[0] == "close"} == {11, 22, 33}
    if where == "resume":
        assert ("stop-job", 11) in api.events
        assert ("stop-suspended-root", 22) not in api.events
    else:
        assert ("stop-suspended-root", 22) in api.events
        assert ("resume", 33) not in api.events


def test_cleanup_failure_keeps_body_error_and_job_close_fails_safe(monkeypatch):
    api = _FakeApi()
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    failure = ValueError("fixture primary")
    with pytest.raises(ValueError) as error:
        with _open():
            api.fail_on = "query"
            raise failure
    assert error.value is failure
    assert any("settlement is unconfirmed; job close is not confirmation" in note for note in failure.__notes__)
    assert api.events[-2:] == [("close", 11), ("close", 22)]


def test_root_exit_does_not_end_wait_while_job_members_remain(monkeypatch):
    api = _FakeApi(root_exited=True)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with _open() as process:
        with pytest.raises(TimeoutError, match="observation was not confirmed"):
            process.wait(0.002)
        assert ("stop-job", 11) not in api.events
    assert ("stop-job", 11) in api.events


def test_unconfirmed_cancellation_does_not_retry_native_termination_or_claim_last_close(monkeypatch):
    api = _FakeApi(root_exited=True)

    def accepted_request(job):
        api.events.append(("stop-job", job))  # Kernel accepted, but accounting stays nonzero.

    monkeypatch.setattr(api, "stop_job", accepted_request)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with pytest.raises(native.WindowsJobSettlementUnconfirmed, match="settlement is unconfirmed"):
        with native.open_windows_owned_job_process(
            _EXE, ["one argument"], cwd=_CWD, environment=_ENV, cleanup_timeout=0.002,
        ) as process:
            with pytest.raises(native.WindowsJobSettlementUnconfirmed) as outcome:
                process.terminate(0.002)
            assert isinstance(outcome.value.__cause__, TimeoutError)
    assert [event for event in api.events if event[0] == "stop-job"] == [("stop-job", 11)]
    assert api.events[-2:] == [("close", 11), ("close", 22)]
    assert api.members == 2  # Never misclassify CloseHandle itself as verified settlement.


@pytest.mark.parametrize(("exe", "cwd", "environment"), [
    ("worker.exe", _CWD, _ENV),
    (r"\\remote\path\worker.exe", _CWD, _ENV),
    (_EXE, r"C:\synthetic\..\elsewhere", _ENV),
    (_EXE, _CWD, {"EMPTY": "1"}),
    (_EXE, _CWD, {"SystemRoot": "a", "systemroot": "b"}),
    (_EXE, _CWD, {"SystemRoot": "a\0b"}),
])
def test_unprepared_inputs_never_enter_native_launch(monkeypatch, exe, cwd, environment):
    monkeypatch.setattr(native, "_windows_job_api", lambda: pytest.fail("unsafe input reached OS boundary"))
    with pytest.raises(ValueError):
        with native.open_windows_owned_job_process(exe, [], cwd=cwd, environment=environment):
            pytest.fail("invalid input launched")


def test_new_job_is_unnamed_noninherited_and_has_only_kill_on_close(monkeypatch):
    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    calls = []

    def create(attributes, name):
        assert attributes is None and name is None
        return 11

    def limits(job, kind, pointer, size):
        assert (job, kind, size) == (11, 9, c.sizeof(native._ExtendedLimits))
        value = c.cast(pointer, c.POINTER(native._ExtendedLimits)).contents
        calls.append(value.basic.flags)
        assert value.basic.active_limit == 0
        return True

    monkeypatch.setattr(api, "_create_job", create, raising=False)
    monkeypatch.setattr(api, "_set_job", limits, raising=False)
    assert api.create_job() == 11
    assert calls == [0x2000]


@pytest.mark.parametrize("capture", [False, True, "duplex"])
def test_native_job_and_handle_attributes_are_exact_and_live_through_create(monkeypatch, capture):
    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    events = []
    lists = {}

    def null(*, readable, owned):
        handle = 44 if readable else 55
        owned.callback(events.append, ("close", handle))
        return handle

    def pipe_writer(fd, owned):
        handle = {6: 66, 7: 77}[fd]
        owned.callback(events.append, ("close", handle))
        return handle

    def pipe_reader(fd, owned):
        assert fd == 8
        owned.callback(events.append, ("close", 88))
        return 88

    expected_reader = 88 if capture == "duplex" else 44
    expected_writers = [66, 77] if capture else [55]

    def init(buffer, slots, flags, output):
        assert slots == 2 and flags == 0
        c.cast(output, c.POINTER(c.c_size_t)).contents.value = 128
        return buffer is not None

    def update(_attrs, flags, kind, handles, length, previous, count):
        assert (flags, previous, count) == (0, None, None)
        lists[kind] = (handles, length)
        return True

    def create(exe, args, proc_security, thread_security, inherit, flags, env, cwd, startup, output):
        assert events == [("thread-check", None)]
        assert (exe, proc_security, thread_security, inherit, flags, cwd) == (
            _EXE, None, None, True, 0x08080404, _CWD,
        )
        assert c.wstring_at(args) == _EXE and c.wstring_at(env) == "SystemRoot=C:\\Windows"
        assert set(lists) == {0x0002000D, 0x00020002}
        assert list(lists[0x0002000D][0]) == [11]
        assert list(lists[0x00020002][0]) == [expected_reader, *expected_writers]
        assert lists[0x0002000D][1] == c.sizeof(c.c_void_p)
        assert lists[0x00020002][1] == (1 + len(expected_writers)) * c.sizeof(c.c_void_p)
        cfg = c.cast(startup, c.POINTER(native._StartupInfoEx)).contents
        assert cfg.attributes and cfg.info.size == c.sizeof(native._StartupInfoEx)
        assert (cfg.info.flags, cfg.info.stdin, cfg.info.stdout, cfg.info.stderr) == (
            0x100, expected_reader, expected_writers[0], expected_writers[-1],
        )
        info = c.cast(output, c.POINTER(native._ProcessInformation)).contents
        info.process, info.thread, info.pid = 22, 33, 101
        events.append(("created-suspended", 22))
        return True

    monkeypatch.setattr(c, "get_last_error", lambda: 122, raising=False)
    monkeypatch.setattr(api, "_null", null)
    monkeypatch.setattr(api, "_pipe_writer", pipe_writer)
    monkeypatch.setattr(api, "_pipe_reader", pipe_reader, raising=False)
    monkeypatch.setattr(api, "_init_attributes", init, raising=False)
    monkeypatch.setattr(api, "_update_attribute", update, raising=False)
    monkeypatch.setattr(api, "_create", create, raising=False)
    monkeypatch.setattr(api, "require_no_thread_token", lambda: events.append(("thread-check", None)))
    monkeypatch.setattr(api, "_delete_attributes", lambda _: events.append(("attrs", "freed")), raising=False)
    process = native._ProcessInformation()
    kwargs = {"reader": 8} if capture == "duplex" else {}
    api.create_suspended(11, _EXE, _EXE, _CWD, "SystemRoot=C:\\Windows\0", process,
                         (6, 7) if capture else None, **kwargs)
    assert (process.process, process.thread, process.pid) == (22, 33, 101)
    assert events == [
        ("thread-check", None), ("created-suspended", 22), ("attrs", "freed"),
        *(("close", handle) for handle in reversed(expected_writers)), ("close", expected_reader),
    ]


def test_untrusted_caller_cannot_allocate_a_job(monkeypatch):
    api = _FakeApi(fail_on="caller")
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with pytest.raises(native.WindowsJobError, match="unverified effective caller"):
        with _open():
            pytest.fail("unverified caller launched")
    assert api.events == [("caller-admission", None)]


@pytest.mark.parametrize(("present", "last_error", "output", "allowed", "closed"), [
    (False, 1008, None, True, []),
    (False, 5, None, False, []),
    (False, 1008, 44, False, []),
    (True, 0, 44, False, [44]),
    (True, 0, None, False, []),
])
def test_native_thread_query_admits_only_unambiguous_absence(
    monkeypatch, present, last_error, output, allowed, closed,
):
    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    released = []

    def open_thread(thread, access, as_self, out):
        assert (thread, access, as_self) == (77, 8, False)
        c.cast(out, c.POINTER(c.c_void_p)).contents.value = output
        return present

    monkeypatch.setattr(api, "_thread", lambda: 77, raising=False)
    monkeypatch.setattr(api, "_open_thread_token", open_thread, raising=False)
    monkeypatch.setattr(api, "close", released.append)
    monkeypatch.setattr(c, "get_last_error", lambda: last_error, raising=False)
    if allowed:
        api.require_no_thread_token()
    else:
        with pytest.raises(native.WindowsJobError, match="thread (impersonation|token)"):
            api.require_no_thread_token()
    assert released == closed


@pytest.mark.parametrize(("elevated", "returned"), [(1, 4), (0, 0)])
def test_native_primary_token_requires_confirmed_unelevated(monkeypatch, elevated, returned):
    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    events = []

    def open_primary(process, access, out):
        assert (process, access) == (55, 8)
        c.cast(out, c.POINTER(c.c_void_p)).contents.value = 44
        return True

    def info(token, kind, result, size, actual):
        assert (token.value, kind, size) == (44, 20, 4)
        c.cast(result, c.POINTER(c.c_uint32)).contents.value = elevated
        c.cast(actual, c.POINTER(c.c_uint32)).contents.value = returned
        return True

    monkeypatch.setattr(api, "require_no_thread_token", lambda: events.append("thread"))
    monkeypatch.setattr(api, "_process", lambda: 55, raising=False)
    monkeypatch.setattr(api, "_open_process_token", open_primary, raising=False)
    monkeypatch.setattr(api, "_token_info", info, raising=False)
    monkeypatch.setattr(api, "close", events.append)
    with pytest.raises(native.WindowsJobError, match="unelevated primary token"):
        api.require_primary_caller()
    assert events == ["thread", 44]


@pytest.mark.skipif(os.name == "nt", reason="non-Windows boundary")
def test_unsupported_host_never_launches_native_job():
    with pytest.raises(native.WindowsJobError, match="unavailable"):
        with _open():
            pytest.fail("unsupported platform started a job")


class _CaptureApi(_FakeApi):
    def __init__(self, *, hold_output=False, data=(b"fixture out", b"fixture err")):
        super().__init__(root_exited=True)
        self.hold_output = hold_output
        self.data = data
        self.members = 2 if hold_output else 0
        self.writers = ()
        self.held = []

    def create_suspended(self, job, exe, args, cwd, env, out, writers):
        super().create_suspended(job, exe, args, cwd, env, out)
        self.writers = writers
        for fd, data in zip(writers, self.data, strict=True):
            assert not os.get_inheritable(fd) and os.get_blocking(fd)
            assert os.write(fd, data) == len(data)
            if self.hold_output:
                self.held.append(os.dup(fd))

    def resume(self, thread):
        for fd in self.writers:
            with pytest.raises(OSError) as error:
                os.fstat(fd)
            assert error.value.errno == errno.EBADF
        super().resume(thread)

    def stop_job(self, job):
        for fd in self.held:
            os.close(fd)
        self.held.clear()
        super().stop_job(job)


def _capture(*, limit=64, timeout=2.0):
    return native.capture_windows_owned_job_output(
        _EXE, ["one argument"], cwd=_CWD, environment=_ENV,
        timeout=timeout, max_output_bytes=limit,
    )


@pytest.mark.asyncio
async def test_captured_streams_are_distinct_and_same_job_settles(monkeypatch):
    api = _CaptureApi()
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    captured = await _capture()
    assert captured == native.WindowsOwnedJobCapture(
        b"fixture out", b"fixture err", native.WindowsJobObservation(9, True, 0),
    )
    assert ("stop-job", 11) not in api.events
    assert api.events[-2:] == [("close", 11), ("close", 22)]


@pytest.mark.asyncio
async def test_output_limit_stops_owned_job_even_with_signaled_root(monkeypatch):
    from ash.sandbox.process_utils import ProcessOutputLimitExceeded

    api = _CaptureApi(hold_output=True, data=(b"abcdefghijkl", b""))
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with pytest.raises(ProcessOutputLimitExceeded) as error:
        await _capture(limit=5)
    assert (error.value.stdout, error.value.stderr) == (b"abcde", b"")
    assert error.value.interrupted is True
    assert api.events.count(("stop-job", 11)) == 1
    assert not api.held and api.members == 0
    assert api.events[-2:] == [("close", 11), ("close", 22)]


@pytest.mark.asyncio
async def test_repeated_cancellation_settles_job_before_unwinding_read_ends(monkeypatch):
    api = _CaptureApi(hold_output=True)
    resume, cleanup, permit = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_resume, original_stop, original_active = api.resume, api.stop_job, api.active

    def on_resume(thread):
        original_resume(thread)
        resume.set()

    def on_stop(job):
        assert job == 11
        cleanup.set()

    def active(job):
        if cleanup.is_set() and permit.is_set() and api.members:
            original_stop(job)
        return original_active(job)

    monkeypatch.setattr(api, "resume", on_resume)
    monkeypatch.setattr(api, "stop_job", on_stop)
    monkeypatch.setattr(api, "active", active)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    task = asyncio.create_task(_capture())
    try:
        await asyncio.wait_for(resume.wait(), 2)
        task.cancel("primary")
        await asyncio.wait_for(cleanup.wait(), 2)
        task.cancel("repeat")
        await asyncio.sleep(0)
    finally:
        permit.set()
    with pytest.raises(asyncio.CancelledError, match="primary") as error:
        await task
    assert any("repeated cancellation" in note for note in error.value.__notes__)
    assert api.events.count(("stop-job", 11)) == 1
    assert not api.held and api.members == 0
    assert api.events[-2:] == [("close", 11), ("close", 22)]


@pytest.mark.asyncio
async def test_job_timeout_settles_without_waiting_for_output_eof(monkeypatch):
    api = _CaptureApi(hold_output=True)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    with pytest.raises(TimeoutError):
        await _capture(timeout=0.05)
    assert api.events.count(("stop-job", 11)) == 1
    assert not api.held and api.members == 0
    assert api.events[-2:] == [("close", 11), ("close", 22)]


@pytest.mark.asyncio
async def test_invalid_output_limit_does_not_obtain_native_api(monkeypatch):
    monkeypatch.setattr(native, "_windows_job_api", lambda: pytest.fail("capture entered native code"))
    with pytest.raises(ValueError, match="output budget"):
        await _capture(limit=0)


def test_capture_duplicates_only_explicit_pipe_writer(monkeypatch):
    from contextlib import ExitStack

    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    closed = []
    monkeypatch.setattr(api, "close", closed.append)
    monkeypatch.setattr(api, "_process", lambda: 101, raising=False)
    monkeypatch.setattr(api, "_file_type", lambda handle: 3 if handle in (701, 702) else 2, raising=False)
    monkeypatch.setattr(native, "_descriptor_handle", lambda fd: {13: 701, 14: 703}[fd])

    def duplicate(source, handle, target, output, access, inherit, flags):
        assert (source, handle, target, access, inherit, flags) == (101, 701, 101, 0, True, 2)
        c.cast(output, c.POINTER(c.c_void_p)).contents.value = 702
        return True

    def handle_info(handle, result):
        assert handle == 702
        c.cast(result, c.POINTER(c.c_uint32)).contents.value = 1
        return True

    monkeypatch.setattr(api, "_duplicate", duplicate, raising=False)
    monkeypatch.setattr(api, "_handle_information", handle_info, raising=False)
    with ExitStack() as owned:
        with pytest.raises(native.WindowsJobError, match="anonymous pipe"):
            api._pipe_writer(14, owned)
        assert api._pipe_writer(13, owned) == 702
        assert closed == []
    assert closed == [702]


def test_duplex_input_duplicate_owns_output_before_dispatch(monkeypatch):
    from contextlib import ExitStack

    api = native._WindowsJobApi.__new__(native._WindowsJobApi)
    closed = []
    monkeypatch.setattr(api, "close", closed.append)
    monkeypatch.setattr(api, "_process", lambda: 101, raising=False)
    monkeypatch.setattr(api, "_file_type", lambda handle: 3, raising=False)
    monkeypatch.setattr(native, "_descriptor_handle", lambda fd: 701)

    def duplicate(source, handle, target, output, access, inherit, flags):
        c.cast(output, c.POINTER(c.c_void_p)).contents.value = 702
        raise OSError("synthetic failure after native output slot was populated")

    monkeypatch.setattr(api, "_duplicate", duplicate, raising=False)
    with pytest.raises(OSError, match="output slot"):
        with ExitStack() as owned:
            api._pipe_reader(13, owned)
    assert closed == [702]


@pytest.mark.skipif(os.name != "nt", reason="native Windows anonymous pipe modes")
def test_owned_duplex_input_parent_writer_is_nonblocking_under_backpressure():
    with native._capture_duplex_pipes() as pipes:
        with pipes.open_stdin_reader() as child_reader:
            assert pipes.stdin is not None
            assert not os.get_inheritable(child_reader)
            assert not os.get_inheritable(pipes.stdin)
            assert os.get_blocking(child_reader) and not os.get_blocking(pipes.stdin)
            assert os.write(pipes.stdin, b"fixture") == 7
            assert os.read(child_reader, 7) == b"fixture"
            blocked = False
            for _ in range(1024):
                try:
                    written = os.write(pipes.stdin, b"x" * 1024)
                except BlockingIOError:
                    blocked = True
                    break
                if written == 0:
                    blocked = True
                    break
            assert blocked, "parent input pipe did not demonstrate bounded backpressure"


@pytest.mark.asyncio
async def test_unconfirmed_async_cleanup_preserves_primary_timeout(monkeypatch):
    api = _CaptureApi(hold_output=True)

    def accepted_without_observation(job):
        api.events.append(("stop-job", job))

    monkeypatch.setattr(api, "stop_job", accepted_without_observation)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    try:
        with pytest.raises(TimeoutError) as error:
            await native.capture_windows_owned_job_output(
                _EXE, ["one argument"], cwd=_CWD, environment=_ENV,
                timeout=0.02, cleanup_timeout=0.02, max_output_bytes=64,
            )
        assert any("settlement is unconfirmed" in note for note in error.value.__notes__)
        assert api.events.count(("stop-job", 11)) == 1
        assert api.members == 2  # Context exit is not a second settlement proof.
        assert api.events[-2:] == [("close", 11), ("close", 22)]
    finally:
        for fd in api.held:
            os.close(fd)


@pytest.mark.asyncio
async def test_pending_direct_caller_cancellation_prevents_any_launch(monkeypatch):
    monkeypatch.setattr(native, "_windows_job_api", lambda: pytest.fail("pending cancel entered native code"))
    task = asyncio.current_task()
    assert task is not None
    task.cancel("pending before direct await")
    with pytest.raises(asyncio.CancelledError, match="pending before direct await"):
        await _capture()
    task.uncancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["resume", "thread-close"])
async def test_capture_failed_start_with_owned_job_yields_during_rollback(monkeypatch, phase):
    api = _CaptureApi(hold_output=True)
    requested, permitted = asyncio.Event(), asyncio.Event()
    startup_error = OSError("fixture startup failure")
    original_resume, original_close, original_stop, original_active = (
        api.resume, api.close, api.stop_job, api.active,
    )

    def resume(thread):
        if phase == "resume":
            raise startup_error
        original_resume(thread)

    def close(handle):
        if handle == 33 and phase == "thread-close":
            raise startup_error
        original_close(handle)

    def request(job):
        assert job == 11
        requested.set()

    def active(job):
        if requested.is_set() and permitted.is_set() and api.members:
            original_stop(job)
        return original_active(job)

    def refuse_synchronous_cleanup(*_):
        pytest.fail("captured startup attempted synchronous job polling")

    monkeypatch.setattr(api, "resume", resume)
    monkeypatch.setattr(api, "close", close)
    monkeypatch.setattr(api, "stop_job", request)
    monkeypatch.setattr(api, "active", active)
    monkeypatch.setattr(native.WindowsOwnedJobProcess, "_close", refuse_synchronous_cleanup)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    task = asyncio.create_task(_capture())
    try:
        try:
            await asyncio.wait_for(requested.wait(), 1)
            assert not task.done()
            assert ("close", 22) not in api.events and api.members > 0
        finally:
            permitted.set()
        with pytest.raises(OSError, match="fixture startup failure") as error:
            await task
        assert error.value is startup_error
        assert api.events.count(("stop-job", 11)) == 1
        assert not api.held and api.members == 0
        assert api.events[-2:] == [("close", 11), ("close", 22)]
    finally:
        try:
            await asyncio.gather(task, return_exceptions=True)
        finally:
            for fd in api.held:
                os.close(fd)


@pytest.mark.asyncio
async def test_capture_unverified_suspended_root_rolls_back_asynchronously(monkeypatch):
    api = _CaptureApi()
    requested, permitted = asyncio.Event(), asyncio.Event()
    startup_error = OSError("fixture membership failure")

    def fail_membership(process, job):
        assert (process, job) == (22, 11)
        raise startup_error

    def request_root(process):
        assert process == 22
        requested.set()

    def exited(process, milliseconds=0):
        assert process == 22 and milliseconds == 0
        return permitted.is_set()

    def fail_blocking(*_):
        pytest.fail("captured startup attempted synchronous root wait")

    monkeypatch.setattr(api, "verify_member", fail_membership)
    monkeypatch.setattr(api, "request_stop_unresumed_root", request_root, raising=False)
    monkeypatch.setattr(api, "root_exited", exited)
    monkeypatch.setattr(api, "stop_unresumed_root", fail_blocking)
    monkeypatch.setattr(native, "_windows_job_api", lambda: api)
    task = asyncio.create_task(_capture())
    try:
        await asyncio.wait_for(requested.wait(), 1)
        assert not task.done() and ("close", 22) not in api.events
    finally:
        permitted.set()
        outcomes = await asyncio.gather(task, return_exceptions=True)
    assert outcomes == [startup_error]
    assert not any(event == "resume" for event, _ in api.events)
    assert api.events[-3:] == [("close", 33), ("close", 22), ("close", 11)]
