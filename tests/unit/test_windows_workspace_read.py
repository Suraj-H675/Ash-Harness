"""Native Windows scoped-file read contracts (no runtime admission)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.safety.scoped_io import ScopedFileChanged, ScopedIOError, list_scoped_directory, read_scoped_bytes
from ash.safety.scoped_io import snapshot_scoped_file
from ash.safety.scoped_io import ScopedPathKind, inspect_scoped_path_kind

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows NTFS handles")


def test_native_path_kind_ordinary_missing_and_sharing_refusal(tmp_path):
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    file = nested / "file.txt"
    file.write_bytes(b"fixture")
    guard = SafetyGuard(root)
    assert inspect_scoped_path_kind(root, guard) is ScopedPathKind.DIRECTORY
    assert inspect_scoped_path_kind(nested, guard) is ScopedPathKind.DIRECTORY
    assert inspect_scoped_path_kind(file, guard) is ScopedPathKind.FILE
    with pytest.raises(FileNotFoundError):
        inspect_scoped_path_kind(nested / "missing.txt", guard)
    with file.open("r+b"):
        with pytest.raises(OSError) as caught:
            inspect_scoped_path_kind(file, guard)
        assert not isinstance(caught.value, FileNotFoundError)
        assert caught.value.winerror == 32
    assert file.read_bytes() == b"fixture"
    root.rename(tmp_path / "retired-workspace")


def test_native_path_kind_rejects_hardlink(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    alias = root / "alias.txt"
    os.link(outside, alias)
    with pytest.raises(OSError):
        inspect_scoped_path_kind(alias, SafetyGuard(root))
    assert outside.read_bytes() == b"outside"


def test_native_path_kind_refuses_swapped_root(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "entry").mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "entry").touch()
    guard = SafetyGuard(root)
    original = guard.validate_mutation_path

    def validate_then_swap(path):
        target = original(path)
        root.rename(tmp_path / "displaced")
        replacement.rename(root)
        return target

    monkeypatch.setattr(guard, "validate_mutation_path", validate_then_swap)
    with pytest.raises((SafetyViolation, OSError)):
        inspect_scoped_path_kind("entry", guard)
    assert (root / "entry").is_file()
    assert (tmp_path / "displaced" / "entry").is_dir()
    root.rename(tmp_path / "retired-workspace")


def test_native_path_kind_refuses_junction_inserted_after_validation(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    guard = SafetyGuard(root)
    original = guard.validate_mutation_path

    def validate_then_swap(path):
        target = original(path)
        nested.rename(root / "displaced")
        cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
        created = subprocess.run(
            [str(cmd), "/d", "/c", "mklink", "/J", str(nested), str(outside)],
            capture_output=True, timeout=10, check=False,
        )
        assert created.returncode == 0 and nested.is_junction()
        return target

    monkeypatch.setattr(guard, "validate_mutation_path", validate_then_swap)
    try:
        with pytest.raises(OSError):
            inspect_scoped_path_kind(nested, guard)
    finally:
        if nested.is_junction():
            nested.rmdir()
    root.rename(tmp_path / "retired-workspace")


def test_native_list_root_and_multibatch_nested_without_fallback(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    nested = root / "nested"
    nested.mkdir(parents=True)
    empty = root / "empty"
    empty.mkdir()
    expected = {f"{i:04d}-" + "x" * 140 + ".txt" for i in range(300)}
    for name in expected:
        (nested / name).touch()
    guard = SafetyGuard(root)
    monkeypatch.setattr(
        "ash.safety.scoped_io._fallback_identity",
        lambda *a, **kw: pytest.fail("native listing must not use pathname fallback"),
    )
    assert set(list_scoped_directory(root, guard)[1]) == {("nested", True), ("empty", True)}
    assert list_scoped_directory("empty", guard) == (empty, [])
    target, entries = list_scoped_directory("nested", guard)
    assert target == nested and len(entries) == len(expected)
    assert set(entries) == {(name, False) for name in expected}


def test_native_list_refuses_entry_cap(tmp_path, monkeypatch):
    from ash.safety import windows_workspace_read as native

    root = tmp_path / "workspace"
    root.mkdir()
    for index in range(4):
        (root / f"{index}.txt").touch()
    monkeypatch.setattr(native, "_MAX_DIRECTORY_ENTRIES", 3)
    with pytest.raises(ScopedIOError, match="directory listing exceeds"):
        list_scoped_directory(root, SafetyGuard(root))
    root.rename(tmp_path / "retired-workspace")


def test_native_list_never_descends_junction(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "foreign.txt").touch()
    junction = root / "linked"
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    created = subprocess.run(
        [str(cmd), "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, timeout=10, check=False,
    )
    assert created.returncode == 0 and junction.is_junction()
    try:
        guard = SafetyGuard(root)
        assert list_scoped_directory(root, guard)[1] == [("linked", False)]
        with pytest.raises((SafetyViolation, OSError)):
            list_scoped_directory(junction, guard)
        assert (outside / "foreign.txt").is_file()
    finally:
        junction.rmdir()
    root.rename(tmp_path / "retired-workspace")


def test_native_list_refuses_root_swap(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "original.txt").touch()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "foreign.txt").touch()
    guard = SafetyGuard(root)
    original = guard.validate_mutation_path

    def validate_then_swap(path):
        target = original(path)
        root.rename(tmp_path / "displaced")
        replacement.rename(root)
        return target

    monkeypatch.setattr(guard, "validate_mutation_path", validate_then_swap)
    monkeypatch.setattr(
        "ash.safety.windows_workspace_read._WorkspaceReadApi.list_bounded",
        lambda *a, **kw: pytest.fail("foreign root must not reach enumeration"),
    )
    with pytest.raises((SafetyViolation, OSError)):
        list_scoped_directory(root, guard)
    assert (root / "foreign.txt").is_file()
    assert (tmp_path / "displaced" / "original.txt").is_file()
    root.rename(tmp_path / "retired-workspace")


@pytest.mark.parametrize("defect", ["short", "odd", "offset", "separator", "surrogate"])
def test_native_list_parser_refuses_malformed_record(defect):
    import ctypes

    from ash.safety import windows_workspace_read as native

    header = native._FileIdBothDirectoryInfo()
    header.name_bytes = 2
    name = b"x\x00"
    if defect == "odd":
        header.name_bytes = 1
    elif defect == "offset":
        header.next_offset = 1
    elif defect == "separator":
        name = b"/\x00"
    elif defect == "surrogate":
        name = b"\x00\xd8"
    data = ctypes.string_at(ctypes.addressof(header), type(header).file_name.offset) + name
    if defect == "short":
        data = data[:-3]
    with pytest.raises(OSError, match="invalid Windows directory listing"):
        list(native._parse_directory_batch(data))


def test_native_list_refuses_detectable_directory_change(tmp_path, monkeypatch):
    from ash.safety import windows_workspace_read as native

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").touch()
    query = native._WorkspaceReadApi._query_as
    calls = 0

    def query_changed(self, handle, kind, structure):
        nonlocal calls
        value = query(self, handle, kind, structure)
        if kind == 0:
            calls += 1
            if calls == 2:
                value.last_write_time += 1
        return value

    monkeypatch.setattr(native._WorkspaceReadApi, "_query_as", query_changed)
    with pytest.raises(ScopedFileChanged, match="changed while listing"):
        list_scoped_directory(root, SafetyGuard(root))
    assert calls == 2
    root.rename(tmp_path / "retired-workspace")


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


@pytest.mark.parametrize("reader", [read_scoped_bytes, snapshot_scoped_file])
def test_native_read_refuses_root_replacement_after_validation(tmp_path, monkeypatch, reader) -> None:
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
        reader("note.txt", guard, max_bytes=100)
    assert (root / "note.txt").read_bytes() == b"foreign"
    assert (tmp_path / "displaced" / "note.txt").read_bytes() == b"original"


@pytest.mark.parametrize("reader", [read_scoped_bytes, snapshot_scoped_file])
def test_native_read_rejects_junction_inserted_after_validation(tmp_path, monkeypatch, reader) -> None:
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
            reader("nested/note.txt", guard, max_bytes=100)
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
@pytest.mark.parametrize("reader", [read_scoped_bytes, snapshot_scoped_file])
def test_native_read_refuses_detectable_metadata_change(tmp_path, monkeypatch, field, reader) -> None:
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
        reader("note.txt", SafetyGuard(root), max_bytes=100)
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
    with tool.require_single_link():
        snapshot_result = await tool.run(file_path="note.txt")
    assert snapshot_result.success and snapshot_result.output == result.output
    refused = await tool.run(file_path="note.txt:fixture")
    assert not refused.success
    assert "hidden sentinel" not in refused.output


def test_native_snapshot_uses_held_handles_and_preserves_bytes_mode(tmp_path, monkeypatch) -> None:
    import hashlib
    import stat

    root = tmp_path / "workspace"
    root.mkdir()
    file = root / "fixture.exe"
    raw = b"one\r\ntwo\r\n"
    file.write_bytes(raw)
    file.chmod(stat.S_IREAD)
    monkeypatch.setattr(
        "ash.safety.scoped_io._fallback_snapshot",
        lambda *a, **kw: pytest.fail("native snapshot must not use pathname fallback"),
    )
    try:
        target, snapshot = snapshot_scoped_file(
            file, SafetyGuard(root), max_bytes=len(raw), require_single_link=True
        )
        assert target == file and snapshot.exists
        assert snapshot.content == raw
        assert snapshot.sha256 == hashlib.sha256(raw).hexdigest()
        assert snapshot.mode == file.stat().st_mode
        with pytest.raises(ScopedIOError, match="exceeds"):
            snapshot_scoped_file(file, SafetyGuard(root), max_bytes=len(raw) - 1)
    finally:
        file.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_native_snapshot_distinguishes_empty_and_missing(tmp_path, monkeypatch) -> None:
    import hashlib

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "empty.txt").write_bytes(b"")
    monkeypatch.setattr(
        "ash.safety.scoped_io._fallback_snapshot",
        lambda *a, **kw: pytest.fail("native snapshot must not use pathname fallback"),
    )
    guard = SafetyGuard(root)
    _, empty = snapshot_scoped_file("empty.txt", guard, max_bytes=0)
    assert empty.exists and empty.content == b""
    assert empty.sha256 == hashlib.sha256(b"").hexdigest()
    for path in ("missing.txt", "missing-parent/child.txt"):
        _, missing = snapshot_scoped_file(path, guard, max_bytes=0)
        assert not missing.exists and missing.content == b""
        assert missing.sha256 == "missing" and missing.mode is None


def test_native_snapshot_refuses_hardlink_even_without_optional_flag(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"foreign")
    os.link(outside, root / "alias.txt")
    with pytest.raises(OSError):
        snapshot_scoped_file("alias.txt", SafetyGuard(root), max_bytes=100)
    assert outside.read_bytes() == b"foreign"


def test_native_snapshot_does_not_report_sharing_refusal_as_missing(tmp_path) -> None:
    from ash.safety import windows_workspace_read as native

    root = tmp_path / "workspace"
    root.mkdir()
    file = root / "held.txt"
    file.write_bytes(b"held")
    api = native._workspace_read_api()
    # Synthetic exclusive HANDLE, retained for the entire failed read.
    handle = api._create(str(file), 0x80000000, 0, None, 3, 0, None)
    assert handle and handle != native._INVALID_HANDLE
    try:
        with pytest.raises(OSError) as caught:
            snapshot_scoped_file(file, SafetyGuard(root), max_bytes=4)
        assert not isinstance(caught.value, FileNotFoundError)
    finally:
        api.close(handle)
    _, snapshot = snapshot_scoped_file(file, SafetyGuard(root), max_bytes=4)
    assert snapshot.exists and snapshot.content == b"held"
