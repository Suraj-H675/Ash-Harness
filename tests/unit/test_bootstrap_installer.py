from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = ROOT / "install.sh"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_bootstrap_installer_is_posix_shell_and_release_backed() -> None:
    syntax = subprocess.run(
        ["sh", "-n", str(BOOTSTRAP)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert syntax.returncode == 0, syntax.stderr
    source = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'REPOSITORY = "Suraj-H675/Ash-Harness"' in source
    assert 'RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"' in source
    assert 'asset.get("name") == "install-ash.py"' in source
    assert 'payload.get("immutable") is not True' in source
    assert "installer SHA-256 did not match release metadata" in source
    assert "eval " not in source


def test_bootstrap_installer_bootstraps_uv_when_runtime_manager_is_missing(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    home = tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    log = tmp_path / "python-args"

    _write_executable(bin_dir / "uname", "#!/bin/sh\necho Linux\n")
    _write_executable(bin_dir / "dirname", "#!/bin/sh\n/usr/bin/dirname \"$@\"\n")
    for name in ("sh", "mkdir", "chmod", "mktemp", "rm"):
        resolved = shutil.which(name)
        assert resolved is not None
        (bin_dir / name).symlink_to(Path(resolved))
    _write_executable(
        bin_dir / "python3",
        f"#!/bin/sh\n"
        "if [ \"${1:-}\" = \"-c\" ]; then exit 0; fi\n"
        f"printf '%s\\n' \"$@\" > {log}\n",
    )
    _write_executable(
        bin_dir / "curl",
        "#!/bin/sh\n"
        "printf '%s\\n' "
        "'mkdir -p \"$HOME/.local/bin\"' "
        "'printf \"%s\\\\n\" \"#!/bin/sh\" \"exit 0\" > \"$HOME/.local/bin/uv\"' "
        "'chmod +x \"$HOME/.local/bin/uv\"'\n",
    )

    completed = subprocess.run(
        ["/bin/sh", str(BOOTSTRAP), "--extra", "browser"],
        check=False,
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": str(bin_dir)},
    )

    assert completed.returncode == 0, completed.stderr
    assert "Preparing Ash's runtime..." in completed.stdout
    assert (home / ".local" / "bin" / "uv").is_file()
    assert log.read_text(encoding="utf-8").splitlines() == [
        "-I",
        "-",
        "--extra",
        "browser",
    ]


def _uv_transfer_fixture(tmp_path: Path, *tools: str) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    home = tmp_path / "home"
    download_dir = tmp_path / "temp files"
    for directory in (bin_dir, home, download_dir):
        directory.mkdir()
    for name in ("uname", "mktemp", "rm", *tools):
        resolved = shutil.which(name)
        assert resolved is not None
        (bin_dir / name).symlink_to(Path(resolved))
    return bin_dir, home, download_dir


@pytest.mark.parametrize(
    ("download_code", "expected_code", "installer_ran"),
    [(18, 18, False), (0, 31, True)],
    ids=["interrupted-download", "installer-failed"],
)
def test_bootstrap_uv_failure_cleanup(
    tmp_path: Path, download_code: int, expected_code: int, installer_ran: bool
) -> None:
    bin_dir, home, download_dir = _uv_transfer_fixture(tmp_path)
    # A transfer can return some bytes and then fail. The shell must never
    # receive those bytes, even when they happen to form valid shell input.
    _write_executable(
        bin_dir / "curl",
        f"#!/bin/sh\nprintf '%s\\n' '# installer stub'\nexit {download_code}\n",
    )
    _write_executable(bin_dir / "sh", '#!/bin/sh\n: > "$HOME/installer-ran"\nexit 31\n')

    completed = subprocess.run(
        ["/bin/sh", str(BOOTSTRAP)],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": str(bin_dir), "TMPDIR": str(download_dir)},
    )

    assert (home / "installer-ran").exists() is installer_ran
    assert completed.returncode == expected_code
    assert ("could not download the uv installer" in completed.stderr) is (not installer_ran)
    assert list(download_dir.iterdir()) == []


def test_cancelling_bootstrap_owner_during_uv_download_never_runs_installer(
    tmp_path: Path,
) -> None:
    bin_dir, home, download_dir = _uv_transfer_fixture(tmp_path, "sleep")
    _write_executable(
        bin_dir / "curl",
        "#!/bin/sh\n"
        """trap ': > "$HOME/stopped"; exit 143' TERM\n"""
        ': > "$HOME/ready"\n'
        'while [ ! -f "$HOME/finish" ]; do sleep 0.05; done\n'
        "printf '%s\\n' '# harmless fixture'\n",
    )
    _write_executable(bin_dir / "sh", '#!/bin/sh\n: > "$HOME/installer-ran"\n')

    proc = subprocess.Popen(
        ["/bin/sh", str(BOOTSTRAP)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"HOME": str(home), "TMPDIR": str(download_dir), "PATH": str(bin_dir)},
    )
    try:
        deadline = time.monotonic() + 5
        while not (home / "ready").exists():
            assert proc.poll() is None and time.monotonic() < deadline, "download did not start"
            time.sleep(0.01)
        # Only the top-level process receives TERM, not curl or its process group.
        proc.terminate()
        assert proc.wait(timeout=5) != 0
    finally:
        # Let any orphaned baseline transfer finish and close the inherited pipes.
        (home / "finish").touch()
        proc.communicate(timeout=5)

    assert not (home / "installer-ran").exists()
    assert (home / "stopped").is_file(), "the interrupted download must not be orphaned"
    assert list(download_dir.iterdir()) == []


def test_bootstrap_uses_managed_python_when_system_python_is_missing(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    home = tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    log = tmp_path / "uv-args"
    _write_executable(bin_dir / "uname", "#!/bin/sh\necho Linux\n")
    _write_executable(
        bin_dir / "uv",
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {log}\n",
    )
    # The fixture already has uv, so its installer should never be requested.
    _write_executable(
        bin_dir / "curl",
        '#!/bin/sh\n: > "$HOME/requested-uv-installer"\nprintf "exit 23\\n"\n',
    )
    for name in ("sh", "dirname"):
        resolved = shutil.which(name)
        assert resolved is not None
        (bin_dir / name).symlink_to(Path(resolved))

    completed = subprocess.run(
        ["/bin/sh", str(BOOTSTRAP)],
        check=False,
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": str(bin_dir)},
    )

    assert not (home / "requested-uv-installer").exists()
    assert completed.returncode == 0, completed.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "run", "--python", "3.14", "--no-project", "python", "-I", "-",
    ]


def test_release_workflow_publishes_bootstrap_as_attested_asset() -> None:
    source = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "cp install.sh dist/install.sh" in source
    assert source.count("dist/install.sh") >= 3


def test_release_checksums_verify_after_flat_asset_download(tmp_path: Path) -> None:
    source = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    generation = next(
        line.strip()
        for line in source.splitlines()
        if "sha256sum" in line and "> " in line and "SHA256SUMS" in line
    )
    assert "(cd dist && " in generation
    assert "(cd dist && sha256sum --check SHA256SUMS)" in source

    dist = tmp_path / "dist"
    download = tmp_path / "download"
    dist.mkdir()
    download.mkdir()
    for name in ("ash_ai-test.whl", "ash_ai-test.tar.gz", "install-ash.py", "install.sh"):
        (dist / name).write_bytes(name.encode())

    generated = subprocess.run(
        ["bash", "-eu", "-c", generation],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert generated.returncode == 0, generated.stderr
    for asset in dist.iterdir():
        shutil.copy2(asset, download / asset.name)

    verified = subprocess.run(
        ["sha256sum", "--check", "SHA256SUMS"],
        cwd=download,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr


def test_bootstrap_file_is_executable() -> None:
    assert os.access(BOOTSTRAP, os.X_OK)
