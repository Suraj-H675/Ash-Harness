"""Shared wheel identity and byte verifier for stock installed E2E cases."""

from __future__ import annotations

import hashlib
import json
import subprocess
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest


def _assert_wheel_is_installed(
    python_executable: str,
    wheel_path: Path,
) -> tuple[str, str]:
    identity_code = (
        "import ash, importlib.metadata, json, pathlib, sys; "
        "print(json.dumps({'path': str(pathlib.Path(ash.__file__).resolve()), "
        "'prefix': str(pathlib.Path(sys.prefix).resolve()), "
        "'version': importlib.metadata.version('ash-ai')}))"
    )
    result = subprocess.run(
        [python_executable, "-I", "-c", identity_code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    identity = json.loads(result.stdout)
    package_file = Path(identity["path"])
    prefix = Path(identity["prefix"])
    assert package_file.is_relative_to(prefix), (package_file, prefix)
    assert "site-packages" in package_file.parts, package_file

    package_root = package_file.parent
    with zipfile.ZipFile(wheel_path) as wheel:
        members = [
            name
            for name in wheel.namelist()
            if name.startswith("ash/") and not name.endswith("/")
        ]
        assert members
        for name in members:
            installed = package_root / Path(name).relative_to("ash")
            assert installed.read_bytes() == wheel.read(name), name

    return str(identity["version"]), hashlib.sha256(wheel_path.read_bytes()).hexdigest()


@pytest.fixture
def assert_wheel_is_installed() -> Callable[[str, Path], tuple[str, str]]:
    return _assert_wheel_is_installed
