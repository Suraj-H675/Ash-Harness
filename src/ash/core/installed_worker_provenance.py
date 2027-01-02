"""Exact archive-to-install source identity for isolated worker qualification."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import site
import stat
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_MAX_WHEEL_BYTES = 32 * 1024 * 1024
_MAX_RECORD_BYTES = 2 * 1024 * 1024
_MAX_SOURCE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class InstalledWheelQualification:
    archive: Path
    sha256: str


def _bounded_bytes(path: Path, maximum: int) -> bytes:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Installed worker source path is redirected or not a file")
    with path.open("rb") as file:
        contents = file.read(maximum + 1)
    if len(contents) > maximum:
        raise ValueError("Installed worker file exceeds qualification byte limit")
    return contents


def _record(contents: bytes) -> dict[str, tuple[str, str]]:
    result = {}
    try:
        for row in csv.reader(io.StringIO(contents.decode("utf-8")), strict=True):
            if len(row) != 3 or row[0] in result:
                raise ValueError("Invalid installed worker RECORD row")
            result[row[0]] = (row[1], row[2])
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("Invalid installed worker RECORD") from exc
    return result


def verify_installed_worker_manifest(
    archive_path: Path, expected_sha256: str, installed_root: Path, sources: tuple[str, ...],
) -> dict[str, str]:
    """Verify exact trusted wheel bytes, RECORD closure, and installed source.

    The caller controls the disposable install and archive; this does not
    protect hostile concurrent modifications to a user's Python installation.
    """
    archive_bytes = _bounded_bytes(archive_path, _MAX_WHEEL_BYTES)
    if hashlib.sha256(archive_bytes).hexdigest() != expected_sha256:
        raise ValueError("Installed worker archive digest mismatch")
    if installed_root.resolve(strict=True) != installed_root or not installed_root.is_dir():
        raise ValueError("Installed worker root is redirected")
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        names = archive.namelist()
        if len(names) > 4096 or len(set(names)) != len(names):
            raise ValueError("Invalid installed worker archive inventory")
        records = [name for name in names if name.startswith("ash_ai-") and name.endswith(".dist-info/RECORD") and name.count("/") == 1]
        if len(records) != 1 or archive.getinfo(records[0]).file_size > _MAX_RECORD_BYTES:
            raise ValueError("Invalid installed worker archive RECORD")
        archive_record = _record(archive.read(records[0]))
        installed_record = _record(_bounded_bytes(installed_root / records[0], _MAX_RECORD_BYTES))
        manifest = {}
        for relative in sources:
            path = PurePosixPath(relative)
            if (str(path) != relative or not relative.startswith("ash/") or ".." in path.parts
                    or not relative.endswith(".py") or relative not in names or relative in manifest
                    or archive.getinfo(relative).file_size > _MAX_SOURCE_BYTES):
                raise ValueError("Invalid installed worker source inventory")
            expected = archive.read(relative)
            digest = hashlib.sha256(expected).digest()
            record_entry = ("sha256=" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="), str(len(expected)))
            if archive_record.get(relative) != record_entry or installed_record.get(relative) != record_entry:
                raise ValueError("Installed worker RECORD entry mismatch")
            if hashlib.sha256(_bounded_bytes(installed_root / relative, _MAX_SOURCE_BYTES)).digest() != digest:
                raise ValueError("Installed worker source digest mismatch")
            manifest[relative] = digest.hex()
        return manifest


def verify_local_install_manifest(installed_root: Path, sources: tuple[str, ...]) -> dict[str, str]:
    """Verify fixed sources against RECORD under a trusted local-install assumption.

    RECORD is self-attestation, not a wheel signature or protection against a
    malicious same-principal installation. Unlike archive qualification, this
    assumes the running installed application is already trusted.
    """
    if installed_root.resolve(strict=True) != installed_root or not installed_root.is_dir():
        raise ValueError("Local installed worker root is redirected")
    records = []
    for entry in installed_root.iterdir():
        if entry.name.startswith("ash_ai-") and entry.name.endswith(".dist-info"):
            records.append(entry / "RECORD")
            if len(records) > 1:
                break
    if len(records) != 1:
        raise ValueError("Local installed worker requires one RECORD")
    record = _record(_bounded_bytes(records[0], _MAX_RECORD_BYTES))
    manifest = {}
    for relative in sources:
        path = PurePosixPath(relative)
        if (str(path) != relative or not relative.startswith("ash/") or ".." in path.parts
                or not relative.endswith(".py") or relative in manifest):
            raise ValueError("Invalid local installed worker source inventory")
        data = _bounded_bytes(installed_root / relative, _MAX_SOURCE_BYTES)
        digest = hashlib.sha256(data).digest()
        record_entry = ("sha256=" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="), str(len(data)))
        if record.get(relative) != record_entry:
            raise ValueError("Local installed worker RECORD entry mismatch")
        manifest[relative] = digest.hex()
    return manifest


def verify_supported_installed_entrypoint(installed_root: Path, venv: Path, base: Path) -> None:
    """Require the supported installed venv layout, not a launcher authentication claim."""
    launcher = venv / "Scripts/ash.exe"
    # The installed uv console wrapper strips the .exe suffix from argv[0].
    # Match only its exact lexical forms; the extensionless name need not exist.
    # The executable itself must remain the exact ordinary zip import entry.
    if (installed_root != venv / "Lib/site-packages" or site.ENABLE_USER_SITE is not False
            or not sys.argv or sys.argv[0] not in {str(launcher), str(launcher.with_suffix(""))}
            or not sys.path or sys.path[0] != str(launcher)
            or launcher.resolve(strict=True) != launcher):
        raise ValueError("Windows session history requires a supported installed Ash entrypoint")
    info = launcher.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Windows session history launcher must be an ordinary file")
    base_root = base.parent
    allowed = {base_root, base_root / "python312.zip", base_root / "DLLs", base_root / "Lib",
               venv, venv / "Scripts", venv / "Scripts/ash.exe", installed_root}
    if any(not item or Path(item).resolve() not in allowed for item in sys.path):
        raise ValueError("Windows session history refuses additional Python import paths")
    if any(getattr(finder, "__module__", type(finder).__module__) not in {
        "_virtualenv", "_frozen_importlib", "_frozen_importlib_external",
    } for finder in sys.meta_path):
        raise ValueError("Windows session history refuses additional Python import finders")
