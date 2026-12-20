"""Contract checks for the unopened Windows private-storage read primitive."""

from __future__ import annotations

import ctypes
import os
from dataclasses import replace

import pytest

from ash.safety import windows_anchored_read as native


_PARENT = native.WindowsStorageIdentity(77, b"P" * 16)
_CHILD = native.WindowsStorageIdentity(77, b"C" * 16)
_DIR = native._HandleInfo(_PARENT, True, False, False, False, 1)
_FILE = native._HandleInfo(_CHILD, False, False, False, False, 1)


class _FakeApi:
    def __init__(
        self, parent: native._HandleInfo = _DIR, child: native._HandleInfo = _FILE,
        reference: native._HandleInfo = _FILE, *, live_reference: bool = True,
    ) -> None:
        self.parent, self.child, self.reference = parent, child, reference
        self.live_reference = live_reference
        self.reference_retained = False
        self.operations: list[tuple[str, int, bytes | None]] = []

    def duplicate_reference(self, handle: int) -> int:
        self.operations.append(("duplicate", handle, None))
        assert handle == 33
        if not self.live_reference:
            raise OSError("synthetic stale reference handle")
        self.reference_retained = True
        return 44

    def info(self, handle: int) -> native._HandleInfo:
        self.operations.append(("probe", handle, None))
        if handle == 11:
            return self.parent
        assert self.reference_retained
        return {22: self.child, 44: self.reference}[handle]

    def open_relative(self, handle: int, leaf: bytes) -> int:
        assert self.reference_retained
        self.operations.append(("open", handle, leaf))
        return 22

    def close(self, handle: int) -> None:
        assert handle in {22, 44}
        self.operations.append(("close", handle, None))
        if handle == 44:
            self.reference_retained = False


def _witness_open(name: str = "fixture-β.db"):
    return native.open_existing_pinned_windows_child(
        11, name, directory_identity=_PARENT, reference_child_handle=33,
    )


def test_reference_is_kept_live_and_only_owned_handles_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakeApi()
    monkeypatch.setattr(native, "_windows_read_api", lambda: api)
    failure = RuntimeError("synthetic downstream failure")
    with pytest.raises(RuntimeError) as exc:
        with _witness_open() as handle:
            assert handle == 22 and api.reference_retained
            assert api.operations == [
                ("probe", 11, None), ("duplicate", 33, None), ("probe", 44, None),
                ("open", 11, "fixture-β.db".encode("utf-16-le")), ("probe", 22, None),
            ]
            raise failure
    assert exc.value is failure
    assert api.operations[-2:] == [("close", 22, None), ("close", 44, None)]
    assert not api.reference_retained


@pytest.mark.parametrize(
    ("which", "change"),
    [
        ("parent", {"identity": _CHILD}),
        ("parent", {"directory": False}),
        ("parent", {"reparse": True}),
        ("parent", {"inheritable": True}),
        ("parent", {"delete_pending": True}),
        ("reference", {"directory": True}),
        ("reference", {"reparse": True}),
        ("reference", {"delete_pending": True}),
        ("reference", {"link_count": 2}),
        ("child", {"identity": _PARENT}),
        ("child", {"directory": True}),
        ("child", {"reparse": True}),
        ("child", {"inheritable": True}),
        ("child", {"delete_pending": True}),
        ("child", {"link_count": 2}),
    ],
)
def test_unverified_handle_never_reaches_caller(
    monkeypatch: pytest.MonkeyPatch, which: str, change: dict,
) -> None:
    original = _DIR if which == "parent" else _FILE
    api = _FakeApi(**{which: replace(original, **change)})
    monkeypatch.setattr(native, "_windows_read_api", lambda: api)
    with pytest.raises(OSError, match="could not be verified"):
        with _witness_open():
            pytest.fail("unverified handle reached the caller")
    closed = {
        "parent": [],
        "reference": [("close", 44, None)],
        "child": [("close", 22, None), ("close", 44, None)],
    }
    assert [operation for operation in api.operations if operation[0] == "close"] == closed[which]
    assert not api.reference_retained
    assert any(op[0] == "open" for op in api.operations) == (which == "child")


def test_a_closed_reference_cannot_authorize_open(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _FakeApi(live_reference=False)
    monkeypatch.setattr(native, "_windows_read_api", lambda: api)
    with pytest.raises(OSError, match="stale reference"):
        with _witness_open():
            pytest.fail("a closed reference reached the caller")
    assert api.operations == [("probe", 11, None), ("duplicate", 33, None)]
    assert not api.reference_retained


@pytest.mark.parametrize(
    "name", ["", "folder/file", "folder\\file", "a:b", "a\x00b", "tail.",
             "tail ", "NUL.txt", "LPT².log", "😀" * 128],
)
def test_not_an_ordinary_ntfs_leaf_never_reaches_native_api(
    monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    monkeypatch.setattr(native, "_windows_read_api", lambda: pytest.fail("native API reached"))
    with pytest.raises(ValueError, match="Windows storage"):
        with _witness_open(name):
            pytest.fail("invalid name reached the caller")


def test_cross_volume_is_refused_before_child_open(monkeypatch: pytest.MonkeyPatch) -> None:
    different = native.WindowsStorageIdentity(78, _CHILD.file_id)
    api = _FakeApi(reference=replace(_FILE, identity=different))
    monkeypatch.setattr(native, "_windows_read_api", lambda: api)
    with pytest.raises(OSError, match="parent volume"):
        with _witness_open():
            pytest.fail("different volume reached the caller")
    assert api.operations == [
        ("probe", 11, None), ("duplicate", 33, None),
        ("probe", 44, None), ("close", 44, None),
    ]


def test_native_reference_copy_is_same_process_same_access_and_not_inherited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = native._WindowsReadApi.__new__(native._WindowsReadApi)

    def duplicate(source_process, reference, target_process, output, access, inherit, options):
        assert (source_process, reference, target_process) == (123, 33, 123)
        assert (access, inherit, options) == (0, False, 2)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = 44
        return 1

    monkeypatch.setattr(api, "_current_process", lambda: 123, raising=False)
    monkeypatch.setattr(api, "_duplicate", duplicate, raising=False)
    assert api.duplicate_reference(33) == 44


def test_nt_open_uses_counted_single_leaf_read_only_and_never_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = native._WindowsReadApi.__new__(native._WindowsReadApi)
    raw = "fixture-β.db".encode("utf-16-le")

    def nt_open(output, access, attributes, status, share, options):
        del status
        attrs = ctypes.cast(attributes, ctypes.POINTER(native._ObjectAttributes)).contents
        name = attrs.object_name.contents
        assert attrs.root_directory == 11
        assert name.length == len(raw) and name.maximum_length == len(raw) + 2
        assert ctypes.string_at(name.buffer, len(raw) + 2) == raw + b"\0\0"
        assert attrs.attributes == 0x40 and attrs.security_descriptor is None
        assert access == 0x100081 and share == 0x03 and options == 0x00200060
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = 22
        return 0

    monkeypatch.setattr(api, "_nt_open", nt_open, raising=False)
    assert api.open_relative(11, raw) == 22


@pytest.mark.skipif(os.name == "nt", reason="non-Windows boundary")
def test_non_windows_runtime_is_unchanged() -> None:
    with pytest.raises(OSError, match="is unavailable"):
        with _witness_open():
            pytest.fail("unsupported backend ran")
