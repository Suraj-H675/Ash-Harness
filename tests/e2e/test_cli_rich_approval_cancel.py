"""Exercise real rich-mode approval, cancellation, and CLI session continuity."""

from __future__ import annotations

import codecs
import json
import os
import select
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pyte
import pytest

from ash.core.session import SessionStore
from ash.safety.grants import load_permission_rules


@pytest.mark.skipif(os.name == "nt", reason="POSIX pseudo-terminal contract")
@pytest.mark.parametrize("columns", [24, 80])
@pytest.mark.parametrize("decision", ["cancel", "allow_once"])
def test_rich_approval_decision_preserves_session_and_tool_state(
    tmp_path: Path, columns: int, decision: str
) -> None:
    import fcntl
    import pty
    import termios

    workspace = tmp_path / "project"
    home = tmp_path / "home"
    db_directory = tmp_path / "db"
    for directory in (workspace, home, db_directory):
        directory.mkdir()

    requests: list[dict[str, object]] = []
    second_request = threading.Event()
    command = (
        "touch denied.marker" if decision == "cancel"
        else "printf approved >> approved.marker"
    )
    tool_request = (
        '<call_tool name="run_command">'
        f'<arg name="command_line">{command}</arg>'
        '<arg name="timeout_seconds">15</arg>'
        "</call_tool>"
    )

    class LocalProvider(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def send_json(self, payload: object) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path != "/v1/models":
                self.send_error(404)
                return
            self.send_json(
                {
                    "object": "list",
                    "data": [{"id": "local-model", "max_model_len": 32768}],
                }
            )

        def do_POST(self) -> None:
            size = int(self.headers.get("Content-Length", "0"))
            requests.append(json.loads(self.rfile.read(size)))
            if len(requests) == 1:
                text = tool_request
            else:
                second_request.set()
                text = "NEXT_TURN_OK"
            chunk = {
                "id": "local",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "local-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": text},
                        "finish_reason": "stop",
                    }
                ],
            }
            body = ("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalProvider)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    environment = {
        "PATH": os.defpath,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "NO_COLOR": "1",
        "TERM": "xterm-256color",
        "ASH_MODEL": "vllm/local-model",
        "VLLM_API_BASE": f"http://127.0.0.1:{server.server_port}/v1",
        "ASH_SCREEN_READER_MODE": "false",
    }
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(
        slave_fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", 24, columns, 0, 0),
    )
    process: subprocess.Popen[bytes] | None = None
    slave_open = True
    captured = bytearray()
    screen = pyte.Screen(columns=columns, lines=24)
    stream = pyte.Stream(screen)
    decoder = codecs.getincrementaldecoder("utf-8")()

    def capture_output() -> None:
        if select.select([master_fd], [], [], 0.05)[0]:
            try:
                chunk = os.read(master_fd, 65_536)
            except OSError:
                return
            captured.extend(chunk)
            stream.feed(decoder.decode(chunk))

    def wait_for(marker: bytes, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker in captured:
                return
            if process is not None and process.poll() is not None:
                break
            capture_output()
        raise AssertionError(
            f"missing {marker!r}; exit={process.poll() if process else None}; "
            f"output={captured[-3000:]!r}"
        )

    def wait_for_main_composer(timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while (
            time.monotonic() < deadline
            and process is not None
            and process.poll() is None
        ):
            capture_output()
            if screen.display[-2].lstrip().startswith("› "):
                return
        raise AssertionError(
            f"Ash did not return to its main composer; exit={process.poll() if process else None}; "
            f"screen={screen.display!r}"
        )

    def wait_for_screen(marker: str, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        while (
            time.monotonic() < deadline
            and process is not None
            and process.poll() is None
        ):
            capture_output()
            if marker in "\n".join(screen.display):
                return
        raise AssertionError(f"missing {marker!r}; screen={screen.display!r}")

    try:
        trust = subprocess.run(
            [sys.executable, "-m", "ash", "trust", "add", str(workspace)],
            cwd=workspace,
            env=environment,
            capture_output=True,
            timeout=12,
            check=False,
        )
        assert trust.returncode == 0, trust.stderr
        process = subprocess.Popen(
            [sys.executable, "-m", "ash", "--db-directory", str(db_directory)],
            cwd=workspace,
            env=environment,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_open = False

        wait_for(b"Ready", timeout=25)
        wait_for_main_composer()
        os.write(master_fd, b"please run the fixture command\r")
        wait_for(b"Allow once", timeout=25)
        os.write(master_fd, b"\x1b[A")
        # The option label is already visible before the Up key is processed.
        # Wait for the selection indicator and the associated description.
        wait_for_screen("> Allow scope (session)")
        wait_for_screen("Matching scope only.")
        visible_screen = "\n".join(screen.display)
        assert "Matching scope only." in visible_screen
        assert "Esc deny" in visible_screen
        if decision == "cancel":
            os.write(master_fd, b"\x03")
            assert not second_request.wait(timeout=2), (
                "the provider received another request after Ctrl-C in approval"
            )
            wait_for(b"Turn cancelled.", timeout=15)
            wait_for_main_composer()

            assert len(requests) == 1
            assert not (workspace / "denied.marker").exists()

            os.write(master_fd, b"/recovery\r")
            wait_for(b"Recovery 1:", timeout=10)
            # The 24-column renderer may split 'interrupted' across PTY writes;
            # verify the durable recovery status below instead.
            wait_for_main_composer()
            assert len(requests) == 1

            os.write(master_fd, b"continue safely\r")
            wait_for(b"NEXT_TURN_OK", timeout=20)
            assert second_request.is_set()
            assert len(requests) == 2
        else:
            os.write(master_fd, b"\x1b[A")
            wait_for_screen("> Allow once")
            os.write(master_fd, b"\r")
            wait_for(b"NEXT_TURN_OK", timeout=25)
            wait_for_main_composer()
            assert second_request.is_set()
            assert len(requests) == 2
            assert (workspace / "approved.marker").read_bytes() == b"approved"

        wait_for_main_composer()
        os.write(master_fd, b"/exit\r")
        process.wait(timeout=15)
        assert process.returncode == 0

        if decision == "allow_once":
            resumed = subprocess.run(
                [
                    sys.executable, "-m", "ash", "--db-directory", str(db_directory),
                    "--continue", "-p", "continue after approved action",
                    "--output-format", "json",
                ],
                cwd=workspace, env=environment,
                capture_output=True, text=True, timeout=25, check=False,
            )
            assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
            resumed_payload = json.loads(resumed.stdout)
            assert resumed_payload["response"] == "NEXT_TURN_OK"
            assert len(requests) == 3
            # The real approved command appended once, never on session resume.
            assert (workspace / "approved.marker").read_bytes() == b"approved"

        store = SessionStore(db_directory / "sessions.db")
        sessions = store.list_sessions(project_path=str(workspace), limit=5)
        assert len(sessions) == 1
        session_id = sessions[0].session_id
        if decision == "allow_once":
            assert resumed_payload["session_id"] == session_id
            assert load_permission_rules(workspace) == []
        calls = [
            call
            for call in store.load_session(session_id).tool_calls
            if call.tool_name == "run_command"
        ]
        assert len(calls) == 1
        if decision == "allow_once":
            assert calls[0].approved is True
            assert calls[0].dispatched is True
            assert calls[0].executed is True
            assert calls[0].success is True
            assert calls[0].error is None
            assert store.interrupted_recovery_reports(session_id) == []
            verified = subprocess.run(
                [
                    sys.executable, "-m", "ash", "--db-directory", str(db_directory),
                    "audit", "verify", "--session", session_id, "--json",
                ],
                cwd=workspace, env=environment,
                capture_output=True, text=True, timeout=15, check=False,
            )
            assert verified.returncode == 0, (verified.stdout, verified.stderr)
            assert json.loads(verified.stdout)["ok"] is True
        else:
            assert calls[0].approved is False
            assert calls[0].dispatched is False
            reports = store.interrupted_recovery_reports(session_id)
            assert len(reports) == 1
            assert reports[0]["status"] == "interrupted"
            assert reports[0]["unknown_calls"] == []
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if slave_open:
            os.close(slave_fd)
        os.close(master_fd)
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
