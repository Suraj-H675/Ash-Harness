"""Real current-schema SessionStore parity for the bounded history projection."""

import sqlite3
from contextlib import closing

import pytest

from ash.commands.sessions import render_session_summaries
from ash.core.session import normalize_project_path


def test_bounded_history_projection_matches_actual_session_store(current_session_schema, tmp_path):
    from ash.core.session import _hydrate_session_summary
    from ash.core.session_history import read_bounded_current_project_summaries

    anchor, store = current_session_schema
    project = normalize_project_path(tmp_path / "project")
    other = normalize_project_path(tmp_path / "other")
    parent = store.create_session(project, model="synthetic/model")
    other_session = store.create_session(other, model="synthetic/other")
    with closing(store._connect()) as connection, connection:
        branch = store._create_session_record(connection, project, parent_session_id=parent.session_id,
                                              fork_message_count=0, branch_name="branch")
        connection.execute("UPDATE sessions SET title=?, updated_at=? WHERE session_id=?",
                           ("root title", "2027-01-02T01:00:00+00:00", parent.session_id)).close()
        connection.execute("UPDATE sessions SET updated_at=? WHERE session_id=?",
                           ("2027-01-02T02:00:00+00:00", branch.session_id)).close()
        connection.execute("UPDATE sessions SET updated_at=? WHERE session_id=?",
                           ("2027-01-02T03:00:00+00:00", other_session.session_id)).close()
        connection.execute("INSERT INTO messages(session_id, role, content) VALUES (?, 'user', 'synthetic text')",
                           (parent.session_id,)).close()
    expected = store.list_sessions(project_path=project, limit=20)
    assert [item.session_id for item in expected] == [branch.session_id, parent.session_id]
    assert expected[0].parent_session_id == parent.session_id and expected[1].message_count == 1
    rows = read_bounded_current_project_summaries(anchor, project, 20)
    actual = [_hydrate_session_summary(row) for row in rows]
    assert actual == expected
    assert render_session_summaries(actual) == render_session_summaries(expected)
    assert render_session_summaries(actual, json_output=True) == render_session_summaries(expected, json_output=True)
    assert len(read_bounded_current_project_summaries(anchor, project, 1)) == 1
    with pytest.raises(ValueError):
        read_bounded_current_project_summaries(anchor, project, 21)
    with closing(store._connect()) as connection, connection:
        connection.execute("UPDATE sessions SET context_summary=? WHERE session_id=?", ("x" * 8193, branch.session_id)).close()
    with pytest.raises((ValueError, sqlite3.DataError)):
        read_bounded_current_project_summaries(anchor, project, 20)
