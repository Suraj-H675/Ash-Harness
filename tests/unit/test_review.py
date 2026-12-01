from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from ash.commands.review import (
    MAX_REVIEW_CHARS,
    MAX_UNTRACKED_FILE_BYTES,
    build_review_prompt,
    collect_review_changes,
    collect_worktree_changes,
)
from ash.safety.guard import SafetyGuard
from ash.tools.git import GIT_OUTPUT_LIMIT_EXIT


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test User")
    git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    git(tmp_path, "add", "tracked.py")
    git(tmp_path, "commit", "-qm", "initial")
    return tmp_path


def test_collect_worktree_includes_tracked_and_untracked_text(repository: Path) -> None:
    (repository / "tracked.py").write_text("value = 2\n", encoding="utf-8")
    (repository / "new.py").write_text("added = True\n", encoding="utf-8")

    label, patch = asyncio.run(collect_review_changes(repository, []))

    assert label == "uncommitted worktree"
    assert "+value = 2" in patch
    assert "b/new.py" in patch
    assert "+added = True" in patch


def test_collect_review_does_not_execute_repository_extensions(
    repository: Path,
) -> None:
    marker = repository / "fsmonitor-ran"
    hook = repository / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\nprintf ran >> {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    git(repository, "config", "core.fsmonitor", str(hook))
    (repository / "tracked.py").write_text("value = 2\n", encoding="utf-8")

    _, patch = asyncio.run(collect_review_changes(repository, []))

    assert "+value = 2" in patch
    assert not marker.exists()


def test_collect_worktree_omits_oversized_untracked_file(repository: Path) -> None:
    (repository / "large.txt").write_bytes(b"x" * (MAX_UNTRACKED_FILE_BYTES + 1))

    _, patch = asyncio.run(collect_review_changes(repository, []))

    assert "Untracked file omitted (larger than 1 MB): large.txt" in patch


def test_collect_worktree_does_not_follow_untracked_symlink(repository: Path) -> None:
    secret = repository / "tracked-secret.txt"
    secret.write_text("do not expose this", encoding="utf-8")
    git(repository, "add", "tracked-secret.txt")
    git(repository, "commit", "-qm", "add secret fixture")
    link = repository / "untracked-link.txt"
    try:
        link.symlink_to(secret)
    except OSError:
        pytest.skip("symlinks are unavailable")

    _, patch = asyncio.run(collect_review_changes(repository, []))

    assert "do not expose this" not in patch
    assert "untracked-link.txt" in patch


def test_collect_staged_and_commit_scopes(repository: Path) -> None:
    base = git(repository, "rev-parse", "HEAD")
    (repository / "tracked.py").write_text("value = 3\n", encoding="utf-8")
    git(repository, "add", "tracked.py")

    _, staged = asyncio.run(collect_review_changes(repository, ["staged"]))
    assert "+value = 3" in staged

    git(repository, "commit", "-qm", "change value")
    _, commit = asyncio.run(collect_review_changes(repository, ["commit", "HEAD"]))
    assert "change value" in commit
    assert "+value = 3" in commit

    label, branch = asyncio.run(collect_review_changes(repository, ["branch", base]))
    assert label == f"current branch versus {base}"
    assert "+value = 3" in branch


def test_collect_review_rejects_invalid_scope_and_ref(repository: Path) -> None:
    with pytest.raises(ValueError, match="Usage"):
        asyncio.run(collect_review_changes(repository, ["commit"]))
    with pytest.raises(ValueError, match="Invalid Git ref"):
        asyncio.run(collect_review_changes(repository, ["commit", "--help"]))


def test_review_prompt_marks_change_data_untrusted() -> None:
    prompt = build_review_prompt("staged changes", "+danger")
    assert "untrusted repository content" in prompt
    assert "<change-data>\n+danger\n</change-data>" in prompt

def test_worktree_inspection_includes_staged_unstaged_deleted_and_new(
    repository: Path,
) -> None:
    (repository / "deleted.txt").write_text("deleted fixture\n")
    git(repository, "add", "deleted.txt")
    git(repository, "commit", "-qm", "deletion fixture")
    (repository / "tracked.py").write_text("staged fixture\n")
    git(repository, "add", "tracked.py")
    (repository / "tracked.py").write_text("unstaged fixture\n")
    (repository / "deleted.txt").unlink()
    (repository / "new.txt").write_text("new fixture")
    (repository / "empty.txt").touch()
    (repository / "binary.bin").write_bytes(b"\x00")
    index = (repository / ".git/index").read_bytes()
    guard = SafetyGuard(repository)

    changes = asyncio.run(collect_worktree_changes(guard))

    assert "Worktree status (staged / unstaged)" in changes
    assert "Staged changes:" in changes and "+staged fixture" in changes
    assert "Unstaged changes:" in changes and "+unstaged fixture" in changes
    assert "deleted file mode" in changes and "-deleted fixture" in changes
    assert "+new fixture" in changes and "No newline at end of file" in changes
    assert "Untracked empty file: empty.txt" in changes
    assert "Untracked binary file: binary.bin" in changes
    assert (repository / ".git/index").read_bytes() == index
    staged = asyncio.run(collect_worktree_changes(guard, scope="staged"))
    unstaged = asyncio.run(collect_worktree_changes(guard, scope="unstaged"))
    assert "+staged fixture" in staged and "+unstaged fixture" not in staged
    assert "+unstaged fixture" in unstaged and "+new fixture" not in unstaged
    assert "+new fixture" not in staged


def test_worktree_literal_path_scope_and_link_refusal(repository: Path) -> None:
    (repository / "[a].txt").write_text("literal filename")
    (repository / "a.txt").write_text("unrelated file")
    guard = SafetyGuard(repository)
    changes = asyncio.run(collect_worktree_changes(guard, "[a].txt"))
    assert "+literal filename" in changes
    assert "unrelated file" not in changes
    with pytest.raises(ValueError, match="inside the workspace"):
        asyncio.run(collect_worktree_changes(guard, "../outside.txt"))
    link = repository / "link.txt"
    try:
        link.symlink_to(repository / "tracked.py")
    except OSError:
        pytest.skip("symlinks unavailable")
    changes = asyncio.run(collect_worktree_changes(guard))
    assert "Untracked file unreadable or unsafe; omitted: link.txt" in changes
    assert "+value = 1" not in changes


def test_worktree_truncated_inventory_never_opens_partial_filename(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.commands import review

    async def fake_git(root, args, *, read_only):
        assert read_only
        if args[0] == "ls-files":
            return GIT_OUTPUT_LIMIT_EXIT, "prefix.txt\x00partial", ""
        return 0, "", ""

    def unexpected_read(*args, **kwargs):
        pytest.fail("truncated inventory was used for file reads")

    monkeypatch.setattr(review, "_run_git", fake_git)
    monkeypatch.setattr(review, "snapshot_scoped_file", unexpected_read)
    changes = asyncio.run(collect_worktree_changes(SafetyGuard(repository)))
    assert "Untracked inventory truncated; contents omitted" in changes


def test_worktree_review_bounds_untracked_content_and_reports_omission(
    repository: Path,
) -> None:
    (repository / "huge.txt").write_text("x" * (MAX_REVIEW_CHARS + 1))
    changes = asyncio.run(collect_worktree_changes(SafetyGuard(repository)))
    assert len(changes) <= MAX_REVIEW_CHARS
    assert "Untracked contents truncated" in changes


def test_worktree_clean_has_no_changes(repository: Path) -> None:
    assert asyncio.run(collect_worktree_changes(SafetyGuard(repository))) == ""

def test_worktree_omits_hardlinked_and_non_utf8_files(repository: Path) -> None:
    import os

    link = repository / "hardlink.txt"
    try:
        os.link(repository / "tracked.py", link)
    except OSError:
        pytest.skip("hard links unavailable")
    (repository / "encoding.txt").write_bytes(b"\xff")
    changes = asyncio.run(collect_worktree_changes(SafetyGuard(repository)))
    assert "Untracked file unreadable or unsafe; omitted: hardlink.txt" in changes
    assert "Untracked non-UTF-8 file omitted: encoding.txt" in changes
    assert "+value = 1" not in changes
