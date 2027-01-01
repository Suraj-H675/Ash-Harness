"""Handle-anchored native NTFS workspace reads, not runtime or mutation admission."""

from __future__ import annotations

import ctypes
import os
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path, PureWindowsPath
from collections.abc import Iterator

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


class WindowsWorkspaceReadLimitError(OSError):
    """The bounded Windows workspace read exceeded its byte limit."""


class WindowsWorkspaceReadChangedError(OSError):
    """Detectable metadata changed during a native workspace read."""


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation_time", ctypes.c_int64),
        ("last_access_time", ctypes.c_int64),
        ("last_write_time", ctypes.c_int64),
        ("change_time", ctypes.c_int64),
        ("file_attributes", ctypes.c_uint32),
    ]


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

    def read_bounded(self, handle: int, maximum: int) -> bytes:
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
                return b"".join(chunks)
            total += count.value
            if total > maximum:
                raise WindowsWorkspaceReadLimitError(f"file exceeds {maximum} bytes")
            chunks.append(buffer.raw[:count.value])


class _CaseSensitiveInfo(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32)]


@cache
def _workspace_read_api() -> _WorkspaceReadApi:
    return _WorkspaceReadApi()


def read_windows_workspace_bytes(
    root: Path, target: Path, *,
    root_identity: tuple[int, int] | None,
    max_bytes: int | None,
) -> bytes:
    """Read one ordinary file through held native directory handles.

    Callers must first enforce lexical/resolved project and allowed-directory
    policy. No pathname fallback, mutation, or stable-content snapshot is
    promised. A native read without a caller limit has a conservative 16 MiB cap.
    """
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
    if not parts:
        raise OSError("Windows workspace read requires a file below the root")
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
    maximum = _DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    if maximum < 0:
        raise ValueError("max_bytes cannot be negative")
    api = _workspace_read_api()
    with ExitStack() as owners:
        handle = owners.enter_context(api.open_root(root))
        _check_handle(api.info(handle), directory=True, expected=expected_root)
        api.verify_path(handle, root, root=True)
        api.require_case_insensitive_directory(handle)
        chain = [(handle, root, expected_root)]
        current = root
        for name in parts[:-1]:
            current /= name
            handle = owners.enter_context(api.open_child(handle, name))
            info = api.info(handle)
            _check_handle(info, directory=True)
            if info.identity.volume_serial_number != expected_root.volume_serial_number:
                raise OSError("Windows workspace directory crossed a volume boundary")
            api.verify_path(handle, current)
            api.require_case_insensitive_directory(handle)
            chain.append((handle, current, info.identity))
        child = owners.enter_context(api.open_child(handle, parts[-1]))
        info = api.info(child)
        _check_handle(info, directory=False)
        if info.identity.volume_serial_number != expected_root.volume_serial_number:
            raise OSError("Windows workspace file crossed a volume boundary")
        api.verify_path(child, target)

        def verify_chain() -> None:
            for parent, path, identity in chain:
                _check_handle(api.info(parent), directory=True, expected=identity)
                api.verify_path(parent, path)
                api.require_case_insensitive_directory(parent)
            _check_handle(api.info(child), directory=False, expected=info.identity)
            api.verify_path(child, target)

        verify_chain()
        content = api.read_bounded(child, maximum)
        verify_chain()
        return content

