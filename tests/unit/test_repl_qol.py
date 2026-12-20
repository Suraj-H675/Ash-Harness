from __future__ import annotations

import builtins
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ash.cli import _repl, _session_usage_lines
from ash.core.checkpoints import RecoverySummary
from ash.core.session import (
    Message,
    SessionStore,
    SessionStorageError,
    SessionUsage,
    ToolCallRecord,
    get_db_connection,
)
from ash.safety.guard import SafetyGuard
from ash.safety.policy import PermissionMode, PermissionPolicy
from ash.tools.base import ToolResult


def _install_frontend(
    monkeypatch: pytest.MonkeyPatch,
    commands,
    *,
    turn_inputs: list[str] | None = None,
    turn_metadata: list[dict | None] | None = None,
    session_loads: list | None = None,
    choice_ui: bool = True,
):
    class FakeTerminalUI:
        transcript = None

        def __init__(self, *args, **kwargs) -> None:
            pass

        def write_status(self, text: str, *, error: bool = False) -> None:
            builtins.print(
                text,
                end="",
                file=__import__("sys").stderr if error else None,
            )

        def load_session_transcript(self, session) -> None:
            if session_loads is not None:
                session_loads.append(
                    None
                    if session is None
                    else (
                        session.session_id,
                        [message.content for message in session.messages],
                    )
                )

    class FakePromptInput:
        interactive = False
        supports_full_screen_ui = False

        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs
            self.supports_choice_ui = choice_ui

        def _next_input(self) -> str:
            answer = next(commands)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        async def read(self, prompt: str) -> str:
            del prompt
            return self._next_input()

        async def choose(self, _title, _options, **_kwargs) -> str:
            return self._next_input()

        def set_extra_commands(self, commands) -> None:
            del commands

    class FakeStatusLine:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def left(self) -> str:
            return ""

        def context_usage(self) -> tuple[int, int]:
            return (0, 1)

    class FakeNotifier:
        def __init__(self, *args, **kwargs) -> None:
            pass

    class FakeTurnController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(
            self, user_input: str, *, user_metadata=None,
            direct_interactive_input: bool = False,
        ) -> str:
            del direct_interactive_input
            if turn_inputs is not None:
                turn_inputs.append(user_input)
            if turn_metadata is not None:
                turn_metadata.append(user_metadata)
            return "ok"

    class FakePrinter:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __call__(self, *values, sep=" ", end="\n", file=None, flush=False):
            builtins.print(*values, sep=sep, end=end, file=file, flush=flush)

    monkeypatch.setattr("ash.ui.terminal.TerminalUI", FakeTerminalUI)
    monkeypatch.setattr("ash.ui.prompt.PromptInput", FakePromptInput)
    monkeypatch.setattr("ash.ui.status.StatusLine", FakeStatusLine)
    monkeypatch.setattr("ash.ui.notifications.TerminalNotifier", FakeNotifier)
    monkeypatch.setattr(
        "ash.ui.turn_input.InteractiveTurnController", FakeTurnController
    )
    monkeypatch.setattr("ash.ui.output.ReplPrinter", FakePrinter)
    return FakeTerminalUI


def _config(tmp_path: Path, **overrides):
    values = {
        "model": "ollama/test-model",
        "fallback_models": [],
        "custom_providers": {},
        "workspace_root": tmp_path,
        "input_mode": "emacs",
        "keybindings": {},
        "theme": "dark",
        "no_color": True,
        "reduced_motion": False,
        "screen_reader_mode": False,
        "show_token_meter": False,
        "notification_method": "off",
        "notification_events": (),
        "notification_include_preview": False,
        "sandbox_backend": "auto",
        "memory_backend": "off",
        "sandbox_docker_image": "ash-sandbox:latest",
        "sandbox_docker_memory_mb": 4096,
        "sandbox_docker_cpus": 2.0,
        "allow_unsafe_plugin_runtime": False,
        "allow_unsafe_auto_approve": False,
        "safety_tier": "interactive",
        "attachment_token_budget": 1024,
        "exclude_discovered_skills": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def _run_repl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands,
    *,
    session_store: SessionStore | None = None,
    current_session=None,
    tools: dict | None = None,
    safety_tier: str = "interactive",
    active_model_id: str = "ollama/test-model",
    vision: bool = False,
    config_overrides: dict | None = None,
    turn_inputs: list[str] | None = None,
    turn_metadata: list[dict | None] | None = None,
    session_loads: list | None = None,
    session_starts: list[str | None] | None = None,
    recovery_on_resume: RecoverySummary | None = None,
    choice_ui: bool = True,
    effort_updates: list[str | None] | None = None,
) -> int:
    ui_type = _install_frontend(
        monkeypatch,
        commands,
        turn_inputs=turn_inputs,
        turn_metadata=turn_metadata,
        session_loads=session_loads,
        choice_ui=choice_ui,
    )
    monkeypatch.setattr("ash.safety.trust.is_workspace_trusted", lambda root: False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    store = session_store or SessionStore(tmp_path / "repl-test-sessions.db")
    config = _config(tmp_path, **(config_overrides or {}))
    loop = SimpleNamespace(
        ui=ui_type(),
        exclude_discovered_skills=config.exclude_discovered_skills,
        project_root=tmp_path,
        repo_map=None,
        _mcp_runtime=None,
        _mcp_configs={},
        safety_guard=SafetyGuard(tmp_path),
        tools=tools or {},
        current_session=current_session,
        current_goal=None,
        session_store=store,
        active_model_id=active_model_id,
        reasoning_effort_label="effort unavailable",
        provider=SimpleNamespace(
            capabilities=SimpleNamespace(
                vision=vision, native_tools=False, reasoning=False, local=True
            ),
            count_tokens=lambda text: len(text),
        ),
        provider_circuit_breaker=SimpleNamespace(
            snapshot=lambda _key: {"open": False, "failures": 0}
        ),
        _provider_circuit_key="test",
        recovered_turns=0,
        recovery_summary=None,
        permission_policy=PermissionPolicy(safety_tier),
        safety_tier=safety_tier,
        notify_permission_rules_changed=lambda **_kwargs: None,
        _last_context_tokens=0,
        _last_context_maximum=1024,
        _last_context_budget=None,
        last_turn_usage={
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cache_hit_rate": 0.0,
            "usage_source": "unavailable",
        },
    )

    async def start_session(
        session_id: str | None = None, *, _report_closed_candidate_rejection: bool = False,
    ):
        if session_starts is not None:
            session_starts.append(session_id)
        session = (
            store.create_session(str(tmp_path), model=active_model_id)
            if session_id is None
            else store.load_session(session_id)
        )
        loop.current_session = session
        if session_id is not None and recovery_on_resume is not None:
            loop.recovery_summary = recovery_on_resume
            loop.recovered_turns = recovery_on_resume.interrupted_turns
        return session

    loop.start_session = start_session

    def set_permission_mode(mode):
        resolved = PermissionMode(mode)
        loop.permission_policy = PermissionPolicy(
            resolved,
            managed_rules=loop.permission_policy.managed_rules,
            persistent_rules=loop.permission_policy.persistent_rules,
            session_rules=loop.permission_policy.session_rules,
        )
        loop.safety_tier = resolved.value
        config.safety_tier = resolved.value
        loop.ui.safety_tier = resolved.value
        if loop.current_session is not None:
            store.update_session_permission_mode(
                loop.current_session.session_id, resolved.value
            )
            loop.current_session.permission_mode = resolved.value
        return resolved

    loop.set_permission_mode = set_permission_mode
    if effort_updates is not None:
        loop.reasoning_effort = "medium"
        loop.reasoning_effort_label = "effort medium"
        loop.provider.capabilities.reasoning_effort = SimpleNamespace(
            default="medium", supported=("low", "medium", "high", "xhigh"),
        )

        def set_reasoning_effort(value: str | None) -> None:
            effort_updates.append(value)
            loop.reasoning_effort = value
            loop.reasoning_effort_label = f"effort {value or 'medium'}"

        loop.set_reasoning_effort = set_reasoning_effort
    return await _repl(loop, config, SimpleNamespace())


def _persist_turn(
    store: SessionStore,
    session,
    turn_id: str,
    messages: tuple[Message, ...],
) -> None:
    for message in messages:
        store.save_message(session.session_id, message, turn_id=turn_id)
        session.messages.append(message)


@pytest.mark.asyncio
async def test_mcp_tasks_command_shows_retained_handles_without_live_servers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    turn_id = "turn-unknown"
    call_id = "call-unknown"
    store.save_mcp_task(
        task_id="remote-task-unknown",
        session_id=session.session_id,
        turn_id=turn_id,
        call_id=call_id,
        server_name="billing",
        remote_tool_name="refund",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task={
            "taskId": "remote-task-unknown",
            "status": "working",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60_000,
        },
        answered_inputs={},
    )
    store.finalize_tool_call_with_message(
        session.session_id,
        ToolCallRecord(
            call_id=call_id,
            tool_name="mcp__billing__refund",
            arguments={},
            approved=True,
            executed=True,
            dispatched=True,
            error="Tool outcome is ambiguous; Ash did not retry.",
            timestamp=datetime.now(timezone.utc),
        ),
        Message(
            role="tool",
            content="remote result not received",
            timestamp=datetime.now(timezone.utc),
            metadata={"call_id": call_id},
        ),
        turn_id=turn_id,
        archive_ambiguous_mcp_task=True,
    )
    store.save_mcp_task(
        task_id="remote-task-active",
        session_id=session.session_id,
        turn_id="turn-active",
        call_id="call-active",
        server_name="billing",
        remote_tool_name="reconcile",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task={
            "taskId": "remote-task-active",
            "status": "input_required",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60_000,
        },
        answered_inputs={},
    )

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/mcp tasks", "/exit")),
        session_store=store,
        current_session=session,
    ) == 0

    output = capsys.readouterr().out
    assert "Locally stored MCP task handles" in output
    assert "not queried" in output
    assert "remote-task-unknown" in output
    assert "remote-task-active" in output
    assert "ambiguous billing" in output
    assert "active billing" in output
    assert "last observed status" in output
    assert "No live MCP servers." in output


@pytest.mark.asyncio
async def test_repl_session_commands_escape_metadata_and_recover_from_invalid_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    store.rename_session(session.session_id, "original\x1b[2J\u202eforged\u202c")
    session.title = store.load_session(session.session_id).title
    store.fork_session(
        session.session_id,
        branch_name="branch\x1b[3J\u202ehidden\u202c",
    )

    commands = iter(
        (
            "/status",
            "/sessions",
            "/tree",
            "/rename new\x1b[2J\u202elabel\u202c",
            "/rename " + "x" * 257,
            "/rename Debug sk-proj-abcdefghijklmnopqrstuvwxyz",
            "/rename Safe title",
            "/fork next\x1b[2J\u202ebranch\u202c",
            "/exit",
        )
    )
    assert await _run_repl(
        tmp_path,
        monkeypatch,
        commands,
        session_store=store,
        current_session=session,
    ) == 0

    capture = capsys.readouterr()
    assert "\x1b" not in capture.out
    assert "\u202e" not in capture.out
    assert "original\\x1b[2J\\u202eforged\\u202c" in capture.out
    assert "Title: original\\x1b[2J\\u202eforged\\u202c" in capture.out
    assert "branch\\x1b[3J\\u202ehidden\\u202c" in capture.out
    assert "Renamed session to new\\x1b[2J\\u202elabel\\u202c" in capture.out
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in capture.out
    assert "Renamed session to Debug [REDACTED]" in capture.out
    assert "Forked next\\x1b[2J\\u202ebranch\\u202c" in capture.out
    assert "session title cannot exceed 256 characters" in capture.err
    assert "Renamed session to Safe title" in capture.out
    assert store.load_session(session.session_id).title == "Safe title"


@pytest.mark.asyncio
async def test_session_switch_commands_all_load_the_selected_transcript_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    active = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    _persist_turn(
        store,
        active,
        "active-turn",
        (
            Message(role="user", content="active question", timestamp=now),
            Message(role="assistant", content="active answer", timestamp=now),
        ),
    )
    export_path = tmp_path / "selected.jsonl"
    export_path.write_text(store.export_session(active.session_id), encoding="utf-8")
    loaded: list = []
    started: list[str | None] = []

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(
            (
                "/new",
                "/clear",
                "/reset",
                f"/resume {active.session_id}",
                "/fork",
                "/rewind 1",
                f"/import {export_path}",
                "/retry",
                "exit",
            )
        ),
        session_store=store,
        current_session=store.load_session(active.session_id),
        session_loads=loaded,
        session_starts=started,
    ) == 0

    assert len(loaded) == 9  # initial hydration plus all eight view replacements
    assert loaded[0][0] == active.session_id
    assert loaded[1][0] != active.session_id and loaded[1][1] == []
    assert loaded[2][0] != loaded[1][0] and loaded[2][1] == []
    assert loaded[3][0] != loaded[2][0] and loaded[3][1] == []
    assert loaded[4] == (active.session_id, ["active question", "active answer"])
    assert loaded[5][1] == ["active question", "active answer"]
    assert loaded[6][1] == ["active question"]
    assert loaded[7][0] != active.session_id
    assert loaded[7][1] == ["active question", "active answer"]
    assert loaded[8][1] == []
    assert started == [
        None,
        None,
        None,
        active.session_id,
        loaded[5][0],
        loaded[7][0],
    ]


@pytest.mark.asyncio
async def test_resume_accepts_multiword_session_title_without_quoting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    current = store.create_session(str(tmp_path), model="ollama/test-model")
    target = store.create_session(str(tmp_path), model="ollama/test-model")
    store.rename_session(target.session_id, "Auth refactor")
    started: list[str | None] = []

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/resume Auth refactor", '/resume "Auth refactor"', "/exit")),
        session_store=store,
        current_session=current,
        session_starts=started,
    ) == 0

    assert started == [target.session_id, target.session_id]
    output = capsys.readouterr()
    assert "Usage: /resume" not in output.err
    assert output.out.count("Resumed chat.") == 2


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX session model lease")
@pytest.mark.parametrize(
    "route_outcome",
    [
        "rejected-default",
        "available-default",
        "late-tool-error",
        "active-route-error",
        "aliased-active",
        "close-error",
        "unopted",
    ],
)
async def test_new_chat_prepares_default_route_before_leaving_current_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    route_outcome: str,
) -> None:
    import asyncio

    from ash.config import AshConfig
    from ash.core.loop import AshLoop
    from ash.providers.base import ProviderABC, ProviderCapabilityError

    class Route(ProviderABC):
        provider_family = "ollama"

        def __init__(self, model: str, *, reject: bool = False, close_error: bool = False) -> None:
            self._model_name = model
            self.reject = reject
            self.close_error = close_error
            self.closed = asyncio.Event()

        @property
        def model_name(self) -> str:
            return self._model_name

        def count_tokens(self, text) -> int:
            return len(text)

        async def detect_capabilities(self, *, refresh=False):
            if self.reject:
                raise ProviderCapabilityError("fixture default route cannot negotiate")
            return self.capabilities

        async def stream_chat(self, *args, **kwargs):
            pytest.fail("no model may receive a fixture request")
            yield

        async def aclose(self) -> None:
            if self.close_error:
                raise ProviderCapabilityError("fixture rejected candidate close failed")
            self.closed.set()

    loaded: list[tuple[str, list[str]]] = []
    frontend = _install_frontend(
        monkeypatch, iter(("/new", "/rename after new", "/exit")), session_loads=loaded,
    )

    class UI(frontend):
        def emit_event(self, _event) -> None:
            pass

    monkeypatch.setattr("ash.safety.trust.is_workspace_trusted", lambda root: False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = AshConfig(
        model="ollama/default",
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        memory_backend="off",
    )
    store = SessionStore(config.db_directory / "sessions.db")
    original = Route("default")
    candidates: list[Route] = []

    def factory(next_config):
        model = next_config.model.partition("/")[2]
        if model == "default" and route_outcome == "aliased-active":
            candidates[-1].reject = True
            return candidates[-1]
        replacement = Route(
            model,
            reject=model == "default" and route_outcome in {"rejected-default", "close-error", "unopted"},
            close_error=model == "default" and route_outcome == "close-error",
        )
        candidates.append(replacement)
        return replacement

    loop = AshLoop(
        store, original, SafetyGuard(tmp_path), UI(), tmp_path,
        provider_factory=factory, config=config,
    )
    try:
        source = await loop.start_session()
        if route_outcome == "active-route-error":
            original.reject = True
            with pytest.raises(ProviderCapabilityError, match="fixture default route cannot negotiate"):
                await _repl(loop, config, SimpleNamespace())
            assert not candidates
            assert "Renamed session" not in capsys.readouterr().out
            return

        loop.switch_model("ollama/temporary")
        await asyncio.wait_for(original.closed.wait(), timeout=2)
        temporary = loop.provider
        assert loop.active_model_id == "ollama/temporary"

        if route_outcome == "aliased-active":
            with pytest.raises(ProviderCapabilityError, match="fixture default route cannot negotiate"):
                await _repl(loop, config, SimpleNamespace())
            assert "Renamed session" not in capsys.readouterr().out
            assert loop.current_session is source and loop.provider is temporary
            assert not temporary.closed.is_set()
            return

        if route_outcome == "unopted":
            with pytest.raises(ProviderCapabilityError, match="fixture default route cannot negotiate") as failure:
                await loop.start_session()
            assert type(failure.value) is ProviderCapabilityError
            assert candidates[-1].closed.is_set()
            return

        if route_outcome == "close-error":
            with pytest.raises(ProviderCapabilityError, match="fixture rejected candidate close failed"):
                await _repl(loop, config, SimpleNamespace())
            assert loop.current_session is source and loop.provider is temporary
            assert "Renamed session" not in capsys.readouterr().out
            return

        if route_outcome == "late-tool-error":
            async def fail_after_publication():
                assert loop.current_session is not source
                assert loop.active_model_id == "ollama/default"
                raise ProviderCapabilityError("fixture tool startup after publishing")

            monkeypatch.setattr(loop, "_start_runtime_tools", fail_after_publication)
            with pytest.raises(ProviderCapabilityError, match="fixture tool startup after publishing"):
                await _repl(loop, config, SimpleNamespace())
            assert "Renamed session" not in capsys.readouterr().out
            assert loaded == [(source.session_id, [])]
            assert store.load_session(source.session_id).title == source.title
            return

        assert await _repl(loop, config, SimpleNamespace()) == 0
        output = capsys.readouterr()
        assert loop.current_session is not None
        assert len(candidates) == 2 and candidates[-1].model_name == "default"
        assert "Renamed session to after new" in output.out
        if route_outcome == "available-default":
            assert output.err == ""
            assert loop.current_session is not source
            assert loop.active_model_id == "ollama/default"
            assert len(loaded) == 2
            assert store.load_session(source.session_id).title == source.title
        else:
            assert "fixture default route cannot negotiate" in output.err
            assert "New chat started." not in output.out
            assert loop.current_session is source
            assert loop.provider is temporary
            assert not temporary.closed.is_set()
            assert candidates[-1].closed.is_set()
            assert loaded == [(source.session_id, [])]
            assert store.load_session(source.session_id).title == "after new"
            assert [
                item.session_id for item in store.list_sessions(project_path=str(tmp_path))
            ] == [source.session_id]
    finally:
        await loop.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX advisory lock regression")
async def test_resume_busy_session_leaves_active_repl_usable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "sessions.db"
    store = SessionStore(database)
    active = store.create_session(str(tmp_path))
    target = store.create_session(str(tmp_path))
    owner = SessionStore(database)
    held = owner.acquire_session_runtime_lease(target.session_id)
    load = store.load_session
    loaded: list[tuple[str, list[str]]] = []

    def load_with_runtime_lease(session_id: str):
        lease = store.acquire_session_runtime_lease(session_id)
        try:
            return load(session_id)
        finally:
            lease.close()

    monkeypatch.setattr(store, "load_session", load_with_runtime_lease)
    try:
        assert await _run_repl(
            tmp_path,
            monkeypatch,
            iter((f"/resume {target.session_id}", "/rename current stays open", "/exit")),
            session_store=store,
            current_session=active,
            session_loads=loaded,
        ) == 0
        result = capsys.readouterr()
        assert "active in another Ash process" in result.err
        assert "Wait for the other Ash process" in result.err
        assert "Resumed chat." not in result.out
        assert "Renamed session to current stays open" in result.out
        assert loaded == [(active.session_id, [])]
        assert load(active.session_id).title == "current stays open"
        assert load(target.session_id).title == target.title
    finally:
        held.close()


@pytest.mark.asyncio
async def test_resume_still_propagates_a_storage_error_after_session_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash import cli

    store = SessionStore(tmp_path / "sessions.db")
    active = store.create_session(str(tmp_path))
    target = store.create_session(str(tmp_path))
    sync = cli._sync_repl_model_config
    loaded: list[tuple[str, list[str]]] = []

    def fail_after_switch(config, loop):
        if loop.current_session.session_id == target.session_id:
            raise SessionStorageError("fixture storage error after transition")
        sync(config, loop)

    monkeypatch.setattr(cli, "_sync_repl_model_config", fail_after_switch)
    with pytest.raises(SessionStorageError, match="fixture storage error after transition"):
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter((f"/resume {target.session_id}", "/rename must not run", "/exit")),
            session_store=store,
            current_session=active,
            session_loads=loaded,
        )
    assert loaded == [(active.session_id, [])]
    assert store.load_session(target.session_id).title == target.title


@pytest.mark.asyncio
async def test_resume_shows_recovery_attention_after_loading_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    current = store.create_session(str(tmp_path), model="ollama/test-model")
    interrupted = store.create_session(str(tmp_path), model="ollama/test-model")
    _save_attention_report(store, interrupted.session_id, "recovered-this-time")
    summary = RecoverySummary(
        interrupted_turns=1,
        unknown_calls=("run_command",),
    )

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter((f"/resume {interrupted.session_id}", "/exit")),
        session_store=store,
        current_session=current,
        recovery_on_resume=summary,
    ) == 0

    output = capsys.readouterr()
    assert "Resumed chat." in output.out
    assert "1 unknown tool outcome(s)" in output.err
    assert output.err.count("Run /recovery") == 1
    assert "Saved recovery needs attention" not in output.err
    assert "before retrying side effects" in output.err


def _save_attention_report(
    store: SessionStore, session_id: str, turn_id: str, *, status: str = "needs_attention",
) -> None:
    store.start_turn(session_id, turn_id, "synthetic interrupted action")
    store.finalize_interrupted_recovery(
        session_id,
        turn_id,
        call_errors={},
        restored_checkpoint_ids=[],
        recovery={
            "turn_id": turn_id,
            "status": status,
            "unknown_calls": (
                [{"call_id": "private-fixture-call", "tool": "run_command"}]
                if status == "needs_attention" else []
            ),
            "unresolved_files": (
                ["private-fixture-path.txt"] if status == "needs_attention" else []
            ),
        },
        recovered_calls=[],
    )


@pytest.mark.parametrize("entry", ["startup", "resume", "status"])
@pytest.mark.asyncio
async def test_repl_surfaces_saved_recovery_attention_without_replaying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, entry: str,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    clean = store.create_session(str(tmp_path), model="ollama/test-model")
    affected = store.create_session(str(tmp_path), model="ollama/test-model")
    other_project = tmp_path / "other-project"
    other_project.mkdir()
    foreign = store.create_session(str(other_project), model="ollama/test-model")
    _save_attention_report(store, affected.session_id, "earlier")
    _save_attention_report(store, affected.session_id, "unrelated", status="interrupted")
    _save_attention_report(store, foreign.session_id, "foreign")
    store.start_turn(affected.session_id, "later-completed", "later completed objective")
    store.complete_turn("later-completed")
    assert store.recoverable_turns(affected.session_id) == []
    saved = store.interrupted_recovery_reports(affected.session_id)
    db_before = Path(store.db_path).read_bytes()
    prompts: list[str] = []
    turn_inputs: list[str] = []
    session_loads: list[tuple[str, list[str]]] = []

    def input_lines():
        prompts.append(capsys.readouterr().err)
        if entry == "resume":
            yield f"/resume {affected.session_id}"
            prompts.append(capsys.readouterr().err)
        yield "/status"
        yield f"/resume {clean.session_id}"
        yield "/status"
        yield "/exit"

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        input_lines(),
        session_store=store,
        current_session=clean if entry == "resume" else affected,
        turn_inputs=turn_inputs,
        session_loads=session_loads,
    ) == 0

    captured = capsys.readouterr()
    warnings = "".join(prompts)
    assert turn_inputs == []
    seen_session_ids = [clean.session_id] if entry == "resume" else []
    seen_session_ids += [affected.session_id, clean.session_id]
    assert [session_id for session_id, _ in session_loads] == seen_session_ids
    assert store.recoverable_turns(affected.session_id) == []
    assert store.interrupted_recovery_reports(affected.session_id) == saved
    assert Path(store.db_path).read_bytes() == db_before
    assert "private-fixture-call" not in warnings + captured.out + captured.err
    assert "private-fixture-path.txt" not in warnings + captured.out + captured.err
    if entry in {"startup", "resume"}:
        if entry == "resume":
            assert "Run /recovery" not in prompts[0]
        assert "1 unknown tool outcome(s); 1 unresolved file(s)" in prompts[-1]
        assert "Run /recovery" in prompts[-1]
        assert "before retrying side effects" in prompts[-1]
    else:
        assert (
            "Recovery attention: 1 unknown tool(s), 1 unresolved file(s)" in captured.out
        )
        assert captured.out.count("Recovery attention: none") == 1


@pytest.mark.parametrize("entry", ["startup", "resume"])
@pytest.mark.asyncio
async def test_repl_handles_malformed_saved_recovery_without_guessing_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, entry: str,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    clean = store.create_session(str(tmp_path), model="ollama/test-model")
    affected = store.create_session(str(tmp_path), model="ollama/test-model")
    store.start_turn(affected.session_id, "malformed", "synthetic interrupted action")
    report = {
        "turn_id": "malformed",
        "status": "needs_attention",
        "unknown_calls": None if entry == "startup" else [],
        "unresolved_files": (
            [] if entry == "startup" else "private-fixture-malformed-value"
        ),
    }
    store.finalize_interrupted_recovery(
        affected.session_id,
        "malformed",
        call_errors={},
        restored_checkpoint_ids=[],
        recovery=report,
        recovered_calls=[],
    )
    assert store.interrupted_recovery_reports(affected.session_id) == [report]
    assert store.recoverable_turns(affected.session_id) == []
    database = Path(store.db_path)
    before = database.read_bytes()
    turns: list[str] = []
    commands = ["/status", "/settings", "/exit"]
    if entry == "resume":
        commands.insert(0, f"/resume {affected.session_id}")

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(commands),
        session_store=store,
        current_session=affected if entry == "startup" else clean,
        turn_inputs=turns,
    ) == 0

    output = capsys.readouterr()
    assert output.err.count("Saved recovery reports are unavailable") == 1
    assert "Recovery attention: unavailable (see /recovery)" in output.out
    assert "Recovery attention: none" not in output.out
    assert "private-fixture-malformed-value" not in output.out + output.err
    assert "Active runtime settings:" in output.out
    if entry == "resume":
        assert "Resumed chat." in output.out
    assert turns == []
    assert store.interrupted_recovery_reports(affected.session_id) == [report]
    assert database.read_bytes() == before


@pytest.mark.parametrize("storage_error", [False, True])
@pytest.mark.asyncio
async def test_saved_recovery_lookup_failure_does_not_claim_no_attention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, storage_error: bool,
) -> None:
    from sqlite3 import OperationalError

    store = SessionStore(tmp_path / "sessions.db")
    active = store.create_session(str(tmp_path), model="ollama/test-model")

    def unavailable(session_id: str):
        assert session_id == active.session_id
        error = SessionStorageError if storage_error else OperationalError
        raise error("private-fixture-database-detail")

    monkeypatch.setattr(store, "interrupted_recovery_reports", unavailable)
    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/status", "/settings", "/exit")),
        session_store=store,
        current_session=active,
    ) == 0
    output = capsys.readouterr()
    assert "Saved recovery reports are unavailable" in output.err
    assert "Recovery attention: unavailable (see /recovery)" in output.out
    assert "Recovery attention: none" not in output.out
    assert "private-fixture-database-detail" not in output.out + output.err


@pytest.mark.asyncio
async def test_prune_preserves_current_session_tree_while_deleting_other_expired_trees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    current = store.create_session(str(tmp_path), model="ollama/test-model")
    child = store.fork_session(current.session_id, branch_name="work")
    expired = store.create_session(str(tmp_path), model="ollama/test-model")
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/sessions prune 30", "/exit")),
        session_store=store,
        current_session=current,
    ) == 0

    assert store.load_session(current.session_id).session_id == current.session_id
    assert store.load_session(child.session_id).session_id == child.session_id
    with pytest.raises(KeyError, match="Session not found"):
        store.load_session(expired.session_id)
    assert "Deleted 1 expired session(s)." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_import_uses_current_runtime_model_not_exported_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "import-model.db")
    import_path = tmp_path / "foreign.jsonl"
    import_path.write_text(
        '{"schema_version":1,"type":"session","title":"Foreign",'
        '"model":"untrusted-provider/expensive-model"}\n'
        '{"schema_version":1,"type":"message","role":"user",'
        '"content":"hello","timestamp":"2026-01-01T00:00:00+00:00",'
        '"metadata":{}}\n',
        encoding="utf-8",
    )
    loads: list = []

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter((f"/import {import_path}", "exit")),
        session_store=store,
        active_model_id="ollama/test-model",
        session_loads=loads,
    ) == 0

    imported_id = loads[-1][0]
    assert store.load_session(imported_id).model == "ollama/test-model"


@pytest.mark.parametrize("failure_phase", ["busy", "late", "before-save", "wrong-target"])
def test_repl_import_reports_saved_session_only_if_the_old_prompt_is_still_valid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_phase: str,
) -> None:
    pytest.importorskip("fcntl")

    from ash import runtime
    from ash.cli import main
    from ash.core.loop import AshLoop
    from ash.core.session import SessionRuntimeBusyError
    from ash.providers.base import ProviderABC
    from ash.ui.prompt import PromptInput

    work = tmp_path / "workspace"
    work.mkdir()
    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    original = store.create_session(str(work), model="lmstudio/local-fixture")
    store.save_message(original.session_id, Message(
        role="user", content="prior conversation", timestamp=datetime.now(timezone.utc),
    ))
    source = work / "import.jsonl"
    source.write_text(
        '{"schema_version":1,"type":"session","title":"Synthetic import"}\n'
        '{"schema_version":1,"type":"message","role":"user",'
        '"content":"detached transcript","timestamp":"2026-12-01T00:00:00+00:00"}\n',
        encoding="utf-8",
    )
    observed: list[tuple[str, str]] = []
    commands = iter(("/import import.jsonl", "/settings", "/exit"))
    user_history_at_prompt: list[tuple[str, ...]] = []
    imported_ids: list[str] = []
    leases = []
    runtimes: list[runtime.RuntimeComponents] = []

    class InertProvider(ProviderABC):
        provider_family = "lmstudio"
        model_name = "local-fixture"

        def count_tokens(self, text: str) -> int:
            return len(text)

        def stream_chat(self, *_args: object, **_kwargs: object):
            pytest.fail("offline import fixture must not invoke a model")

    build_runtime = runtime.build_runtime
    import_session = SessionStore.import_session_jsonl
    start_session = AshLoop.start_session

    def build_inert_runtime(config, ui, *, session_store, **_kwargs):
        components = build_runtime(
            config, ui, provider=InertProvider(), session_store=session_store,
            runtime_capability_profile=runtime.RuntimeCapabilityProfile.TURN_ONLY,
            run_maintenance=False,
        )
        runtimes.append(components)
        return components

    def import_then_hold(self, *args, **kwargs):
        if failure_phase == "before-save":
            raise SessionRuntimeBusyError(original.session_id)
        imported = import_session(self, *args, **kwargs)
        imported_ids.append(imported.session_id)
        # The real import transaction has returned. A separately opened store
        # holds the target lease before the actual REPL tries to activate it.
        if failure_phase == "busy":
            leases.append(store.acquire_session_runtime_lease(imported.session_id))
        return imported

    async def start_then_fail(self, session_id=None, **kwargs):
        if failure_phase == "wrong-target" and session_id in imported_ids:
            raise SessionRuntimeBusyError(original.session_id)
        activated = await start_session(self, session_id, **kwargs)
        if failure_phase == "late" and session_id in imported_ids:
            raise SessionRuntimeBusyError(session_id)
        return activated

    async def scripted_read(self: PromptInput, *_args, **_kwargs) -> str:
        loop = runtimes[0].loop
        current = loop.current_session
        assert current is not None
        if failure_phase == "busy" and len(observed) == 2:
            # The original prompt remained usable while the saved import was busy.
            # Release only that import's lease, then take the displayed resume path.
            [saved_id] = imported_ids
            assert len(leases) == 1
            leases.pop().close()
            command = f"/resume {saved_id}"
        else:
            command = next(commands)
        observed.append((command, current.session_id))
        user_history_at_prompt.append(tuple(
            entry.content for entry in loop.ui.transcript.snapshot()
            if entry.kind == "user"
        ))
        return command

    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(work))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    monkeypatch.setenv("ASH_SCREEN_READER_MODE", "true")
    monkeypatch.setattr(runtime, "build_runtime", build_inert_runtime)
    monkeypatch.setattr(SessionStore, "import_session_jsonl", import_then_hold)
    monkeypatch.setattr(AshLoop, "start_session", start_then_fail)
    monkeypatch.setattr(PromptInput, "read", scripted_read)
    failure = None
    status = None
    try:
        status = main(["--db-directory", str(database.parent), "--resume", original.session_id])
    except SessionStorageError as exc:
        failure = exc
    finally:
        for lease in leases:
            lease.close()

    output = capsys.readouterr()
    assert "is active in another Ash process" in output.err
    assert "Imported and resumed chat." not in output.out
    assert failure is None, f"unclassified import outcome: {failure}"
    assert observed[0] == ("/import import.jsonl", original.session_id)
    if failure_phase != "busy":
        assert "then retry the operation." in output.err
    if failure_phase == "before-save":
        assert not imported_ids
        assert [s.session_id for s in store.list_sessions(project_path=str(work))] == [
            original.session_id,
        ]
        assert status == 1 and len(observed) == 1
        assert "The transcript is already imported" not in output.err
        return

    assert len(imported_ids) == 1
    saved_id = imported_ids[0]
    assert set(s.session_id for s in store.list_sessions(project_path=str(work))) == {
        original.session_id, saved_id,
    }
    saved = store.load_session(saved_id)
    assert saved.parent_session_id is None
    assert [m.content for m in saved.messages] == ["detached transcript"]
    assert [m.content for m in store.load_session(original.session_id).messages] == [
        "prior conversation",
    ]
    if failure_phase != "busy":
        assert status == 1 and observed == [("/import import.jsonl", original.session_id)]
        assert f"/resume {saved_id}" not in output.err
        assert "The transcript is already imported" not in output.err
        return
    assert status == 0 and observed == [
        ("/import import.jsonl", original.session_id),
        ("/settings", original.session_id),
        (f"/resume {saved_id}", original.session_id),
        ("/exit", saved_id),
    ]
    assert user_history_at_prompt == [
        ("prior conversation",),
        ("prior conversation",),
        ("prior conversation",),
        ("detached transcript",),
    ]
    assert output.out.count("Resumed chat.") == 1
    assert output.err.count(f"/resume {saved_id}") == 1
    assert "The transcript is already imported" in output.err
    assert "Do not run /import again." in output.err
    assert "retry the operation" not in output.err
    assert "Active runtime settings:" in output.out


@pytest.mark.asyncio
async def test_repeated_import_in_skill_excluded_session_never_reads_or_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    from unittest.mock import Mock

    from ash.cli import read_bounded_bytes

    store = SessionStore(tmp_path / "sessions.db")
    current = store.create_session(str(tmp_path), exclude_discovered_skills=True)
    foreign = tmp_path / "transcript.jsonl"
    # A file cannot grant itself a compatible scope.
    foreign.write_text(
        '{"schema_version":1,"type":"session","exclude_discovered_skills":true}\n'
        '{"schema_version":1,"type":"message","role":"user","content":"foreign",'
        '"timestamp":"2026-01-01T00:00:00+00:00"}\n',
        encoding="utf-8",
    )
    reads = Mock(wraps=read_bounded_bytes)
    monkeypatch.setattr("ash.cli.read_bounded_bytes", reads)
    loads: list = []
    starts: list[str | None] = []
    assert await _run_repl(
        tmp_path, monkeypatch, iter((f"/import {foreign}", f"/import {foreign}", "/exit")),
        session_store=store, current_session=current,
        config_overrides={"exclude_discovered_skills": True},
        session_loads=loads, session_starts=starts,
    ) == 0

    assert [s.session_id for s in store.list_sessions(project_path=str(tmp_path))] == [
        current.session_id
    ]
    assert store.load_session(current.session_id).messages == []
    reads.assert_not_called()
    assert starts == [] and loads == [(current.session_id, [])]
    assert capsys.readouterr().err.count("Cannot import with --no-discovered-skills") == 2


@pytest.mark.asyncio
async def test_retry_rewinds_old_answer_and_replays_primary_user_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    _persist_turn(
        store,
        session,
        "retry-turn",
        (
            Message(
                role="user",
                content="retry this request",
                timestamp=now,
                metadata={"source": "test"},
            ),
            Message(
                role="user",
                content="mid-turn steer",
                timestamp=now,
                metadata={"steering": True},
            ),
            Message(role="assistant", content="old answer", timestamp=now),
        ),
    )
    turns: list[str] = []
    metadata: list[dict | None] = []

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/retry", "exit")),
            session_store=store,
            current_session=session,
            turn_inputs=turns,
            turn_metadata=metadata,
        )
        == 0
    )
    assert turns == ["retry this request"]
    assert metadata == [{"source": "test"}]
    assert store.load_session(session.session_id).messages == []


@pytest.mark.asyncio
async def test_retry_refuses_resumed_image_without_image_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    message = Message(
        role="user",
        content="describe @image.png",
        timestamp=datetime.now(timezone.utc),
        metadata={
            "images": [
                {
                    "path": "image.png",
                    "media_type": "image/png",
                    "sha256": "abc",
                }
            ]
        },
    )
    _persist_turn(store, session, "image-turn", (message,))
    turns: list[str] = []

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/retry", "exit")),
            session_store=store,
            current_session=session,
            vision=True,
            turn_inputs=turns,
        )
        == 0
    )
    captured = capsys.readouterr()
    assert turns == []
    assert "Cannot retry the last image turn" in captured.err
    assert "Reattach the image" in captured.err


@pytest.mark.asyncio
async def test_retry_refuses_non_reversible_tool_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    _persist_turn(
        store,
        session,
        "side-effect-turn",
        (
            Message(role="user", content="run the deploy", timestamp=now),
            Message(
                role="assistant",
                content="running it",
                timestamp=now,
                metadata={
                    "tool_calls": [
                        {
                            "call_id": "call-1",
                            "name": "run_command",
                            "arguments": {"command_line": "deploy"},
                        }
                    ]
                },
            ),
        ),
    )
    turns: list[str] = []

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/retry", "exit")),
            session_store=store,
            current_session=session,
            turn_inputs=turns,
        )
        == 0
    )
    assert turns == []
    assert "non-reversible tool(s): run_command" in capsys.readouterr().err
    assert len(store.load_session(session.session_id).messages) == 2


@pytest.mark.asyncio
async def test_retry_restores_direct_file_edit_before_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("before\n", encoding="utf-8")
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    _persist_turn(
        store,
        session,
        "edit-turn",
        (
            Message(role="user", content="update target.txt", timestamp=now),
            Message(
                role="assistant",
                content="updated",
                timestamp=now,
                metadata={
                    "tool_calls": [
                        {
                            "call_id": "write-1",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "target.txt",
                                "content": "after\n",
                            },
                        }
                    ]
                },
            ),
        ),
    )
    store.save_file_checkpoint(
        session.session_id,
        "edit-turn",
        "write_file",
        str(target),
        existed=True,
        before_content=b"before\n",
        before_mode=target.stat().st_mode & 0o777,
        call_id="write-1",
    )
    target.write_text("after\n", encoding="utf-8")
    store.finish_file_checkpoint(
        session.session_id,
        "edit-turn",
        str(target),
        hashlib.sha256(b"after\n").hexdigest(),
        call_id="write-1",
    )
    turns: list[str] = []

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/retry", "exit")),
            session_store=store,
            current_session=session,
            turn_inputs=turns,
        )
        == 0
    )
    assert target.read_text(encoding="utf-8") == "before\n"
    assert turns == ["update target.txt"]
    assert store.load_session(session.session_id).messages == []


def test_usage_lines_distinguish_unknown_price_from_known_subtotal() -> None:
    rendered = _session_usage_lines(
        SessionUsage(
            prompt_tokens=120,
            completion_tokens=30,
            cache_read_tokens=40,
            cache_write_tokens=5,
            cost_usd=0.0123,
            estimated_prompt_tokens=20,
            estimated_completion_tokens=10,
            estimated_cost_usd=0.002,
            pricing_unknown_turns=1,
        )
    )

    assert rendered == (
        "Tokens: 120 prompt, 30 completion (20 prompt, 10 completion estimated)",
        "Prompt cache: 40 read, 5 written",
        "Cost: unknown (known subtotal $0.012300); estimated subtotal $0.002000",
    )


def test_usage_lines_render_complete_known_cost() -> None:
    assert _session_usage_lines(
        SessionUsage(prompt_tokens=10, completion_tokens=5, cost_usd=0.0042)
    ) == (
        "Tokens: 10 prompt, 5 completion",
        "Prompt cache: 0 read, 0 written",
        "Cost: $0.004200",
    )


@pytest.mark.asyncio
async def test_context_command_uses_effective_runtime_ceiling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/context", "exit")),
            config_overrides={
                "max_context_tokens": 4096,
                "max_completion_tokens": 512,
            },
        )
        == 0
    )

    output = capsys.readouterr().out
    assert "Context: ~0/1024 input tokens" in output
    assert "Context: ~0/3584 input tokens" not in output
    assert "Last recorded request assembly: unavailable" in output
    assert "Last dispatched request attempt: unavailable" in output
    assert "Last persisted turn cumulative usage: unavailable" in output


@pytest.mark.asyncio
async def test_status_reports_last_interrupted_turn(tmp_path, monkeypatch, capsys) -> None:
    store = SessionStore(tmp_path / "status.db")
    source = store.create_session(str(tmp_path))
    store.start_turn(source.session_id, "interrupted-turn", "edit and verify")
    store.interrupt_turn("interrupted-turn")
    assert await _run_repl(
        tmp_path, monkeypatch, iter(("/status", "exit")),
        session_store=store, current_session=source,
    ) == 0
    assert "Last turn stopped: interrupted" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_permissions_mode_command_persists_current_session_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    store = SessionStore(tmp_path / "permission-mode-repl.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/permissions plan", "/permissions", "exit")),
            session_store=store,
            current_session=session,
        )
        == 0
    )

    assert store.session_permission_mode(session.session_id) == "plan"
    output = capsys.readouterr().out
    assert "Permission mode: plan" in output
    assert "current Ash session only" in output


@pytest.mark.asyncio
async def test_copy_uses_latest_assistant_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    copied: list[str] = []
    monkeypatch.setattr(
        "ash.ui.clipboard.copy_to_clipboard",
        lambda text, *, workspace_root: copied.append(text) or "test-clipboard",
    )
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    session.messages.extend(
        (
            Message(role="assistant", content="older answer", timestamp=now),
            Message(role="user", content="follow-up", timestamp=now),
            Message(role="assistant", content="latest answer", timestamp=now),
        )
    )

    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/copy", "exit")),
            session_store=store,
            current_session=session,
        )
        == 0
    )
    assert copied == ["latest answer"]
    assert "Copied latest assistant response via test-clipboard." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_processes_lists_and_stops_managed_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    class FakeProcessTool:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        async def run(self, **kwargs):
            self.calls.append(dict(kwargs))
            if kwargs["action"] == "list":
                return ToolResult(success=True, output="job-1 running")
            return ToolResult(success=True, output="Stopped job-1.")

    process_tool = FakeProcessTool()
    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/ps", "/jobs stop job-1", "exit")),
            tools={"background_process": process_tool},
        )
        == 0
    )
    assert process_tool.calls == [
        {"action": "list"},
        {"action": "stop", "job_id": "job-1"},
    ]
    output = capsys.readouterr().out
    assert "job-1 running" in output
    assert "Stopped job-1." in output


@pytest.mark.asyncio
async def test_settings_shows_runtime_terminal_and_safety_preferences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    assert (
        await _run_repl(
            tmp_path,
            monkeypatch,
            iter(("/settings", "exit")),
            safety_tier="auto_edit",
            active_model_id="openai/runtime-model",
            config_overrides={
                "model": "openai/configured-model",
                "fallback_models": ["groq/fallback"],
                "input_mode": "vi",
                "no_color": False,
                "reduced_motion": True,
                "show_token_meter": True,
                "notification_method": "osc9",
                "sandbox_backend": "native",
                "memory_backend": "sqlite",
                "safety_tier": "auto_edit",
            },
        )
        == 0
    )
    output = capsys.readouterr().out
    for expected in (
        "Model: openai/runtime-model",
        "Reasoning effort: effort unavailable",
        "Fallbacks: groq/fallback",
        "Permission mode: auto_edit",
        "Input: vi",
        "Interface: terminal-native",
        "Reduced motion: on",
        "Token meter: on",
        "Sandbox: native",
        "Memory: sqlite",
        "Run `ash config explain`",
    ):
        assert expected in output


@pytest.mark.asyncio
async def test_partial_catalog_refresh_preserves_active_model_picker_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput

    from ash import cli
    from ash.config import AshConfig
    from ash.ui.picker import FilterPicker

    config = AshConfig(
        workspace_root=tmp_path,
        model="fixture-route/current",
        custom_providers={
            "fixture-route": {
                "base_url": "http://127.0.0.1:9/v1",
                "models": ["variant-intended", "variant-other"],
                "auth_mode": "none",
            },
        },
        no_color=True,
    )
    released = asyncio.Event()
    live_returned = asyncio.Event()
    intended = "fixture-route/variant-intended"
    other = "fixture-route/variant-other"

    async def discover(incoming: AshConfig) -> list[str]:
        assert incoming is config
        await released.wait()
        live_returned.set()
        return [other, "different-provider/variant-foreign"]

    monkeypatch.setattr(cli, "_discover_live_model_catalog", discover)

    class Prompt:
        supports_full_screen_ui = True

        async def pick(self, picker: FilterPicker) -> str | None:
            picker.filter_buffer.text = "variant"
            assert picker.accept() == intended
            released.set()
            await asyncio.wait_for(live_returned.wait(), timeout=2)
            assert picker.filter_buffer.text == "variant"
            return picker.accept()

    switched: list[str] = []

    def switch(model: str) -> None:
        switched.append(model)
        config.model = model

    loop = SimpleNamespace(_config=config, switch_model=switch)
    with create_app_session(input=DummyInput(), output=DummyOutput()):
        assert await cli._interactive_model_picker(
            config, loop, Prompt(), lambda *_args, **_kwargs: None
        ) is None

    assert switched == [intended]


@pytest.mark.asyncio
@pytest.mark.parametrize("screen_reader", [False, True], ids=["redirected", "screen-reader"])
async def test_model_number_choice_reads_real_empty_fallback_without_switching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    screen_reader: bool,
) -> None:
    from io import StringIO

    from ash.cli import _interactive_model_picker
    from ash.ui.prompt import PromptInput

    class EmptyInput(StringIO):
        def isatty(self) -> bool:
            return screen_reader

    config = _config(tmp_path, screen_reader_mode=screen_reader)
    monkeypatch.setattr("ash.cli._model_catalog", lambda config, *_: [config.model])
    prompt = PromptInput(input_stream=EmptyInput(), screen_reader_mode=screen_reader)
    assert prompt.linear_mode is screen_reader
    assert not prompt.supports_full_screen_ui

    def switch_model(ignored):
        pytest.fail("EOF must not call switch_model")

    output: list[str] = []
    result = await _interactive_model_picker(
        config, SimpleNamespace(switch_model=switch_model), prompt, output.append,
    )
    assert result == "input-closed"
    assert output == ["Available ollama models:\n  [1] test-model (current)"]
    assert config.model == "ollama/test-model"
    assert capsys.readouterr().err == ""


@pytest.mark.asyncio
async def test_model_number_choice_switch_eof_is_not_closed_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.cli import _interactive_model_picker

    config = _config(tmp_path)
    monkeypatch.setattr("ash.cli._model_catalog", lambda config, *_: [config.model])

    class EnterCurrent:
        async def read(self, _prompt: str) -> str:
            return "1"

    def switch_model(ignored):
        raise EOFError("synthetic route startup ended")

    errors: list[str] = []

    def write_output(message, *, file=None):
        if file is not None:
            errors.append(message)

    result = await _interactive_model_picker(
        config, SimpleNamespace(switch_model=switch_model), EnterCurrent(), write_output,
    )
    assert result is None
    assert len(errors) == 1 and "synthetic route startup ended" in errors[0]


@pytest.mark.asyncio
async def test_repl_model_selection_eof_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("ash.cli._model_catalog", lambda config, *_: [config.model])
    assert await _run_repl(
        tmp_path, monkeypatch, iter(("/model", EOFError())),
        config_overrides={"screen_reader_mode": True},
    ) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert "Available ollama models:" in result.out
    assert "Switched to" not in result.out


@pytest.mark.asyncio
async def test_repl_model_selection_cancel_keeps_current_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("ash.cli._model_catalog", lambda config, *_: [config.model])
    assert await _run_repl(
        tmp_path, monkeypatch, iter(("/model", "c", "/settings", "/exit")),
        config_overrides={"screen_reader_mode": True},
    ) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert "Available ollama models:" in result.out
    assert "Model: ollama/test-model" in result.out
    assert "Switched to" not in result.out


@pytest.mark.asyncio
@pytest.mark.parametrize("choice_ui", [False, True], ids=["linear", "cursor"])
async def test_effort_subprompt_eof_exits_cleanly_without_changing_effort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choice_ui: bool,
) -> None:
    changes: list[str | None] = []
    turns: list[str] = []
    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/effort", EOFError())),
        choice_ui=choice_ui,
        effort_updates=changes,
        turn_inputs=turns,
        config_overrides={"screen_reader_mode": not choice_ui},
    ) == 0
    assert changes == [] and turns == []
    output = capsys.readouterr()
    assert output.err == ""
    assert "Reasoning effort set to" not in output.out


@pytest.mark.asyncio
@pytest.mark.parametrize("choice_ui", [False, True], ids=["linear", "cursor"])
async def test_effort_subprompt_interrupt_dismisses_only_the_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choice_ui: bool,
) -> None:
    from ash.ui.input_signals import PromptInterrupted

    changes: list[str | None] = []
    turns: list[str] = []
    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/effort", PromptInterrupted(), "/effort xhigh", "/exit")),
        choice_ui=choice_ui,
        effort_updates=changes,
        turn_inputs=turns,
        config_overrides={"screen_reader_mode": not choice_ui},
    ) == 0
    assert changes == ["xhigh"]
    assert turns == []
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.count("Reasoning effort set to effort xhigh for this runtime.") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True], ids=["native", "fallback"])
@pytest.mark.parametrize(
    "target",
    [
        "sessions.db",
        "sessions.db-wal",
        "sessions.db-shm",
        "sessions.db-journal",
        "SESSIONS.DB-WAL",
        "exports/alias.jsonl",
    ],
)
async def test_transcript_export_preserves_backing_database_and_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fallback: bool,
    target: str,
) -> None:
    if fallback:
        monkeypatch.setattr("ash.safety.scoped_io._supports_anchored_io", lambda: False)
    database = tmp_path / "sessions.db"
    store = SessionStore(database)
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(
            role="user",
            content="synthetic retained turn",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    destination = tmp_path / target
    alias = destination.name == "alias.jsonl"
    if alias:
        destination.parent.mkdir()
        destination.hardlink_to(database)
    before_database = database.read_bytes()
    before_destination = destination.read_bytes() if destination.exists() else None

    status = await _run_repl(
        tmp_path,
        monkeypatch,
        iter((f"/export jsonl {target}", "/exit")),
        session_store=store,
        current_session=session,
    )
    output = capsys.readouterr()
    after_destination = destination.read_bytes() if destination.exists() else None
    assert status == 0
    assert "backing session database" in output.err
    assert "Exported to" not in output.out
    assert database.read_bytes() == before_database
    assert after_destination == before_destination
    assert not list(destination.parent.glob(f".{destination.name}.*.tmp"))
    if alias:
        assert destination.samefile(database)
        destination.unlink()
    assert store.load_session(session.session_id).messages[-1].content == "synthetic retained turn"


@pytest.mark.asyncio
async def test_recovery_read_failure_keeps_the_session_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(
            role="user",
            content="offline retained transcript",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    session = store.load_session(session.session_id)
    parked = database.with_name("sessions-unavailable.db")
    observed: list[str] = []

    def inputs():
        # The in-memory conversation is already open. Move the disposable DB out
        # of the way for one read, then return the same file before the retry.
        database.rename(parked)
        try:
            observed.append("/recovery")
            yield "/recovery"
        finally:
            parked.rename(database)
        for command in ("/recovery", "/settings", "/exit"):
            observed.append(command)
            yield command

    commands = inputs()
    try:
        result = await _run_repl(
            tmp_path,
            monkeypatch,
            commands,
            session_store=store,
            current_session=session,
        )
    finally:
        commands.close()

    output = capsys.readouterr()
    assert result == 0
    assert observed == ["/recovery", "/recovery", "/settings", "/exit"]
    assert "session database file identity changed" in output.err
    assert "ash storage check" in output.err
    assert output.out.count("No interrupted-turn recovery reports for this session.") == 1
    assert "Active runtime settings:" in output.out
    assert store.load_session(session.session_id).messages[-1].content == (
        "offline retained transcript"
    )


@pytest.mark.asyncio
async def test_tree_read_failure_keeps_the_active_branch_usable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    parent = store.create_session(str(tmp_path))
    store.save_message(
        parent.session_id,
        Message(
            role="user",
            content="original branch history",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    child = store.fork_session(parent.session_id, branch_name="Saved recovery branch")
    initial_bytes = database.read_bytes()
    initial_lineage = store.session_tree(child.session_id)
    parked = database.with_name("sessions-unavailable.db")
    observed: list[str] = []
    loaded_transcripts: list = []
    turn_inputs: list[str] = []

    def inputs():
        # One failed lookup must not discard the already-open conversation.
        database.rename(parked)
        try:
            observed.append("/tree")
            yield "/tree"
        finally:
            parked.rename(database)
        for command in ("/tree", "/settings", "/exit"):
            observed.append(command)
            yield command

    commands = inputs()
    try:
        result = await _run_repl(
            tmp_path,
            monkeypatch,
            commands,
            session_store=store,
            current_session=child,
            session_loads=loaded_transcripts,
            turn_inputs=turn_inputs,
        )
    finally:
        commands.close()

    output = capsys.readouterr()
    assert result == 0
    assert observed == ["/tree", "/tree", "/settings", "/exit"]
    assert loaded_transcripts == [(child.session_id, ["original branch history"])]
    assert not turn_inputs
    assert output.err.count("session database file identity changed") == 1
    assert "ash storage check" in output.err
    assert output.out.count(f"  {parent.session_id}  root") == 1
    assert output.out.count(f"*   {child.session_id}  Saved recovery branch") == 1
    assert "Active runtime settings:" in output.out
    assert database.read_bytes() == initial_bytes
    assert store.session_tree(child.session_id) == initial_lineage


def test_session_search_read_failure_keeps_the_active_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio
    from contextlib import closing

    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    active = store.create_session(str(tmp_path), model="ollama/test-model")
    target = store.create_session(str(tmp_path), model="ollama/test-model")
    foreign_project = tmp_path / "other-project"
    foreign_project.mkdir()
    foreign = store.create_session(str(foreign_project), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    for session, content in (
        (active, "retained active transcript"),
        (target, "needle local match"),
        (foreign, "needle foreign match"),
    ):
        store.save_message(
            session.session_id,
            Message(role="user", content=content, timestamp=now),
        )
    active = store.load_session(active.session_id)
    initial_hits = store.search_session_messages(project_path=tmp_path, query="needle")
    assert [hit.session_id for hit in initial_hits] == [target.session_id]
    hit_id = initial_hits[0].message_id
    with closing(get_db_connection(database)) as connection:
        original_timestamp = connection.execute(
            "SELECT timestamp FROM messages WHERE message_id = ?", (hit_id,),
        ).fetchone()["timestamp"]

    def set_timestamp(value: str) -> None:
        with closing(get_db_connection(database)) as connection, connection:
            connection.execute(
                "UPDATE messages SET timestamp = ? WHERE message_id = ?",
                (value, hit_id),
            )

    observed_failure = []
    session_loads: list = []
    turn_inputs: list[str] = []

    def inputs():
        # Make the same-project indexed hit undecodable after the active
        # conversation has loaded. The database file itself stays in place.
        set_timestamp("invalid-synthetic-timestamp")
        try:
            yield "/sessions search needle"
            observed_failure.append(capsys.readouterr())
        finally:
            set_timestamp(original_timestamp)
        yield from ("/sessions search needle", "/settings", "/exit")

    commands = inputs()
    try:
        result = asyncio.run(
            _run_repl(
                tmp_path,
                monkeypatch,
                commands,
                session_store=store,
                current_session=active,
                session_loads=session_loads,
                turn_inputs=turn_inputs,
            )
        )
    finally:
        commands.close()

    assert result == 0
    assert len(observed_failure) == 1
    assert "stored data is invalid" in observed_failure[0].err
    assert "ash storage check" in observed_failure[0].err
    assert "No matching session messages." not in observed_failure[0].out
    assert "needle local match" not in observed_failure[0].out
    output = capsys.readouterr()
    assert not output.err
    assert output.out.count("needle local match") == 1
    assert target.session_id in output.out
    assert "needle foreign match" not in output.out
    assert foreign.session_id not in output.out
    assert "Active runtime settings:" in output.out
    assert session_loads == [(active.session_id, ["retained active transcript"])]
    assert not turn_inputs
    assert store.search_session_messages(project_path=tmp_path, query="needle") == initial_hits


@pytest.mark.parametrize("fallback", [False, True], ids=["anchored", "fallback"])
def test_repl_export_storage_error_keeps_prompt_and_old_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fallback: bool,
) -> None:
    from ash import runtime
    from ash.cli import main
    from ash.providers.base import ProviderABC
    from ash.ui.prompt import PromptInput

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    session = store.create_session(str(workspace), model="lmstudio/local-fixture")
    store.save_message(
        session.session_id,
        Message(role="user", content="offline fixture", timestamp=datetime.now(timezone.utc)),
    )
    target = workspace / "transcript.jsonl"
    target.write_text("prior complete artifact\n", encoding="utf-8")
    commands = iter(("/export jsonl transcript.jsonl", "/settings", "/exit"))
    observed: list[str] = []

    async def scripted_read(self: PromptInput, *_args: object, **_kwargs: object) -> str:
        command = next(commands)
        if not observed:
            # The saved session was already loaded successfully. Simulate one
            # invalid metadata field becoming visible to the new export read.
            with get_db_connection(database) as connection, connection:
                connection.execute(
                    "UPDATE messages SET metadata_json = ? WHERE session_id = ?",
                    ("[]", session.session_id),
                )
        observed.append(command)
        return command

    class InertProvider(ProviderABC):
        provider_family = "lmstudio"
        model_name = "local-fixture"

        def count_tokens(self, text: str) -> int:
            return len(text)

        def stream_chat(self, *_args: object, **_kwargs: object):
            pytest.fail("offline export fixture must never invoke a model")

    build_runtime = runtime.build_runtime

    def build_inert_runtime(config, ui, *, session_store, **_kwargs):
        return build_runtime(
            config, ui, provider=InertProvider(), session_store=session_store,
            runtime_capability_profile=runtime.RuntimeCapabilityProfile.TURN_ONLY,
            run_maintenance=False,
        )

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    monkeypatch.setenv("ASH_SCREEN_READER_MODE", "true")
    monkeypatch.setattr(runtime, "build_runtime", build_inert_runtime)
    monkeypatch.setattr(PromptInput, "read", scripted_read)
    if fallback:
        monkeypatch.setattr("ash.safety.scoped_io._supports_anchored_io", lambda: False)

    result = main(["--db-directory", str(database.parent), "--resume", session.session_id])
    captured = capsys.readouterr()
    assert "stored data is invalid" in captured.err
    assert "ash storage check" in captured.err
    assert "Exported to" not in captured.out
    assert target.read_text(encoding="utf-8") == "prior complete artifact\n"
    assert not list(workspace.glob(".transcript.jsonl.*.tmp"))
    assert observed == ["/export jsonl transcript.jsonl", "/settings", "/exit"]
    assert result == 0 and "Active runtime settings:" in captured.out


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True], ids=["native", "fallback"])
async def test_transcript_export_still_replaces_regular_target_in_other_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fallback: bool,
) -> None:
    if fallback:
        monkeypatch.setattr("ash.safety.scoped_io._supports_anchored_io", lambda: False)
    database = tmp_path / "sessions.db"
    store = SessionStore(database)
    session = store.create_session(str(tmp_path))
    target = tmp_path / "exports" / database.name
    target.parent.mkdir()
    target.write_text("old output", encoding="utf-8")
    before = database.read_bytes()

    assert await _run_repl(
        tmp_path,
        monkeypatch,
        iter(("/export jsonl exports/sessions.db", "/exit")),
        session_store=store,
        current_session=session,
    ) == 0
    output = capsys.readouterr()
    assert "Exported to" in output.out and not output.err
    assert session.session_id in target.read_text(encoding="utf-8")
    assert database.read_bytes() == before


@pytest.mark.asyncio
async def test_diff_is_local_read_only_and_reports_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    from ash.commands import review

    calls = []
    turns: list[str] = []

    async def collect(guard, path="", *, scope="all"):
        calls.append((guard.project_root, path, scope))
        return "change \x1b[31m"

    monkeypatch.setattr(review, "collect_worktree_changes", collect)
    assert await _run_repl(
        tmp_path, monkeypatch,
        iter(("/diff", "/diff --staged sample.py", "/diff --unstaged",
              "/diff --staged --turn", "exit")),
        turn_inputs=turns,
    ) == 0
    assert calls == [
        (tmp_path, "", "all"), (tmp_path, "sample.py", "staged"),
        (tmp_path, "", "unstaged"),
    ]
    assert not turns
    captured = capsys.readouterr()
    assert "\x1b[31m" not in captured.out
    assert r"change \x1b[31m" in captured.out
    assert "Usage: /diff" in captured.err

@pytest.mark.parametrize("command", ["/rewind", "/fork --task"])
def test_recovery_preview_read_failure_keeps_the_session_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    import asyncio

    database = tmp_path / "db" / "sessions.db"
    store = SessionStore(database)
    original = store.create_session(str(tmp_path), model="ollama/test-model")
    now = datetime.now(timezone.utc)
    for role, content in (("user", "Inspect offline fixture"), ("assistant", "Completed")):
        store.save_message(
            original.session_id, Message(role=role, content=content, timestamp=now),
            turn_id="synthetic-turn",
        )
    session = store.load_session(original.session_id)
    initial_preview = store.recovery_points(session.session_id)
    initial_bytes = database.read_bytes()
    parked = database.with_name("sessions-unavailable.db")
    session_loads: list = []
    turn_inputs: list[str] = []

    def inputs():
        # Fail one preview without modifying the already-loaded conversation.
        database.rename(parked)
        try:
            yield command
        finally:
            parked.rename(database)
        yield from (command, "/settings", "/exit")

    async def read_preview_inline(function, *args):
        # Exercise the real SQLite read and command boundary without depending
        # on worker scheduling: this test is about handling the read error.
        assert function == store.recovery_points
        return function(*args)

    monkeypatch.setattr(asyncio, "to_thread", read_preview_inline)
    commands = inputs()
    try:
        result = asyncio.run(
            _run_repl(
                tmp_path,
                monkeypatch,
                commands,
                session_store=store,
                current_session=session,
                session_loads=session_loads,
                turn_inputs=turn_inputs,
            )
        )
    finally:
        commands.close()

    output = capsys.readouterr()
    assert result == 0
    assert output.err.count("session database file identity changed") == 1
    assert "ash storage check" in output.err
    assert output.out.count("0  Inspect offline fixture") == 1
    assert "No eligible task boundaries found." not in output.out
    assert "Active runtime settings:" in output.out
    assert session_loads == [(session.session_id, ["Inspect offline fixture", "Completed"])]
    assert not turn_inputs
    assert store.recovery_points(session.session_id) == initial_preview
    assert len(store.list_sessions(project_path=str(tmp_path))) == 1
    assert database.read_bytes() == initial_bytes


@pytest.mark.asyncio
async def test_recovery_listing_is_read_only_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    store = SessionStore(tmp_path / "recovery.db")
    parent = store.create_session(str(tmp_path), model="ollama/test-model")
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    now = datetime.now(timezone.utc)
    store.save_message(parent.session_id, Message(
        role="user", content=f"Fix {secret}\x1b[2J", timestamp=now,
    ))
    revision = store.session_history_revision(parent.session_id)
    turns = []
    assert await _run_repl(
        tmp_path, monkeypatch, iter(("/rewind", "/fork --task", "exit")),
        session_store=store, current_session=store.load_session(parent.session_id),
        turn_inputs=turns,
    ) == 0
    output = capsys.readouterr().out
    assert "0  Fix [REDACTED]" in output
    assert secret not in output and "\x1b[2J" not in output
    assert not turns
    assert store.session_history_revision(parent.session_id) == revision
    assert len(store.list_sessions(project_path=str(tmp_path))) == 1
