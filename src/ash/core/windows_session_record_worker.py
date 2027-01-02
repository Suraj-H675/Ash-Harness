"""Synthetic current-schema session write/readback worker, not a runtime store."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path, PureWindowsPath
from typing import Any

from ash.core import windows_session_record_wire as wire, windows_sqlite_wire as frame
from ash.core.session_record import SessionInsertRow, insert_session_record
from ash.core.windows_sqlite_worker import _query, _read_exact, _reply
from ash.sqlite_utils import configure_sqlite_journal_mode, preferred_sqlite_journal_mode

_DEFAULTS = {
    "title": "", "context_summary": "", "context_summary_message_count": 0,
    "total_tokens": 0, "total_cost_inr": 0, "total_cost_usd": 0,
    "total_prompt_tokens": 0, "total_completion_tokens": 0, "total_cache_read_tokens": 0,
    "total_cache_write_tokens": 0, "estimated_prompt_tokens": 0,
    "estimated_completion_tokens": 0, "estimated_cost_usd": 0, "pricing_unknown_turns": 0,
}


def _require_schema(connection: sqlite3.Connection) -> None:
    if (
        _query(connection, "SELECT version FROM schema_migrations ORDER BY version LIMIT 25", 24)
        != [(version,) for version in range(1, wire._SCHEMA + 1)]
        or _query(connection, "SELECT type FROM sqlite_schema WHERE name='sessions'") != [("table",)]
        or {row[1] for row in _query(connection, "PRAGMA table_info(sessions)", 64)}
        != set(SessionInsertRow._fields) | set(_DEFAULTS)
        or _query(connection, "SELECT name FROM sqlite_schema WHERE type='trigger' AND tbl_name='sessions' LIMIT 1")
        or _query(connection, "PRAGMA quick_check(1)") != [("ok",)]
    ):
        raise frame.WireError("Unexpected session qualification schema")


def _read_root_row(connection: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    with closing(connection.cursor()) as cursor:
        cursor.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        rows = cursor.fetchmany(2)
        if not rows:
            return None
        if len(rows) != 1 or cursor.description is None:
            raise frame.WireError("Unexpected session qualification row count")
        row = dict(zip((column[0] for column in cursor.description), rows[0], strict=True))
    if set(row) != set(SessionInsertRow._fields) | set(_DEFAULTS):
        raise frame.WireError("Unexpected session qualification row shape")
    if any(row[key] != value for key, value in _DEFAULTS.items()):
        raise frame.WireError("Unexpected session qualification row defaults")
    result = {key: row[key] for key in SessionInsertRow._fields}
    if not wire._valid_row(result) or result["session_id"] != session_id:
        raise frame.WireError("Unexpected session qualification row")
    return result


def _require_empty_sessions(connection: sqlite3.Connection) -> None:
    if _query(connection, "SELECT COUNT(*) FROM sessions") != [(0,)]:
        raise frame.WireError("Session qualification requires an initially empty store")


def _create_root_record(connection: sqlite3.Connection, fields: object) -> dict[str, Any]:
    row = wire.root_insert_row(fields)
    connection.execute("BEGIN IMMEDIATE").close()
    try:
        insert_session_record(connection, row)
        observed = _read_root_row(connection, row.session_id)
        if observed is None or observed != row._asdict():
            raise frame.WireError("Session qualification inserted unexpected row")
        connection.commit()
        return observed
    except BaseException as primary:
        try:
            connection.rollback()
        except BaseException:
            primary.add_note("Session qualification rollback also failed")
        raise


def _request(mode: str, nonce: str | None, sequence: int) -> dict[str, Any]:
    length = frame.frame_length(_read_exact(sys.stdin.buffer, 4))
    return wire.parse_request(_read_exact(sys.stdin.buffer, length), expected_nonce=nonce, expected_id=sequence, mode=mode)


def main(mode: str) -> int:
    if os.name != "nt" or mode not in {"create", "reconcile"}:
        return 2
    try:
        hello = _request(mode, None, 0)
        nonce = hello["nonce"]
        path = PureWindowsPath(hello["database"]["path"])
        writable = mode == "create"
        # Only the parent holds authority over the private directory, main
        # pin, sidecar inspection, and exclusive coordination lease.
        with closing(sqlite3.connect(
            path.as_uri() + ("?mode=rw" if writable else "?mode=ro"),
            uri=True, timeout=1.0, isolation_level=None, cached_statements=0,
        )) as connection:
            _query(connection, "PRAGMA trusted_schema=OFF")
            _query(connection, "PRAGMA foreign_keys=ON")
            if not writable:
                _query(connection, "PRAGMA query_only=ON")
            rows = _query(connection, "PRAGMA database_list")
            if (len(rows) != 1 or rows[0][:2] != (0, "main")
                    or PureWindowsPath(rows[0][2]).parts != path.parts
                    or _query(connection, "PRAGMA trusted_schema") != [(0,)]
                    or _query(connection, "PRAGMA foreign_keys") != [(1,)]
                    or _query(connection, "PRAGMA query_only") != [(0 if writable else 1,)]
                    or preferred_sqlite_journal_mode() != "WAL"):
                raise frame.WireError("Unexpected session qualification database")
            _require_schema(connection)
            if writable:
                _require_empty_sessions(connection)
                if configure_sqlite_journal_mode(connection) != "WAL":
                    raise frame.WireError("Session qualification requires WAL")
                _query(connection, "PRAGMA synchronous=FULL")
                if _query(connection, "PRAGMA synchronous") != [(2,)]:
                    raise frame.WireError("Session qualification requires FULL synchronous")
            if _query(connection, "PRAGMA journal_mode") != [("wal",)]:
                raise frame.WireError("Session qualification requires WAL")
            _reply(hello, {
                "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version, "database_path": str(path),
                "journal_mode": "wal", "module_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "mode": mode, "schema_version": wire._SCHEMA, "synchronous": 2 if writable else None,
            })
            sequence = 1
            expected_id = None
            if writable:
                request = _request(mode, nonce, sequence)
                result = _create_root_record(connection, request["row"])
                expected_id = result["session_id"]
                _reply(request, {"row": result})
                sequence += 1
            request = _request(mode, nonce, sequence)
            session_id = request["session_id"]
            if expected_id is not None and session_id != expected_id:
                raise frame.WireError("Session qualification read does not match created ID")
            _reply(request, {"row": _read_root_row(connection, session_id)})
            request = _request(mode, nonce, sequence + 1)
        _reply(request, {"closed": True})
        return 0
    except (OSError, ValueError, sqlite3.Error, IndexError, TypeError):
        return 2
