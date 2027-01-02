"""Fixed protocol for synthetic schema-24 session record qualification only."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from ash.core import windows_sqlite_wire as frame
from ash.core.session_record import SessionInsertRow

_VERSION = 2
_SCHEMA = 24
_SEQUENCES = {"create": ("hello", "create", "read", "close"), "reconcile": ("hello", "read", "close")}
_ROOT_FIELDS = {"session_id", "project_path", "created_at", "updated_at", "model", "permission_mode", "exclude_discovered_skills"}


def _uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 4


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not 1 <= len(value) <= 32:
        raise frame.WireError("Invalid session qualification timestamp")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise frame.WireError("Invalid session qualification timestamp") from exc
    if result.tzinfo != timezone.utc or result.isoformat() != value:
        raise frame.WireError("Invalid session qualification timestamp")
    return result


def root_insert_row(value: object) -> SessionInsertRow:
    # A narrow subset of validated real SessionStore rows, not a general
    # model or permission-mode API. No branch/import/provider admission.
    if (not isinstance(value, dict) or set(value) != _ROOT_FIELDS
            or not _uuid(value["session_id"]) or not frame._database_path(value["project_path"])
            or value["model"] != "synthetic-model" or value["permission_mode"] != "plan"
            or type(value["exclude_discovered_skills"]) is not bool):
        raise frame.WireError("Invalid synthetic root session row")
    if _timestamp(value["updated_at"]) < _timestamp(value["created_at"]):
        raise frame.WireError("Invalid synthetic root session timestamps")
    return SessionInsertRow(
        value["session_id"], value["project_path"], value["project_path"], value["created_at"], value["updated_at"],
        value["model"], value["permission_mode"], None, value["session_id"], None, "", "", 0,
        int(value["exclude_discovered_skills"]),
    )


def _valid_row(value: object) -> bool:
    if (not isinstance(value, dict) or set(value) != set(SessionInsertRow._fields)
            or not frame._integer(value["exclude_discovered_skills"], 0, 1)
            or not frame._integer(value["depth"], 0, 0)):
        return False
    root = {key: value[key] for key in _ROOT_FIELDS}
    root["exclude_discovered_skills"] = bool(root["exclude_discovered_skills"])
    try:
        return root_insert_row(root)._asdict() == value
    except frame.WireError:
        return False


def _envelope(message: dict[str, Any], nonce: str | None, sequence: int, mode: str) -> None:
    allowed = _SEQUENCES.get(mode, ())
    if (not frame._integer(sequence, 0, len(allowed) - 1)
            or not frame._integer(message.get("version"), _VERSION, _VERSION)
            or not frame._hex(message.get("nonce"), 32)
            or (nonce is not None and message["nonce"] != nonce)
            or not frame._integer(message.get("id"), sequence, sequence)
            or message.get("op") != allowed[sequence]):
        raise frame.WireError("Invalid session qualification envelope")


def parse_request(payload: bytes, *, expected_nonce: str | None, expected_id: int, mode: str) -> dict[str, Any]:
    request = frame._object(payload)
    _envelope(request, expected_nonce, expected_id, mode)
    if expected_id == 0:
        database = request.get("database")
        if (expected_nonce is not None or set(request) != frame._ENVELOPE | {"database", "mode"}
                or request["mode"] != mode or not isinstance(database, dict)
                or set(database) != {"path", "volume", "file_id"}
                or not frame._database_path(database["path"])
                or not frame._integer(database["volume"], 0, 2**64 - 1)
                or not frame._hex(database["file_id"], 32) or database["file_id"] == "0" * 32):
            raise frame.WireError("Invalid session qualification hello")
    elif expected_nonce is None:
        raise frame.WireError("Missing session qualification nonce")
    elif request["op"] == "create":
        if set(request) != frame._ENVELOPE | {"row"}:
            raise frame.WireError("Invalid session qualification create fields")
        root_insert_row(request["row"])
    elif request["op"] == "read":
        if set(request) != frame._ENVELOPE | {"session_id"} or not _uuid(request["session_id"]):
            raise frame.WireError("Invalid session qualification read fields")
    elif set(request) != frame._ENVELOPE:
        raise frame.WireError("Invalid session qualification operation fields")
    return request


def _valid_result(operation: str, result: object, mode: str) -> bool:
    if not isinstance(result, dict):
        return False
    if operation == "hello":
        return (set(result) == {"pid", "sqlite_version", "database_path", "journal_mode", "module_sha256", "mode", "schema_version", "synchronous"}
                and frame._integer(result["pid"], 1, 2**32 - 1)
                and frame._text(result["sqlite_version"], 64) and frame._database_path(result["database_path"])
                and result["journal_mode"] == "wal" and frame._hex(result["module_sha256"], 64)
                and result["mode"] == mode and frame._integer(result["schema_version"], _SCHEMA, _SCHEMA)
                and (frame._integer(result["synchronous"], 2, 2) if mode == "create" else result["synchronous"] is None))
    if operation == "close":
        return set(result) == {"closed"} and result["closed"] is True
    return (set(result) == {"row"} and ((operation == "read" and result["row"] is None) or _valid_row(result["row"])))


def parse_reply(payload: bytes, *, nonce: str, sequence: int, operation: str, mode: str) -> dict[str, Any]:
    reply = frame._object(payload)
    _envelope(reply, nonce, sequence, mode)
    if reply["op"] != operation:
        raise frame.WireError("Session qualification reply does not match operation")
    if reply.get("ok") is True:
        if set(reply) != frame._ENVELOPE | {"ok", "result"} or not _valid_result(operation, reply["result"], mode):
            raise frame.WireError("Invalid session qualification result")
    elif reply.get("ok") is False:
        error = reply.get("error")
        if (set(reply) != frame._ENVELOPE | {"ok", "error"} or not isinstance(error, dict)
                or set(error) != {"code"} or not isinstance(error["code"], str)
                or error["code"] not in {"refused", "invalid_request", "internal", "conflict"}):
            raise frame.WireError("Invalid session qualification error")
    else:
        raise frame.WireError("Invalid session qualification response status")
    return reply
