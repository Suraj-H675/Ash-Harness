"""Exact current-schema record parity using only test-owned memory databases."""

import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

def test_shared_session_insert_matches_production_current_schema(tmp_path, current_session_schema):
    from ash.core.session_record import SessionInsertRow, insert_session_record

    anchor, store = current_session_schema
    with closing(sqlite3.connect(":memory:")) as clone:
        clone.deserialize(anchor.serialize())
        clone.row_factory = sqlite3.Row
        model = store.create_session(str(tmp_path), model="synthetic-model", permission_mode="plan", exclude_discovered_skills=True)
        expected = dict(anchor.execute("SELECT * FROM sessions WHERE session_id=?", (model.session_id,)).fetchone())
        row = SessionInsertRow(**{name: expected[name] for name in SessionInsertRow._fields})
        with clone:
            insert_session_record(clone, row)
        assert dict(clone.execute("SELECT * FROM sessions WHERE session_id=?", (model.session_id,)).fetchone()) == expected
        with pytest.raises(sqlite3.IntegrityError), clone:
            insert_session_record(clone, row)
        assert clone.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
        assert dict(clone.execute("SELECT * FROM sessions WHERE session_id=?", (model.session_id,)).fetchone()) == expected


def test_fixed_session_worker_validates_schema_and_exact_root_transaction(current_session_schema):
    from ash.core import windows_session_record_worker as worker
    from ash.core.windows_sqlite_wire import WireError

    row = {
        "session_id": str(uuid4()), "project_path": r"C:\synthetic\project",
        "created_at": "2027-01-02T01:02:03+00:00", "updated_at": "2027-01-02T01:02:04+00:00",
        "model": "synthetic-model", "permission_mode": "plan", "exclude_discovered_skills": False,
    }
    anchor, _store = current_session_schema
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as clone:
        clone.deserialize(anchor.serialize())
        worker._require_schema(clone)
        worker._require_empty_sessions(clone)
        assert worker._read_root_row(clone, row["session_id"]) is None
        created = worker._create_root_record(clone, row)
        assert created == worker._read_root_row(clone, row["session_id"])
        with pytest.raises(sqlite3.IntegrityError):
            worker._create_root_record(clone, row)
        assert not clone.in_transaction and worker._read_root_row(clone, row["session_id"]) == created
        with pytest.raises(WireError, match="empty"):
            worker._require_empty_sessions(clone)
        clone.execute("UPDATE sessions SET title='unexpected'").close()
        with pytest.raises(WireError, match="defaults"):
            worker._read_root_row(clone, row["session_id"])
        clone.execute("DELETE FROM schema_migrations WHERE version=24").close()
        with pytest.raises(WireError, match="schema"):
            worker._require_schema(clone)
