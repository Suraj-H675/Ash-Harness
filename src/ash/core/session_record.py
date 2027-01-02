"""Internal SQL projection for a validated session record, independent of storage ownership."""

from __future__ import annotations

import sqlite3
from typing import NamedTuple


class SessionInsertRow(NamedTuple):
    session_id: str
    project_path: str
    project_key: str
    created_at: str
    updated_at: str
    model: str
    permission_mode: str
    parent_session_id: str | None
    root_session_id: str
    fork_message_count: int | None
    branch_name: str
    branch_summary: str
    depth: int
    exclude_discovered_skills: int


def insert_session_record(connection: sqlite3.Connection, row: SessionInsertRow) -> None:
    """Insert one already validated row without owning the transaction or connection."""
    cursor = connection.execute(
        """
        INSERT INTO sessions (
            session_id, project_path, project_key, created_at, updated_at,
            model, permission_mode, parent_session_id, root_session_id,
            fork_message_count, branch_name, branch_summary, depth, exclude_discovered_skills
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        row,
    )
    cursor.close()
