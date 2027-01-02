"""Windows private file primitives on a caller-owned directory handle.

These helpers do not bootstrap an untrusted private root, open existing files
for data mutation, or enable the Windows runtime.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import ntpath
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from enum import Enum, auto
from functools import cache
from pathlib import PureWindowsPath

from ash.safety.windows_anchored_read import (
    _FILE_STANDARD_INFO,
    _bind,
    _check_handle,
    _FileStandardInfo,
    _IoStatusBlock,
    _ObjectAttributes,
    _storage_leaf_bytes,
    _UnicodeString,
    _windows_read_api,
    WindowsStorageIdentity,
)


_DACL_PRESENT = 0x0004
_DACL_PROTECTED = 0x1000
_INHERITED_ACE = 0x10
_FILE_ALL_ACCESS = 0x1F01FF
_FILE_OPENED = 1
_FILE_CREATED = 2
_FILE_OPEN = 1
_FILE_CREATE = 2
_FILE_OPEN_IF = 3
_FILE_METADATA_READ = 0x120080
_FILE_GENERIC_READ = 0x120089
_DELETE = 0x00010000
_FILE_WRITE_DATA = 0x02
_MAX_PRIVATE_STAGE_BYTES = 16 * 1024 * 1024
_STATUS_OBJECT_NAME_NOT_FOUND = ctypes.c_int32(0xC0000034).value
_STATUS_OBJECT_NAME_COLLISION = ctypes.c_int32(0xC0000035).value
_TOKEN_QUERY = 8
_TOKEN_USER = 1
_TOKEN_ELEVATION = 20
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_NO_TOKEN = 1008
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 1
_DACL_SECURITY_INFORMATION = 4


@dataclass(frozen=True)
class WindowsPinnedDatabaseFile:
    """Metadata sampled on a borrowed live, non-delete-sharing main-file HANDLE."""

    handle: int
    identity: WindowsStorageIdentity
    initial_size: int


@dataclass(frozen=True)
class WindowsPrivateDatabaseSidecar:
    """Identity and size observed on a verified standard sibling HANDLE."""

    suffix: str
    identity: WindowsStorageIdentity
    size: int


@dataclass(frozen=True)
class WindowsPrivateStagedFile:
    """Verified new private stage; not an atomic publication receipt."""

    identity: WindowsStorageIdentity
    size: int
    sha256: str


class WindowsPrivateStagingUncertain(OSError):
    """A new stage might remain after dispatch; no cleanup is inferred."""


@dataclass(frozen=True)
class WindowsPrivateDirectory:
    """A borrowed live private child directory HANDLE and observed identity."""

    handle: int
    identity: WindowsStorageIdentity
    created: bool


class WindowsPrivateDirectoryUncertain(OSError):
    """Directory creation may have left an entry; no cleanup is inferred."""


class _StagedFileCollision(FileExistsError):
    """An exact create-new name collision without a returned handle."""


class _PrivateDirectoryCollision(FileExistsError):
    """An exact create-new directory collision without a returned handle."""


@dataclass
class _StageOpenEffect:
    dispatched: bool = False


class _PrivateOpen(Enum):
    NEW_EMPTY_FILE = auto()
    NEW_STAGED_FILE = auto()
    NEW_PUBLICATION_STAGE = auto()
    DATABASE_LOCK = auto()
    EXISTING_DATABASE_LOCK = auto()
    EXISTING_DATABASE = auto()
    EXISTING_READONLY_DATABASE = auto()
    OPEN_OR_CREATE_DATABASE = auto()
    EXISTING_SIDECAR = auto()
    NEW_PRIVATE_DIRECTORY = auto()
    EXISTING_PRIVATE_DIRECTORY = auto()


class _MissingDatabaseSidecar(FileNotFoundError):
    """The trusted directory had no entry for this exact SQLite sidecar name."""


@dataclass(frozen=True)
class _PrivateSecurity:
    user: int
    system: int
    descriptor: int


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", ctypes.c_uint32)]


class _AclSize(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint32), ("used", ctypes.c_uint32), ("free", ctypes.c_uint32)]


class _AceHeader(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_ubyte), ("flags", ctypes.c_ubyte), ("size", ctypes.c_uint16)]


class _DirectoryCaseInfo(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32)]


def _check_private_dacl(
    *, user_owns_file: bool, control: int, entries: list[tuple[str, int, int, int]],
    entry_flags: int = 0, inherited_sidecar: bool = False,
) -> None:
    protected = _DACL_PROTECTED if not inherited_sidecar else 0
    flags = _INHERITED_ACE if inherited_sidecar else entry_flags
    expected = [(role, 0, flags, _FILE_ALL_ACCESS) for role in ("owner", "system")]
    if (
        not user_owns_file
        or control & (_DACL_PRESENT | _DACL_PROTECTED) != (_DACL_PRESENT | protected)
        or sorted(entries) != expected
    ):
        raise OSError("Windows private file owner or ACL could not be verified")


class _WindowsPrivateFileApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError(errno.ENOSYS, "Windows private file creation is unavailable")
        self.storage = _windows_read_api()
        load = getattr(ctypes, "WinDLL")
        options = {"use_last_error": True, "winmode": 0x800}
        kernel = load("kernel32", **options)
        security = load("advapi32", **options)
        native = load("ntdll", **options)
        h, d, boolean, pointer = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32, ctypes.POINTER
        self._process = _bind(kernel, "GetCurrentProcess", h)
        self._thread = _bind(kernel, "GetCurrentThread", h)
        self._local_free = _bind(kernel, "LocalFree", h, h)
        self._final_name = _bind(kernel, "GetFinalPathNameByHandleW", d, h, h, d, d)
        self._drive_type = _bind(kernel, "GetDriveTypeW", d, ctypes.c_wchar_p)
        self._volume = _bind(kernel, "GetVolumeInformationByHandleW", boolean, h, h, d, h, h, h, h, d)
        self._open_token = _bind(security, "OpenProcessToken", boolean, h, d, pointer(h))
        self._open_thread_token = _bind(security, "OpenThreadToken", boolean, h, d, boolean, pointer(h))
        self._token_info = _bind(security, "GetTokenInformation", boolean, h, d, h, d, pointer(d))
        self._sid_text = _bind(security, "ConvertSidToStringSidW", boolean, h, pointer(h))
        self._text_sid = _bind(security, "ConvertStringSidToSidW", boolean, ctypes.c_wchar_p, pointer(h))
        self._text_sd = _bind(
            security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
            boolean, ctypes.c_wchar_p, d, pointer(h), h,
        )
        self._security_info = _bind(
            security, "GetSecurityInfo", d, h, d, d, pointer(h), h, pointer(h), h, pointer(h),
        )
        self._control = _bind(
            security, "GetSecurityDescriptorControl", boolean, h, pointer(ctypes.c_uint16), pointer(d),
        )
        self._equal_sid = _bind(security, "EqualSid", boolean, h, h)
        self._valid_sid = _bind(security, "IsValidSid", boolean, h)
        self._sid_length = _bind(security, "GetLengthSid", d, h)
        self._valid_acl = _bind(security, "IsValidAcl", boolean, h)
        self._acl_info = _bind(security, "GetAclInformation", boolean, h, h, d, d)
        self._get_ace = _bind(security, "GetAce", boolean, h, d, pointer(h))
        self._nt_create = _bind(
            native, "NtCreateFile", ctypes.c_int32, pointer(h), d, pointer(_ObjectAttributes),
            pointer(_IoStatusBlock), h, d, d, d, d, h, d,
        )
        self._dos_error = _bind(native, "RtlNtStatusToDosError", d, ctypes.c_int32)
        self._write = _bind(kernel, "WriteFile", boolean, h, h, d, pointer(d), h)
        self._read = _bind(kernel, "ReadFile", boolean, h, h, d, pointer(d), h)
        self._flush = _bind(kernel, "FlushFileBuffers", boolean, h)
        self._seek = _bind(
            kernel, "SetFilePointerEx", boolean, h, ctypes.c_int64,
            pointer(ctypes.c_int64), d,
        )

    @staticmethod
    def _require_success(result: int) -> None:
        if not result:
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())

    def require_no_thread_token(self) -> None:
        token = ctypes.c_void_p()
        # Query the current thread in its effective context. An access error
        # does not establish the absence of an impersonation token.
        if self._open_thread_token(self._thread(), _TOKEN_QUERY, False, ctypes.byref(token)):
            if token.value and token.value != ctypes.c_void_p(-1).value:
                self.storage.close(token.value)
            raise OSError("Windows private file creation does not support thread impersonation")
        error = getattr(ctypes, "get_last_error")()
        if error != _ERROR_NO_TOKEN or token.value is not None:
            raise OSError("Windows private file thread token could not be verified")

    @contextmanager
    def private_security(self, *, directory: bool = False) -> Iterator[_PrivateSecurity]:
        self.require_no_thread_token()
        with ExitStack() as owned:
            token = ctypes.c_void_p()
            self._require_success(self._open_token(self._process(), _TOKEN_QUERY, ctypes.byref(token)))
            if token.value is None:
                raise OSError("Windows private file requires a valid process token")
            owned.callback(self.storage.close, token.value)
            elevated, length = ctypes.c_uint32(), ctypes.c_uint32()
            self._require_success(self._token_info(
                token, _TOKEN_ELEVATION, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(length),
            ))
            if length.value != ctypes.sizeof(elevated) or elevated.value:
                raise OSError("Windows private file creation requires an unelevated token")

            if self._token_info(token, _TOKEN_USER, None, 0, ctypes.byref(length)):
                raise OSError("unexpected Windows user identity query result")
            if getattr(ctypes, "get_last_error")() != _ERROR_INSUFFICIENT_BUFFER:
                self._require_success(0)
            if not ctypes.sizeof(_SidAndAttributes) <= length.value <= 65536:
                raise OSError("unexpected Windows user identity length")
            buffer = ctypes.create_string_buffer(length.value)
            self._require_success(self._token_info(
                token, _TOKEN_USER, ctypes.byref(buffer), length, ctypes.byref(length),
            ))
            # Keep the buffer live while its SID pointer is in use.
            user = _SidAndAttributes.from_buffer(buffer).sid
            first, end = ctypes.addressof(buffer), ctypes.addressof(buffer) + min(length.value, len(buffer))
            if not user or not first <= user <= end - 8 or not self._valid_sid(user):
                raise OSError("Windows token user identity could not be verified")
            if self._sid_length(user) > end - user:
                raise OSError("Windows token user identity could not be verified")
            user_text, system, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
            self._require_success(self._sid_text(user, ctypes.byref(user_text)))
            if user_text.value is None:
                raise OSError("Windows token user identity could not be verified")
            owned.callback(self._local_free, user_text)
            sid = ctypes.wstring_at(user_text)
            if not sid.startswith("S-1-5-21-"):
                raise OSError("Windows private file creation requires an ordinary local or domain account")
            self._require_success(self._text_sid("S-1-5-18", ctypes.byref(system)))
            if system.value is None:
                raise OSError("Windows system identity could not be verified")
            owned.callback(self._local_free, system)
            inheritance = "OICI" if directory else ""
            sddl = f"O:{sid}D:P(A;{inheritance};FA;;;SY)(A;{inheritance};FA;;;{sid})"
            self._require_success(self._text_sd(sddl, 1, ctypes.byref(descriptor), None))
            if descriptor.value is None:
                raise OSError("Windows private file security descriptor is unavailable")
            owned.callback(self._local_free, descriptor)
            yield _PrivateSecurity(user, system.value, descriptor.value)

    def require_local_ntfs(self, directory: int) -> None:
        self.local_ntfs_path(directory)

    def local_ntfs_path(self, directory: int) -> PureWindowsPath:
        path = ctypes.create_unicode_buffer(32768)
        returned = self._final_name(directory, ctypes.addressof(path), len(path), 0)
        self._require_success(returned)
        prefix = "\\\\?\\"
        if returned >= len(path) or not path.value.startswith(prefix):
            raise OSError("Windows private file creation requires a local fixed NTFS volume")
        drive, tail = ntpath.splitdrive(path.value[len(prefix):])
        if len(drive) != 2 or drive[1] != ":" or not tail.startswith("\\") or self._drive_type(drive + "\\") != 3:
            raise OSError("Windows private file creation requires a local fixed NTFS volume")
        fs = ctypes.create_unicode_buffer(32)
        self._require_success(self._volume(directory, None, 0, None, None, None, ctypes.addressof(fs), len(fs)))
        if fs.value != "NTFS":
            raise OSError("Windows private file creation requires a local fixed NTFS volume")
        return PureWindowsPath(path.value[len(prefix):])

    @contextmanager
    def security_info(
        self, handle: int, *, include_dacl: bool,
    ) -> Iterator[tuple[ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]]:
        owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        flags = _OWNER_SECURITY_INFORMATION | (_DACL_SECURITY_INFORMATION if include_dacl else 0)
        code = self._security_info(
            handle, _SE_FILE_OBJECT, flags, ctypes.byref(owner), None,
            ctypes.byref(dacl) if include_dacl else None, None, ctypes.byref(descriptor),
        )
        if code:
            raise getattr(ctypes, "WinError")(code)
        try:
            yield owner, dacl, descriptor
        finally:
            if descriptor.value:
                self._local_free(descriptor)

    def require_owner(self, directory: int, user: int) -> None:
        with self.security_info(directory, include_dacl=False) as (owner, _, _):
            if not owner.value or not self._equal_sid(owner, user):
                raise OSError("Windows private file directory is not owned by the current user")

    def verify_file(self, handle: int, security: _PrivateSecurity) -> None:
        self.verify_protected_acl(handle, security)
        standard = self.storage._query_as(handle, _FILE_STANDARD_INFO, _FileStandardInfo)
        if standard.end_of_file != 0:
            raise OSError("new Windows private file is not empty")

    def verify_protected_acl(
        self, handle: int, security: _PrivateSecurity, *, entry_flags: int = 0,
    ) -> None:
        self._verify_acl(handle, security, entry_flags=entry_flags)

    def verify_inherited_sidecar_acl(self, handle: int, security: _PrivateSecurity) -> None:
        self._verify_acl(handle, security, inherited_sidecar=True)

    def _verify_acl(
        self, handle: int, security: _PrivateSecurity, *,
        entry_flags: int = 0, inherited_sidecar: bool = False,
    ) -> None:
        with self.security_info(handle, include_dacl=True) as (owner, dacl, descriptor):
            if not owner.value or not dacl.value or not self._valid_acl(dacl):
                raise OSError("Windows private file owner or ACL could not be verified")
            flags, revision, length = ctypes.c_uint16(), ctypes.c_uint32(), _AclSize()
            self._require_success(self._control(descriptor, ctypes.byref(flags), ctypes.byref(revision)))
            self._require_success(self._acl_info(dacl, ctypes.byref(length), ctypes.sizeof(length), 2))
            if length.count != 2:
                raise OSError("Windows private file owner or ACL could not be verified")
            entries = []
            for index in range(length.count):
                item = ctypes.c_void_p()
                self._require_success(self._get_ace(dacl, index, ctypes.byref(item)))
                if item.value is None:
                    raise OSError("Windows private file ACL entry could not be verified")
                header = _AceHeader.from_address(item.value)
                if header.kind != 0 or header.size < 16:
                    raise OSError("Windows private file ACL entry could not be verified")
                mask = ctypes.c_uint32.from_address(item.value + ctypes.sizeof(_AceHeader)).value
                subject = item.value + ctypes.sizeof(_AceHeader) + ctypes.sizeof(ctypes.c_uint32)
                if not self._valid_sid(subject) or self._sid_length(subject) != header.size - 8:
                    raise OSError("Windows private file ACL subject could not be verified")
                role = "owner" if self._equal_sid(subject, security.user) else (
                    "system" if self._equal_sid(subject, security.system) else "unexpected"
                )
                entries.append((role, header.kind, header.flags, mask))
            _check_private_dacl(
                user_owns_file=bool(self._equal_sid(owner, security.user)),
                control=flags.value, entries=entries, entry_flags=entry_flags,
                inherited_sidecar=inherited_sidecar,
            )

    def create_relative(self, parent: int, name: bytes, security: _PrivateSecurity) -> int:
        handle = ctypes.c_void_p()
        try:
            self._open_relative_private(
                parent, name, security, handle=handle, purpose=_PrivateOpen.NEW_EMPTY_FILE,
            )
        except BaseException as exc:
            self._close_open_slot(handle, primary=exc)
            raise
        assert handle.value is not None
        return handle.value

    def open_coordination_lock_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity,
        *, existing_only: bool = False,
    ) -> AbstractContextManager[int]:
        purpose = _PrivateOpen.EXISTING_DATABASE_LOCK if existing_only else _PrivateOpen.DATABASE_LOCK
        return self._own_relative_private(parent, name, security, purpose=purpose)

    def open_staged_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity,
        *, effect: _StageOpenEffect,
    ) -> AbstractContextManager[int]:
        return self._own_relative_private(
            parent, name, security, purpose=_PrivateOpen.NEW_STAGED_FILE, effect=effect
        )

    def open_publication_stage_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity,
        *, effect: _StageOpenEffect,
    ) -> AbstractContextManager[int]:
        return self._own_relative_private(
            parent, name, security, purpose=_PrivateOpen.NEW_PUBLICATION_STAGE, effect=effect
        )

    def open_database_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity, *, create: bool,
    ) -> AbstractContextManager[int]:
        purpose = _PrivateOpen.OPEN_OR_CREATE_DATABASE if create else _PrivateOpen.EXISTING_DATABASE
        return self._own_relative_private(parent, name, security, purpose=purpose)

    def open_readonly_database_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity,
    ) -> AbstractContextManager[int]:
        return self._own_relative_private(
            parent, name, security, purpose=_PrivateOpen.EXISTING_READONLY_DATABASE
        )

    def open_database_sidecar_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity,
    ) -> AbstractContextManager[int]:
        return self._own_relative_private(parent, name, security, purpose=_PrivateOpen.EXISTING_SIDECAR)

    def open_private_directory_relative(
        self, parent: int, name: bytes, security: _PrivateSecurity, *,
        create: bool, effect: _StageOpenEffect | None = None,
    ) -> AbstractContextManager[int]:
        purpose = _PrivateOpen.NEW_PRIVATE_DIRECTORY if create else _PrivateOpen.EXISTING_PRIVATE_DIRECTORY
        return self._own_relative_private(parent, name, security, purpose=purpose, effect=effect)

    @contextmanager
    def _own_relative_private(
        self, parent: int, name: bytes, security: _PrivateSecurity, *, purpose: _PrivateOpen,
        effect: _StageOpenEffect | None = None,
    ) -> Iterator[int]:
        # NtCreateFile writes directly to a slot owned by this scope. Even an
        # interruption before the call returns to Python cannot lose the slot.
        handle = ctypes.c_void_p()
        primary: BaseException | None = None
        try:
            if effect is None:
                self._open_relative_private(
                    parent, name, security, handle=handle, purpose=purpose,
                )
            else:
                self._open_relative_private(
                    parent, name, security, handle=handle, purpose=purpose, effect=effect,
                )
            assert handle.value is not None
            yield handle.value
        except BaseException as exc:
            primary = exc
            raise
        finally:
            self._close_open_slot(handle, primary=primary)

    def _close_open_slot(
        self, handle: ctypes.c_void_p, *, primary: BaseException | None,
    ) -> None:
        if not handle.value or handle.value == ctypes.c_void_p(-1).value:
            return
        try:
            self.storage.close(handle.value)
        except OSError:
            if primary is None:
                raise
            primary.add_note("Windows private storage handle cleanup also failed.")

    def _open_relative_private(
        self, parent: int, name: bytes, security: _PrivateSecurity,
        *, handle: ctypes.c_void_p, purpose: _PrivateOpen,
        effect: _StageOpenEffect | None = None,
    ) -> None:
        buffer = ctypes.create_string_buffer(name, len(name) + 2)
        leaf = _UnicodeString(len(name), len(name) + 2, ctypes.addressof(buffer))
        io = _IoStatusBlock()
        # The coordination file must reject write-sharing. The SQLite main
        # file is read-only here while stock SQLite must be able to open it
        # for read/write. Only the exclusive new-stage purpose requests
        # data write access. No purpose uses overwrite/truncate.
        # Attribute-only access is not enough to enforce share restrictions;
        # both persistent opens request real read access, without reading bytes.
        access = _FILE_METADATA_READ
        sharing = 0x03  # FILE_SHARE_READ | FILE_SHARE_WRITE
        disposition = _FILE_CREATE
        expected: tuple[int, ...] = (_FILE_CREATED,)
        attributes = 0x40  # OBJ_CASE_INSENSITIVE for existing empty-file APIs.
        create_options = 0x00200060  # reparse point, synchronous, non-directory
        file_attributes = 0x80
        if purpose is _PrivateOpen.DATABASE_LOCK:
            access, sharing = _FILE_GENERIC_READ, 0x01  # FILE_SHARE_READ.
            disposition, expected = _FILE_OPEN_IF, (_FILE_OPENED, _FILE_CREATED)
        elif purpose is _PrivateOpen.EXISTING_DATABASE_LOCK:
            access, sharing, attributes = _FILE_GENERIC_READ, 0x01, 0
            disposition, expected = _FILE_OPEN, (_FILE_OPENED,)
        elif purpose in {_PrivateOpen.NEW_STAGED_FILE, _PrivateOpen.NEW_PUBLICATION_STAGE}:
            if effect is None:
                raise ValueError("private staging requires effect tracking")
            access, sharing = _FILE_GENERIC_READ | _FILE_WRITE_DATA, 0x01
            if purpose is _PrivateOpen.NEW_PUBLICATION_STAGE:
                access |= _DELETE
        elif purpose is _PrivateOpen.EXISTING_DATABASE:
            access, attributes = _FILE_GENERIC_READ, 0
            disposition, expected = _FILE_OPEN, (_FILE_OPENED,)
        elif purpose is _PrivateOpen.EXISTING_READONLY_DATABASE:
            access, sharing, attributes = _FILE_GENERIC_READ, 0x01, 0
            disposition, expected = _FILE_OPEN, (_FILE_OPENED,)
        elif purpose is _PrivateOpen.OPEN_OR_CREATE_DATABASE:
            access, attributes = _FILE_GENERIC_READ, 0
            disposition, expected = _FILE_OPEN_IF, (_FILE_OPENED, _FILE_CREATED)
        elif purpose is _PrivateOpen.EXISTING_SIDECAR:
            # Metadata-only observation. SQLite must remain free to remove
            # or recreate the sidecar; this is not a retained path pin.
            sharing, attributes = 0x07, 0
            disposition, expected = _FILE_OPEN, (_FILE_OPENED,)
        elif purpose in {_PrivateOpen.NEW_PRIVATE_DIRECTORY, _PrivateOpen.EXISTING_PRIVATE_DIRECTORY}:
            access, sharing, attributes = _FILE_GENERIC_READ, 0x01, 0
            create_options = 0x00200021  # reparse point, synchronous, directory
            file_attributes = 0x10
            if purpose is _PrivateOpen.NEW_PRIVATE_DIRECTORY:
                if effect is None:
                    raise ValueError("private directory creation requires effect tracking")
            else:
                disposition, expected = _FILE_OPEN, (_FILE_OPENED,)
        elif purpose is not _PrivateOpen.NEW_EMPTY_FILE:
            raise ValueError("unknown Windows private storage open purpose")
        attrs = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(leaf),
            attributes, security.descriptor if disposition != _FILE_OPEN else None, None,
        )
        self.require_no_thread_token()
        if effect is not None:
            effect.dispatched = True
        result = self._nt_create(
            ctypes.byref(handle), access, ctypes.byref(attrs), ctypes.byref(io),
            None, file_attributes, sharing, disposition, create_options, None, 0,
        )
        if purpose is _PrivateOpen.NEW_EMPTY_FILE and result == _STATUS_OBJECT_NAME_COLLISION:
            raise FileExistsError(errno.EEXIST, "Windows private file already exists")
        if (
            purpose in {_PrivateOpen.NEW_STAGED_FILE, _PrivateOpen.NEW_PUBLICATION_STAGE}
            and result == _STATUS_OBJECT_NAME_COLLISION
            and handle.value is None
        ):
            raise _StagedFileCollision(errno.EEXIST, "Windows private stage already exists")
        if (
            purpose is _PrivateOpen.NEW_PRIVATE_DIRECTORY
            and result == _STATUS_OBJECT_NAME_COLLISION
            and handle.value is None
        ):
            raise _PrivateDirectoryCollision(errno.EEXIST, "Windows private directory already exists")
        if (
            purpose is _PrivateOpen.EXISTING_SIDECAR
            and result == _STATUS_OBJECT_NAME_NOT_FOUND
            and handle.value is None
        ):
            raise _MissingDatabaseSidecar(errno.ENOENT, "Windows SQLite sidecar not present")
        if result < 0:
            raise getattr(ctypes, "WinError")(self._dos_error(result))
        if not handle.value or handle.value == ctypes.c_void_p(-1).value:
            raise OSError("Windows private file open did not return a valid handle")
        if result != 0 or io.information not in expected:
            if purpose in {_PrivateOpen.DATABASE_LOCK, _PrivateOpen.EXISTING_DATABASE_LOCK}:
                raise OSError("Windows private coordination file was not opened or created synchronously")
            if purpose is _PrivateOpen.NEW_EMPTY_FILE:
                raise OSError("Windows private file creation was not exclusive and synchronous")
            if purpose is _PrivateOpen.NEW_STAGED_FILE:
                raise OSError("Windows private stage creation was not exclusive and synchronous")
            if purpose in {_PrivateOpen.NEW_PRIVATE_DIRECTORY, _PrivateOpen.EXISTING_PRIVATE_DIRECTORY}:
                raise OSError("Windows private directory open was not synchronous")
            raise OSError("Windows private session database main file did not open synchronously")

    def _seek_start(self, handle: int) -> None:
        position = ctypes.c_int64()
        self._require_success(self._seek(handle, 0, ctypes.byref(position), 0))
        if position.value != 0:
            raise OSError("Windows private stage seek did not reach its start")

    def write_and_verify_stage(self, handle: int, payload: bytes) -> str:
        """Write and verify one newly-created stage on the same owned handle."""
        self._seek_start(handle)
        offset = 0
        while offset < len(payload):
            chunk = payload[offset:offset + 1024 * 1024]
            count = ctypes.c_uint32()
            buffer = ctypes.create_string_buffer(chunk)
            self._require_success(self._write(handle, buffer, len(chunk), ctypes.byref(count), None))
            if not 0 < count.value <= len(chunk):
                raise OSError("Windows private stage write made invalid progress")
            offset += count.value
        self._require_success(self._flush(handle))
        result = self.read_bounded_file_digest(handle, len(payload))
        if result != hashlib.sha256(payload).hexdigest():
            raise OSError("Windows private stage readback did not match written bytes")
        return result

    def read_bounded_file_digest(self, handle: int, expected_size: int) -> str:
        """Bounded same-handle read; caller owns the file and excludes writers."""
        if not 0 <= expected_size <= _MAX_PRIVATE_STAGE_BYTES:
            raise ValueError("Windows private digest size exceeds its limit")
        self._seek_start(handle)
        digest = hashlib.sha256()
        total = 0
        while True:
            requested = min(1024 * 1024, expected_size + 1 - total)
            buffer = ctypes.create_string_buffer(requested)
            count = ctypes.c_uint32()
            self._require_success(self._read(handle, buffer, requested, ctypes.byref(count), None))
            if count.value > requested:
                raise OSError("Windows private stage read returned invalid progress")
            if not count.value:
                break
            total += count.value
            if total > expected_size:
                raise OSError("Windows private stage readback exceeded expected size")
            digest.update(buffer.raw[:count.value])
        size = self.storage._query_as(
            handle, _FILE_STANDARD_INFO, _FileStandardInfo
        ).end_of_file
        result = digest.hexdigest()
        if total != expected_size or size != expected_size:
            raise OSError("Windows private stage readback did not match written bytes")
        return result

    def read_database_header(self, handle: int) -> bytes:
        """Read the fixed-size SQLite header from an existing pinned file."""
        self._seek_start(handle)
        header = bytearray()
        while len(header) < 100:
            remaining = 100 - len(header)
            buffer = ctypes.create_string_buffer(remaining)
            count = ctypes.c_uint32()
            self._require_success(
                self._read(handle, buffer, remaining, ctypes.byref(count), None)
            )
            if not 0 < count.value <= remaining:
                raise OSError("Windows private database header is incomplete")
            header.extend(buffer.raw[:count.value])
        return bytes(header)


@cache
def _windows_private_api() -> _WindowsPrivateFileApi:
    return _WindowsPrivateFileApi()


@contextmanager
def create_empty_private_windows_child(
    directory: int, name: str, *, directory_identity: WindowsStorageIdentity,
) -> Iterator[int]:
    """Create and verify a new private empty file, yielding its metadata handle.

    The caller owns and retains the trusted local directory handle and is
    responsible for establishing its private namespace. The caller must not
    impersonate or change the calling thread's token during the operation.
    An existing entry is never opened or changed. Failure after creation may
    leave the empty artifact, but never replaces a target or attempts
    pathname-based cleanup.
    """

    leaf = _storage_leaf_bytes(name)
    api = _windows_private_api()
    with api.private_security() as security:
        _check_handle(api.storage.info(directory), directory=True, expected=directory_identity)
        api.require_local_ntfs(directory)
        api.require_owner(directory, security.user)
        child = api.create_relative(directory, leaf, security)
        try:
            _verify_private_child(api, directory, directory_identity, child, security)
            yield child
        finally:
            api.storage.close(child)


def _verify_private_child(
    api: _WindowsPrivateFileApi,
    directory: int,
    directory_identity: WindowsStorageIdentity,
    child: int,
    security: _PrivateSecurity,
) -> None:
    info = api.storage.info(child)
    _check_handle(info, directory=False)
    if (
        info.identity == directory_identity
        or info.identity.volume_serial_number != directory_identity.volume_serial_number
    ):
        raise OSError("Windows private file identity did not bind to its directory")
    api.verify_file(child, security)
    _check_handle(api.storage.info(directory), directory=True, expected=directory_identity)


@contextmanager
def open_private_windows_database_lock(
    directory: int, name: str, *, directory_identity: WindowsStorageIdentity,
) -> Iterator[int]:
    """Yield a borrowed read-only HANDLE for one private empty database lock.

    The caller retains a trusted local directory handle and establishes the
    private namespace. It must not impersonate or change the calling token
    during this operation. The current entry is validated on the same held
    handle; this is not a previous child identity check. Only a new file
    receives the explicit DACL; an existing file must already qualify.
    The caller may use the HANDLE for locking only while this scope is live.
    It must neither close the HANDLE nor transfer it to a CRT descriptor.
    """

    if not name.startswith(".") or not name.endswith(".ash-lock") or len(name) <= len("..ash-lock"):
        raise ValueError("Windows database coordination requires a dedicated lock name")
    leaf = _storage_leaf_bytes(name)
    api = _windows_private_api()
    with api.private_security() as security:
        _check_handle(api.storage.info(directory), directory=True, expected=directory_identity)
        api.require_local_ntfs(directory)
        api.require_owner(directory, security.user)
        with api.open_coordination_lock_relative(directory, leaf, security) as handle:
            _verify_private_child(api, directory, directory_identity, handle, security)
            yield handle


@contextmanager
def open_existing_private_windows_database_lock(
    directory: int, name: str, *, directory_identity: WindowsStorageIdentity, expected_parent_path: PureWindowsPath,
) -> Iterator[int]:
    """Open only the exact existing private empty lock; never create or repair it."""
    if not name.startswith(".") or not name.endswith(".ash-lock") or len(name) <= len("..ash-lock"):
        raise ValueError("Windows database coordination requires a dedicated lock name")
    leaf = _storage_leaf_bytes(name)
    api = _windows_private_api()
    with api.private_security() as security:
        _verify_database_directory(api, directory, directory_identity, expected_parent_path, security)
        with api.open_coordination_lock_relative(directory, leaf, security, existing_only=True) as handle:
            _verify_private_child(api, directory, directory_identity, handle, security)
            if api.local_ntfs_path(handle).parts != (expected_parent_path / name).parts:
                raise OSError("Windows existing coordination lock name changed")
            _verify_database_directory(api, directory, directory_identity, expected_parent_path, security)
            yield handle


def verify_private_windows_database_directory(
    directory: int, *, directory_identity: WindowsStorageIdentity, expected_path: PureWindowsPath,
) -> None:
    """Verify a live Windows database parent, without opening a pathname.

    The caller already owns the directory handle and must keep it live.
    This checks an exact physical local NTFS name and rejects a DACL that
    could let later SQLite sidecars inherit broader access.
    """

    api = _windows_private_api()
    with api.private_security() as security:
        _verify_database_directory(api, directory, directory_identity, expected_path, security)


def _verify_database_directory(
    api: _WindowsPrivateFileApi, directory: int, identity: WindowsStorageIdentity,
    expected_path: PureWindowsPath, security: _PrivateSecurity,
) -> None:
    _check_handle(api.storage.info(directory), directory=True, expected=identity)
    # PureWindowsPath equality folds case; a case-sensitive NTFS directory
    # could then compare equal to a different name. Require the held name.
    if api.local_ntfs_path(directory).parts != expected_path.parts:
        raise OSError("Windows session database parent path does not match its held directory")
    # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE, owner and SYSTEM only.
    api.verify_protected_acl(directory, security, entry_flags=0x03)
    _check_handle(api.storage.info(directory), directory=True, expected=identity)


@contextmanager
def open_existing_private_windows_database_directory(
    parent: int, *, parent_identity: WindowsStorageIdentity, expected_path: PureWindowsPath,
) -> Iterator[WindowsPrivateDirectory]:
    """Open only a strict existing DB directory relative to a held ordinary parent."""
    leaf = _storage_leaf_bytes(expected_path.name)
    api = _windows_private_api()
    with api.private_security(directory=True) as security:
        def verify_parent() -> None:
            _check_handle(api.storage.info(parent), directory=True, expected=parent_identity)
            if api.local_ntfs_path(parent).parts != expected_path.parent.parts:
                raise OSError("Windows existing database ancestor path changed")

        verify_parent()
        with api.open_private_directory_relative(parent, leaf, security, create=False) as child:
            identity = api.storage.info(child).identity
            if identity == parent_identity or identity.volume_serial_number != parent_identity.volume_serial_number:
                raise OSError("Windows existing database directory crossed its parent identity")
            _verify_database_directory(api, child, identity, expected_path, security)
            verify_parent()
            yield WindowsPrivateDirectory(child, identity, False)


@contextmanager
def open_private_windows_directory(
    directory: int, name: str, *,
    directory_identity: WindowsStorageIdentity,
    expected_parent_path: PureWindowsPath,
) -> Iterator[WindowsPrivateDirectory]:
    """Create or verify a private child under an already private held root.

    The caller retains the trusted parent, its exclusive namespace and token.
    This does not bootstrap an arbitrary home directory or repair a weak ACL.
    Only a new directory receives an explicit protected inheritable DACL.
    Existing entries are opened separately after exact no-handle collision,
    never repaired, replaced or deleted. The yielded HANDLE stays borrowed.
    """
    leaf = _storage_leaf_bytes(name)
    if not expected_parent_path.is_absolute() or len(expected_parent_path.drive) != 2:
        raise ValueError("Windows private directory requires an absolute local parent path")
    expected = expected_parent_path / name
    api = _windows_private_api()
    effect = _StageOpenEffect()
    body_raised = False

    def verify(handle: int, identity: WindowsStorageIdentity, path: PureWindowsPath,
               security: _PrivateSecurity) -> None:
        _verify_database_directory(api, handle, identity, path, security)
        if api.storage._query_as(handle, 23, _DirectoryCaseInfo).flags != 0:
            raise OSError("Windows private directories must be case-insensitive")

    try:
        with api.private_security(directory=True) as security, ExitStack() as owned:
            verify(directory, directory_identity, expected_parent_path, security)
            created = True
            try:
                # NtCreateFile is synchronous; the native out slot and all
                # arguments stay owned until the final create/open status.
                child = owned.enter_context(api.open_private_directory_relative(
                    directory, leaf, security, create=True, effect=effect,
                ))
            except _PrivateDirectoryCollision:
                effect.dispatched = False
                created = False
                child = owned.enter_context(api.open_private_directory_relative(
                    directory, leaf, security, create=False,
                ))
            identity = api.storage.info(child).identity
            if identity == directory_identity or identity.volume_serial_number != directory_identity.volume_serial_number:
                raise OSError("Windows private directory identity did not bind to its parent")
            verify(child, identity, expected, security)
            verify(directory, directory_identity, expected_parent_path, security)
            try:
                yield WindowsPrivateDirectory(handle=child, identity=identity, created=created)
            except BaseException:
                body_raised = True
                raise
    except Exception as exc:
        if effect.dispatched and not body_raised:
            raise WindowsPrivateDirectoryUncertain(
                "Windows private directory creation failed after dispatch; an entry may remain"
            ) from exc
        raise
    except BaseException as exc:
        if effect.dispatched and not body_raised:
            exc.add_note("Windows private directory creation was interrupted; an entry may remain.")
        raise


def _prepare_verified_private_stage(
    api: _WindowsPrivateFileApi, directory: int, directory_identity: WindowsStorageIdentity,
    child: int, security: _PrivateSecurity, expected: PureWindowsPath, payload: bytes,
) -> WindowsPrivateStagedFile:
    _verify_private_child(api, directory, directory_identity, child, security)
    info = api.storage.info(child)
    if api.local_ntfs_path(child).parts != expected.parts:
        raise OSError("Windows private stage physical name did not match")
    _verify_database_directory(api, directory, directory_identity, expected.parent, security)
    digest = api.write_and_verify_stage(child, payload)
    _check_handle(api.storage.info(child), directory=False, expected=info.identity)
    api.verify_protected_acl(child, security)
    if api.local_ntfs_path(child).parts != expected.parts:
        raise OSError("Windows private stage physical name changed")
    _verify_database_directory(api, directory, directory_identity, expected.parent, security)
    return WindowsPrivateStagedFile(identity=info.identity, size=len(payload), sha256=digest)


def stage_private_windows_bytes(
    directory: int, name: str, payload: bytes, *,
    directory_identity: WindowsStorageIdentity,
    expected_parent_path: PureWindowsPath,
) -> WindowsPrivateStagedFile:
    """Exclusively stage bounded bytes in a caller-owned private namespace.

    The caller establishes the trusted directory, retains its live HANDLE and
    must not change its effective token or namespace during this operation.
    This verifies flushed bytes on one newly-created handle, not atomic
    publication or durable directory metadata. After dispatch, failure can
    leave a private artifact; this operation never reopens, replaces or
    deletes a pathname and confers no workspace mutation authority.
    """
    if type(payload) is not bytes:
        raise TypeError("Windows private staging requires immutable bytes")
    if len(payload) > _MAX_PRIVATE_STAGE_BYTES:
        raise ValueError(f"Windows private stage exceeds {_MAX_PRIVATE_STAGE_BYTES} bytes")
    leaf = _storage_leaf_bytes(name)
    if not expected_parent_path.is_absolute() or len(expected_parent_path.drive) != 2:
        raise ValueError("Windows private staging requires an absolute local parent path")
    expected = expected_parent_path / name
    api = _windows_private_api()
    effect = _StageOpenEffect()
    try:
        with api.private_security() as security:
            _verify_database_directory(
                api, directory, directory_identity, expected_parent_path, security
            )
            with api.open_staged_relative(directory, leaf, security, effect=effect) as child:
                receipt = _prepare_verified_private_stage(api, directory, directory_identity, child, security, expected, payload)
            return receipt
    except _StagedFileCollision:
        raise
    except Exception as exc:
        if effect.dispatched:
            raise WindowsPrivateStagingUncertain(
                "Windows private staging failed after dispatch; an artifact may remain"
            ) from exc
        raise
    except BaseException as exc:
        if effect.dispatched:
            exc.add_note("Windows private staging was interrupted; an artifact may remain.")
        raise


@contextmanager
def _open_private_windows_publication_stage(
    directory: int, name: str, payload: bytes, *, directory_identity: WindowsStorageIdentity,
    expected_parent_path: PureWindowsPath,
) -> Iterator[tuple[int, WindowsPrivateStagedFile]]:
    """Borrow one verified stage with DELETE access for a supervised rename.

    Only a caller-owned strict private namespace may use this capability.
    The caller must retain the owner scope until the child is terminal and
    reconcile the same HANDLE with the final name before reporting success.
    This helper never publishes, deletes, retries or cleans up a stage.
    """
    if type(payload) is not bytes:
        raise TypeError("Windows private staging requires immutable bytes")
    if len(payload) > _MAX_PRIVATE_STAGE_BYTES:
        raise ValueError(f"Windows private stage exceeds {_MAX_PRIVATE_STAGE_BYTES} bytes")
    leaf = _storage_leaf_bytes(name)
    if not expected_parent_path.is_absolute() or len(expected_parent_path.drive) != 2:
        raise ValueError("Windows private staging requires an absolute local parent path")
    api = _windows_private_api()
    effect = _StageOpenEffect()
    body_raised = False
    try:
        with api.private_security() as security:
            _verify_database_directory(api, directory, directory_identity, expected_parent_path, security)
            with api.open_publication_stage_relative(directory, leaf, security, effect=effect) as child:
                receipt = _prepare_verified_private_stage(
                    api, directory, directory_identity, child, security, expected_parent_path / name, payload,
                )
                try:
                    yield child, receipt
                except BaseException:
                    body_raised = True
                    raise
    except _StagedFileCollision:
        raise
    except Exception as exc:
        if effect.dispatched and not body_raised:
            raise WindowsPrivateStagingUncertain("Windows publication stage failed; an artifact may remain") from exc
        raise
    except BaseException as exc:
        if effect.dispatched and not body_raised:
            exc.add_note("Windows publication stage was interrupted; an artifact may remain.")
        raise


@contextmanager
def pin_private_windows_database_main(
    directory: int, *, directory_identity: WindowsStorageIdentity,
    expected_path: PureWindowsPath, create: bool = False, read_only: bool = False,
) -> Iterator[WindowsPinnedDatabaseFile]:
    """Pin a private main file under a caller-held local database directory.

    The caller establishes the trusted namespace, holds its exact directory
    root throughout this scope, and keeps its security context unchanged.
    Existing files are neither overwritten nor privately re-permissioned.
    Opt-in creation can leave a new private empty entry if verification
    fails; the helper does not clean up by path. A held identity does not
    pin contents. This neither opens SQLite nor qualifies its sidecars.
    Read-only qualification refuses ordinary write sharing and creation;
    the default remains compatible with a separately coordinated SQLite writer.
    """

    drive = expected_path.drive
    if not expected_path.is_absolute() or len(drive) != 2 or drive[1] != ":":
        raise ValueError("Windows session database main file requires an absolute local path")
    if create and read_only:
        raise ValueError("Windows read-only database pin cannot create a file")
    leaf = _storage_leaf_bytes(expected_path.name)
    api = _windows_private_api()
    with api.private_security() as security:
        _verify_database_directory(api, directory, directory_identity, expected_path.parent, security)
        scope = (
            api.open_readonly_database_relative(directory, leaf, security)
            if read_only else api.open_database_relative(directory, leaf, security, create=create)
        )
        with scope as handle:
            identity = _verify_database_main_handle(api, directory_identity, handle, expected_path, security)
            standard = api.storage._query_as(handle, _FILE_STANDARD_INFO, _FileStandardInfo)
            if standard.end_of_file < 0:
                raise OSError("Windows session database main file size could not be verified")
            _check_handle(api.storage.info(handle), directory=False, expected=identity)
            _verify_database_directory(api, directory, directory_identity, expected_path.parent, security)
            yield WindowsPinnedDatabaseFile(handle, identity, standard.end_of_file)


def _verify_database_main_handle(
    api: _WindowsPrivateFileApi, directory_identity: WindowsStorageIdentity, handle: int,
    expected_path: PureWindowsPath, security: _PrivateSecurity,
    *, expected_identity: WindowsStorageIdentity | None = None,
) -> WindowsStorageIdentity:
    info = api.storage.info(handle)
    _check_handle(info, directory=False, expected=expected_identity)
    if (
        info.identity == directory_identity
        or info.identity.volume_serial_number != directory_identity.volume_serial_number
        or api.local_ntfs_path(handle).parts != expected_path.parts
    ):
        raise OSError("Windows session database main file path or identity changed")
    api.verify_protected_acl(handle, security)
    return info.identity


def inspect_private_windows_database_sidecars(
    directory: int, *, directory_identity: WindowsStorageIdentity,
    database: WindowsPinnedDatabaseFile, expected_path: PureWindowsPath,
) -> tuple[str, ...]:
    """Verify any standard SQLite sidecars present in the trusted private root.

    The caller keeps the live directory, main pin and DB coordination lease
    for the entire inspection and subsequent SQLite use. The root must
    independently exclude unrelated namespace writers. Only the three
    standard sibling names are observed; this does not qualify short-name
    VFS variants, SQLite's own future creations, or hostile same-owner races.
    No sidecar is created, removed, altered, or held open after inspection.
    """
    return _inspect_private_windows_database_sidecars(
        directory, directory_identity=directory_identity,
        database=database, expected_path=expected_path,
    )


def _inspect_private_windows_database_sidecars(
    directory: int, *, directory_identity: WindowsStorageIdentity,
    database: WindowsPinnedDatabaseFile, expected_path: PureWindowsPath,
    metadata: list[WindowsPrivateDatabaseSidecar] | None = None,
) -> tuple[str, ...]:
    """Internal observations used under either caller-owned private contract."""

    suffixes = ("-journal", "-wal", "-shm")
    names = tuple((suffix, expected_path.with_name(expected_path.name + suffix)) for suffix in suffixes)
    names_and_leaves = tuple((suffix, path, _storage_leaf_bytes(path.name)) for suffix, path in names)
    api = _windows_private_api()
    present: list[str] = []
    with api.private_security() as security:
        _verify_database_directory(api, directory, directory_identity, expected_path.parent, security)
        _verify_database_main_handle(
            api, directory_identity, database.handle, expected_path, security,
            expected_identity=database.identity,
        )
        for suffix, path, leaf in names_and_leaves:
            try:
                with api.open_database_sidecar_relative(directory, leaf, security) as handle:
                    info = api.storage.info(handle)
                    _check_handle(info, directory=False)
                    if (
                        info.identity in (directory_identity, database.identity)
                        or info.identity.volume_serial_number != directory_identity.volume_serial_number
                        or api.local_ntfs_path(handle).parts != path.parts
                    ):
                        raise OSError("Windows SQLite sidecar path or identity could not be verified")
                    if metadata is not None:
                        size = api.storage._query_as(handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                    api.verify_inherited_sidecar_acl(handle, security)
                    _check_handle(api.storage.info(handle), directory=False, expected=info.identity)
                    if metadata is not None:
                        current_size = api.storage._query_as(handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                        if size < 0 or current_size != size or api.local_ntfs_path(handle).parts != path.parts:
                            raise OSError("Windows SQLite sidecar changed during inspection")
                        metadata.append(WindowsPrivateDatabaseSidecar(suffix, info.identity, size))
                    present.append(suffix)
            except _MissingDatabaseSidecar:
                continue
        _verify_database_main_handle(
            api, directory_identity, database.handle, expected_path, security,
            expected_identity=database.identity,
        )
        _verify_database_directory(api, directory, directory_identity, expected_path.parent, security)
    return tuple(present)


def _inspect_private_windows_database_sidecar_metadata(
    directory: int, *, directory_identity: WindowsStorageIdentity,
    database: WindowsPinnedDatabaseFile, expected_path: PureWindowsPath,
) -> tuple[WindowsPrivateDatabaseSidecar, ...]:
    """Same private lease contract as suffix inspection, with exact HANDLE metadata."""
    observations: list[WindowsPrivateDatabaseSidecar] = []
    _inspect_private_windows_database_sidecars(
        directory, directory_identity=directory_identity, database=database,
        expected_path=expected_path, metadata=observations,
    )
    return tuple(observations)
