"""Native handle-relative reads for pinned Windows storage objects.

This is a primitive, not a Windows private store. Its caller must already
own and keep a local directory handle open and establish the required ACL.
No pathname fallback, creation, write, rename, or delete is provided here.
"""

from __future__ import annotations

import ctypes
import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from typing import Any, TypeVar


_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_TYPE_DISK = 1
_HANDLE_FLAG_INHERIT = 1
_DUPLICATE_SAME_ACCESS = 2

_FILE_READ_DATA = 0x01
_FILE_READ_ATTRIBUTES = 0x80
_SYNCHRONIZE = 0x00100000
_FILE_SHARE_READ = 0x1
_FILE_SHARE_WRITE = 0x2
_FILE_SYNCHRONOUS_IO_NONALERT = 0x20
_FILE_NON_DIRECTORY_FILE = 0x40
_FILE_OPEN_REPARSE_POINT = 0x00200000
_OBJ_CASE_INSENSITIVE = 0x40
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800

_FILE_STANDARD_INFO = 1
_FILE_ATTRIBUTE_TAG_INFO = 9
_FILE_ID_INFO = 18

_RESERVED_NAMES = frozenset({
    "AUX", "CON", "CONIN$", "CONOUT$", "NUL", "PRN",
    *(prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
})


def _storage_leaf_bytes(name: str) -> bytes:
    if (
        not name
        or name.endswith((".", " "))
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
        or name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_NAMES
    ):
        raise ValueError("Windows storage requires a single ordinary file name")
    encoded = name.encode("utf-16-le")
    if len(encoded) > 510:  # NTFS component limit, in UTF-16 code units.
        raise ValueError("Windows storage file name is too long")
    return encoded


@dataclass(frozen=True)
class WindowsStorageIdentity:
    """The pair Windows reports to identify the same file on one computer."""

    volume_serial_number: int
    file_id: bytes


@dataclass(frozen=True)
class _HandleInfo:
    identity: WindowsStorageIdentity
    directory: bool
    reparse: bool
    inheritable: bool
    delete_pending: bool
    link_count: int


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint16),
        ("maximum_length", ctypes.c_uint16),
        ("buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("root_directory", ctypes.c_void_p),
        ("object_name", ctypes.POINTER(_UnicodeString)),
        ("attributes", ctypes.c_uint32),
        ("security_descriptor", ctypes.c_void_p),
        ("security_qos", ctypes.c_void_p),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [
        ("status_or_pointer", ctypes.c_void_p),
        ("information", ctypes.c_size_t),
    ]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [
        ("volume_serial_number", ctypes.c_uint64),
        ("file_id", ctypes.c_ubyte * 16),
    ]


class _FileAttributeTagInfo(ctypes.Structure):
    _fields_ = [
        ("file_attributes", ctypes.c_uint32),
        ("reparse_tag", ctypes.c_uint32),
    ]


class _FileStandardInfo(ctypes.Structure):
    _fields_ = [
        ("allocation_size", ctypes.c_int64),
        ("end_of_file", ctypes.c_int64),
        ("number_of_links", ctypes.c_uint32),
        ("delete_pending", ctypes.c_ubyte),
        ("directory", ctypes.c_ubyte),
    ]


_Info = TypeVar("_Info", bound=ctypes.Structure)


def _bind(dll: Any, name: str, result: Any, *arguments: Any) -> Any:
    entry = getattr(dll, name)
    entry.restype = result
    entry.argtypes = arguments
    return entry


class _WindowsReadApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError(errno.ENOSYS, "Windows handle-relative storage is unavailable")
        load = getattr(ctypes, "WinDLL")
        options = {"use_last_error": True, "winmode": _LOAD_LIBRARY_SEARCH_SYSTEM32}
        kernel = load("kernel32", **options)
        native = load("ntdll", **options)
        h, d, pointer = ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER
        self._nt_open = _bind(
            native, "NtOpenFile", ctypes.c_int32, pointer(h), d,
            pointer(_ObjectAttributes), pointer(_IoStatusBlock), d, d,
        )
        self._dos_error = _bind(native, "RtlNtStatusToDosError", d, ctypes.c_int32)
        self._query = _bind(kernel, "GetFileInformationByHandleEx", ctypes.c_int32, h, ctypes.c_int, h, d)
        self._get_handle_information = _bind(kernel, "GetHandleInformation", ctypes.c_int32, h, pointer(d))
        self._get_file_type = _bind(kernel, "GetFileType", d, h)
        self._close = _bind(kernel, "CloseHandle", ctypes.c_int32, h)
        self._current_process = _bind(kernel, "GetCurrentProcess", h)
        self._duplicate = _bind(
            kernel, "DuplicateHandle", ctypes.c_int32, h, h, h, pointer(h), d, ctypes.c_int32, d,
        )

    def _last_error(self) -> OSError:
        return getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())

    def _query_as(self, handle: int, kind: int, structure: type[_Info]) -> _Info:
        value = structure()
        if not self._query(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
            raise self._last_error()
        return value

    def info(self, handle: int) -> _HandleInfo:
        if self._get_file_type(handle) != _FILE_TYPE_DISK:
            raise OSError("Windows storage requires a disk file handle")
        flags = ctypes.c_uint32()
        if not self._get_handle_information(handle, ctypes.byref(flags)):
            raise self._last_error()
        identification = self._query_as(handle, _FILE_ID_INFO, _FileIdInfo)
        attributes = self._query_as(handle, _FILE_ATTRIBUTE_TAG_INFO, _FileAttributeTagInfo)
        standard = self._query_as(handle, _FILE_STANDARD_INFO, _FileStandardInfo)
        directory = bool(attributes.file_attributes & _FILE_ATTRIBUTE_DIRECTORY)
        if directory != bool(standard.directory):
            raise OSError("Windows storage handle type could not be verified")
        return _HandleInfo(
            WindowsStorageIdentity(identification.volume_serial_number, bytes(identification.file_id)),
            directory,
            bool(attributes.file_attributes & _FILE_ATTRIBUTE_REPARSE_POINT),
            bool(flags.value & _HANDLE_FLAG_INHERIT),
            bool(standard.delete_pending),
            standard.number_of_links,
        )

    def duplicate_reference(self, reference: int) -> int:
        duplicate = ctypes.c_void_p()
        self._duplicate_reference_into(reference, duplicate)
        assert duplicate.value is not None
        return duplicate.value

    @contextmanager
    def own_reference_duplicate(self, reference: int) -> Iterator[int]:
        # The duplicate output is close-owned before the native call. Do not
        # transfer ownership across a Python return/assignment boundary.
        duplicate = ctypes.c_void_p()
        primary: BaseException | None = None
        try:
            self._duplicate_reference_into(reference, duplicate)
            assert duplicate.value is not None
            yield duplicate.value
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if duplicate.value and duplicate.value != ctypes.c_void_p(-1).value:
                try:
                    self.close(duplicate.value)
                except OSError:
                    if primary is None:
                        raise
                    primary.add_note("Closing the Windows storage directory reference also failed.")

    def _duplicate_reference_into(self, reference: int, duplicate: ctypes.c_void_p) -> None:
        # Keep the proven object alive without closing the caller's handle,
        # granting extra rights, or inheriting the new reference.
        owner_process = self._current_process()
        if not self._duplicate(
            owner_process, reference, owner_process, ctypes.byref(duplicate),
            0, False, _DUPLICATE_SAME_ACCESS,
        ):
            raise self._last_error()
        if not duplicate.value or duplicate.value == ctypes.c_void_p(-1).value:
            raise OSError("Windows storage could not retain a live reference handle")

    def open_relative(self, parent: int, name: bytes) -> int:
        buffer = ctypes.create_string_buffer(name, len(name) + 2)
        counted_name = _UnicodeString(len(name), len(name) + 2, ctypes.addressof(buffer))
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(counted_name),
            _OBJ_CASE_INSENSITIVE, None, None,
        )
        status = _IoStatusBlock()
        opened = ctypes.c_void_p()
        result = self._nt_open(
            ctypes.byref(opened), _FILE_READ_DATA | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
            ctypes.byref(attributes), ctypes.byref(status),
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,  # no delete sharing
            _FILE_OPEN_REPARSE_POINT | _FILE_NON_DIRECTORY_FILE | _FILE_SYNCHRONOUS_IO_NONALERT,
        )
        if result < 0:
            raise getattr(ctypes, "WinError")(self._dos_error(result))
        if not opened.value or opened.value == ctypes.c_void_p(-1).value:
            raise OSError("Windows storage open did not return a valid handle")
        handle = opened.value
        if result != 0:
            self.close(handle)
            raise OSError("Windows storage open did not complete synchronously")
        return handle

    def close(self, handle: int) -> None:
        if not self._close(handle):
            raise self._last_error()


@cache
def _windows_read_api() -> _WindowsReadApi:
    return _WindowsReadApi()


def _check_handle(
    info: _HandleInfo, *, directory: bool, expected: WindowsStorageIdentity | None = None,
) -> None:
    if (
        (expected is not None and info.identity != expected)
        or len(info.identity.file_id) != 16
        or not any(info.identity.file_id)
        or info.directory != directory
        or info.reparse
        or info.inheritable
        or info.delete_pending
        or (not directory and info.link_count != 1)
    ):
        raise OSError("Windows storage handle identity or attributes could not be verified")


@contextmanager
def open_existing_pinned_windows_child(
    directory_handle: int,
    name: str,
    *,
    directory_identity: WindowsStorageIdentity,
    reference_child_handle: int,
) -> Iterator[int]:
    """Yield a synchronous read-only HANDLE for a live, pinned object.

    The caller must already own the trusted directory and child handles,
    validate the local volume and private ACL, and keep the directory handle
    open through this context. The caller must keep the reference child
    handle live until it can be duplicated; a file ID from a closed handle
    is not authority. The duplicate keeps that same object live until
    verification and reading finish. Identity does not pin file contents.
    """

    leaf = _storage_leaf_bytes(name)
    api = _windows_read_api()
    _check_handle(api.info(directory_handle), directory=True, expected=directory_identity)
    reference = api.duplicate_reference(reference_child_handle)
    try:
        reference_info = api.info(reference)
        _check_handle(reference_info, directory=False)
        if directory_identity.volume_serial_number != reference_info.identity.volume_serial_number:
            raise OSError("Windows storage child does not have the parent volume identity")
        child = api.open_relative(directory_handle, leaf)
        try:
            _check_handle(api.info(child), directory=False, expected=reference_info.identity)
            yield child
        finally:
            api.close(child)
    finally:
        api.close(reference)


@contextmanager
def retain_pinned_windows_directory(
    directory_handle: int, *, directory_identity: WindowsStorageIdentity,
) -> Iterator[int]:
    """Keep the exact ordinary directory live in one non-inheritable owner scope.

    The caller keeps its trusted directory handle live until duplication.
    The yielded duplicate is borrowed and must not be closed by the caller.
    This retains identity and the original open, not an ACL or content snapshot.
    """

    api = _windows_read_api()
    with api.own_reference_duplicate(directory_handle) as duplicate:
        _check_handle(api.info(duplicate), directory=True, expected=directory_identity)
        yield duplicate
