"""Fixed native store protocol; no SQLite or process authority in parser tests."""

import json

import pytest

from ash.core import windows_sqlite_wire as wire


_NONCE = "a" * 32
_DATABASE = {
    "path": r"C:\synthetic\private\sessions.db",
    "volume": 7,
    "file_id": "b" * 32,
}


def _request(operation="inspect", sequence=1, **extra):
    return {"version": 1, "nonce": _NONCE, "id": sequence, "op": operation, **extra}


def test_wire_frame_and_exact_request_shape():
    hello = _request("hello", 0, database=_DATABASE)
    frame = wire.encode_frame(hello)
    assert wire.frame_length(frame[:4]) == len(frame[4:])
    parsed = wire.parse_request(frame[4:], expected_nonce=None, expected_id=0)
    assert parsed == hello
    inspect = _request()
    assert wire.parse_request(wire.encode_frame(inspect)[4:], expected_nonce=_NONCE, expected_id=1) == inspect


@pytest.mark.parametrize("path", [
    r"C:\synthetic\private\.\sessions.db",
    r"C:\synthetic\\private\sessions.db",
    "C:/synthetic/private/sessions.db",
    r"C:\synthetic\private\..\sessions.db",
    r"C:\synthetic\private\NUL.db",
    r"C:\synthetic\private\sessions.db:stream",
    r"\\server\share\sessions.db",
])
def test_wire_hello_refuses_aliases_and_unsupported_paths(path):
    hello = _request("hello", 0, database={**_DATABASE, "path": path})
    with pytest.raises(wire.WireError):
        wire.parse_request(wire.encode_frame(hello)[4:], expected_nonce=None, expected_id=0)


@pytest.mark.parametrize("value", [
    _request(extra="unexpected"),
    _request("execute", sql="SELECT 1"),
    _request(sequence=True),
    _request(sequence=2),
    _request("hello", 1, database=_DATABASE),
    _request("close", 1, database=_DATABASE),
    _request(nonce="c" * 32),
])
def test_wire_refuses_malformed_or_wrong_sequence(value):
    with pytest.raises(wire.WireError):
        wire.parse_request(json.dumps(value).encode(), expected_nonce=_NONCE, expected_id=1)


@pytest.mark.parametrize("value", [
    b'{"version":1,"version":1}',
    b'{"version":NaN}',
    b'\xff',
    b'{"id":1e999}',
])
def test_wire_refuses_noncanonical_json(value):
    with pytest.raises(wire.WireError):
        wire.parse_request(value, expected_nonce=_NONCE, expected_id=1)


@pytest.mark.parametrize("header", [b"", b"\x00\x00\x00\x00", b"\xff\xff\xff\xff"])
def test_wire_refuses_oversized_or_invalid_frame_before_payload(header):
    with pytest.raises(wire.WireError):
        wire.frame_length(header)


def test_wire_reply_is_typed_and_bound_to_outstanding_operation():
    reply = {
        **_request(),
        "ok": True,
        "result": {"user_version": 17, "application_id": 21, "tables": ["evidence"]},
    }
    assert wire.parse_reply(wire.encode_frame(reply)[4:], nonce=_NONCE, sequence=1,
                            operation="inspect") == reply
    for invalid in (
        {**reply, "id": 2},
        {**reply, "op": "close"},
        {**reply, "result": {**reply["result"], "callback": "forbidden"}},
        {**reply, "result": {**reply["result"], "tables": ["x" * 513]}},
        {**reply, "result": {**reply["result"], "user_version": True}},
    ):
        with pytest.raises(wire.WireError):
            wire.parse_reply(wire.encode_frame(invalid)[4:], nonce=_NONCE, sequence=1,
                             operation="inspect")


def test_retained_settlement_does_not_unwind_on_observation_termination_or_sleep_error(monkeypatch):
    from types import SimpleNamespace
    from threading import Event

    from ash.core import windows_sqlite_actor as actor

    uncertainty = Event()
    terminal = actor.job.WindowsJobObservation(2, True, 0)
    calls = []
    observations = iter([RuntimeError("observation"), None, terminal])

    def observe():
        calls.append("observe")
        result = next(observations)
        if isinstance(result, BaseException):
            raise result
        return result

    def terminate():
        calls.append("terminate")
        raise RuntimeError("termination uncertain")

    def sleep(_):
        calls.append("sleep")
        if calls.count("sleep") == 1:
            raise InterruptedError("sleep interrupted")

    owner = SimpleNamespace(_observe_settlement=observe, _request_termination=terminate)
    startup = SimpleNamespace(owner=owner)
    monkeypatch.setattr(actor.time, "sleep", sleep)
    assert actor._settle_retained_startup(
        startup, graceful=False, uncertainty=uncertainty, timeout=1,
    ) is terminal
    assert uncertainty.is_set()
    assert calls == ["observe", "terminate", "sleep", "observe", "sleep", "observe"]


def test_actor_identity_diagnostics_keep_all_three_checks():
    from ash.core import windows_sqlite_actor as actor

    expected = r"C:\synthetic\private\sessions.db"
    hello = {"pid": 17, "database_path": expected, "module_sha256": "a" * 64}
    actor._verify_worker_hello(hello, pid=17, path=expected, digest="a" * 64)
    for field, value, diagnostic in (
        ("pid", 18, "pid=False path=True module=True"),
        ("database_path", "untrusted", "pid=True path=False module=True"),
        ("module_sha256", "b" * 64, "pid=True path=True module=False"),
    ):
        with pytest.raises(wire.WireError, match=diagnostic):
            actor._verify_worker_hello({**hello, field: value}, pid=17, path=expected, digest="a" * 64)


def test_qualification_worker_uses_direct_isolated_base_and_fixed_manifest(tmp_path):
    import hashlib
    import os
    import sys
    from pathlib import Path

    from ash.core import windows_sqlite_actor as actor

    if os.name != "nt":
        pytest.skip("native Windows qualification")
    base = Path(sys._base_executable).resolve(strict=True)
    base_digest = hashlib.sha256(base.read_bytes()).hexdigest()
    prefix = tmp_path / "fresh-cache"
    executable, arguments, digest = actor._qualification_worker_launch(
        cache_prefix=prefix, expected_base_sha256=base_digest,
    )
    assert Path(executable) == Path(sys._base_executable).resolve(strict=True)
    assert Path(executable) != Path(sys.executable)
    assert arguments[:4] == ("-I", "-S", "-B", "-c")
    root = Path(arguments[5])
    manifest = json.loads(arguments[6])
    assert tuple(manifest) == actor._WORKER_SOURCES
    assert all(hashlib.sha256((root / name).read_bytes()).hexdigest() == checksum for name, checksum in manifest.items())
    assert digest == manifest["ash/core/windows_sqlite_worker.py"]
    assert arguments[7] == str(prefix) and not prefix.exists()
    assert "sys.pycache_prefix = str(cache_prefix)" in arguments[4]
    with pytest.raises(OSError, match="base interpreter digest"):
        actor._qualification_worker_launch(cache_prefix=prefix, expected_base_sha256="0" * 64)
    prefix.mkdir()
    (prefix / "synthetic.pyc").write_bytes(b"stale cache")
    with pytest.raises(OSError, match="cache prefix"):
        actor._qualification_worker_launch(cache_prefix=prefix, expected_base_sha256=base_digest)
    assert (prefix / "synthetic.pyc").read_bytes() == b"stale cache"


@pytest.mark.parametrize("fault", ["malformed", "oversize", "truncated", "wrong-id"])
def test_real_duplex_transport_refuses_bounded_invalid_reply_without_replay(fault):
    import os
    from threading import Event

    from ash.core import windows_sqlite_actor as actor

    if os.name != "nt":
        pytest.skip("native Windows anonymous pipes")
    request = _request()
    expected = wire.encode_frame(request)
    response = {
        **request, "ok": True,
        "result": {"user_version": 17, "application_id": 21, "tables": ["evidence"]},
    }
    bad = {
        "malformed": b"\x00\x00\x00\x01{",
        "oversize": (wire.MAX_FRAME_BYTES + 1).to_bytes(4, "big"),
        "truncated": b"\x00\x00\x00\x05{}",
        "wrong-id": wire.encode_frame({**response, "id": 2}),
    }[fault]
    with actor.job._capture_duplex_pipes() as pipes:
        with pipes.open_stdin_reader() as reader:
            with pipes.output.open_writers() as (stdout, _stderr):
                assert os.write(stdout, bad) == len(bad)
            transport = actor._Transport(pipes, Event())
            with pytest.raises(wire.WireError):
                transport.request(request, timeout=1.0)
            os.set_blocking(reader, False)
            assert os.read(reader, len(expected) + 1) == expected
            with pytest.raises(BlockingIOError):
                os.read(reader, 1)


def test_actor_unknown_observation_retains_all_owner_scopes_until_terminal(tmp_path, monkeypatch):
    import hashlib
    import threading
    from contextlib import contextmanager
    from pathlib import PureWindowsPath
    from types import SimpleNamespace

    from ash.core import windows_sqlite_actor as actor

    identity = actor.WindowsStorageIdentity(7, b"\x01" * 16)
    header = b"SQLite format 3\x00" + b"\x00\x00\x01\x01" + b"\x00" * 80
    directory = actor.WindowsSessionCoordinationDirectory(1, identity)
    uncertainty = threading.Event()
    events = []
    live = set()
    custody = []
    terminal = actor.job.WindowsJobObservation(2, True, 0)
    observations = iter([RuntimeError("observe"), None, RuntimeError("observe again"), terminal])

    @contextmanager
    def scope(name, result):
        live.add(name)
        events.append(f"open:{name}")
        try:
            yield result
        finally:
            assert "terminal" in events
            events.append(f"close:{name}")
            live.remove(name)

    class Lease:
        def __init__(self, *_args, **_kwargs):
            pass

        def acquire(self):
            live.add("lease")
            events.append("open:lease")

        def close(self):
            assert "terminal" in events
            events.append("close:lease")
            live.remove("lease")

    def observe():
        custody.append(set(live))
        observed = next(observations, terminal)
        if isinstance(observed, BaseException):
            raise observed
        if observed is terminal:
            events.append("terminal")
        return observed

    def terminate():
        custody.append(set(live))
        events.append("terminate")
        raise RuntimeError("termination request uncertain")

    def release_job():
        assert "terminal" in events
        events.append("close:job")
        live.remove("job")

    owner = SimpleNamespace(pid=17, _observe_settlement=observe, _request_termination=terminate, _release_handles=release_job)

    def start(_output, *, reader):
        live.add("job")
        events.append("open:job")
        return owner

    @contextmanager
    def reader():
        yield 3

    def request(*_args):
        raise wire.WireError("synthetic primary failure")

    executable = tmp_path / "fake.exe"
    executable.write_bytes(b"no native launch")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    database = SimpleNamespace(handle=2, identity=identity, initial_size=len(header))
    api = SimpleNamespace(read_database_header=lambda _handle: header, storage=SimpleNamespace(
        _query_as=lambda *_args: SimpleNamespace(end_of_file=len(header)),
    ))
    startup = SimpleNamespace(owner=owner, start=start, _close_thread=lambda: None)
    pipes = SimpleNamespace(open_stdin_reader=reader, output=object())
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(actor, "_windows_private_api", lambda: api)
    monkeypatch.setattr(actor, "retain_pinned_windows_directory", lambda *_a, **_kw: scope("directory", 1))
    monkeypatch.setattr(actor, "WindowsSessionFileLease", Lease)
    monkeypatch.setattr(actor, "pin_private_windows_database_main", lambda *_a, **_kw: scope("pin", database))
    monkeypatch.setattr(actor, "inspect_private_windows_database_sidecars", lambda *_a, **_kw: ())
    monkeypatch.setattr(actor, "_qualification_worker_launch", lambda **_kw: (str(executable), (), digest))
    monkeypatch.setattr(actor.job, "_capture_duplex_pipes", lambda: scope("pipes", pipes))
    monkeypatch.setattr(actor.job, "_prepare_owned_job", lambda *_a, **_kw: startup)
    monkeypatch.setattr(actor._Transport, "request", request)
    monkeypatch.setattr(actor.time, "sleep", lambda _seconds: None)
    errors = []

    def supervise():
        try:
            actor.qualify_supervised_readonly_windows_store(
                directory, expected_path=PureWindowsPath(_DATABASE["path"]), expected_identity=identity,
                cancel=threading.Event(), uncertainty=uncertainty, expected_base_sha256=digest,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=supervise, daemon=False)
    thread.start()
    thread.join()
    assert len(errors) == 1 and str(errors[0]) == "synthetic primary failure"
    assert uncertainty.is_set() and not live
    assert len(custody) == 5 and all(owners == {"directory", "lease", "pin", "pipes", "job"} for owners in custody)
    assert events == ["open:directory", "open:lease", "open:pin", "open:pipes", "open:job", "terminate", "terminal", "close:job", "close:pipes", "close:pin", "close:lease", "close:directory"]
