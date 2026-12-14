"""Resolve the concrete provider connection used by Ash at runtime.

Provider setup, diagnostics, and provider construction must agree on the
destination that receives credentials.  This module deliberately contains no
network I/O; it turns the selected model plus user-owned configuration into a
validated, immutable connection description.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Mapping, TypeGuard
from urllib.parse import urlsplit

import httpx

from ash import __version__
from ash.core.redaction import redact_known_secrets
from ash.provider_catalog import BUILTIN_PROVIDERS
from ash.safe_io import strict_json_loads
from ash.providers.identifiers import parse_model_string

if TYPE_CHECKING:
    from ash.config import AshConfig


class ProviderConfigurationError(ValueError):
    """Raised when the selected provider cannot be constructed safely."""


CatalogFormat = Literal[
    "openai",
    "anthropic",
    "google",
    "ollama",
    "lmstudio",
    "together",
    "xai",
    "fireworks",
    "huggingface",
]
LocalDiscoveryCatalogFormat = Literal["openai", "ollama", "lmstudio"]
AuthMode = Literal[
    "bearer",
    "anthropic",
    "none",
    "chatgpt",
    "adc",
    "aws_sigv4",
    "azure_entra",
]
MAX_PROVIDER_CATALOG_BYTES = 2_000_000
MAX_PROVIDER_ERROR_BYTES = 64 * 1024
GOOGLE_API_CLIENT_HEADER = f"ash-harness-oai/{__version__}"
_LOCAL_DISCOVERY_ADDRESSES = ("127.0.0.1", "::1")
_LOCAL_DISCOVERY_ROUTE_TIMEOUT = 0.20
_LOCAL_DISCOVERY_TOTAL_TIMEOUT = 1.25
_LOCAL_DISCOVERY_ROUTES: tuple[
    tuple[str, int, str, LocalDiscoveryCatalogFormat], ...
] = (
    ("ollama", 11434, "/api/tags", "ollama"),
    ("lmstudio", 1234, "/api/v1/models", "lmstudio"),
    ("vllm", 8000, "/v1/models", "openai"),
)


@dataclass(frozen=True)
class ProviderConnection:
    """The exact endpoint, authentication, and catalog contract for a model."""

    provider: str
    model_name: str
    base_url: str
    catalog_endpoint: str
    catalog_format: CatalogFormat
    auth_mode: AuthMode
    api_key: str = ""
    uses_default_base_url: bool = False

    @property
    def client_headers(self) -> dict[str, str]:
        if self.provider == "google":
            return {"x-goog-api-client": GOOGLE_API_CLIENT_HEADER}
        return {}

    @property
    def headers(self) -> dict[str, str]:
        headers = self.client_headers
        if self.auth_mode == "bearer" and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            return headers
        if self.auth_mode == "anthropic" and self.api_key:
            headers.update(
                {
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                }
            )
        return headers

    @property
    def credential_description(self) -> str:
        if self.auth_mode == "none":
            return "no API key is required"
        if self.auth_mode == "chatgpt":
            return "ChatGPT plan sign-in is configured"
        if self.auth_mode == "adc":
            return "Google Application Default Credentials are configured"
        if self.auth_mode == "aws_sigv4":
            return "AWS credential-chain SigV4 authentication is configured"
        if self.auth_mode == "azure_entra":
            return "Microsoft Entra / managed identity authentication is configured"
        return "API key is configured"


class ProviderVerificationError(RuntimeError):
    """Raised when a provider catalog cannot be verified safely."""


def discover_default_local_provider_ids() -> tuple[str, ...]:
    """Discover built-in local runtimes with a valid inference model catalog."""

    return asyncio.run(_discover_default_local_provider_ids_async())


async def _discover_default_local_provider_ids_async() -> tuple[str, ...]:
    discovered: set[str] = set()
    try:
        async with asyncio.timeout(_LOCAL_DISCOVERY_TOTAL_TIMEOUT):
            for provider_id, port, path, catalog_format in _LOCAL_DISCOVERY_ROUTES:
                for address in _LOCAL_DISCOVERY_ADDRESSES:
                    host = f"[{address}]" if ":" in address else address
                    endpoint = f"http://{host}:{port}{path}"
                    try:
                        async with asyncio.timeout(_LOCAL_DISCOVERY_ROUTE_TIMEOUT):
                            async with httpx.AsyncClient(
                                timeout=httpx.Timeout(_LOCAL_DISCOVERY_ROUTE_TIMEOUT),
                                trust_env=False,
                                follow_redirects=False,
                                headers={
                                    "Accept": "application/json",
                                    "Accept-Encoding": "identity",
                                },
                            ) as client:
                                async with client.stream("GET", endpoint) as response:
                                    if response.status_code != 200:
                                        continue
                                    payload = await _read_bounded_local_catalog(response)
                        if _parse_local_discovery_catalog(payload, catalog_format):
                            discovered.add(provider_id)
                            break
                    except (
                        httpx.HTTPError,
                        ProviderVerificationError,
                        TimeoutError,
                    ):
                        continue
    except TimeoutError:
        pass

    return tuple(
        descriptor.id
        for descriptor in BUILTIN_PROVIDERS
        if descriptor.id in discovered
    )


async def _read_bounded_local_catalog(response: httpx.Response) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise ProviderVerificationError(
                "local provider catalog returned an invalid Content-Length"
            ) from exc
        if declared_length < 0 or declared_length > MAX_PROVIDER_CATALOG_BYTES:
            raise ProviderVerificationError(
                "local provider catalog response exceeds the size limit"
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_raw():
        total += len(chunk)
        if total > MAX_PROVIDER_CATALOG_BYTES:
            raise ProviderVerificationError(
                "local provider catalog response exceeds the size limit"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_local_discovery_catalog(
    raw_payload: bytes,
    catalog_format: LocalDiscoveryCatalogFormat,
) -> tuple[str, ...]:
    try:
        payload = strict_json_loads(raw_payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ProviderVerificationError(
            f"local provider catalog verification failed ({type(exc).__name__})"
        ) from exc

    if catalog_format == "ollama":
        collection, identifier = "models", "name"
    elif catalog_format == "lmstudio":
        collection, identifier = "models", "key"
    elif catalog_format == "openai":
        collection, identifier = "data", "id"
    else:
        raise ProviderVerificationError("local provider has an unsupported catalog format")
    if not isinstance(payload, dict) or not isinstance(payload.get(collection), list):
        raise ProviderVerificationError("local provider returned an invalid model catalog")

    model_ids: list[str] = []
    seen: set[str] = set()
    for item in payload[collection]:
        if not isinstance(item, dict):
            continue
        if catalog_format == "lmstudio" and item.get("type") == "embedding":
            continue
        model_id = item.get(identifier)
        if not _is_valid_local_model_id(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        model_ids.append(model_id)
    if not model_ids:
        raise ProviderVerificationError("local provider returned no inference model IDs")
    return tuple(model_ids)


def _is_valid_local_model_id(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        if len(value.encode("utf-8")) > 512:
            return False
    except UnicodeEncodeError:
        return False
    return not any(
        character.isspace() or unicodedata.category(character).startswith("C")
        for character in value
    )


def redact_provider_error(message: str, *secrets: str) -> str:
    """Redact canonical patterns plus exact configured provider credentials."""

    return redact_known_secrets(message, *secrets)


@dataclass(frozen=True)
class ProviderVerification:
    connection: ProviderConnection
    models: tuple[str, ...]
    selected_model_available: bool
    catalog_authoritative: bool = True
    completion_attempted: bool = False
    completion_verified: bool = False
    completion_error: str | None = None
    native_tool_probe_attempted: bool = False
    native_tool_probe_verified: bool = False
    native_tool_probe_error: str | None = None
    native_tool_probe_failure_kind: str | None = None
    requested_reasoning_effort: str | None = None
    submitted_reasoning_effort: str | None = None

    @property
    def ready_to_use(self) -> bool:
        """Whether catalog discovery and an explicit completion probe both passed."""

        catalog_ready = (
            self.selected_model_available if self.catalog_authoritative else True
        )
        return catalog_ready and self.completion_verified

    @property
    def requested_checks_passed(self) -> bool:
        return self.ready_to_use and (
            not self.native_tool_probe_attempted or self.native_tool_probe_verified
        )


@dataclass(frozen=True)
class ProviderModelMetadata:
    """Validated catalog metadata with distinct combined, input, and output limits."""

    model_id: str
    aliases: frozenset[str] = frozenset()
    supported_parameters: frozenset[str] = frozenset()
    input_modalities: frozenset[str] = frozenset()
    native_tools: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    max_input_tokens: int | None = None


def select_provider_model_metadata(
    catalog: tuple[ProviderModelMetadata, ...],
    model_name: str,
) -> ProviderModelMetadata | None:
    """Resolve one exact model or one unambiguous provider-owned alias."""

    exact = [item for item in catalog if item.model_id == model_name]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    aliases = [item for item in catalog if model_name in item.aliases]
    return aliases[0] if len(aliases) == 1 else None


_BUILTIN_CONNECTIONS: dict[str, tuple[str, str, CatalogFormat, AuthMode]] = {
    "anthropic": (
        "https://api.anthropic.com",
        "ANTHROPIC_API_BASE",
        "anthropic",
        "anthropic",
    ),
    "openai": (
        "https://api.openai.com/v1",
        "OPENAI_API_BASE",
        "openai",
        "bearer",
    ),
    "google": (
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GOOGLE_API_BASE",
        "openai",
        "bearer",
    ),
    "openai-compatible": (
        "https://api.openai.com/v1",
        "OPENAI_API_BASE",
        "openai",
        "bearer",
    ),
    "deepseek": (
        "https://api.deepseek.com/v1",
        "DEEPSEEK_API_BASE",
        "openai",
        "bearer",
    ),
    "groq": (
        "https://api.groq.com/openai/v1",
        "GROQ_API_BASE",
        "openai",
        "bearer",
    ),
    "openrouter": (
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_BASE",
        "openai",
        "bearer",
    ),
    "huggingface": (
        "https://router.huggingface.co/v1",
        "HUGGINGFACE_API_BASE",
        "huggingface",
        "bearer",
    ),
    "vercel": (
        "https://ai-gateway.vercel.sh/v1",
        "VERCEL_AI_GATEWAY_API_BASE",
        "openai",
        "bearer",
    ),
    "mistral": (
        "https://api.mistral.ai/v1",
        "MISTRAL_API_BASE",
        "openai",
        "bearer",
    ),
    "xai": (
        "https://api.x.ai/v1",
        "XAI_API_BASE",
        "openai",
        "bearer",
    ),
    "together": (
        "https://api.together.xyz/v1",
        "TOGETHER_API_BASE",
        "together",
        "bearer",
    ),
    "fireworks": (
        "https://api.fireworks.ai/inference/v1",
        "FIREWORKS_API_BASE",
        "openai",
        "bearer",
    ),
    "cerebras": (
        "https://api.cerebras.ai/v1",
        "CEREBRAS_API_BASE",
        "openai",
        "bearer",
    ),
    "nvidia": (
        "https://integrate.api.nvidia.com/v1",
        "NVIDIA_API_BASE",
        "openai",
        "bearer",
    ),
    "lmstudio": (
        "http://localhost:1234/v1",
        "LMSTUDIO_API_BASE",
        "lmstudio",
        "none",
    ),
    "vllm": (
        "http://localhost:8000/v1",
        "VLLM_API_BASE",
        "openai",
        "none",
    ),
}

def builtin_provider_catalog_format(provider_id: str) -> CatalogFormat:
    """Return the canonical model-catalog shape for one built-in provider route."""

    normalized = provider_id.strip().casefold()
    connection = _BUILTIN_CONNECTIONS.get(normalized)
    if connection is None:
        raise ProviderConfigurationError(f"unknown built-in provider: {provider_id!r}")
    return connection[2]


_BUILTIN_KEY_ENVS = {
    descriptor.id: descriptor.key_envs
    for descriptor in BUILTIN_PROVIDERS
    if descriptor.key_envs
}
_BUILTIN_KEY_ENVS["openai-compatible"] = ("OPENAI_API_KEY",)


def _first_environment_value(
    names: tuple[str, ...], environ: Mapping[str, str] | None = None
) -> str:
    environment_values = os.environ if environ is None else environ
    for name in names:
        value = environment_values.get(name, "")
        if value:
            return value
    return ""


def provider_runtime_environment(
    config: "AshConfig",
    environ: Mapping[str, str] | None = None,
    *,
    include_fallbacks: bool = True,
) -> dict[str, str]:
    """Return only provider-specific environment needed to rebuild a route.

    Subprocess workers must not inherit the parent's general environment. This
    helper intentionally snapshots only the API-key/base-URL variables used by
    the selected model and configured fallbacks. Custom provider routes keep
    their base URL in config and may opt into one explicit ``key_env``.
    """

    source = os.environ if environ is None else environ
    models = [str(config.model)]
    if include_fallbacks:
        models.extend(str(item) for item in getattr(config, "fallback_models", ()))
    keys: set[str] = set()
    custom_providers = getattr(config, "custom_providers", {})
    provider_api_key_envs = getattr(config, "provider_api_key_envs", {})
    provider_api_key_helpers = getattr(config, "provider_api_key_helpers", {})
    for model in models:
        provider, _ = parse_model_string(model)
        configured_pool_envs = (
            provider_api_key_envs.get(provider, ())
            if isinstance(provider_api_key_envs, dict)
            else ()
        )
        if isinstance(configured_pool_envs, (list, tuple)):
            keys.update(str(item) for item in configured_pool_envs)
        else:
            configured_pool_envs = ()
        configured_helper = (
            provider_api_key_helpers.get(provider)
            if isinstance(provider_api_key_helpers, dict)
            else None
        )
        helper_envs = (
            configured_helper.get("env", ())
            if isinstance(configured_helper, dict)
            else ()
        )
        if isinstance(helper_envs, (list, tuple)):
            keys.update(str(item) for item in helper_envs)
        explicit_api_key_sources = bool(configured_pool_envs) or isinstance(
            configured_helper,
            dict,
        )
        if provider == "vertex":
            keys.update(
                {
                    "GOOGLE_APPLICATION_CREDENTIALS",
                    "GOOGLE_CLOUD_PROJECT",
                    "GOOGLE_CLOUD_LOCATION",
                    "GOOGLE_CLOUD_QUOTA_PROJECT",
                }
            )
        if provider == "bedrock":
            keys.update(
                {
                    "AWS_ACCESS_KEY_ID",
                    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
                    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
                    "AWS_SECRET_ACCESS_KEY",
                    "AWS_SESSION_TOKEN",
                    "AWS_PROFILE",
                    "AWS_DEFAULT_PROFILE",
                    "AWS_REGION",
                    "AWS_DEFAULT_REGION",
                    "AWS_SHARED_CREDENTIALS_FILE",
                    "AWS_CONFIG_FILE",
                    "AWS_WEB_IDENTITY_TOKEN_FILE",
                    "AWS_ROLE_ARN",
                    "AWS_ROLE_SESSION_NAME",
                    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
                    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                    "AWS_EC2_METADATA_DISABLED",
                }
            )
        if provider == "azure":
            keys.update({"AZURE_OPENAI_BASE_URL", "AZURE_OPENAI_ENDPOINT"})
            azure_auth_mode = str(
                getattr(config, "azure_auth_mode", "entra") or "entra"
            ).strip().casefold()
            if azure_auth_mode == "api_key":
                if not explicit_api_key_sources:
                    keys.add("AZURE_OPENAI_API_KEY")
            else:
                keys.update(
                    {
                        "AZURE_CLIENT_ID",
                        "AZURE_TENANT_ID",
                        "AZURE_CLIENT_SECRET",
                        "AZURE_CLIENT_CERTIFICATE_PATH",
                        "AZURE_CLIENT_CERTIFICATE_PASSWORD",
                        "AZURE_CLIENT_SEND_CERTIFICATE_CHAIN",
                        "AZURE_FEDERATED_TOKEN_FILE",
                        "AZURE_AUTHORITY_HOST",
                        "AZURE_TOKEN_CREDENTIALS",
                        "AZURE_POD_IDENTITY_AUTHORITY_HOST",
                        "IDENTITY_ENDPOINT",
                        "IDENTITY_HEADER",
                        "IDENTITY_SERVER_THUMBPRINT",
                        "MSI_ENDPOINT",
                        "MSI_SECRET",
                        "IMDS_ENDPOINT",
                    }
                )
        if provider == "ollama":
            keys.add("OLLAMA_API_BASE")
        builtin = _BUILTIN_CONNECTIONS.get(provider)
        if builtin is not None:
            keys.add(builtin[1])
        key_envs = _BUILTIN_KEY_ENVS.get(provider, ())
        if provider != "azure" and not explicit_api_key_sources:
            keys.update(key_envs)
        if provider == "anthropic":
            keys.add("ASH_API_KEY")
        custom = (
            custom_providers.get(provider)
            if isinstance(custom_providers, dict)
            else None
        )
        if isinstance(custom, dict):
            declared_key_env = str(custom.get("key_env") or "").strip()
            if declared_key_env and not explicit_api_key_sources:
                keys.add(declared_key_env)
    values = {key: source[key] for key in sorted(keys) if key in source}
    provider, _ = parse_model_string(config.model)
    if (
        provider == "anthropic"
        and not values.get("ANTHROPIC_API_KEY")
        and values.get("ASH_API_KEY")
    ):
        values["ANTHROPIC_API_KEY"] = values.pop("ASH_API_KEY")
    return values


def normalize_provider_base_url(value: object, *, provider: str) -> str:
    base_url = str(value or "").strip().rstrip("/")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError as exc:
        raise ProviderConfigurationError(
            f"provider {provider!r} needs an absolute http:// or https:// base URL"
        ) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProviderConfigurationError(
            f"provider {provider!r} needs an absolute http:// or https:// base URL"
        )
    if port is not None and not 0 < port <= 65535:
        raise ProviderConfigurationError(
            f"provider {provider!r} needs an absolute http:// or https:// base URL"
        )
    if parsed.username or parsed.password:
        raise ProviderConfigurationError(
            f"provider {provider!r} base URL must not contain credentials"
        )
    if parsed.query or parsed.fragment:
        raise ProviderConfigurationError(
            f"provider {provider!r} base URL must not contain a query or fragment"
        )
    return base_url


def require_secure_provider_transport(base_url: str, *, provider: str) -> None:
    """Refuse credential-bearing provider traffic over remote plaintext HTTP."""

    parsed = urlsplit(base_url)
    if parsed.scheme != "http" or not parsed.hostname:
        return
    hostname = parsed.hostname.casefold().rstrip(".")
    if hostname == "localhost":
        return
    try:
        if ipaddress.ip_address(hostname).is_loopback:
            return
    except ValueError:
        pass
    raise ProviderConfigurationError(
        f"provider {provider!r} credentialed endpoint must use HTTPS "
        "except for loopback HTTP"
    )


def provider_catalog_endpoint(base_url: str, catalog_format: CatalogFormat) -> str:
    """Return the model-catalog URL for a normalized provider base URL."""

    if catalog_format == "ollama":
        return f"{base_url}/api/tags"
    if catalog_format == "lmstudio":
        root = base_url.removesuffix("/v1")
        return f"{root}/api/v1/models"
    if catalog_format == "anthropic":
        return (
            f"{base_url}/models"
            if base_url.endswith("/v1")
            else f"{base_url}/v1/models"
        )
    return f"{base_url}/models"


def _require_key(provider: str, key_env: str, key: str) -> str:
    if key:
        return key
    raise ProviderConfigurationError(
        f"provider {provider!r} requires {key_env}; run 'ash setup'"
    )


def resolve_provider_connection(
    config: "AshConfig",
    *,
    api_key_override: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ProviderConnection:
    """Resolve the provider route used for construction and connectivity checks.

    Custom endpoints declare authentication explicitly.  Older entries that
    have a key environment variable retain bearer authentication; entries
    without one are treated as intentionally anonymous.
    """

    environment_values = os.environ if environ is None else environ
    provider, model_name = parse_model_string(config.model)
    if provider == "vertex":
        from ash.providers.vertex import vertex_openai_base_url

        project = (
            str(getattr(config, "vertex_project", "") or "").strip()
            or environment_values.get("GOOGLE_CLOUD_PROJECT", "").strip()
        )
        location = (
            str(getattr(config, "vertex_location", "") or "").strip()
            or environment_values.get("GOOGLE_CLOUD_LOCATION", "").strip()
        )
        try:
            base_url = vertex_openai_base_url(project, location)
        except ValueError as exc:
            raise ProviderConfigurationError(str(exc)) from exc
        return ProviderConnection(
            provider="vertex",
            model_name=model_name,
            base_url=base_url,
            catalog_endpoint="",
            catalog_format="openai",
            auth_mode="adc",
            uses_default_base_url=True,
        )
    if provider == "bedrock":
        from ash.providers.bedrock import (
            BedrockBackendUnavailable,
            bedrock_runtime_base_url,
        )

        region = (
            str(getattr(config, "bedrock_region", "") or "").strip()
            or environment_values.get("AWS_REGION", "").strip()
            or environment_values.get("AWS_DEFAULT_REGION", "").strip()
        )
        profile = (
            str(getattr(config, "bedrock_profile", "") or "").strip()
            or environment_values.get("AWS_PROFILE", "").strip()
        )
        try:
            base_url = bedrock_runtime_base_url(
                region=region,
                profile=profile,
            )
        except (ValueError, BedrockBackendUnavailable) as exc:
            raise ProviderConfigurationError(str(exc)) from exc
        return ProviderConnection(
            provider="bedrock",
            model_name=model_name,
            base_url=base_url,
            catalog_endpoint="",
            catalog_format="openai",
            auth_mode="aws_sigv4",
            uses_default_base_url=True,
        )
    if provider == "azure":
        from ash.providers.azure import normalize_azure_openai_base_url

        azure_url = (
            str(getattr(config, "azure_base_url", "") or "").strip()
            or environment_values.get("AZURE_OPENAI_BASE_URL", "").strip()
            or environment_values.get("AZURE_OPENAI_ENDPOINT", "").strip()
        )
        try:
            base_url = normalize_azure_openai_base_url(azure_url)
        except ValueError as exc:
            raise ProviderConfigurationError(str(exc)) from exc
        auth_mode = str(
            getattr(config, "azure_auth_mode", "entra") or "entra"
        ).strip().casefold()
        if auth_mode == "api_key":
            api_key = _require_key(
                "azure",
                "AZURE_OPENAI_API_KEY",
                api_key_override
                if api_key_override is not None
                else environment_values.get("AZURE_OPENAI_API_KEY", ""),
            )
            resolved_auth_mode: AuthMode = "bearer"
        elif auth_mode == "entra":
            api_key = ""
            resolved_auth_mode = "azure_entra"
        else:
            raise ProviderConfigurationError(
                "Azure auth mode must be entra or api_key"
            )
        return ProviderConnection(
            provider="azure",
            model_name=model_name,
            base_url=base_url,
            catalog_endpoint="",
            catalog_format="openai",
            auth_mode=resolved_auth_mode,
            api_key=api_key,
            uses_default_base_url=True,
        )
    if provider == "ollama":
        default = "http://localhost:11434"
        supplied = environment_values.get("OLLAMA_API_BASE")
        base_url = normalize_provider_base_url(supplied or default, provider=provider)
        return ProviderConnection(
            provider=provider,
            model_name=model_name,
            base_url=base_url,
            catalog_endpoint=provider_catalog_endpoint(base_url, "ollama"),
            catalog_format="ollama",
            auth_mode="none",
            uses_default_base_url=not bool(supplied),
        )

    builtin = _BUILTIN_CONNECTIONS.get(provider)
    if builtin is not None:
        default, base_env, catalog_format, auth_mode = builtin
        supplied = environment_values.get(base_env)
        base_url = normalize_provider_base_url(supplied or default, provider=provider)
        key_envs = _BUILTIN_KEY_ENVS.get(provider, ())
        if auth_mode == "none":
            api_key = ""
        else:
            assert key_envs
            api_key = _require_key(
                provider,
                " or ".join(key_envs),
                api_key_override
                if api_key_override is not None
                else _first_environment_value(key_envs, environment_values),
            )
            require_secure_provider_transport(base_url, provider=provider)
        return ProviderConnection(
            provider=provider,
            model_name=model_name,
            base_url=base_url,
            catalog_endpoint=provider_catalog_endpoint(base_url, catalog_format),
            catalog_format=catalog_format,
            auth_mode=auth_mode,
            api_key=api_key,
            uses_default_base_url=not bool(supplied),
        )

    custom_providers = getattr(config, "custom_providers", {})
    custom = (
        custom_providers.get(provider) if isinstance(custom_providers, dict) else None
    )
    if not isinstance(custom, dict):
        raise ProviderConfigurationError(f"unknown provider {provider!r}")
    base_url = normalize_provider_base_url(custom.get("base_url"), provider=provider)
    key_env = str(custom.get("key_env") or "").strip()
    inline_key = str(custom.get("api_key") or "")
    declared_auth = str(custom.get("auth_mode") or "").strip().casefold()
    if not declared_auth:
        declared_auth = "bearer" if key_env or inline_key else "none"
    if declared_auth not in {"bearer", "none"}:
        raise ProviderConfigurationError(
            f"custom provider {provider!r} auth_mode must be 'bearer' or 'none'"
        )
    if declared_auth == "bearer":
        custom_auth_mode: AuthMode = "bearer"
        source = key_env or "configured API key"
        api_key = _require_key(
            provider,
            source,
            api_key_override
            if api_key_override is not None
            else environment_values.get(key_env, "") or inline_key,
        )
        require_secure_provider_transport(base_url, provider=provider)
    else:
        custom_auth_mode = "none"
        api_key = ""
    return ProviderConnection(
        provider=provider,
        model_name=model_name,
        base_url=base_url,
        catalog_endpoint=provider_catalog_endpoint(base_url, "openai"),
        catalog_format="openai",
        auth_mode=custom_auth_mode,
        api_key=api_key,
    )


def _redact_catalog_error(message: str, headers: Mapping[str, str]) -> str:
    redacted = message
    for name, value in headers.items():
        if not value:
            continue
        normalized = name.casefold()
        if normalized == "authorization":
            redacted = redacted.replace(value, "[REDACTED]")
            if value.casefold().startswith("bearer "):
                token = value.split(None, 1)[1]
                redacted = redacted.replace(token, "[REDACTED]")
        elif normalized in {"x-api-key", "x-goog-api-key"}:
            redacted = redacted.replace(value, "[REDACTED]")
    return redacted


def probe_model_catalog(
    endpoint: str,
    *,
    headers: Mapping[str, str],
    catalog_format: CatalogFormat,
    timeout: float = 10.0,
) -> tuple[str, ...]:
    """Fetch and validate provider model identifiers without exposing secrets."""

    return tuple(
        item.model_id
        for item in probe_model_catalog_metadata(
            endpoint,
            headers=headers,
            catalog_format=catalog_format,
            timeout=timeout,
        )
    )


def probe_model_catalog_metadata(
    endpoint: str,
    *,
    headers: Mapping[str, str],
    catalog_format: CatalogFormat,
    timeout: float = 10.0,
) -> tuple[ProviderModelMetadata, ...]:
    """Fetch bounded model metadata while treating unknown fields conservatively."""

    credentialed = any(
        name.casefold() in {"authorization", "x-api-key", "x-goog-api-key"}
        and bool(value)
        for name, value in headers.items()
    )
    if credentialed:
        try:
            require_secure_provider_transport(endpoint, provider="catalog")
        except ProviderConfigurationError as exc:
            raise ProviderVerificationError(str(exc)) from exc

    try:
        with httpx.Client(timeout=timeout) as client:
            with client.stream("GET", endpoint, headers=dict(headers)) as response:
                status_code = getattr(response, "status_code", None)
                if isinstance(status_code, int) and status_code >= 400:
                    detail = _read_error_detail(response, headers)
                    suffix = f": {detail}" if detail else ""
                    raise ProviderVerificationError(
                        f"provider catalog returned HTTP {status_code}{suffix}"
                    )
                response.raise_for_status()
                raw_payload = _read_bounded_catalog(response)
    except Exception as exc:  # noqa: BLE001 - normalize external request failures
        if isinstance(exc, ProviderVerificationError):
            raise
        raise ProviderVerificationError(
            f"provider catalog request failed ({type(exc).__name__})"
        ) from exc

    try:
        payload = strict_json_loads(raw_payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ProviderVerificationError(
            f"provider catalog verification failed ({type(exc).__name__})"
        ) from exc

    identifier: str
    items: list[object]
    if catalog_format == "together":
        if not isinstance(payload, list):
            raise ProviderVerificationError("provider returned an invalid model catalog")
        items = payload
        identifier = "id"
    elif catalog_format == "fireworks":
        if not isinstance(payload, dict):
            raise ProviderVerificationError("provider returned an invalid model catalog")
        items = [payload]
        identifier = "name"
    elif catalog_format == "google":
        if not isinstance(payload, dict):
            raise ProviderVerificationError("provider returned an invalid model catalog")
        items = [payload]
        identifier = "baseModelId"
    else:
        if catalog_format == "ollama":
            collection, identifier = "models", "name"
        elif catalog_format == "lmstudio":
            collection, identifier = "models", "key"
        elif catalog_format == "xai":
            collection, identifier = "models", "id"
        else:
            collection, identifier = "data", "id"
        if not isinstance(payload, dict) or not isinstance(payload.get(collection), list):
            raise ProviderVerificationError("provider returned an invalid model catalog")
        items = payload[collection]

    models: list[ProviderModelMetadata] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        if catalog_format == "lmstudio" and item.get("type") == "embedding":
            continue
        model_id = item.get(identifier)
        if catalog_format == "google" and (
            not isinstance(model_id, str) or not model_id
        ):
            resource_name = item.get("name")
            if isinstance(resource_name, str) and resource_name.startswith("models/"):
                model_id = resource_name.removeprefix("models/")
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)
        raw_aliases = item.get("aliases")
        aliases = frozenset(
            value
            for value in raw_aliases
            if isinstance(value, str) and value and value != model_id
        ) if isinstance(raw_aliases, list) else frozenset()
        if catalog_format == "google":
            resource_name = item.get("name")
            if isinstance(resource_name, str) and resource_name.startswith("models/"):
                resource_id = resource_name.removeprefix("models/")
                if resource_id and resource_id != model_id:
                    aliases = frozenset({*aliases, resource_id})
        huggingface_live_providers: list[dict[str, object]] = []
        if catalog_format == "huggingface":
            raw_providers = item.get("providers")
            if isinstance(raw_providers, list):
                huggingface_live_providers = [
                    provider
                    for provider in raw_providers
                    if isinstance(provider, dict) and provider.get("status") == "live"
                ]
            provider_aliases = {
                f"{model_id}:{provider_id}"
                for provider in huggingface_live_providers
                if isinstance((provider_id := provider.get("provider")), str)
                and provider_id
            }
            aliases = frozenset(
                {
                    *aliases,
                    *provider_aliases,
                    f"{model_id}:fastest",
                    f"{model_id}:cheapest",
                    f"{model_id}:preferred",
                }
            )
        supported = item.get("supported_parameters")
        if isinstance(supported, list):
            parameters = frozenset(
                value for value in supported if isinstance(value, str) and value
            )
        elif isinstance(supported, dict):
            parameters = frozenset(
                str(name)
                for name, enabled in supported.items()
                if isinstance(name, str) and name and enabled is True
            )
        else:
            parameters = frozenset()
        architecture = item.get("architecture")
        raw_modalities = item.get("input_modalities")
        if not isinstance(raw_modalities, list):
            raw_modalities = (
                architecture.get("input_modalities")
                if isinstance(architecture, dict)
                else None
            )
        modalities = frozenset(
            value for value in raw_modalities if isinstance(value, str) and value
        ) if isinstance(raw_modalities, list) else frozenset()
        capabilities = item.get("capabilities")
        capability_data = capabilities if isinstance(capabilities, dict) else {}
        native_tools = _catalog_boolean(capability_data, "function_calling")
        if native_tools is None:
            native_tools = _catalog_boolean(capability_data, "trained_for_tool_use")
        if native_tools is None:
            native_tools = _catalog_boolean(capability_data, "tools")
        vision = _catalog_boolean(capability_data, "vision")
        reasoning = _catalog_boolean(capability_data, "reasoning")
        if catalog_format == "fireworks":
            native_tools = _catalog_boolean(item, "supportsTools")
            vision = _catalog_boolean(item, "supportsImageInput")
        elif catalog_format == "google":
            methods = item.get("supportedGenerationMethods")
            if isinstance(methods, list):
                parameters = frozenset(
                    value for value in methods if isinstance(value, str) and value
                )
            if "generateContent" in parameters:
                reasoning = _catalog_boolean(item, "thinking")
        elif catalog_format == "huggingface" and huggingface_live_providers:
            tool_support = [
                provider.get("supports_tools")
                for provider in huggingface_live_providers
            ]
            if all(isinstance(value, bool) for value in tool_support):
                native_tools = all(bool(value) for value in tool_support)
        if reasoning is None and catalog_format == "lmstudio":
            reasoning_config = capability_data.get("reasoning")
            if isinstance(reasoning_config, dict):
                allowed = reasoning_config.get("allowed_options")
                if isinstance(allowed, list):
                    reasoning = any(
                        option in {"on", "low", "medium", "high", "xhigh"}
                        for option in allowed
                        if isinstance(option, str)
                    )
        top_provider = item.get("top_provider")
        top_provider_data = top_provider if isinstance(top_provider, dict) else {}
        limits = item.get("limits")
        limit_data = limits if isinstance(limits, dict) else {}
        loaded_contexts: list[int] = []
        if catalog_format == "lmstudio" and isinstance(item.get("loaded_instances"), list):
            for instance in item["loaded_instances"]:
                if not isinstance(instance, dict):
                    continue
                instance_config = instance.get("config")
                if not isinstance(instance_config, dict):
                    continue
                loaded_context = _positive_catalog_integer(
                    instance_config.get("context_length")
                )
                if loaded_context is not None:
                    loaded_contexts.append(loaded_context)
        context_window = (
            min(loaded_contexts)
            if loaded_contexts
            else _positive_catalog_integer(top_provider_data.get("context_length"))
            or _positive_catalog_integer(limit_data.get("max_context_length"))
            or _positive_catalog_integer(item.get("max_context_length"))
            or _positive_catalog_integer(item.get("max_model_len"))
            or _positive_catalog_integer(item.get("context_length"))
            or _positive_catalog_integer(item.get("contextLength"))
        )
        max_input = None
        if catalog_format == "google":
            context_window = None
            max_input = _positive_catalog_integer(item.get("inputTokenLimit"))
        if catalog_format == "huggingface" and huggingface_live_providers:
            provider_contexts = [
                value
                for provider in huggingface_live_providers
                if (
                    value := _positive_catalog_integer(
                        provider.get("context_length")
                    )
                )
                is not None
            ]
            if provider_contexts:
                context_window = min(provider_contexts)
        max_output = (
            _positive_catalog_integer(top_provider_data.get("max_completion_tokens"))
            or _positive_catalog_integer(limit_data.get("max_completion_tokens"))
            or _positive_catalog_integer(item.get("max_completion_tokens"))
            or _positive_catalog_integer(item.get("max_output_tokens"))
        )
        if catalog_format == "google":
            max_output = _positive_catalog_integer(item.get("outputTokenLimit"))
        models.append(
            ProviderModelMetadata(
                model_id=model_id,
                aliases=aliases,
                supported_parameters=parameters,
                input_modalities=modalities,
                native_tools=native_tools,
                vision=vision,
                reasoning=reasoning,
                context_window=context_window,
                max_output_tokens=max_output,
                max_input_tokens=max_input,
            )
        )
    if not models:
        raise ProviderVerificationError("provider returned no model IDs")
    return tuple(models)


def _catalog_boolean(values: Mapping[str, object], key: str) -> bool | None:
    value = values.get(key)
    return value if isinstance(value, bool) else None


def _positive_catalog_integer(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _read_bounded_catalog(response: httpx.Response) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise ProviderVerificationError(
                "provider catalog returned an invalid Content-Length"
            ) from exc
        if declared_length < 0:
            raise ProviderVerificationError(
                "provider catalog returned an invalid Content-Length"
            )
        if declared_length > MAX_PROVIDER_CATALOG_BYTES:
            raise ProviderVerificationError(
                "provider catalog response is larger than 2 MB"
            )
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > MAX_PROVIDER_CATALOG_BYTES:
            raise ProviderVerificationError("provider catalog response is larger than 2 MB")
        chunks.append(chunk)
    return b"".join(chunks)


def _read_error_detail(
    response: httpx.Response,
    headers: Mapping[str, str],
) -> str:
    try:
        content_length = response.headers.get("content-length")
        if content_length is not None:
            declared_length = int(content_length)
            if declared_length < 0 or declared_length > MAX_PROVIDER_ERROR_BYTES:
                return ""
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > MAX_PROVIDER_ERROR_BYTES:
                return ""
            chunks.append(chunk)
        raw_detail = b"".join(chunks).decode("utf-8", errors="replace").strip()
        return _redact_catalog_error(
            _human_provider_error_detail(raw_detail),
            headers,
        )
    except (OSError, TypeError, ValueError, httpx.HTTPError):
        return ""


def _human_provider_error_detail(raw_detail: str) -> str:
    """Prefer a provider's human error message over its JSON envelope."""

    if not raw_detail:
        return ""
    try:
        payload = strict_json_loads(raw_detail)
    except (TypeError, ValueError, json.JSONDecodeError):
        return raw_detail
    if not isinstance(payload, dict):
        return raw_detail

    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    elif isinstance(error, str) and error.strip():
        return error.strip()

    for key in ("message", "detail"):
        message = payload.get(key)
        if isinstance(message, str) and message.strip():
            return message.strip()
    return raw_detail


def verify_provider_connection(
    config: "AshConfig",
    *,
    timeout: float = 10.0,
) -> ProviderVerification:
    """Resolve and verify the configured provider route and model catalog."""

    connection = resolve_provider_connection(config)
    if not connection.catalog_endpoint:
        raise ProviderVerificationError(
            f"{connection.provider} does not expose a supported live model catalog"
        )
    metadata = probe_model_catalog_metadata(
        connection.catalog_endpoint,
        headers=connection.headers,
        catalog_format=connection.catalog_format,
        timeout=timeout,
    )
    models = tuple(item.model_id for item in metadata)
    selected = select_provider_model_metadata(metadata, connection.model_name)
    if selected is None and connection.provider == "ollama":
        final_segment = connection.model_name.rsplit("/", 1)[-1]
        if ":" not in final_segment:
            selected = select_provider_model_metadata(
                metadata,
                f"{connection.model_name}:latest",
            )
    return ProviderVerification(
        connection=connection,
        models=models,
        selected_model_available=selected is not None,
    )
