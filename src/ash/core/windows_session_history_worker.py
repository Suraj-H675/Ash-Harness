"""Fixed WAL-aware read-only session-history worker for installed qualification."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path, PureWindowsPath
from typing import Any

from ash.core import windows_session_history_wire as wire, windows_sqlite_wire as frame
from ash.core.session_history import read_bounded_current_project_summaries
from ash.core.windows_session_record_worker import _require_schema
from ash.core.windows_sqlite_worker import _query, _read_exact, _reply
from ash.sqlite_utils import preferred_sqlite_journal_mode


def _request(nonce: str | None, sequence: int) -> dict[str, Any]:
    length = frame.frame_length(_read_exact(sys.stdin.buffer, 4))
    return wire.parse_request(_read_exact(sys.stdin.buffer, length), expected_nonce=nonce, expected_id=sequence)


def main() -> int:
    if os.name != "nt":
        return 2
    try:
        hello = _request(None, 0)
        nonce = hello["nonce"]
        path = PureWindowsPath(hello["database"]["path"])
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0,
                                     isolation_level=None, cached_statements=0)) as connection:
            _query(connection, "PRAGMA trusted_schema=OFF")
            _query(connection, "PRAGMA query_only=ON")
            _query(connection, "PRAGMA foreign_keys=ON")
            rows = _query(connection, "PRAGMA database_list")
            if (len(rows) != 1 or rows[0][:2] != (0, "main") or PureWindowsPath(rows[0][2]).parts != path.parts
                    or _query(connection, "PRAGMA trusted_schema") != [(0,)]
                    or _query(connection, "PRAGMA query_only") != [(1,)] or _query(connection, "PRAGMA foreign_keys") != [(1,)]
                    or preferred_sqlite_journal_mode() != "WAL" or _query(connection, "PRAGMA journal_mode") != [("wal",)]):
                raise frame.WireError("Unexpected session history database")
            _require_schema(connection)
            _reply(hello, {"pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version, "database_path": str(path),
                           "journal_mode": "wal", "module_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "schema_version": 24})
            request = _request(nonce, 1)
            results = read_bounded_current_project_summaries(connection, request["project_key"], request["limit"])
            _reply(request, {"rows": results})
            request = _request(nonce, 2)
        _reply(request, {"closed": True})
        return 0
    except (OSError, ValueError, sqlite3.Error, IndexError, TypeError):
        return 2
