"""Directory anchors keep path resolution separate from leaf I/O."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ash.safety import anchored_fs
from ash.safety.anchored_fs import AnchoredDirectory, AnchoredFilesystemError

pytestmark = pytest.mark.skipif(
    not anchored_fs.supports_anchored_mutation(),
    reason="descriptor-anchored filesystem operations are unavailable",
)


@pytest.mark.parametrize("path_only", [False, True], ids=["portable", "linux"])
def test_absolute_walk_reserves_readable_descriptor_for_leaf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_only: bool
) -> None:
    if path_only and not getattr(os, "O_PATH", 0):
        pytest.skip("Linux path-only descriptors are unavailable")
    leaf = tmp_path.resolve() / "parent" / "nested" / "state"
    real_open = os.open
    opened: list[tuple[str, int]] = []

    def trace_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        opened.append((str(path), flags))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    # Keep the spy limited to opening the absolute path. Then exercise actual
    # leaf APIs and child opens, neither of which may receive a path-only fd.
    with monkeypatch.context() as patch:
        if not path_only:
            patch.setattr(anchored_fs, "_O_PATH", 0, raising=False)
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {trace_open})
        patch.setattr(os, "open", trace_open)
        directory = AnchoredDirectory.open(leaf, create=True)

    with directory:
        assert [name for name, _ in opened] == list(leaf.parts)
        assert all(flags & os.O_NOFOLLOW for _, flags in opened)
        flag = getattr(os, "O_PATH", 0)
        assert all(bool(flags & flag) == path_only for _, flags in opened[:-1])
        assert not opened[-1][1] & flag
        assert directory.descriptor_path() == leaf
        assert stat.S_IMODE(os.fstat(directory.descriptor).st_mode) == 0o700
        with os.fdopen(directory.create_file("payload"), "wb") as stream:
            stream.write(b"kept")
            stream.flush()
            os.fsync(stream.fileno())
        directory.sync()
        assert directory.read_file("payload", max_bytes=16) == b"kept"
        with directory.child("child", create=True) as child:
            assert child.list_names() == []
            child.sync()
        assert sorted(directory.list_names()) == ["child", "payload"]


@pytest.mark.parametrize("is_leaf", [False, True], ids=["ancestor", "leaf"])
def test_absolute_walk_refuses_symlink_at_each_depth(tmp_path: Path, is_leaf: bool) -> None:
    base = tmp_path.resolve()
    target = base / "target"
    (target / "state").mkdir(parents=True)
    protected = target / "state" / "protected"
    protected.write_bytes(b"kept")
    link = base / "detour"
    link.symlink_to(target / "state" if is_leaf else target, target_is_directory=True)

    with pytest.raises(AnchoredFilesystemError, match="cannot traverse a link"):
        AnchoredDirectory.open(link if is_leaf else link / "state", create=False)
    assert protected.read_bytes() == b"kept"


@pytest.mark.parametrize("is_leaf", [False, True], ids=["ancestor", "leaf"])
def test_absolute_walk_rejects_inode_swap_at_each_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_leaf: bool
) -> None:
    base = tmp_path.resolve()
    leaf = base / "anchored" / "state"
    leaf.mkdir(parents=True)
    displaced = leaf if is_leaf else leaf.parent
    replacement_name = displaced.name
    preserved = displaced.with_name("previous")
    real_open = os.open

    def swap_on_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path == replacement_name:
            displaced.rename(preserved)
            displaced.mkdir()
        return real_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {swap_on_open})
        patch.setattr(os, "open", swap_on_open)
        with pytest.raises(AnchoredFilesystemError, match="directory changed while opening"):
            AnchoredDirectory.open(leaf, create=False)
    assert preserved.is_dir() and displaced.is_dir()
    assert preserved.stat().st_ino != displaced.stat().st_ino
