from __future__ import annotations

import codecs
import os
import re
import select
import shutil
import subprocess
import sys
import time
import json
import struct
from pathlib import Path

import pyte
import pytest

if os.name != "nt":
    import pty


def _plain_terminal_output(raw: bytes) -> bytes:
    return re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", raw).replace(
        b"\r\n", b"\n"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize(
    ("columns", "footer"),
    [
        (24, "Up/Down  Esc close"),
        (30, "Up/Down  Enter/Esc close"),
        (40, "Up/Down move  Enter/Esc/Ctrl-C close"),
    ],
)
def test_help_overlay_renders_and_closes_in_six_row_pty(
    columns: int, footer: str
) -> None:
    import fcntl
    import termios

    code = """
import asyncio
from ash.ui.help_overlay import HelpOverlay

async def main():
    await HelpOverlay().run()

asyncio.run(main())
"""
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 6, columns, 0, 0))
    environment = os.environ.copy()
    environment["TERM"] = "xterm-256color"
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(columns=columns, lines=6)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()
    visible_screen = ""
    sent_escape = False
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                stream.feed(decoder.decode(chunk))
            visible_screen = "\n".join(screen.display)
            if all(
                text in visible_screen
                for text in (
                    "Slash commands",
                    "Search",
                    "/help",
                    "/help [query]",
                    footer,
                )
            ):
                assert "Window too small" not in visible_screen
                os.write(master_fd, b"\x1b")
                sent_escape = True
                break
        assert sent_escape, visible_screen
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    assert process.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize(("columns", "rows"), [(80, 24), (24, 6)])
def test_session_picker_keeps_selection_visible_and_recovers_empty_search(
    tmp_path: Path, columns: int, rows: int
) -> None:
    import fcntl
    import termios

    code = """
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from ash.core.session import SessionPreviewMessage, SessionSummary
from ash.ui.session_picker import SessionPicker

async def main():
    now = datetime.now(timezone.utc)
    sessions = [
        SessionSummary(
            session_id=f"session-{i:02}", project_path="/fixture",
            title=f"Task {i:02} parser work", created_at=now, updated_at=now,
            message_count=4, model="fixture/model",
        ) for i in range(12)
    ]
    selected = await SessionPicker(
        sessions, no_color=True,
        load_preview=lambda _: (
            SessionPreviewMessage(role="assistant", content="Parser fix verified"),
        ),
    ).run()
    Path(sys.argv[1]).write_text(json.dumps(selected))

asyncio.run(main())
"""
    root = Path(__file__).parents[2]
    result = tmp_path / "selected.json"
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(result)],
        stdin=slave, stdout=slave, stderr=slave, cwd=root,
        env={
            "PATH": os.defpath, "HOME": str(tmp_path),
            "PYTHONPATH": str(root / "src"), "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "TERM": "xterm-256color",
            "NO_COLOR": "1",
        },
        close_fds=True,
    )
    os.close(slave)
    screen = pyte.Screen(columns=columns, lines=rows)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()

    def wait_for(*markers: str) -> str:
        deadline = time.monotonic() + 8
        visible = ""
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                stream.feed(decoder.decode(chunk))
            visible = "\n".join(screen.display)
            if all(marker in visible for marker in markers):
                return visible
            if process.poll() is not None:
                break
        pytest.fail(f"Session picker did not render {markers!r}: {visible!r}")

    try:
        wait_for("Resume session", "> Task 00", "Task 01", "Esc")
        os.write(master, b"\x1b[A")
        wait_for("> Task 11")
        os.write(master, b"\x00")
        preview = wait_for("> Task 11", "Excerpt:", "verified")
        assert "Window too small" not in preview
        os.write(master, b"zz-no-match")
        wait_for("No matching sessions")
        os.write(master, b"\r")
        # Recover in the same picker, not a newly opened session.
        os.write(master, b"\x15Task 03")
        wait_for("> Task 03")
        assert not result.exists()
        os.write(master, b"\r")
        assert process.wait(timeout=5) == 0
        assert json.loads(result.read_text()) == "session-03"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize(("columns", "rows"), [(80, 24), (40, 12)])
def test_coding_turn_lifecycle_is_readable_in_prompt_pty(
    tmp_path: Path,
    columns: int,
    rows: int,
) -> None:
    import fcntl
    import termios

    root = Path(__file__).parents[2]
    home = tmp_path / "home"
    home.mkdir()
    history_path = json.dumps(str(tmp_path / "history"))
    code = r"""
import asyncio
from pathlib import Path

from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI
from ash.ui.transcript import Transcript

async def main():
    transcript = Transcript()
    ui = TerminalUI(no_color=True, reduced_motion=True, transcript=transcript)
    prompt = PromptInput(
        history_path=Path(__HISTORY__),
        status_provider=lambda: "fixture · no model request",
        transcript=transcript,
        no_color=True,
        reduced_motion=True,
    )
    ui.bind_prompt_surface(prompt.invalidate, prompt.write_terminal, prompt.aclose)
    try:
        ui.record_user_input(await prompt.read())
        with ui.begin_turn():
            ui.emit_event({"type": "tool.started", "tool": "read_file", "call_id": "inspect"})
            ui.emit_event({"type": "tool.output", "tool": "read_file", "call_id": "inspect", "delta": "Existing parser accepts this input."})
            ui.emit_event({"type": "tool.completed", "tool": "read_file", "call_id": "inspect", "success": True, "dispatched": True, "ambiguous": False, "replayed": False, "truncated": False})
            ui.emit_event({"type": "tool.started", "tool": "replace_file_content", "call_id": "edit"})
            ui.emit_event({"type": "tool.output", "tool": "replace_file_content", "call_id": "edit", "delta": "Edit applied."})
            ui.emit_event({"type": "tool.completed", "tool": "replace_file_content", "call_id": "edit", "success": True, "dispatched": True, "ambiguous": False, "replayed": False, "truncated": False})
            ui.emit_event({"type": "tool.started", "tool": "run_command", "call_id": "test-ok"})
            ui.emit_event({"type": "tool.output", "tool": "run_command", "call_id": "test-ok", "stream": "stdout", "delta": "3 passed in 0.12s"})
            ui.emit_event({"type": "tool.completed", "tool": "run_command", "call_id": "test-ok", "success": True, "exit_code": 0, "dispatched": True, "ambiguous": False, "replayed": False, "truncated": False})
            ui.emit_event({"type": "tool.started", "tool": "run_command", "call_id": "test-fail"})
            ui.emit_event({"type": "tool.output", "tool": "run_command", "call_id": "test-fail", "stream": "stderr", "delta": "1 failed; later output omitted."})
            ui.emit_event({"type": "tool.completed", "tool": "run_command", "call_id": "test-fail", "success": False, "exit_code": 1, "dispatched": True, "ambiguous": False, "replayed": False, "truncated": True})
            ui.emit_event({"type": "tool.skipped", "tool": "write_file", "call_id": "skip", "success": False, "dispatched": False, "ambiguous": False, "replayed": False, "truncated": False})
            ui.emit_event({"type": "tool.error", "tool": "background_process", "call_id": "unknown", "success": False, "dispatched": True, "ambiguous": True, "replayed": False, "truncated": False})
            ui.emit_event({"type": "turn.cancelled", "iterations": 1, "usage": {"prompt_tokens": 20, "completion_tokens": 4}})
            ui.write_status("An external outcome remains unknown. Inspect /recovery before retrying.", error=True)
        ui.finalize_turn()

        ui.emit_event({"type": "turn.started"})
        with ui.begin_turn():
            ui.print_token("Fixture final result: the command exited 1 and output was truncated. Recovery review is required before retrying.")
            ui.emit_event({"type": "turn.completed", "stop_reason": "completed"})
        ui.finalize_turn()
        await prompt.read()
    finally:
        await prompt.aclose()

asyncio.run(main())
""".replace("__HISTORY__", history_path)
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(
        slave_fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", rows, columns, 0, 0),
    )
    environment = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(root / "src"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TERM": "xterm-256color",
        "NO_COLOR": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=root,
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(columns=columns, lines=rows)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()

    def pump(seconds: float = 0.05) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.02)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    return
                if not chunk:
                    return
                stream.feed(decoder.decode(chunk))

    def wait_for(*markers: str, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
        visible = ""
        while time.monotonic() < deadline:
            pump()
            visible = "\n".join(screen.display)
            if all(marker in visible for marker in markers):
                return visible
            if process.poll() is not None:
                break
        pytest.fail(
            f"prompt did not render {markers}: {visible!r}; exit={process.poll()}"
        )

    try:
        wait_for("›")
        os.write(master_fd, b"Review the failing command after editing the parser\r")
        visible = wait_for("Fixture final result:", "›")
        if columns >= 80:
            for marker in (
                "Read file  Completed",
                "Edit file  Completed",
                "Run command  Completed · exit code 0",
                "Run command  Failed · dispatched · exit code 1 · output truncated",
                "Write file  Skipped · not dispatched",
                "Outcome unknown",
                "Inspect /recovery",
            ):
                assert marker in visible
        else:
            os.write(master_fd, b"\x1b[5~")
            failed_page = wait_for("↓ latest", "Outcome unknown")
            assert "output truncated" in failed_page
            assert "Skipped" in failed_page
            os.write(master_fd, b"\x1b[5~")
            success_page = wait_for("Run command  Completed · exit code 0")
            assert "3 passed in 0.12s" in success_page
            os.write(master_fd, b"\x1b[5~")
            inspect_page = wait_for("Read file  Completed")
            assert "Review the failing command" in inspect_page
        os.write(master_fd, b"/exit\r")
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_real_repl_help_returns_to_clean_composer_in_six_row_pty(tmp_path: Path) -> None:
    import fcntl
    import termios

    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    environment = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
        "ASH_DB_DIRECTORY": str(tmp_path / "db"),
        "ASH_MODEL": "lmstudio/local-model",
        "TERM": "xterm-256color",
        "NO_COLOR": "1",
    }
    trust = subprocess.run(
        [sys.executable, "-m", "ash", "trust", "remove", str(workspace)],
        cwd=workspace, env=environment, capture_output=True, timeout=12,
    )
    assert trust.returncode == 0, trust.stderr

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 6, 40, 0, 0))
    process = subprocess.Popen(
        [sys.executable, "-m", "ash"], cwd=workspace, env=environment,
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(columns=40, lines=6)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()

    def wait_for(*markers: str, timeout: float = 12) -> str:
        deadline = time.monotonic() + timeout
        visible = ""
        while time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                stream.feed(decoder.decode(chunk))
            visible = "\n".join(screen.display)
            if all(marker in visible for marker in markers):
                return visible
            if process.poll() is not None:
                break
        pytest.fail(f"real REPL did not render {markers}: {visible!r}; exit={process.poll()}")

    try:
        wait_for("Ready", "local-model")
        os.write(master_fd, b"/help\r")
        wait_for("Slash commands", "Enter/Esc/Ctrl-C close")
        os.write(master_fd, b"\x1b")
        visible = wait_for("Ready", "local-model")
        assert "Slash commands" not in visible
        # No autocomplete popup should cover the returned empty composer.
        assert "/status" not in visible
        assert "Show available commands" not in visible
        os.write(master_fd, b"/exit\r")
        process.wait(timeout=5)
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize(("columns", "rows"), [(80, 24), (120, 35), (32, 8)])
def test_model_picker_keeps_context_and_composer_in_the_live_pty(
    tmp_path: Path,
    columns: int,
    rows: int,
) -> None:
    import fcntl
    import termios

    result_path = tmp_path / "model-picker-result.json"
    cancelled_path = tmp_path / "model-picker-cancelled.json"
    code = r"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import ash.cli as cli
from ash.cli import _interactive_model_picker
from ash.config import AshConfig
from ash.ui.output import ReplPrinter
from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI
from ash.ui.transcript import Transcript


async def discover(_config):
    await asyncio.sleep(0.4)
    return ["lmstudio/second-added", "lmstudio/second-model"]


async def main():
    config = AshConfig(model="lmstudio/current-model", no_color=True)
    cli._model_catalog = lambda *_args: [
        "lmstudio/current-model",
        "lmstudio/second-model",
    ]
    cli._discover_live_model_catalog = discover
    transcript = Transcript()
    transcript.append(
        "assistant",
        "PRIOR_CONTEXT: ready.",
    )
    prompt = PromptInput(
        history_path=Path("__HISTORY__"),
        status_provider=lambda: config.model,
        transcript=transcript,
        no_color=True,
        reduced_motion=True,
    )
    ui = TerminalUI(no_color=True, transcript=transcript)
    ui.bind_prompt_surface(prompt.invalidate, prompt.write_terminal, prompt.aclose)
    try:
        command = await prompt.read()
        if command != "/model":
            raise AssertionError(f"unexpected command {command!r}")
        loop = SimpleNamespace(
            _config=config,
            switch_model=lambda model: setattr(config, "model", model),
        )
        await _interactive_model_picker(
            config,
            loop,
            prompt,
            ReplPrinter(ui.write_output),
        )
        Path("__CANCELLED__").write_text(
            json.dumps({"command": command, "model": config.model}),
            encoding="utf-8",
        )
        second_command = await prompt.read()
        if second_command != "/model":
            raise AssertionError(f"unexpected command {second_command!r}")
        await _interactive_model_picker(
            config,
            loop,
            prompt,
            ReplPrinter(ui.write_output),
        )
        submitted = await prompt.read()
        Path("__RESULT__").write_text(
            json.dumps(
                {
                    "command": command,
                    "second_command": second_command,
                    "model": config.model,
                    "next": submitted,
                }
            ),
            encoding="utf-8",
        )
    finally:
        await prompt.aclose()


asyncio.run(main())
""".replace("__HISTORY__", str(tmp_path / "history")).replace(
        "__RESULT__", str(result_path)
).replace("__CANCELLED__", str(cancelled_path))
    root = Path(__file__).parents[2]
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(
        slave_fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", rows, columns, 0, 0),
    )
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(root / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=root,
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(columns=columns, lines=rows)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()
    raw = bytearray()

    def wait_for(*markers: str, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
        visible = ""
        while time.monotonic() < deadline:
            visible = "\n".join(screen.display)
            if all(marker in visible for marker in markers):
                return visible
            if process.poll() is not None:
                break
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
        pytest.fail(
            f"model picker did not render {markers}: {visible!r}; "
            f"exit={process.poll()}"
        )

    try:
        before_markers = ["PRIOR_CONTEXT"]
        if columns >= 80:
            before_markers.append("lmstudio/current-model")
        before_markers.append("›")
        before = wait_for(*before_markers)
        assert "›" in before, before
        os.write(master_fd, b"/model\r")
        picker = wait_for("Switch model", "Filter", "current")
        alternate_on_before = raw.count(b"\x1b[?1049h")
        assert "PRIOR_CONTEXT" in picker, picker
        assert " …" in picker, picker
        assert "second-model" in picker
        if columns >= 80:
            assert "> current-model" in picker
        os.write(master_fd, b"\x03")
        deadline = time.monotonic() + 10
        while not cancelled_path.exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
        assert cancelled_path.exists(), "Ctrl-C did not return from the picker"
        assert json.loads(cancelled_path.read_text(encoding="utf-8")) == {
            "command": "/model",
            "model": "lmstudio/current-model",
        }
        returned = wait_for("›")
        assert "Switch model" not in returned
        os.write(master_fd, b"/model\r")
        picker = wait_for("Switch model", "Filter", "current")
        os.write(master_fd, b"second")
        final_rows = rows
        if columns == 32 and rows == 8:
            fcntl.ioctl(
                master_fd,
                termios.TIOCSWINSZ,
                struct.pack("HHHH", 24, 80, 0, 0),
            )
            screen.resize(lines=24, columns=80)
            final_rows = 24
        refreshed = wait_for(
            "second-added",
            "second-model",
            "2 live models",
            "Ctrl-C cancel",
        )
        assert "PRIOR_CONTEXT" in refreshed, refreshed
        selected_rows = [
            line.strip()
            for line in refreshed.splitlines()
            if line.lstrip().startswith(">")
        ]
        assert any("second-model" in line for line in selected_rows), refreshed
        os.write(master_fd, b"\x1b")
        cleared = wait_for("Switch model", "current-model", "second-added")
        assert "PRIOR_CONTEXT" in cleared, cleared
        os.write(master_fd, b"\x1b[A\r")
        # A terminal write can contain the confirmation before the rest of
        # the new frame. Wait for the completed input state, not just output.
        restored = wait_for("Switched to", "second-added", "›")
        assert screen.display[-2].lstrip().startswith("›"), restored
        assert restored.count("Switched to") == 1
        if final_rows >= 24:
            assert "PRIOR_CONTEXT" in restored
        assert "Switch model" not in restored
        assert raw.count(b"\x1b[?1049h") == alternate_on_before
        os.write(master_fd, b"next\r")
        deadline = time.monotonic() + 10
        while not result_path.exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
        assert result_path.exists(), "composer did not accept the next input"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result == {
            "command": "/model",
            "second_command": "/model",
            "model": "lmstudio/second-added",
            "next": "next",
        }
        process.wait(timeout=5)
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize(("columns", "rows"), [(80, 24), (24, 6)])
def test_effort_and_permission_choices_share_the_compact_live_picker(
    tmp_path: Path, columns: int, rows: int,
) -> None:
    import fcntl
    import termios

    result_path = tmp_path / "choice-result.json"
    code = r"""
import asyncio
import json
from pathlib import Path

from ash.ui.inline_surface import PromptChoice
from ash.ui.prompt import PromptInput
from ash.ui.transcript import Transcript


async def main():
    transcript = Transcript()
    transcript.append("assistant", "TASK_CONTEXT: request is ready.")
    prompt = PromptInput(
        history_path=Path("__HISTORY__"),
        transcript=transcript,
        no_color=True,
        reduced_motion=True,
    )
    try:
        effort = await prompt.choose(
            "Reasoning effort",
            (
                PromptChoice("low", "Low", "Use less reasoning."),
                PromptChoice("high", "High", "Use more reasoning."),
            ),
            default_value="high",
        )
        approval = await prompt.choose(
            "write_file permission",
            (
                PromptChoice("y", "Allow once", "Approve this request."),
                PromptChoice("s", "Allow scope", "Matching scope only."),
                PromptChoice("n", "Deny", "Reject this request."),
                PromptChoice("f", "Deny + feedback", "Reject and guide Ash."),
                PromptChoice("more", "More options", "Project/session rules."),
            ),
            default_value="n",
            context="Path: sample.txt\nEffect: replace file contents",
            dismiss_label="deny",
        )
        following_input = await prompt.read()
        Path("__RESULT__").write_text(
            json.dumps(
                {
                    "effort": effort,
                    "approval": approval,
                    "next": following_input,
                }
            ),
            encoding="utf-8",
        )
    finally:
        await prompt.aclose()


asyncio.run(main())
""".replace("__HISTORY__", str(tmp_path / "history")).replace(
        "__RESULT__", str(result_path)
    )
    root = Path(__file__).parents[2]
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(root / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=root,
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(columns=columns, lines=rows)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()
    raw = bytearray()

    def wait_for(*markers: str, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
        visible = ""
        while time.monotonic() < deadline:
            visible = "\n".join(screen.display)
            if all(marker in visible for marker in markers):
                return visible
            if process.poll() is not None:
                break
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
        pytest.fail(
            f"choice picker did not render {markers}: {visible!r}; "
            f"exit={process.poll()}"
        )

    try:
        effort = wait_for("Reasoning effort", "> High")
        assert "Filter" not in effort
        assert "Esc deny" not in effort
        if rows >= 24:
            assert "TASK_CONTEXT" in effort
            assert "Esc cancel" in effort
        alternate_on_before = raw.count(b"\x1b[?1049h")
        os.write(master_fd, b"\x1b[A")
        wait_for("> Low")
        os.write(master_fd, b"\r")

        approval = wait_for("write_file permission", "> Deny")
        assert "Filter" not in approval
        if rows >= 24:
            assert "TASK_CONTEXT" in approval
            assert "sample.txt" in approval
            assert "Esc deny" in approval
        assert "> Allow once" not in approval
        assert "Deny current" not in approval
        os.write(master_fd, b"\x1b[A")
        wait_for("> Allow scope")
        os.write(master_fd, b"\x1b[A")
        wait_for("> Allow once")
        os.write(master_fd, b"\r")
        restored = wait_for("›")
        assert "write_file permission" not in restored
        assert raw.count(b"\x1b[?1049h") == alternate_on_before
        os.write(master_fd, b"continue\r")

        deadline = time.monotonic() + 10
        while not result_path.exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                stream.feed(decoder.decode(chunk))
        assert result_path.exists(), "composer did not accept the following input"
        assert json.loads(result_path.read_text(encoding="utf-8")) == {
            "effort": "low",
            "approval": "y",
            "next": "continue",
        }
        process.wait(timeout=5)
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_fullscreen_prompt_limits_mouse_modes_and_restores_terminal(
    tmp_path: Path,
) -> None:
    import fcntl
    import termios

    code = """
import asyncio
from pathlib import Path
from ash.ui.prompt import PromptInput

async def main():
    prompt = PromptInput(history_path=Path(%r))
    try:
        prompt.clear_visible_screen()
        value = await prompt.read("native> ")
    finally:
        await prompt.aclose()
    print("ASH_RESULT=" + value, flush=True)

asyncio.run(main())
""" % str(tmp_path / "history")
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    environment = os.environ.copy()
    environment.pop("NO_COLOR", None)
    environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    screen = pyte.Screen(columns=80, lines=24)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()
    sent_draft = False
    draft_visible = False
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
                stream.feed(decoder.decode(chunk))
            composer_lines = [line for line in screen.display if "›" in line]
            if not sent_draft and composer_lines:
                os.write(master_fd, b"hello")
                sent_draft = True
            if sent_draft and any("hello" in line for line in composer_lines):
                draft_visible = True
                assert any("›" in line and "hello" in line for line in composer_lines)
                os.write(master_fd, b"\r")
                break
            if b"ASH_RESULT=hello" in captured:
                break
        assert sent_draft and draft_visible, screen.display
        while time.monotonic() < deadline and b"ASH_RESULT=hello" not in captured:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
                stream.feed(decoder.decode(chunk))
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    assert b"ASH_RESULT=hello" in raw
    assert b"\x1b[3J" not in raw
    assert b"\x1b[?1049h" in raw
    assert b"\x1b[?1049l" in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    for sequence in (
        b"\x1b[?1002h",
        b"\x1b[?1003h",
        b"\x1b[?1015h",
    ):
        assert sequence not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_pty_wheel_scrolls_history_without_changing_composer_or_prompt_history(
    tmp_path: Path,
) -> None:
    code = r"""
import asyncio
import json
from pathlib import Path
from ash.ui.prompt import PromptInput
from ash.ui.transcript import Transcript

async def main():
    transcript = Transcript()
    for index in range(40):
        transcript.append("user", f"question {index}", title="you")
        transcript.append("assistant", f"answer {index}", title="ash")
    prompt = PromptInput(
        history_path=Path("__HISTORY__"),
        status_provider=lambda: "pty-model · repo",
        context_provider=lambda: (50, 100),
        transcript=transcript,
    )
    surface = prompt._surface
    assert surface is not None
    history = surface.input_buffer.history
    history.append_string("previous prompt")
    pending = asyncio.create_task(prompt.read())
    await asyncio.sleep(0.15)

    def capture():
        screen = surface.application.renderer._last_screen
        assert screen is not None
        rows = {
            row: "".join(cell.char for _column, cell in sorted(cells.items())).rstrip()
            for row, cells in screen.data_buffer.items()
        }
        composer = next(row for row, value in rows.items() if "›" in value)
        status = next(row for row, value in rows.items() if "50%" in value)
        return {"rows": rows, "composer": composer, "status": status}

    before = capture()
    Path("__READY__").write_text("ready", encoding="utf-8")
    deadline = asyncio.get_running_loop().time() + 4
    while not surface.transcript_view.detached:
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("SGR wheel event did not detach transcript view")
        await asyncio.sleep(0.02)
    after = capture()
    Path("__STATES__").write_text(json.dumps({
        "before": before,
        "after": after,
        "input": surface.input_buffer.text,
        "history": history.get_strings(),
    }), encoding="utf-8")
    value = await pending
    await prompt.aclose()
    print("WHEEL_RESULT=" + value, flush=True)

asyncio.run(main())
""".replace("__HISTORY__", str(tmp_path / "history")).replace(
        "__READY__", str(tmp_path / "wheel-ready")
    ).replace("__STATES__", str(tmp_path / "wheel-states.json"))
    master_fd, slave_fd = pty.openpty()
    import fcntl
    import termios

    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 40, 0, 0))
    environment = os.environ.copy()
    environment["TERM"] = "xterm-256color"
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
            if (tmp_path / "wheel-ready").exists():
                os.write(master_fd, b"draft")
                time.sleep(0.1)
                os.write(master_fd, b"\x1b[<64;10;3M")
                break
        else:
            raise AssertionError(bytes(captured).decode("utf-8", errors="replace")[-3000:])

        deadline = time.monotonic() + 5
        while not (tmp_path / "wheel-states.json").exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        states = json.loads((tmp_path / "wheel-states.json").read_text())
        assert states["after"]["composer"] == states["before"]["composer"]
        assert states["after"]["status"] == states["before"]["status"]
        assert states["input"] == "draft"
        assert states["history"] == ["previous prompt"]
        os.write(master_fd, b"\r")
        deadline = time.monotonic() + 5
        while b"WHEEL_RESULT=draft" not in captured and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert b"WHEEL_RESULT=draft" in captured
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    assert b"\x1b[3J" not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_fullscreen_prompt_keeps_composer_at_bottom_after_live_resize(
    tmp_path: Path,
) -> None:
    import fcntl
    import termios

    ready_path = tmp_path / "resize-ready"
    state_path = tmp_path / "resize-state.json"
    code = r"""
import asyncio
import json
from pathlib import Path
from ash.ui.prompt import PromptInput

async def main():
    prompt = PromptInput(history_path=Path("__HISTORY__"), context_provider=lambda: (25, 100))
    surface = prompt._surface
    assert surface is not None
    pending = asyncio.create_task(prompt.read())
    await asyncio.sleep(0.15)

    def capture():
        size = surface.application.output.get_size()
        composer_info = surface.composer_input_window.render_info
        status_info = surface.status_window.render_info
        composer = None if composer_info is None else composer_info._y_offset
        status = None if status_info is None else status_info._y_offset
        return {
            "size": [size.rows, size.columns],
            "composer": composer,
            "status": status,
            "input": surface.input_buffer.text,
            "completion_open": surface.input_buffer.complete_state is not None,
        }

    before = capture()
    Path("__READY__").write_text("ready", encoding="utf-8")
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        after = capture()
        if (
            after["size"] != before["size"]
            and after["composer"] == after["size"][0] - 2
            and after["status"] == after["size"][0] - 1
        ):
            break
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("fullscreen layout did not settle at resized dimensions")
        await asyncio.sleep(0.05)
    Path("__STATES__").write_text(json.dumps({"before": before, "after": after}), encoding="utf-8")
    value = await pending
    await prompt.aclose()
    print("RESIZE_RESULT=" + value, flush=True)

asyncio.run(main())
""".replace("__HISTORY__", str(tmp_path / "resize-history")).replace(
        "__READY__", str(ready_path)
    ).replace("__STATES__", str(state_path))
    environment = os.environ.copy()
    environment["TERM"] = "xterm-256color"
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    pid, master_fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 14, 60, 0, 0))
        os.chdir(Path(__file__).parents[2])
        os.execvpe(sys.executable, [sys.executable, "-c", code], environment)
    captured = bytearray()
    child_status = None
    try:
        deadline = time.monotonic() + 5
        while not ready_path.exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert ready_path.exists(), bytes(captured).decode("utf-8", errors="replace")[-2000:]
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 8, 32, 0, 0))
        deadline = time.monotonic() + 6
        while not state_path.exists() and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert state_path.exists(), bytes(captured).decode("utf-8", errors="replace")[-2000:]
        states = json.loads(state_path.read_text())
        assert states["before"]["size"][0] == 14
        assert states["after"]["size"] == [8, 32]
        assert states["before"]["composer"] is not None, states
        assert states["before"]["status"] is not None, states
        assert states["before"]["composer"] == 12
        assert states["before"]["status"] == 13
        assert states["after"]["composer"] is not None, states
        assert states["after"]["status"] is not None, states
        assert states["after"]["composer"] == 6
        assert states["after"]["status"] == 7
        assert states["after"]["input"] == ""
        assert states["after"]["completion_open"] is False
        os.write(master_fd, b"ok\r")
        deadline = time.monotonic() + 5
        while b"RESIZE_RESULT=ok" not in captured and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert b"RESIZE_RESULT=ok" in captured
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            finished, child_status = os.waitpid(pid, os.WNOHANG)
            if finished:
                break
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert child_status is not None
    finally:
        if child_status is None:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        os.close(master_fd)

    raw = bytes(captured)
    assert b"\x1b[?1049h" in raw and b"\x1b[?1049l" in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    assert b"\x1b[3J" not in raw
    assert os.waitstatus_to_exitcode(child_status) == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_fullscreen_prompt_restores_terminal_after_interruption(
    tmp_path: Path,
) -> None:
    code = """
import asyncio
from pathlib import Path
from ash.ui.prompt import PromptInput

async def main():
    prompt = PromptInput(history_path=Path(%r))
    pending = asyncio.create_task(prompt.read())
    await asyncio.sleep(0.15)
    pending.cancel()
    try:
        await pending
    except asyncio.CancelledError:
        pass
    finally:
        await prompt.aclose()
    print("CANCELLED_CLEANLY", flush=True)

asyncio.run(main())
""" % str(tmp_path / "cancel-history")
    master_fd, slave_fd = pty.openpty()
    environment = os.environ.copy()
    environment["TERM"] = "xterm-256color"
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and b"CANCELLED_CLEANLY" not in captured:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    assert b"CANCELLED_CLEANLY" in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    assert b"\x1b[?1049h" in raw and b"\x1b[?1049l" in raw
    assert b"\x1b[3J" not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_repl_failure_restores_fullscreen_terminal_modes(tmp_path: Path) -> None:
    code = """
import asyncio
from pathlib import Path
import ash.cli as cli
from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI

class Loop:
    def __init__(self, ui):
        self.ui = ui

    async def start_session(self, session_id):
        return None

    async def aclose(self):
        return None

async def main():
    ui = TerminalUI()
    prompt = PromptInput(history_path=Path(%r))
    ui.bind_prompt_surface(prompt.invalidate, prompt.write_terminal, prompt.aclose)

    async def failed_repl(loop, config, sandbox_manager):
        del loop, config, sandbox_manager
        pending = asyncio.create_task(prompt.read())
        await asyncio.sleep(0.15)
        pending.cancel()
        try:
            await pending
        except asyncio.CancelledError:
            pass
        raise RuntimeError("injected REPL failure")

    cli._repl = failed_repl
    result = await cli._bootstrap_and_repl(Loop(ui), object(), object(), session_id=None)
    print(f"REPL_EXIT={result}", flush=True)

asyncio.run(main())
""" % str(tmp_path / "failure-history")
    master_fd, slave_fd = pty.openpty()
    environment = os.environ.copy()
    environment["TERM"] = "xterm-256color"
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and b"REPL_EXIT=" not in captured:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    assert b"REPL_EXIT=" in raw
    assert b"\x1b[?1049h" in raw and b"\x1b[?1049l" in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    assert b"\x1b[3J" not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_fullscreen_surface_renders_live_turn_with_wheel_mouse_modes(
    tmp_path: Path,
) -> None:
    code = """
import asyncio
from pathlib import Path
from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI

async def main():
    ui = TerminalUI()
    prompt = PromptInput(
        history_path=Path(%r),
        status_provider=lambda: "gpt-test · effort medium · ~/Ash-Harness",
        context_provider=lambda: (32_000, 64_000),
        thinking_provider=ui.prompt_thinking_view,
        transcript=ui.transcript,
    )
    ui.bind_prompt_surface(prompt.invalidate, prompt.write_terminal)
    ui.record_user_input("hello from user")
    with ui.begin_turn():
        async def stream_response():
            await asyncio.sleep(0.2)
            ui.print_thought("Inspecting the repository")
            ui.print_token("I found the issue ")
            await asyncio.sleep(0.2)
            ui.print_token("and I am applying the fix.")

        stream_task = asyncio.create_task(stream_response())
        value = await prompt.read("steer> ")
        await stream_task
        await prompt.aclose()
    ui.finalize_turn()
    ui.commit_completed_turn()
    print("HYBRID_RESULT=" + value, flush=True)

asyncio.run(main())
""" % str(tmp_path / "hybrid-history")
    master_fd, slave_fd = pty.openpty()
    environment = os.environ.copy()
    environment.pop("NO_COLOR", None)
    environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    sent = False
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
            if (
                not sent
                and b"I found the issue" in captured
                and b"and I am applying the fix." in captured
            ):
                os.write(master_fd, b"continue\r")
                sent = True
            if b"HYBRID_RESULT=continue" in captured:
                break
        assert sent, bytes(captured).decode("utf-8", errors="replace")[-3000:]
        assert b"HYBRID_RESULT=continue" in captured, bytes(captured).decode(
            "utf-8", errors="replace"
        )[-3000:]
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    plain = _plain_terminal_output(raw).decode("utf-8").replace("\r", "")
    assert b"HYBRID_RESULT=continue" in raw
    for marker in (
        b"hello from user",
        b"ASH",
        b"Inspecting the repository",
        b"I found the issue",
        b"and I am applying the fix.",
        b"gpt-test",
        b"effort medium",
        b"50%",
    ):
        assert marker in raw
    assert raw.index(b"hello from user") < raw.index(b"ASH")
    assert raw.index(b"ASH") < raw.index(b"I found the issue")
    assert raw.index(b"I found the issue") < raw.index(b"and I am applying the fix.")
    assert "> hello from user" in plain
    assert plain.index("> hello from user") < plain.index("ASH")
    assert plain.index("ASH") < plain.index("I found the issue")
    assert "gpt-test · effort medium · ~/Ash-Harness" in plain
    assert "50%" in plain
    assert b"YOU" not in raw
    assert b"\x1b[3J" not in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    for sequence in (b"\x1b[?1002h", b"\x1b[?1003h", b"\x1b[?1015h"):
        assert sequence not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_activity_dock_animates_and_collapses_on_a_narrow_real_pty(
    tmp_path: Path,
) -> None:
    import fcntl
    import termios

    ready_path = tmp_path / "dock-ready"
    states_path = tmp_path / "dock-states.json"
    code = r"""
import asyncio
import json
from pathlib import Path
from rich.console import Console
from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI

async def main():
    ui = TerminalUI(
        console=Console(force_terminal=True, color_system="truecolor", no_color=False),
    )
    prompt = PromptInput(
        history_path=Path("__HISTORY__"),
        status_provider=lambda: "gpt-test · effort medium · ~/Ash-Harness",
        context_provider=lambda: (32, 64),
        dock_provider=ui.prompt_dock_view,
        transcript=ui.transcript,
        no_color=False,
    )
    ui.bind_prompt_surface(prompt.invalidate, prompt.write_terminal)
    ui.record_user_input("123456789012345678901234567890🙂\nsecond line")
    snapshots = []
    surface = prompt._surface
    assert surface is not None

    def capture(name):
        screen = surface.application.renderer._last_screen
        assert screen is not None
        rows = []
        for y in range(12):
            cells = screen.data_buffer.get(y, {})
            rows.append("".join(cell.char for _x, cell in sorted(cells.items())).rstrip())
        snapshots.append({"name": name, "rows": rows})

    async def next_frame(name=None):
        # Redraws are throttled. Observe the next actual paint without
        # forcing a refresh or waiting for the expected text to appear.
        painted = asyncio.Event()

        def on_render(_app):
            painted.set()

        surface.application.after_render += on_render
        try:
            await asyncio.wait_for(painted.wait(), timeout=1)
        finally:
            surface.application.after_render -= on_render
        if name is not None:
            capture(name)

    with ui.begin_turn():
        pending = asyncio.create_task(prompt.read("steer> "))
        await next_frame()
        ui.emit_event({"type": "turn.started"})
        ui.emit_event({"type": "model.request.started", "operation_id": "r1"})
        await next_frame("thinking-a")
        # Keep sampling the animation on the clock, with no new events.
        await asyncio.sleep(0.5)
        capture("thinking-b")
        await asyncio.sleep(0.5)
        capture("thinking-c")
        ui.print_thought("checking the narrow terminal layout")
        await next_frame("reasoning-with-activity")
        ui.emit_event({"type": "model.request.completed", "operation_id": "r1"})
        await next_frame("reasoning-only")
        ui.emit_event({"type": "tool.requested", "tool": "read_file", "call_id": "f1"})
        ui.emit_event({"type": "tool.started", "tool": "read_file", "call_id": "f1"})
        await next_frame("inspecting")
        ui.emit_event({"type": "tool.output", "tool": "read_file", "call_id": "f1", "delta": "tool output\n"})
        await next_frame("tool-output-still-active")
        ui.emit_event({"type": "tool.completed", "tool": "read_file", "call_id": "f1", "success": True})
        await next_frame("tool-completed")
        ui.emit_event({"type": "turn.completed"})
        await next_frame("idle")
        Path("__READY__").write_text("ready", encoding="utf-8")
        value = await pending
    ui.finalize_turn()
    await prompt.aclose()
    Path("__STATES__").write_text(json.dumps(snapshots), encoding="utf-8")
    print("DOCK_RESULT=" + value, flush=True)

asyncio.run(main())
"""
    code = (
        code.replace("__HISTORY__", str(tmp_path / "history"))
        .replace("__READY__", str(ready_path))
        .replace("__STATES__", str(states_path))
    )
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 30, 0, 0))
    environment = os.environ.copy()
    environment.pop("NO_COLOR", None)
    environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path(__file__).parents[2],
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()
    deadline = time.monotonic() + 8
    sent = False
    try:
        while time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
            if ready_path.exists() and not sent:
                os.write(master_fd, b"done\r")
                sent = True
            if b"DOCK_RESULT=done" in captured:
                break
        assert sent, bytes(captured).decode("utf-8", errors="replace")[-3000:]
        assert b"DOCK_RESULT=done" in captured
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    states = {
        snapshot["name"]: snapshot["rows"]
        for snapshot in json.loads(states_path.read_text())
    }
    thinking_frames = [
        next(row for row in states[name] if row.startswith("Thinking"))
        for name in ("thinking-a", "thinking-b", "thinking-c")
    ]
    # Timer and PTY snapshots can straddle the same animation frame under load.
    assert len(set(thinking_frames)) >= 2
    assert any("Inspecting" in row for row in states["inspecting"])
    assert any("checking the n" in row for row in states["reasoning-with-activity"])
    assert any("Reasoning:" in row for row in states["reasoning-only"])
    assert any("Inspecting" in row for row in states["tool-output-still-active"])
    assert any("Reasoning:" in row for row in states["tool-completed"])
    active_composer_row = next(
        index for index, row in enumerate(states["inspecting"]) if "›" in row
    )
    idle_composer_row = next(
        index for index, row in enumerate(states["idle"]) if "›" in row
    )
    assert idle_composer_row == active_composer_row
    assert not any(
        marker in row
        for row in states["idle"]
        for marker in ("Thinking", "Inspecting", "Reasoning:")
    )
    assert any(row.startswith("> 123456789012345678") for row in states["idle"])
    assert any("🙂" in row for row in states["idle"])
    assert any("> second line" in row for row in states["idle"])
    assert b"48;5;236" in raw
    assert b"\x1b[?1049h" in raw and b"\x1b[?1049l" in raw
    assert b"\x1b[?1000h" in raw and b"\x1b[?1000l" in raw
    assert b"\x1b[?1006h" in raw and b"\x1b[?1006l" in raw
    for sequence in (b"\x1b[?1002h", b"\x1b[?1003h", b"\x1b[?1015h"):
        assert sequence not in raw


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_idle_open_does_not_displace_continuation(tmp_path: Path) -> None:
    import fcntl
    import termios
    from datetime import datetime, timezone

    from ash.core.session import Message, SessionStore

    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    database = tmp_path / "db"
    for directory in (workspace, home, database):
        directory.mkdir()
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
        "ASH_DB_DIRECTORY": str(database),
        "ASH_MODEL": "lmstudio/local-model",
        "TERM": "xterm-256color",
        "NO_COLOR": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    cli = [sys.executable, "-m", "ash"]
    denied = subprocess.run(
        [*cli, "trust", "remove", str(workspace)],
        cwd=workspace, env=env, capture_output=True, timeout=30,
    )
    assert denied.returncode == 0, denied.stderr
    store = SessionStore(database / "sessions.db")
    original = store.create_session(str(workspace), model="lmstudio/local-model")
    for role, content in (("user", "Fix parser"), ("assistant", "Retained answer")):
        store.save_message(
            original.session_id,
            Message(role=role, content=content, timestamp=datetime.now(timezone.utc)),
        )

    def open_and_exit(args: list[str], expected: str | None = None) -> None:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        process = subprocess.Popen(
            [*cli, *args], cwd=workspace, env=env, stdin=slave, stdout=slave,
            stderr=slave, close_fds=True,
        )
        os.close(slave)
        screen = pyte.Screen(columns=80, lines=24)
        stream = pyte.Stream(screen)
        decoder = codecs.getincrementaldecoder("utf-8")()

        def pump() -> None:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master, 65_536)
                except OSError:
                    return
                if chunk:
                    stream.feed(decoder.decode(chunk))

        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                pump()
                visible = "\n".join(screen.display)
                if "›" in visible and (expected is None or expected in visible):
                    break
            else:
                pytest.fail(f"Expected continuation {expected!r}: {screen.display!r}")
            os.write(master, b"/exit\r")
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                pump()
            assert process.wait(timeout=2) == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            os.close(master)

    open_and_exit([])
    summaries = store.list_sessions(project_path=str(workspace))
    assert len(summaries) == 2
    idle = next(item for item in summaries if item.session_id != original.session_id)
    assert idle.message_count == 0
    assert summaries[0].session_id == idle.session_id
    open_and_exit(["--continue"], expected="Retained answer")
    assert len(store.list_sessions(project_path=str(workspace))) == 2
    assert len(store.load_session(original.session_id).messages) == 2
    assert not store.load_session(idle.session_id).messages


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize("use_picker", [False, True])
def test_resume_and_clear_replace_the_active_conversation_view(
    tmp_path: Path, use_picker: bool
) -> None:
    from datetime import datetime, timezone

    from ash.core.session import Message, SessionStore

    workspace = tmp_path / "workspace"
    child_home = tmp_path / "home"
    db_directory = tmp_path / "db"
    workspace.mkdir()
    child_home.mkdir()
    db_directory.mkdir()
    environment = {
        "PATH": os.defpath,
        "HOME": str(child_home),
        "USERPROFILE": str(child_home),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
        "ASH_DB_DIRECTORY": str(db_directory),
        "ASH_MODEL": "lmstudio/local-model",
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
    }
    denied = subprocess.run(
        [sys.executable, "-m", "ash", "trust", "remove", str(workspace)],
        cwd=workspace,
        env=environment,
        capture_output=True,
        timeout=30,
    )
    assert denied.returncode == 0, denied.stderr.decode("utf-8", errors="replace")

    store = SessionStore(db_directory / "sessions.db")
    active = store.create_session(str(workspace), model="lmstudio/local-model")
    selected = store.create_session(str(workspace), model="lmstudio/local-model")
    store.rename_session(selected.session_id, "Session resume target")
    timestamp = datetime.now(timezone.utc)
    store.save_message(
        active.session_id,
        Message(role="user", content="abandoned question", timestamp=timestamp),
    )
    store.save_message(
        active.session_id,
        Message(role="assistant", content="abandoned answer", timestamp=timestamp),
    )
    store.save_message(
        selected.session_id,
        Message(role="user", content="selected question", timestamp=timestamp),
    )
    store.save_message(
        selected.session_id,
        Message(role="assistant", content="selected answer", timestamp=timestamp),
    )

    master_fd, slave_fd = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "ash", "--session", active.session_id],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=workspace,
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()

    def expect(marker: bytes, *, after: int = 0) -> None:
        deadline = time.monotonic() + 30
        while marker not in captured[after:]:
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"terminal did not show {marker!r}: "
                    + bytes(captured).decode("utf-8", errors="replace")[-3000:]
                )
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError as exc:
                    raise AssertionError("terminal closed before expected output") from exc
                if not chunk:
                    raise AssertionError("terminal ended before expected output")
                captured.extend(chunk)

    try:
        expect(b"abandoned answer")
        expect("›".encode())
        if use_picker:
            os.write(master_fd, b"/resume\r")
            expect(b"Resume session")
            os.write(master_fd, b"Session resume target")
            expect(b"Session resume target")
            os.write(master_fd, b"\r")
        else:
            os.write(master_fd, f"/resume {selected.session_id}\r".encode())
        expect(b"selected answer")
        resume_start = len(captured)
        os.write(master_fd, b"/status\r")
        expect(f"Session: {selected.session_id}".encode(), after=resume_start)
        clear_start = len(captured)
        os.write(master_fd, b"/clear\r")
        expect(b"Ready", after=clear_start)
        # The previous screen can redraw "Ready" while /clear is still
        # switching sessions; wait for the new durable session too.
        deadline = time.monotonic() + 10
        while len(store.list_sessions(project_path=str(workspace))) < 3:
            assert time.monotonic() < deadline, "clear did not create a new session"
            time.sleep(0.05)
        new_session_ids = {
            summary.session_id
            for summary in store.list_sessions(project_path=str(workspace))
        } - {active.session_id, selected.session_id}
        assert len(new_session_ids) == 1
        new_session_id = new_session_ids.pop()
        status_start = len(captured)
        os.write(master_fd, b"/status\r")
        status_marker = f"Session: {new_session_id}".encode()
        expect(status_marker, after=status_start)
        # Status text can render before the next input read. Confirm that
        # the composer processed a fresh command before submitting Enter.
        exit_start = len(captured)
        os.write(master_fd, b"/exit")
        expect(b"/exit", after=exit_start)
        os.write(master_fd, b"\r")
        # Continue draining PTY output while Ash redraws and shuts down. A
        # blocked PTY writer cannot exit if the parent only waits for the PID.
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    chunk = os.read(master_fd, 65_536)
                except OSError:
                    break
                if chunk:
                    captured.extend(chunk)
        # The PTY may close before the child is reaped. Allow natural exit
        # within the original deadline rather than treating PTY EIO as a hang.
        if process.poll() is None:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        assert process.poll() is not None, (
            "Ash did not exit after /exit: "
            + bytes(captured).decode("utf-8", errors="replace")[-3000:]
        )
        assert process.returncode == 0, (
            "Ash exited unsuccessfully after /exit: "
            + bytes(captured).decode("utf-8", errors="replace")[-3000:]
        )
        while select.select([master_fd], [], [], 0.1)[0]:
            try:
                chunk = os.read(master_fd, 65_536)
            except OSError:
                break
            if not chunk:
                break
            captured.extend(chunk)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    raw = bytes(captured)
    plain = _plain_terminal_output(raw).decode("utf-8").replace("\r", "")
    selected_position = raw.index(b"selected question", raw.index(b"abandoned answer"))
    assert raw.index(b"abandoned answer") < selected_position
    assert b"\x1b[3J" not in raw
    assert re.search(r"> abandoned question *\n *\nASH\n· abandoned answer", plain)
    assert b"selected question" in raw
    assert b"selected answer" in raw
    assert "Recent conversation" not in plain
    assert b"Started session" not in raw
    assert process.returncode == 0


@pytest.mark.skipif(
    os.name == "nt"
    or shutil.which("tmux") is None
    or os.environ.get("ASH_RUN_PTY_TESTS") != "1",
    reason="set ASH_RUN_PTY_TESTS=1 with a POSIX tmux pseudo-terminal",
)
def test_interactive_prompt_survives_live_resize(tmp_path: Path) -> None:
    session = f"ash-prompt-{os.getpid()}-{time.monotonic_ns()}"
    code = """
import asyncio
from pathlib import Path
from ash.ui.prompt import PromptInput

async def main():
    prompt = PromptInput(
        history_path=Path(%r),
    )
    try:
        value = await prompt.read("smoke> ")
    finally:
        await prompt.aclose()
    print("PROMPT_RESULT=" + value, flush=True)
    await asyncio.sleep(5)

asyncio.run(main())
""" % str(tmp_path / "history")
    target = f"{session}:0.0"
    try:
        subprocess.run(
            [
                "tmux",
                "new-session",
                "-d",
                "-x",
                "100",
                "-y",
                "30",
                "-s",
                session,
                sys.executable,
                "-c",
                code,
            ],
            check=True,
            cwd=Path(__file__).parents[2],
        )
        subprocess.run(
            ["tmux", "set-option", "-t", session, "remain-on-exit", "on"],
            check=True,
        )
        time.sleep(0.3)
        subprocess.run(
            ["tmux", "resize-window", "-t", session, "-x", "40", "-y", "10"],
            check=True,
        )

        resized_capture = ""
        resized = False
        resize_deadline = time.monotonic() + 5
        while time.monotonic() < resize_deadline:
            pane_size = subprocess.run(
                [
                    "tmux",
                    "display-message",
                    "-p",
                    "-t",
                    target,
                    "#{pane_width}x#{pane_height}",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            resized_capture = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", target],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            prompt_visible = "SMOKE> ›" in resized_capture
            if pane_size == "40x10" and prompt_visible:
                resized = True
                break
            time.sleep(0.05)
        assert resized, resized_capture

        subprocess.run(["tmux", "send-keys", "-t", target, "-l", "hello"], check=True)
        subprocess.run(["tmux", "send-keys", "-t", target, "C-m"], check=True)

        capture = ""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            capture = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", target],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            if "PROMPT_RESULT=hello" in capture:
                break
            time.sleep(0.1)
        assert "PROMPT_RESULT=hello" in capture
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", session],
            check=False,
            capture_output=True,
        )


@pytest.mark.skipif(
    os.name == "nt"
    or shutil.which("tmux") is None
    or os.environ.get("ASH_RUN_PTY_TESTS") != "1",
    reason="set ASH_RUN_PTY_TESTS=1 with a POSIX tmux pseudo-terminal",
)
def test_screen_reader_mode_is_linear_in_real_terminal(tmp_path: Path) -> None:
    session = f"ash-screen-reader-{os.getpid()}-{time.monotonic_ns()}"
    code = """
import asyncio
from pathlib import Path
from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI

async def main():
    ui = TerminalUI(screen_reader_mode=True, show_token_meter=True)
    with ui.begin_turn():
        ui.print_thought("checking accessibility")
        ui.print_token("**accessible output**")
    ui.finalize_turn()

    prompt = PromptInput(
        history_path=Path(%r),
        screen_reader_mode=True,
    )
    try:
        value = await prompt.read("accessible> ")
    finally:
        prompt.close()
    print("SCREEN_READER_RESULT=" + value, flush=True)
    await asyncio.sleep(5)

asyncio.run(main())
""" % str(tmp_path / "screen-reader-history")
    target = f"{session}:0.0"
    try:
        subprocess.run(
            [
                "tmux",
                "new-session",
                "-d",
                "-x",
                "80",
                "-y",
                "24",
                "-s",
                session,
                sys.executable,
                "-c",
                code,
            ],
            check=True,
            cwd=Path(__file__).parents[2],
        )
        subprocess.run(
            ["tmux", "set-option", "-t", session, "remain-on-exit", "on"],
            check=True,
        )

        capture = ""
        ready_deadline = time.monotonic() + 5
        while time.monotonic() < ready_deadline:
            capture = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", target],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            if "accessible>" in capture:
                break
            time.sleep(0.05)
        assert "accessible>" in capture
        assert "Reasoning: checking accessibility" in capture
        assert "accessible output" in capture
        assert "╭" not in capture

        subprocess.run(["tmux", "send-keys", "-t", target, "-l", "hello"], check=True)
        subprocess.run(["tmux", "send-keys", "-t", target, "C-m"], check=True)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            capture = subprocess.run(
                ["tmux", "capture-pane", "-p", "-t", target],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            if "SCREEN_READER_RESULT=hello" in capture:
                break
            time.sleep(0.05)
        assert "SCREEN_READER_RESULT=hello" in capture
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", session],
            check=False,
            capture_output=True,
        )


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
def test_live_approvals_keep_terminal_input_owner_in_pty(tmp_path: Path) -> None:
    import fcntl
    import termios

    code = """
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from ash.ui.prompt import PromptInput
from ash.ui.terminal import TerminalUI
from ash.ui.turn_input import InteractiveTurnController


class ObservedPrompt(PromptInput):
    async def read(self, prompt="> ", *, context=""):
        if prompt.startswith("Approve MCP sampling"):
            print("FIRST_PROMPT", flush=True)
        elif prompt.startswith("Approve [y]"):
            print("SECOND_PROMPT", flush=True)
        return await super().read(prompt, context=context)


async def main():
    prompt = ObservedPrompt(
        history_path=Path(%r),
        input_stream=sys.stdin,
        screen_reader_mode=True,
    )
    ui = TerminalUI(input_stream=sys.stdin, screen_reader_mode=True)
    loop = SimpleNamespace(
        _config=SimpleNamespace(approval_diff_mode="unified"),
        tools={},
        on_tool_approval=None,
        on_plan_approval=None,
    )
    controller = InteractiveTurnController(loop, prompt, ui, write_status=lambda _: None)
    first = asyncio.create_task(
        controller.review_mcp_sampling("docs", "request", {})
    )
    await asyncio.sleep(0)
    second = asyncio.create_task(
        controller._prompt_tool_approval("write_file", {"file_path": "x"})
    )
    await asyncio.sleep(0)
    print("SECOND_REQUESTED", flush=True)
    try:
        done, _ = await asyncio.wait(
            {first, second}, return_when=asyncio.FIRST_COMPLETED
        )
        assert first in done, "queued tool approval consumed the sampling answer"
        print(f"FIRST_RESULT={first.result()}", flush=True)
        second_result = await second
        print(f"SECOND_RESULT={second_result}", flush=True)
    finally:
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await prompt.aclose()


asyncio.run(main())
""" % str(tmp_path / "approval-history")
    root = Path(__file__).parents[2]
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    environment = {
        "PATH": os.defpath,
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(root / "src"),
        "TERM": "xterm-256color",
        "NO_COLOR": "1",
    }
    (tmp_path / "home").mkdir()
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=root,
        env=environment,
        close_fds=True,
    )
    os.close(slave_fd)
    captured = bytearray()

    def wait_for(marker: bytes, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        while marker not in captured and process.poll() is None:
            if time.monotonic() >= deadline:
                break
            if select.select([master_fd], [], [], 0.05)[0]:
                try:
                    captured.extend(os.read(master_fd, 65_536))
                except OSError:
                    break
        assert marker in captured, (
            f"missing {marker!r}; exit={process.poll()}; "
            f"terminal output={captured.decode(errors='replace')!r}"
        )

    try:
        wait_for(b"FIRST_PROMPT")
        wait_for(b"SECOND_REQUESTED")
        os.write(master_fd, b"n\r")
        wait_for(b"FIRST_RESULT=False")
        wait_for(b"SECOND_PROMPT")
        os.write(master_fd, b"y\r")
        wait_for(b"SECOND_RESULT=True")
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)
