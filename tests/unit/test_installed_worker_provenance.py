"""Archive-to-installed source provenance controls, no actual wheel build."""

import base64
import hashlib
import zipfile

import pytest


def test_installed_worker_manifest_requires_archive_digest_and_both_record_entries(tmp_path):
    from ash.core.installed_worker_provenance import verify_installed_worker_manifest

    relative = "ash/core/worker.py"
    content = b"synthetic fixed worker\n"
    digest = hashlib.sha256(content).digest()
    record_hash = "sha256=" + base64.urlsafe_b64encode(digest).decode().rstrip("=")
    record_name = "ash_ai-0.0.0.dist-info/RECORD"
    record = f"{relative},{record_hash},{len(content)}\n{record_name},,\n".encode()
    wheel = tmp_path / "ash_ai-0.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(relative, content)
        archive.writestr(record_name, record)
    expected = hashlib.sha256(wheel.read_bytes()).hexdigest()
    installed = tmp_path / "site"
    (installed / relative).parent.mkdir(parents=True)
    (installed / relative).write_bytes(content)
    (installed / record_name).parent.mkdir()
    (installed / record_name).write_bytes(record)
    def verify():
        return verify_installed_worker_manifest(wheel, expected, installed, (relative,))
    assert verify() == {relative: digest.hex()}
    with pytest.raises(ValueError, match="archive digest"):
        verify_installed_worker_manifest(wheel, "0" * 64, installed, (relative,))
    (installed / relative).write_bytes(b"changed")
    with pytest.raises(ValueError, match="Installed worker source"):
        verify()
    (installed / relative).write_bytes(content)
    (installed / record_name).write_bytes(b"synthetic missing entry\n")
    with pytest.raises(ValueError, match="RECORD"):
        verify()
