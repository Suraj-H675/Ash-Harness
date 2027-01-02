"""Operation-specific synthetic session worker protocol, no native launch."""

from uuid import uuid4

import pytest

from ash.core import windows_sqlite_wire as frame


_NONCE = "a" * 32
_ID = str(uuid4())
_ROOT = {
    "session_id": _ID,
    "project_path": r"C:\synthetic\project",
    "created_at": "2027-01-02T01:02:03+00:00",
    "updated_at": "2027-01-02T01:02:04+00:00",
    "model": "synthetic-model",
    "permission_mode": "plan",
    "exclude_discovered_skills": True,
}


def _request(op, sequence, **fields):
    return {"version": 2, "nonce": _NONCE, "id": sequence, "op": op, **fields}


def _payload(message):
    return frame.encode_frame(message)[4:]


def test_create_wire_is_fixed_root_row_and_mode_sequence():
    from ash.core import windows_session_record_wire as wire

    message = _request("create", 1, row=_ROOT)
    request = wire.parse_request(_payload(message), expected_nonce=_NONCE, expected_id=1, mode="create")
    row = wire.root_insert_row(request["row"])
    assert row.session_id == row.root_session_id == _ID
    assert row.project_path == row.project_key == _ROOT["project_path"]
    assert row.parent_session_id is None and row.fork_message_count is None
    assert row.depth == 0 and row.branch_name == row.branch_summary == ""
    assert row.exclude_discovered_skills == 1
    with pytest.raises(frame.WireError):
        wire.parse_request(_payload(message), expected_nonce=_NONCE, expected_id=1, mode="reconcile")
    for changes in (
        {"session_id": "not-a-uuid"}, {"project_path": r"C:\synthetic\..\project"},
        {"created_at": "2027-01-02T01:02:03"}, {"updated_at": "2027-01-01T01:02:03+00:00"},
        {"permission_mode": "auto_approve"}, {"model": "actual-provider/model"},
        {"exclude_discovered_skills": 1}, {"sql": "SELECT 1"}, {"parent_session_id": _ID},
    ):
        with pytest.raises(frame.WireError):
            wire.parse_request(_payload(_request("create", 1, row={**_ROOT, **changes})),
                               expected_nonce=_NONCE, expected_id=1, mode="create")
    read = _request("read", 1, session_id=_ID)
    assert wire.parse_request(_payload(read), expected_nonce=_NONCE, expected_id=1, mode="reconcile") == read
    with pytest.raises(frame.WireError):
        wire.parse_request(_payload(read), expected_nonce=_NONCE, expected_id=1, mode="create")


def test_read_reply_exact_row_or_explicit_absence():
    from ash.core import windows_session_record_wire as wire

    row = wire.root_insert_row(_ROOT)._asdict()
    response = {**_request("read", 1), "ok": True, "result": {"row": row}}
    assert wire.parse_reply(_payload(response), nonce=_NONCE, sequence=1, operation="read", mode="reconcile") == response
    absent = {**response, "result": {"row": None}}
    assert wire.parse_reply(_payload(absent), nonce=_NONCE, sequence=1, operation="read", mode="reconcile") == absent
    for bad in (
        {**response, "id": 2}, {**response, "result": {"row": {**row, "root_session_id": str(uuid4())}}},
        {**response, "result": {"row": {**row, "exclude_discovered_skills": True}}},
        {**response, "result": {"row": row, "sql": "anything"}},
    ):
        with pytest.raises(frame.WireError):
            wire.parse_reply(_payload(bad), nonce=_NONCE, sequence=1, operation="read", mode="reconcile")
