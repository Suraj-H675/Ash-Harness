"""Race-resistant workspace file I/O primitives."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import secrets
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Iterator

from ash.safety.anchored_fs import AnchoredDirectory, AnchoredFilesystemError
from ash.safety.guard import SafetyGuard, SafetyViolation


class ScopedIOError(OSError):
    """A scoped filesystem operation could not be completed safely."""


class ScopedFileChanged(ScopedIOError):
    """The destination changed between validation and mutation."""


class ScopedEffectUncertain(ScopedIOError):
    """An effect was published, but post-publication completion is uncertain."""


class ScopedPathKind(Enum):
    FILE = "file"
    DIRECTORY = "directory"
    OTHER = "other"


_DestinationCheck = Callable[[str, os.stat_result, os.stat_result | None], None]


_MUTATION_STATE_GUARD = threading.Lock()
_MUTATION_OWNER: tuple[str, int] | None = None
_MUTATION_DEPTH = 0


@dataclass(frozen=True)
class ScopedFileSnapshot:
    """A bounded, safely opened snapshot of one workspace file."""

    exists: bool
    content: bytes
    mode: int | None
    sha256: str


def read_scoped_bytes(
    path: str | Path,
    guard: SafetyGuard,
    *,
    max_bytes: int | None = None,
) -> tuple[Path, bytes]:
    """Read a regular file without following any workspace link component."""

    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes cannot be negative")
    target = guard.validate_mutation_path(path)
    if os.name == "nt":
        from ash.safety.windows_workspace_read import (
            WindowsWorkspaceReadChangedError,
            WindowsWorkspaceReadLimitError,
            WindowsWorkspaceReadLinkError,
            read_windows_workspace_bytes,
        )

        try:
            return target, read_windows_workspace_bytes(
                guard.project_root, target,
                root_identity=guard.project_root_identity, max_bytes=max_bytes,
            )
        except (WindowsWorkspaceReadLimitError, WindowsWorkspaceReadLinkError) as exc:
            raise ScopedIOError(str(exc)) from exc
        except WindowsWorkspaceReadChangedError as exc:
            raise ScopedFileChanged(str(exc)) from exc
    if _supports_anchored_io():
        with _open_parent(target, guard, create=False) as (parent_fd, name):
            flags = os.O_RDONLY | _flag("O_CLOEXEC") | _flag("O_NOFOLLOW")
            try:
                fd = os.open(name, flags, dir_fd=parent_fd)
            except OSError as exc:
                raise _scoped_open_error(target, exc) from exc
            try:
                metadata = os.fstat(fd)
                if not stat.S_ISREG(metadata.st_mode):
                    raise ScopedIOError(f"not a regular file: {target}")
                return target, _read_all(fd, max_bytes=max_bytes)
            finally:
                os.close(fd)
    return target, _fallback_read(target, guard, max_bytes=max_bytes)


def snapshot_scoped_file(
    path: str | Path,
    guard: SafetyGuard,
    *,
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> tuple[Path, ScopedFileSnapshot]:
    """Capture one regular file without following a changed path component.

    When ``require_single_link`` is true, reject files that have more than one
    hard link. The link count is checked on the anchored entry and opened file.
    Native Windows additionally rejects multi-link files by default.
    """

    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes cannot be negative")
    target = guard.validate_mutation_path(path)
    if os.name == "nt":
        from ash.safety.windows_workspace_read import (
            WindowsWorkspaceReadChangedError,
            WindowsWorkspaceReadLimitError,
            WindowsWorkspaceReadLinkError,
            snapshot_windows_workspace_file,
        )

        try:
            snapshot = snapshot_windows_workspace_file(
                guard.project_root, target,
                root_identity=guard.project_root_identity, max_bytes=max_bytes,
            )
        except (WindowsWorkspaceReadLimitError, WindowsWorkspaceReadLinkError) as exc:
            raise ScopedIOError(str(exc)) from exc
        except WindowsWorkspaceReadChangedError as exc:
            raise ScopedFileChanged(str(exc)) from exc
        if snapshot is None:
            return target, _missing_snapshot()
        return target, ScopedFileSnapshot(
            exists=True,
            content=snapshot.content,
            mode=snapshot.mode,
            sha256=hashlib.sha256(snapshot.content).hexdigest(),
        )
    if _supports_anchored_io():
        try:
            with _open_parent(target, guard, create=False) as (parent_fd, name):
                existing = _stat_entry(parent_fd, name)
                if existing is None:
                    return target, _missing_snapshot()
                if not stat.S_ISREG(existing.st_mode):
                    raise ScopedIOError(f"not a regular file: {target}")
                if require_single_link:
                    _require_single_link(existing, target)
                flags = os.O_RDONLY | _flag("O_CLOEXEC") | _flag("O_NOFOLLOW")
                try:
                    fd = os.open(name, flags, dir_fd=parent_fd)
                except FileNotFoundError:
                    raise ScopedFileChanged(f"file disappeared while opening: {target}")
                except OSError as exc:
                    raise _scoped_open_error(target, exc) from exc
                try:
                    opened = os.fstat(fd)
                    if require_single_link:
                        _require_single_link(opened, target)
                    if not _same_file(existing, opened):
                        raise ScopedFileChanged(f"file changed while opening: {target}")
                    content = _read_all(fd, max_bytes=max_bytes)
                    finished = os.fstat(fd)
                    if require_single_link:
                        _require_single_link(finished, target)
                    if not _same_snapshot(opened, finished):
                        raise ScopedFileChanged(f"file changed while reading: {target}")
                    return target, ScopedFileSnapshot(
                        exists=True,
                        content=content,
                        mode=finished.st_mode,
                        sha256=hashlib.sha256(content).hexdigest(),
                    )
                finally:
                    os.close(fd)
        except FileNotFoundError:
            return target, _missing_snapshot()
    return target, _fallback_snapshot(
        target,
        guard,
        max_bytes=max_bytes,
        require_single_link=require_single_link,
    )


def stat_scoped_path(
    path: str | Path,
    guard: SafetyGuard,
) -> tuple[Path, os.stat_result]:
    """Return no-follow metadata for one workspace entry."""

    target = guard.validate_mutation_path(path)
    if _supports_anchored_io():
        if target == guard.project_root:
            flags = (
                os.O_RDONLY
                | _flag("O_DIRECTORY")
                | _flag("O_CLOEXEC")
                | _flag("O_NOFOLLOW")
            )
            try:
                directory_fd = os.open(guard.project_root, flags)
            except OSError as exc:
                raise _scoped_open_error(target, exc) from exc
            try:
                guard.verify_project_root_descriptor(directory_fd)
                return target, os.fstat(directory_fd)
            finally:
                os.close(directory_fd)
        with _open_parent(target, guard, create=False) as (parent_fd, name):
            try:
                metadata = os.stat(
                    name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except OSError as exc:
                raise _scoped_open_error(target, exc) from exc
            if stat.S_ISLNK(metadata.st_mode):
                raise ScopedIOError(f"path is a symlink: {target}")
            return target, metadata

    before = _fallback_identity(target)
    assert before is not None
    guard.validate_mutation_path(target)
    after = _fallback_identity(target)
    assert after is not None
    if not _same_snapshot(before, after):
        raise ScopedFileChanged(f"path changed while inspecting: {target}")
    return target, after


def inspect_scoped_path_kind(path: str | Path, guard: SafetyGuard) -> ScopedPathKind:
    """Observe entry kind for discovery, not ownership or mutation authority."""
    if os.name == "nt":
        from ash.safety.windows_workspace_read import inspect_windows_workspace_kind

        target = guard.validate_mutation_path(path)
        return ScopedPathKind(inspect_windows_workspace_kind(
            guard.project_root, target, root_identity=guard.project_root_identity,
        ))
    _, metadata = stat_scoped_path(path, guard)
    if stat.S_ISDIR(metadata.st_mode):
        return ScopedPathKind.DIRECTORY
    if stat.S_ISREG(metadata.st_mode):
        return ScopedPathKind.FILE
    return ScopedPathKind.OTHER


def list_scoped_directory(
    path: str | Path,
    guard: SafetyGuard,
) -> tuple[Path, list[tuple[str, bool]]]:
    """List names and directory flags without following workspace links."""

    target = guard.validate_mutation_path(path)
    if os.name == "nt":
        from ash.safety.windows_workspace_read import (
            WindowsWorkspaceReadChangedError,
            WindowsWorkspaceReadLimitError,
            list_windows_workspace_directory,
        )

        try:
            return target, list_windows_workspace_directory(
                guard.project_root, target, root_identity=guard.project_root_identity,
            )
        except WindowsWorkspaceReadLimitError as exc:
            raise ScopedIOError(str(exc)) from exc
        except WindowsWorkspaceReadChangedError as exc:
            raise ScopedFileChanged(str(exc)) from exc
    if _supports_anchored_io():
        if target == guard.project_root:
            flags = (
                os.O_RDONLY
                | _flag("O_DIRECTORY")
                | _flag("O_CLOEXEC")
                | _flag("O_NOFOLLOW")
            )
            directory_fd = os.open(guard.project_root, flags)
            try:
                guard.verify_project_root_descriptor(directory_fd)
            except BaseException:
                os.close(directory_fd)
                raise
        else:
            with _open_parent(target, guard, create=False) as (parent_fd, name):
                flags = (
                    os.O_RDONLY
                    | _flag("O_DIRECTORY")
                    | _flag("O_CLOEXEC")
                    | _flag("O_NOFOLLOW")
                )
                try:
                    directory_fd = os.open(name, flags, dir_fd=parent_fd)
                except OSError as exc:
                    raise _scoped_open_error(target, exc) from exc
        try:
            entries: list[tuple[str, bool]] = []
            for name in os.listdir(directory_fd):
                metadata = os.stat(
                    name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
                entries.append((name, stat.S_ISDIR(metadata.st_mode)))
            return target, entries
        finally:
            os.close(directory_fd)

    before = _fallback_identity(target)
    assert before is not None
    if not stat.S_ISDIR(before.st_mode):
        raise ScopedIOError(f"not a directory: {target}")
    entries = [
        (entry.name, entry.is_dir(follow_symlinks=False))
        for entry in os.scandir(target)
    ]
    guard.validate_mutation_path(target)
    after = _fallback_identity(target)
    assert after is not None
    if not _same_snapshot(before, after):
        raise ScopedFileChanged(f"directory changed while listing: {target}")
    return target, entries


@contextmanager
def open_scoped_directory(
    path: str | Path,
    guard: SafetyGuard,
) -> Iterator[tuple[Path, int]]:
    """Hold one validated workspace directory open across an external operation."""

    target = guard.validate_path(path)
    if not _supports_anchored_directory_open():
        raise ScopedIOError(
            "race-resistant directory handles are unavailable on this platform"
        )
    flags = (
        os.O_RDONLY | _flag("O_DIRECTORY") | _flag("O_CLOEXEC") | _flag("O_NOFOLLOW")
    )
    directory_fd = -1
    try:
        if target == guard.project_root:
            try:
                directory_fd = os.open(guard.project_root, flags)
            except OSError as exc:
                raise _scoped_open_error(target, exc) from exc
            guard.verify_project_root_descriptor(directory_fd)
        else:
            with _open_parent(target, guard, create=False) as (parent_fd, name):
                try:
                    directory_fd = os.open(name, flags, dir_fd=parent_fd)
                except OSError as exc:
                    raise _scoped_open_error(target, exc) from exc
        metadata = os.fstat(directory_fd)
        if not stat.S_ISDIR(metadata.st_mode):
            raise ScopedIOError(f"not a directory: {target}")
        yield target, directory_fd
    finally:
        if directory_fd >= 0:
            os.close(directory_fd)


def _supports_anchored_directory_open() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and os.open in os.supports_dir_fd
    )


def atomic_write_scoped_text(
    path: str | Path,
    content: str,
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None = None,
) -> Path:
    """Atomically write UTF-8 text while retaining a workspace directory anchor."""

    return atomic_write_scoped_bytes(
        path,
        content.encode("utf-8"),
        guard,
        overwrite=overwrite,
        expected_sha256=expected_sha256,
    )


def atomic_write_scoped_text_chunks(
    path: str | Path,
    chunks: Iterable[str],
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None = None,
    check_destination: _DestinationCheck | None = None,
) -> Path:
    """Atomically write streamed UTF-8 text with the same scoped guarantees."""

    return atomic_write_scoped_chunks(
        path,
        (chunk.encode("utf-8") for chunk in chunks),
        guard,
        overwrite=overwrite,
        expected_sha256=expected_sha256,
        check_destination=check_destination,
    )


def atomic_write_scoped_bytes(
    path: str | Path,
    payload: bytes,
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None = None,
    create_parents: bool = True,
    require_single_link: bool = False,
    expected_mode: int | None = None,
    expected_uid: int | None = None,
    expected_device: int | None = None,
) -> Path:
    """Atomically write bytes while retaining a workspace directory anchor."""

    return atomic_write_scoped_chunks(
        path,
        (payload,),
        guard,
        overwrite=overwrite,
        expected_sha256=expected_sha256,
        create_parents=create_parents,
        require_single_link=require_single_link,
        expected_mode=expected_mode,
        expected_uid=expected_uid,
        expected_device=expected_device,
    )


def atomic_write_scoped_chunks(
    path: str | Path,
    chunks: Iterable[bytes],
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None = None,
    create_parents: bool = True,
    require_single_link: bool = False,
    expected_mode: int | None = None,
    expected_uid: int | None = None,
    expected_device: int | None = None,
    check_destination: _DestinationCheck | None = None,
) -> Path:
    """Write chunks atomically, optionally checking the destination before staging."""

    target = guard.validate_mutation_path(path)
    with workspace_mutation_lock():
        if _supports_anchored_io():
            _anchored_atomic_write_chunks(
                target,
                chunks,
                guard,
                overwrite=overwrite,
                expected_sha256=expected_sha256,
                create_parents=create_parents,
                require_single_link=require_single_link,
                expected_mode=expected_mode,
                expected_uid=expected_uid,
                expected_device=expected_device,
                check_destination=check_destination,
            )
        else:
            _fallback_atomic_write_chunks(
                target,
                chunks,
                guard,
                overwrite=overwrite,
                expected_sha256=expected_sha256,
                create_parents=create_parents,
                require_single_link=require_single_link,
                expected_mode=expected_mode,
                expected_uid=expected_uid,
                expected_device=expected_device,
                check_destination=check_destination,
            )
    return target


def restore_scoped_file(
    path: str | Path,
    payload: bytes,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None = None,
    mode: int | None,
    max_bytes: int | None = None,
) -> Path:
    """Restore a file with an anchored expected-state check and staged mode."""

    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes cannot be negative")
    target = guard.validate_mutation_path(path)
    with workspace_mutation_lock():
        if _supports_anchored_io():
            _anchored_restore(
                target,
                payload,
                guard,
                expected_sha256=expected_sha256,
                expected_mode=expected_mode,
                mode=mode,
                max_bytes=max_bytes,
            )
        else:
            _fallback_restore(
                target,
                payload,
                guard,
                expected_sha256=expected_sha256,
                expected_mode=expected_mode,
                mode=mode,
                max_bytes=max_bytes,
            )
    return target


def remove_scoped_file(
    path: str | Path,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None = None,
    max_bytes: int | None = None,
) -> Path:
    """Remove a file only after an anchored expected-state check."""

    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes cannot be negative")
    target = guard.validate_mutation_path(path)
    with workspace_mutation_lock():
        if _supports_anchored_io():
            _anchored_remove(
                target,
                guard,
                expected_sha256=expected_sha256,
                expected_mode=expected_mode,
                max_bytes=max_bytes,
            )
        else:
            _fallback_remove(
                target,
                guard,
                expected_sha256=expected_sha256,
                expected_mode=expected_mode,
                max_bytes=max_bytes,
            )
    return target


def _mutation_owner() -> tuple[str, int]:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    if task is not None:
        return ("task", id(task))
    return ("thread", threading.get_ident())


@contextmanager
def workspace_mutation_lock() -> Iterator[None]:
    """Serialize participating Ash workspace mutations across tasks/processes."""

    global _MUTATION_DEPTH, _MUTATION_OWNER

    owner = _mutation_owner()
    nested = False
    with _MUTATION_STATE_GUARD:
        if _MUTATION_OWNER == owner:
            _MUTATION_DEPTH += 1
            nested = True
        elif _MUTATION_OWNER is not None:
            raise ScopedIOError(
                "another Ash workspace mutation is already active in this process"
            )
        else:
            _MUTATION_OWNER = owner
            _MUTATION_DEPTH = 1

    if nested:
        try:
            yield
        finally:
            with _MUTATION_STATE_GUARD:
                _MUTATION_DEPTH -= 1
        return

    try:
        lock_root = Path.home() / ".ash" / "locks"
        with AnchoredDirectory.open(
            lock_root,
            create=True,
            private=True,
            pin_path=True,
        ) as directory:
            with directory.lock("workspace-mutations.lock", blocking=False):
                yield
    except AnchoredFilesystemError as exc:
        raise ScopedIOError(
            f"workspace mutation lock is unavailable: {exc}"
        ) from exc
    finally:
        with _MUTATION_STATE_GUARD:
            if _MUTATION_OWNER == owner:
                _MUTATION_OWNER = None
                _MUTATION_DEPTH = 0


def _supports_anchored_io() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.mkdir in os.supports_dir_fd
        and os.rename in os.supports_dir_fd
    )


@contextmanager
def _open_parent(
    target: Path,
    guard: SafetyGuard,
    *,
    create: bool,
) -> Iterator[tuple[int, str]]:
    """Walk to a parent directory from an open project-root descriptor."""

    target = guard.validate_mutation_path(target)
    try:
        relative_parent = target.parent.relative_to(guard.project_root)
    except ValueError as exc:
        raise SafetyViolation(f"path is outside project scope: {target}") from exc
    flags = (
        os.O_RDONLY | _flag("O_DIRECTORY") | _flag("O_CLOEXEC") | _flag("O_NOFOLLOW")
    )
    current_fd = os.open(guard.project_root, flags)
    try:
        guard.verify_project_root_descriptor(current_fd)
        for component in relative_parent.parts:
            try:
                next_fd = os.open(component, flags, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, mode=0o777, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, flags, dir_fd=current_fd)
            except OSError as exc:
                raise _scoped_open_error(target.parent, exc) from exc
            os.close(current_fd)
            current_fd = next_fd
        yield current_fd, target.name
    finally:
        os.close(current_fd)


def _anchored_atomic_write_chunks(
    target: Path,
    chunks: Iterable[bytes],
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None,
    create_parents: bool,
    require_single_link: bool,
    expected_mode: int | None,
    expected_uid: int | None,
    expected_device: int | None,
    check_destination: _DestinationCheck | None,
) -> None:
    if expected_sha256 == "missing" and overwrite:
        raise ValueError("an absent-file precondition requires overwrite=False")
    if expected_sha256 not in {None, "missing"} and expected_mode is not None:
        if type(expected_mode) is not int or expected_mode < 0:
            raise ValueError("expected_mode must be a non-negative integer")
    with _open_parent(target, guard, create=create_parents) as (parent_fd, name):
        parent_metadata = os.fstat(parent_fd)
        _require_effect_identity(
            parent_metadata,
            target.parent,
            expected_uid=expected_uid,
            expected_device=expected_device,
        )
        existing = _stat_entry(parent_fd, name)
        if check_destination is not None:
            check_destination(name, parent_metadata, existing)
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise ScopedIOError(f"destination is not a regular file: {target}")
        if existing is not None:
            _require_effect_identity(
                existing,
                target,
                expected_uid=expected_uid,
                expected_device=expected_device,
                expected_mode=expected_mode,
            )
            if require_single_link:
                _require_single_link(existing, target)
        if expected_sha256 == "missing" and existing is not None:
            raise ScopedFileChanged(f"destination appeared before write: {target}")
        if expected_sha256 is not None and expected_sha256 != "missing":
            actual = _hash_entry(
                parent_fd,
                name,
                target,
                expected_entry=existing,
                require_single_link=require_single_link,
            )
            if actual != expected_sha256.casefold():
                raise ScopedFileChanged(
                    f"file changed before write: expected {expected_sha256}, got {actual}"
                )
        temp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        temp_fd = -1
        cleanup_failed = False
        try:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | _flag("O_CLOEXEC")
                | _flag("O_NOFOLLOW")
            )
            temp_fd = os.open(temp_name, flags, 0o666, dir_fd=parent_fd)
            if existing is not None and hasattr(os, "fchmod"):
                os.fchmod(temp_fd, stat.S_IMODE(existing.st_mode) & 0o777)
            for chunk in chunks:
                if not isinstance(chunk, bytes):
                    raise TypeError("atomic write chunks must be bytes")
                _write_all(temp_fd, chunk)
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = -1
            if expected_sha256 is not None:
                current = _stat_entry(parent_fd, name)
                if not _same_optional_snapshot(existing, current):
                    raise ScopedFileChanged(
                        f"destination changed before replace: {target}"
                    )
                if expected_sha256 == "missing" and current is not None:
                    raise ScopedFileChanged(
                        f"destination appeared before write: {target}"
                    )
                if current is not None:
                    _require_effect_identity(
                        current,
                        target,
                        expected_uid=expected_uid,
                        expected_device=expected_device,
                        expected_mode=expected_mode,
                    )
                    if require_single_link:
                        _require_single_link(current, target)
            if overwrite:
                os.rename(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            else:
                try:
                    os.link(
                        temp_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    raise
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError as exc:
                    # Preserve the original post-publication uncertainty;
                    # repeating a failed cleanup can mask this exception.
                    cleanup_failed = True
                    raise ScopedEffectUncertain(
                        "File update may have changed the workspace; cleanup failed "
                        "after publication. Inspect the file before retrying."
                    ) from exc
                temp_name = ""
            try:
                os.fsync(parent_fd)
            except OSError as exc:
                raise ScopedEffectUncertain(
                    "File update may have changed the workspace; directory sync "
                    "failed after publication. Inspect the file before retrying."
                ) from exc
        finally:
            if temp_fd >= 0:
                os.close(temp_fd)
            if temp_name and not cleanup_failed:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass


def _anchored_restore(
    target: Path,
    payload: bytes,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None,
    mode: int | None,
    max_bytes: int | None,
) -> None:
    with _open_parent(target, guard, create=True) as (parent_fd, name):
        existing = _stat_entry(parent_fd, name)
        _require_expected(
            _entry_digest(
                parent_fd,
                name,
                target,
                max_bytes=max_bytes,
                expected_mode=expected_mode,
            ),
            expected_sha256,
            target,
        )
        temp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        temp_fd = -1
        try:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | _flag("O_CLOEXEC")
                | _flag("O_NOFOLLOW")
            )
            temp_fd = os.open(temp_name, flags, 0o666, dir_fd=parent_fd)
            effective_mode = mode
            if effective_mode is None and existing is not None:
                effective_mode = existing.st_mode
            _set_staged_mode(
                temp_fd,
                target.parent / temp_name,
                effective_mode,
            )
            _write_all(temp_fd, payload)
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = -1
            _require_expected(
                _entry_digest(
                    parent_fd,
                    name,
                    target,
                    max_bytes=max_bytes,
                    expected_mode=expected_mode,
                ),
                expected_sha256,
                target,
            )
            if expected_sha256.casefold() == "missing":
                try:
                    os.link(
                        temp_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise ScopedFileChanged(
                        f"file appeared before checkpoint restore: {target}"
                    ) from exc
                os.unlink(temp_name, dir_fd=parent_fd)
                temp_name = ""
            else:
                os.rename(
                    temp_name,
                    name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
            os.fsync(parent_fd)
        finally:
            if temp_fd >= 0:
                os.close(temp_fd)
            if temp_name:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass


def _anchored_remove(
    target: Path,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None,
    max_bytes: int | None,
) -> None:
    try:
        with _open_parent(target, guard, create=False) as (parent_fd, name):
            _require_expected(
                _entry_digest(
                    parent_fd,
                    name,
                    target,
                    max_bytes=max_bytes,
                    expected_mode=expected_mode,
                ),
                expected_sha256,
                target,
            )
            if expected_sha256.casefold() == "missing":
                return
            os.unlink(name, dir_fd=parent_fd)
            os.fsync(parent_fd)
    except FileNotFoundError:
        if expected_sha256.casefold() != "missing":
            raise ScopedFileChanged(f"file disappeared before removal: {target}")


def _entry_digest(
    parent_fd: int,
    name: str,
    target: Path,
    *,
    max_bytes: int | None,
    expected_mode: int | None,
) -> str:
    existing = _stat_entry(parent_fd, name)
    if existing is None:
        if expected_mode is not None:
            raise ScopedFileChanged(f"file permissions changed before checkpoint restore: {target}")
        return "missing"
    _require_expected_mode(existing.st_mode, expected_mode, target)
    digest = _hash_entry(parent_fd, name, target, max_bytes=max_bytes)
    current = _stat_entry(parent_fd, name)
    if not _same_optional_snapshot(existing, current):
        raise ScopedFileChanged(f"file changed before checkpoint restore: {target}")
    return digest


def _require_expected_mode(
    actual_mode: int | None,
    expected_mode: int | None,
    target: Path,
) -> None:
    if expected_mode is None:
        return
    if actual_mode is None or stat.S_IMODE(actual_mode) != stat.S_IMODE(expected_mode):
        actual = "missing" if actual_mode is None else oct(stat.S_IMODE(actual_mode))
        raise ScopedFileChanged(
            "file permissions changed before checkpoint restore: "
            f"expected {oct(stat.S_IMODE(expected_mode))}, got {actual}: {target}"
        )


def _require_expected(actual: str, expected: str, target: Path) -> None:
    if actual != expected.casefold():
        raise ScopedFileChanged(
            f"file changed before checkpoint restore: expected {expected}, got {actual}: "
            f"{target}"
        )


def _fallback_read(
    target: Path,
    guard: SafetyGuard,
    *,
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> bytes:
    before = _fallback_identity(target)
    assert before is not None
    if require_single_link:
        _require_single_link(before, target)
    with target.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if require_single_link:
            _require_single_link(opened, target)
        if not stat.S_ISREG(opened.st_mode) or not _same_file(before, opened):
            raise ScopedFileChanged(f"file changed while opening: {target}")
        data = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise ScopedIOError(f"file exceeds {max_bytes} bytes: {target}")
    guard.validate_mutation_path(target)
    after = _fallback_identity(target)
    assert after is not None
    if require_single_link:
        _require_single_link(after, target)
    if not _same_snapshot(opened, after):
        raise ScopedFileChanged(f"file changed while reading: {target}")
    return data


def _missing_snapshot() -> ScopedFileSnapshot:
    return ScopedFileSnapshot(exists=False, content=b"", mode=None, sha256="missing")


def _fallback_snapshot(
    target: Path,
    guard: SafetyGuard,
    *,
    max_bytes: int | None,
    require_single_link: bool = False,
) -> ScopedFileSnapshot:
    existing = _fallback_identity(target, missing_ok=True)
    if existing is None:
        return _missing_snapshot()
    if not stat.S_ISREG(existing.st_mode):
        raise ScopedIOError(f"not a regular file: {target}")
    if require_single_link:
        _require_single_link(existing, target)
    content = _fallback_read(
        target,
        guard,
        max_bytes=max_bytes,
        require_single_link=require_single_link,
    )
    finished = _fallback_identity(target)
    assert finished is not None
    if require_single_link:
        _require_single_link(finished, target)
    if not _same_snapshot(existing, finished):
        raise ScopedFileChanged(f"file changed while reading: {target}")
    return ScopedFileSnapshot(
        exists=True,
        content=content,
        mode=finished.st_mode,
        sha256=hashlib.sha256(content).hexdigest(),
    )


def _fallback_atomic_write_chunks(
    target: Path,
    chunks: Iterable[bytes],
    guard: SafetyGuard,
    *,
    overwrite: bool,
    expected_sha256: str | None,
    create_parents: bool,
    require_single_link: bool,
    expected_mode: int | None,
    expected_uid: int | None,
    expected_device: int | None,
    check_destination: _DestinationCheck | None,
) -> None:
    guard.validate_mutation_path(target)
    if expected_sha256 == "missing" and overwrite:
        raise ValueError("an absent-file precondition requires overwrite=False")
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    existing = _fallback_identity(target, missing_ok=True)
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise ScopedIOError(f"destination is not a regular file: {target}")
    parent_metadata = target.parent.stat(follow_symlinks=False)
    _require_effect_identity(
        parent_metadata,
        target.parent,
        expected_uid=expected_uid,
        expected_device=expected_device,
    )
    if check_destination is not None:
        check_destination(target.name, parent_metadata, existing)
    if existing is not None:
        _require_effect_identity(
            existing,
            target,
            expected_uid=expected_uid,
            expected_device=expected_device,
            expected_mode=expected_mode,
        )
        if require_single_link:
            _require_single_link(existing, target)
    if expected_sha256 == "missing" and existing is not None:
        raise ScopedFileChanged(f"destination appeared before write: {target}")
    if expected_sha256 is not None and expected_sha256 != "missing":
        if existing is None:
            raise ScopedFileChanged(f"file disappeared before write: {target}")
        actual = hashlib.sha256(
            _fallback_read(
                target,
                guard,
                require_single_link=require_single_link,
            )
        ).hexdigest()
        if actual != expected_sha256.casefold():
            raise ScopedFileChanged(
                f"file changed before write: expected {expected_sha256}, got {actual}"
            )
    temp = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    cleanup_failed = False
    try:
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _flag("O_BINARY"),
            0o666,
        )
        try:
            if existing is not None and hasattr(os, "fchmod"):
                os.fchmod(fd, stat.S_IMODE(existing.st_mode) & 0o777)
            for chunk in chunks:
                if not isinstance(chunk, bytes):
                    raise TypeError("atomic write chunks must be bytes")
                _write_all(fd, chunk)
            os.fsync(fd)
        finally:
            os.close(fd)
        guard.validate_mutation_path(target)
        current = _fallback_identity(target, missing_ok=True)
        if not _same_optional_snapshot(existing, current):
            raise ScopedFileChanged(f"destination changed before replace: {target}")
        parent_metadata = target.parent.stat(follow_symlinks=False)
        _require_effect_identity(
            parent_metadata,
            target.parent,
            expected_uid=expected_uid,
            expected_device=expected_device,
        )
        if expected_sha256 == "missing" and current is not None:
            raise ScopedFileChanged(f"destination appeared before write: {target}")
        if current is not None:
            _require_effect_identity(
                current,
                target,
                expected_uid=expected_uid,
                expected_device=expected_device,
                expected_mode=expected_mode,
            )
            if require_single_link:
                _require_single_link(current, target)
        if overwrite:
            os.replace(temp, target)
        else:
            os.link(temp, target, follow_symlinks=False)
            try:
                temp.unlink()
            except OSError as exc:
                # A second failed cleanup in finally must not mask the
                # published-effect uncertainty. Leave the staged file for
                # inspection rather than concealing the first failure.
                cleanup_failed = True
                raise ScopedEffectUncertain(
                    "File update may have changed the workspace; cleanup failed "
                    "after publication. Inspect the file before retrying."
                ) from exc
    finally:
        if not cleanup_failed:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass


def _fallback_restore(
    target: Path,
    payload: bytes,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None,
    mode: int | None,
    max_bytes: int | None,
) -> None:
    guard.validate_mutation_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = _fallback_identity(target, missing_ok=True)
    _require_expected(
        _fallback_entry_digest(
            target,
            guard,
            max_bytes=max_bytes,
            expected_mode=expected_mode,
        ),
        expected_sha256,
        target,
    )
    temp = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _flag("O_BINARY"),
            0o600,
        )
        try:
            effective_mode = mode
            if effective_mode is None and existing is not None:
                effective_mode = existing.st_mode
            _set_staged_mode(fd, temp, effective_mode)
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        guard.validate_mutation_path(target)
        _require_expected(
            _fallback_entry_digest(
                target,
                guard,
                max_bytes=max_bytes,
                expected_mode=expected_mode,
            ),
            expected_sha256,
            target,
        )
        if expected_sha256.casefold() == "missing":
            try:
                os.link(temp, target, follow_symlinks=False)
            except FileExistsError as exc:
                raise ScopedFileChanged(
                    f"file appeared before checkpoint restore: {target}"
                ) from exc
            temp.unlink()
        else:
            os.replace(temp, target)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _fallback_remove(
    target: Path,
    guard: SafetyGuard,
    *,
    expected_sha256: str,
    expected_mode: int | None,
    max_bytes: int | None,
) -> None:
    guard.validate_mutation_path(target)
    _require_expected(
        _fallback_entry_digest(
            target,
            guard,
            max_bytes=max_bytes,
            expected_mode=expected_mode,
        ),
        expected_sha256,
        target,
    )
    if expected_sha256.casefold() == "missing":
        return
    if _fallback_identity(target, missing_ok=True) is not None:
        target.unlink()
    guard.validate_mutation_path(target)


def _fallback_entry_digest(
    target: Path,
    guard: SafetyGuard,
    *,
    max_bytes: int | None,
    expected_mode: int | None,
) -> str:
    existing = _fallback_identity(target, missing_ok=True)
    if existing is None:
        if expected_mode is not None:
            raise ScopedFileChanged(f"file permissions changed before checkpoint restore: {target}")
        return "missing"
    if not stat.S_ISREG(existing.st_mode):
        raise ScopedIOError(f"destination is not a regular file: {target}")
    _require_expected_mode(existing.st_mode, expected_mode, target)
    digest = hashlib.sha256(_fallback_read(target, guard, max_bytes=max_bytes)).hexdigest()
    current = _fallback_identity(target, missing_ok=True)
    if not _same_optional_snapshot(existing, current):
        raise ScopedFileChanged(f"file changed before checkpoint restore: {target}")
    return digest


def _stat_entry(parent_fd: int, name: str) -> os.stat_result | None:
    try:
        result = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(result.st_mode):
        raise ScopedIOError(f"destination is a symlink: {name}")
    return result


def _hash_entry(
    parent_fd: int,
    name: str,
    target: Path,
    *,
    max_bytes: int | None = None,
    expected_entry: os.stat_result | None = None,
    require_single_link: bool = False,
) -> str:
    flags = os.O_RDONLY | _flag("O_CLOEXEC") | _flag("O_NOFOLLOW")
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        raise _scoped_open_error(target, exc) from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ScopedIOError(f"not a regular file: {target}")
        if expected_entry is not None and not _same_snapshot(expected_entry, metadata):
            raise ScopedFileChanged(f"destination changed while opening: {target}")
        if require_single_link:
            _require_single_link(metadata, target)
        digest = hashlib.sha256(_read_all(fd, max_bytes=max_bytes)).hexdigest()
        finished = os.fstat(fd)
        if not _same_snapshot(metadata, finished):
            raise ScopedFileChanged(f"destination changed while hashing: {target}")
        if require_single_link:
            _require_single_link(finished, target)
        return digest
    finally:
        os.close(fd)


def _read_all(fd: int, *, max_bytes: int | None = None) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := os.read(
        fd,
        min(1024 * 1024, max_bytes + 1 - total)
        if max_bytes is not None
        else 1024 * 1024,
    ):
        chunks.append(chunk)
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise ScopedIOError(f"file exceeds {max_bytes} bytes")
    return b"".join(chunks)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise ScopedIOError("short write")
        view = view[written:]


def _set_staged_mode(fd: int, path: Path, mode: int | None) -> None:
    if mode is None:
        return
    normalized = stat.S_IMODE(mode)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, normalized)
    else:
        os.chmod(path, normalized)


def _fallback_identity(
    path: Path, *, missing_ok: bool = False
) -> os.stat_result | None:
    try:
        result = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    if stat.S_ISLNK(result.st_mode):
        raise ScopedIOError(f"path is a symlink: {path}")
    return result


def _same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _same_snapshot(left: os.stat_result, right: os.stat_result) -> bool:
    return _same_file(left, right) and (
        left.st_size,
        left.st_mtime_ns,
        stat.S_IMODE(left.st_mode),
    ) == (
        right.st_size,
        right.st_mtime_ns,
        stat.S_IMODE(right.st_mode),
    )


def _same_optional_snapshot(
    left: os.stat_result | None,
    right: os.stat_result | None,
) -> bool:
    if left is None or right is None:
        return left is right
    return _same_snapshot(left, right)


def _require_single_link(metadata: os.stat_result, target: Path) -> None:
    links = getattr(metadata, "st_nlink", None)
    if type(links) is not int or links != 1:
        raise ScopedIOError(f"file must have exactly one hard link: {target}")


def _require_effect_identity(
    metadata: os.stat_result,
    target: Path,
    *,
    expected_uid: int | None,
    expected_device: int | None,
    expected_mode: int | None = None,
) -> None:
    if expected_uid is not None and getattr(metadata, "st_uid", None) != expected_uid:
        raise ScopedIOError(f"file is not owned by the authorized local owner: {target}")
    if expected_device is not None and metadata.st_dev != expected_device:
        raise ScopedIOError(f"file is outside the workspace filesystem: {target}")
    if expected_mode is not None and stat.S_IMODE(metadata.st_mode) != expected_mode:
        raise ScopedFileChanged(f"file permissions changed before write: {target}")


def _flag(name: str) -> int:
    return int(getattr(os, name, 0))


def _scoped_open_error(path: Path, error: OSError) -> ScopedIOError:
    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
        return ScopedIOError(f"path contains a symlink or non-directory: {path}")
    return ScopedIOError(f"cannot safely open {path}: {error}")
