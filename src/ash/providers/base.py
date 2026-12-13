"""Abstract base contract for LLM provider adapters."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from enum import StrEnum
import inspect
import json
from typing import Any, AsyncGenerator, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field, PrivateAttr, field_validator
from ash.providers.capabilities import ProviderCapabilities, infer_capabilities
from ash.providers.messages import CanonicalMessage, CanonicalToolCall, MessageInput
from ash.providers.replay_affinity import ProviderReplayAffinityError


MAX_PROVIDER_USAGE_TOKENS = 2**53 - 1
MAX_PROVIDER_STOP_REASON_CHARS = 256
MAX_PROVIDER_NATIVE_TOOL_CALLS_PER_CHUNK = 64
MAX_PROVIDER_REASONING_BLOCKS_PER_CHUNK = 4096
MAX_PROVIDER_CHUNK_TEXT_BYTES = 16 * 1024 * 1024
MAX_PROVIDER_CHUNK_STRUCTURED_BYTES = 16 * 1024 * 1024


async def close_async_stream(
    stream: Any,
    *,
    label: str,
    primary_error: BaseException | None = None,
) -> None:
    """Close an async provider/SDK stream without replacing a primary failure."""

    async def invoke_close() -> None:
        close = getattr(stream, "aclose", None)
        if not callable(close):
            close = getattr(stream, "close", None)
        if not callable(close):
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    close_task = asyncio.create_task(invoke_close())
    owner = asyncio.current_task()
    initial_cancellations = owner.cancelling() if owner is not None else 0
    caller_cancellation: asyncio.CancelledError | None = None
    while not close_task.done():
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError as cancellation:
            if (
                owner is not None
                and owner.cancelling() > initial_cancellations
                and caller_cancellation is None
            ):
                caller_cancellation = cancellation
            if close_task.done():
                break
        except BaseException:
            # Inspect the task's final exception below so cleanup precedence is
            # the same whether close completed or raised through shield().
            break

    cleanup_error: BaseException | None = None
    try:
        close_task.result()
    except BaseException as exc:
        cleanup_error = exc

    if isinstance(primary_error, asyncio.CancelledError):
        if cleanup_error is not None:
            primary_error.add_note(
                f"{label} stream cleanup also failed "
                f"({type(cleanup_error).__name__})"
            )
        return

    if caller_cancellation is not None:
        if cleanup_error is not None:
            caller_cancellation.add_note(
                f"{label} stream cleanup also failed "
                f"({type(cleanup_error).__name__})"
            )
        raise caller_cancellation

    if cleanup_error is None:
        return
    if primary_error is not None:
        primary_error.add_note(
            f"{label} stream cleanup also failed "
            f"({type(cleanup_error).__name__})"
        )
        return
    raise RuntimeError(
        f"{label} stream cleanup failed ({type(cleanup_error).__name__})"
    ) from cleanup_error


@asynccontextmanager
async def managed_async_stream(
    stream: Any,
    *,
    label: str,
) -> AsyncIterator[Any]:
    """Keep one SDK stream deterministically closed on EOF, error, or cancellation."""

    primary_error: BaseException | None = None
    try:
        yield stream
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        await close_async_stream(
            stream,
            label=label,
            primary_error=primary_error,
        )


class StreamChunk(BaseModel):
    """A single delta in a streaming provider response.

    Providers yield these in real time as model output arrives. Plain text
    deltas populate ``content``; XML-fallback tool fragments populate
    ``tool_call_delta``. Native adapters emit completed ``native_tool_calls``.
    ``is_done`` flips to ``True`` on the terminal chunk so the loop can
    finalize the turn. ``prompt_tokens`` and
    ``completion_tokens`` are best-effort usage figures. Cache reads and
    writes are included in ``prompt_tokens`` and also exposed separately.
    ``cache_read_tokens_reported`` distinguishes an explicitly reported counter
    from an unavailable one on adapters that provide this provenance.
    """

    content: str = ""
    tool_call_delta: str = ""
    is_done: bool = False
    prompt_tokens: int = Field(default=0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    completion_tokens: int = Field(default=0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    cache_read_tokens: int = Field(default=0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    cache_write_tokens: int = Field(default=0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    # None is unknown (legacy/custom adapters); False means a reliable counter
    # was not supplied, not an observed zero.
    cache_read_tokens_reported: bool | None = None
    usage_source: Literal["provider", "estimated", "unavailable"] = "unavailable"
    stop_reason: str | None = Field(
        default=None,
        max_length=MAX_PROVIDER_STOP_REASON_CHARS,
    )
    reasoning_blocks: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_PROVIDER_REASONING_BLOCKS_PER_CHUNK,
    )
    model: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Fully-formed tool calls from providers that support native
    # OpenAI tool_calls streaming (includes real id for tool_call_id).
    native_tool_calls: list[CanonicalToolCall] | None = Field(
        default=None,
        max_length=MAX_PROVIDER_NATIVE_TOOL_CALLS_PER_CHUNK,
    )
    reasoning: list[dict[str, Any]] | None = Field(
        default=None,
        max_length=MAX_PROVIDER_REASONING_BLOCKS_PER_CHUNK,
    )
    provider_state: list[dict[str, Any]] | None = Field(default=None, max_length=64)

    @field_validator(
        "native_tool_calls",
        "reasoning",
        "reasoning_blocks",
        mode="before",
    )
    @classmethod
    def validate_structured_stream_payload(cls, value: Any) -> Any:
        if value is None:
            return value
        serializable = value
        if isinstance(value, list):
            serializable = [
                item.to_wire() if isinstance(item, CanonicalToolCall) else item
                for item in value
            ]
        try:
            encoded = json.dumps(
                serializable,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("provider structured stream data must be serializable") from exc
        if len(encoded) > MAX_PROVIDER_CHUNK_STRUCTURED_BYTES:
            raise ValueError(
                "provider structured stream data exceeds "
                f"{MAX_PROVIDER_CHUNK_STRUCTURED_BYTES} UTF-8 bytes"
            )
        return value

    @field_validator("provider_state", mode="before")
    @classmethod
    def validate_provider_replay_state(cls, value: Any) -> Any:
        if value is None:
            return value
        validated = CanonicalMessage.model_validate(
            {
                "role": "assistant",
                "content": "",
                "provider_state": value,
            }
        )
        return validated.provider_state

    @field_validator("content", "tool_call_delta")
    @classmethod
    def validate_stream_text(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("provider stream text must be valid UTF-8") from exc
        if size > MAX_PROVIDER_CHUNK_TEXT_BYTES:
            raise ValueError(
                "provider stream text exceeds "
                f"{MAX_PROVIDER_CHUNK_TEXT_BYTES} UTF-8 bytes"
            )
        return value


class CompletionStopCategory(StrEnum):
    """Normalized terminal categories shared by every provider adapter."""

    COMPLETE = "complete"
    TRUNCATED = "truncated"
    FILTERED = "filtered"
    ERROR = "error"


class ProviderCompletionError(RuntimeError):
    """Raised when a provider stream cannot produce a safe terminal outcome."""

    def __init__(
        self,
        message: str,
        *,
        stop_category: CompletionStopCategory | None = None,
    ) -> None:
        super().__init__(message)
        self.stop_category = stop_category


class ProviderMalformedToolArgumentsError(ProviderCompletionError):
    """Malformed native arguments; this response dispatched no tool calls."""

    retriable = True


class ProviderIncompleteStreamError(ProviderCompletionError):
    """Provider stream ended before a terminal chunk and is safe to retry."""

    retriable = True


class CompletionOutcome(BaseModel):
    """Validated provider-neutral result of one complete model request."""

    text: str = ""
    tool_calls: list[CanonicalToolCall] = Field(default_factory=list)
    prompt_tokens: int = Field(0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    completion_tokens: int = Field(0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    cache_read_tokens: int = Field(0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    cache_write_tokens: int = Field(0, ge=0, le=MAX_PROVIDER_USAGE_TOKENS)
    # None is unknown (legacy/custom adapters); False means a reliable counter
    # was not supplied, not an observed zero.
    cache_read_tokens_reported: bool | None = None
    usage_source: Literal["provider", "estimated", "unavailable"] = "unavailable"
    stop_reason: str | None = Field(None, max_length=MAX_PROVIDER_STOP_REASON_CHARS)
    reasoning_blocks: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_PROVIDER_REASONING_BLOCKS_PER_CHUNK,
    )
    provider_state: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    provider_context_policy: dict[str, Any] | None = None
    _provider_state_owner: str | None = PrivateAttr(default=None)
    _provider_state_credential_profile: str | None = PrivateAttr(default=None)
    _provider_state_credential_binding: dict[str, Any] | None = PrivateAttr(
        default=None
    )
    _provider_state_credential_binding_error: ProviderReplayAffinityError | None = (
        PrivateAttr(default=None)
    )

    @field_validator("provider_state", mode="before")
    @classmethod
    def validate_provider_replay_state(cls, value: Any) -> Any:
        if value is None:
            return []
        validated = CanonicalMessage.model_validate(
            {
                "role": "assistant",
                "content": "",
                "provider_state": value,
            }
        )
        return validated.provider_state or []


_COMPLETE_STOP_REASONS = frozenset(
    {
        "complete",
        "completed",
        "done",
        "end",
        "end_turn",
        "eos",
        "function_call",
        "stop",
        "stop_sequence",
        "tool_calls",
        "tool_use",
    }
)
_TRUNCATED_STOP_REASONS = frozenset(
    {"length", "max_output_tokens", "max_tokens", "token_limit"}
)
_FILTERED_STOP_REASONS = frozenset(
    {"blocked", "content_filter", "refusal", "safety"}
)
_ERROR_STOP_REASONS = frozenset(
    {"cancelled", "error", "failed", "rate_limit", "timeout"}
)


def completion_stop_category(reason: str | None) -> CompletionStopCategory:
    """Normalize provider terminal reasons, failing closed on unknown values."""

    if reason is None or not reason.strip():
        return CompletionStopCategory.COMPLETE
    normalized = reason.strip().casefold().replace("-", "_")
    if normalized in _COMPLETE_STOP_REASONS:
        return CompletionStopCategory.COMPLETE
    if normalized in _TRUNCATED_STOP_REASONS:
        return CompletionStopCategory.TRUNCATED
    if normalized in _FILTERED_STOP_REASONS:
        return CompletionStopCategory.FILTERED
    if normalized in _ERROR_STOP_REASONS:
        return CompletionStopCategory.ERROR
    return CompletionStopCategory.ERROR


class ProviderTerminalError(ProviderCompletionError):
    """Provider-reported terminal failure that may be safe to replay."""

    def __init__(self, stop_reason: str | None) -> None:
        self.stop_reason = stop_reason or "error"
        normalized = self.stop_reason.strip().casefold().replace("-", "_")
        self.retriable = normalized in {"rate_limit", "timeout"}
        super().__init__(
            "provider reported an unsuccessful terminal outcome: "
            f"{self.stop_reason}"
        )


@runtime_checkable
class TokenCounterLike(Protocol):
    """Anything with a ``count(text) -> int`` method."""

    def count(self, text: str) -> int: ...


class ProviderCapabilityError(RuntimeError):
    """Raised when runtime capability negotiation cannot preserve protocol safety."""


class ClosedProviderCandidateRejection(ProviderCapabilityError):
    """An unpublished replacement rejected negotiation and closed successfully."""

    def __init__(self, failure: ProviderCapabilityError) -> None:
        self.failure = failure
        super().__init__(str(failure))


class ProviderABC(ABC):
    """Common contract every LLM provider adapter must implement.

    The loop uses :meth:`stream_chat` to receive an async stream of
    :class:`StreamChunk` objects. ``messages`` uses Ash's validated canonical
    shape so the loop does not need provider-specific message encoding.
    Mapping inputs remain supported for compatibility. Vision-capable adapters
    must translate ``tool_result_images`` on tool messages or reject it; the
    Ash-only field must never be forwarded as an unknown provider key.
    """

    provider_family = "custom"
    # Provider-owned opaque checkpoints require an explicit, verified protocol.
    # OpenAI wire compatibility alone must never imply support.
    supports_native_compaction = False
    _ash_declared_capabilities: ProviderCapabilities | None = None

    @abstractmethod
    async def stream_chat(
        self,
        messages: Sequence[MessageInput],
        temperature: float = 0.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        """Yield provider response deltas as the model emits them."""

        # An async generator *must* yield, so we use ``return`` followed by
        # ``yield`` in subclasses; this stub raises to fail loud if a
        # subclass forgets to implement streaming.
        raise NotImplementedError
        yield  # pragma: no cover - makes this a generator

    @abstractmethod
    def count_tokens(self, text: str) -> int:
        """Return the token footprint of ``text`` under this provider."""

        raise NotImplementedError

    @property
    def context_count_mode(self) -> str:
        """Provenance of the local counter used for context estimates."""
        return "unknown"

    def configure_max_tokens(self, max_tokens: int) -> None:
        """Apply a per-request completion ceiling when the adapter supports it."""

        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")

    def configure_reasoning_effort(self, effort: str | None) -> None:
        """Apply a verified effort level, or restore the provider default."""

        support = self.capabilities.reasoning_effort
        if effort is not None and (
            support is None or effort not in support.supported
        ):
            raise ValueError(
                f"reasoning effort {effort!r} is unavailable for {self.model_name}"
            )
        self._configured_reasoning_effort = effort

    @property
    def configured_reasoning_effort(self) -> str | None:
        return getattr(self, "_configured_reasoning_effort", None)

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Identifier of the model this adapter is bound to."""

        raise NotImplementedError

    async def aclose(self) -> None:
        """Release provider resources. Stateless providers may do nothing."""

    @property
    def capabilities(self) -> ProviderCapabilities:
        declared = self._ash_declared_capabilities
        if isinstance(declared, ProviderCapabilities):
            return declared
        return infer_capabilities(self.provider_family, self.model_name)


def stream_chunk_commits_provider(chunk: StreamChunk) -> bool:
    """Return whether a chunk exposes retained model output/state."""

    return bool(
        chunk.content
        or chunk.tool_call_delta
        or chunk.native_tool_calls
        or chunk.reasoning
        or chunk.reasoning_blocks
        or chunk.provider_state
    )
