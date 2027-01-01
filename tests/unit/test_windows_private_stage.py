"""Real native NTFS private staging, never workspace publication."""

from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import PureWindowsPath

import pytest

from ash.safety import windows_private_file as private
from ash.safety.windows_anchored_read import _bind

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows private staging")


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("descriptor", ctypes.c_void_p),
        ("inherit_handle", ctypes.c_int32),
    ]


@pytest.fixture
def private_directory(tmp_path):
    """Create only a synthetic directory with the exact owner/System ACL."""
    api = private._windows_private_api()
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True, winmode=0x800)
    create_dir = _bind(
        kernel, "CreateDirectoryW", ctypes.c_int32, ctypes.c_wchar_p,
        ctypes.POINTER(_SecurityAttributes),
    )
    create_file = _bind(
        kernel, "CreateFileW", ctypes.c_void_p, ctypes.c_wchar_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    )
    directory = tmp_path / "private-stage"
    with api.private_security() as security:
        sid_text = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        try:
            api._require_success(api._sid_text(security.user, ctypes.byref(sid_text)))
            sid = ctypes.wstring_at(sid_text)
            sddl = f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})"
            api._require_success(
                api._text_sd(sddl, 1, ctypes.byref(descriptor), None)
            )
            attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, 0)
            api._require_success(create_dir(str(directory), ctypes.byref(attrs)))
        finally:
            if descriptor.value:
                api._local_free(descriptor)
            if sid_text.value:
                api._local_free(sid_text)
    handle = create_file(
        str(directory), 0x00120089, 3, None, 3, 0x02200000, None
    )
    assert handle and handle != ctypes.c_void_p(-1).value
    try:
        identity = api.storage.info(handle).identity
        expected = PureWindowsPath(directory)
        private.verify_private_windows_database_directory(
            handle, directory_identity=identity, expected_path=expected
        )
        yield directory, handle, identity, expected
    finally:
        api.storage.close(handle)


def test_stage_private_bytes_creates_verified_exact_content(private_directory):
    directory, handle, identity, expected = private_directory
    payload = bytes(range(256)) * 8193
    result = private.stage_private_windows_bytes(
        handle, "staged.bin", payload, directory_identity=identity,
        expected_parent_path=expected,
    )
    actual = directory / "staged.bin"
    assert result.size == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.identity.volume_serial_number == identity.volume_serial_number
    assert result.identity != identity
    assert actual.read_bytes() == payload
    assert result.identity.file_id == actual.stat().st_ino.to_bytes(16, "little")

    with pytest.raises(FileExistsError):
        private.stage_private_windows_bytes(
            handle, "staged.bin", b"do not overwrite", directory_identity=identity,
            expected_parent_path=expected,
        )
    assert actual.read_bytes() == payload


def test_stage_private_bytes_preflight_has_no_effect(private_directory):
    directory, handle, identity, expected = private_directory
    with pytest.raises(ValueError, match="exceeds"):
        private.stage_private_windows_bytes(
            handle, "large.bin", b"x" * (16 * 1024 * 1024 + 1),
            directory_identity=identity, expected_parent_path=expected,
        )
    with pytest.raises(ValueError):
        private.stage_private_windows_bytes(
            handle, "bad:stream", b"x", directory_identity=identity,
            expected_parent_path=expected,
        )
    with pytest.raises(TypeError, match="immutable bytes"):
        private.stage_private_windows_bytes(
            handle, "mutable.bin", bytearray(b"x"), directory_identity=identity,
            expected_parent_path=expected,
        )
    with pytest.raises(OSError, match="parent path"):
        private.stage_private_windows_bytes(
            handle, "wrong-parent.bin", b"x", directory_identity=identity,
            expected_parent_path=expected.with_name("different-parent"),
        )
    assert list(directory.iterdir()) == []


def test_stage_refuses_actual_unprotected_directory_before_creating(private_directory):
    from ash.safety import windows_workspace_read as workspace_read

    directory, _, _, _ = private_directory
    inherited = directory / "unprotected"
    inherited.mkdir()
    api = workspace_read._workspace_read_api()
    child = api._create(str(inherited), 0x00120089, 3, None, 3, 0x02200000, None)
    assert child and child != workspace_read._INVALID_HANDLE
    try:
        identity = api.info(child).identity
        with pytest.raises(OSError, match="owner or ACL"):
            private.stage_private_windows_bytes(
                child, "must-not-exist.bin", b"data",
                directory_identity=identity, expected_parent_path=PureWindowsPath(inherited),
            )
        assert list(inherited.iterdir()) == []
    finally:
        api.close(child)


def test_empty_stage_has_exact_eof_and_hash(private_directory):
    directory, handle, identity, expected = private_directory
    result = private.stage_private_windows_bytes(
        handle, "empty.bin", b"", directory_identity=identity,
        expected_parent_path=expected,
    )
    assert result.size == 0 and result.sha256 == hashlib.sha256(b"").hexdigest()
    assert (directory / "empty.bin").read_bytes() == b""


@pytest.mark.parametrize("failure", ["zero-write", "partial-write", "flush", "readback", "close"])
def test_stage_failure_never_acknowledges_or_deletes_artifact(private_directory, monkeypatch, failure):
    directory, handle, identity, expected = private_directory
    api = private._windows_private_api()
    payload = b"x" * (1024 * 1024 + 17)
    actual = directory / "uncertain.bin"
    if failure in {"zero-write", "partial-write"}:
        original = api._write
        attempts = 0

        def fail_write(handle, buffer, size, count, overlapped):
            nonlocal attempts
            attempts += 1
            if failure == "zero-write":
                return 1
            if attempts == 2:
                raise OSError("injected partial-write failure")
            return original(handle, buffer, size, count, overlapped)

        monkeypatch.setattr(api, "_write", fail_write)
    elif failure == "flush":
        def fail_flush(handle):
            raise OSError("injected flush failure")

        monkeypatch.setattr(api, "_flush", fail_flush)
    elif failure == "readback":
        original = api._read

        def changed_read(handle, buffer, size, count, overlapped):
            result = original(handle, buffer, size, count, overlapped)
            if result and ctypes.cast(count, ctypes.POINTER(ctypes.c_uint32)).contents.value:
                buffer[0] = b"z"
            return result

        monkeypatch.setattr(api, "_read", changed_read)
    else:
        original = api._close_open_slot

        def fail_after_close(slot, *, primary):
            original(slot, primary=primary)
            raise OSError("injected close failure after actual owner closed")

        monkeypatch.setattr(api, "_close_open_slot", fail_after_close)
    with pytest.raises(private.WindowsPrivateStagingUncertain, match="artifact may remain"):
        private.stage_private_windows_bytes(
            handle, actual.name, payload, directory_identity=identity,
            expected_parent_path=expected,
        )
    # All owned handles were closed. The exact observed artifact is retained.
    expected_size = 0 if failure == "zero-write" else (
        1024 * 1024 if failure == "partial-write" else len(payload)
    )
    assert actual.read_bytes() == payload[:expected_size]


def test_stage_interruption_preserves_original_and_notes_possible_artifact(
    private_directory, monkeypatch
):
    directory, handle, identity, expected = private_directory
    api = private._windows_private_api()
    interruption = KeyboardInterrupt("synthetic interruption")
    original = api._write

    def interrupt_after_write(handle, buffer, size, count, overlapped):
        assert original(handle, buffer, size, count, overlapped)
        raise interruption

    monkeypatch.setattr(api, "_write", interrupt_after_write)
    with pytest.raises(KeyboardInterrupt) as caught:
        private.stage_private_windows_bytes(
            handle, "interrupted.bin", b"partial", directory_identity=identity,
            expected_parent_path=expected,
        )
    assert caught.value is interruption
    assert any("artifact may remain" in note for note in caught.value.__notes__)
    assert (directory / "interrupted.bin").read_bytes() == b"partial"
