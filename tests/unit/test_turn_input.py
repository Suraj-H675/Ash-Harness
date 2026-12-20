import asyncio
import io
import signal
from pathlib import Path

import pytest
from types import SimpleNamespace
from rich.console import Console

from ash.agents.shared_state import SharedState
from ash.config import AshConfig
from ash.core.checkpoints import RecoverySummary
from ash.core.loop import AshLoop
from ash.core.session import SessionStore
from ash.providers.base import ProviderABC, StreamChunk
from ash.providers.capabilities import ProviderCapabilities
from ash.safety.grants import PermissionRule, RuleEffect, load_permission_rules
from ash.safety.guard import SafetyGuard
from ash.safety.policy import PolicyAction
from ash.tools.agent import SpawnAgentTool
from ash.tools.browser import BrowserTypeTool
from ash.tools.filesystem import WriteFileTool
from ash.ui.terminal import TerminalUI
from ash.ui.input_signals import PromptInterrupted
from ash.ui.notifications import NotificationEvent
from ash.ui.turn_input import (
    InteractiveTurnController,
    _cancellation_recovery_status,
)


class RoutedPrompt:
    supports_choice_ui = False

    def __init__(self) -> None:
        self.steering: asyncio.Queue[str] = asyncio.Queue()
        self.approvals: asyncio.Queue[str] = asyncio.Queue()
        self.prompts: list[str] = []

    async def read(self, prompt: str = "> ", *, context: str = "") -> str:
        del context
        self.prompts.append(prompt)
        if prompt.startswith(("Approve", "Plan", "Denial feedback")):
            return await self.approvals.get()
        return await self.steering.get()


class SelectorApprovalPrompt(RoutedPrompt):
    supports_choice_ui = True

    def __init__(self) -> None:
        super().__init__()
        self.selections: asyncio.Queue[str | None] = asyncio.Queue()
        self.choice_calls: list[tuple[str, tuple[str, ...]]] = []
        self.choice_defaults: list[str | None] = []

    async def choose(
        self, title, options, *, default_value=None, context="", dismiss_label="cancel",
    ):
        del context, dismiss_label
        self.choice_calls.append((title, tuple(option.label for option in options)))
        self.choice_defaults.append(default_value)
        return await self.selections.get()

class RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[NotificationEvent, str]] = []

    def notify(self, event: str | NotificationEvent, message: str) -> bool:
        self.calls.append((NotificationEvent(event), message))
        return True


def test_cancellation_status_surfaces_recovery_attention() -> None:
    loop = SimpleNamespace(
        recovery_summary=RecoverySummary(
            interrupted_turns=1,
            unknown_calls=("run_command (call-1)",),
            unresolved_files=(Path("src/app.py"),),
        )
    )

    rendered = _cancellation_recovery_status(loop)

    assert "Recovery needs attention" in rendered
    assert "1 unknown tool outcome(s)" in rendered
    assert "1 unresolved file(s)" in rendered
    assert "Run /recovery" in rendered


def test_cancellation_status_surfaces_safe_compensation() -> None:
    loop = SimpleNamespace(
        recovery_summary=RecoverySummary(
            interrupted_turns=1,
            compensated_calls=2,
        )
    )

    rendered = _cancellation_recovery_status(loop)

    assert "compensated 2 interrupted tool call(s)" in rendered
    assert "Run /recovery for details" in rendered


class BlockingProvider(ProviderABC):
    model_name = "blocking"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.messages = []

    def count_tokens(self, text: str) -> int:
        return len(text.split())

    async def stream_chat(self, messages, temperature=0.0, tools=None):
        self.calls += 1
        self.messages.append(list(messages))
        if self.calls == 1:
            self.started.set()
            await self.release.wait()
            yield StreamChunk(content="initial", is_done=True)
        else:
            yield StreamChunk(content="redirected", is_done=True)


class WriteProvider(ProviderABC):
    model_name = "writer"

    def __init__(self) -> None:
        self.calls = 0

    def count_tokens(self, text: str) -> int:
        return len(text.split())

    async def stream_chat(self, messages, temperature=0.0, tools=None):
        self.calls += 1
        if self.calls == 1:
            yield StreamChunk(
                content=(
                    '<call_tool name="write_file">'
                    '<arg name="file_path">approved.txt</arg>'
                    '<arg name="content">written</arg>'
                    "</call_tool>"
                ),
                is_done=True,
            )
        else:
            yield StreamChunk(content="done", is_done=True)


def make_ui() -> TerminalUI:
    return TerminalUI(
        safety_tier="interactive",
        console=Console(file=io.StringIO(), force_terminal=False),
    )


@pytest.mark.asyncio
async def test_interactive_controller_queues_steering_during_stream(
    tmp_path: Path,
) -> None:
    provider = BlockingProvider()
    prompt = RoutedPrompt()
    statuses: list[str] = []
    notifier = RecordingNotifier()
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
        notifier=notifier,
        notification_include_preview=True,
    )

    turn = asyncio.create_task(controller.run("start"))
    await provider.started.wait()
    await prompt.steering.put("change direction")
    for _ in range(20):
        if loop.pending_steering_count:
            break
        await asyncio.sleep(0)
    provider.release.set()

    assert await turn == "redirected"
    assert ui.transcript.snapshot()[0].kind == "user"
    assert ui.transcript.snapshot()[0].content == "start"
    assert statuses == ["Steering queued (1 pending)."]
    assert notifier.calls == [
        (NotificationEvent.TURN_COMPLETE, "Ash finished: redirected")
    ]
    assert any(
        message["role"] == "user" and message["content"] == "change direction"
        for message in provider.messages[1]
    )


@pytest.mark.asyncio
async def test_interactive_controller_cancels_running_turn(tmp_path: Path) -> None:
    provider = BlockingProvider()
    prompt = RoutedPrompt()
    statuses: list[str] = []
    notifier = RecordingNotifier()
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
        notifier=notifier,
    )

    turn = asyncio.create_task(controller.run("start"))
    await provider.started.wait()
    await prompt.steering.put("/cancel")

    assert await turn is None
    assert statuses == ["Turn cancelled."]
    assert notifier.calls == []
    assert loop.is_turn_running is False
    assert (
        loop.session_store.reconcile_interrupted_turns(loop.current_session.session_id)
        == 0
    )


@pytest.mark.asyncio
async def test_interactive_controller_cancels_on_prompt_interrupt(tmp_path: Path) -> None:
    provider = BlockingProvider()
    statuses: list[str] = []
    ui = make_ui()

    class InterruptedPrompt:
        async def read(self, prompt: str = "> ") -> str:
            del prompt
            await provider.started.wait()
            raise PromptInterrupted

    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        InterruptedPrompt(),  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    assert await controller.run("start") is None
    assert statuses == ["Turn cancelled."]
    assert loop.is_turn_running is False


@pytest.mark.asyncio
async def test_selector_ctrl_c_recovers_turn_without_dispatch(tmp_path: Path) -> None:
    class InterruptedSelectorPrompt(SelectorApprovalPrompt):
        async def choose(
            self,
            title,
            options,
            *,
            default_value=None,
            context="",
            dismiss_label="cancel",
        ):
            del title, options, default_value, context, dismiss_label
            raise PromptInterrupted

    prompt = InterruptedSelectorPrompt()
    statuses: list[str] = []
    ui = make_ui()
    guard = SafetyGuard(tmp_path)
    tool = WriteFileTool(guard)
    store = SessionStore(tmp_path / "sessions.db")
    provider = WriteProvider()
    loop = AshLoop(
        store,
        provider,
        guard,
        ui,
        tmp_path,
        tools={tool.name: tool},
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    response = await controller.run("write the file")

    assert response is None
    assert statuses == ["Turn cancelled."]
    assert provider.calls == 1
    assert loop.is_turn_running is False
    assert not (tmp_path / "approved.txt").exists()
    assert loop.current_session is not None
    calls = [
        call
        for call in store.load_session(loop.current_session.session_id).tool_calls
        if call.tool_name == "write_file"
    ]
    assert len(calls) == 1
    assert calls[0].approved is False
    assert calls[0].dispatched is False
    reports = store.interrupted_recovery_reports(loop.current_session.session_id)
    assert len(reports) == 1
    assert reports[0]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_external_controller_cancellation_is_propagated(
    tmp_path: Path,
) -> None:
    provider = BlockingProvider()
    prompt = RoutedPrompt()
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )
    turn = asyncio.create_task(controller.run("start"))
    await provider.started.wait()

    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn

    assert turn.cancelled()
    assert loop.is_turn_running is False
    assert statuses == ["Turn cancelled."]


@pytest.mark.parametrize("cleanup_owner, fail_reporting", [
    ("steering", False),
    ("turn", False),
    ("requested", False),
    ("approval", False),
    ("turn", True),
    ("requested", True),
])
@pytest.mark.asyncio
async def test_external_cancel_during_cleanup_drains_turn_and_restores_input_owners(
    cleanup_owner: str,
    fail_reporting: bool,
) -> None:
    steering_started = asyncio.Event()
    turn_started = asyncio.Event()
    approval_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    request_cancel = asyncio.Event()
    steering_done = asyncio.Event()
    turn_done = asyncio.Event()
    approval_done = asyncio.Event()
    owned_turn: asyncio.Task | None = None
    statuses: list[str] = []

    async def approval(*_args) -> bool:
        return False

    spawn_agent = SimpleNamespace(foreground_approval_broker=approval)

    def set_broker(broker):
        spawn_agent.foreground_approval_broker = broker

    spawn_agent.set_foreground_approval_broker = set_broker

    class CleanupPrompt(RoutedPrompt):
        async def read(self, prompt: str = "> ", *, context: str = "") -> str:
            assert prompt == "steer> "
            steering_started.set()
            try:
                if cleanup_owner == "requested":
                    await request_cancel.wait()
                    return "/cancel"
                await asyncio.Event().wait()
            finally:
                if cleanup_owner == "steering":
                    cleanup_started.set()
                    await release_cleanup.wait()
                steering_done.set()
            raise AssertionError("synthetic steering input must not return")

    async def run_turn(_user_input, **_kwargs) -> str:
        nonlocal owned_turn
        owned_turn = asyncio.current_task()
        turn_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            if cleanup_owner in {"turn", "requested"}:
                cleanup_started.set()
                await release_cleanup.wait()
            turn_done.set()
        raise AssertionError("synthetic turn must not return")

    loop = SimpleNamespace(
        on_tool_approval=approval,
        on_plan_approval=approval,
        tools={"spawn_agent": spawn_agent},
        recovery_summary=None,
        run_turn=run_turn,
    )
    def write_status(message: str) -> None:
        statuses.append(message)
        if fail_reporting:
            raise BrokenPipeError("synthetic closed status output")

    controller = InteractiveTurnController(
        loop, CleanupPrompt(), make_ui(), write_status=write_status,  # type: ignore[arg-type]
    )

    if cleanup_owner == "approval":
        async def wait_for_approval_idle() -> bool:
            approval_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
                approval_done.set()
            raise AssertionError("synthetic approval wait must not return")

        controller._pending_approval_inputs = 1
        controller._approval_inputs_idle = SimpleNamespace(
            wait=wait_for_approval_idle
        )  # type: ignore[assignment]

    task = asyncio.create_task(controller.run("synthetic offline turn"))
    try:
        await asyncio.wait_for(turn_started.wait(), timeout=2)
        input_started = approval_started if cleanup_owner == "approval" else steering_started
        await asyncio.wait_for(input_started.wait(), timeout=2)
        if cleanup_owner == "requested":
            request_cancel.set()
        else:
            task.cancel("external stop")
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        task.cancel("external stop" if cleanup_owner == "requested" else "repeated stop")
        await asyncio.sleep(0)
        release_cleanup.set()

        with pytest.raises(asyncio.CancelledError) as cancellation:
            await asyncio.wait_for(task, timeout=2)
        input_done = approval_done if cleanup_owner == "approval" else steering_done
        assert input_done.is_set()
        assert turn_done.is_set()
        assert owned_turn is not None and owned_turn.done()
        assert loop.on_tool_approval is approval
        assert loop.on_plan_approval is approval
        assert spawn_agent.foreground_approval_broker is approval
        assert str(cancellation.value) == "external stop"
        assert statuses == ["Turn cancelled."]
        if fail_reporting:
            assert isinstance(cancellation.value.__cause__, BrokenPipeError)
    finally:
        release_cleanup.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if owned_turn is not None and not owned_turn.done():
            owned_turn.cancel()
            await asyncio.gather(owned_turn, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancellation_status_failure_is_visible_without_external_cancel() -> None:
    def write_status(_message: str) -> None:
        raise BrokenPipeError("synthetic closed status output")

    controller = InteractiveTurnController(
        SimpleNamespace(recovery_summary=None), RoutedPrompt(), make_ui(),  # type: ignore[arg-type]
        write_status=write_status,
    )
    turn = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(BrokenPipeError, match="synthetic closed status output"):
        await controller._cancel_turn(turn)  # type: ignore[arg-type]
    assert turn.cancelled()


@pytest.mark.asyncio
async def test_interactive_controller_cancels_linear_turn_on_sigint(
    tmp_path: Path,
) -> None:
    provider = BlockingProvider()
    statuses: list[str] = []
    ui = make_ui()

    class LinearPrompt:
        linear_mode = True

        async def read(self, prompt: str = "> ") -> str:
            del prompt
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        LinearPrompt(),  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )
    previous_sigint = signal.getsignal(signal.SIGINT)
    turn = asyncio.create_task(controller.run("start"))
    await provider.started.wait()
    signal.raise_signal(signal.SIGINT)

    assert await turn is None
    assert statuses == ["Turn cancelled."]
    assert loop.is_turn_running is False
    assert signal.getsignal(signal.SIGINT) == previous_sigint


@pytest.mark.asyncio
async def test_interactive_approval_preempts_steering_reader(tmp_path: Path) -> None:
    prompt = RoutedPrompt()
    await prompt.approvals.put("y")
    statuses: list[str] = []
    notifier = RecordingNotifier()
    ui = make_ui()
    guard = SafetyGuard(tmp_path)
    tool = WriteFileTool(guard)
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        WriteProvider(),
        guard,
        ui,
        tmp_path,
        tools={tool.name: tool},
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
        notifier=notifier,
    )

    response = await controller.run("write the file")

    assert response == "done"
    assert (tmp_path / "approved.txt").read_text() == "written"
    assert any(item.startswith("Approve") for item in prompt.prompts)
    assert statuses == []
    assert notifier.calls == [
        (NotificationEvent.APPROVAL_REQUIRED, "Ash needs approval: write_file"),
        (NotificationEvent.TURN_COMPLETE, "Ash turn complete."),
    ]


class BlockingApprovalPrompt:
    supports_choice_ui = False

    def __init__(self) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.responses: asyncio.Queue[str] = asyncio.Queue()
        self.prompts: list[str] = []

    async def read(self, prompt: str = "> ", *, context: str = "") -> str:
        del context
        self.prompts.append(prompt)
        self.started.put_nowait(prompt)
        return await self.responses.get()


def make_approval_controller(tmp_path: Path, prompt: BlockingApprovalPrompt):
    ui = make_ui()
    loop = SimpleNamespace(
        _config=AshConfig(),
        tools={},
        project_root=tmp_path,
        permission_policy=SimpleNamespace(add_session_rule=lambda _rule: None),
        notify_permission_rules_changed=lambda **_kwargs: None,
    )
    return InteractiveTurnController(loop, prompt, ui), ui


@pytest.mark.asyncio
async def test_linear_sigint_cancels_turn_while_approval_owns_input(
    tmp_path: Path,
) -> None:
    class LinearApprovalPrompt(BlockingApprovalPrompt):
        linear_mode = True

        def __init__(self) -> None:
            super().__init__()
            self.steering_started = asyncio.Event()

        async def read(self, prompt: str = "> ", *, context: str = "") -> str:
            if prompt == "steer> ":
                self.steering_started.set()
                await asyncio.Event().wait()
                raise AssertionError("unreachable")
            return await super().read(prompt, context=context)

    prompt = LinearApprovalPrompt()
    ui = make_ui()
    guard = SafetyGuard(tmp_path)
    tool = WriteFileTool(guard)
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        WriteProvider(),
        guard,
        ui,
        tmp_path,
        tools={tool.name: tool},
    )
    controller = InteractiveTurnController(loop, prompt, ui)
    previous_sigint = signal.getsignal(signal.SIGINT)
    turn = asyncio.create_task(controller.run("write the file"))
    try:
        approval_prompt = await asyncio.wait_for(prompt.started.get(), timeout=1)
        assert approval_prompt.startswith("Approve [y]")
        signal.raise_signal(signal.SIGINT)

        assert await asyncio.wait_for(turn, timeout=1) is None
        assert not (tmp_path / "approved.txt").exists()
        assert controller._pending_approval_inputs == 0
        assert controller._approval_inputs_idle.is_set()
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        assert signal.getsignal(signal.SIGINT) == previous_sigint


@pytest.mark.asyncio
async def test_cancelled_queued_approval_does_not_take_terminal_input(
    tmp_path: Path,
) -> None:
    prompt = BlockingApprovalPrompt()
    controller, _ = make_approval_controller(tmp_path, prompt)
    owner = asyncio.create_task(
        controller.review_mcp_sampling("docs", "request", {})
    )
    queued: asyncio.Task[bool | str] | None = None
    try:
        assert (await prompt.started.get()).startswith("Approve MCP sampling")
        queued = asyncio.create_task(
            controller._prompt_tool_approval("write_file", {"file_path": "x"})
        )
        await asyncio.sleep(0)

        assert prompt.prompts == ["Approve MCP sampling request? [y/N] "]

        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert not owner.done()

        prompt.responses.put_nowait("n")
        assert await owner is False
        assert controller._approval_inputs_idle.is_set()
    finally:
        for task in (owner, queued):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(owner, *(task for task in (queued,) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_approval_owner_hands_input_to_next_request(
    tmp_path: Path,
) -> None:
    prompt = BlockingApprovalPrompt()
    controller, ui = make_approval_controller(tmp_path, prompt)
    owner = asyncio.create_task(
        controller._prompt_tool_approval("write_file", {"file_path": "x"})
    )
    next_request: asyncio.Task[bool | str] | None = None
    try:
        assert (await prompt.started.get()).startswith("Approve [y]")
        next_request = asyncio.create_task(
            controller.review_mcp_sampling("docs", "request", {})
        )
        await asyncio.sleep(0)
        assert len(prompt.prompts) == 1

        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert (
            await asyncio.wait_for(prompt.started.get(), timeout=0.5)
        ).startswith(
            "Approve MCP sampling"
        )
        prompt.responses.put_nowait("y")
        assert await next_request is True
        assert not ui.is_tool_approved_for_session("write_file")
        assert controller._approval_inputs_idle.is_set()
    finally:
        for task in (owner, next_request):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            owner,
            *(task for task in (next_request,) if task is not None),
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_cancelled_approval_drains_preempted_steering_cleanup(
    tmp_path: Path,
) -> None:
    class CleanupPrompt(BlockingApprovalPrompt):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_started = asyncio.Event()
            self.allow_cleanup = asyncio.Event()
            self.cleanup_finished = asyncio.Event()

        async def read(self, prompt: str = "> ", *, context: str = "") -> str:
            if prompt == "steer> ":
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cleanup_started.set()
                    await self.allow_cleanup.wait()
                    self.cleanup_finished.set()
            return await super().read(prompt, context=context)

    prompt = CleanupPrompt()
    controller, ui = make_approval_controller(tmp_path, prompt)
    steering = asyncio.create_task(prompt.read("steer> "))
    controller._steering_read = steering
    owner = asyncio.create_task(
        controller.review_mcp_sampling("docs", "request", {})
    )
    queued = asyncio.create_task(
        controller._prompt_tool_approval("write_file", {"file_path": "x"})
    )
    try:
        await asyncio.wait_for(prompt.cleanup_started.wait(), timeout=0.5)
        owner.cancel()
        await asyncio.sleep(0)

        assert not owner.done()
        assert not steering.done()
        assert not queued.done()
        assert prompt.started.empty()
        assert not controller._approval_inputs_idle.is_set()

        prompt.allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert prompt.cleanup_finished.is_set()
        assert (
            await asyncio.wait_for(prompt.started.get(), timeout=0.5)
        ).startswith("Approve [y]")
        prompt.responses.put_nowait("n")
        assert await queued is False
        assert not ui.is_tool_approved_for_session("write_file")
        assert controller._approval_inputs_idle.is_set()
    finally:
        prompt.allow_cleanup.set()
        for task in (steering, owner, queued):
            if not task.done():
                task.cancel()
        await asyncio.gather(steering, owner, queued, return_exceptions=True)


@pytest.mark.asyncio
async def test_interactive_approval_uses_selector_instead_of_letter_prompt(
    tmp_path: Path,
) -> None:
    prompt = SelectorApprovalPrompt()
    await prompt.selections.put("y")
    ui = make_ui()
    guard = SafetyGuard(tmp_path)
    tool = WriteFileTool(guard)
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        WriteProvider(),
        guard,
        ui,
        tmp_path,
        tools={tool.name: tool},
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
    )

    response = await controller.run("write the file")

    assert response == "done"
    assert (tmp_path / "approved.txt").read_text() == "written"
    assert prompt.choice_calls == [
        (
            "write_file permission",
            (
                "Allow once",
                "Allow scope (session)",
                "Deny",
                "Deny + feedback",
                "More options…",
            ),
        )
    ]
    assert not any(item.startswith("Approve") for item in prompt.prompts)


@pytest.mark.asyncio
async def test_selector_approval_keeps_broader_rules_behind_more_options(
    tmp_path: Path,
) -> None:
    prompt = SelectorApprovalPrompt()
    await prompt.selections.put("more")
    await prompt.selections.put("a")
    ui = make_ui()
    loop = SimpleNamespace(_config=AshConfig())
    controller = InteractiveTurnController(
        loop,  # type: ignore[arg-type]
        prompt,  # type: ignore[arg-type]
        ui,
    )

    selected = await controller._select_approval("write_file", "tool details")

    assert selected == "a"
    assert prompt.choice_defaults == ["n", "back"]
    assert prompt.choice_calls[0][1][-1] == "More options…"
    assert prompt.choice_calls[1][1] == (
        "Allow tool (session)",
        "Allow scope (project)",
        "Edit scope (project)",
        "Deny scope (project)",
        "Back",
    )


@pytest.mark.asyncio
async def test_session_approval_limit_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.safety.policy as policy_module

    monkeypatch.setattr(policy_module, "MAX_SESSION_PERMISSION_RULES", 1)
    prompt = RoutedPrompt()
    await prompt.approvals.put("a")
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        WriteProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    loop.permission_policy.add_session_rule(
        PermissionRule.create(RuleEffect.ALLOW, "run_command")
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    approved = await controller._prompt_tool_approval(
        "write_file",
        {"file_path": "blocked.txt", "content": "not written"},
    )

    assert approved is False
    assert statuses == [
        "Session approval denied: session permission rule limit reached (1)."
    ]
    assert ui.is_tool_approved_for_session("write_file") is False


@pytest.mark.asyncio
async def test_foreground_subagent_routes_ask_to_parent_approval_ui(tmp_path: Path) -> None:
    class ParentProvider(ProviderABC):
        model_name = "parent"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0

        def count_tokens(self, text: str) -> int:
            return len(text.split())

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "spawn-child",
                            "name": "spawn_agent",
                            "arguments": {
                                "role": "coder",
                                "task": "write child file",
                                "agent_id": "approval-child",
                                "isolation": "shared",
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="parent done", is_done=True)

    class ChildProvider(ProviderABC):
        model_name = "child"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0

        def count_tokens(self, text: str) -> int:
            return len(text.split())

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "child-write",
                            "name": "write_file",
                            "arguments": {
                                "file_path": "child-approved.txt",
                                "content": "approved by parent\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="child done", is_done=True)

    prompt = RoutedPrompt()
    await prompt.approvals.put("y")
    await prompt.approvals.put("y")
    notifier = RecordingNotifier()
    ui = make_ui()
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "agent-db",
        safety_tier="interactive",
        memory_backend="off",
    )
    guard = SafetyGuard(tmp_path)
    spawn = SpawnAgentTool(
        guard,
        SharedState(config.db_directory / "agents.db"),
        ChildProvider,
        config=config,
    )
    loop = AshLoop(
        SessionStore(tmp_path / "sessions-subagent.db"),
        ParentProvider(),
        guard,
        ui,
        tmp_path,
        tools={spawn.name: spawn},
        safety_tier="interactive",
        config=config,
    )
    previous_broker_calls: list[tuple[str, str]] = []

    async def previous_broker(
        agent_id: str, tool_name: str, arguments: dict[str, object]
    ) -> bool:
        del arguments
        previous_broker_calls.append((agent_id, tool_name))
        return False

    spawn.set_foreground_approval_broker(previous_broker)
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        notifier=notifier,
    )

    response = await controller.run("delegate the write")
    assert spawn.foreground_approval_broker is previous_broker
    assert previous_broker_calls == []
    await loop.aclose()

    assert response == "parent done"
    assert (tmp_path / "child-approved.txt").read_text(encoding="utf-8") == (
        "approved by parent\n"
    )
    assert sum(item.startswith("Approve") for item in prompt.prompts) == 2
    assert notifier.calls == [
        (NotificationEvent.APPROVAL_REQUIRED, "Ash needs approval: spawn_agent"),
        (
            NotificationEvent.APPROVAL_REQUIRED,
            "Subagent approval-child needs approval: write_file",
        ),
        (NotificationEvent.TURN_COMPLETE, "Ash turn complete."),
    ]


@pytest.mark.asyncio
async def test_foreground_subagent_session_grant_applies_to_same_worker(tmp_path: Path) -> None:
    class ParentProvider(ProviderABC):
        model_name = "parent-session"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0

        def count_tokens(self, text: str) -> int:
            return len(text.split())

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls == 1:
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": "spawn-session-child",
                            "name": "spawn_agent",
                            "arguments": {
                                "role": "coder",
                                "task": "write two child files",
                                "agent_id": "session-child",
                                "isolation": "shared",
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="parent done", is_done=True)

    class ChildProvider(ProviderABC):
        model_name = "child-session"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0

        def count_tokens(self, text: str) -> int:
            return len(text.split())

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            assert tools is not None
            if self.calls in {1, 2}:
                index = self.calls
                yield StreamChunk(
                    native_tool_calls=[
                        {
                            "id": f"child-write-{index}",
                            "name": "write_file",
                            "arguments": {
                                "file_path": f"child-{index}.txt",
                                "content": f"child {index}\n",
                                "overwrite": True,
                            },
                        }
                    ],
                    is_done=True,
                )
            else:
                yield StreamChunk(content="child done", is_done=True)

    prompt = RoutedPrompt()
    await prompt.approvals.put("y")
    await prompt.approvals.put("a")
    await prompt.approvals.put("n")  # must remain unused if the session grant synced
    ui = make_ui()
    config = AshConfig(
        workspace_root=tmp_path,
        db_directory=tmp_path / "agent-session-db",
        safety_tier="interactive",
        memory_backend="off",
    )
    guard = SafetyGuard(tmp_path)
    spawn = SpawnAgentTool(
        guard,
        SharedState(config.db_directory / "agents.db"),
        ChildProvider,
        config=config,
    )
    loop = AshLoop(
        SessionStore(tmp_path / "sessions-subagent-grant.db"),
        ParentProvider(),
        guard,
        ui,
        tmp_path,
        tools={spawn.name: spawn},
        safety_tier="interactive",
        config=config,
    )
    spawn.set_permission_policy_provider(lambda: loop.permission_policy)
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
    )

    response = await controller.run("delegate two writes")
    await loop.aclose()

    assert response == "parent done"
    assert (tmp_path / "child-1.txt").read_text(encoding="utf-8") == "child 1\n"
    assert (tmp_path / "child-2.txt").read_text(encoding="utf-8") == "child 2\n"
    assert sum(item.startswith("Approve") for item in prompt.prompts) == 2
    assert prompt.approvals.qsize() == 1


@pytest.mark.asyncio
async def test_plan_approval_uses_shared_prompt_owner(tmp_path: Path) -> None:
    prompt = RoutedPrompt()
    await prompt.approvals.put("y")
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    notifier = RecordingNotifier()
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        notifier=notifier,
    )
    execution = SimpleNamespace(
        contract=SimpleNamespace(
            contract_id="12345678-plan",
            goal="ship safely",
            definition_of_done=["tests pass"],
            files_in_scope=["ui/"],
        ),
        items=[],
    )

    assert await controller._request_plan_approval(execution) is True
    assert prompt.prompts == ["Plan [y/e/N]? "]
    assert ui.transcript.snapshot()[-1].metadata == {"type": "plan.approval"}
    assert notifier.calls == [
        (NotificationEvent.APPROVAL_REQUIRED, "Ash needs plan approval.")
    ]


@pytest.mark.asyncio
async def test_approval_can_persist_exact_project_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prompt = RoutedPrompt()
    await prompt.approvals.put("p")
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    approved = await controller._request_approval(
        "write_file",
        {"file_path": "docs/result.md", "content": "first"},
    )

    assert approved is True
    rules = load_permission_rules(tmp_path)
    assert len(rules) == 1
    assert rules[0].effect == RuleEffect.ALLOW
    assert [matcher.argument for matcher in rules[0].matchers] == ["file_path"]
    assert (
        loop.permission_policy.evaluate(
            "write_file",
            {"file_path": "docs/result.md", "content": "changed"},
        ).action
        == PolicyAction.ALLOW
    )
    assert (
        loop.permission_policy.evaluate(
            "write_file",
            {"file_path": "src/result.py", "content": "changed"},
        ).action
        == PolicyAction.ASK
    )
    assert statuses == [f"Saved allow rule {rules[0].rule_id} for write_file."]


@pytest.mark.asyncio
async def test_approval_can_allow_exact_session_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prompt = RoutedPrompt()
    await prompt.approvals.put("s")
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(loop, prompt, ui)  # type: ignore[arg-type]
    arguments = {"file_path": "notes.txt", "content": "one"}

    assert await controller._request_approval("write_file", arguments) is True
    assert load_permission_rules(tmp_path) == []
    assert (
        loop.permission_policy.evaluate(
            "write_file", {"file_path": "notes.txt", "content": "two"}
        ).action
        == PolicyAction.ALLOW
    )
    assert (
        loop.permission_policy.evaluate(
            "write_file", {"file_path": "other.txt", "content": "two"}
        ).action
        == PolicyAction.ASK
    )


@pytest.mark.asyncio
async def test_sensitive_tool_arguments_cannot_be_persisted_in_exact_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    secret = "tiny-k"
    prompt = RoutedPrompt()
    await prompt.approvals.put("p")
    statuses: list[str] = []
    ui = make_ui()
    guard = SafetyGuard(tmp_path)
    browser_type = BrowserTypeTool(guard, SimpleNamespace())  # type: ignore[arg-type]
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        guard,
        ui,
        tmp_path,
        tools={browser_type.name: browser_type},
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    approved = await controller._request_approval(
        "browser_type",
        {
            "ref": "tdeadbeef-1:s1:e1",
            "text": secret,
            "submit": False,
            "clear": True,
        },
    )

    assert approved is False
    assert load_permission_rules(tmp_path) == []
    assert statuses and statuses[0].startswith("Permission scope rejected:")
    assert "text" in statuses[0]
    assert secret not in repr(statuses)


@pytest.mark.asyncio
async def test_approval_can_persist_verified_command_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prompt = RoutedPrompt()
    await prompt.approvals.put("c")
    await prompt.approvals.put("pytest")
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    assert (
        await controller._request_approval(
            "run_command",
            {"command_line": "pytest tests/unit -q"},
        )
        is True
    )
    assert (
        loop.permission_policy.evaluate(
            "run_command", {"command_line": "pytest tests/integration -q"}
        ).action
        == PolicyAction.ALLOW
    )
    assert (
        loop.permission_policy.evaluate(
            "run_command", {"command_line": "pytest -q && echo unsafe"}
        ).action
        == PolicyAction.ASK
    )
    assert prompt.prompts[-1].startswith("Approve command prefix")
    assert statuses[0].startswith("Saved allow rule ")


@pytest.mark.asyncio
async def test_approval_can_persist_scoped_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prompt = RoutedPrompt()
    await prompt.approvals.put("x")
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(loop, prompt, ui)  # type: ignore[arg-type]
    arguments = {"file_path": ".env", "content": "secret"}

    assert await controller._request_approval("write_file", arguments) is False


@pytest.mark.asyncio
async def test_approval_can_deny_with_bounded_feedback(tmp_path: Path) -> None:
    prompt = RoutedPrompt()
    await prompt.approvals.put("f")
    await prompt.approvals.put("Use the docs directory instead " + "x" * 600)
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(loop, prompt, ui)  # type: ignore[arg-type]

    feedback = await controller._request_approval(
        "write_file",
        {"file_path": "root.txt", "content": "one"},
    )

    assert isinstance(feedback, str)
    assert feedback.startswith("Use the docs directory instead ")
    assert len(feedback) == 500


@pytest.mark.asyncio
async def test_empty_denial_feedback_falls_back_to_plain_denial(
    tmp_path: Path,
) -> None:
    prompt = RoutedPrompt()
    await prompt.approvals.put("f")
    await prompt.approvals.put("")
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(loop, prompt, ui)  # type: ignore[arg-type]

    assert await controller._request_approval("write_file", {}) is False
    assert load_permission_rules(tmp_path) == []


@pytest.mark.asyncio
async def test_ambiguous_command_prefix_approval_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    prompt = RoutedPrompt()
    await prompt.approvals.put("c")
    await prompt.approvals.put("pytest")
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    approved = await controller._request_approval(
        "run_command",
        {"command_line": "pytest -q && echo unsafe"},
    )

    assert approved is False
    assert load_permission_rules(tmp_path) == []
    assert statuses and statuses[0].startswith("Permission scope rejected:")


class ScriptedPrompt:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def read(self, prompt: str = "> ") -> str:
        self.prompts.append(prompt)
        if not self.responses:
            return ""
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_interactive_controller_reviews_mcp_sampling_with_prompt_input(
    tmp_path: Path,
) -> None:
    prompt = ScriptedPrompt(["y"])
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )

    approved = await controller.review_mcp_sampling(
        "docs",
        "request",
        {"messages": [{"role": "user", "content": "hello"}]},
    )

    assert approved is True
    assert prompt.prompts == ["Approve MCP sampling request? [y/N] "]
    assert controller._pending_approval_inputs == 0
    assert controller._approval_inputs_idle.is_set()


@pytest.mark.asyncio
async def test_interactive_controller_collects_mcp_elicitation_with_prompt_input(
    tmp_path: Path,
) -> None:
    prompt = ScriptedPrompt(["Suraj", "3", "yes", "y"])
    statuses: list[str] = []
    ui = make_ui()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        BlockingProvider(),
        SafetyGuard(tmp_path),
        ui,
        tmp_path,
    )
    controller = InteractiveTurnController(
        loop,
        prompt,  # type: ignore[arg-type]
        ui,
        write_status=statuses.append,
    )
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "title": "Name"},
            "count": {"type": "integer", "title": "Count"},
            "confirm": {"type": "boolean", "title": "Confirm"},
        },
        "required": ["name", "count", "confirm"],
        "additionalProperties": False,
    }

    response = await controller.request_mcp_elicitation(
        "docs", "Provide safe values", schema
    )

    assert response == {
        "action": "accept",
        "content": {"name": "Suraj", "count": 3, "confirm": True},
    }
    assert prompt.prompts[-1].startswith("Submit MCP form")
    assert any("Provide safe values" in status for status in statuses)
    assert controller._pending_approval_inputs == 0
    assert controller._approval_inputs_idle.is_set()


@pytest.mark.asyncio
async def test_linear_sigint_does_not_relabel_settled_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.ui import turn_input

    old_handler = object()
    installed_handler = old_handler

    def set_handler(signum, handler):
        nonlocal installed_handler
        assert signum == signal.SIGINT
        installed_handler = handler

    monkeypatch.setattr(
        turn_input, "signal", SimpleNamespace(
            SIGINT=signal.SIGINT, signal=set_handler, getsignal=lambda _: old_handler,
        ),
    )

    class LinearPrompt(RoutedPrompt):
        linear_mode = True

    class SettlingLoop(AshLoop):
        async def run_turn(self, *args, **kwargs):
            answer = await super().run_turn(*args, **kwargs)
            assert callable(installed_handler)
            # Enqueue the normal in-memory signal callback immediately before
            # this owned turn task becomes done. Do not deliver an OS signal.
            installed_handler(signal.SIGINT, None)
            return answer

    provider = BlockingProvider()
    store = SessionStore(tmp_path / "sessions.db")
    ui = make_ui()
    prompt = LinearPrompt()
    statuses: list[str] = []
    notifier = RecordingNotifier()
    loop = SettlingLoop(store, provider, SafetyGuard(tmp_path), ui, tmp_path)
    controller = InteractiveTurnController(
        loop, prompt, ui, write_status=statuses.append, notifier=notifier,
    )

    owner = asyncio.create_task(controller.run("finish the synthetic turn"))
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=3)
        provider.release.set()
        result = await asyncio.wait_for(owner, timeout=3)
        assert provider.calls == 1
        assert loop.current_session is not None
        persisted = store.load_session(loop.current_session.session_id)
        assert persisted is not None
        assert [(row.role, row.content) for row in persisted.messages] == [
            ("user", "finish the synthetic turn"), ("assistant", "initial"),
        ]
        assert store.latest_incomplete_turn_reason(persisted.session_id) is None
        assert result == "initial"
        assert statuses == []
        assert notifier.calls == [(NotificationEvent.TURN_COMPLETE, "Ash turn complete.")]
    finally:
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        assert installed_handler is old_handler
