"""One-shot native no-replace rename in an already-owned child process.

The supervisor supplies an inherited reference to the exact staged file
object. This worker never opens a pathname or grants mutation authority.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import time


class _RenameInformation(ctypes.Structure):
    _fields_ = [("replace", ctypes.c_ubyte), ("root", ctypes.c_void_p),
                ("name_length", ctypes.c_uint32), ("name", ctypes.c_uint16 * 1)]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status_or_pointer", ctypes.c_void_p), ("information", ctypes.c_size_t)]


_STATUS_PENDING = 0x103
_STATUS_COLLISION = 0xC0000035


def _rename_buffer(leaf: str) -> tuple[ctypes.Array[ctypes.c_char], int]:
    # The deliberately restricted initial qualification supports simple names
    # only. Parent also performs its full scoped leaf/path admission.
    if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", leaf) or leaf in {".", ".."}
            or leaf.endswith(".") or leaf.split(".", 1)[0].upper() in {
                "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10)),
            }):
        raise ValueError("Publication requires a simple supported leaf")
    name = leaf.encode("utf-16-le")
    size = ctypes.sizeof(_RenameInformation) + len(name)
    buffer = ctypes.create_string_buffer(size)
    info = _RenameInformation.from_buffer(buffer)
    info.replace, info.root, info.name_length = 0, None, len(name)
    ctypes.memmove(ctypes.addressof(buffer) + _RenameInformation.name.offset, name, len(name))
    return buffer, size


def _status_exit(status: int, io_status: int | None) -> int:
    native = status & 0xFFFFFFFF
    observed = (io_status or 0) & 0xFFFFFFFF
    if native == 0 and observed == 0:
        return 0
    if native == _STATUS_COLLISION and observed == _STATUS_COLLISION:
        return 3
    return 4


def _retain_pending() -> None:
    # The native buffer and IOSB remain referenced by the caller's frame.
    # Only the parent-owned Job can settle this impossible synchronous result.
    while True:
        try:
            time.sleep(60)
        except BaseException:
            continue


def main() -> int:
    if (os.name != "nt" or not sys.flags.isolated or not sys.flags.no_site
            or not sys.flags.dont_write_bytecode or len(sys.argv) != 3):
        return 2
    try:
        handle = int(sys.argv[1])
        invalid_handle = ctypes.c_void_p(-1).value
        if invalid_handle is None or handle <= 0 or handle >= invalid_handle:
            return 2
        buffer, size = _rename_buffer(sys.argv[2])
        io = _IoStatus(_STATUS_PENDING, 0)
        kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True, winmode=0x800)
        file_type = kernel.GetFileType
        file_type.argtypes, file_type.restype = [ctypes.c_void_p], ctypes.c_uint32
        if file_type(handle) != 1:
            return 2
        nt = getattr(ctypes, "WinDLL")("ntdll", winmode=0x800)
        rename = nt.NtSetInformationFile
        rename.argtypes = [ctypes.c_void_p, ctypes.POINTER(_IoStatus), ctypes.c_void_p,
                           ctypes.c_uint32, ctypes.c_uint32]
        rename.restype = ctypes.c_int32
    except (OSError, ValueError, OverflowError):
        return 2
    try:
        status = rename(handle, ctypes.byref(io), buffer, size, 10)
    except BaseException:
        _retain_pending()
        raise AssertionError("Pending publication returned")
    if status & 0xFFFFFFFF == _STATUS_PENDING:
        _retain_pending()
    return _status_exit(status, io.status_or_pointer)
