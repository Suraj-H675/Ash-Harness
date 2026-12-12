"""Smoke checks for an installed minimal Ash artifact on supported hosts."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from importlib.metadata import distribution
from pathlib import Path

from packaging.requirements import Requirement


OPTIONAL_DISTRIBUTIONS = {
    "fastapi",
    "numpy",
    "onnxruntime",
    "opentelemetry-exporter-otlp-proto-http",
    "opentelemetry-sdk",
    "playwright",
    "tokenizers",
    "uvicorn",
    "websockets",
}


def run_ash(
    *arguments: str,
    cwd: Path,
    env: dict[str, str],
    expected: int = 0,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-m", "ash", *arguments],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == expected, (
        arguments,
        result.returncode,
        result.stdout,
        result.stderr,
    )
    assert "Traceback (most recent call last)" not in result.stderr, result.stderr
    return result


def assert_distribution_metadata() -> None:
    installed = distribution("ash-ai")
    requirements = [Requirement(value) for value in installed.requires or ()]
    metadata_path = next(
        path
        for path in installed.files or ()
        if str(path).endswith(".dist-info/METADATA")
    )
    metadata_bytes = Path(installed.locate_file(metadata_path)).read_bytes()
    _, separator, embedded_readme = metadata_bytes.partition(b"\n\n")
    source_readme = Path(__file__).resolve().parents[2] / "README.md"
    assert separator and embedded_readme == source_readme.read_bytes(), (
        "installed wheel README differs from source README.md"
    )
    base_names = {
        requirement.name.casefold()
        for requirement in requirements
        if requirement.marker is None
    }
    assert {"croniter", "referencing", "tzdata"} <= base_names
    assert not (OPTIONAL_DISTRIBUTIONS & base_names)
    marked: dict[str, list[str]] = {}
    for requirement in requirements:
        marked.setdefault(requirement.name.casefold(), []).append(
            str(requirement.marker)
        )
    assert any('extra == "server"' in marker for marker in marked["fastapi"])
    assert any('extra == "server"' in marker for marker in marked["uvicorn"])
    assert any(
        'extra == "local-embeddings"' in marker
        for marker in marked["onnxruntime"]
    )
    assert any(
        'extra == "local-embeddings"' in marker
        for marker in marked["tokenizers"]
    )
    assert any('extra == "browser"' in marker for marker in marked["playwright"])
    assert any(
        'extra == "observability"' in marker
        for marker in marked["opentelemetry-sdk"]
    )
    assert any(
        'extra == "observability"' in marker
        for marker in marked["opentelemetry-exporter-otlp-proto-http"]
    )

    packaged = {str(path).replace("\\", "/") for path in installed.files or ()}
    assert {
        "ash/automation/models.py",
        "ash/automation/maintenance.py",
        "ash/automation/runner.py",
        "ash/automation/schedules.py",
        "ash/automation/store.py",
        "ash/automation/worker.py",
        "ash/commands/automation.py",
        "ash/commands/lsp.py",
        "ash/lsp/client.py",
        "ash/lsp/config.py",
        "ash/lsp/manager.py",
        "ash/lsp/middleware.py",
        "ash/mcp/schema_worker.py",
        "ash/sandbox/Dockerfile",
        "ash/server/static/control.html",
        "ash/server/static/control.css",
        "ash/server/static/control.js",
        "ash/tools/lsp.py",
    } <= packaged
    assert "Ash Remote" in files("ash.server").joinpath("static", "control.html").read_text(
        encoding="utf-8"
    )
    assert {
        "ash/memory/fts5.py",
        "ash/memory/markdown_store.py",
        "ash/memory/vector.py",
        "ash/plugins/anchored_fs.py",
    }.isdisjoint(packaged)
    assert (installed.read_text("top_level.txt") or "").splitlines() == ["ash"]
    assert not any(path.startswith("project/") for path in packaged)
    assert not any(path.startswith("tests/") for path in packaged)


def verify_installed_openai_first_turn(*, workspace: Path, env: dict[str, str]) -> None:
    """Exercise doctor and one streaming turn through the installed CLI."""

    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - HTTP handler API
            requests.append((self.path, self.headers.get("Authorization", "")))
            if self.path != "/v1/models":
                self.send_error(404)
                return
            body = json.dumps({"data": [{"id": "wheel-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - HTTP handler API
            requests.append((self.path, self.headers.get("Authorization", "")))
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            body = (
                'data: {"id":"wheel","choices":[{"delta":{"content":"READY"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"wheel","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        configured_env = dict(env)
        configured_env.update(
            {
                "ASH_MODEL": "openai/wheel-model",
                "OPENAI_API_KEY": "wheel-secret",
                "OPENAI_API_BASE": f"http://127.0.0.1:{server.server_port}/v1",
            }
        )
        doctor = json.loads(
            run_ash(
                "doctor", "--connect", "--json", cwd=workspace, env=configured_env
            ).stdout
        )
        connectivity = next(
            check for check in doctor["checks"] if check["name"] == "connectivity"
        )
        assert connectivity["status"] == "pass", doctor
        first_turn = run_ash("-p", "reply READY", cwd=workspace, env=configured_env)
        assert first_turn.stdout.strip() == "READY"
        assert requests == [
            ("/v1/models", "Bearer wheel-secret"),
            ("/v1/chat/completions", "Bearer wheel-secret"),
        ]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def verify_installed_coding_turn(
    *, workspace: Path, root: Path, env: dict[str, str]
) -> None:
    """Prove the installed CLI can inspect, repair, test, and persist a turn."""
    from ash.core.session import SessionStore

    source = workspace / "wheel_calc.py"
    source.write_text("def next_number(n):\n    return n - 1\n", encoding="utf-8")
    (workspace / "test_wheel_calc.py").write_text(
        "from wheel_calc import next_number\nassert next_number(2) == 3\n",
        encoding="utf-8",
    )
    untouched = workspace / "protected.txt"
    untouched.write_text("preserve this file\n", encoding="utf-8")
    assert (
        subprocess.run(
            [sys.executable, "-B", "test_wheel_calc.py"],
            cwd=workspace,
            capture_output=True,
            check=False,
            timeout=5,
        ).returncode
        != 0
    )

    actions = [
        ("read_file", {"file_path": "wheel_calc.py"}),
        (
            "replace_file_content",
            {
                "file_path": "wheel_calc.py",
                "target_content": "    return n - 1\n",
                "replacement_content": "    return n + 1\n",
            },
        ),
        (
            "run_command",
            {"command_line": "python3 -B test_wheel_calc.py", "timeout_seconds": 10},
        ),
    ]
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path != "/api/v1/models":
                self.send_error(404)
                return
            model = {
                "models": [
                    {
                        "key": "wheel-coder",
                        "type": "llm",
                        "loaded_instances": [{"config": {"context_length": 32768}}],
                        "capabilities": {"trained_for_tool_use": True, "vision": False},
                    }
                ]
            }
            self.send_data(json.dumps(model).encode(), "application/json")

        def send_data(self, data: bytes, media_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload)
            index = len(requests)
            if index <= len(actions):
                name, arguments = actions[index - 1]
                assert payload.get("tools"), "fixture expects native tools"
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"wheel-call-{index}",
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ]
                }
                finish_reason = "tool_calls"
            else:
                assert index == len(actions) + 1
                delta = {"content": "WHEEL-CODING-OK"}
                finish_reason = "stop"
            chunks = [
                {
                    "id": "wheel-coding",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "wheel-coder",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                },
                {
                    "id": "wheel-coding",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "wheel-coder",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": finish_reason}
                    ],
                },
            ]
            data = (
                "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            ).encode()
            self.send_data(data, "text/event-stream")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        configured = dict(env)
        configured.update(
            {
                "ASH_MODEL": "lmstudio/wheel-coder",
                "LMSTUDIO_API_BASE": f"http://127.0.0.1:{server.server_port}/v1",
                # The fixture owns only disposable files; avoid a human prompt
                # while exercising the real headless command authorization path.
                "ASH_ALLOW_UNSAFE_AUTO_APPROVE": "true",
            }
        )
        result = json.loads(
            run_ash(
                "--db-directory",
                str(root / "coding-db"),
                "--mode",
                "auto_approve",
                "-p",
                "Repair wheel_calc.py and run python3 -B test_wheel_calc.py.",
                "--output-format",
                "json",
                cwd=workspace,
                env=configured,
            ).stdout
        )
        assert result["response"] == "WHEEL-CODING-OK"
        assert (
            source.read_text(encoding="utf-8")
            == "def next_number(n):\n    return n + 1\n"
        )
        assert untouched.read_text(encoding="utf-8") == "preserve this file\n"
        assert (
            subprocess.run(
                [sys.executable, "-B", "test_wheel_calc.py"],
                cwd=workspace,
                check=False,
                timeout=5,
            ).returncode
            == 0
        )
        assert len(requests) == len(actions) + 1
        assert any(
            message.get("role") == "tool" for message in requests[-1]["messages"]
        )
        store = SessionStore(root / "coding-db" / "sessions.db")
        sessions = store.list_sessions(project_path=str(workspace))
        assert len(sessions) == 1
        calls = store.load_session(sessions[0].session_id).tool_calls
        assert [call.tool_name for call in calls] == [name for name, _ in actions]
        assert all(
            call.approved and call.executed and call.error is None for call in calls
        )
        assert store.verify_audit_log(sessions[0].session_id) == []
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def verify_installed_subagent_subprocess(*, workspace: Path, root: Path) -> None:
    """Exercise a real provider-backed subagent in an installed child process."""

    from ash.agents.shared_state import SharedState
    from ash.config import AshConfig
    from ash.providers.base import ProviderABC
    from ash.safety.guard import SafetyGuard
    from ash.tools.agent import SpawnAgentTool

    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - HTTP handler API
            requests.append((self.path, self.headers.get("Authorization", "")))
            body = (
                'data: {"id":"wheel-child","choices":[{"delta":{"content":"CHILD"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"wheel-child","choices":[{"delta":{},'
                '"finish_reason":"stop"}]}\n\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    previous_key = os.environ.get("OPENAI_API_KEY")
    previous_base = os.environ.get("OPENAI_API_BASE")
    os.environ["OPENAI_API_KEY"] = "wheel-child-secret"
    os.environ["OPENAI_API_BASE"] = f"http://127.0.0.1:{server.server_port}/v1"
    state = SharedState(root / "provider-agents.db")
    config = AshConfig(
        workspace_root=workspace,
        db_directory=root / "provider-db",
        model="openai/wheel-child",
        openai_auth_mode="api_key",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    assert config.openai_auth_mode == "api_key"

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("installed subprocess must rebuild provider in child")

    tool = SpawnAgentTool(
        SafetyGuard(workspace),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )

    async def run() -> None:
        try:
            result = await tool.run(
                role="reviewer",
                task="installed subprocess provider smoke",
                agent_id="wheel-provider-child",
            )
            assert result.success is True, result.error
            assert result.output == "CHILD"
            task = state.tasks.list_tasks()[0]
            assert task.state == "succeeded"
            assert task.owner_agent_id == "wheel-provider-child"
        finally:
            await tool.aclose()

    try:
        asyncio.run(run())
        assert requests == [
            ("/v1/chat/completions", "Bearer wheel-child-secret")
        ]
    finally:
        if previous_key is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = previous_key
        if previous_base is None:
            os.environ.pop("OPENAI_API_BASE", None)
        else:
            os.environ["OPENAI_API_BASE"] = previous_base
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def verify_installed_storage_recovery(
    *, workspace: Path, root: Path, env: dict[str, str]
) -> None:
    """Verify the shipped maintenance commands on disposable session data."""

    from ash.core.session import Message, SessionStore

    database = root / "restore-db" / "sessions.db"
    backup = root / "restore-backup.db"
    invalid_backup = root / "invalid-backup.db"
    invalid_backup.write_text("not a SQLite database", encoding="utf-8")

    def cli(*args: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
        return run_ash(
            "--ci",
            "--db-directory",
            str(database.parent),
            *args,
            cwd=workspace,
            env=env,
            expected=expected,
        )

    def seed(title: str, content: str) -> tuple[str, str]:
        store = SessionStore(database)
        session = store.create_session(str(workspace))
        store.rename_session(session.session_id, title)
        store.save_message(
            session.session_id,
            Message(role="user", content=content, timestamp=datetime.now(timezone.utc)),
        )
        return session.session_id, content

    def read_transcripts(path: Path) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            return db.execute(
                "SELECT session_id, content FROM messages ORDER BY session_id"
            ).fetchall()

    assert json.loads(cli("storage", "check", "--json", expected=1).stdout)["exists"] is False
    assert not database.exists()
    original = seed("Initial session", "original fixture transcript")
    cli("storage", "backup", str(backup))
    assert read_transcripts(backup) == [original]
    original_backup = backup.read_bytes()
    later = seed("Newer session", "newer fixture transcript")

    missing_confirmation = cli("storage", "restore", str(backup), expected=1)
    assert "requires explicit confirmation" in missing_confirmation.stderr
    assert read_transcripts(database) == sorted((original, later))
    invalid = cli("storage", "restore", str(invalid_backup), "--yes", expected=1)
    assert "unhealthy backup" in invalid.stderr
    assert read_transcripts(database) == sorted((original, later))
    assert not list(database.parent.glob("*.pre-restore.*.raw"))

    restored = cli("storage", "restore", str(backup), "--yes")
    assert "Preserved previous data:" in restored.stdout
    assert json.loads(cli("storage", "check", "--json").stdout)["ok"] is True
    assert read_transcripts(database) == [original]
    assert backup.read_bytes() == original_backup
    preserved, = database.parent.glob("sessions.db.pre-restore.*.raw")
    assert read_transcripts(preserved) == sorted((original, later))
    if os.name == "posix":
        assert not preserved.stat().st_mode & 0o077

    sessions = json.loads(cli("sessions", "list", "--json").stdout)["sessions"]
    assert [(item["session_id"], item["title"]) for item in sessions] == [
        (original[0], "Initial session"),
    ]


def main() -> None:
    import ash
    from ash.agents.shared_state import SharedState
    from ash.agents.subprocess_agent import SubprocessAgent, make_simple_text_task
    from ash.core.loop import AshLoop
    from ash.core.session import SessionStore
    from ash.lsp.client import LSPClient
    from ash.lsp.config import load_lsp_server_configs
    from ash.lsp.manager import LanguageServerManager
    from ash.mcp.runtime import MCPTool
    from ash.repo.repomap import calculate_personalized_pagerank
    from ash.providers.base import ProviderABC, StreamChunk
    from ash.providers.capabilities import ProviderCapabilities
    from ash.safety.guard import SafetyGuard
    from ash.sdk import AshClient
    from ash.tools.lsp import LSPTool
    from ash.tools.symbols import FindSymbolTool
    from ash.ui.turn_input import InteractiveTurnController
    from ash.ui.headless import HeadlessUI

    assert Path(ash.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert calculate_personalized_pagerank([[0, 1], [1, 0]], [0])
    assert AshClient and FindSymbolTool and InteractiveTurnController
    assert LSPClient and LanguageServerManager and load_lsp_server_configs and LSPTool
    assert files("ash.sandbox").joinpath("Dockerfile").is_file()
    assert_distribution_metadata()
    for module in OPTIONAL_DISTRIBUTIONS:
        assert importlib.util.find_spec(module) is None, module
    for module in ("agents", "cli", "context", "providers", "sandbox", "tools"):
        assert importlib.util.find_spec(module) is None, module

    console_script = Path(sys.executable).with_name(
        "ash.exe" if os.name == "nt" else "ash"
    )
    console_version = subprocess.run(
        [str(console_script), "--version"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert console_version.returncode == 0, console_version.stderr
    assert console_version.stdout.strip().startswith("ash ")

    with tempfile.TemporaryDirectory(prefix="ash-wheel-smoke-") as temporary:
        # macOS commonly spells the temporary directory through the /var
        # system alias.  Use the canonical test root so the anchored
        # filesystem checks do not mistake that stable OS alias for an
        # attacker-controlled path component.
        root = Path(temporary).resolve()
        home = root / "home"
        workspace = root / "workspace"
        home.mkdir()
        workspace.mkdir()
        (workspace / ".git").mkdir()
        (workspace / ".git" / "HEAD").write_text(
            "ref: refs/heads/main\n", encoding="utf-8"
        )
        (workspace / ".ash").mkdir()
        (workspace / ".ash" / "config.toml").write_text(
            'model = "ollama/wheel-smoke"\nmax_context_tokens = 8192\n',
            encoding="utf-8",
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("ASH_")
            and key
            not in {
                "ANTHROPIC_API_KEY",
                "DEEPSEEK_API_KEY",
                "GOOGLE_API_KEY",
                "GEMINI_API_KEY",
                "GROQ_API_KEY",
                "NVIDIA_API_KEY",
                "OPENAI_API_KEY",
            }
        }
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "OLLAMA_API_BASE": "http://127.0.0.1:1",
            }
        )
        verify_installed_openai_first_turn(workspace=workspace, env=env)
        verify_installed_coding_turn(workspace=workspace, root=root, env=env)
        verify_installed_storage_recovery(workspace=workspace, root=root, env=env)

        class InstalledNativeProvider(ProviderABC):
            model_name = "installed-native-smoke"
            _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

            def count_tokens(self, text: str) -> int:
                return len(text)

            async def stream_chat(self, messages, temperature=0.0, tools=None):
                yield StreamChunk(
                    content=(
                        "comparison: 1 < 2; literal "
                        '<call_tool name="never_execute"></call_tool>'
                    ),
                    is_done=True,
                    stop_reason="stop",
                )

        async def verify_native_protocol() -> None:
            loop = AshLoop(
                SessionStore(root / "native-protocol.db"),
                InstalledNativeProvider(),
                SafetyGuard(project_root=workspace),
                HeadlessUI(output_format="text", stream=io.StringIO()),
                workspace,
            )
            try:
                result = await loop.run_turn("preserve native text")
                assert result == (
                    "comparison: 1 < 2; literal "
                    '<call_tool name="never_execute"></call_tool>'
                )
            finally:
                await loop.aclose()

        asyncio.run(verify_native_protocol())

        class InstalledMCPClient:
            def __init__(self) -> None:
                self.calls = 0

            async def call_tool(
                self,
                name: str,
                arguments: dict[str, object],
                *,
                expected_contract: str | None = None,
                as_task: bool = False,
                header_annotations: list[dict[str, object]] | None = None,
            ) -> dict[str, object]:
                self.calls += 1
                assert name == "inspect"
                assert arguments == {"mode": "safe"}
                assert expected_contract is not None
                assert as_task is False
                assert header_annotations == []
                return {
                    "content": [{"type": "text", "text": "value: 2"}],
                    "structuredContent": {"value": 2},
                    "_meta": {"source": "installed-wheel"},
                }

        async def verify_mcp_boundary() -> None:
            input_schema = {
                "type": "object",
                "properties": {"mode": {"enum": ["safe"]}},
                "required": ["mode"],
                "additionalProperties": False,
            }
            client = InstalledMCPClient()
            tool = MCPTool(
                SafetyGuard(project_root=workspace),
                client=client,  # type: ignore[arg-type]
                server_name="wheel",
                definition={
                    "name": "inspect",
                    "description": "Inspect the installed MCP boundary.",
                    "inputSchema": input_schema,
                    "outputSchema": {
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                },
            )
            assert tool.json_schema() == input_schema
            invalid = await tool.run(mode="unsafe")
            assert invalid.success is False
            assert client.calls == 0
            valid = await tool.run(mode="safe")
            assert valid.success is True, valid.error
            envelope = json.loads(valid.output)
            assert envelope["structuredContent"] == {"value": 2}
            assert envelope["_meta"] == {"source": "installed-wheel"}
            assert client.calls == 1

        asyncio.run(verify_mcp_boundary())

        shared_state = SharedState(root / "agents.db")
        try:
            agent = SubprocessAgent(
                agent_id="wheel-agent",
                role="general",
                task="installed wheel smoke",
                shared_state=shared_state,
                runner=make_simple_text_task("unused by child"),
            )
            process = agent.spawn_subprocess()
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr or stdout
            status = shared_state.get_status("wheel-agent")
            assert status is not None and status.status == "completed"
        finally:
            shared_state.close()

        verify_installed_subagent_subprocess(workspace=workspace, root=root)

        version = run_ash("--version", cwd=workspace, env=env)
        assert version.stdout.strip().startswith("ash ")

        setup = run_ash(
            "setup",
            "--non-interactive",
            cwd=workspace,
            env=env,
            expected=2,
        )
        assert "requires an interactive terminal" in setup.stderr

        untrusted_lsp = json.loads(
            run_ash("lsp", "status", "--json", cwd=workspace, env=env).stdout
        )
        assert untrusted_lsp["enabled"] is True
        assert untrusted_lsp["trusted"] is False
        assert untrusted_lsp["servers"] == []

        lsp_config = home / ".ash" / "lsp.json"
        lsp_config.parent.mkdir(parents=True, exist_ok=True)
        lsp_config.write_text(
            json.dumps(
                {
                    "servers": {
                        "wheel-fake": {
                            "command": [sys.executable, "-c", "raise SystemExit(0)"],
                            "extensions": {".fake": "fake"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        run_ash("trust", "add", str(workspace), cwd=workspace, env=env)
        trusted_lsp = json.loads(
            run_ash("lsp", "status", "--json", cwd=workspace, env=env).stdout
        )
        assert trusted_lsp["trusted"] is True
        assert any(server["name"] == "wheel-fake" for server in trusted_lsp["servers"])
        explained = run_ash(
            "config",
            "explain",
            "--json",
            cwd=workspace,
            env=env,
        )
        entries = {
            item["field"]: item for item in json.loads(explained.stdout)["config"]
        }
        assert entries["model"]["value"] == "ollama/wheel-smoke"
        assert entries["model"]["source"] == "project"
        assert entries["workspace_root"]["value"] == str(workspace.resolve())
        assert entries["lsp_enabled"]["value"] is True

        created_automation = json.loads(
            run_ash(
                "cron",
                "add",
                "wheel review",
                "--prompt",
                "Review installed automation",
                "--every",
                "1h",
                "--json",
                cwd=workspace,
                env=env,
            ).stdout
        )
        assert created_automation["schedule"]["kind"] == "every"
        named_timezone = json.loads(
            run_ash(
                "cron",
                "add",
                "wheel weekday",
                "--prompt",
                "Review the weekday build",
                "--cron",
                "30 9 * * mon-fri",
                "--timezone",
                "Asia/Kolkata",
                "--json",
                cwd=workspace,
                env=env,
            ).stdout
        )
        assert named_timezone["schedule"]["timezone"] == "Asia/Kolkata"

        due_at = datetime.now(timezone.utc) + timedelta(seconds=3)
        due = json.loads(
            run_ash(
                "cron",
                "add",
                "wheel due failure",
                "--prompt",
                "Exercise the installed automation runtime",
                "--at",
                due_at.isoformat(),
                "--timeout",
                "8",
                "--json",
                cwd=workspace,
                env=env,
            ).stdout
        )
        time.sleep(max(0.0, due_at.timestamp() - time.time()) + 0.2)
        automation_status = json.loads(
            run_ash("cron", "status", "--json", cwd=workspace, env=env).stdout
        )
        assert automation_status["active_jobs"] == 3
        assert automation_status["workers"] == []
        worker_once = json.loads(
            run_ash(
                "cron",
                "worker",
                "--once",
                "--json",
                cwd=workspace,
                env=env,
                expected=1,
            ).stdout
        )
        assert worker_once == {
            "cancelled": 0,
            "completed": 1,
            "failed": 1,
            "interrupted": 0,
            "ok": False,
            "skipped": 0,
            "stopped": False,
            "succeeded": 0,
        }
        history = json.loads(
            run_ash(
                "cron",
                "history",
                due["job_id"],
                "--json",
                cwd=workspace,
                env=env,
            ).stdout
        )
        assert len(history) == 1
        assert history[0]["status"] == "failed"
        assert history[0]["finished_at"] is not None

        doctor = json.loads(
            run_ash("doctor", "--json", cwd=workspace, env=env).stdout
        )
        automation_check = next(
            check for check in doctor["checks"] if check["name"] == "automation"
        )
        assert automation_check["status"] == "warn"
        assert "recent worker heartbeat count: 0" in automation_check["message"]

        server_env = dict(env)
        server_env["ASH_SERVER_TOKEN"] = "0123456789abcdef"
        server = run_ash("serve", cwd=workspace, env=server_env, expected=2)
        from ash.install import pipx_install_command

        assert pipx_install_command("server") in server.stderr
        assert "pipx install" not in server.stderr

    print("minimal installed-wheel smoke passed")


if __name__ == "__main__":
    main()
