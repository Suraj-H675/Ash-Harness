import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from ash.cli import (
    _bootstrap_and_headless,
    _bootstrap_and_repl,
    _with_sigterm_cleanup,
    validate_structured_output,
)
from ash.config import AshConfig
from ash.context.history import ContextBudgetExceededError
from ash.core.planner import PlannerError
from ash.core.session import SessionResolutionError, SessionStorageError
from ash.exceptions import ErrorCategory, classify_exception, format_error
from ash.providers.base import ProviderCompletionError
from ash.safety.guard import SafetyViolation
from ash.sandbox import SandboxBackendUnavailable
from ash.ui.headless import HeadlessUI


class _ProviderFailure(RuntimeError):
    pass


_ProviderFailure.__module__ = "ash.providers.fake"


def test_classify_config_validation_error() -> None:
    with pytest.raises(Exception) as caught:
        AshConfig(model="missing-provider-prefix")

    error = classify_exception(caught.value)

    assert error.category == ErrorCategory.CONFIG
    assert "model" in error.message
    assert error.exit_code == 2


def test_classify_policy_storage_sandbox_and_context_errors() -> None:
    assert (
        classify_exception(SafetyViolation("blocked")).category == ErrorCategory.POLICY
    )


def test_opaque_reasoning_context_error_has_safe_actionable_remedy() -> None:
    error = classify_exception(
        ContextBudgetExceededError(
            72904, 59141,
            protected_current_turn=True,
            provider_replay_state_preserved=True,
        )
    )
    assert error.category is ErrorCategory.CONTEXT
    assert error.exit_code == 1
    assert error.retriable is False
    assert "opaque provider reasoning" in error.message
    assert "/restart-context" in error.remedy
    assert "quiescent" in error.remedy
    assert "Inspect the workspace" in error.remedy
    assert "Do not automatically repeat uncertain side effects" in error.remedy
    assert "compact the session" not in error.remedy


def test_plain_context_error_keeps_generic_remedy() -> None:
    error = classify_exception(
        ContextBudgetExceededError(
            900, 400,
            protected_current_turn=True,
            provider_replay_state_preserved=False,
        )
    )
    assert "Reduce the prompt" in error.remedy
    assert (
        classify_exception(SessionStorageError("database corrupt")).category
        == ErrorCategory.STORAGE
    )
    sandbox = classify_exception(SandboxBackendUnavailable("bwrap missing"))
    assert sandbox.category == ErrorCategory.SANDBOX
    assert sandbox.retriable is True
    assert (
        classify_exception(PlannerError("bad plan")).category == ErrorCategory.CONTEXT
    )


def test_active_session_lease_is_not_misdiagnosed_as_database_damage() -> None:
    error = classify_exception(
        SessionStorageError("session '123' is active in another Ash process")
    )
    assert error.category == ErrorCategory.SESSION
    assert error.retriable is True
    assert "other Ash process" in error.remedy
    assert "storage check" not in error.remedy


def test_session_classification_does_not_match_unrelated_value_errors() -> None:
    assert (
        classify_exception(SessionResolutionError("session reference must not be empty")).category
        == ErrorCategory.SESSION
    )
    assert (
        classify_exception(
            ValueError("--resume without a session requires an interactive terminal")
        ).category
        == ErrorCategory.SESSION
    )
    remedy = classify_exception(
        ValueError("--resume without a session requires an interactive terminal")
    ).remedy
    assert "ash sessions list" in remedy
    assert "/sessions" in remedy
    assert (
        classify_exception(ValueError("session belongs to a different workspace")).category
        == ErrorCategory.SESSION
    )
    assert (
        classify_exception(
            ValueError(
                "--resume without a session uses a full-screen picker, which is "
                "unavailable in limited terminal mode; run `ash sessions list`, "
                "then use `ash --resume SESSION`"
            )
        ).category
        == ErrorCategory.SESSION
    )
    assert (
        classify_exception(ValueError("session_retention_days cannot be negative")).category
        != ErrorCategory.SESSION
    )


def test_classify_provider_error_is_retriable_for_transient_failures() -> None:
    error = classify_exception(_ProviderFailure("OpenAI API error: timeout"))

    assert error.category == ErrorCategory.PROVIDER
    assert error.retriable is True
    assert "API key" in error.remedy


def test_malformed_provider_tool_arguments_have_actionable_nonretriable_remedy() -> None:
    error = classify_exception(
        ProviderCompletionError(
            "provider emitted an invalid stream chunk (arguments:value_error)"
        )
    )
    assert error.category == ErrorCategory.PROVIDER
    assert error.retriable is False
    assert "native tool" in error.remedy.lower()
    assert "model" in error.remedy.lower()
    assert "chat template" in error.remedy.lower()
    assert "manual" in error.remedy.lower()
    assert "API key" not in error.remedy
    assert "network" not in error.remedy
    assert "arguments:value_error" in error.to_dict()["message"]

    # Only this explicit completed-stream failure is reclassified. Other
    # provider errors retain their established connectivity/credential advice.
    other_field = classify_exception(
        ProviderCompletionError(
            "provider emitted an invalid stream chunk (reasoning:list_type)"
        )
    )
    assert "API key" in other_field.remedy
    forged_message = classify_exception(
        _ProviderFailure(
            "provider emitted an invalid stream chunk (arguments:value_error)"
        )
    )
    assert "API key" in forged_message.remedy


def test_classify_structured_output_failure_as_output() -> None:
    schema = {"type": "object", "required": ["ok"]}
    with pytest.raises(ValueError) as caught:
        validate_structured_output("not-json", schema)

    error = classify_exception(caught.value)

    assert error.category == ErrorCategory.OUTPUT
    assert "regenerate" in error.remedy


def test_format_error_includes_category_and_remedy() -> None:
    rendered = format_error(classify_exception(SafetyViolation("denied")))

    assert "Error [policy]: denied" in rendered
    assert "Remedy:" in rendered


def test_main_json_prompt_reports_runtime_startup_failure_as_event(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ash.cli import main
    import ash.runtime as runtime_module

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "ollama/test")
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(tmp_path / "db"))

    def fail_runtime(*args, **kwargs):
        del args, kwargs
        raise SandboxBackendUnavailable("sandbox unavailable")

    monkeypatch.setattr(runtime_module, "build_runtime", fail_runtime)

    code = main(["--prompt", "hello", "--output-format", "json"])

    assert code != 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "sandbox"
    assert payload["error"]["message"] == "sandbox unavailable"


def test_main_json_prompt_reports_unsupported_platform_as_event(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ash.cli import main
    import ash.platform_support as platform_module

    monkeypatch.setattr(
        platform_module,
        "platform_support_error",
        lambda: "native platform unsupported; use WSL2",
    )

    code = main(["--prompt", "hello", "--output-format", "json"])

    assert code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "config"
    assert "native platform unsupported" in payload["error"]["message"]


def test_main_json_prompt_reports_unconfigured_provider_as_event(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ash.cli import main
    import ash.commands.setup as setup_module

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "ollama/test")
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(tmp_path / "db"))
    monkeypatch.setattr(setup_module, "_has_provider_configured", lambda config: False)

    code = main(["--prompt", "hello", "--output-format", "json"])

    assert code != 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "config"


def test_main_json_prompt_reports_permission_state_failure_as_event(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ash.cli import main
    import ash.safety.grants as grants_module

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "ollama/test")
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(tmp_path / "db"))

    def fail_permissions(*args, **kwargs):
        del args, kwargs
        raise grants_module.PermissionGrantError("permission state invalid")

    monkeypatch.setattr(grants_module, "load_permission_rules", fail_permissions)

    code = main(["--prompt", "hello", "--output-format", "json"])

    assert code != 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "policy"


def test_main_json_prompt_reports_missing_resume_session_as_event(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ash.cli import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "ollama/test")
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(tmp_path / "db"))

    code = main(
        [
            "--prompt",
            "hello",
            "--output-format",
            "json",
            "--resume",
            "missing",
        ]
    )

    assert code != 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "session"


@pytest.mark.asyncio
async def test_headless_bootstrap_emits_structured_error() -> None:
    class FailingLoop:
        async def start_session(self, session_id=None):
            return SimpleNamespace(session_id="s1")

        async def run_turn(self, prompt):
            raise _ProviderFailure("OpenAI API error: timeout")

        async def aclose(self):
            return None

    stream = io.StringIO()
    ui = HeadlessUI(output_format="stream-json", stream=stream)

    code = await _bootstrap_and_headless(
        FailingLoop(),
        SimpleNamespace(model="openai/gpt-5.2"),
        prompt="hello",
        session_id=None,
        ui=ui,
    )

    assert code == 1
    payload = json.loads(stream.getvalue())
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "provider"
    assert payload["error"]["message"] == "OpenAI API error: timeout"
    assert payload["error"]["retriable"] is True


@pytest.mark.asyncio
async def test_headless_bootstrap_preserves_error_when_runtime_close_fails() -> None:
    class FailingLoop:
        async def start_session(self, session_id=None):
            return SimpleNamespace(session_id="s1")

        async def run_turn(self, prompt):
            raise _ProviderFailure("OpenAI API error: timeout")

        async def aclose(self):
            raise RuntimeError("runtime close failure")

    stream = io.StringIO()
    ui = HeadlessUI(output_format="stream-json", stream=stream)

    code = await _bootstrap_and_headless(
        FailingLoop(),
        SimpleNamespace(model="openai/gpt-5.2"),
        prompt="hello",
        session_id=None,
        ui=ui,
    )

    assert code == 1
    payload = json.loads(stream.getvalue())
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "provider"
    assert payload["error"]["message"] == "OpenAI API error: timeout"


@pytest.mark.asyncio
async def test_repl_bootstrap_formats_missing_session_error(capsys) -> None:
    class MissingSessionLoop:
        closed = False

        async def start_session(self, session_id=None):
            raise KeyError(f"Session not found: {session_id}")

        async def aclose(self):
            self.closed = True

    loop = MissingSessionLoop()

    code = await _bootstrap_and_repl(
        loop,
        SimpleNamespace(),
        SimpleNamespace(),
        session_id="missing",
    )

    assert code == 1
    assert loop.closed is True
    stderr = capsys.readouterr().err
    assert "Error [session]: Session not found: missing" in stderr
    assert "List sessions" in stderr


@pytest.mark.asyncio
async def test_repl_bootstrap_preserves_error_when_runtime_close_fails(capsys) -> None:
    class MissingSessionLoop:
        recovery_summary = None
        recovered_turns = []

        async def start_session(self, session_id=None):
            raise KeyError(f"Session not found: {session_id}")

        async def aclose(self):
            raise RuntimeError("runtime close failure")

    code = await _bootstrap_and_repl(
        MissingSessionLoop(),
        SimpleNamespace(),
        SimpleNamespace(),
        session_id="missing",
    )

    assert code == 1
    stderr = capsys.readouterr().err
    assert "Error [session]: Session not found: missing" in stderr
    assert "List sessions" in stderr


@pytest.mark.asyncio
async def test_repl_bootstrap_classifies_cleanup_failure_after_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    class ClosingLoop:
        recovery_summary = None
        recovered_turns = []

        async def start_session(self, session_id=None):
            return SimpleNamespace(session_id="s1")

        async def aclose(self):
            raise RuntimeError("runtime close failure")

    async def successful_repl(loop, config, sandbox_manager):
        del loop, config, sandbox_manager
        return 0

    monkeypatch.setattr("ash.cli._repl", successful_repl)

    code = await _bootstrap_and_repl(
        ClosingLoop(),
        SimpleNamespace(),
        SimpleNamespace(),
        session_id=None,
    )

    assert code == 1
    stderr = capsys.readouterr().err
    assert "Error [internal]: runtime close failure" in stderr
    assert "Run `ash doctor`" in stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_late_repl_cancellation_settles_runtime_before_propagating(
    monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool,
) -> None:
    terminal_closing = asyncio.Event()
    runtime_closed = []

    async def close_terminal():
        terminal_closing.set()
        await asyncio.Event().wait()

    class ClosingLoop:
        ui = SimpleNamespace(aclose_prompt_surface=close_terminal)

        async def start_session(self, session_id=None):
            return None

        async def aclose(self):
            runtime_closed.append("closed")
            if cleanup_fails:
                raise RuntimeError("secondary runtime cleanup failure")

    async def quit_repl(*_args):
        return 0

    monkeypatch.setattr("ash.cli._repl", quit_repl)
    task = asyncio.create_task(_bootstrap_and_repl(
        ClosingLoop(), SimpleNamespace(), SimpleNamespace(), session_id=None,
    ))
    await asyncio.wait_for(terminal_closing.wait(), timeout=2)
    task.cancel("interrupted while restoring terminal")
    with pytest.raises(asyncio.CancelledError, match="interrupted while restoring terminal"):
        await task
    assert runtime_closed == ["closed"]


@pytest.mark.asyncio
async def test_sigterm_remains_nonzero_if_prompt_shutdown_consumes_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    events = []
    terminal_closing = asyncio.Event()
    signal_handlers = {}

    def add_handler(sig, callback):
        signal_handlers[sig] = callback

    def remove_handler(sig):
        del signal_handlers[sig]
        return True

    async def close_terminal():
        terminal_closing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The prompt surface tolerates cancellation of the task it stops.
            events.append("terminal closed")

    class ClosingLoop:
        ui = SimpleNamespace(aclose_prompt_surface=close_terminal)

        async def start_session(self, session_id=None):
            return None

        async def aclose(self):
            events.append("runtime closed")

    async def quit_repl(*_args):
        return 0

    event_loop = asyncio.get_running_loop()
    monkeypatch.setattr(event_loop, "add_signal_handler", add_handler)
    monkeypatch.setattr(event_loop, "remove_signal_handler", remove_handler)
    monkeypatch.setattr("ash.cli._repl", quit_repl)
    task = asyncio.create_task(_with_sigterm_cleanup(lambda: _bootstrap_and_repl(
        ClosingLoop(), SimpleNamespace(), SimpleNamespace(), session_id=None,
    )))
    await asyncio.wait_for(terminal_closing.wait(), timeout=2)
    signal_handlers[signal.SIGTERM]()
    code = await task

    assert events == ["terminal closed", "runtime closed"]
    assert not signal_handlers
    assert code == 143


@pytest.mark.asyncio
async def test_headless_cleanup_failure_replaces_success_with_one_json_error() -> None:
    class ClosingLoop:
        active_model_id = "openai/test"
        _last_context_tokens = 0
        _last_turn_stop_reason = "completed"
        last_turn_usage = {}
        recovery_summary = None
        recovered_turns = []
        safety_guard = None
        provider = None

        async def start_session(self, session_id=None):
            return SimpleNamespace(session_id="s1")

        async def run_turn(self, prompt):
            del prompt
            return "successful response"

        async def aclose(self):
            raise RuntimeError("runtime close failure")

    stream = io.StringIO()
    ui = HeadlessUI(output_format="json", stream=stream)

    code = await _bootstrap_and_headless(
        ClosingLoop(),
        SimpleNamespace(attachment_token_budget=1024),
        prompt="hello",
        session_id=None,
        ui=ui,
    )

    assert code == 1
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["type"] == "error"
    assert payload["error"]["category"] == "internal"
    assert payload["error"]["message"] == "runtime close failure"
    assert "successful response" not in stream.getvalue()
