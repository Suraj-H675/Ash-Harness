"""Native Windows scoped-file read contracts (no runtime admission)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.safety.scoped_io import ScopedFileChanged, ScopedIOError, read_scoped_bytes

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows NTFS handles")


def test_read_scoped_bytes_uses_pinned_native_path(tmp_path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    file = nested / "hello.txt"
    file.write_bytes(b"hello")
    guard = SafetyGuard(root)
    monkeypatch.setattr(
        "ash.safety.scoped_io._fallback_read",
        lambda *a, **kw: pytest.fail("native read must not use pathname fallback"),
    )
    assert read_scoped_bytes("nested/hello.txt", guard, max_bytes=5) == (file, b"hello")
    with pytest.raises(ScopedIOError, match="exceeds 4 bytes"):
        read_scoped_bytes(file, guard, max_bytes=4)
    with pytest.raises(FileNotFoundError):
        read_scoped_bytes("missing.txt", guard, max_bytes=5)


def test_native_read_refuses_hardlink_to_outside(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside sentinel")
    alias = root / "alias.txt"
    os.link(outside, alias)
    with pytest.raises(OSError):
        read_scoped_bytes(alias, SafetyGuard(root), max_bytes=100)
    assert outside.read_bytes() == b"outside sentinel"


def test_native_read_refuses_root_replacement_after_validation(tmp_path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_bytes(b"original")
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "note.txt").write_bytes(b"foreign")
    guard = SafetyGuard(root)
    original = guard.validate_mutation_path

    def validate_then_swap(path: str | Path) -> Path:
        target = original(path)
        root.rename(tmp_path / "displaced")
        replacement.rename(root)
        return target

    monkeypatch.setattr(guard, "validate_mutation_path", validate_then_swap)
    with pytest.raises((SafetyViolation, OSError)):
        read_scoped_bytes("note.txt", guard, max_bytes=100)
    assert (root / "note.txt").read_bytes() == b"foreign"
    assert (tmp_path / "displaced" / "note.txt").read_bytes() == b"original"


def test_native_read_rejects_junction_inserted_after_validation(tmp_path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "note.txt").write_bytes(b"original")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.txt").write_bytes(b"foreign sentinel")
    guard = SafetyGuard(root)
    original = guard.validate_mutation_path
    displaced = root / "displaced"

    def validate_then_swap(path: str | Path) -> Path:
        target = original(path)
        nested.rename(displaced)
        cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
        created = subprocess.run(
            [str(cmd), "/d", "/c", "mklink", "/J", str(nested), str(outside)],
            capture_output=True, timeout=10, check=False,
        )
        assert created.returncode == 0 and nested.is_junction()
        return target

    monkeypatch.setattr(guard, "validate_mutation_path", validate_then_swap)
    monkeypatch.setattr(
        "ash.safety.windows_workspace_read._WorkspaceReadApi.read_bounded",
        lambda *a, **kw: pytest.fail("reparse path must not reach data reading"),
    )
    try:
        with pytest.raises(OSError):
            read_scoped_bytes("nested/note.txt", guard, max_bytes=100)
        assert (outside / "note.txt").read_bytes() == b"foreign sentinel"
        assert (displaced / "note.txt").read_bytes() == b"original"
    finally:
        if nested.is_junction():
            nested.rmdir()
    # A rejected open must release native owners along the entire chain.
    root.rename(tmp_path / "retired-workspace")


def test_native_read_refuses_alternate_data_stream(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    file = root / "note.txt"
    file.write_bytes(b"ordinary")
    stream = Path(str(file) + ":fixture")
    stream.write_bytes(b"hidden stream")
    with pytest.raises((SafetyViolation, OSError)):
        read_scoped_bytes(stream, SafetyGuard(root), max_bytes=100)
    assert file.read_bytes() == b"ordinary"


def test_native_read_rejects_case_sensitive_directory_flag(tmp_path, monkeypatch) -> None:
    from ash.safety import windows_workspace_read as native

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_bytes(b"ordinary")
    query = native._WorkspaceReadApi._query_as

    def query_with_case_flag(self, handle, kind, structure):
        if kind == native._FILE_CASE_SENSITIVE_INFO:
            return native._CaseSensitiveInfo(1)
        return query(self, handle, kind, structure)

    monkeypatch.setattr(native._WorkspaceReadApi, "_query_as", query_with_case_flag)
    with pytest.raises(OSError, match="case-sensitive"):
        read_scoped_bytes("note.txt", SafetyGuard(root), max_bytes=100)


@pytest.mark.parametrize("field", ["size", "last_write_time"])
def test_native_read_refuses_detectable_metadata_change(tmp_path, monkeypatch, field) -> None:
    from ash.safety import windows_workspace_read as native

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_bytes(b"ordinary")
    query = native._WorkspaceReadApi._query_as
    reading = False
    before_read = native._WorkspaceReadApi.read_bounded
    calls = 0

    def during_read(self, handle, maximum):
        nonlocal reading
        reading = True
        try:
            return before_read(self, handle, maximum)
        finally:
            reading = False

    def query_changed(self, handle, kind, structure):
        nonlocal calls
        value = query(self, handle, kind, structure)
        selected = 1 if field == "size" else 0
        if reading and kind == selected:
            calls += 1
            if calls == 2:
                name = "end_of_file" if field == "size" else field
                setattr(value, name, getattr(value, name) + 1)
        return value

    monkeypatch.setattr(native._WorkspaceReadApi, "_query_as", query_changed)
    monkeypatch.setattr(native._WorkspaceReadApi, "read_bounded", during_read)
    with pytest.raises(ScopedFileChanged, match="changed while reading"):
        read_scoped_bytes("note.txt", SafetyGuard(root), max_bytes=100)
    assert calls == 2


@pytest.mark.asyncio
async def test_read_file_native_crlf_hash_and_ads_refusal(tmp_path) -> None:
    import hashlib

    from ash.tools.filesystem import ReadFileTool

    root = tmp_path / "workspace"
    root.mkdir()
    file = root / "note.txt"
    raw = b"one\r\ntwo\r\n"
    file.write_bytes(raw)
    stream = Path(str(file) + ":fixture")
    stream.write_bytes(b"hidden sentinel")
    tool = ReadFileTool(SafetyGuard(root))
    result = await tool.run(file_path="note.txt")
    assert result.success
    assert hashlib.sha256(raw).hexdigest() in result.output
    assert "1: one\n2: two" in result.output
    refused = await tool.run(file_path="note.txt:fixture")
    assert not refused.success
    assert "hidden sentinel" not in refused.output
