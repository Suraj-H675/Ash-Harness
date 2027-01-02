"""Shared session summary projection and bounded current-project qualification."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any


def session_summary_query(where: str, order: str) -> str:
    """Compose the existing internal trusted SQL fragments, never wire input."""
    return f"""
        SELECT s.session_id, s.project_path, s.title, s.created_at,
               COALESCE(s.updated_at, s.created_at) AS updated_at,
               COUNT(m.message_id) AS message_count, s.model,
               s.parent_session_id, s.root_session_id,
               s.fork_message_count, s.branch_name, s.depth
               , s.context_summary
        FROM sessions s
        LEFT JOIN messages m ON m.session_id = s.session_id
        {where}
        GROUP BY s.session_id
        ORDER BY {order}
        LIMIT ?
        """


_TEXT_LIMITS = {
    "session_id": 128, "project_path": 4096, "title": 4096, "created_at": 64,
    "updated_at": 64, "model": 512, "parent_session_id": 128, "root_session_id": 128,
    "branch_name": 512, "context_summary": 8192,
}
_NULLABLE = {"title", "model", "parent_session_id", "root_session_id", "branch_name", "context_summary"}
_COUNTS = {"message_count", "fork_message_count", "depth"}
_MAX_LIST = 20
_MAX_ROW_BYTES = 32768
_MAX_LIST_BYTES = 240 * 1024


def validate_bounded_summary_rows(rows: object, *, project_key: str, limit: int) -> list[dict[str, Any]]:
    if type(limit) is not int or not 1 <= limit <= _MAX_LIST:
        raise ValueError("Session history qualification limit must be 1..20")
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError("Session history qualification row count exceeded its limit")
    seen = set()
    total = 0
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(_TEXT_LIMITS) | _COUNTS:
            raise ValueError("Session history qualification row shape is invalid")
        for name, maximum in _TEXT_LIMITS.items():
            value = row[name]
            if value is None and name in _NULLABLE:
                continue
            if not isinstance(value, str) or len(value.encode("utf-8")) > maximum or "\x00" in value:
                raise ValueError("Session history qualification text exceeds its bound or is invalid")
        for name in _COUNTS:
            value = row[name]
            if value is None and name != "message_count":
                continue
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                raise ValueError("Session history qualification count is invalid")
        if not row["session_id"] or row["session_id"] in seen or row["project_path"] != project_key:
            raise ValueError("Session history qualification row identity is invalid")
        seen.add(row["session_id"])
        for field in ("created_at", "updated_at"):
            datetime.fromisoformat(row[field])
        encoded = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        total += len(encoded) + 1
        if total > _MAX_LIST_BYTES:
            raise ValueError("Session history qualification result exceeds its byte budget")
    return rows


def read_bounded_current_project_summaries(connection: sqlite3.Connection, project_key: str, limit: int) -> list[dict[str, Any]]:
    if type(limit) is not int or not 1 <= limit <= _MAX_LIST:
        raise ValueError("Session history qualification limit must be 1..20")
    if not isinstance(project_key, str) or not project_key or len(project_key.encode("utf-8")) > _TEXT_LIMITS["project_path"]:
        raise ValueError("Session history qualification project key is invalid")
    # Bound the SQLite row/string allocation before fetching into Python; no
    # change to the existing production query or caller-wide limits.
    previous = connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, min(previous, _MAX_ROW_BYTES))
    try:
        with closing(connection.execute(session_summary_query("WHERE s.project_key = ?", "updated_at DESC"),
                                        (project_key, limit))) as cursor:
            if cursor.description is None:
                raise ValueError("Session history qualification projection is missing")
            names = tuple(column[0] for column in cursor.description)
            rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchmany(limit + 1)]
        return validate_bounded_summary_rows(rows, project_key=project_key, limit=limit)
    finally:
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous)
