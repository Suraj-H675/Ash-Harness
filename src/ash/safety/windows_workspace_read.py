"""Handle-anchored native NTFS workspace reads, not runtime or mutation admission."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PureWindowsPath
from collections.abc import Callable, Iterator
from typing import Literal

from ash.safety.windows_anchored_read import (
    WindowsStorageIdentity,
    _FileStandardInfo,
    _IoStatusBlock,
    _ObjectAttributes,
    _UnicodeString,
    _WindowsReadApi,
    _bind,
    _check_handle,
    _storage_leaf_bytes,
)


_DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_READ_ACCESS = 0x01 | 0x80 | 0x00100000  # data/list, attributes, synchronize
_SHARE_READ = 0x01
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_SYNC_NONALERT = 0x20
_CASE_INSENSITIVE = 0x40
_FILE_CASE_SENSITIVE_INFO = 23
_STATUS_OBJECT_NAME_NOT_FOUND = 0xC0000034
_FILE_ATTRIBUTE_READONLY = 0x01
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_DIRECTORY_BUFFER_BYTES = 64 * 1024
_MAX_DIRECTORY_ENTRIES = 16384
_MAX_DIRECTORY_BATCHES = 1024
_ERROR_NO_MORE_FILES = 18


@dataclass(frozen=True)
class WindowsWorkspaceFile:
    """Bytes and Windows mode observed through the same verified handle."""

    content: bytes
    mode: int


class _WorkspaceEntryMissing(FileNotFoundError):
    """An exact single-component relative open reported a missing name."""


class WindowsWorkspaceReadLimitError(OSError):
    """The bounded Windows workspace read exceeded its byte limit."""


class WindowsWorkspaceReadChangedError(OSError):
    """Detectable metadata changed during a native workspace read."""


class WindowsWorkspaceReadLinkError(OSError):
    """The opened file is not a single-link workspace entry."""


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation_time", ctypes.c_int64),
        ("last_access_time", ctypes.c_int64),
        ("last_write_time", ctypes.c_int64),
        ("change_time", ctypes.c_int64),
        ("file_attributes", ctypes.c_uint32),
    ]


class _FileIdBothDirectoryInfo(ctypes.Structure):
    _fields_ = [
        ("next_offset", ctypes.c_uint32),
        ("file_index", ctypes.c_uint32),
        ("creation_time", ctypes.c_int64),
        ("last_access_time", ctypes.c_int64),
        ("last_write_time", ctypes.c_int64),
        ("change_time", ctypes.c_int64),
        ("end_of_file", ctypes.c_int64),
        ("allocation_size", ctypes.c_int64),
        ("attributes", ctypes.c_uint32),
        ("name_bytes", ctypes.c_uint32),
        ("ea_size", ctypes.c_uint32),
        ("short_name_length", ctypes.c_int8),
        ("short_name", ctypes.c_uint16 * 12),
        ("file_id", ctypes.c_int64),
        ("file_name", ctypes.c_uint16),
    ]


def _parse_directory_batch(data: bytes) -> Iterator[tuple[str, bool]]:
    offset = 0
    name_offset = _FileIdBothDirectoryInfo.file_name.offset
    while True:
        remaining = len(data) - offset
        if remaining < name_offset:
            raise OSError("invalid Windows directory listing record")
        # FileName is variable length; the fixed header may end before the
        # nominal structure's trailing alignment padding.
        header = data[offset:offset + name_offset].ljust(
            ctypes.sizeof(_FileIdBothDirectoryInfo), b"\x00",
        )
        record = _FileIdBothDirectoryInfo.from_buffer_copy(header)
        extent = record.next_offset or remaining
        length = record.name_bytes
        if (
            not 0 < length <= 510 or length % 2
            or extent > remaining or extent < name_offset + length
            or (record.next_offset and record.next_offset % 8)
        ):
            raise OSError("invalid Windows directory listing record")
        try:
            name = data[offset + name_offset:offset + name_offset + length].decode("utf-16-le")
            if name not in {".", ".."}:
                _storage_leaf_bytes(name)
        except (ValueError, UnicodeError) as exc:
            raise OSError("invalid Windows directory listing name") from exc
        yield name, bool(
            record.attributes & _FILE_ATTRIBUTE_DIRECTORY
            and not record.attributes & _FILE_ATTRIBUTE_REPARSE_POINT
        )
        if not record.next_offset:
            return
        offset += record.next_offset


class _WorkspaceReadApi(_WindowsReadApi):
    def __init__(self) -> None:
        super().__init__()
        kernel = getattr(ctypes, "WinDLL")(
            "kernel32", use_last_error=True, winmode=0x800
        )
        handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        self._create = _bind(
            kernel, "CreateFileW", handle, ctypes.c_wchar_p, dword, dword,
            handle, dword, dword, handle,
        )
        self._final_name = _bind(
            kernel, "GetFinalPathNameByHandleW", dword, handle, handle, dword, dword
        )
        self._drive_type = _bind(kernel, "GetDriveTypeW", dword, ctypes.c_wchar_p)
        self._volume = _bind(
            kernel, "GetVolumeInformationByHandleW", boolean,
            handle, handle, dword, handle, handle, handle, handle, dword,
        )
        self._read = _bind(
            kernel, "ReadFile", boolean, handle, handle, dword,
            ctypes.POINTER(dword), handle,
        )

    @contextmanager
    def _own(self, output: ctypes.c_void_p) -> Iterator[None]:
        primary: BaseException | None = None
        try:
            yield
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if output.value and output.value != _INVALID_HANDLE:
                try:
                    self.close(output.value)
                except OSError:
                    if primary is None:
                        raise
                    primary.add_note("Closing a Windows workspace read handle also failed.")

    @staticmethod
    def _require_handle(output: ctypes.c_void_p) -> int:
        if not output.value or output.value == _INVALID_HANDLE:
            raise OSError("Windows workspace open did not return a live handle")
        return output.value

    @contextmanager
    def open_root(self, path: Path) -> Iterator[int]:
        if self._drive_type(path.drive + "\\") != 3:
            raise OSError("Windows workspace read requires a local fixed drive")
        output = ctypes.c_void_p()
        with self._own(output):
            output.value = self._create(
                str(path), _READ_ACCESS, _SHARE_READ, None, _OPEN_EXISTING,
                _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT, None,
            )
            if not output.value or output.value == _INVALID_HANDLE:
                raise self._last_error()
            yield self._require_handle(output)

    @contextmanager
    def open_child(self, parent: int, name: str) -> Iterator[int]:
        leaf = _storage_leaf_bytes(name)
        buffer = ctypes.create_string_buffer(leaf, len(leaf) + 2)
        counted = _UnicodeString(len(leaf), len(leaf) + 2, ctypes.addressof(buffer))
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(counted),
            _CASE_INSENSITIVE, None, None,
        )
        status = _IoStatusBlock()
        output = ctypes.c_void_p()
        with self._own(output):
            result = self._nt_open(
                ctypes.byref(output), _READ_ACCESS, ctypes.byref(attributes),
                ctypes.byref(status), _SHARE_READ,
                _OPEN_REPARSE_POINT | _SYNC_NONALERT,
            )
            if (
                result & 0xFFFFFFFF == _STATUS_OBJECT_NAME_NOT_FOUND
                and output.value is None
            ):
                raise _WorkspaceEntryMissing(errno.ENOENT, "Windows workspace entry is missing")
            if result < 0:
                raise getattr(ctypes, "WinError")(self._dos_error(result))
            if result != 0:
                raise OSError("Windows workspace open did not complete synchronously")
            yield self._require_handle(output)

    def verify_path(self, handle: int, expected: Path, *, root: bool = False) -> None:
        path = ctypes.create_unicode_buffer(32768)
        size = self._final_name(handle, ctypes.addressof(path), len(path), 0)
        prefix = "\\\\?\\"
        if not size or size >= len(path) or not path.value.startswith(prefix):
            raise OSError("Windows workspace physical path could not be verified")
        physical = PureWindowsPath(path.value[len(prefix):])
        # Refuse case spelling aliases, including short names. Drive letter
        # casing is immaterial; the verified root HANDLE supplies authority.
        wanted = PureWindowsPath(expected)
        if (
            physical.drive.upper() != wanted.drive.upper()
            or physical.parts[1:] != wanted.parts[1:]
        ):
            raise OSError("Windows workspace physical path changed")
        if root:
            fs = ctypes.create_unicode_buffer(32)
            if (
                len(physical.drive) != 2
                or self._drive_type(physical.drive + "\\") != 3
                or not self._volume(
                    handle, None, 0, None, None, None, ctypes.addressof(fs), len(fs)
                )
                or fs.value != "NTFS"
            ):
                raise OSError("Windows workspace read requires a local fixed NTFS volume")

    def require_case_insensitive_directory(self, handle: int) -> None:
        flags = self._query_as(handle, _FILE_CASE_SENSITIVE_INFO, _CaseSensitiveInfo)
        if flags.flags != 0:
            raise OSError("Windows workspace read does not admit case-sensitive directories")

    def list_bounded(self, handle: int) -> list[tuple[str, bool]]:
        before = self._query_as(handle, 0, _FileBasicInfo)
        entries: list[tuple[str, bool]] = []
        seen: set[str] = set()
        for batch in range(_MAX_DIRECTORY_BATCHES):
            buffer = ctypes.create_string_buffer(_DIRECTORY_BUFFER_BYTES)
            kind = 11 if batch == 0 else 10
            if not self._query(handle, kind, buffer, len(buffer)):
                if getattr(ctypes, "get_last_error")() != _ERROR_NO_MORE_FILES:
                    raise self._last_error()
                after = self._query_as(handle, 0, _FileBasicInfo)
                if (
                    before.last_write_time != after.last_write_time
                    or before.change_time != after.change_time
                    or before.file_attributes != after.file_attributes
                ):
                    raise WindowsWorkspaceReadChangedError("Windows directory changed while listing")
                return entries
            for name, is_directory in _parse_directory_batch(buffer.raw):
                folded = name.casefold()
                if folded in seen:
                    raise OSError("duplicate name in Windows directory listing")
                seen.add(folded)
                if name not in {".", ".."}:
                    if len(entries) >= _MAX_DIRECTORY_ENTRIES:
                        raise WindowsWorkspaceReadLimitError("Windows directory listing exceeds entry limit")
                    entries.append((name, is_directory))
        raise WindowsWorkspaceReadLimitError("Windows directory listing exceeds batch limit")

    def read_bounded(self, handle: int, maximum: int) -> tuple[bytes, int]:
        before = self._query_as(handle, 0, _FileBasicInfo)
        size = self._query_as(handle, 1, _FileStandardInfo).end_of_file
        if size < 0 or size > maximum:
            raise WindowsWorkspaceReadLimitError(f"file exceeds {maximum} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            requested = min(1024 * 1024, maximum + 1 - total)
            buffer = ctypes.create_string_buffer(requested)
            count = ctypes.c_uint32()
            if not self._read(handle, buffer, requested, ctypes.byref(count), None):
                raise self._last_error()
            if count.value > requested:
                raise OSError("Windows workspace read returned an invalid byte count")
            if not count.value:
                after = self._query_as(handle, 0, _FileBasicInfo)
                final_size = self._query_as(handle, 1, _FileStandardInfo).end_of_file
                if (
                    total != size or final_size != size
                    or before.last_write_time != after.last_write_time
                    or before.change_time != after.change_time
                    or before.file_attributes != after.file_attributes
                ):
                    raise WindowsWorkspaceReadChangedError(
                        "Windows workspace file changed while reading"
                    )
                return b"".join(chunks), after.file_attributes
            total += count.value
            if total > maximum:
                raise WindowsWorkspaceReadLimitError(f"file exceeds {maximum} bytes")
            chunks.append(buffer.raw[:count.value])


class _CaseSensitiveInfo(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32)]


@cache
def _workspace_read_api() -> _WorkspaceReadApi:
    return _WorkspaceReadApi()


def _workspace_path_parts(
    root: Path, target: Path, *,
    root_identity: tuple[int, int] | None,
) -> tuple[tuple[str, ...], WindowsStorageIdentity]:
    if os.name != "nt" or root_identity is None:
        raise OSError("Windows workspace root identity is unavailable")
    if (
        not root.is_absolute()
        or len(root.drive) != 2
        or root.drive[1] != ":"
        or not root.drive[0].isascii()
        or not root.drive[0].isalpha()
    ):
        raise OSError("Windows workspace read requires a local DOS path")
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise OSError("Windows workspace path is outside its pinned root") from exc
    parts = relative.parts
    try:
        for name in (*root.parts[1:], *parts):
            _storage_leaf_bytes(name)
    except (ValueError, UnicodeError) as exc:
        raise OSError("Windows workspace path contains an unsupported name") from exc
    try:
        expected_root = WindowsStorageIdentity(
            root_identity[0], root_identity[1].to_bytes(16, "little")
        )
    except OverflowError as exc:
        raise OSError("Windows workspace root identity is invalid") from exc
    return parts, expected_root


@contextmanager
def _workspace_directory_chain(
    root: Path, parts: tuple[str, ...], expected_root: WindowsStorageIdentity, *,
    allow_missing: bool,
) -> Iterator[tuple[_WorkspaceReadApi, int, Callable[[], None]] | None]:
    api = _workspace_read_api()
    with ExitStack() as owners:
        handle = owners.enter_context(api.open_root(root))
        _check_handle(api.info(handle), directory=True, expected=expected_root)
        api.verify_path(handle, root, root=True)
        api.require_case_insensitive_directory(handle)
        chain = [(handle, root, expected_root)]
        current = root

        def verify_directories() -> None:
            for parent, path, identity in chain:
                _check_handle(api.info(parent), directory=True, expected=identity)
                api.verify_path(parent, path)
                api.require_case_insensitive_directory(parent)

        def open_child(parent: int, name: str) -> int | None:
            try:
                return owners.enter_context(api.open_child(parent, name))
            except _WorkspaceEntryMissing:
                if not allow_missing:
                    raise
                # Only an exact relative open of a missing name qualifies.
                # The held parent identity is rechecked before returning.
                verify_directories()
                return None

        for name in parts:
            current /= name
            opened = open_child(handle, name)
            if opened is None:
                yield None
                return
            handle = opened
            info = api.info(handle)
            _check_handle(info, directory=True)
            if info.identity.volume_serial_number != expected_root.volume_serial_number:
                raise OSError("Windows workspace directory crossed a volume boundary")
            api.verify_path(handle, current)
            api.require_case_insensitive_directory(handle)
            chain.append((handle, current, info.identity))
        verify_directories()
        yield api, handle, verify_directories


def _read_windows_workspace_file(
    root: Path, target: Path, *,
    root_identity: tuple[int, int] | None,
    max_bytes: int | None,
    allow_missing: bool,
) -> WindowsWorkspaceFile | None:
    """Read one ordinary file through held native directory handles.

    Callers must first enforce lexical/resolved project and allowed-directory
    policy. No pathname fallback, mutation, or stable-content snapshot is
    promised. A native read without a caller limit has a conservative 16 MiB cap.
    """
    parts, expected_root = _workspace_path_parts(root, target, root_identity=root_identity)
    if not parts:
        raise OSError("Windows workspace read requires a file below the root")
    maximum = _DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    if maximum < 0:
        raise ValueError("max_bytes cannot be negative")
    with _workspace_directory_chain(
        root, parts[:-1], expected_root, allow_missing=allow_missing,
    ) as directory, ExitStack() as owners:
        if directory is None:
            return None
        api, parent, verify_directories = directory
        try:
            child = owners.enter_context(api.open_child(parent, parts[-1]))
        except _WorkspaceEntryMissing:
            if not allow_missing:
                raise
            verify_directories()
            return None
        info = api.info(child)
        if info.link_count != 1:
            raise WindowsWorkspaceReadLinkError("Windows workspace file must have exactly one hard link")
        _check_handle(info, directory=False)
        if info.identity.volume_serial_number != expected_root.volume_serial_number:
            raise OSError("Windows workspace file crossed a volume boundary")
        api.verify_path(child, target)

        def verify_chain() -> None:
            verify_directories()
            current_info = api.info(child)
            if current_info.link_count != 1:
                raise WindowsWorkspaceReadLinkError(
                    "Windows workspace file must have exactly one hard link"
                )
            _check_handle(current_info, directory=False, expected=info.identity)
            api.verify_path(child, target)

        verify_chain()
        content, attributes = api.read_bounded(child, maximum)
        verify_chain()
        # Match the Windows stat mode convention (permissions are not an ACL).
        mode = stat.S_IFREG | 0o444
        if not attributes & _FILE_ATTRIBUTE_READONLY:
            mode |= 0o222
        if target.suffix.lower() in {".exe", ".com", ".bat", ".cmd"}:
            mode |= 0o111
        return WindowsWorkspaceFile(content=content, mode=mode)


def list_windows_workspace_directory(
    root: Path, target: Path, *, root_identity: tuple[int, int] | None,
) -> list[tuple[str, bool]]:
    """Observe bounded names on a pinned directory, never following entries.

    This is not an immutable directory snapshot or authority to open an entry.
    """
    parts, expected_root = _workspace_path_parts(root, target, root_identity=root_identity)
    with _workspace_directory_chain(root, parts, expected_root, allow_missing=False) as directory:
        assert directory is not None
        api, handle, verify_directories = directory
        entries = api.list_bounded(handle)
        verify_directories()
        return entries


def inspect_windows_workspace_kind(
    root: Path, target: Path, *, root_identity: tuple[int, int] | None,
) -> Literal["file", "directory"]:
    """Observe only an ordinary entry kind on held, verified native handles."""
    parts, expected_root = _workspace_path_parts(root, target, root_identity=root_identity)
    if not parts:
        with _workspace_directory_chain(root, parts, expected_root, allow_missing=False) as directory:
            assert directory is not None
            _, _, verify_directories = directory
            verify_directories()
            return "directory"
    with _workspace_directory_chain(
        root, parts[:-1], expected_root, allow_missing=False,
    ) as directory:
        assert directory is not None
        api, parent, verify_directories = directory
        with api.open_child(parent, parts[-1]) as child:
            info = api.info(child)
            _check_handle(info, directory=info.directory)
            if info.identity.volume_serial_number != expected_root.volume_serial_number:
                raise OSError("Windows workspace entry crossed a volume boundary")
            api.verify_path(child, target)
            if info.directory:
                api.require_case_insensitive_directory(child)
            verify_directories()
            _check_handle(api.info(child), directory=info.directory, expected=info.identity)
            api.verify_path(child, target)
            if info.directory:
                api.require_case_insensitive_directory(child)
            return "directory" if info.directory else "file"


def read_windows_workspace_bytes(
    root: Path, target: Path, *,
    root_identity: tuple[int, int] | None,
    max_bytes: int | None,
) -> bytes:
    """Read a regular file through verified native handles, never by fallback."""
    result = _read_windows_workspace_file(
        root, target, root_identity=root_identity, max_bytes=max_bytes, allow_missing=False
    )
    assert result is not None
    return result.content


def snapshot_windows_workspace_file(
    root: Path, target: Path, *,
    root_identity: tuple[int, int] | None,
    max_bytes: int | None,
) -> WindowsWorkspaceFile | None:
    """Observe content/mode, or a missing name, without reserving mutation authority."""
    return _read_windows_workspace_file(
        root, target, root_identity=root_identity, max_bytes=max_bytes, allow_missing=True
    )
