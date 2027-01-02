"""Installed-wheel synthetic history qualification, not Windows runtime admission."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PureWindowsPath

from ash.commands.sessions import render_session_summaries
from ash.core import windows_session_history_wire as wire
from ash.core.installed_worker_provenance import InstalledWheelQualification
from ash.core.session import SessionSummary, _hydrate_session_summary, normalize_project_path
from ash.core.session_history import validate_bounded_summary_rows
from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory, WindowsSessionFileLease
from ash.core.windows_sqlite_actor import _IMAGE_LIMIT, _WorkerReceipt, _owned_qualification_worker, _verify_worker_hello
from ash.safety.windows_anchored_read import _FILE_STANDARD_INFO, _FileStandardInfo, retain_pinned_windows_directory
from ash.safety.windows_private_file import (
    WindowsPrivateStagedFile, _windows_private_api, inspect_private_windows_database_sidecars,
    pin_private_windows_database_main,
)


@dataclass(frozen=True)
class InstalledSessionHistoryQualification:
    pid: int
    wheel_sha256: str
    sessions: tuple[SessionSummary, ...]
    human: str
    json: str


def qualify_installed_session_history(
    directory: WindowsSessionCoordinationDirectory, *, expected_path: PureWindowsPath,
    staged: WindowsPrivateStagedFile, installed: InstalledWheelQualification, limit: int,
    cancel: threading.Event, uncertainty: threading.Event, expected_base_sha256: str, timeout: float = 5.0,
) -> InstalledSessionHistoryQualification:
    """Read exact synthetic current-project history through the installed worker.

    Caller owns a strict private namespace containing the existing WAL-mode
    image, excludes unrelated writers, and retains the trusted wheel, install,
    base interpreter and original directory unchanged through qualification.
    This doesn't open user profiles, config, or create/migrate a database.
    """
    current = threading.current_thread()
    if current is threading.main_thread() or current.daemon:
        raise RuntimeError("Installed history qualification requires a dedicated non-daemon supervisor")
    if not 0 < timeout <= 30 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Invalid installed history qualification bounds")
    project_key = normalize_project_path(str(expected_path.parent))
    api = _windows_private_api()
    with retain_pinned_windows_directory(directory.handle, directory_identity=directory.identity) as retained:
        binding = WindowsSessionCoordinationDirectory(retained, directory.identity)
        lease = WindowsSessionFileLease(str(expected_path), binding, exclusive=True)
        primary: BaseException | None = None
        try:
            lease.acquire()
            # SQLite may need WAL/SHM coordination even for its query-only
            # connection. Keep the verified share-RW/no-delete pin; it is
            # not permission to issue SQL writes or allow unrelated writers.
            with pin_private_windows_database_main(retained, directory_identity=binding.identity,
                                                   expected_path=expected_path) as database:
                if (database.identity != staged.identity or database.initial_size != staged.size
                        or not 100 <= staged.size <= _IMAGE_LIMIT):
                    raise OSError("Installed history qualification image identity or size changed")

                def observe() -> tuple[str, ...]:
                    present = inspect_private_windows_database_sidecars(retained, directory_identity=binding.identity,
                                                                        database=database, expected_path=expected_path)
                    allowed = {expected_path.name, f".{expected_path.name}.ash-lock"} | {expected_path.name + suffix for suffix in present}
                    names = set()
                    for entry in Path(expected_path.parent).iterdir():
                        if entry.name not in allowed or entry.name in names:
                            raise OSError("Installed history qualification sibling inventory changed")
                        names.add(entry.name)
                    if names != allowed or "-journal" in present:
                        raise OSError("Installed history qualification sibling inventory changed")
                    if api.storage._query_as(database.handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file != staged.size:
                        raise OSError("Installed history qualification image size changed")
                    return present

                def verify() -> None:
                    observe()

                if observe() or api.read_bounded_file_digest(database.handle, staged.size) != staged.sha256:
                    raise OSError("Installed history qualification initial image did not match its receipt")
                header = api.read_database_header(database.handle)
                if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x02\x02":
                    raise OSError("Installed history qualification requires an existing WAL image")
                receipt = _WorkerReceipt()
                with _owned_qualification_worker(
                    expected_path, verify, cancel, uncertainty, timeout, expected_base_sha256, receipt,
                    mode="history", installed=installed,
                    parse_reply=partial(wire.parse_reply, project_key=project_key, limit=limit),
                ) as (owner, transport, digest, nonce):
                    hello = transport.request({"version": 3, "nonce": nonce, "id": 0, "op": "hello", "database": {
                        "path": str(expected_path), "volume": staged.identity.volume_serial_number,
                        "file_id": staged.identity.file_id.hex(),
                    }}, timeout)
                    _verify_worker_hello(hello, pid=owner.pid, path=str(expected_path), digest=digest)
                    verify()
                    rows = transport.request({"version": 3, "nonce": nonce, "id": 1, "op": "list",
                                              "project_key": project_key, "limit": limit}, timeout)["rows"]
                    validate_bounded_summary_rows(rows, project_key=project_key, limit=limit)
                    verify()
                    transport.request({"version": 3, "nonce": nonce, "id": 2, "op": "close"}, timeout)
                if not receipt.terminal_and_released or uncertainty.is_set() or cancel.is_set():
                    raise OSError("Installed history qualification worker settlement was not verified")
                verify()
                if api.read_bounded_file_digest(database.handle, staged.size) != staged.sha256:
                    raise OSError("Installed history qualification changed the main image")
                sessions = [_hydrate_session_summary(row) for row in rows]
                return InstalledSessionHistoryQualification(owner.pid, installed.sha256, tuple(sessions),
                                                            render_session_summaries(sessions),
                                                            render_session_summaries(sessions, json_output=True))
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                lease.close()
            except BaseException:
                if primary is None:
                    raise
                primary.add_note("Closing installed history qualification lease also failed")
