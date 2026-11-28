"""Structural navigation must leave runway for immutable-replay coding turns."""

from __future__ import annotations

import io
import shlex
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from ash.config import AshConfig
from ash.context.history import ContextBudgetExceededError
from ash.core.checkpoints import FileCheckpointMiddleware
from ash.core.loop import AshLoop
from ash.core.secret_middleware import SecretRedactionMiddleware
from ash.core.session import SessionStore
from ash.providers.base import StreamChunk
from ash.providers.capabilities import ProviderCapabilities
from ash.providers.openai_chatgpt import OpenAIChatGPTProvider
from ash.providers.openai_chatgpt_auth import ChatGPTAuthSession, ChatGPTCredentialStore
from ash.providers.replay_state import ProviderReplayCredentialIdentity
from ash.repo.repomap import RepoMap
from ash.safety.guard import SafetyGuard
from ash.tools.command import RunCommandTool
from ash.tools.filesystem import ReadFileTool, ReplaceFileContentTool
from ash.tools.symbols import FindReferencesTool, FindSymbolTool
from ash.ui.headless import HeadlessUI


@pytest.mark.asyncio
@pytest.mark.parametrize("large", [False, True])
async def test_structural_navigation_preserves_coding_runway(
    tmp_path: Path, monkeypatch, large
):
    monkeypatch.setenv("ASH_ENABLE_TIKTOKEN_DOWNLOAD", "0")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    name = "target_" + "definition_" * 8
    directory = workspace / ("package_" + "long_path_" * 11)
    directory.mkdir()
    for i in range(60 if large else 2):
        (directory / f"module_{i:03}.py").write_text(
            (f"def {name}():\n    return 1\n\ndef caller():\n    return {name}()\n\n")
            * (7 if large else 1)
        )
    target = workspace / "value.py"
    target.write_text("VALUE = 1\n")
    command = (
        shlex.quote(sys.executable)
        + " -c "
        + shlex.quote(
            "from pathlib import Path; assert Path('value.py').read_text() == 'VALUE = 2\\n'; "
            "p=Path('marker.txt'); assert not p.exists(); p.write_text('once'); print('VERIFIED')"
        )
    )
    guard = SafetyGuard(workspace)
    repo_map = RepoMap(workspace)
    store = SessionStore(tmp_path / "session.db")

    class Provider(OpenAIChatGPTProvider):
        _ash_declared_capabilities = ProviderCapabilities(
            native_tools=True,
            context_window=32_768,
            max_input_tokens=29_768,
            max_output_tokens=3_000,
        )

        def __init__(self):
            super().__init__(
                "gpt-6-luna",
                auth_session=ChatGPTAuthSession(
                    store=ChatGPTCredentialStore(tmp_path / "synthetic-auth")
                ),
            )
            self.states = []
            self.previous = []
            self.requests = 0

        def replay_credential_identity(self):
            return ProviderReplayCredentialIdentity.from_secret(
                "synthetic-structural-runway", scope=("structural-runway",)
            )

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert [
                m["provider_state"] for m in messages if m.get("provider_state")
            ] == self.states
            assert messages[1 : 1 + len(self.previous)] == self.previous
            self.previous = deepcopy(messages[1:])
            n = self.requests
            self.requests += 1
            if n == 0:
                calls = [
                    ("find_symbol", {"query": name, "max_results": 500}),
                    ("find_references", {"query": name, "max_results": 500}),
                    ("read_file", {"file_path": "value.py"}),
                ]
            elif n == 1:
                history = repr(messages)
                assert "module_000.py" in history and "VALUE = 1" in history
                assert (
                    "context budget truncated structural results" in history
                ) is large
                calls = [
                    (
                        "replace_file_content",
                        {
                            "file_path": "value.py",
                            "target_content": "VALUE = 1",
                            "replacement_content": "VALUE = 2",
                        },
                    )
                ]
            elif n == 2:
                assert target.read_text() == "VALUE = 2\n"
                calls = [("run_command", {"command_line": command})]
            else:
                assert n == 3 and (workspace / "marker.txt").read_text() == "once"
                yield StreamChunk(content="Edited and verified.", is_done=True)
                return
            state = [
                {
                    "type": "reasoning",
                    "id": f"rs-{n}",
                    "summary": [],
                    "status": "completed",
                    "encrypted_content": "Ab0_" * 600,
                }
            ]
            self.states.append(state)
            yield StreamChunk(
                native_tool_calls=[
                    {"id": f"call-{n}-{i}", "name": tool, "arguments": args}
                    for i, (tool, args) in enumerate(calls)
                ],
                provider_state=state,
                is_done=True,
            )

    provider = Provider()
    approvals = []

    async def approve(tool, args):
        approvals.append(tool)
        return tool in {
            "read_file",
            "find_symbol",
            "find_references",
            "replace_file_content",
        } or (tool == "run_command" and args == {"command_line": command})

    loop = AshLoop(
        store,
        provider,
        guard,
        HeadlessUI(output_format="stream-json", stream=io.StringIO()),
        workspace,
        tools={
            "find_symbol": FindSymbolTool(guard, repo_map),
            "find_references": FindReferencesTool(guard, repo_map),
            "read_file": ReadFileTool(guard),
            "replace_file_content": ReplaceFileContentTool(guard),
            "run_command": RunCommandTool(guard, project_root=workspace),
        },
        config=AshConfig(
            model="openai/gpt-6-luna",
            workspace_root=workspace,
            db_directory=tmp_path / "db",
            memory_backend="off",
            max_context_tokens=32_768,
            max_completion_tokens=3_000,
        ),
        on_tool_approval=approve,
    )

    def checkpoint_context():
        if loop.current_session is None or loop.turn_context is None:
            return None
        return (
            loop.current_session.session_id,
            loop.turn_context.turn_id,
            str(loop.turn_context.get("tool_call_id", "")),
        )

    loop.tool_middlewares.extend(
        [
            FileCheckpointMiddleware(store, guard, checkpoint_context),
            SecretRedactionMiddleware(),
        ]
    )
    try:
        session = await loop.start_session()
        try:
            result = await loop.run_turn(
                "Locate definitions and uses, inspect value.py, edit it and verify the change."
            )
        except ContextBudgetExceededError as exc:
            saved = store.load_session(session.session_id)
            assert not store.verify_audit_log(session.session_id)
            assert [
                m.metadata["provider_state"]
                for m in saved.messages
                if m.metadata.get("provider_state")
            ] == provider.states
            assert not (workspace / "marker.txt").exists()
            pytest.fail(
                f"structural navigation overflowed: {exc.required_tokens}/{exc.limit}, replay_preserved={exc.provider_replay_state_preserved}, requests={provider.requests}"
            )
        assert result == "Edited and verified." and provider.requests == 4
        saved = store.load_session(session.session_id)
        assert not store.verify_audit_log(session.session_id)
        assert [
            m.metadata["provider_state"]
            for m in saved.messages
            if m.metadata.get("provider_state")
        ] == provider.states
        assert approvals.count("run_command") == 1
        assert target.read_text() == "VALUE = 2\n"
        assert (workspace / "marker.txt").read_text() == "once"
        contexts = [
            e.event["current"]
            for e in store.list_runtime_events(session.session_id)
            if e.event.get("type") == "context.usage"
            and e.event.get("assembly_purpose") == "request"
        ]
        print("structural journey", large, contexts)
    finally:
        await loop.aclose()
