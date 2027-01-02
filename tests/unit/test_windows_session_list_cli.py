"""Exact Windows history-only CLI grammar and supervisor custody controls."""

from pathlib import PureWindowsPath

import pytest


_CWD = PureWindowsPath(r"C:\synthetic\project")
_DB = r"C:\synthetic\home\.ash\profiles\qa\db"
_ARGS = ["--profile", "qa", "--db-directory", _DB, "sessions", "list", "--limit", "2", "--json"]


@pytest.mark.parametrize("pairs,settled,accepted", [
    ((), True, True),
    ((("-wal", 0), ("-shm", 32768)), True, True),
    ((("-wal", 0),), True, False),
    ((("-shm", 32768),), True, False),
    ((("-wal", 1), ("-shm", 32768)), True, False),
    ((("-wal", 0), ("-shm", 65536)), True, False),
    ((("-wal", 0), ("-shm", 0)), True, False),
    ((("-journal", 0),), False, False),
    ((("-wal", 0),), False, True),
    ((("-shm", 0),), False, True),
    ((("-wal", 1),), False, False),
    ((("-shm", 65536),), False, False),
])
def test_native_history_sidecar_policy_requires_clean_bounded_pair(pairs, settled, accepted):
    from ash.core.windows_session_history_actor import _require_history_sidecars
    from ash.safety.windows_anchored_read import WindowsStorageIdentity
    from ash.safety.windows_private_file import WindowsPrivateDatabaseSidecar

    present = tuple(WindowsPrivateDatabaseSidecar(suffix, WindowsStorageIdentity(1, bytes([i]) * 16), size)
                    for i, (suffix, size) in enumerate(pairs, 1))
    if accepted:
        _require_history_sidecars(present, settled=settled)
    else:
        with pytest.raises(OSError):
            _require_history_sidecars(present, settled=settled)


def test_native_history_sidecar_policy_retains_observed_identity():
    from ash.core.windows_session_history_actor import _require_history_sidecars
    from ash.safety.windows_anchored_read import WindowsStorageIdentity
    from ash.safety.windows_private_file import WindowsPrivateDatabaseSidecar

    wal = WindowsPrivateDatabaseSidecar("-wal", WindowsStorageIdentity(1, b"w" * 16), 0)
    shm = WindowsPrivateDatabaseSidecar("-shm", WindowsStorageIdentity(1, b"s" * 16), 32768)
    observed = {}
    _require_history_sidecars((wal, shm), settled=True, observed=observed)
    _require_history_sidecars((), settled=True, observed=observed)
    _require_history_sidecars((wal, shm), settled=True, observed=observed)
    changed = WindowsPrivateDatabaseSidecar("-shm", WindowsStorageIdentity(1, b"x" * 16), 32768)
    with pytest.raises(OSError, match="identity changed"):
        _require_history_sidecars((wal, changed), settled=True, observed=observed)


def test_native_history_grammar_requires_explicit_exact_options():
    from ash.core.windows_session_list_cli import _parse_explicit_session_list

    parsed = _parse_explicit_session_list(_ARGS, {"ASH_WORKSPACE_ROOT": str(_CWD)}, _CWD)
    assert parsed.profile == "qa" and parsed.db_directory == PureWindowsPath(_DB)
    assert parsed.workspace == _CWD and parsed.limit == 2 and parsed.json_output
    for invalid in (
        ["sessions", "list"], _ARGS[2:], _ARGS[:4] + ["sessions"],
        ["--prof", "qa", *_ARGS[2:]], ["--profile", "other", *_ARGS],
        [*_ARGS, "--limit", "3"], [*_ARGS, "--json"], [*_ARGS, "--query", "x"],
        [*_ARGS, "--all-projects"], [*_ARGS, "--session", "x"], [*_ARGS, "--prompt", "x"],
        [*_ARGS, "--unknown"], [*_ARGS[:6], "--limit", "21"],
        ["--profile", "qa", "--db-directory", r"C:\synthetic\..\db", "sessions", "list"],
    ):
        with pytest.raises(ValueError):
            _parse_explicit_session_list(invalid, {"ASH_WORKSPACE_ROOT": str(_CWD)}, _CWD)
    for env in ({}, {"ASH_WORKSPACE_ROOT": r"C:\other"}, {"ASH_WORKSPACE_ROOT": r"C:\synthetic\.\project"}):
        with pytest.raises(ValueError):
            _parse_explicit_session_list(_ARGS, env, _CWD)


def test_wait_repeated_interruptions_requires_supervisor_completion():
    from threading import Event
    from ash.core.windows_session_list_cli import _wait_for_supervisor

    cancel, uncertainty = Event(), Event()
    uncertainty.set()
    calls = []
    outcomes = iter([KeyboardInterrupt(), False, KeyboardInterrupt(), True])

    class Completion:
        def wait(self, _timeout):
            outcome = next(outcomes)
            calls.append(outcome)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    notices = []
    assert _wait_for_supervisor(Completion(), cancel, uncertainty, lambda: notices.append("waiting"))
    assert cancel.is_set() and len(calls) == 4 and notices == ["waiting"]


def test_broken_uncertainty_notice_cannot_abandon_supervisor_completion():
    from threading import Event
    from ash.core.windows_session_list_cli import _wait_for_supervisor

    cancel, uncertainty = Event(), Event()
    uncertainty.set()
    observations = iter([False, False, True])
    calls = []

    class Completion:
        def wait(self, _timeout):
            observed = next(observations)
            calls.append(observed)
            return observed

    notices = []

    def broken_notice():
        notices.append(True)
        raise OSError("synthetic closed stderr")

    assert not _wait_for_supervisor(Completion(), cancel, uncertainty, broken_notice)
    assert calls == [False, False, True] and notices == [True]


def test_windows_dispatch_routes_only_session_list_before_runtime_loading(monkeypatch, capsys):
    from ash import cli
    from ash.core import windows_session_list_cli as native

    calls = []
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(native, "run_native_session_list", lambda argv: calls.append(argv) or 7)
    assert cli.main(_ARGS) == 7 and calls == [_ARGS]
    assert cli.main(["--prompt", "synthetic request"]) == 2
    assert cli.main(["sessions", "search", "--query", "synthetic"]) == 2
    assert calls == [_ARGS]
    assert "Native Windows" in capsys.readouterr().err


def test_recognized_malformed_native_list_cannot_echo_unknown_argument(monkeypatch, capsys):
    from ash import cli
    from ash.core.windows_session_list_cli import recognizes_native_session_list

    monkeypatch.setattr(cli.sys, "platform", "win32")
    assert recognizes_native_session_list(_ARGS)
    assert not recognizes_native_session_list(["--prompt", "sessions list"])
    assert not recognizes_native_session_list(["sessions", "list", "--help"])
    assert cli.main([*_ARGS[:-1], "--unexpected", "SYNTHETIC_PRIVATE_CANARY"]) == 2
    captured = capsys.readouterr()
    assert "SYNTHETIC_PRIVATE_CANARY" not in captured.err + captured.out
    assert "Native Windows session list requires explicit" in captured.err


def test_supervisor_interrupt_at_start_waits_for_owner_release(monkeypatch):
    from ash.core import windows_session_list_cli as native

    options = native._parse_explicit_session_list(_ARGS, {"ASH_WORKSPACE_ROOT": str(_CWD)}, _CWD)
    prior = object()
    handlers = []
    released = []
    original_thread = native.threading.Thread

    def set_signal(_signum, handler):
        handlers.append(handler)
        return prior

    class InterruptAtStart(original_thread):
        def start(self):
            super().start()
            handlers[0](native.signal.SIGINT, None)
            handlers[0](native.signal.SIGINT, None)

    def operation(_options, cancel, _uncertainty):
        assert cancel.wait(2), "main did not deliver cooperative cancellation"
        released.append(True)
        return "synthetic result"

    monkeypatch.setattr(native.signal, "signal", set_signal)
    monkeypatch.setattr(native.threading, "Thread", InterruptAtStart)
    monkeypatch.setattr(native, "_supervise_list", operation)
    with pytest.raises(InterruptedError):
        native._run_supervisor(options)
    assert released == [True] and handlers[-1] is prior


def test_supervisor_interrupt_before_start_or_start_failure_never_waits_for_missing_owner(monkeypatch):
    from ash.core import windows_session_list_cli as native

    options = native._parse_explicit_session_list(_ARGS, {"ASH_WORKSPACE_ROOT": str(_CWD)}, _CWD)
    prior = object()
    handlers = []

    def set_signal(_signum, handler):
        handlers.append(handler)
        if len(handlers) == 1:
            handler(native.signal.SIGINT, None)
        return prior

    def no_owner(*_args, **_kwargs):
        pytest.fail("cancel before startup must not dispatch an owner")

    monkeypatch.setattr(native.signal, "signal", set_signal)
    monkeypatch.setattr(native.threading, "Thread", no_owner)
    monkeypatch.setattr(native, "_wait_for_supervisor", no_owner)
    with pytest.raises(InterruptedError):
        native._run_supervisor(options)
    assert handlers[-1] is prior

    handlers.clear()

    def regular_signal(_signum, handler):
        handlers.append(handler)
        return prior

    class FailedStart:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(native.signal, "signal", regular_signal)
    monkeypatch.setattr(native.threading, "Thread", FailedStart)
    with pytest.raises(RuntimeError, match="startup failure"):
        native._run_supervisor(options)
    assert handlers[-1] is prior
