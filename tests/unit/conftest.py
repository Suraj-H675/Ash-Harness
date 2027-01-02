"""Shared test-owned current session schema, never an actual user store."""

import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest


@pytest.fixture
def current_session_schema(monkeypatch):
    from ash.core.session import CURRENT_SCHEMA_VERSION, SessionStore

    uri = f"file:session-record-{uuid4().hex}?mode=memory&cache=shared"

    def connect():
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON").close()
        return connection

    with closing(connect()) as anchor:
        store = SessionStore.__new__(SessionStore)
        monkeypatch.setattr(store, "_connect", connect)
        store._init_db()
        store._migrate_if_needed(0)
        assert anchor.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert anchor.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        yield anchor, store
