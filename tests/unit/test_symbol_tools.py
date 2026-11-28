from pathlib import Path
import re
import shutil
import subprocess

import pytest

from ash.repo.repomap import RepoMap
from ash.repo import repomap as repomap_module
from ash.safety.guard import SafetyGuard
from ash.tools.symbols import FindReferencesTool, FindSymbolTool
from ash.tools.base import ToolOutputBudget
from ash.tools.filesystem import ReadFileTool


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "service.py").write_text(
        "class Service:\n"
        "    def connect(self):\n"
        "        return None\n\n"
        "def run():\n"
        "    Service().connect()\n"
    )
    (tmp_path / "client.ts").write_text(
        "export class Service {}\nexport function run() { new Service(); }\n"
    )
    return tmp_path


@pytest.mark.asyncio
async def test_find_symbol_returns_structural_definitions(workspace: Path) -> None:
    guard = SafetyGuard(workspace)
    result = await FindSymbolTool(guard, RepoMap(workspace)).run(query="Service")

    assert result.success
    assert "client.ts:1: class Service [typescript]" in result.output
    assert "service.py:1: class Service [python]" in result.output
    assert result.truncated is False


@pytest.mark.asyncio
async def test_find_references_excludes_definition_sites(workspace: Path) -> None:
    guard = SafetyGuard(workspace)
    result = await FindReferencesTool(guard, RepoMap(workspace)).run(query="Service")

    assert result.success
    assert "client.ts:2" in result.output
    assert "service.py:6" in result.output
    assert "client.ts:1" not in result.output
    assert "service.py:1" not in result.output


@pytest.mark.asyncio
async def test_find_references_skips_files_without_structural_identifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text(
        "def calculate_total(amount: int) -> int:\n    return amount\n"
    )
    (tmp_path / "b.py").write_text(
        "from a import calculate_total\n\n"
        "def checkout(amount: int) -> int:\n"
        "    return calculate_total(amount)\n"
    )
    (tmp_path / "c.py").write_text(
        "# calculate_total\nLABEL = 'calculate_total'\n"
    )
    (tmp_path / "d.py").write_text("def unrelated():\n    return 1\n")
    repo_map = RepoMap(tmp_path)
    read_paths: list[str] = []
    real_read = repomap_module.read_scoped_bytes

    def counted_read(path, *args, **kwargs):
        read_paths.append(Path(path).name)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(repomap_module, "read_scoped_bytes", counted_read)
    result = await FindReferencesTool(SafetyGuard(tmp_path), repo_map).run(
        query="calculate_total"
    )

    assert result.success
    assert "b.py:4:12: calculate_total" in result.output
    assert sorted(read_paths) == ["a.py", "b.py"]


@pytest.mark.asyncio
async def test_find_references_refreshes_identifier_names_after_file_changes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "checkout.py"
    source.write_text("def caller():\n    return old_total()\n")
    repo_map = RepoMap(tmp_path)
    tool = FindReferencesTool(SafetyGuard(tmp_path), repo_map)

    before = await tool.run(query="old_total")
    source.write_text("def caller():\n    return new_total()\n")
    after = await tool.run(query="new_total")
    removed = await tool.run(query="old_total")

    assert "checkout.py:2:12: old_total" in before.output
    assert "checkout.py:2:12: new_total" in after.output
    assert "checkout.py:2:12: old_total" not in removed.output


@pytest.mark.asyncio
async def test_find_references_falls_back_when_identifier_index_budget_is_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text("def one(): pass\n")
    (tmp_path / "b.py").write_text(
        "def target(): pass\ndef caller():\n    return target()\n"
    )
    monkeypatch.setattr(repomap_module, "MAX_REPO_MAP_IDENTIFIER_INDEX_BYTES", 500)
    repo_map = RepoMap(tmp_path)
    nodes = {node.path.name: node for node in repo_map.files}
    assert nodes["a.py"].identifier_names is not None
    assert nodes["b.py"].identifier_names is None

    read_paths: list[str] = []
    real_read = repomap_module.read_scoped_bytes

    def counted_read(path, *args, **kwargs):
        read_paths.append(Path(path).name)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(repomap_module, "read_scoped_bytes", counted_read)
    result = await FindReferencesTool(SafetyGuard(tmp_path), repo_map).run(
        query="target"
    )

    assert result.success
    assert "b.py:3:12: target" in result.output
    assert read_paths == ["b.py"]


@pytest.mark.asyncio
async def test_symbol_tools_support_globs_case_folding_and_limits(
    workspace: Path,
) -> None:
    guard = SafetyGuard(workspace)
    tool = FindSymbolTool(guard, RepoMap(workspace))

    filtered = await tool.run(
        query="service",
        case_sensitive=False,
        path_glob="*.ts",
    )
    limited = await tool.run(
        query="service",
        case_sensitive=False,
        max_results=1,
    )

    assert "client.ts" in filtered.output
    assert "service.py" not in filtered.output
    assert limited.truncated is True
    assert len(limited.output.splitlines()) == 1


@pytest.mark.asyncio
async def test_double_star_symbol_glob_matches_root_and_nested_sources(
    tmp_path: Path,
) -> None:
    (tmp_path / "root.py").write_text("def Wanted(): pass\ndef use():\n    Wanted()\n")
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "nested.py").write_text("def Wanted(): pass\ndef use():\n    Wanted()\n")
    guard = SafetyGuard(tmp_path)
    repo_map = RepoMap(tmp_path)

    definition = await FindSymbolTool(guard, repo_map).run(
        query="Wanted", path_glob="**/*.py"
    )
    reference = await FindReferencesTool(guard, repo_map).run(
        query="Wanted", path_glob="**/*.py"
    )

    assert set(definition.output.splitlines()) == {
        "root.py:1: function Wanted [python]",
        "pkg/nested.py:1: function Wanted [python]",
    }
    assert set(reference.output.splitlines()) == {
        "root.py:3:5: Wanted [python]",
        "pkg/nested.py:3:5: Wanted [python]",
    }
    assert not definition.truncated and not reference.truncated


@pytest.mark.asyncio
async def test_symbol_tools_report_empty_results_as_success(workspace: Path) -> None:
    guard = SafetyGuard(workspace)
    repo_map = RepoMap(workspace)

    definition = await FindSymbolTool(guard, repo_map).run(query="Missing")
    reference = await FindReferencesTool(guard, repo_map).run(query="Missing")

    assert definition.success and "No definitions found" in definition.output
    assert reference.success and "No references found" in reference.output


@pytest.mark.asyncio
async def test_symbol_navigation_reports_incomplete_repository_index(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("def present(): pass\n")
    (tmp_path / "b.py").write_text("def another(): pass\n")
    (tmp_path / "z.py").write_text(
        "def MissingFromIndex(): pass\ndef run():\n    MissingFromIndex()\n"
    )
    guard = SafetyGuard(tmp_path)
    repo_map = RepoMap(tmp_path, max_files=2)

    for tool in (FindSymbolTool(guard, repo_map), FindReferencesTool(guard, repo_map)):
        missing = await tool.run(query="MissingFromIndex")
        assert missing.success
        assert missing.truncated is True
        assert "No" in missing.output and "in indexed files" in missing.output
        assert "indexed" in missing.output
        assert "search_text" in missing.output

        present = await tool.run(query="present")
        assert present.success
        assert present.truncated is True
        if isinstance(tool, FindSymbolTool):
            assert "a.py" in present.output
        else:
            assert "No references found in indexed files" in present.output
        assert "indexed" in present.output

    complete = await FindSymbolTool(guard, RepoMap(tmp_path)).run(
        query="MissingFromIndex"
    )
    assert complete.success and not complete.truncated
    assert "z.py" in complete.output

    (tmp_path / "z.py").unlink()
    refreshed = await FindSymbolTool(guard, repo_map).run(query="missing")
    assert refreshed.success and not refreshed.truncated
    assert "index incomplete" not in refreshed.output


@pytest.mark.asyncio
async def test_symbol_navigation_discloses_discovery_entry_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.py", "b.py", "z.py"):
        (tmp_path / name).write_text(
            "def present(): pass\n" if name != "z.py" else "def omitted(): pass\n"
        )
    monkeypatch.setattr(repomap_module, "MAX_REPO_DISCOVERY_ENTRIES", 2)
    guard = SafetyGuard(tmp_path)
    repo_map = RepoMap(tmp_path)

    result = await FindSymbolTool(guard, repo_map).run(query="omitted")
    assert result.success
    assert result.truncated
    assert "No definitions found in indexed files" in result.output
    assert "Repository index incomplete" in result.output
    assert "search_text" in result.output

    # An exact indexed file remains reliable even if a broad index is incomplete.
    exact = await FindSymbolTool(guard, repo_map).run(
        query="present", path_glob="a.py"
    )
    assert not exact.truncated


@pytest.mark.asyncio
async def test_explicit_symbol_path_finds_file_outside_repo_map_limit(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("def early(): pass\n")
    (tmp_path / "b.py").write_text("def other(): pass\n")
    target = tmp_path / "target.py"
    target.write_text("def Wanted(): pass\ndef use():\n    Wanted()\n")
    repo_map = RepoMap(tmp_path, max_files=2)
    indexed = [node.path for node in repo_map.files]
    assert target not in indexed
    guard = SafetyGuard(tmp_path)

    definition = await FindSymbolTool(guard, repo_map).run(
        query="Wanted", path_glob="target.py"
    )
    reference = await FindReferencesTool(guard, repo_map).run(
        query="Wanted", path_glob="target.py"
    )
    assert "target.py:1: function Wanted" in definition.output
    assert "target.py:3:5: Wanted" in reference.output
    assert not definition.truncated and not reference.truncated
    assert "index incomplete" not in definition.output
    assert "index incomplete" not in reference.output
    assert [node.path for node in repo_map.files] == indexed

    absent = await FindSymbolTool(guard, repo_map).run(
        query="Absent", path_glob="target.py"
    )
    assert absent.output == "No definitions found for 'Absent'."
    assert not absent.truncated

    indexed_file = await FindSymbolTool(guard, repo_map).run(
        query="early", path_glob="a.py"
    )
    assert "a.py:1: function early" in indexed_file.output
    assert not indexed_file.truncated

    wildcard = await FindSymbolTool(guard, repo_map).run(
        query="Wanted", path_glob="*.py"
    )
    assert wildcard.truncated
    assert "index incomplete" in wildcard.output

    relative_spelling = await FindSymbolTool(guard, repo_map).run(
        query="Wanted", path_glob="./target.py"
    )
    relative_reference = await FindReferencesTool(guard, repo_map).run(
        query="Wanted", path_glob="./target.py"
    )
    assert "target.py:1: function Wanted" in relative_spelling.output
    assert "target.py:3:5: Wanted" in relative_reference.output
    assert not relative_spelling.truncated and not relative_reference.truncated

    target.write_text("def Renamed(): pass\ndef use():\n    Renamed()\n")
    updated = await FindSymbolTool(guard, repo_map).run(
        query="Renamed", path_glob="target.py"
    )
    assert "target.py:1: function Renamed" in updated.output


@pytest.mark.asyncio
async def test_explicit_symbol_path_respects_excluded_directories(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("def early(): pass\n")
    hidden = tmp_path / "generated"
    hidden.mkdir()
    (hidden / "secret.py").write_text("def Secret(): pass\n")
    repo_map = RepoMap(tmp_path, max_files=1, exclude_patterns=["generated/"])
    result = await FindSymbolTool(SafetyGuard(tmp_path), repo_map).run(
        query="Secret", path_glob="generated/secret.py"
    )
    assert "function Secret" not in result.output


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_explicit_symbol_path_respects_gitignore(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n")
    (tmp_path / "a.py").write_text("def indexed(): pass\n")
    (tmp_path / "ignored.py").write_text("def Hidden(): pass\n")
    repo_map = RepoMap(tmp_path, max_files=1)

    result = await FindSymbolTool(SafetyGuard(tmp_path), repo_map).run(
        query="Hidden", path_glob="ignored.py"
    )
    assert "function Hidden" not in result.output


@pytest.mark.asyncio
async def test_explicit_symbol_path_rejects_external_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.py").write_text("def early(): pass\n")
    outside = tmp_path / "outside.py"
    outside.write_text(
        "def OutsideSecret(): pass\ndef caller():\n    OutsideSecret()\n"
    )
    (workspace / "target.py").symlink_to(outside)
    repo_map = RepoMap(workspace, max_files=1)
    guard = SafetyGuard(workspace)

    for tool in (FindSymbolTool(guard, repo_map), FindReferencesTool(guard, repo_map)):
        result = await tool.run(query="OutsideSecret", path_glob="target.py")
        assert "outside.py" not in result.output
        assert "function OutsideSecret" not in result.output
        assert "target.py:" not in result.output


def test_ranked_new_active_file_marks_index_incomplete(tmp_path: Path) -> None:
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text("def known(): pass\n")
    repo_map = RepoMap(tmp_path, max_files=2)
    assert not repo_map.index_incomplete

    active = tmp_path / "z.py"
    active.write_text("def added(): pass\n")
    repo_map.rank([active])
    assert repo_map.index_incomplete

@pytest.mark.asyncio
@pytest.mark.parametrize("tool_class", [FindSymbolTool, FindReferencesTool])
async def test_structural_budget_preserves_locations_and_truncation(tmp_path, tool_class):
    for index in range(12):
        (tmp_path / f"module_{index:02}.py").write_text(
            "def target(): pass\ndef caller(): return target()\n"
        )
    # Deliberately incomplete index, to distinguish a bounded prefix from
    # exhaustive search. The requested match limit is separate from it.
    tool = tool_class(SafetyGuard(tmp_path), RepoMap(tmp_path, max_files=9))
    full = await tool.run(query="target", max_results=8)
    assert full.success and full.truncated
    assert "Repository index incomplete" in full.output
    original_lines = [line for line in full.output.splitlines() if line.startswith("module_")]
    assert len(original_lines) == 8
    limit = 350
    budget = ToolOutputBudget(accepts=lambda r: len(r.output) <= limit, can_dispatch=True)
    with tool.output_budget_context(budget):
        bounded = await tool.run(query="target", max_results=8)
    assert bounded.success and bounded.truncated
    assert len(bounded.output) <= limit
    assert "Repository index incomplete" in bounded.output
    assert "context budget truncated structural results" in bounded.output
    assert "requested result limit also reached" in bounded.output
    lines = [line for line in bounded.output.splitlines() if line.startswith("module_")]
    assert 0 < len(lines) < len(original_lines)
    assert lines == original_lines[:len(lines)]
    with tool.output_budget_context(ToolOutputBudget(accepts=lambda r: False, can_dispatch=True)):
        refused = await tool.run(query="target")
    assert not refused.success
    assert refused.output == ""
    assert "Context budget" in refused.error
    assert (await tool.run(query="target", max_results=8)) == full


@pytest.mark.asyncio
async def test_symbol_range_can_drive_focused_read_and_refresh(tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    original = "def target():\n    a = 1\n    return a\n\ndef neighbor():\n    return 'UNRELATED'\n"
    path.write_text(original)
    guard = SafetyGuard(tmp_path)
    tool = FindSymbolTool(guard, RepoMap(tmp_path))
    reader = ReadFileTool(guard)
    for start, end in ((1, 3), (3, 6)):
        if start == 3:
            path.write_text("# shifted\n\n" + original.replace("    return a", "    a += 1\n    return a"))
        hit = await tool.run(query="target", path_glob="module.py")
        assert hit.success and not hit.truncated
        found = re.fullmatch(r"module\.py:(\d+): function target \[python\] end_line=(\d+)", hit.output)
        assert found is not None, hit.output
        assert (int(found[1]), int(found[2])) == (start, end)
        read = await reader.run(file_path="module.py", start_line=int(found[1]), end_line=int(found[2]))
        assert read.success and not read.truncated
        assert f"{start}: def target():" in read.output
        assert f"{end}:     return a" in read.output
        assert "UNRELATED" not in read.output
