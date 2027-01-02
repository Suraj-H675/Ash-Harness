"""Private versioned metadata-only worker protocol (no SQL or callback fields)."""

from __future__ import annotations

import json
from pathlib import PureWindowsPath
from typing import Any

from ash.json_utils import strict_json_loads
from ash.safety.windows_anchored_read import _storage_leaf_bytes

_VERSION = 1
MAX_FRAME_BYTES = 256 * 1024
_ENVELOPE = {"version", "nonce", "id", "op"}
_OPERATIONS = {"hello", "inspect", "close"}
_ERROR_CODES = {"refused", "invalid_request", "internal"}


class WireError(ValueError):
    """An inadmissible private worker frame."""


def frame_length(header: bytes) -> int:
    if len(header) != 4:
        raise WireError("Invalid worker frame header")
    length = int.from_bytes(header, "big")
    if not 0 < length <= MAX_FRAME_BYTES:
        raise WireError("Invalid worker frame length")
    return length


def encode_frame(message: dict[str, Any]) -> bytes:
    try:
        body = json.dumps(message, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise WireError("Invalid worker frame data") from exc
    header = len(body).to_bytes(4, "big")
    frame_length(header)
    return header + body


def _object(payload: bytes) -> dict[str, Any]:
    if not 0 < len(payload) <= MAX_FRAME_BYTES:
        raise WireError("Invalid worker payload length")
    try:
        value = strict_json_loads(payload.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise WireError("Invalid worker JSON") from exc
    if not isinstance(value, dict):
        raise WireError("Worker payload must be an object")
    return value


def _integer(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(
        char in "0123456789abcdef" for char in value
    )


def _text(value: object, maximum: int) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    try:
        return len(value.encode("utf-8")) <= maximum
    except UnicodeError:
        return False


def _database_path(value: object) -> bool:
    if not _text(value, 32768) or not isinstance(value, str):
        return False
    path = PureWindowsPath(value)
    if (str(path) != value or not path.is_absolute() or len(path.drive) != 2 or not path.drive[0].isascii()
            or not path.drive[0].isalpha() or path.drive[1] != ":" or not path.name):
        return False
    try:
        for part in path.parts[1:]:
            _storage_leaf_bytes(part)
    except (ValueError, UnicodeError):
        return False
    return True


def _envelope(message: dict[str, Any], nonce: str | None, sequence: int) -> None:
    if (
        not _integer(message.get("version"), _VERSION, _VERSION)
        or not _hex(message.get("nonce"), 32)
        or (nonce is not None and message["nonce"] != nonce)
        or not _integer(message.get("id"), 0, 2**31 - 1)
        or message["id"] != sequence
        or not isinstance(message.get("op"), str)
        or message["op"] not in _OPERATIONS
    ):
        raise WireError("Invalid worker envelope")


def parse_request(
    payload: bytes, *, expected_nonce: str | None, expected_id: int,
) -> dict[str, Any]:
    request = _object(payload)
    _envelope(request, expected_nonce, expected_id)
    if request["op"] == "hello":
        database = request.get("database")
        if (
            expected_id != 0 or expected_nonce is not None
            or set(request) != _ENVELOPE | {"database"}
            or not isinstance(database, dict)
            or set(database) != {"path", "volume", "file_id"}
            or not _database_path(database.get("path"))
            or not _integer(database.get("volume"), 0, 2**64 - 1)
            or not _hex(database.get("file_id"), 32)
            or database["file_id"] == "0" * 32
        ):
            raise WireError("Invalid worker hello")
    elif expected_id == 0 or expected_nonce is None or set(request) != _ENVELOPE:
        raise WireError("Invalid worker operation fields")
    return request


def _valid_result(operation: str, result: object) -> bool:
    if not isinstance(result, dict):
        return False
    if operation == "hello":
        return (
            set(result) == {"pid", "sqlite_version", "database_path", "journal_mode", "module_sha256"}
            and _integer(result["pid"], 1, 2**32 - 1)
            and _text(result["sqlite_version"], 64)
            and _database_path(result["database_path"])
            and result["journal_mode"] == "delete"
            and _hex(result["module_sha256"], 64)
        )
    if operation == "close":
        return set(result) == {"closed"} and result["closed"] is True
    if set(result) != {"user_version", "application_id", "tables"}:
        return False
    tables = result["tables"]
    return (
        _integer(result["user_version"], -(2**31), 2**31 - 1)
        and _integer(result["application_id"], -(2**31), 2**31 - 1)
        and isinstance(tables, list) and len(tables) <= 256
        and all(_text(name, 512) for name in tables)
    )


def parse_reply(
    payload: bytes, *, nonce: str, sequence: int, operation: str,
) -> dict[str, Any]:
    reply = _object(payload)
    _envelope(reply, nonce, sequence)
    if reply["op"] != operation:
        raise WireError("Reply does not match the outstanding request")
    if reply.get("ok") is True:
        if set(reply) != _ENVELOPE | {"ok", "result"} or not _valid_result(operation, reply["result"]):
            raise WireError("Invalid worker result")
    elif reply.get("ok") is False:
        error = reply.get("error")
        if (
            set(reply) != _ENVELOPE | {"ok", "error"}
            or not isinstance(error, dict) or set(error) != {"code"}
            or not isinstance(error["code"], str) or error["code"] not in _ERROR_CODES
        ):
            raise WireError("Invalid worker error")
    else:
        raise WireError("Invalid worker response status")
    return reply
