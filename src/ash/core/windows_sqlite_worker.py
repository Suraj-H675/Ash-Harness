"""Fixed read-only SQLite worker, invoked only by its supervised parent."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO

from ash.core import windows_sqlite_wire as wire


def _read_exact(stream: BinaryIO, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        chunk = stream.read(length - len(data))
        if not chunk:
            raise wire.WireError("Incomplete worker frame")
        data.extend(chunk)
    return bytes(data)


def _request(stream: BinaryIO, nonce: str | None, sequence: int) -> dict[str, Any]:
    length = wire.frame_length(_read_exact(stream, 4))
    return wire.parse_request(_read_exact(stream, length), expected_nonce=nonce, expected_id=sequence)


def _reply(request: dict[str, Any], result: dict[str, Any]) -> None:
    frame = wire.encode_frame({
        "version": request["version"], "nonce": request["nonce"], "id": request["id"],
        "op": request["op"], "ok": True, "result": result,
    })
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()


def _query(connection: sqlite3.Connection, statement: str, maximum: int = 1) -> list[tuple]:
    with closing(connection.cursor()) as cursor:
        cursor.execute(statement)
        rows = cursor.fetchmany(maximum + 1)
        if len(rows) > maximum:
            raise wire.WireError("Worker metadata limit exceeded")
        return rows


def _inspect(connection: sqlite3.Connection) -> dict[str, Any]:
    if _query(connection, "PRAGMA quick_check(1)") != [("ok",)]:
        raise wire.WireError("Worker SQLite integrity check failed")
    return {
        "user_version": _query(connection, "PRAGMA user_version")[0][0],
        "application_id": _query(connection, "PRAGMA application_id")[0][0],
        "tables": [row[0] for row in _query(
            connection, "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name LIMIT 257", 256,
        )],
    }


def main() -> int:
    if os.name != "nt":
        return 2
    try:
        hello = _request(sys.stdin.buffer, None, 0)
        nonce = hello["nonce"]
        database = hello["database"]
        path = PureWindowsPath(database["path"])
        # This path check is not authority: only the parent holds the exact
        # verified private namespace, file pin and coordination lease.
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=1.0,
            isolation_level=None, cached_statements=0,
        )) as connection:
            _query(connection, "PRAGMA query_only=ON")
            _query(connection, "PRAGMA trusted_schema=OFF")
            rows = _query(connection, "PRAGMA database_list")
            if (
                len(rows) != 1 or rows[0][:2] != (0, "main")
                or PureWindowsPath(rows[0][2]).parts != path.parts
                or _query(connection, "PRAGMA query_only") != [(1,)]
                or _query(connection, "PRAGMA trusted_schema") != [(0,)]
                or _query(connection, "PRAGMA journal_mode") != [("delete",)]
            ):
                raise wire.WireError("Worker opened an unexpected database")
            _reply(hello, {
                "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version,
                "database_path": str(path), "journal_mode": "delete",
                "module_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            })
            sequence = 1
            while True:
                request = _request(sys.stdin.buffer, nonce, sequence)
                if request["op"] == "close":
                    break
                _reply(request, _inspect(connection))
                sequence += 1
        # A successful close acknowledgement is not process settlement. The
        # parent independently waits for the held root and its entire job.
        _reply(request, {"closed": True})
        return 0
    except (OSError, ValueError, sqlite3.Error, IndexError, TypeError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
