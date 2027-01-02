"""Handle-bound Windows session database coordination, not SQLite admission."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PureWindowsPath

from ash.safety.session_file_lock import lock_windows_session_database_handle
from ash.safety.windows_anchored_read import (
    retain_pinned_windows_directory,
    WindowsStorageIdentity,
)
from ash.safety.windows_private_file import (
    open_existing_private_windows_database_lock,
    open_private_windows_database_lock,
    verify_private_windows_database_directory,
)
from ash.safety.windows_sqlite_readonly import (
    WindowsPrivateSQLiteInspection,
    inspect_private_windows_sqlite,
)


@dataclass(frozen=True)
class WindowsSessionCoordinationDirectory:
    """A trusted directory HANDLE borrowed from a future pinned DB backend.

    The directory owner keeps the trusted handle live through duplication.
    This coordinator then retains the exact open for the full lease. A raw
    SQLite pathname, stale handle, or plain file descriptor is not authority.
    Creating/opening the SQLite DB is a separate contract.
    """

    handle: int
    identity: WindowsStorageIdentity

    def coordination_key(self, db_path: str) -> tuple[WindowsStorageIdentity, str]:
        return self.identity, PureWindowsPath(db_path).name.casefold()


class WindowsSessionFileLease:
    """Keep exactly one native lock handle owner live until SessionStore releases."""

    def __init__(
        self, db_path: str, directory: WindowsSessionCoordinationDirectory, *, exclusive: bool, existing_only: bool = False,
    ) -> None:
        self._active = False
        self._started = False
        self._scope = self._hold(PureWindowsPath(db_path), directory, exclusive=exclusive, existing_only=existing_only)

    def acquire(self) -> None:
        if self._started:
            raise RuntimeError("Windows session database lease has already been used")
        self._started = True
        self._scope.__enter__()

    @contextmanager
    def _hold(
        self, database: PureWindowsPath, directory: WindowsSessionCoordinationDirectory,
        *, exclusive: bool, existing_only: bool,
    ) -> Iterator[None]:
        if os.name != "nt" or not database.is_absolute() or len(database.drive) != 2 or not database.name:
            raise OSError("Windows session database coordination requires a native absolute local path")
        try:
            with retain_pinned_windows_directory(
                directory.handle, directory_identity=directory.identity,
            ) as retained_parent:
                yield from self._hold_lock(database, retained_parent, directory.identity, exclusive=exclusive, existing_only=existing_only)
        finally:
            self._active = False

    def _hold_lock(
        self, database: PureWindowsPath, parent: int, identity: WindowsStorageIdentity,
        *, exclusive: bool, existing_only: bool,
    ) -> Iterator[None]:
        verify_private_windows_database_directory(
            parent, directory_identity=identity, expected_path=database.parent,
        )
        lock_name = f".{database.name}.ash-lock"
        scope = (open_existing_private_windows_database_lock(parent, lock_name, directory_identity=identity,
                                                           expected_parent_path=database.parent)
                 if existing_only else open_private_windows_database_lock(parent, lock_name, directory_identity=identity))
        with scope as handle:
            verify_private_windows_database_directory(
                parent, directory_identity=identity, expected_path=database.parent,
            )
            unlock = lock_windows_session_database_handle(handle, exclusive=exclusive)
            try:
                # The parent must still qualify after waiting for the byte lock.
                verify_private_windows_database_directory(
                    parent, directory_identity=identity, expected_path=database.parent,
                )
                # Set by the scope before returning to a caller. A failure
                # just after __enter__ can still unwind the same owners.
                self._active = True
                yield
            except BaseException as exc:
                try:
                    unlock()
                except OSError:
                    exc.add_note("Windows session database unlock also failed.")
                raise
            else:
                unlock()

    def close(self) -> None:
        if self._active:
            self._scope.__exit__(None, None, None)


def inspect_coordinated_private_windows_sqlite(
    directory: WindowsSessionCoordinationDirectory, *,
    expected_path: PureWindowsPath,
) -> WindowsPrivateSQLiteInspection:
    """Qualify an isolated read-only image under the existing exclusive lease.

    The caller retains the trusted private directory for the entire call.
    The persistent private coordination lock file may be created; the lease
    excludes cooperating users only, not unrelated same-owner namespace users.
    This is not writable SQLite, WAL, or SessionStore admission.
    """
    lease = WindowsSessionFileLease(str(expected_path), directory, exclusive=True)
    primary: BaseException | None = None
    try:
        lease.acquire()
        return inspect_private_windows_sqlite(
            directory.handle, directory_identity=directory.identity,
            expected_path=expected_path,
        )
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            lease.close()
        except BaseException:
            if primary is None:
                raise
            primary.add_note("Closing Windows SQLite coordination lease also failed.")
