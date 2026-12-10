import asyncio
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ash.agents.shared_state import SharedState
from ash.agents.tasks import AgentTaskError
from ash.agents.worktree import WorktreeError, WorktreeLease, WorktreeManager
from ash.config import AshConfig
from ash.core.loop import AshLoop
from ash.providers.base import ProviderABC, StreamChunk
from ash.providers.capabilities import ProviderCapabilities
from ash.safety.grants import PermissionRule, build_exact_scope_matchers
from ash.safety.guard import SafetyGuard
from ash.safety.policy import PermissionPolicy
from ash.tools.agent import SpawnAgentTool, _AgentLeaseHeartbeat, _worker_tools
from ash.tools.base import ToolResult


class FakeProvider(ProviderABC):
    model_name = "fake"
    _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

    async def stream_chat(self, messages, temperature=0.0, tools=None):
        assert messages[-1]["content"] == "inspect tests"
        yield StreamChunk(content="evidence: tests pass", is_done=True)

    def count_tokens(self, text: str) -> int:
        return len(text.split())


def test_tester_worker_command_requires_resource_bounded_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.sandbox import SandboxManager

    guard = SafetyGuard(tmp_path)
    monkeypatch.setattr("ash.sandbox.manager.sys.platform", "linux")
    monkeypatch.setattr("ash.sandbox.manager.has_bwrap", lambda _workspace=None: True)

    monkeypatch.setattr(
        "ash.sandbox.manager.has_docker",
        lambda _image="ash-sandbox:latest", *, workspace_root=None: False,
    )
    unavailable = SandboxManager(
        workspace_root=tmp_path,
        require_resource_containment=True,
    )
    assert "run_command" not in _worker_tools("tester", guard, unavailable)

    monkeypatch.setattr(
        "ash.sandbox.manager.has_docker",
        lambda _image="ash-sandbox:latest", *, workspace_root=None: True,
    )
    bounded = SandboxManager(
        workspace_root=tmp_path,
        require_resource_containment=True,
    )
    assert bounded.backend_name == "docker"
    assert bounded.has_aggregate_resource_limits() is True
    assert "run_command" in _worker_tools("tester", guard, bounded)


@pytest.mark.asyncio
async def test_spawn_agent_uses_provider_and_persists_report(tmp_path) -> None:
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)
    emitted: list[dict] = []
    tool.set_event_sink(emitted.append)
    result = await tool.run(role="reviewer", task="inspect tests", agent_id="worker")
    assert result.success is True
    assert result.output == "evidence: tests pass"
    assert state.get_status("worker").status == "completed"
    durable = state.tasks.list_tasks()
    assert len(durable) == 1
    assert durable[0].state == "succeeded"
    assert durable[0].owner_agent_id == "worker"
    assert durable[0].result["summary"] == "evidence: tests pass"
    assert [event["type"] for event in emitted] == [
        "agent.task.created",
        "agent.task.leased",
        "agent.task.running",
        "agent.task.succeeded",
    ]
    assert all(event["task_id"] == durable[0].task_id for event in emitted)
    reports = state.fetch_messages(
        "lead",
        undelivered_only=False,
        message_type="agent_report",
    )
    assert len(reports) == 1
    assert reports[0].delivered is True
    assert reports[0].content["metadata"]["background"] is False
    await tool.aclose()


@pytest.mark.asyncio
async def test_unknown_worktree_commit_is_not_retried_or_cleaned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    (repository / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=repository,
        check=True,
    )

    managers: list["UnknownCommitManager"] = []

    class UnknownCommitManager(WorktreeManager):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.remove_calls = 0
            managers.append(self)

        async def commit_changes(self, lease, *, message, baseline_commit=None):
            del lease, message, baseline_commit
            raise WorktreeError(
                "git commit timed out; its outcome is unknown",
                outcome_unknown=True,
            )

        async def remove(self, lease, *, keep_branch, expected_head=None):
            self.remove_calls += 1
            await super().remove(
                lease,
                keep_branch=keep_branch,
                expected_head=expected_head,
            )

    monkeypatch.setattr("ash.tools.agent.WorktreeManager", UnknownCommitManager)
    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(repository), state, FakeProvider)

    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="unknown-commit-worker",
            isolation="worktree",
        )

        assert result.success is False
        durable = state.tasks.list_tasks()[0]
        assert durable.state == "failed"
        assert "outcome is unknown" in (durable.error or "")
        assert managers[0].remove_calls == 0
        assert (managers[0].storage_root / "unknown-commit-worker").exists()
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_background_report_stays_pending_until_parent_acknowledges(tmp_path) -> None:
    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)
    try:
        with tool.event_context({"session_id": "session-a"}):
            started = await tool.run(
                role="reviewer",
                task="inspect tests",
                agent_id="background-reviewer",
                background=True,
            )
        assert started.success is True
        durable = state.tasks.list_tasks()[0]
        terminal = await asyncio.wait_for(
            tool.wait_for_tasks([durable.task_id]),
            timeout=2,
        )
        assert terminal[0].state == "succeeded"

        assert tool.pending_background_reports(session_id="session-b") == []
        pending = tool.pending_background_reports(session_id="session-a")
        assert len(pending) == 1
        assert pending[0]["origin_session_id"] == "session-a"
        assert pending[0]["agent_id"] == "background-reviewer"
        assert pending[0]["summary"] == "evidence: tests pass"
        assert pending[0]["durable_task_id"] == durable.task_id
        message_id = pending[0]["message_id"]

        assert tool.acknowledge_background_reports([message_id]) == 1
        assert tool.pending_background_reports() == []
        stored = state.fetch_messages(
            "lead",
            undelivered_only=False,
            message_type="agent_report",
        )
        assert stored[-1].message_id == message_id
        assert stored[-1].delivered is True
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_background_spawn_reserves_agent_id_before_worker_registration(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingProvider(ProviderABC):
        model_name = "blocking"

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            del messages, temperature, tools
            started.set()
            await release.wait()
            yield StreamChunk(content="done", is_done=True)

        def count_tokens(self, text: str) -> int:
            return len(text)

    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, BlockingProvider)
    try:
        first = await tool.run(
            role="reviewer",
            task="first",
            agent_id="duplicate-worker",
            background=True,
            isolation="shared",
        )
        second = await tool.run(
            role="reviewer",
            task="second",
            agent_id="duplicate-worker",
            background=True,
            isolation="shared",
        )

        assert first.success is True
        assert second.success is False
        assert "already running" in (second.error or "")
        assert len(tool._tasks) == 1
        assert len(state.tasks.list_tasks()) == 1

        await asyncio.wait_for(started.wait(), timeout=1)
        release.set()
        await asyncio.wait_for(tool._tasks["duplicate-worker"], timeout=2)
        await asyncio.sleep(0)
        assert "duplicate-worker" not in tool._active_agent_ids
    finally:
        release.set()
        await tool.aclose()


@pytest.mark.asyncio
async def test_spawn_agent_rejects_full_workspace_queue_before_provider_allocation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.agents.tasks as tasks_module

    monkeypatch.setattr(tasks_module, "MAX_NONTERMINAL_TASKS_PER_WORKSPACE", 1)
    state = SharedState(tmp_path / "agents.db")
    state.tasks.create_task(
        "already queued",
        task_id="already-queued",
        metadata={"workspace": str(tmp_path.resolve())},
    )
    provider_calls = 0

    def provider_factory() -> FakeProvider:
        nonlocal provider_calls
        provider_calls += 1
        return FakeProvider()

    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, provider_factory)
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="blocked-worker",
        )

        assert result.success is False
        assert "nonterminal queue limit reached" in (result.error or "")
        assert provider_calls == 0
        assert [task.task_id for task in state.tasks.list_tasks()] == [
            "already-queued"
        ]
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_spawn_agent_releases_durable_capacity_when_start_transition_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(
        workspace_root=tmp_path,
        memory_backend="off",
        max_concurrent_agents=1,
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider, config=config)
    original_start = state.tasks.start_task
    start_calls = 0

    def fail_first_start(task_id: str, token: str):
        nonlocal start_calls
        start_calls += 1
        if start_calls == 1:
            raise RuntimeError("simulated start transition failure")
        return original_start(task_id, token)

    monkeypatch.setattr(state.tasks, "start_task", fail_first_start)
    try:
        with pytest.raises(RuntimeError, match="simulated start transition failure"):
            await tool.run(
                role="reviewer",
                task="inspect tests",
                agent_id="failed-start-worker",
                isolation="shared",
            )

        first = state.tasks.list_tasks()[0]
        assert first.state == "failed"

        second = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="replacement-worker",
            isolation="shared",
        )

        assert second.success is True
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_queued_agent_requeues_when_start_transition_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(
        workspace_root=tmp_path,
        memory_backend="off",
        max_concurrent_agents=1,
    )
    queued = state.tasks.create_task(
        "inspect tests",
        role="reviewer",
        max_attempts=2,
        metadata={
            "agent_id": "queued-worker",
            "background": True,
            "isolation": "shared",
            "workspace": str(tmp_path.resolve()),
        },
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider, config=config)
    original_start = state.tasks.start_task
    start_calls = 0

    def fail_first_start(task_id: str, token: str):
        nonlocal start_calls
        start_calls += 1
        if start_calls == 1:
            raise RuntimeError("simulated queued start failure")
        return original_start(task_id, token)

    monkeypatch.setattr(state.tasks, "start_task", fail_first_start)
    try:
        with pytest.raises(RuntimeError, match="simulated queued start failure"):
            await tool.run_queued_task(
                queued.task_id,
                require_dispatchable=False,
                wait=True,
            )

        retry = state.tasks.get_task(queued.task_id)
        assert retry is not None
        assert retry.state == "queued"
        assert retry.owner_agent_id is None
        assert retry.attempt == 1

        result = await tool.run_queued_task(
            queued.task_id,
            require_dispatchable=False,
            wait=True,
        )

        assert result.success is True
        completed = state.tasks.get_task(queued.task_id)
        assert completed is not None
        assert completed.state == "succeeded"
        assert completed.attempt == 2
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_loop_construction_failure_closes_provider(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TrackingProvider(FakeProvider):
        def __init__(self) -> None:
            self.close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1

    provider = TrackingProvider()

    def fail_loop(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("worker loop construction failed")

    monkeypatch.setattr("ash.tools.agent.AshLoop", fail_loop)
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: provider,
    )

    result = await tool.run(role="reviewer", task="inspect tests", agent_id="worker")

    assert result.success is False
    assert "worker loop construction failed" in (result.error or "")
    assert provider.close_calls == 1
    await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_lease_survives_post_turn_cleanup(tmp_path, monkeypatch) -> None:
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        FakeProvider,
        config=AshConfig(workspace_root=tmp_path, memory_backend="off"),
    )
    tool._task_lease_seconds = 1.0
    original_aclose = AshLoop.aclose

    async def slow_aclose(loop: AshLoop) -> None:
        await asyncio.sleep(1.2)
        await original_aclose(loop)

    monkeypatch.setattr(AshLoop, "aclose", slow_aclose)
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="slow-cleanup-worker",
            isolation="shared",
        )

        assert result.success is True
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "succeeded"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_lease_heartbeat_survives_event_loop_stall(tmp_path) -> None:
    class BlockingProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert messages[-1]["content"] == "inspect tests"
            time.sleep(1.2)
            yield StreamChunk(content="evidence: tests pass", is_done=True)

    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        BlockingProvider,
        config=AshConfig(workspace_root=tmp_path, memory_backend="off"),
    )
    tool._task_lease_seconds = 1.0
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="blocking-worker",
            isolation="shared",
        )

        assert result.success is True
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "succeeded"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_lease_loss_cancels_without_publishing_report(
    tmp_path, monkeypatch
) -> None:
    class WaitingProvider(FakeProvider):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.started.set()
            await asyncio.sleep(10)
            yield StreamChunk(content="late success", is_done=True)

    provider = WaitingProvider()
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: provider,
        config=AshConfig(workspace_root=tmp_path, memory_backend="off"),
    )
    tool._task_lease_seconds = 1.0
    original_renew = state.tasks.renew_lease
    trigger_lease_loss = threading.Event()

    def lose_lease(*args, **kwargs):
        if trigger_lease_loss.is_set():
            raise AgentTaskError("forced heartbeat lease loss")
        return original_renew(*args, **kwargs)

    monkeypatch.setattr(state.tasks, "renew_lease", lose_lease)
    execution = asyncio.create_task(
        tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="lease-loss-worker",
            isolation="shared",
        )
    )
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=10)
        trigger_lease_loss.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(execution, timeout=5)

        reports = [
            message
            for message in state.fetch_messages("lead", undelivered_only=False)
            if message.message_type == "agent_report"
        ]
        assert reports == []

        await asyncio.sleep(1.1)
        state.tasks.recover_expired()
        durable = state.tasks.list_tasks()[0]
        assert durable.state == "failed"
        assert (
            durable.error
            == "worker lease expired after execution began; automatic retry suppressed"
        )
    finally:
        if not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_lease_terminalization_serializes_with_renewal(
    tmp_path, monkeypatch
) -> None:
    state = SharedState(tmp_path / "agents.db")
    state.tasks.create_task("race", task_id="lease-race")
    lease = state.tasks.claim_task("worker", task_id="lease-race", lease_seconds=1)
    assert lease is not None
    state.tasks.start_task("lease-race", lease.token)

    original_renew = state.tasks.renew_lease
    renewal_started = threading.Event()
    release_renewal = threading.Event()
    renew_calls = 0

    def blocked_renew(*args, **kwargs):
        nonlocal renew_calls
        renew_calls += 1
        if renew_calls > 1:
            renewal_started.set()
            assert release_renewal.wait(timeout=2)
        return original_renew(*args, **kwargs)

    monkeypatch.setattr(state.tasks, "renew_lease", blocked_renew)
    heartbeat = _AgentLeaseHeartbeat(
        state.tasks,
        "lease-race",
        lease.token,
        lease_seconds=1,
    )
    heartbeat.start()
    try:
        assert await asyncio.to_thread(renewal_started.wait, 2)
        terminal = asyncio.create_task(
            asyncio.to_thread(
                heartbeat.finalize,
                lambda: state.tasks.complete_task("lease-race", lease.token, {}),
            )
        )
        await asyncio.sleep(0.05)
        assert terminal.done() is False

        release_renewal.set()
        completed = await asyncio.wait_for(terminal, timeout=2)
        assert completed.state == "succeeded"
    finally:
        release_renewal.set()
        await heartbeat.aclose()

    assert heartbeat.error is None
    assert state.tasks.get_task("lease-race").state == "succeeded"


@pytest.mark.asyncio
async def test_worktree_creation_cleanup_terminalizes_before_repeated_cancellation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.agent as agent_module

    accept_started = asyncio.Event()
    remove_started = asyncio.Event()
    release_remove = asyncio.Event()

    class BlockingWorktreeManager:
        def __init__(self, _repository, _storage_root) -> None:
            pass

        async def create(self, agent_id: str) -> WorktreeLease:
            return WorktreeLease(
                agent_id,
                tmp_path / "isolated",
                f"ash-agent/{agent_id}",
                "base",
            )

        async def accept_git_artifacts(self, _lease, _artifacts) -> None:
            accept_started.set()
            await asyncio.Event().wait()

        async def remove(self, *_args, **_kwargs) -> None:
            remove_started.set()
            await release_remove.wait()

    monkeypatch.setattr(agent_module, "WorktreeManager", BlockingWorktreeManager)
    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(
        workspace_root=tmp_path,
        model="openai/test",
        memory_backend="off",
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider, config=config)
    running = asyncio.create_task(
        tool.run(
            role="coder",
            task="prepare isolated worktree",
            agent_id="cleanup-coder",
            isolation="worktree",
        )
    )
    await asyncio.wait_for(accept_started.wait(), timeout=1)

    running.cancel()
    await asyncio.wait_for(remove_started.wait(), timeout=1)
    running.cancel()
    await asyncio.sleep(0)

    assert running.done() is False
    durable = state.tasks.list_tasks()[0]
    assert durable.state == "running"

    release_remove.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, timeout=1)

    durable = state.tasks.list_tasks()[0]
    assert durable.state == "cancelled"
    assert durable.error == "subagent spawn cancelled during worktree creation"
    await tool.aclose()


@pytest.mark.asyncio
async def test_worker_fences_recovery_before_first_provider_request(tmp_path) -> None:
    state = SharedState(tmp_path / "agents.db")

    class FenceObservingProvider(FakeProvider):
        @staticmethod
        def _assert_fenced() -> None:
            tasks = state.tasks.list_tasks()
            assert len(tasks) == 1
            events = state.tasks.list_events(task_id=tasks[0].task_id)
            assert any(
                event.event["type"] == "agent.task.recovery_fenced"
                for event in events
            )

        async def detect_capabilities(self) -> ProviderCapabilities:
            self._assert_fenced()
            return ProviderCapabilities(native_tools=True)

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self._assert_fenced()
            yield StreamChunk(content="fence observed", is_done=True)

    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        FenceObservingProvider,
        config=AshConfig(workspace_root=tmp_path, memory_backend="off"),
    )
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect fence ordering",
            agent_id="fence-observer",
            isolation="shared",
        )

        assert result.success is True
        assert result.output == "fence observed"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_foreground_read_only_agent_can_run_provider_in_subprocess(
    tmp_path, monkeypatch
) -> None:
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            requests.append((self.path, self.headers.get("Authorization", "")))
            body = (
                'data: {"id":"child","choices":[{"delta":{"content":"child evidence"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"child","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    parent_factory_calls = 0

    def parent_factory() -> ProviderABC:
        nonlocal parent_factory_calls
        parent_factory_calls += 1
        raise AssertionError("config-backed subprocess must not call parent factory")

    monkeypatch.setenv("OPENAI_API_KEY", "child-secret")
    monkeypatch.setenv(
        "OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1"
    )
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-cross")
    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        model="openai/child-model",
        agent_execution_mode="subprocess",
        provider_max_attempts=1,
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        parent_factory,
        config=config,
        provider_config_backed=True,
    )
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="process-reviewer",
        )

        assert result.success is True, result.error
        assert result.output == "child evidence"
        assert parent_factory_calls == 0
        assert requests == [
            ("/v1/chat/completions", "Bearer child-secret")
        ]
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "succeeded"
        assert durable[0].owner_agent_id == "process-reviewer"
        assert durable[0].result is not None
        assert durable[0].result["summary"] == "child evidence"
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_foreground_coder_subprocess_uses_live_approval_and_syncs_rule(
    tmp_path, monkeypatch
) -> None:
    requests = 0

    def tool_response(response_id: str, call_id: str, arguments: dict) -> bytes:
        first = {
            "id": response_id,
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        terminal = {
            "id": response_id,
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        }
        return (
            f"data: {json.dumps(first)}\n\ndata: {json.dumps(terminal)}\n\n"
        ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            nonlocal requests
            requests += 1
            if requests == 1:
                payload = tool_response(
                    "approval-child-1",
                    "write-first",
                    {
                        "file_path": "first.txt",
                        "content": "first\n",
                        "overwrite": True,
                    },
                )
            elif requests == 2:
                payload = tool_response(
                    "approval-child-2",
                    "write-second",
                    {
                        "file_path": "second.txt",
                        "content": "second\n",
                        "overwrite": True,
                    },
                )
            else:
                payload = (
                    'data: {"id":"approval-child-3","choices":[{"delta":'
                    '{"content":"writes completed"},"finish_reason":null}]}\n\n'
                    'data: {"id":"approval-child-3","choices":[{"delta":{},'
                    '"finish_reason":"stop"}]}\n\n'
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("foreground coder subprocess must rebuild provider in child")

    state = SharedState(
        tmp_path / "state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        model="loopback/approval-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
        custom_providers={
            "loopback": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "auth_mode": "none",
                "model_capabilities": {
                    "approval-child": {"native_tools": True}
                },
            }
        },
    )
    parent_policy = PermissionPolicy("interactive")
    broker_calls: list[tuple[str, str, dict]] = []

    async def broker(agent_id: str, tool_name: str, arguments: dict) -> bool:
        broker_calls.append((agent_id, tool_name, dict(arguments)))
        parent_policy.add_session_rule(PermissionRule.create("allow", "write_file"))
        return True

    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    tool.set_permission_policy_provider(lambda: parent_policy)
    tool.set_foreground_approval_broker(broker)
    try:
        result = await tool.run(
            role="coder",
            task="write two files",
            agent_id="approval-coder",
            isolation="shared",
        )

        assert result.success is True, result.error
        assert result.output == "writes completed"
        assert requests == 3
        assert len(broker_calls) == 1
        assert broker_calls[0][0:2] == ("approval-coder", "write_file")
        assert broker_calls[0][2]["file_path"] == "first.txt"
        assert (tmp_path / "first.txt").read_text(encoding="utf-8") == "first\n"
        assert (tmp_path / "second.txt").read_text(encoding="utf-8") == "second\n"
        assert state.fetch_messages(
            "lead",
            undelivered_only=False,
            message_type="approval_request",
        ) == []
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "succeeded"
        assert durable[0].owner_agent_id == "approval-coder"
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_foreground_coder_subprocess_exact_scope_does_not_cross_call(
    tmp_path, monkeypatch
) -> None:
    requests = 0

    def tool_response(response_id: str, call_id: str, arguments: dict) -> bytes:
        first = {
            "id": response_id,
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        terminal = {
            "id": response_id,
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        }
        return (
            f"data: {json.dumps(first)}\n\ndata: {json.dumps(terminal)}\n\n"
        ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            nonlocal requests
            requests += 1
            if requests == 1:
                payload = tool_response(
                    "scope-child-1",
                    "write-scope-first",
                    {
                        "file_path": "scope-first.txt",
                        "content": "first\n",
                        "overwrite": True,
                    },
                )
            elif requests == 2:
                payload = tool_response(
                    "scope-child-2",
                    "write-scope-second",
                    {
                        "file_path": "scope-second.txt",
                        "content": "second\n",
                        "overwrite": True,
                    },
                )
            else:
                payload = (
                    'data: {"id":"scope-child-3","choices":[{"delta":'
                    '{"content":"scoped writes completed"},"finish_reason":null}]}\n\n'
                    'data: {"id":"scope-child-3","choices":[{"delta":{},'
                    '"finish_reason":"stop"}]}\n\n'
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("foreground coder subprocess must rebuild provider in child")

    state = SharedState(
        tmp_path / "scope-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "scope-db",
        model="loopback/scope-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
        custom_providers={
            "loopback": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "auth_mode": "none",
                "model_capabilities": {
                    "scope-child": {"native_tools": True}
                },
            }
        },
    )
    parent_policy = PermissionPolicy("interactive")
    broker_calls: list[dict] = []

    async def broker(agent_id: str, tool_name: str, arguments: dict) -> bool:
        del agent_id
        broker_calls.append(dict(arguments))
        parent_policy.add_session_rule(
            PermissionRule.create(
                "allow",
                tool_name,
                build_exact_scope_matchers(arguments),
            )
        )
        return True

    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    tool.set_permission_policy_provider(lambda: parent_policy)
    tool.set_foreground_approval_broker(broker)
    try:
        result = await tool.run(
            role="coder",
            task="write two differently scoped files",
            agent_id="scope-coder",
            isolation="shared",
        )

        assert result.success is True, result.error
        assert result.output == "scoped writes completed"
        assert requests == 3
        assert [call["file_path"] for call in broker_calls] == [
            "scope-first.txt",
            "scope-second.txt",
        ]
        assert (
            tmp_path / "scope-first.txt"
        ).read_text(encoding="utf-8") == "first\n"
        assert (
            tmp_path / "scope-second.txt"
        ).read_text(encoding="utf-8") == "second\n"
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_live_approval_capability_is_not_in_subprocess_environment(
    tmp_path, monkeypatch
) -> None:
    import ash.tools.agent as agent_module

    captured: dict[str, object] = {}

    class FakeProcess:
        returncode = 1

    async def fake_create_subprocess_exec(*args, **kwargs):
        captured["argv"] = args
        captured["env"] = dict(kwargs["env"])
        return FakeProcess()

    async def fake_communicate_process(process, *, input_data, **_kwargs):
        assert process is not None
        assert input_data is not None
        captured["spec"] = json.loads(input_data)
        return (b"", b"child failed before lease with sk-test-redacted")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(agent_module, "communicate_process", fake_communicate_process)
    monkeypatch.setenv("OPENAI_API_KEY", "provider-secret")
    state = SharedState(
        tmp_path / "cap-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "cap-db",
        model="openai/capability-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )
    tool.set_foreground_approval_broker(
        lambda *_args: asyncio.sleep(0, result=True)
    )
    try:
        result = await tool.run(
            role="coder",
            task="inspect capability transport",
            agent_id="cap-coder",
            isolation="shared",
        )

        assert result.success is False
        assert "exited with status 1" in (result.error or "")
        assert "child failed before lease" in (result.error or "")
        assert "sk-test-redacted" not in (result.error or "")
        spec = captured["spec"]
        assert isinstance(spec, dict)
        channel = spec["approval_channel"]
        assert isinstance(channel, dict)
        token = channel["token"]
        assert isinstance(token, str)
        environment = captured["env"]
        assert isinstance(environment, dict)
        assert token not in environment
        assert token not in environment.values()
        assert all("APPROVAL" not in key for key in environment)
        provider_env = spec["provider_env"]
        assert isinstance(provider_env, dict)
        assert provider_env["OPENAI_API_KEY"] == "provider-secret"
        assert token not in provider_env
        assert token not in provider_env.values()
        assert all("APPROVAL" not in key for key in provider_env)
        durable_task = state.tasks.list_tasks()[0]
        assert durable_task.state == "cancelled"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_foreground_subprocess_cleans_tree_after_unexpected_communication_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.agent as agent_module

    class FakeProcess:
        returncode = None

    process = FakeProcess()
    cleanup = AsyncMock(return_value=(None, False))

    async def spawn(*args, **kwargs):
        del args, kwargs
        return process

    async def fail_communicate(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("subagent communication failed")

    monkeypatch.setenv("OPENAI_API_KEY", "subagent-cleanup-secret")
    monkeypatch.setattr(
        agent_module,
        "prepare_process_tree",
        lambda *args, **kwargs: SimpleNamespace(spawn_options={}),
    )
    monkeypatch.setattr(agent_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(agent_module, "communicate_process", fail_communicate)
    monkeypatch.setattr(
        agent_module,
        "settle_process_tree_after_cancellation",
        cleanup,
        raising=False,
    )
    state = SharedState(
        tmp_path / "communication-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "communication-db",
        model="openai/communication-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )
    try:
        with pytest.raises(RuntimeError, match="subagent communication failed"):
            await tool.run(
                role="reviewer",
                task="exercise communication cleanup",
                agent_id="communication-reviewer",
            )

        cleanup.assert_awaited_once()
        assert cleanup.await_args is not None
        assert cleanup.await_args.args[0] is process
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "cancelled"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_foreground_subprocess_cancellation_settles_tree_before_repeating(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.sandbox.process_utils as process_utils
    import ash.tools.agent as agent_module

    class FakeProcess:
        returncode = None

    process = FakeProcess()
    communication_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def spawn(*args, **kwargs):
        del args, kwargs
        return process

    async def communicate(*args, **kwargs):
        del args, kwargs
        communication_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def cleanup(target, *, plan=None, grace_seconds=1.0):
        del plan, grace_seconds
        assert target is process
        cleanup_started.set()
        await release_cleanup.wait()
        cleanup_finished.set()

    monkeypatch.setenv("OPENAI_API_KEY", "subagent-cancel-secret")
    monkeypatch.setattr(
        agent_module,
        "prepare_process_tree",
        lambda *args, **kwargs: SimpleNamespace(spawn_options={}),
    )
    monkeypatch.setattr(agent_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(agent_module, "communicate_process", communicate)
    monkeypatch.setattr(process_utils, "terminate_process_tree", cleanup)
    state = SharedState(
        tmp_path / "cancel-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "cancel-db",
        model="openai/cancel-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )
    task = asyncio.create_task(
        tool.run(
            role="reviewer",
            task="exercise repeated cancellation",
            agent_id="cancel-reviewer",
        )
    )
    try:
        await asyncio.wait_for(communication_started.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)

        task.cancel()
        await asyncio.sleep(0)

        assert task.done() is False
        assert cleanup_finished.is_set() is False

        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)

        assert cleanup_finished.is_set() is True
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "cancelled"
    finally:
        release_cleanup.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await tool.aclose()


@pytest.mark.asyncio
async def test_foreground_subprocess_launch_cancellation_settles_spawned_tree(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.sandbox.process_utils as process_utils
    import ash.tools.agent as agent_module

    class FakeProcess:
        returncode = None

    process = FakeProcess()
    launch_started = asyncio.Event()
    release_launch = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def spawn(*args, **kwargs):
        del args, kwargs
        launch_started.set()
        await release_launch.wait()
        return process

    async def cleanup(target, *, plan=None, grace_seconds=1.0):
        del plan, grace_seconds
        assert target is process
        cleanup_started.set()
        await release_cleanup.wait()
        cleanup_finished.set()

    monkeypatch.setenv("OPENAI_API_KEY", "subagent-launch-cancel-secret")
    monkeypatch.setattr(
        agent_module,
        "prepare_process_tree",
        lambda *args, **kwargs: SimpleNamespace(spawn_options={}),
    )
    monkeypatch.setattr(agent_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(process_utils, "terminate_process_tree", cleanup)
    state = SharedState(
        tmp_path / "launch-cancel-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "launch-cancel-db",
        model="openai/launch-cancel-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )
    task = asyncio.create_task(
        tool.run(
            role="reviewer",
            task="exercise launch cancellation cleanup",
            agent_id="launch-cancel-reviewer",
        )
    )
    try:
        await asyncio.wait_for(launch_started.wait(), timeout=1)
        task.cancel()
        release_launch.set()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)

        task.cancel()
        await asyncio.sleep(0)

        assert task.done() is False
        assert cleanup_finished.is_set() is False

        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)

        assert cleanup_finished.is_set() is True
        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        assert durable[0].state == "cancelled"
    finally:
        release_launch.set()
        release_cleanup.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await tool.aclose()


@pytest.mark.asyncio
async def test_live_approval_server_closes_when_subprocess_launch_fails(
    tmp_path, monkeypatch
) -> None:
    import ash.tools.agent as agent_module

    endpoints = []
    original_server = agent_module.ForegroundApprovalServer

    class TrackingApprovalServer(original_server):
        async def start(self):
            endpoint = await super().start()
            endpoints.append(endpoint)
            return endpoint

    async def fail_create_subprocess_exec(*_args, **_kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(
        agent_module,
        "ForegroundApprovalServer",
        TrackingApprovalServer,
    )
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        fail_create_subprocess_exec,
    )
    monkeypatch.setenv("OPENAI_API_KEY", "launch-failure-secret")
    state = SharedState(
        tmp_path / "launch-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "launch-db",
        model="openai/launch-failure-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )
    tool.set_foreground_approval_broker(
        lambda *_args: asyncio.sleep(0, result=True)
    )
    try:
        result = await tool.run(
            role="coder",
            task="exercise launch cleanup",
            agent_id="launch-failure-coder",
            isolation="shared",
        )

        assert result.success is False
        assert "spawn failed" in (result.error or "")
        assert len(endpoints) == 1
        endpoint = endpoints[0]
        with pytest.raises(OSError):
            await asyncio.open_connection(endpoint.host, endpoint.port)
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_live_approval_cleanup_failure_preserves_subprocess_error_and_retries(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.agent as agent_module
    from ash.agents.approval_channel import ApprovalEndpoint

    created_servers = []

    class FlakyApprovalServer:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.close_calls = 0
            created_servers.append(self)

        async def start(self):
            return ApprovalEndpoint(
                host="127.0.0.1",
                port=12345,
                token="ab" * 32,
                task_id=self.kwargs["task_id"],
                agent_id=self.kwargs["agent_id"],
                attempt=self.kwargs["attempt"],
            )

        async def aclose(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise RuntimeError("approval cleanup failed once")

    class FakeProcess:
        returncode = None

    async def spawn(*_args, **_kwargs):
        return FakeProcess()

    async def fail_communication(*_args, **_kwargs):
        raise RuntimeError("subprocess communication failed")

    async def cleanup_process(*_args, **_kwargs):
        return None, False

    monkeypatch.setattr(agent_module, "ForegroundApprovalServer", FlakyApprovalServer)
    monkeypatch.setattr(
        agent_module,
        "prepare_process_tree",
        lambda **_kwargs: SimpleNamespace(spawn_options={}),
    )
    monkeypatch.setattr(agent_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(agent_module, "communicate_process", fail_communication)
    monkeypatch.setattr(
        agent_module,
        "settle_process_tree_after_cancellation",
        cleanup_process,
    )
    state = SharedState(
        tmp_path / "approval-cleanup-state" / "agents.db",
        workspace=tmp_path,
    )
    durable = state.tasks.create_task(
        "exercise approval cleanup",
        role="coder",
        metadata={"agent_id": "approval-cleanup-coder"},
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "approval-cleanup-db",
        model="openai/approval-cleanup-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        lambda: FakeProvider(),
        config=config,
        provider_config_backed=True,
    )

    with pytest.raises(RuntimeError, match="subprocess communication failed") as captured:
        await tool._execute_subprocess_task(
            durable_task=durable,
            agent_id="approval-cleanup-coder",
            policy=PermissionPolicy("interactive"),
            agent_definition=None,
            require_dispatchable=False,
            live_approval=True,
        )

    assert len(created_servers) == 1
    server = created_servers[0]
    assert server.close_calls == 1
    assert server in tool._retired_approval_servers
    assert any(
        "subagent approval cleanup failed" in note
        for note in captured.value.__notes__
    )

    await tool.aclose()

    assert server.close_calls == 2
    assert tool._retired_approval_servers == set()


@pytest.mark.asyncio
async def test_foreground_subprocess_cancel_during_live_approval_fails_closed(
    tmp_path, monkeypatch
) -> None:
    def tool_response(arguments: dict) -> bytes:
        first = {
            "id": "cancel-approval-child",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "cancel-write",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        terminal = {
            "id": "cancel-approval-child",
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        }
        return (
            f"data: {json.dumps(first)}\n\ndata: {json.dumps(terminal)}\n\n"
        ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            payload = tool_response(
                {
                    "file_path": "must-not-write.txt",
                    "content": "blocked\n",
                    "overwrite": True,
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("foreground subprocess must rebuild provider in child")

    state = SharedState(
        tmp_path / "cancel-state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "cancel-db",
        model="loopback/cancel-approval-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
        custom_providers={
            "loopback": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "auth_mode": "none",
                "model_capabilities": {
                    "cancel-approval-child": {"native_tools": True}
                },
            }
        },
    )
    broker_started = asyncio.Event()
    broker_cancelled = asyncio.Event()

    async def broker(agent_id: str, tool_name: str, arguments: dict) -> bool:
        del agent_id, tool_name, arguments
        broker_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            broker_cancelled.set()
            raise

    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    tool.set_foreground_approval_broker(broker)
    run_task = asyncio.create_task(
        tool.run(
            role="coder",
            task="attempt one blocked write",
            agent_id="cancel-approval-coder",
            isolation="shared",
        )
    )
    try:
        await asyncio.wait_for(broker_started.wait(), timeout=15)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=5)
        await asyncio.wait_for(broker_cancelled.wait(), timeout=2)

        durable = state.tasks.list_tasks()
        assert len(durable) == 1
        current = state.tasks.get_task(durable[0].task_id)
        assert current is not None
        assert current.state == "cancelled"
        assert not (tmp_path / "must-not-write.txt").exists()
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_background_agent_runs_provider_in_subprocess(tmp_path, monkeypatch) -> None:
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            requests.append((self.path, self.headers.get("Authorization", "")))
            body = (
                'data: {"id":"background-child","choices":[{"delta":{"content":"background evidence"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"background-child","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    parent_factory_calls = 0

    def parent_factory() -> ProviderABC:
        nonlocal parent_factory_calls
        parent_factory_calls += 1
        raise AssertionError("background subprocess must not call parent factory")

    monkeypatch.setenv("OPENAI_API_KEY", "background-secret")
    monkeypatch.setenv(
        "OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1"
    )
    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        model="openai/background-model",
        agent_execution_mode="subprocess",
        provider_max_attempts=1,
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        parent_factory,
        config=config,
        provider_config_backed=True,
    )
    try:
        started = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="background-process-reviewer",
            background=True,
        )
        assert started.success is True
        assert "Started subagent background-process-reviewer" in started.output

        durable = state.tasks.list_tasks()[0]
        terminal = await asyncio.wait_for(
            tool.wait_for_tasks([durable.task_id]),
            timeout=10,
        )
        assert terminal[0].state == "succeeded"
        assert terminal[0].owner_agent_id == "background-process-reviewer"
        assert terminal[0].result is not None
        assert terminal[0].result["summary"] == "background evidence"
        assert parent_factory_calls == 0
        assert requests == [
            ("/v1/chat/completions", "Bearer background-secret")
        ]
        monitor = tool._subprocess_tasks.get("background-process-reviewer")
        if monitor is not None:
            await asyncio.wait_for(asyncio.shield(monitor), timeout=10)
            await asyncio.sleep(0)
        assert "background-process-reviewer" not in tool._subprocess_tasks
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_subprocess_monitor_cleanup_survives_stop_message_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)
    cancelled = asyncio.Event()

    async def blocked_monitor() -> ToolResult:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monitor = asyncio.create_task(blocked_monitor())
    tool._subprocess_tasks["cleanup-agent"] = monitor
    tool._subprocess_task_ids.add("cleanup-task")

    async def fail_stop_message(*args, **kwargs) -> None:
        del args, kwargs
        raise RuntimeError("subagent stop message persistence failed")

    monkeypatch.setattr(state, "send_message_async", fail_stop_message)

    try:
        await tool.aclose()

        assert cancelled.is_set()
        assert monitor.done()
        assert not tool._subprocess_tasks
        assert not tool._subprocess_task_ids
    finally:
        if not monitor.done():
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
async def test_spawn_agent_close_settles_before_propagating_cancellation(
    tmp_path,
) -> None:
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)
    cancel_seen = asyncio.Event()
    release = asyncio.Event()

    async def resistant_dispatcher() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await release.wait()

    dispatcher = asyncio.create_task(resistant_dispatcher())
    tool._dispatcher_task = dispatcher
    closing = asyncio.create_task(tool.aclose())
    await asyncio.wait_for(cancel_seen.wait(), timeout=1)

    try:
        closing.cancel()
        await asyncio.sleep(0)

        assert closing.done() is False
        assert state._closed is False

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, timeout=1)

        assert dispatcher.done() is True
        assert tool._dispatcher_task is None
        assert state._closed is True
    finally:
        release.set()
        if not dispatcher.done():
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)
        if not state._closed:
            state.close()


@pytest.mark.asyncio
async def test_background_coder_subprocess_keeps_durable_approval_path(
    tmp_path, monkeypatch
) -> None:
    requests = 0

    def tool_response(response_id: str, call_id: str, arguments: dict) -> bytes:
        first = {
            "id": response_id,
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        terminal = {
            "id": response_id,
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        }
        return (
            f"data: {json.dumps(first)}\n\ndata: {json.dumps(terminal)}\n\n"
        ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            nonlocal requests
            requests += 1
            if requests == 1:
                payload = tool_response(
                    "durable-child-1",
                    "write-durable",
                    {
                        "file_path": "durable-child.txt",
                        "content": "durable\n",
                        "overwrite": True,
                    },
                )
            else:
                payload = (
                    'data: {"id":"durable-child-2","choices":[{"delta":'
                    '{"content":"durable write completed"},"finish_reason":null}]}\n\n'
                    'data: {"id":"durable-child-2","choices":[{"delta":{},'
                    '"finish_reason":"stop"}]}\n\n'
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("background coder subprocess must rebuild provider in child")

    state = SharedState(
        tmp_path / "state" / "agents.db",
        workspace=tmp_path,
    )
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        model="loopback/durable-child",
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
        custom_providers={
            "loopback": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "auth_mode": "none",
                "model_capabilities": {
                    "durable-child": {"native_tools": True}
                },
            }
        },
    )
    live_broker_calls = 0

    async def forbidden_live_broker(
        agent_id: str, tool_name: str, arguments: dict
    ) -> bool:
        nonlocal live_broker_calls
        del agent_id, tool_name, arguments
        live_broker_calls += 1
        return True

    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    tool.set_foreground_approval_broker(forbidden_live_broker)
    try:
        started = await tool.run(
            role="coder",
            task="write with durable approval",
            agent_id="durable-coder",
            isolation="shared",
            background=True,
        )
        assert started.success is True

        request = None
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            approvals = state.fetch_messages(
                "lead",
                undelivered_only=True,
                limit=100,
                message_type="approval_request",
            )
            request = next(
                (
                    message
                    for message in approvals
                    if message.sender_id == "durable-coder"
                ),
                None,
            )
            if request is not None:
                break
            durable = state.tasks.list_tasks()[0]
            current = state.tasks.get_task(durable.task_id)
            if current is not None and current.state in {
                "succeeded",
                "failed",
                "cancelled",
            }:
                break
            await asyncio.sleep(0.02)
        durable = state.tasks.list_tasks()[0]
        current = state.tasks.get_task(durable.task_id)
        assert request is not None, (
            "background durable approval request did not arrive; "
            f"task_state={current.state if current is not None else 'missing'} "
            f"task_error={current.error if current is not None else None!r}"
        )
        assert live_broker_calls == 0

        resolved = state.resolve_approval_request(
            request.message_id,
            approved=True,
        )
        assert resolved["approved"] is True

        terminal = await asyncio.wait_for(
            tool.wait_for_tasks([durable.task_id]),
            timeout=10,
        )
        assert terminal[0].state == "succeeded"
        assert requests == 2
        assert live_broker_calls == 0
        assert (
            tmp_path / "durable-child.txt"
        ).read_text(encoding="utf-8") == "durable\n"
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_subprocess_dispatcher_reserves_task_before_child_claim(
    tmp_path, monkeypatch
) -> None:
    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        FakeProvider,
        config=config,
        provider_config_backed=True,
    )
    durable = state.tasks.create_task(
        "inspect tests",
        role="reviewer",
        task_id="dispatch-reservation",
        metadata={
            "agent_id": "reserved-reviewer",
            "dispatchable": True,
            "isolation": "shared",
            "workspace": str(tmp_path.resolve()),
        },
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def delayed_execute(**kwargs) -> ToolResult:
        nonlocal calls
        calls += 1
        assert kwargs["durable_task"].task_id == durable.task_id
        started.set()
        await release.wait()
        state.tasks.cancel_task(durable.task_id, reason="reservation probe complete")
        return ToolResult(success=False, output="", error="reservation probe complete")

    monkeypatch.setattr(tool, "_execute_subprocess_task", delayed_execute)
    try:
        tool.ensure_dispatcher()
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.35)

        assert state.tasks.get_task(durable.task_id).state == "queued"
        assert calls == 1

        release.set()
        await asyncio.wait_for(tool.wait_for_tasks([durable.task_id]), timeout=2)
        assert state.tasks.get_task(durable.task_id).state == "cancelled"
    finally:
        release.set()
        await tool.aclose()


@pytest.mark.asyncio
async def test_dispatcher_does_not_replay_expired_recovery_fenced_task(
    tmp_path, monkeypatch
) -> None:
    clock = [time.time()]
    monkeypatch.setattr("ash.agents.tasks.time.time", lambda: clock[0])
    db_path = tmp_path / "agents.db"
    state = SharedState(db_path)
    durable = state.tasks.create_task(
        "do not replay",
        role="reviewer",
        task_id="ambiguous-restart",
        max_attempts=3,
        metadata={
            "agent_id": "ambiguous-worker",
            "dispatchable": True,
            "isolation": "shared",
            "workspace": str(tmp_path.resolve()),
        },
    )
    lease = state.tasks.claim_task(
        "ambiguous-worker-a1",
        task_id=durable.task_id,
        lease_seconds=1,
    )
    assert lease is not None
    state.tasks.start_task(durable.task_id, lease.token)
    state.tasks.mark_recovery_unsafe(durable.task_id, lease.token)
    state.close()
    clock[0] += 2

    provider_calls = 0

    def provider_factory() -> ProviderABC:
        nonlocal provider_calls
        provider_calls += 1
        return FakeProvider()

    restarted_state = SharedState(db_path)
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        restarted_state,
        provider_factory,
        config=AshConfig(workspace_root=tmp_path, memory_backend="off"),
    )
    try:
        terminal = await asyncio.wait_for(
            tool.wait_for_tasks([durable.task_id]),
            timeout=2,
        )

        assert terminal[0].state == "failed"
        assert (
            terminal[0].error
            == "worker lease expired after execution began; automatic retry suppressed"
        )
        assert provider_calls == 0
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_background_subprocess_stop_cancels_durable_task(
    tmp_path, monkeypatch
) -> None:
    request_started = threading.Event()
    release_response = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            request_started.set()
            release_response.wait(timeout=5)
            body = (
                'data: {"id":"slow-child","choices":[{"delta":{"content":"late"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"slow-child","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("background subprocess must not call parent factory")

    monkeypatch.setenv("OPENAI_API_KEY", "slow-secret")
    monkeypatch.setenv(
        "OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1"
    )
    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        model="openai/slow-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    try:
        started = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="slow-process-reviewer",
            background=True,
        )
        assert started.success is True
        assert await asyncio.to_thread(request_started.wait, 5)

        durable = state.tasks.list_tasks()[0]
        active = state.tasks.get_task(durable.task_id)
        assert active is not None and active.state == "running"

        assert await tool.stop("slow-process-reviewer") is True

        stopped = state.tasks.get_task(durable.task_id)
        assert stopped is not None and stopped.state == "cancelled"
        assert stopped.error == "stopped by persisted message"
        stop_messages = [
            message
            for message in state.fetch_messages(
                "slow-process-reviewer",
                undelivered_only=False,
            )
            if message.message_type == "stop"
        ]
        assert len(stop_messages) == 1
        assert stop_messages[0].delivered is True
        assert "slow-process-reviewer" not in tool._subprocess_tasks
    finally:
        release_response.set()
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_background_subprocess_stop_cleans_coder_worktree(
    tmp_path, monkeypatch
) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    (repository / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=repository,
        check=True,
    )

    request_started = threading.Event()
    release_response = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            request_started.set()
            release_response.wait(timeout=5)
            body = (
                'data: {"id":"coder-child","choices":[{"delta":{"content":"late"},'
                '"finish_reason":null}]}\n\n'
                'data: {"id":"coder-child","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def forbidden_parent_factory() -> ProviderABC:
        raise AssertionError("coder subprocess must not call parent factory")

    monkeypatch.setenv("OPENAI_API_KEY", "coder-secret")
    monkeypatch.setenv(
        "OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1"
    )
    state = SharedState(
        tmp_path / "state" / "agents.db",
        workspace=repository,
    )
    config = AshConfig(
        workspace_root=repository,
        db_directory=tmp_path / "state",
        model="openai/coder-child",
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(repository),
        state,
        forbidden_parent_factory,
        config=config,
        provider_config_backed=True,
    )
    try:
        started = await tool.run(
            role="coder",
            task="inspect before editing",
            agent_id="coder-process",
            background=True,
        )
        assert started.success is True
        assert await asyncio.to_thread(request_started.wait, 15)

        before = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert before.count("worktree ") == 2

        assert await tool.stop("coder-process") is True

        after = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert after.count("worktree ") == 1
        branches = subprocess.run(
            ["git", "branch", "--list", "ash-agent/coder-process"],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert branches.strip() == ""
    finally:
        release_response.set()
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_subprocess_mode_preserves_opaque_python_provider_factory(tmp_path) -> None:
    calls = 0

    def provider_factory() -> ProviderABC:
        nonlocal calls
        calls += 1
        return FakeProvider()

    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        agent_execution_mode="subprocess",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        provider_factory,
        config=config,
    )
    try:
        result = await tool.run(
            role="reviewer",
            task="inspect tests",
            agent_id="sdk-reviewer",
        )

        assert result.success is True
        assert result.output == "evidence: tests pass"
        assert calls == 1
        assert state.tasks.list_tasks()[0].owner_agent_id == "sdk-reviewer"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_interactive_coder_subprocess_without_live_broker_falls_back_in_process(
    tmp_path,
) -> None:
    calls = 0

    class LocalProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert tools is not None
            yield StreamChunk(content="local fallback", is_done=True)

    def provider_factory() -> ProviderABC:
        nonlocal calls
        calls += 1
        return LocalProvider()

    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        agent_execution_mode="subprocess",
        safety_tier="interactive",
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        provider_factory,
        config=config,
        provider_config_backed=True,
    )
    try:
        result = await tool.run(
            role="coder",
            task="inspect tests",
            agent_id="interactive-local-coder",
            isolation="shared",
        )

        assert result.success is True
        assert result.output == "local fallback"
        assert calls == 1
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_background_agent_can_be_stopped(tmp_path) -> None:
    class SlowProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            await asyncio.sleep(10)
            yield StreamChunk(content="late", is_done=True)

    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, SlowProvider)
    result = await tool.run(
        role="reviewer",
        task="inspect tests",
        agent_id="slow-worker",
        background=True,
    )
    assert result.success is True
    await asyncio.sleep(0)
    assert state.get_status("slow-worker").status == "working"
    assert await tool.stop("slow-worker") is True
    assert state.get_status("slow-worker").status == "failed"
    assert state.tasks.list_tasks()[0].state == "cancelled"
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_subagent_never_uses_foreground_approval_broker(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "background-write",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "background.txt",
                                "content": "must stay denied\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                assert any(
                    message.get("role") == "tool"
                    and "Denied by user" in str(message.get("content"))
                    for message in messages
                )
                yield StreamChunk(content="background denied", is_done=True)

    broker_calls: list[tuple[str, str]] = []

    async def broker(agent_id: str, tool_name: str, arguments: dict) -> bool:
        del arguments
        broker_calls.append((agent_id, tool_name))
        return True

    database = tmp_path / "background-policy" / "agents.db"
    state = SharedState(database)
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    tool.set_foreground_approval_broker(broker)

    started = await tool.run(
        role="coder",
        task="attempt background write",
        agent_id="background-coder",
        isolation="shared",
        background=True,
    )
    assert started.success is True

    request = None
    for _ in range(100):
        requests = state.fetch_messages(
            "lead",
            undelivered_only=True,
            limit=100,
            message_type="approval_request",
        )
        request = next(
            (message for message in requests if message.sender_id == "background-coder"),
            None,
        )
        if request is not None:
            break
        await asyncio.sleep(0.01)
    assert request is not None
    assert broker_calls == []

    resolver = SharedState(database)
    try:
        resolver.resolve_approval_request(
            request.message_id,
            approved=False,
            feedback="keep background writes denied",
        )
    finally:
        resolver.close()

    report = await asyncio.wait_for(tool._tasks["background-coder"], timeout=10.0)
    assert report.success is True
    assert report.summary == "background denied"
    assert broker_calls == []
    assert not (tmp_path / "background.txt").exists()
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_subagent_waits_for_durable_approval_and_resumes(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "durable-write",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "durable-approved.txt",
                                "content": "approved later\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="background approved", is_done=True)

    database = tmp_path / "durable-approval" / "agents.db"
    state = SharedState(database)
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)

    started = await tool.run(
        role="coder",
        task="wait for approval then write",
        agent_id="approval-worker",
        isolation="shared",
        background=True,
    )
    assert started.success is True

    request = None
    for _ in range(100):
        request = next(
            (
                message
                for message in state.fetch_messages(
                    "lead", undelivered_only=True, limit=100
                )
                if message.message_type == "approval_request"
                and message.sender_id == "approval-worker"
            ),
            None,
        )
        if request is not None:
            break
        await asyncio.sleep(0.01)

    assert request is not None
    assert not (tmp_path / "durable-approved.txt").exists()
    payload = request.content
    resolver = SharedState(database)
    try:
        resolution = resolver.resolve_approval_request(
            request.message_id,
            approved=True,
        )
        assert resolution["task_id"] == payload["task_id"]
        assert resolution["attempt"] == payload["attempt"]
        assert resolution["arguments_sha256"] == payload["arguments_sha256"]
    finally:
        resolver.close()

    report = await asyncio.wait_for(tool._tasks["approval-worker"], timeout=10.0)
    assert report.success is True
    assert report.summary == "background approved"
    assert (tmp_path / "durable-approved.txt").read_text(encoding="utf-8") == (
        "approved later\n"
    )
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_approval_persists_redacted_bounded_argument_preview(
    tmp_path,
) -> None:
    fake_secret = "supersecretvalue12345"
    large_content = f"password={fake_secret}\n" + ("x" * 10_000)

    class WritingProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert tools is not None
            yield StreamChunk(
                native_tool_calls=[
                    {
                        "id": "preview-write",
                        "name": "write_file",
                        "arguments": {
                            "file_path": "preview.txt",
                            "content": large_content,
                            "overwrite": True,
                        },
                    }
                ],
                is_done=True,
            )

    database = tmp_path / "preview-approval" / "agents.db"
    state = SharedState(database)
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    started = await tool.run(
        role="coder",
        task="request large secret-looking write",
        agent_id="preview-worker",
        isolation="shared",
        background=True,
    )
    assert started.success is True

    request = None
    for _ in range(100):
        requests = state.fetch_messages(
            "lead",
            undelivered_only=True,
            limit=100,
            message_type="approval_request",
        )
        request = next(
            (message for message in requests if message.sender_id == "preview-worker"),
            None,
        )
        if request is not None:
            break
        await asyncio.sleep(0.01)
    assert request is not None
    preview = request.content["arguments_preview"]
    assert fake_secret not in preview
    assert "[REDACTED]" in preview
    assert len(preview) <= 8192
    assert preview.endswith("... [approval arguments truncated]")
    assert len(request.content["arguments_sha256"]) == 64

    assert await tool.stop("preview-worker") is True
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_approval_response_mismatch_fails_closed(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "mismatch-write",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "mismatch.txt",
                                "content": "must not write\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                assert any(
                    "Approval response did not match the active request"
                    in str(message.get("content"))
                    for message in messages
                    if message.get("role") == "tool"
                )
                yield StreamChunk(content="mismatch denied", is_done=True)

    database = tmp_path / "mismatch-approval" / "agents.db"
    state = SharedState(database)
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    started = await tool.run(
        role="coder",
        task="reject mismatched approval",
        agent_id="mismatch-worker",
        isolation="shared",
        background=True,
    )
    assert started.success is True

    request = None
    for _ in range(100):
        requests = state.fetch_messages(
            "lead",
            undelivered_only=True,
            limit=100,
            message_type="approval_request",
        )
        request = next(
            (message for message in requests if message.sender_id == "mismatch-worker"),
            None,
        )
        if request is not None:
            break
        await asyncio.sleep(0.01)
    assert request is not None
    payload = request.content
    state.send_message(
        "lead",
        "mismatch-worker",
        "approval_response",
        {
            "request_message_id": request.message_id,
            "task_id": payload["task_id"],
            "attempt": payload["attempt"],
            "agent_id": payload["agent_id"],
            "tool_name": payload["tool_name"],
            "arguments_sha256": "0" * 64,
            "approved": True,
            "feedback": "",
        },
    )

    report = await asyncio.wait_for(tool._tasks["mismatch-worker"], timeout=10.0)
    assert report.success is True
    assert report.summary == "mismatch denied"
    assert not (tmp_path / "mismatch.txt").exists()
    await tool.aclose()


@pytest.mark.asyncio
async def test_cancelled_approval_send_retires_committed_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SharedState(tmp_path / "cancelled-approval-send" / "agents.db")
    agent_id = "approval-send-worker"
    durable_task_id = "approval-send-task"
    task = state.tasks.create_task(
        "wait for approval",
        task_id=durable_task_id,
        metadata={"workspace": str(tmp_path.resolve())},
    )
    lease = state.tasks.claim_task(agent_id, task_id=task.task_id)
    assert lease is not None
    state.tasks.start_task(durable_task_id, lease.token)
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)

    request_committed = asyncio.Event()
    allow_send_result = asyncio.Event()
    cancellation_requested = asyncio.Event()

    async def hold_result_until_cancelled(
        sender_id: str,
        recipient_id: str,
        message_type: str,
        content: dict[str, Any],
    ) -> int:
        message_id = state.send_message(
            sender_id,
            recipient_id,
            message_type,
            content,
        )
        if message_type == "approval_request":
            request_committed.set()
            await allow_send_result.wait()
        return message_id

    monkeypatch.setattr(state, "send_message_async", hold_result_until_cancelled)
    approval = asyncio.create_task(
        tool._await_durable_approval(
            agent_id=agent_id,
            durable_task_id=durable_task_id,
            attempt=lease.task.attempt,
            tool_name="write_file",
            arguments={"file_path": "never-written.txt", "content": "no\n"},
        )
    )

    try:
        await asyncio.wait_for(request_committed.wait(), timeout=5)
        requests = state.fetch_messages(
            "lead", undelivered_only=True, message_type="approval_request"
        )
        assert len(requests) == 1
        request_id = requests[0].message_id

        async def cancel_approval() -> None:
            approval.cancel()
            cancellation_requested.set()

        cancellation = asyncio.create_task(cancel_approval())
        await asyncio.wait_for(cancellation_requested.wait(), timeout=5)
        allow_send_result.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(approval, timeout=5)
        await cancellation

        persisted = state.fetch_messages(
            "lead", undelivered_only=False, message_type="approval_request"
        )
        request = next(
            message for message in persisted if message.message_id == request_id
        )
        assert request.delivered is True
    finally:
        allow_send_result.set()
        if not approval.done():
            approval.cancel()
            await asyncio.gather(approval, return_exceptions=True)
        current = state.tasks.get_task(durable_task_id)
        if current is not None and current.state in {"leased", "running"}:
            state.tasks.cancel_task(durable_task_id, reason="test cleanup")
        await tool.aclose()


@pytest.mark.asyncio
async def test_durable_approval_is_not_consumed_after_lease_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "approval-workspace"
    workspace.mkdir()
    state = SharedState(
        tmp_path / "expired-approval" / "agents.db", workspace=workspace
    )
    task_id = "expired-approval-task"
    agent_id = "expired-approval-worker"
    state.tasks.create_task(
        "wait for approval",
        task_id=task_id,
        metadata={"workspace": str(workspace.resolve())},
    )
    lease = state.tasks.claim_task(agent_id, task_id=task_id)
    assert lease is not None
    state.tasks.start_task(task_id, lease.token)
    tool = SpawnAgentTool(SafetyGuard(workspace), state, FakeProvider)

    async def approve_then_expire(
        sender_id: str,
        recipient_id: str,
        message_type: str,
        content: dict[str, Any],
    ) -> int:
        request_id = state.send_message(
            sender_id, recipient_id, message_type, content
        )
        state.resolve_approval_request(request_id, approved=True)
        state._conn.execute(
            "UPDATE agent_tasks SET lease_expires_at = 0 WHERE task_id = ?",
            (task_id,),
        )
        state._conn.commit()
        return request_id

    monkeypatch.setattr(state, "send_message_async", approve_then_expire)
    try:
        result = await tool._await_durable_approval(
            agent_id=agent_id,
            durable_task_id=task_id,
            attempt=lease.task.attempt,
            tool_name="write_file",
            arguments={"file_path": "expired.txt", "content": "must not run"},
        )

        assert result == "Approval request is no longer active."
        assert state.tasks.get_task(task_id).state == "running"
    finally:
        await tool.aclose()
        state.close()


@pytest.mark.asyncio
async def test_durable_approval_expiring_during_response_fetch_is_not_consumed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "approval-workspace"
    workspace.mkdir()
    state = SharedState(
        tmp_path / "fetch-expired-approval" / "agents.db", workspace=workspace
    )
    task_id = "fetch-expired-task"
    agent_id = "fetch-expired-worker"
    state.tasks.create_task(
        "wait for approval",
        task_id=task_id,
        metadata={"workspace": str(workspace.resolve())},
    )
    lease = state.tasks.claim_task(agent_id, task_id=task_id)
    assert lease is not None
    state.tasks.start_task(task_id, lease.token)
    tool = SpawnAgentTool(SafetyGuard(workspace), state, FakeProvider)

    async def approve_request(
        sender_id: str,
        recipient_id: str,
        message_type: str,
        content: dict[str, Any],
    ) -> int:
        request_id = state.send_message(
            sender_id, recipient_id, message_type, content
        )
        state.resolve_approval_request(request_id, approved=True)
        return request_id

    original_fetch = state.fetch_messages

    def fetch_then_expire(recipient_id: str, **kwargs: Any):
        messages = original_fetch(recipient_id, **kwargs)
        if recipient_id == agent_id and messages:
            state._conn.execute(
                "UPDATE agent_tasks SET lease_expires_at = 0 WHERE task_id = ?",
                (task_id,),
            )
            state._conn.commit()
        return messages

    monkeypatch.setattr(state, "send_message_async", approve_request)
    monkeypatch.setattr(state, "fetch_messages", fetch_then_expire)
    try:
        result = await tool._await_durable_approval(
            agent_id=agent_id,
            durable_task_id=task_id,
            attempt=lease.task.attempt,
            tool_name="write_file",
            arguments={"file_path": "expired.txt", "content": "must not run"},
        )
        assert result == "Approval request is no longer active."
    finally:
        await tool.aclose()
        state.close()


@pytest.mark.asyncio
async def test_stopping_background_agent_retires_pending_approval(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert tools is not None
            yield StreamChunk(
                native_tool_calls=[
                    {
                        "id": "stop-waiting-write",
                        "name": "write_file",
                        "arguments": {
                            "file_path": "never-written.txt",
                            "content": "no\n",
                            "overwrite": True,
                        },
                    }
                ],
                is_done=True,
            )

    database = tmp_path / "stop-approval" / "agents.db"
    state = SharedState(database)
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    started = await tool.run(
        role="coder",
        task="wait until stopped",
        agent_id="stopped-approval-worker",
        isolation="shared",
        background=True,
    )
    assert started.success is True

    request = None
    for _ in range(100):
        requests = state.fetch_messages(
            "lead",
            undelivered_only=True,
            limit=100,
            message_type="approval_request",
        )
        request = next(
            (message for message in requests if message.sender_id == "stopped-approval-worker"),
            None,
        )
        if request is not None:
            break
        await asyncio.sleep(0.01)
    assert request is not None

    assert await tool.stop("stopped-approval-worker") is True
    persisted = state.fetch_messages(
        "lead",
        undelivered_only=False,
        limit=100,
        message_type="approval_request",
    )
    stopped_request = next(
        message for message in persisted if message.message_id == request.message_id
    )
    assert stopped_request.delivered is True
    assert not (tmp_path / "never-written.txt").exists()
    await tool.aclose()


@pytest.mark.asyncio
async def test_agent_capacity_is_enforced_across_durable_leases(tmp_path) -> None:
    class SlowProvider(FakeProvider):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.started.set()
            await asyncio.sleep(10)
            yield StreamChunk(content="late", is_done=True)

    provider = SlowProvider()
    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(workspace_root=tmp_path, max_concurrent_agents=1)
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, lambda: provider, config=config)
    first = await tool.run(
        role="reviewer", task="first", agent_id="first", background=True
    )
    assert first.success is True
    await provider.started.wait()

    second = await tool.run(
        role="reviewer", task="second", agent_id="second", background=True
    )

    assert second.success is False
    assert "concurrency limit" in (second.error or "")
    states = {task.description: task.state for task in state.tasks.list_tasks()}
    assert states == {"first": "running", "second": "cancelled"}
    await tool.aclose()
    reopened = SharedState(tmp_path / "agents.db")
    try:
        assert reopened.get_status("first").status == "failed"
        assert {
            task.description: task.state for task in reopened.tasks.list_tasks()
        } == {"first": "cancelled", "second": "cancelled"}
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_orchestrator_can_delegate_one_bounded_nested_graph(tmp_path) -> None:
    class OrchestratorProvider(ProviderABC):
        model_name = "orchestrator-provider"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            del temperature
            self.calls += 1
            assert tools is not None
            tool_names = [tool["function"]["name"] for tool in tools]
            assert "delegate_agents" in tool_names, tool_names
            assert "spawn_agent" not in tool_names, tool_names
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "nested-delegate",
                            "name": "delegate_agents",
                            "arguments": {
                                "goal": "inspect the focused change",
                                "tasks": [
                                    {
                                        "key": "review",
                                        "role": "reviewer",
                                        "task": "inspect nested evidence",
                                    }
                                ],
                                "background": False,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                assert any(
                    message.get("role") == "tool"
                    and "leaf evidence" in str(message.get("content"))
                    for message in messages
                ), messages
                yield StreamChunk(content="synthesized nested evidence", is_done=True)

        def count_tokens(self, text: str) -> int:
            return len(text.split())

    class LeafProvider(ProviderABC):
        model_name = "leaf-provider"

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            del temperature, tools
            assert messages[-1]["content"] == "inspect nested evidence"
            yield StreamChunk(content="leaf evidence", is_done=True)

        def count_tokens(self, text: str) -> int:
            return len(text.split())

    providers = [OrchestratorProvider(), LeafProvider()]

    def provider_factory() -> ProviderABC:
        assert providers
        return providers.pop(0)

    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        agent_max_spawn_depth=2,
        max_concurrent_agents=2,
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        provider_factory,
        config=config,
    )
    approvals: list[tuple[str, str]] = []

    async def approve_nested_delegation(
        agent_id: str,
        tool_name: str,
        arguments: dict,
    ) -> bool:
        del arguments
        approvals.append((agent_id, tool_name))
        return True

    tool.set_foreground_approval_broker(approve_nested_delegation)
    try:
        result = await tool.run(
            role="orchestrator",
            task="coordinate a nested review",
            agent_id="orchestrator-1",
        )

        assert result.success is True, (result.error, approvals)
        assert result.output == "synthesized nested evidence"
        assert approvals == [("orchestrator-1", "delegate_agents")]
        assert providers == []
        tasks = sorted(state.tasks.list_tasks(), key=lambda task: task.created_at)
        assert len(tasks) == 2
        root, child = tasks
        assert root.role == "orchestrator"
        assert root.parent_task_id is None
        assert root.metadata["spawn_depth"] == 1
        assert child.role == "reviewer"
        assert child.parent_task_id == root.task_id
        assert child.metadata["spawn_depth"] == 2
        assert child.state == "succeeded"
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_orchestrator_is_flat_by_default(tmp_path) -> None:
    factory_called = False

    def provider_factory() -> ProviderABC:
        nonlocal factory_called
        factory_called = True
        return FakeProvider()

    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        provider_factory,
        config=AshConfig(workspace_root=tmp_path, agent_max_spawn_depth=1),
    )
    try:
        result = await tool.run(
            role="orchestrator",
            task="try to recurse",
            agent_id="flat-orchestrator",
        )
        assert result.success is False
        assert "no remaining delegation depth" in (result.error or "")
        assert factory_called is False
        assert state.tasks.list_tasks() == []
    finally:
        await tool.aclose()


@pytest.mark.asyncio
async def test_orchestrator_nested_graph_runs_inside_subprocess(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = json.loads(self.rfile.read(length) if length else b"{}")
            requests.append(payload)
            call_number = len(requests)
            tool_names = [
                item["function"]["name"] for item in payload.get("tools", [])
            ]
            if call_number == 1:
                assert "delegate_agents" in tool_names
                assert "spawn_agent" not in tool_names
                arguments = json.dumps(
                    {
                        "goal": "inspect nested subprocess evidence",
                        "tasks": [
                            {
                                "key": "review",
                                "role": "reviewer",
                                "task": "inspect nested subprocess evidence",
                            }
                        ],
                        "background": False,
                    },
                    separators=(",", ":"),
                )
                chunks = [
                    {
                        "id": "nested-orchestrator",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "nested-delegate",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_agents",
                                                "arguments": arguments,
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "nested-orchestrator",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                ]
            elif call_number == 2:
                assert "delegate_agents" not in tool_names
                assert payload["messages"][-1]["content"] == (
                    "inspect nested subprocess evidence"
                )
                chunks = [
                    {
                        "id": "nested-leaf",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "subprocess leaf evidence"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ]
            else:
                assert call_number == 3
                assert "delegate_agents" in tool_names
                assert any(
                    message.get("role") == "tool"
                    and "subprocess leaf evidence" in str(message.get("content"))
                    for message in payload["messages"]
                )
                chunks = [
                    {
                        "id": "nested-final",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "subprocess nested synthesis"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ]
            body = "".join(
                "data: " + json.dumps(chunk, separators=(",", ":")) + "\n\n"
                for chunk in chunks
            ) + "data: [DONE]\n\n"
            encoded = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    def parent_factory() -> ProviderABC:
        raise AssertionError("nested subprocess must rebuild providers in the child")

    state = SharedState(tmp_path / "agents.db", workspace=tmp_path)
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        model="nested/nested-subprocess-model",
        custom_providers={
            "nested": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "auth_mode": "none",
                "model_capabilities": {
                    "nested-subprocess-model": {"native_tools": True}
                },
            }
        },
        agent_execution_mode="subprocess",
        agent_max_spawn_depth=2,
        max_concurrent_agents=2,
        provider_max_attempts=1,
        memory_backend="off",
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        parent_factory,
        config=config,
        provider_config_backed=True,
    )

    async def approve_nested_delegation(
        agent_id: str,
        tool_name: str,
        arguments: dict,
    ) -> bool:
        del arguments
        assert agent_id == "subprocess-orchestrator"
        assert tool_name == "delegate_agents"
        return True

    tool.set_foreground_approval_broker(approve_nested_delegation)
    try:
        result = await tool.run(
            role="orchestrator",
            task="coordinate nested subprocess review",
            agent_id="subprocess-orchestrator",
        )

        assert result.success is True, result.error
        assert result.output == "subprocess nested synthesis"
        assert len(requests) == 3
        tasks = sorted(state.tasks.list_tasks(), key=lambda task: task.created_at)
        assert len(tasks) == 2
        assert tasks[1].parent_task_id == tasks[0].task_id
        assert [task.metadata["spawn_depth"] for task in tasks] == [1, 2]
    finally:
        await tool.aclose()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


@pytest.mark.asyncio
async def test_agent_token_budget_changes_report_and_task_to_failure(tmp_path) -> None:
    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(workspace_root=tmp_path, agent_token_budget=1)
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider, config=config)

    result = await tool.run(role="reviewer", task="inspect tests", agent_id="budget")

    assert result.success is False
    assert "exceeded token budget" in (result.error or "")
    assert state.get_status("budget").status == "failed"
    durable = state.tasks.list_tasks()[0]
    assert durable.state == "failed"
    assert durable.used_tokens > durable.token_budget
    report = state.fetch_messages("lead", undelivered_only=False)[-1]
    assert report.content["success"] is False
    await tool.aclose()


@pytest.mark.asyncio
async def test_agent_time_budget_is_enforced_and_persisted(tmp_path) -> None:
    class SlowProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            await asyncio.sleep(10)
            yield StreamChunk(content="late", is_done=True)

    state = SharedState(tmp_path / "agents.db")
    config = AshConfig(workspace_root=tmp_path, agent_time_budget_seconds=1)
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, SlowProvider, config=config)

    result = await tool.run(role="reviewer", task="wait", agent_id="timed")

    assert result.success is False
    assert "time budget" in (result.error or "")
    assert state.get_status("timed").status == "failed"
    assert state.tasks.list_tasks()[0].state == "failed"
    await tool.aclose()


@pytest.mark.asyncio
async def test_coder_agent_edits_isolated_worktree_and_returns_branch(tmp_path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    (repository / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=repository,
        check=True,
    )

    class CodingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "write-1",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "file.txt",
                                "content": "worker\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="implemented and verified", is_done=True)

    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(repository), state, CodingProvider)

    result = await tool.run(
        role="coder",
        task="update file",
        agent_id="coder-1",
    )

    assert result.success is True
    assert "implemented and verified" in result.output
    assert "branch=ash-agent/coder-1" in result.output
    assert (repository / "file.txt").read_text(encoding="utf-8") == "base\n"
    assert (
        subprocess.run(
            ["git", "show", "ash-agent/coder-1:file.txt"],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        == "worker\n"
    )
    report_messages = state.fetch_messages("lead", undelivered_only=False)
    report = report_messages[-1].content
    assert report["artifacts"]["branch"] == "ash-agent/coder-1"
    await tool.aclose()


@pytest.mark.asyncio
async def test_interactive_parent_does_not_auto_approve_subagent_write(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "write-1",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "worker.txt",
                                "content": "should-not-write\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                assert any(
                    message.get("role") == "tool"
                    and "Denied by user" in str(message.get("content"))
                    for message in messages
                )
                yield StreamChunk(content="write was denied", is_done=True)

    state = SharedState(tmp_path / "state" / "agents.db")
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path),
        state,
        WritingProvider,
        config=config,
    )

    result = await tool.run(
        role="coder",
        task="write a file",
        agent_id="interactive-coder",
        isolation="shared",
    )

    assert result.success is True
    assert result.output == "write was denied"
    assert not (tmp_path / "worker.txt").exists()
    await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_inherits_parent_session_allow_rule(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[{
                        "id": "write-allow",
                        "name": "write_file",
                        "arguments": {
                            "file_path": "allowed.txt",
                            "content": "allowed\n",
                            "overwrite": True,
                        },
                    }],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="write completed", is_done=True)

    state = SharedState(tmp_path / "state-allow" / "agents.db")
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    parent_policy = PermissionPolicy(
        "interactive",
        session_rules=[PermissionRule.create("allow", "write_file")],
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    tool.set_permission_policy_provider(lambda: parent_policy)

    result = await tool.run(
        role="coder",
        task="write allowed file",
        agent_id="allowed-coder",
        isolation="shared",
    )

    assert result.success is True
    assert (tmp_path / "allowed.txt").read_text(encoding="utf-8") == "allowed\n"
    await tool.aclose()


@pytest.mark.asyncio
async def test_subagent_inherits_managed_deny_over_auto_approve(tmp_path) -> None:
    class WritingProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[{
                        "id": "write-deny",
                        "name": "write_file",
                        "arguments": {
                            "file_path": "denied.txt",
                            "content": "denied\n",
                            "overwrite": True,
                        },
                    }],
                    is_done=True,
                )
            else:
                assert any(
                    message.get("role") == "tool"
                    and "matched deny rule" in str(message.get("content"))
                    for message in messages
                )
                yield StreamChunk(content="managed deny honored", is_done=True)

    state = SharedState(tmp_path / "state-deny" / "agents.db")
    config = AshConfig(workspace_root=tmp_path, safety_tier="auto_approve")
    parent_policy = PermissionPolicy(
        "auto_approve",
        managed_rules=[PermissionRule.create("deny", "write_file")],
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, WritingProvider, config=config)
    tool.set_permission_policy_provider(lambda: parent_policy)

    result = await tool.run(
        role="coder",
        task="attempt denied file",
        agent_id="denied-coder",
        isolation="shared",
    )

    assert result.success is True
    assert result.output == "managed deny honored"
    assert not (tmp_path / "denied.txt").exists()
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_subagent_uses_start_time_permission_snapshot(tmp_path) -> None:
    class PausedWritingProvider(FakeProvider):
        started = asyncio.Event()
        release = asyncio.Event()

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                type(self).started.set()
                await type(self).release.wait()
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "write-snapshot",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "snapshot.txt",
                                "content": "snapshot\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="snapshot complete", is_done=True)

    PausedWritingProvider.started = asyncio.Event()
    PausedWritingProvider.release = asyncio.Event()
    state = SharedState(tmp_path / "state-snapshot" / "agents.db")
    config = AshConfig(workspace_root=tmp_path, safety_tier="interactive")
    parent_policy = PermissionPolicy(
        "interactive",
        session_rules=[PermissionRule.create("allow", "write_file")],
    )
    tool = SpawnAgentTool(
        SafetyGuard(tmp_path), state, PausedWritingProvider, config=config
    )
    tool.set_permission_policy_provider(lambda: parent_policy)

    started = await tool.run(
        role="coder",
        task="write from snapshot",
        agent_id="snapshot-coder",
        isolation="shared",
        background=True,
    )
    assert started.success is True
    await PausedWritingProvider.started.wait()
    parent_policy.session_rules.clear()
    PausedWritingProvider.release.set()
    report = await tool._tasks["snapshot-coder"]

    assert report.success is True
    assert report.summary == "snapshot complete"
    assert (tmp_path / "snapshot.txt").read_text(encoding="utf-8") == "snapshot\n"
    await tool.aclose()


@pytest.mark.asyncio
async def test_shared_coder_requires_explicit_isolation_choice(tmp_path) -> None:
    class InspectingProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            assert tools is not None
            tool_names = {item["function"]["name"] for item in tools}
            assert "write_file" in tool_names
            assert "spawn_agent" not in tool_names
            yield StreamChunk(content="inspected tools", is_done=True)

    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, InspectingProvider)

    result = await tool.run(
        role="coder",
        task="inspect",
        isolation="shared",
    )

    assert result.success is True
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_agent_consumes_and_acknowledges_steering(tmp_path) -> None:
    class SteeringProvider(FakeProvider):
        def __init__(self) -> None:
            self.calls = 0
            self.started = asyncio.Event()

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            if self.calls == 1:
                self.started.set()
                await asyncio.sleep(0.25)
                yield StreamChunk(content="initial", is_done=True)
            else:
                assert any(
                    message["role"] == "user" and message["content"] == "focus tests"
                    for message in messages
                )
                yield StreamChunk(content="redirected", is_done=True)

    provider = SteeringProvider()
    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, lambda: provider)
    started = await tool.run(
        role="reviewer",
        task="inspect",
        agent_id="steered-worker",
        background=True,
    )
    assert started.success is True
    await provider.started.wait()
    message_id = state.send_to_agent(
        "lead",
        "steered-worker",
        "steer",
        "focus tests",
    )

    for _ in range(30):
        status = state.get_status("steered-worker")
        if status is not None and status.status == "completed":
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("steered worker did not complete")

    message = next(
        item
        for item in state.fetch_messages("steered-worker", undelivered_only=False)
        if item.message_id == message_id
    )
    assert message.delivered is True
    report = state.fetch_messages("lead", undelivered_only=False)[-1]
    assert report.content["summary"] == "redirected"
    await tool.aclose()


@pytest.mark.asyncio
async def test_background_agent_honors_persisted_stop_message(tmp_path) -> None:
    class WaitingProvider(FakeProvider):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.started.set()
            await asyncio.sleep(10)
            yield StreamChunk(content="late", is_done=True)

    provider = WaitingProvider()
    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, lambda: provider)
    await tool.run(
        role="reviewer",
        task="wait",
        agent_id="stopped-worker",
        background=True,
    )
    await provider.started.wait()
    message_id = state.send_message(
        "lead",
        "stopped-worker",
        "stop",
        {},
    )

    background_task = tool._tasks["stopped-worker"]
    await asyncio.wait_for(
        asyncio.gather(background_task, return_exceptions=True),
        timeout=2.0,
    )

    message = next(
        item
        for item in state.fetch_messages("stopped-worker", undelivered_only=False)
        if item.message_id == message_id
    )
    assert message.delivered is True
    status = state.get_status("stopped-worker")
    assert status is not None
    assert status.current_task == "stopped by persisted message"
    durable_task = state.tasks.get_task(str(status.metadata["durable_task_id"]))
    assert durable_task is not None
    assert durable_task.state == "cancelled"
    assert durable_task.error == "stopped by persisted message"
    await tool.aclose()


@pytest.mark.asyncio
async def test_completed_agent_can_resume_from_persisted_report(tmp_path) -> None:
    class ResumeProvider(FakeProvider):
        async def stream_chat(self, messages, temperature=0.0, tools=None):
            yield StreamChunk(content="continued", is_done=True)

    state = SharedState(tmp_path / "state" / "agents.db")
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, ResumeProvider)
    first = await tool.run(
        role="reviewer",
        task="review tests",
        agent_id="reviewer-1",
        isolation="shared",
    )
    assert first.success is True

    resumed = await tool.resume("reviewer-1")

    assert resumed.success is True
    assert "Continued from reviewer-1" in resumed.output
    for _ in range(20):
        if any(
            status.agent_id.startswith("reviewer-1-r-")
            for status in state.list_agents()
        ):
            break
        await asyncio.sleep(0.01)
    assert any(
        status.agent_id.startswith("reviewer-1-r-") for status in state.list_agents()
    )
    tasks = sorted(state.tasks.list_tasks(), key=lambda task: task.created_at)
    assert tasks[1].parent_task_id == tasks[0].task_id
    await tool.aclose()


@pytest.mark.asyncio
async def test_isolated_agent_requires_branch_apply_before_resume(tmp_path) -> None:
    state = SharedState(tmp_path / "state" / "agents.db")
    state.register_agent(
        "coder-1",
        role="coder",
        metadata={"task": "edit", "isolation": "worktree"},
    )
    state.update_status("coder-1", "completed", "done")
    state.send_message(
        "coder-1",
        "lead",
        "agent_report",
        {
            "agent_id": "coder-1",
            "task": "edit",
            "summary": "done",
            "artifacts": {"branch": "ash-agent/coder-1"},
        },
    )
    tool = SpawnAgentTool(SafetyGuard(tmp_path), state, FakeProvider)

    result = await tool.resume("coder-1")

    assert result.success is False
    assert "Apply isolated branch" in (result.error or "")
    await tool.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("shared_root", [False, True])
async def test_fixture_worker_approval_checks_its_own_bound_reader(
    tmp_path, monkeypatch, durable, shared_root
):
    from ash.safety.grants import ArgumentMatcher, MatchOperator
    from ash.sandbox.manager import SandboxManager

    fixture, alternate = tmp_path / "fixture", tmp_path / "other-workspace"
    for workspace in (fixture, alternate):
        workspace.mkdir()
        (workspace / "listed").write_text("Synthetic fixture.")
    worker_root = fixture if shared_root else alternate
    policy = PermissionPolicy(
        "interactive",
        persistent_rules=[
            PermissionRule.create(
                "deny",
                "read_file",
                [ArgumentMatcher("file_path", MatchOperator.OUTSIDE_FILES, ["listed"])],
            )
        ],
    )
    state = SharedState(tmp_path / "agents.db")
    tool = SpawnAgentTool(
        SafetyGuard(fixture),
        state,
        FakeProvider,
        config=AshConfig(workspace_root=fixture, safety_tier="interactive"),
    )
    tool.set_permission_policy_provider(lambda: policy)
    prompts = []

    async def witness(loop, _task):
        # Exercise the real closures on the actual inherited worker registry.
        approve = loop.on_tool_approval
        assert await approve("read_file", {"file_path": "listed"}) is shared_root
        assert not await approve("read_file", {"file_path": "not-listed"})
        assert "read_files" not in loop.tools
        assert not await approve("read_files", {"files": [{"file_path": "listed"}]})
        assert not await approve(
            "write_file", {"file_path": "listed", "content": "not dispatched"}
        )
        return "done"

    async def broker(_agent_id, name, _arguments):
        prompts.append(("broker", name))
        return False

    async def inbox(**kw):
        prompts.append(("durable", kw["tool_name"]))
        return False

    # Only approval wiring is under test; no provider, process effects or task queue.
    monkeypatch.setattr(AshLoop, "run_turn", witness)
    monkeypatch.setattr(SandboxManager, "_backend_available", lambda self, name: False)
    monkeypatch.setattr(
        type(state.tasks), "mark_recovery_unsafe", lambda *a, **kw: None
    )
    monkeypatch.setattr(tool, "_consume_worker_messages", AsyncMock(return_value=None))
    monkeypatch.setattr(tool, "_await_durable_approval", inbox)
    try:
        result, *_ = await tool._run_worker_loop(
            role="coder",
            execution_role="coder",
            agent_definition=None,
            task="observe synthetic approvals",
            workspace=worker_root,
            workspace_identity=SafetyGuard(worker_root).project_root_identity,
            agent_id="fixture",
            durable_task_id="offline",
            durable_lease_token="offline",
            lease_heartbeat=None,
            token_budget=1000,
            time_budget_seconds=4,
            dependency_context="",
            approval_broker=None if durable else broker,
            durable_approval=durable,
            durable_attempt=1,
            spawn_depth=0,
            attempt_state={},
        )
        assert result == "done"
        assert prompts == [("durable" if durable else "broker", "write_file")]
    finally:
        await tool.aclose()
