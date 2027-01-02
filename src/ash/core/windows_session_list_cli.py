"""Restricted native Windows existing-profile session listing entrypoint."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import NoReturn

from ash.profiles import validate_profile_name
from ash.safety.windows_anchored_read import _storage_leaf_bytes


@dataclass(frozen=True)
class _NativeListOptions:
    profile: str
    db_directory: PureWindowsPath
    workspace: PureWindowsPath
    limit: int
    json_output: bool


class _OptionsParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # Never echo an unsupported option or a possible credential value.
        raise ValueError("Unsupported Windows session list arguments")


def _exact_local_path(value: str) -> PureWindowsPath:
    path = PureWindowsPath(value)
    if (str(path) != value or not path.is_absolute() or len(path.drive) != 2
            or not path.drive[0].isascii() or not path.drive[0].isalpha() or path.drive[1] != ":"):
        raise ValueError("Windows session list needs an exact absolute local path")
    for name in path.parts[1:]:
        _storage_leaf_bytes(name)
    return path


def recognizes_native_session_list(argv: Sequence[str]) -> bool:
    """Recognize the restricted command before generic argparse can echo input."""
    if any(token in {"--help", "-h", "--version"} for token in argv):
        return False
    index = 0
    while index < len(argv):
        token = argv[index]
        flag = token.split("=", 1)[0]
        if flag not in {"--profile", "--db-directory"}:
            break
        index += 1 if "=" in token else 2
    if index >= len(argv) or argv[index] != "sessions":
        return False
    return index + 1 == len(argv) or argv[index + 1] == "list" or argv[index + 1].startswith("-")


def _parse_explicit_session_list(argv: Sequence[str], environ: Mapping[str, str], cwd: PureWindowsPath) -> _NativeListOptions:
    # A new restricted grammar, not permission to use any other CLI mode.
    # argparse's broad parser can accept abbreviations/last duplicate; neither
    # is admitted here. No default or active-profile fallback.
    allowed = {"--profile", "--db-directory", "--limit", "--json"}
    seen = set()
    for token in argv:
        if token.startswith("-"):
            flag = token.split("=", 1)[0]
            if flag not in allowed or flag in seen:
                raise ValueError("Unsupported or duplicate Windows session list argument")
            seen.add(flag)
    parser = _OptionsParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--db-directory", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    sessions = commands.add_parser("sessions", add_help=False, allow_abbrev=False)
    sessions.add_argument("action", choices=["list"])
    sessions.add_argument("--limit", type=int, default=20)
    sessions.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv))
    if not 1 <= args.limit <= 20:
        raise ValueError("Windows session list limit must be 1..20")
    if not args.profile.strip():
        raise ValueError("Windows session list requires an explicit profile")
    workspace = _exact_local_path(environ.get("ASH_WORKSPACE_ROOT", ""))
    if workspace.parts != cwd.parts:
        raise ValueError("Windows session list requires the explicit current workspace")
    return _NativeListOptions(validate_profile_name(args.profile), _exact_local_path(args.db_directory), workspace, args.limit, args.json)


def _wait_for_supervisor(completion: threading.Event, cancel: threading.Event, uncertainty: threading.Event,
                         notice: Callable[[], None], *, interrupted: bool = False,
                         interruption_requested: Callable[[], bool] = lambda: False) -> bool:
    """Wait for the owner-written completion, not an interruptible Thread.join."""
    noticed = False
    while True:
        try:
            interrupted = interrupted or interruption_requested()
            if interrupted:
                cancel.set()
            if completion.wait(0.1):
                return interrupted or interruption_requested()
            if not noticed and (interrupted or uncertainty.is_set()):
                noticed = True
                try:
                    notice()
                except Exception:
                    # Diagnostics are best-effort; a broken output stream
                    # cannot authorize abandoning the retained supervisor.
                    pass
        except KeyboardInterrupt:
            interrupted = True


def _supervise_list(options: _NativeListOptions, cancel: threading.Event, uncertainty: threading.Event) -> str:
    from ash.commands.sessions import render_session_summaries
    from ash.core.windows_profile_admission import open_existing_windows_local_directory, open_existing_windows_profile_database
    from ash.core.windows_session_history_actor import read_existing_profile_history
    from ash.core.windows_sqlite_actor import verify_profile_history_install

    expected_base_sha256 = verify_profile_history_install()
    if cancel.is_set():
        raise InterruptedError("Windows session list cancelled")
    # Acquire all scope owners inside the dedicated non-daemon supervisor.
    # The main thread never borrows or tears down these HANDLEs.
    with open_existing_windows_local_directory(Path(options.workspace)) as workspace:
        with open_existing_windows_profile_database(options.profile, Path(options.db_directory), home=Path.home()) as profile:
            sessions = read_existing_profile_history(profile, workspace, limit=options.limit, cancel=cancel,
                                                     uncertainty=uncertainty, expected_base_sha256=expected_base_sha256)
            return render_session_summaries(sessions, json_output=options.json_output)


def _run_supervisor(options: _NativeListOptions) -> str:
    completion = threading.Event()
    cancel = threading.Event()
    uncertainty = threading.Event()
    values: list[str] = []
    errors: list[BaseException] = []

    def supervise() -> None:
        try:
            values.append(_supervise_list(options, cancel, uncertainty))
        except BaseException as exc:
            errors.append(exc)
        finally:
            # This event is set only after the returned operation has unwound
            # every retained owner. An unconfirmed child keeps that operation
            # blocked and cannot publish this completion.
            completion.set()

    interrupted = False

    def on_interrupt(_number: int, _frame: object) -> None:
        # No lock acquisition, I/O or asynchronous exception while the owner
        # thread is being started or the main thread is observing completion.
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, on_interrupt)
    try:
        if interrupted:
            raise InterruptedError("Windows session list cancelled before startup")
        owner = threading.Thread(target=supervise, daemon=False)
        owner.start()
        interrupted = _wait_for_supervisor(
            completion, cancel, uncertainty,
            lambda: print("Waiting for the Windows session history worker to settle...", file=sys.stderr),
            interruption_requested=lambda: interrupted,
        ) or interrupted
    finally:
        signal.signal(signal.SIGINT, previous)
    if interrupted:
        raise InterruptedError("Windows session list cancelled")
    if errors:
        raise errors[0]
    if uncertainty.is_set() or len(values) != 1:
        raise OSError("Windows session list completion is uncertain")
    return values[0]


def run_native_session_list(argv: Sequence[str]) -> int:
    """Only the explicit existing-profile, current-project Windows history path."""
    json_output = "--json" in argv

    def refused(message: str, code: int = 2) -> int:
        if json_output:
            print(json.dumps({"error": message}, sort_keys=True))
        else:
            print(f"Error: {message}", file=sys.stderr)
        return code

    try:
        options = _parse_explicit_session_list(argv, os.environ, PureWindowsPath(Path.cwd()))
    except (ValueError, OSError):
        return refused("Native Windows session list requires explicit --profile, --db-directory, current ASH_WORKSPACE_ROOT and sessions list (limit 1..20). Other native runtime operations remain unsupported.")
    try:
        output = _run_supervisor(options)
    except (InterruptedError, KeyboardInterrupt):
        return refused("Native Windows session list cancelled.", 130)
    except Exception:
        return refused("Native Windows session list could not verify the existing private profile, installed worker or clean bounded WAL history. No session was opened for editing.")
    print(output)
    return 0
