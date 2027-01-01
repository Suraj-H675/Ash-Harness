"""Bounded native SQLite metadata qualification in an exclusive private namespace.

Stock SQLite's VFS reopens a pathname, not our HANDLE. This is a trusted
synthetic/owner-exclusive namespace qualification, not hostile same-user
binding, general session storage, WAL, or native runtime admission.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import PureWindowsPath

from ash.safety.windows_anchored_read import (
    WindowsStorageIdentity,
    _FileStandardInfo,
    _FILE_STANDARD_INFO,
)
from ash.safety.windows_private_file import (
    _inspect_private_windows_database_sidecars,
    _windows_private_api,
    pin_private_windows_database_main,
)


_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_TABLES = 256


@dataclass(frozen=True)
class WindowsPrivateSQLiteInspection:
    identity: WindowsStorageIdentity
    user_version: int
    application_id: int
    tables: tuple[str, ...]


def inspect_private_windows_sqlite(
    directory: int, *,
    directory_identity: WindowsStorageIdentity,
    expected_path: PureWindowsPath,
) -> WindowsPrivateSQLiteInspection:
    """Inspect fixed metadata of one existing rollback-journal SQLite image.

    Caller must own the exact live private directory and exclude all other
    namespace users throughout the operation. The read-only main pin denies
    ordinary write/delete sharing; no SQLite coordination lease is created
    for this isolated qualification. Ordinary production SQLite use still
    requires its separate coordination and namespace contract.
    """
    api = _windows_private_api()
    with pin_private_windows_database_main(
        directory, directory_identity=directory_identity,
        expected_path=expected_path, read_only=True,
    ) as database:
        if not 100 <= database.initial_size <= _MAX_IMAGE_BYTES:
            raise OSError("Windows private SQLite qualification requires a bounded image")
        header = api.read_database_header(database.handle)
        if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
            raise OSError("Windows private SQLite qualification requires a rollback-journal image")

        def verify() -> None:
            if _inspect_private_windows_database_sidecars(
                directory, directory_identity=directory_identity,
                database=database, expected_path=expected_path,
            ):
                raise OSError("Windows private SQLite qualification refuses existing sidecars")
            size = api.storage._query_as(
                database.handle, _FILE_STANDARD_INFO, _FileStandardInfo
            ).end_of_file
            if size != database.initial_size or api.read_database_header(database.handle) != header:
                raise OSError("Windows private SQLite image changed during qualification")

        verify()
        connection: sqlite3.Connection | None = None
        primary: BaseException | None = None
        try:
            connection = sqlite3.connect(
                expected_path.as_uri() + "?mode=ro", uri=True, timeout=1.0,
                isolation_level=None,
            )
            deadline = time.monotonic() + 5.0
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)

            def query(statement: str) -> list[tuple]:
                assert connection is not None
                with closing(connection.execute(statement)) as cursor:
                    return cursor.fetchall()

            query("PRAGMA query_only=ON")
            query("PRAGMA trusted_schema=OFF")
            if query("PRAGMA query_only") != [(1,)] or query("PRAGMA trusted_schema") != [(0,)]:
                raise OSError("Windows SQLite qualification could not enable read-only query safeguards")
            databases = query("PRAGMA database_list")
            if (
                len(databases) != 1 or databases[0][1] != "main"
                or PureWindowsPath(databases[0][2]).parts != expected_path.parts
            ):
                raise OSError("Windows SQLite qualification opened an unexpected database path")
            if query("PRAGMA journal_mode") != [("delete",)]:
                raise OSError("Windows SQLite qualification refuses non-DELETE journal mode")
            if query("PRAGMA quick_check(1)") != [("ok",)]:
                raise OSError("Windows private SQLite image failed quick_check")
            version = query("PRAGMA user_version")[0][0]
            application = query("PRAGMA application_id")[0][0]
            table_rows = query(
                "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name LIMIT 257"
            )
            if len(table_rows) > _MAX_TABLES or any(
                not isinstance(row[0], str) or len(row[0].encode("utf-8")) > 512
                for row in table_rows
            ):
                raise OSError("Windows private SQLite metadata exceeds qualification limits")
            verify()
            result = WindowsPrivateSQLiteInspection(
                identity=database.identity, user_version=int(version),
                application_id=int(application), tables=tuple(row[0] for row in table_rows),
            )
        except BaseException as exc:
            primary = exc
            raise
        finally:
            cleanup_error: BaseException | None = None
            try:
                if connection is not None:
                    connection.close()
            except BaseException as exc:
                cleanup_error = exc
            try:
                verify()
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc
                else:
                    cleanup_error.add_note("Post-close SQLite pin/sidecar verification also failed.")
            if cleanup_error is not None:
                if primary is None:
                    raise cleanup_error
                primary.add_note("Closing or rechecking private SQLite qualification also failed.")
        return result
