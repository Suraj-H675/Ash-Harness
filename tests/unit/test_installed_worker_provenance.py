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


def test_trusted_local_install_manifest_requires_fixed_record_and_exact_source(tmp_path):
    from ash.core.installed_worker_provenance import verify_local_install_manifest

    relative = "ash/core/worker.py"
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    payload = b"synthetic installed worker\n"
    source.write_bytes(payload)
    digest = hashlib.sha256(payload).digest()
    record_hash = "sha256=" + base64.urlsafe_b64encode(digest).decode().rstrip("=")
    record = tmp_path / "ash_ai-0.0.0.dist-info/RECORD"
    record.parent.mkdir()
    record.write_text(f"{relative},{record_hash},{len(payload)}\n", encoding="utf-8")
    assert verify_local_install_manifest(tmp_path, (relative,)) == {relative: digest.hex()}
    source.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="RECORD"):
        verify_local_install_manifest(tmp_path, (relative,))
    source.write_bytes(payload)
    record.write_text(f"{relative},,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="RECORD"):
        verify_local_install_manifest(tmp_path, (relative,))


@pytest.mark.parametrize("shape,accepted", [
    ("uv-stem", True),
    ("exe", True),
    ("missing-path0", False),
    ("wrong-path0", False),
    ("alias-path0", False),
    ("arbitrary-stem", False),
    ("alias-argv0", False),
    ("extra-path", False),
    ("extra-finder", False),
])
def test_supported_installed_entrypoint_requires_exact_zip_launcher(tmp_path, monkeypatch, shape, accepted):
    import site
    import sys

    from ash.core.installed_worker_provenance import verify_supported_installed_entrypoint

    venv = tmp_path / "venv"
    installed = venv / "Lib/site-packages"
    installed.mkdir(parents=True)
    launcher = venv / "Scripts/ash.exe"
    launcher.parent.mkdir()
    launcher.write_bytes(b"synthetic launcher")
    base = tmp_path / "base/python.exe"
    argv0 = str(launcher.with_suffix("")) if shape == "uv-stem" else str(launcher)
    paths = [str(launcher), str(installed)]
    finders = []
    if shape == "missing-path0":
        paths = []
    elif shape == "wrong-path0":
        paths[0] = str(installed)
    elif shape == "alias-path0":
        paths[0] = str(launcher.parent / ".." / "Scripts" / launcher.name)
    elif shape == "arbitrary-stem":
        argv0 = str(launcher.with_name("other"))
    elif shape == "alias-argv0":
        argv0 = str(launcher.parent / ".." / "Scripts" / launcher.name)
    elif shape == "extra-path":
        paths.append(str(tmp_path))
    elif shape == "extra-finder":
        finders.append(object())
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setattr(sys, "argv", [argv0])
    monkeypatch.setattr(sys, "path", paths)
    monkeypatch.setattr(sys, "meta_path", finders)
    if accepted:
        verify_supported_installed_entrypoint(installed, venv, base)
    else:
        with pytest.raises((ValueError, OSError)):
            verify_supported_installed_entrypoint(installed, venv, base)
