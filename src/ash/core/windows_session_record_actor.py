"""Synthetic session record qualification with retained Windows worker custody."""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Literal

from ash.core import windows_session_record_wire as wire
from ash.core.session_record import SessionInsertRow
from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory, WindowsSessionFileLease
from ash.core.windows_sqlite_actor import _IMAGE_LIMIT, _WorkerReceipt, _owned_qualification_worker, _verify_worker_hello
from ash.core.windows_sqlite_wire import WireError
from ash.safety.windows_anchored_read import _FILE_STANDARD_INFO, _FileStandardInfo, retain_pinned_windows_directory
from ash.safety.windows_private_file import (
    WindowsPrivateStagedFile, _windows_private_api, inspect_private_windows_database_sidecars,
    pin_private_windows_database_main,
)


@dataclass(frozen=True)
class WindowsSessionRecordQualification:
    outcome: Literal["committed", "absent", "unknown"]
    session_id: str
    create_acknowledged: bool
    write_pid: int | None
    reconcile_pid: int | None
    row: dict[str, Any] | None


def _qualify_record_under_pin(
    expected_path: PureWindowsPath, staged: WindowsPrivateStagedFile, fields: dict[str, Any],
    expected_row: SessionInsertRow, verify: Callable[[], None], cancel: threading.Event,
    uncertainty: threading.Event, expected_base_sha256: str, timeout: float,
) -> WindowsSessionRecordQualification:
    session_id = expected_row.session_id
    expected = expected_row._asdict()
    write_pid = reconcile_pid = None
    attempted = acknowledged = mismatch = verification_failed = False
    write_receipt = _WorkerReceipt()

    def result(outcome: Literal["committed", "absent", "unknown"], row=None) -> WindowsSessionRecordQualification:
        return WindowsSessionRecordQualification(outcome, session_id, acknowledged, write_pid, reconcile_pid, row)

    def database() -> dict[str, Any]:
        return {"path": str(expected_path), "volume": staged.identity.volume_serial_number,
                "file_id": staged.identity.file_id.hex()}

    def checked_verify() -> None:
        nonlocal verification_failed
        try:
            verify()
        except BaseException:
            verification_failed = True
            raise

    try:
        with _owned_qualification_worker(
            expected_path, checked_verify, cancel, uncertainty, timeout, expected_base_sha256, write_receipt,
            mode="create", parse_reply=partial(wire.parse_reply, mode="create"),
        ) as (owner, transport, digest, nonce):
            write_pid = owner.pid

            def request(operation: str, sequence: int, **extra: Any) -> dict[str, Any]:
                return transport.request({"version": 2, "nonce": nonce, "id": sequence, "op": operation, **extra}, timeout)

            hello = request("hello", 0, database=database(), mode="create")
            _verify_worker_hello(hello, pid=owner.pid, path=str(expected_path), digest=digest)
            checked_verify()
            # HELLO is only acknowledged after the fixed worker has checked
            # actual schema and empty sessions, under this exact held lease.
            # A partial send is conservatively an attempted create.
            attempted = True
            created = request("create", 1, row=fields)["row"]
            if created != expected:
                mismatch = True
                raise WireError("Session qualification create receipt mismatch")
            acknowledged = True
            checked_verify()
            if request("read", 2, session_id=session_id)["row"] != expected:
                mismatch = True
                raise WireError("Session qualification read receipt mismatch")
            checked_verify()
            request("close", 3)
    except Exception:
        # The create may have committed. No business operation is replayed.
        pass

    if (not attempted or mismatch or verification_failed or cancel.is_set() or uncertainty.is_set()
            or not write_receipt.terminal_and_released):
        return result("unknown")
    try:
        checked_verify()
    except Exception:
        return result("unknown")

    read_receipt = _WorkerReceipt()
    try:
        with _owned_qualification_worker(
            expected_path, checked_verify, cancel, uncertainty, timeout, expected_base_sha256, read_receipt,
            mode="reconcile", parse_reply=partial(wire.parse_reply, mode="reconcile"),
        ) as (owner, transport, digest, nonce):
            reconcile_pid = owner.pid

            def read_request(operation: str, sequence: int, **extra: Any) -> dict[str, Any]:
                return transport.request({"version": 2, "nonce": nonce, "id": sequence, "op": operation, **extra}, timeout)

            hello = read_request("hello", 0, database=database(), mode="reconcile")
            _verify_worker_hello(hello, pid=owner.pid, path=str(expected_path), digest=digest)
            checked_verify()
            observed = read_request("read", 1, session_id=session_id)["row"]
            checked_verify()
            read_request("close", 2)
    except Exception:
        return result("unknown")
    if (verification_failed or cancel.is_set() or uncertainty.is_set() or not read_receipt.terminal_and_released
            or reconcile_pid is None or read_receipt.settlement is None or read_receipt.settlement.root_exit_code != 0):
        return result("unknown")
    try:
        checked_verify()
    except Exception:
        return result("unknown")
    if observed == expected:
        return result("committed", observed)
    if observed is None and not acknowledged:
        return result("absent")
    return result("unknown")


def qualify_supervised_session_record(
    directory: WindowsSessionCoordinationDirectory, *, expected_path: PureWindowsPath,
    staged: WindowsPrivateStagedFile, fields: dict[str, Any], cancel: threading.Event,
    uncertainty: threading.Event, expected_base_sha256: str, timeout: float = 5.0,
) -> WindowsSessionRecordQualification:
    """Qualify one synthetic record; no real store or runtime admission.

    Caller owns the initially empty, current-schema staged private image and
    exclusive trusted namespace, retains the original directory and excludes
    unrelated writers and concurrent source/base interpreter modifications.
    Settle both worker jobs while keeping the same exclusive lease and pin.
    """
    from ash.core.session import normalize_project_path

    current = threading.current_thread()
    if current is threading.main_thread() or current.daemon:
        raise RuntimeError("Session qualification requires a dedicated non-daemon supervisor")
    if not 0 < timeout <= 30:
        raise ValueError("Invalid session qualification timeout")
    fields = dict(fields)
    expected_row = wire.root_insert_row(fields)
    if expected_row.project_path != normalize_project_path(str(expected_path.parent)):
        raise ValueError("Session qualification requires the canonical synthetic project path")
    api = _windows_private_api()
    with retain_pinned_windows_directory(directory.handle, directory_identity=directory.identity) as retained:
        binding = WindowsSessionCoordinationDirectory(retained, directory.identity)
        lease = WindowsSessionFileLease(str(expected_path), binding, exclusive=True)
        primary: BaseException | None = None
        try:
            lease.acquire()
            with pin_private_windows_database_main(
                retained, directory_identity=binding.identity, expected_path=expected_path,
            ) as database:
                if (database.identity != staged.identity or database.initial_size != staged.size
                        or not 100 <= staged.size <= _IMAGE_LIMIT):
                    raise OSError("Session qualification staged image identity or size changed")

                def observe() -> tuple[str, ...]:
                    present = inspect_private_windows_database_sidecars(
                        retained, directory_identity=binding.identity, database=database, expected_path=expected_path,
                    )
                    allowed = {expected_path.name, f".{expected_path.name}.ash-lock"} | {expected_path.name + suffix for suffix in present}
                    names = set()
                    for entry in Path(expected_path.parent).iterdir():
                        if entry.name not in allowed or entry.name in names:
                            raise OSError("Session qualification sibling inventory changed")
                        names.add(entry.name)
                    if names != allowed or "-journal" in present:
                        raise OSError("Session qualification sibling inventory changed")
                    size = api.storage._query_as(database.handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                    if not 100 <= size <= _IMAGE_LIMIT:
                        raise OSError("Session qualification database size exceeded its bound")
                    return present

                def verify() -> None:
                    observe()

                if observe() or api.read_bounded_file_digest(database.handle, staged.size) != staged.sha256:
                    raise OSError("Session qualification initial image does not match its staged receipt")
                header = api.read_database_header(database.handle)
                if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                    raise OSError("Session qualification requires a staged rollback image before WAL")
                result = _qualify_record_under_pin(
                    expected_path, staged, fields, expected_row, verify, cancel, uncertainty,
                    expected_base_sha256, timeout,
                )
                try:
                    verify()
                except Exception:
                    return replace(result, outcome="unknown", row=None)
                return result
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                lease.close()
            except BaseException:
                if primary is None:
                    raise
                primary.add_note("Closing the session qualification lease also failed")
