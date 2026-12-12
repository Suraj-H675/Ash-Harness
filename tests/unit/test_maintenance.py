from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ash.cli import main
from ash.commands.reset import reset_local_state
from ash.core.session import SessionStore, get_db_connection


def test_session_retention_and_selective_reset(tmp_path, monkeypatch) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    old = store.create_session(str(tmp_path))
    recent = store.create_session(str(tmp_path))
    connection = get_db_connection(store.db_path)
    with connection:
        connection.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (
                (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(),
                old.session_id,
            ),
        )
    connection.close()
    assert store.cleanup_sessions(30, project_path=str(tmp_path)) == 1
    assert store.load_session(recent.session_id).session_id == recent.session_id

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    (home / ".ash").mkdir(parents=True)
    (home / ".ash" / ".env").write_text("SECRET=value")
    removed = reset_local_state(
        config=True, sessions=False, cache=False, confirmed=True
    )
    assert home / ".ash" / ".env" in removed
    assert not (home / ".ash" / ".env").exists()


def test_reset_rejects_symlinked_ash_state_directory(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    victim = outside / ".env"
    victim.write_text("KEEP=value\n", encoding="utf-8")
    try:
        (home / ".ash").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    monkeypatch.setenv("HOME", str(home))

    with pytest.raises(ValueError, match="symlinked Ash state directory"):
        reset_local_state(config=True, sessions=False, cache=False, confirmed=True)

    assert victim.read_text(encoding="utf-8") == "KEEP=value\n"


def test_reset_rejects_state_root_swapped_after_initial_validation(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    state = home / ".ash"
    (state / "db").mkdir(parents=True)
    (state / "db" / "local.txt").write_text("local\n", encoding="utf-8")
    outside = tmp_path / "outside"
    victim = outside / "db"
    victim.mkdir(parents=True)
    sentinel = victim / "sentinel.txt"
    sentinel.write_text("DO NOT DELETE\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    real_is_symlink = type(state).is_symlink
    swapped = False

    def is_symlink_then_swap(path):
        nonlocal swapped
        result = real_is_symlink(path)
        if path == state and not swapped:
            swapped = True
            state.rename(home / ".ash-real")
            try:
                state.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                pytest.skip(f"symlink creation is unavailable: {exc}")
        return result

    monkeypatch.setattr(type(state), "is_symlink", is_symlink_then_swap)

    with pytest.raises((OSError, ValueError)):
        reset_local_state(config=False, sessions=True, cache=False, confirmed=True)

    assert swapped is True
    assert sentinel.read_text(encoding="utf-8") == "DO NOT DELETE\n"


@pytest.mark.parametrize("response", [EOFError, KeyboardInterrupt])
def test_reset_cli_handles_closed_input_and_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    response: type[BaseException],
) -> None:
    home = tmp_path / "home"
    sentinel = home / ".ash" / "cache" / "fixture.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"synthetic cache")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))

    def cancelled(prompt: str) -> str:
        assert prompt == "Remove the selected default-profile Ash state? [y/N] "
        raise response

    monkeypatch.setattr("builtins.input", cancelled)
    try:
        code = main(["reset", "--cache"])
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C escaped the confirmation prompt")
    assert code == (130 if response is KeyboardInterrupt else 2)
    output = capsys.readouterr()
    assert "Reset cancelled." in output.err
    assert "Traceback" not in output.out + output.err
    assert sentinel.read_bytes() == b"synthetic cache"


def test_reset_cli_reports_symlinked_state_without_traceback(
    tmp_path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    victim = outside / ".env"
    victim.write_text("KEEP=value\n", encoding="utf-8")
    try:
        (home / ".ash").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    monkeypatch.setenv("HOME", str(home))

    assert main(["reset", "--config", "--yes"]) == 2

    captured = capsys.readouterr()
    assert "symlinked Ash state directory" in captured.err
    assert "Traceback" not in captured.err
    assert victim.read_text(encoding="utf-8") == "KEEP=value\n"
