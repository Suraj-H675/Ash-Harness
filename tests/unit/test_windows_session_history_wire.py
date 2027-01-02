"""Fixed bounded history protocol; no child process or install."""

import pytest

from ash.core import windows_sqlite_wire as frame


_NONCE = "a" * 32
_PROJECT = r"C:\synthetic\project"
_ROW = {"session_id": "synthetic-id", "project_path": _PROJECT, "title": "title",
        "created_at": "2027-01-02T01:02:03+00:00", "updated_at": "2027-01-02T01:02:03+00:00",
        "message_count": 1, "model": "synthetic/model", "parent_session_id": None,
        "root_session_id": "synthetic-id", "fork_message_count": None, "branch_name": "",
        "depth": 0, "context_summary": ""}


def _list(**extra):
    return {"version": 3, "nonce": _NONCE, "id": 1, "op": "list", "project_key": _PROJECT, "limit": 2, **extra}


def _payload(value):
    return frame.encode_frame(value)[4:]


def test_history_wire_fixed_project_and_limit_only():
    from ash.core import windows_session_history_wire as wire

    assert wire.parse_request(_payload(_list()), expected_nonce=_NONCE, expected_id=1) == _list()
    for bad in ({"limit": 21}, {"limit": True}, {"project_key": r"C:\synthetic\..\project"},
                {"query": "text"}, {"all_projects": True}, {"sql": "SELECT 1"}, {"op": "create"}):
        with pytest.raises(frame.WireError):
            wire.parse_request(_payload(_list(**bad)), expected_nonce=_NONCE, expected_id=1)


def test_history_reply_exact_rows_and_frame_budget():
    from ash.core import windows_session_history_wire as wire

    base = {"version": 3, "nonce": _NONCE, "id": 1, "op": "list", "ok": True}

    def parse(rows):
        return wire.parse_reply(_payload({**base, "result": {"rows": rows}}), nonce=_NONCE, sequence=1,
                                operation="list", project_key=_PROJECT, limit=2)

    assert parse([_ROW])["result"]["rows"] == [_ROW]
    assert parse([])["result"]["rows"] == []
    for bad in ([_ROW, _ROW], [{**_ROW, "project_path": r"C:\other"}],
                [{**_ROW, "context_summary": "x" * 8193}], [{**_ROW, "depth": True}],
                [{**_ROW, "updated_at": "bad-date"}], [{**_ROW, "sql": "anything"}]):
        with pytest.raises(frame.WireError):
            parse(bad)


def test_history_materialization_budget_counts_json_escaping_before_frame():
    from ash.core.session_history import validate_bounded_summary_rows

    rows = [{**_ROW, "session_id": str(index), "context_summary": "\x01" * 5000} for index in range(20)]
    with pytest.raises(ValueError, match="byte budget"):
        validate_bounded_summary_rows(rows, project_key=_PROJECT, limit=20)
