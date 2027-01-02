"""Fixed bounded session-history qualification protocol, not a public store API."""

from __future__ import annotations

from typing import Any

from ash.core import windows_sqlite_wire as frame
from ash.core.session_history import validate_bounded_summary_rows

_SEQUENCE = ("hello", "list", "close")


def _envelope(message: dict[str, Any], nonce: str | None, sequence: int) -> None:
    if (not frame._integer(sequence, 0, len(_SEQUENCE) - 1)
            or not frame._integer(message.get("version"), 3, 3)
            or not frame._hex(message.get("nonce"), 32) or (nonce is not None and message["nonce"] != nonce)
            or not frame._integer(message.get("id"), sequence, sequence) or message.get("op") != _SEQUENCE[sequence]):
        raise frame.WireError("Invalid session history envelope")


def parse_request(payload: bytes, *, expected_nonce: str | None, expected_id: int) -> dict[str, Any]:
    request = frame._object(payload)
    _envelope(request, expected_nonce, expected_id)
    if expected_id == 0:
        database = request.get("database")
        if (expected_nonce is not None or set(request) != frame._ENVELOPE | {"database"}
                or not isinstance(database, dict) or set(database) != {"path", "volume", "file_id"}
                or not frame._database_path(database["path"]) or not frame._integer(database["volume"], 0, 2**64 - 1)
                or not frame._hex(database["file_id"], 32) or database["file_id"] == "0" * 32):
            raise frame.WireError("Invalid session history hello")
    elif expected_nonce is None:
        raise frame.WireError("Missing session history nonce")
    elif expected_id == 1:
        if (set(request) != frame._ENVELOPE | {"project_key", "limit"} or not frame._database_path(request["project_key"])
                or not frame._text(request["project_key"], 4096) or not frame._integer(request["limit"], 1, 20)):
            raise frame.WireError("Invalid session history list fields")
    elif set(request) != frame._ENVELOPE:
        raise frame.WireError("Invalid session history close fields")
    return request


def parse_reply(payload: bytes, *, nonce: str, sequence: int, operation: str, project_key: str, limit: int) -> dict[str, Any]:
    reply = frame._object(payload)
    _envelope(reply, nonce, sequence)
    if reply["op"] != operation:
        raise frame.WireError("Session history reply does not match operation")
    if reply.get("ok") is not True or set(reply) != frame._ENVELOPE | {"ok", "result"} or not isinstance(reply["result"], dict):
        raise frame.WireError("Session history worker refused its operation")
    result = reply["result"]
    if operation == "hello":
        if (set(result) != {"pid", "sqlite_version", "database_path", "journal_mode", "module_sha256", "schema_version"}
                or not frame._integer(result["pid"], 1, 2**32 - 1) or not frame._text(result["sqlite_version"], 64)
                or not frame._database_path(result["database_path"]) or result["journal_mode"] != "wal"
                or not frame._hex(result["module_sha256"], 64) or not frame._integer(result["schema_version"], 24, 24)):
            raise frame.WireError("Invalid session history hello result")
    elif operation == "list":
        try:
            if set(result) != {"rows"}:
                raise ValueError("Invalid list result fields")
            validate_bounded_summary_rows(result["rows"], project_key=project_key, limit=limit)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise frame.WireError("Invalid bounded session history result") from exc
    elif set(result) != {"closed"} or result["closed"] is not True:
        raise frame.WireError("Invalid session history close result")
    return reply
