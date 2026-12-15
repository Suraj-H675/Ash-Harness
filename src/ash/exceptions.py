"""Custom exceptions and user-facing error classification for Ash."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ash.context.history import ContextBudgetExceededError
from ash.core.redaction import redact_text
from ash.providers.base import (
    ProviderCompletionError,
    ProviderMalformedToolArgumentsError,
)
from ash.ui.safe_text import terminal_safe_text


class ErrorCategory(str, Enum):
    """Stable top-level categories exposed to CLI and automation callers."""

    CONFIG = "config"
    PROVIDER = "provider"
    TOOL = "tool"
    POLICY = "policy"
    SANDBOX = "sandbox"
    CONTEXT = "context"
    STORAGE = "storage"
    SESSION = "session"
    OUTPUT = "output"
    IO = "io"
    INTERNAL = "internal"


@dataclass(frozen=True)
class ErrorInfo:
    """Structured error payload safe to show to users and scripts."""

    category: ErrorCategory
    message: str
    remedy: str
    exit_code: int = 1
    retriable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value,
            "message": self.message,
            "remedy": self.remedy,
            "exit_code": self.exit_code,
            "retriable": self.retriable,
        }


class AshError(Exception):
    """Base exception for Ash errors with optional structured metadata."""

    category = ErrorCategory.INTERNAL
    remedy = (
        "Run `ash doctor`; if the issue persists, report it as an Ash bug with "
        "the redacted error message and reproduction steps."
    )
    exit_code = 1
    retriable = False

    def __init__(
        self,
        message: str,
        *,
        category: ErrorCategory | None = None,
        remedy: str | None = None,
        exit_code: int | None = None,
        retriable: bool | None = None,
    ) -> None:
        super().__init__(message)
        if category is not None:
            self.category = category
        if remedy is not None:
            self.remedy = remedy
        if exit_code is not None:
            self.exit_code = exit_code
        if retriable is not None:
            self.retriable = retriable


class StructuredOutputError(ValueError):
    """Model output could not satisfy the requested structured-output contract."""


class AshConfigError(AshError):
    """Raised when Ash configuration cannot be loaded or validated."""

    category = ErrorCategory.CONFIG
    remedy = "Run `ash setup` or edit ~/.ash/ash.toml, then retry."
    exit_code = 2


class TurnWallBudgetExceededError(AshError):
    """An explicitly requested wall-clock limit interrupted the operation."""

    category = ErrorCategory.CONTEXT
    remedy = (
        "Inspect the workspace, the interrupted session's recorded tool "
        "outcomes, and any unresolved external actions before continuing. "
        "Increase --turn-time-budget if the task needs more time. "
        "Do not blindly replay uncertain side effects."
    )

    def __init__(self, seconds: float) -> None:
        super().__init__(f"turn wall-time budget of {seconds:g} seconds exceeded")


def classify_exception(exc: BaseException) -> ErrorInfo:
    """Classify arbitrary runtime exceptions into stable Ash error groups."""

    if isinstance(exc, AshError):
        return ErrorInfo(
            category=exc.category,
            message=_message(exc),
            remedy=exc.remedy,
            exit_code=exc.exit_code,
            retriable=exc.retriable,
        )

    module = type(exc).__module__
    name = type(exc).__name__
    message = _message(exc)
    lowered = message.casefold()

    if isinstance(exc, StructuredOutputError):
        return ErrorInfo(
            ErrorCategory.OUTPUT,
            message,
            "Ask the model to regenerate output that matches the requested JSON schema.",
        )

    if (
        _is_pydantic_validation_error(exc)
        or module == "ash.config"
        or module == "tomllib"
        or name == "TOMLDecodeError"
        or "cannot load project config" in lowered
    ):
        return ErrorInfo(
            ErrorCategory.CONFIG,
            message,
            "Run `ash doctor`, then fix the reported config value or rerun `ash setup`.",
            exit_code=2,
        )

    if (
        name in {"SessionStorageError", "SessionRuntimeBusyError"}
        and "is active in another ash process" in lowered
    ):
        return ErrorInfo(
            ErrorCategory.SESSION,
            message,
            "Wait for the other Ash process to finish its turn, then retry the operation.",
            retriable=True,
        )

    if name == "SessionForkConflictError":
        return ErrorInfo(
            ErrorCategory.SESSION,
            message,
            "Inspect `ash sessions recovery --session SESSION` and any persisted "
            "external task handles before retrying.",
        )

    if (
        name == "ProviderReplayAffinityError"
        and module == "ash.providers.replay_affinity"
    ):
        return ErrorInfo(
            ErrorCategory.CONTEXT,
            message,
            "The turn is incomplete because Ash could not verify the credential "
            "binding for opaque provider state. Inspect ash sessions recovery "
            "--session SESSION and independently resolve any unknown tool "
            "outcome. When every side effect has a known outcome, create a fresh "
            "reasoning window with interactive /restart-context to review and "
            "explicitly carry forward an eligible exact prior objective, or "
            "enter a literal handoff. The equivalent one-shot command is "
            "ash sessions restart-context --session SESSION --handoff TEXT, "
            "then resume the child session. Earlier actions and approvals are "
            "not copied or replayed.",
            retriable=False,
        )

    if (
        name == "SessionStorageError"
        or module == "sqlite3"
        or "database" in lowered
        or "sqlite" in lowered
    ):
        return ErrorInfo(
            ErrorCategory.STORAGE,
            message,
            "Run `ash storage check`; if needed, create a backup and restore a known-good sessions database.",
            retriable=False,
        )

    session_selection_value_error = isinstance(exc, ValueError) and (
        name == "SessionResolutionError"
        or lowered in {
            "no sessions found in this project",
            "no session found to continue in this project",
            "session belongs to a different workspace",
            "--resume without a session requires an interactive terminal",
            "--resume without a session uses a full-screen picker, which is unavailable "
            "in screen-reader mode; run `ash sessions list`, then use `ash --resume "
            "session`",
            "--resume without a session uses a full-screen picker, which is unavailable "
            "in limited terminal mode; run `ash sessions list`, then use `ash --resume "
            "session`",
            "--fork-session requires --continue, --resume, or --session",
        }
    )
    if (isinstance(exc, KeyError) and "session" in lowered) or session_selection_value_error:
        return ErrorInfo(
            ErrorCategory.SESSION,
            message.strip("'"),
            "List sessions with `ash sessions list` (or `/sessions` inside the REPL), "
            "then resume a listed session or start a new session without --session.",
        )

    if name in {"SafetyViolation", "PermissionDeniedError"} or module.startswith(
        "ash.safety."
    ):
        return ErrorInfo(
            ErrorCategory.POLICY,
            message,
            "Review the requested path, command, or permission mode before retrying.",
            exit_code=2,
        )

    if name == "SandboxBackendUnavailable" or module.startswith("ash.sandbox."):
        return ErrorInfo(
            ErrorCategory.SANDBOX,
            message,
            "Install an available sandbox backend, choose a less privileged safety mode, or configure Ash for this host.",
            retriable=True,
        )

    if isinstance(exc, ProviderMalformedToolArgumentsError):
        return ErrorInfo(
            ErrorCategory.PROVIDER,
            message,
            "The model or provider returned malformed native tool arguments. "
            "Ash did not execute tool calls from that response. "
            "Inspect the session and workspace before manually retrying; "
            "the current request cannot be safely completed.",
            retriable=False,
        )

    if type(exc) is ProviderCompletionError and lowered.startswith(
        "provider emitted an invalid stream chunk (arguments:"
    ):
        return ErrorInfo(
            ErrorCategory.PROVIDER,
            message,
            "The model or provider emitted malformed native tool arguments. "
            "Check model and chat template support for native tool calling; "
            "inspect the session before manually retrying. "
            "Ash did not automatically replay this response.",
            retriable=False,
        )

    if _is_provider_error(module, lowered):
        return ErrorInfo(
            ErrorCategory.PROVIDER,
            message,
            "Check the selected model, API key, base URL, local provider process, and network connectivity.",
            retriable=_looks_transient(lowered),
        )

    if module.startswith("ash.tools.") or name.endswith(
        ("ToolError", "SkillParseError")
    ):
        return ErrorInfo(
            ErrorCategory.TOOL,
            message,
            "Inspect the tool arguments and workspace state, then retry the command.",
        )

    if module.startswith("ash.context.") or "context" in lowered or "token" in lowered:
        if (
            isinstance(exc, ContextBudgetExceededError)
            and exc.provider_replay_state_preserved
        ):
            return ErrorInfo(
                ErrorCategory.CONTEXT,
                message,
                "Opaque provider reasoning cannot be shortened safely within "
                "the current turn. Inspect the workspace and recorded tool "
                "outcomes before continuing in a fresh session. In an "
                "interactive session, use /restart-context to review an "
                "eligible exact prior objective and explicitly carry it "
                "forward, or provide a literal handoff. When the source "
                "session is quiescent, use /restart-context or "
                "`ash sessions restart-context --session SESSION --handoff TEXT` "
                "to start a new reasoning window without "
                "replaying earlier actions. Otherwise use a larger supported "
                "input window or verified provider-native compaction. "
                "Do not automatically repeat uncertain side effects.",
            )
        return ErrorInfo(
            ErrorCategory.CONTEXT,
            message,
            "Reduce the prompt, attach fewer files, compact the session, or switch to a larger-context model.",
        )

    if name in {"PlannerError", "SprintTransitionError"}:
        return ErrorInfo(
            ErrorCategory.CONTEXT,
            message,
            "Review the generated plan or sprint state, then retry the request.",
        )

    if "json schema" in lowered or "structured output" in lowered:
        return ErrorInfo(
            ErrorCategory.OUTPUT,
            message,
            "Fix the JSON schema or ask the model to regenerate output that matches it.",
        )

    if isinstance(exc, (OSError, PermissionError)):
        return ErrorInfo(
            ErrorCategory.IO,
            message,
            "Check filesystem permissions, disk space, and the path referenced in the error.",
            retriable=isinstance(exc, TimeoutError),
        )

    return ErrorInfo(
        ErrorCategory.INTERNAL,
        message,
        "Run `ash doctor`; if the issue persists, report it as an Ash bug with "
        "the redacted error message and reproduction steps.",
    )


def format_error(info: ErrorInfo) -> str:
    """Render a concise human-readable error with an actionable next step."""

    message = terminal_safe_text(info.message, single_line=True)
    remedy = terminal_safe_text(info.remedy, single_line=True)
    return f"Error [{info.category.value}]: {message}\nRemedy: {remedy}"


def _message(exc: BaseException) -> str:
    message = str(exc).strip()
    return redact_text(message or type(exc).__name__)


def _is_pydantic_validation_error(exc: BaseException) -> bool:
    try:
        from pydantic import ValidationError
    except Exception:  # pragma: no cover - pydantic is a runtime dependency
        return False
    return isinstance(exc, ValidationError)


def _is_provider_error(module: str, lowered_message: str) -> bool:
    if module.startswith("ash.providers."):
        return True
    if module == "openai" or module.startswith("openai."):
        return True
    provider_markers = (
        "api key",
        "api error",
        "connection error",
        "rate limit",
        "ollama",
        "openai",
        "anthropic",
        "deepseek",
        "groq",
        "configured providers failed",
    )
    return any(marker in lowered_message for marker in provider_markers)


def _looks_transient(lowered_message: str) -> bool:
    transient_markers = (
        "timeout",
        "temporarily",
        "connection",
        "rate limit",
        "429",
        "500",
        "502",
        "503",
        "504",
    )
    return any(marker in lowered_message for marker in transient_markers)
