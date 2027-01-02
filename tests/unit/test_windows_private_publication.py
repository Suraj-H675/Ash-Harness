"""Fixed native rename ABI and private create-only qualification."""

import ctypes

import pytest

from ash.safety.windows_publication_worker import _RenameInformation, _rename_buffer, _status_exit


def test_publication_rename_buffer_uses_same_directory_no_replace():
    buffer, size = _rename_buffer("module.py")
    info = _RenameInformation.from_buffer(buffer)
    assert info.replace == 0 and info.root is None
    assert info.name_length == len("module.py".encode("utf-16-le"))
    assert size == ctypes.sizeof(_RenameInformation) + info.name_length
    assert buffer.raw[_RenameInformation.name.offset:_RenameInformation.name.offset + info.name_length] == "module.py".encode("utf-16-le")


@pytest.mark.parametrize("leaf", ["../outside", "a/b", "a\\b", "a:stream", "NUL", "COM1.txt", ".", "..", "end."])
def test_publication_rename_rejects_non_simple_leaf(leaf):
    with pytest.raises(ValueError):
        _rename_buffer(leaf)


def test_publication_exit_distinguishes_terminal_status_from_uncertainty():
    assert _status_exit(0, None) == 0
    assert _status_exit(0xC0000035, 0xC0000035) == 3
    assert _status_exit(0xC0000035, 0x103) == 4
    assert _status_exit(0, 0x103) == 4
    assert _status_exit(0xC0000022, 0xC0000022) == 4
