"""OpenAI Responses adapter backed by an eligible ChatGPT plan."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, AsyncGenerator

import openai  # type: ignore[import-not-found]

from ash.context.tokens import OpenAITokenCounter, token_count_mode
from ash.providers.base import (
    ProviderABC,
    ProviderTerminalError,
    StreamChunk,
    TokenCounterLike,
)
from ash.providers.messages import MessageInput
from ash.providers.openai import _owned_openai_http_client
from ash.providers.openai_chatgpt_auth import (
    CHATGPT_RESOURCE,
    ChatGPTAuthSession,
)
from ash.providers.openai_responses import (
    prepare_openai_responses_input,
    stream_openai_responses,
)
from ash.providers.replay_affinity import verify_provider_replay_identity
from ash.providers.replay_state import ProviderReplayCredentialIdentity


_RETRYABLE_CHATGPT_RESPONSE_FAILURES = frozenset(
    {
        "subscription_sharing_usage_unavailable",
        "subscription_sharing_user_unavailable",
    }
)


class ChatGPTResponsesTerminalError(ProviderTerminalError):
    """Responses failure with preview-specific safe retry classification."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.retriable = code in _RETRYABLE_CHATGPT_RESPONSE_FAILURES


prepare_chatgpt_responses_input = prepare_openai_responses_input


class OpenAIChatGPTProvider(ProviderABC):
    """Stateless Responses provider using OAuth plan credentials."""

    provider_family = "openai"

    def __init__(
        self,
        model_name: str,
        *,
        auth_session: ChatGPTAuthSession | None = None,
        token_counter: TokenCounterLike | None = None,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        if not model_name.strip():
            raise ValueError("ChatGPT plan model name cannot be empty")
        self._model_name = model_name
        self._auth_session = auth_session or ChatGPTAuthSession()
        self._token_counter = token_counter or OpenAITokenCounter(model_name)
        self._client_factory = client_factory
        # An Ash provider is long-lived across a coding turn's many model
        # requests. Keep one transport/connection pool, but construct a fresh
        # SDK wrapper with the current OAuth bearer for *every* request.
        self._http_client: Any | None = None
        self._closed = False

    @property
    def model_name(self) -> str:
        return self._model_name

    def count_tokens(self, text: str) -> int:
        return self._token_counter.count(text)

    @property
    def context_count_mode(self) -> str:
        if getattr(self.count_tokens, "__func__", None) is OpenAIChatGPTProvider.count_tokens:
            return token_count_mode(self._token_counter)
        return "unknown"

    @property
    def responses_reasoning_transport_estimate(self) -> bool:
        # First-party Responses transport estimate, not a capability inferred
        # from a model name or a custom endpoint. Use it only with the default
        # offline three-character ASCII estimator.
        return (
            type(self._token_counter) is OpenAITokenCounter
            and self._token_counter.using_approximation
        )

    def replay_credential_identity(self) -> ProviderReplayCredentialIdentity | None:
        resolve_identity = getattr(
            self._auth_session,
            "verified_account_identity",
            None,
        )
        account_identity = resolve_identity() if callable(resolve_identity) else None
        if account_identity is None:
            return None
        return ProviderReplayCredentialIdentity.from_verified_subject(
            *account_identity
        )

    def configure_max_tokens(self, max_tokens: int) -> None:
        # ChatGPT-plan preview currently rejects max_output_tokens. Retain
        # validation because the Ash loop calls this provider-neutral hook.
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")

    def configure_prompt_cache(
        self,
        *,
        enabled: bool,
        cache_key: str = "",
        retention: str = "memory",
    ) -> None:
        del enabled, cache_key
        if retention not in {"memory", "extended"}:
            raise ValueError("prompt cache retention must be memory or extended")

    def _new_client(self, access_token: str) -> Any:
        if self._closed:
            raise RuntimeError("ChatGPT provider has been closed")
        if self._client_factory is not None:
            return self._client_factory(access_token)
        if self._http_client is None:
            self._http_client = _owned_openai_http_client(cookie_free=True)
        return openai.AsyncOpenAI(
            api_key=access_token,
            base_url=CHATGPT_RESOURCE,
            max_retries=0,
            http_client=self._http_client,
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._http_client is not None:
            # If close fails, retain ownership so the caller can retry
            # shutdown (including Ash's retired-provider cleanup).
            await self._http_client.aclose()
            self._http_client = None
        self._closed = True

    async def stream_chat(
        self,
        messages: Sequence[MessageInput],
        temperature: float = 0.0,
        tools: list[dict[str, Any]] | None = None,
        *,
        on_reasoning_effort_submitted: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        del temperature
        if self._closed:
            raise RuntimeError("ChatGPT provider has been closed")
        resolve_token_identity = getattr(
            self._auth_session,
            "access_token_with_identity",
            None,
        )
        if callable(resolve_token_identity):
            access_token, issuer, subject = await resolve_token_identity()
            identity = ProviderReplayCredentialIdentity.from_verified_subject(
                issuer,
                subject,
            )
        else:
            access_token = await self._auth_session.access_token()
            identity = None
        verify_provider_replay_identity(
            identity,
            provider_family=self.provider_family,
            model_name=self.model_name,
        )
        client = self._new_client(access_token)
        request_options: dict[str, Any] = {}
        if self.configured_reasoning_effort is not None:
            request_options["reasoning"] = {
                "effort": self.configured_reasoning_effort
            }
        async for chunk in stream_openai_responses(
            client,
            model_name=self._model_name,
            messages=messages,
            tools=tools,
            request_options=request_options,
            error_label="OpenAI ChatGPT Responses",
            error_secrets=(access_token,),
            terminal_error_factory=ChatGPTResponsesTerminalError,
            on_reasoning_effort_submitted=on_reasoning_effort_submitted,
        ):
            yield chunk
