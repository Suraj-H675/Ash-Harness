"""Existing native profile-store authority only; no CLI or runtime admission."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from ash.core.windows_session_coordination import WindowsSessionCoordinationDirectory, WindowsSessionFileLease
from ash.profiles import DEFAULT_PROFILE, validate_profile_name
from ash.safety.windows_anchored_read import _check_handle, _storage_leaf_bytes
from ash.safety.windows_private_file import (
    WindowsPinnedDatabaseFile, inspect_private_windows_database_sidecars,
    open_existing_private_windows_database_directory, pin_private_windows_database_main, verify_private_windows_database_directory,
)
from ash.safety.windows_workspace_read import _workspace_directory_chain, _workspace_read_api


@dataclass(frozen=True)
class WindowsExistingProfileDatabase:
    """Borrowed exact directory/main handles valid only inside admission scope."""

    directory: WindowsSessionCoordinationDirectory
    database: WindowsPinnedDatabaseFile
    path: PureWindowsPath
    verify: Callable[[], None]


def _explicit_profile_database_directory(profile: str, db_directory: Path, *, home: Path) -> Path:
    if not profile or not profile.strip():
        raise ValueError("Windows existing profile admission needs an explicit profile")
    name = validate_profile_name(profile)
    state = home / ".ash"
    expected = state / "db" if name == DEFAULT_PROFILE else state / "profiles" / name / "db"
    # Path equality on Windows folds case. The conventional name is exact;
    # no resolution through symlinks, junctions, or aliases is authorized.
    if (not expected.is_absolute() or not db_directory.is_absolute()
            or len(expected.drive) != 2 or not expected.drive[0].isascii() or not expected.drive[0].isalpha()
            or expected.drive[1] != ":" or db_directory.parts != expected.parts):
        raise ValueError("Windows existing profile admission requires its exact conventional database directory")
    for name in expected.parts[1:]:
        _storage_leaf_bytes(name)
    return expected


@contextmanager
def open_existing_windows_profile_database(
    profile: str, db_directory: Path, *, home: Path,
) -> Iterator[WindowsExistingProfileDatabase]:
    """Hold every existing native directory, exact main and existing-only lease.

    Caller supplies the explicit trusted home and excludes unrelated writers
    in the private namespace. No config, active profile marker, creation,
    ACL repair, SQLite connection or runtime is admitted here.
    """
    if os.name != "nt":
        raise OSError("Windows profile admission requires native Windows")
    expected = _explicit_profile_database_directory(profile, db_directory, home=home)
    drive = Path(expected.drive + "\\")
    api = _workspace_read_api()
    # Open only the fixed drive root by path; all components below it use
    # the existing held relative-open directory chain. Keep the original
    # drive identity handle throughout the second owner's validated open.
    with api.open_root(drive) as drive_handle:
        root_info = api.info(drive_handle)
        _check_handle(root_info, directory=True)
        api.verify_path(drive_handle, drive, root=True)
        api.require_case_insensitive_directory(drive_handle)
        with _workspace_directory_chain(drive, expected.parts[1:-1], root_info.identity, allow_missing=False) as chain, ExitStack() as owners:
            if chain is None:
                raise OSError("Windows existing profile directory is missing")
            _, ancestor, verify_chain = chain
            verify_chain()
            final = owners.enter_context(open_existing_private_windows_database_directory(
                ancestor, parent_identity=api.info(ancestor).identity, expected_path=PureWindowsPath(expected),
            ))
            parent, identity = final.handle, final.identity
            directory = WindowsSessionCoordinationDirectory(parent, identity)
            path = PureWindowsPath(expected) / "sessions.db"

            def verify_directories() -> None:
                _check_handle(api.info(drive_handle), directory=True, expected=root_info.identity)
                api.verify_path(drive_handle, drive, root=True)
                api.require_case_insensitive_directory(drive_handle)
                verify_chain()
                api.require_case_insensitive_directory(parent)
                verify_private_windows_database_directory(parent, directory_identity=identity, expected_path=path.parent)

            verify_directories()
            lease = WindowsSessionFileLease(str(path), directory, exclusive=True, existing_only=True)
            primary: BaseException | None = None
            try:
                lease.acquire()
                verify_directories()
                with pin_private_windows_database_main(parent, directory_identity=identity, expected_path=path) as database:
                    def verify() -> None:
                        verify_directories()
                        inspect_private_windows_database_sidecars(parent, directory_identity=identity, database=database, expected_path=path)
                        verify_directories()

                    verify()
                    try:
                        yield WindowsExistingProfileDatabase(directory, database, path, verify)
                    except BaseException as exc:
                        try:
                            verify()
                        except BaseException:
                            exc.add_note("Windows existing profile post-verification also failed")
                        raise
                    else:
                        verify()
            except BaseException as exc:
                primary = exc
                raise
            finally:
                try:
                    lease.close()
                except BaseException:
                    if primary is None:
                        raise
                    primary.add_note("Closing the existing Windows profile lease also failed")
