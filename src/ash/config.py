"""Configuration loading for Ash."""

from __future__ import annotations

import io
import math
import os
import threading
import tomllib
from collections.abc import Mapping
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from ash.provider_catalog import BUILTIN_PROVIDER_IDS
from ash.profiles import (
    DEFAULT_PROFILE,
    active_profile_name,
    profile_directory,
    profile_exists,
    validate_profile_name,
)
from ash.safe_io import read_bounded_bytes


CURRENT_CONFIG_SCHEMA_VERSION = 2
MAX_CONFIG_FILE_BYTES = 1024 * 1024
MAX_DOTENV_FILE_BYTES = 1024 * 1024
MAX_PLUGIN_MARKETPLACES = 32
MAX_PLUGIN_MARKETPLACE_SOURCE_CHARS = 4096
MAX_FALLBACK_MODELS = 16
MAX_PROVIDER_CREDENTIAL_PROVIDERS = 32
MAX_PROVIDER_CREDENTIAL_ENVS = 8
MAX_PROVIDER_CREDENTIAL_HELPER_ARGS = 32
MAX_PROVIDER_CREDENTIAL_HELPER_ENV = 16
MAX_PROVIDER_CREDENTIAL_HELPER_ARG_CHARS = 4096

_INITIAL_USER_CONFIG_PATH = Path.home() / ".ash" / "ash.toml"
_INITIAL_DOTENV_PATH = Path.home() / ".ash" / ".env"
_DOTENV_RUNTIME_LOCK = threading.RLock()
_DOTENV_RUNTIME_VALUES: dict[str, str] = {}
_VALIDATION_ONLY_CONTEXT = object()


def validate_plugin_marketplace_source(source: Any, *, publisher: str) -> str:
    """Validate one marketplace source string without fetching it."""

    if not isinstance(source, str):
        raise ValueError(f"plugin marketplace source for {publisher!r} must be a string")
    normalized = source.strip()
    if (
        not normalized
        or len(normalized) > MAX_PLUGIN_MARKETPLACE_SOURCE_CHARS
        or any(
            ord(character) < 32 or ord(character) == 127 for character in normalized
        )
    ):
        raise ValueError(f"plugin marketplace source for {publisher!r} is invalid")
    if "://" in normalized:
        from ash.plugins.catalog import PluginCatalogError, validate_catalog_https_url

        try:
            normalized = validate_catalog_https_url(normalized)
        except PluginCatalogError as exc:
            raise ValueError(
                "plugin marketplace URLs must be credential-free HTTPS URLs "
                "without query strings or fragments"
            ) from exc
    return normalized


def validate_plugin_marketplaces(value: Any) -> dict[str, str]:
    """Validate the user-owned signed marketplace registry without network I/O."""

    from ash.plugins.catalog import validate_catalog_publisher

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("plugin_marketplaces must be a publisher-to-source table")
    if len(value) > MAX_PLUGIN_MARKETPLACES:
        raise ValueError(
            f"plugin_marketplaces supports at most {MAX_PLUGIN_MARKETPLACES} entries"
        )
    normalized: dict[str, str] = {}
    for raw_publisher, raw_source in value.items():
        if not isinstance(raw_publisher, str):
            raise ValueError("plugin marketplace publisher must be a string")
        publisher = validate_catalog_publisher(raw_publisher)
        normalized[publisher] = validate_plugin_marketplace_source(
            raw_source,
            publisher=publisher,
        )
    return normalized


def validate_plugin_marketplace_key_ids(value: Any) -> dict[str, str]:
    """Validate user-owned marketplace publisher-to-signing-key bindings."""

    from ash.plugins.catalog import validate_catalog_key_id, validate_catalog_publisher

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("plugin_marketplace_key_ids must be a publisher-to-key table")
    if len(value) > MAX_PLUGIN_MARKETPLACES:
        raise ValueError(
            f"plugin_marketplace_key_ids supports at most {MAX_PLUGIN_MARKETPLACES} entries"
        )
    normalized: dict[str, str] = {}
    for raw_publisher, raw_key_id in value.items():
        if not isinstance(raw_publisher, str):
            raise ValueError("plugin marketplace publisher must be a string")
        publisher = validate_catalog_publisher(raw_publisher)
        normalized[publisher] = validate_catalog_key_id(raw_key_id)
    return normalized


def validate_plugin_marketplace_key_fingerprints(value: Any) -> dict[str, str]:
    """Validate publisher-to-public-key fingerprint bindings for marketplaces."""

    from ash.plugins.catalog import (
        validate_catalog_key_fingerprint,
        validate_catalog_publisher,
    )

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(
            "plugin_marketplace_key_fingerprints must be a publisher-to-fingerprint table"
        )
    if len(value) > MAX_PLUGIN_MARKETPLACES:
        raise ValueError(
            "plugin_marketplace_key_fingerprints supports at most "
            f"{MAX_PLUGIN_MARKETPLACES} entries"
        )
    normalized: dict[str, str] = {}
    for raw_publisher, raw_fingerprint in value.items():
        if not isinstance(raw_publisher, str):
            raise ValueError("plugin marketplace publisher must be a string")
        publisher = validate_catalog_publisher(raw_publisher)
        normalized[publisher] = validate_catalog_key_fingerprint(raw_fingerprint)
    return normalized


def _publish_dotenv_runtime_values(
    values: dict[str, str], setting_env_keys: set[str]
) -> None:
    """Refresh only non-setting environment values previously injected by Ash."""

    runtime_values = {
        key: value for key, value in values.items() if key not in setting_env_keys
    }
    with _DOTENV_RUNTIME_LOCK:
        for key, previous in list(_DOTENV_RUNTIME_VALUES.items()):
            current = os.environ.get(key)
            if current != previous:
                _DOTENV_RUNTIME_VALUES.pop(key, None)
                continue
            replacement = runtime_values.get(key)
            if replacement is None:
                os.environ.pop(key, None)
                _DOTENV_RUNTIME_VALUES.pop(key, None)
            else:
                os.environ[key] = replacement
                _DOTENV_RUNTIME_VALUES[key] = replacement
        for key, value in runtime_values.items():
            if key in _DOTENV_RUNTIME_VALUES or key in os.environ:
                continue
            os.environ[key] = value
            _DOTENV_RUNTIME_VALUES[key] = value


PROJECT_CONFIG_DIRECTORY = ".ash"
PROJECT_CONFIG_FILENAME = "config.toml"
PROJECT_MODEL_PROVIDERS = BUILTIN_PROVIDER_IDS

# Project configuration is repository-controlled input. Keep host security,
# credentials, persistence paths, and network destinations user-owned.
PROJECT_CONFIG_FIELDS = frozenset(
    {
        "config_schema_version",
        "model",
        "temperature",
        "max_context_tokens",
        "max_completion_tokens",
        "max_tool_result_tokens",
        "max_attachment_tokens",
        "steering_queue_limit",
        "tool_search_threshold",
        "prompt_cache_enabled",
        "prompt_cache_retention",
        "provider_max_attempts",
        "provider_request_timeout_seconds",
        "provider_retry_base_delay",
        "provider_retry_max_delay",
        "provider_circuit_failure_threshold",
        "provider_circuit_cooldown_seconds",
        "model_pricing_usd_per_million",
        "context_compaction_threshold",
        "context_recent_messages",
        "context_budget_weights",
        "approval_diff_mode",
        "no_color",
        "reduced_motion",
        "screen_reader_mode",
        "theme",
        "show_token_meter",
        "input_mode",
        "notification_method",
        "notification_events",
        "notification_include_preview",
        "keybindings",
        "enable_sprint_planning",
        "repo_map_exclude_patterns",
        "repo_map_enabled",
        "repo_map_max_files",
        "memory_backend",
        "memory_auto_index",
        "memory_auto_index_max_files",
        "memory_auto_index_max_bytes_per_file",
    }
)


def discover_workspace_root(start: str | Path | None = None) -> Path:
    """Return the nearest Git workspace root, falling back to the start path."""

    candidate = Path(start or Path.cwd()).expanduser().resolve()
    if candidate.is_file():
        candidate = candidate.parent
    for directory in (candidate, *candidate.parents):
        if _is_git_marker(directory / ".git"):
            return directory
    return candidate


def _is_git_marker(path: Path) -> bool:
    if path.is_dir():
        return (path / "HEAD").is_file()
    if not path.is_file():
        return False
    try:
        marker = read_bounded_bytes(path, 1024, label="Git marker")
        return (
            marker.decode("utf-8", errors="replace").lstrip().startswith("gitdir:")
        )
    except (OSError, ValueError):
        return False


def _configured_settings_path(key: str, initial: Path, current_default: Path) -> Path:
    configured = Path(
        str(AshConfig.model_config.get(key) or current_default)
    ).expanduser()
    return current_default if configured == initial else configured


def project_config_paths(workspace_root: Path, cwd: Path | None = None) -> list[Path]:
    """Return project config layers from workspace root to current directory."""

    root = workspace_root.expanduser().resolve()
    current = (cwd or Path.cwd()).expanduser().resolve()
    try:
        relative = current.relative_to(root)
    except ValueError:
        directories = [root]
    else:
        directories = [root]
        cursor = root
        for part in relative.parts:
            cursor = cursor / part
            directories.append(cursor)
    return [
        directory / PROJECT_CONFIG_DIRECTORY / PROJECT_CONFIG_FILENAME
        for directory in directories
    ]


def _known_settings_values(
    settings_cls: type[AshConfig], values: dict[str, Any]
) -> dict[str, Any]:
    return {
        key: value for key, value in values.items() if key in settings_cls.model_fields
    }


def _reject_unsafe_coworker_environment(expected_db_directory: Path) -> None:
    """Inspect ambient safety/path overrides without inheriting other settings."""

    def ambient_value(name: str) -> str | None:
        matches = [
            os.environ[key]
            for key in os.environ
            if key.casefold() == name.casefold()
        ]
        if len(set(matches)) > 1:
            raise ValueError(f"coworker environment has conflicting {name} values")
        return matches[0] if matches else None

    safety_tier = ambient_value("ASH_SAFETY_TIER") or ""
    if safety_tier.strip().casefold() == "auto_approve":
        raise ValueError("coworker profiles cannot inherit auto_approve")

    unsafe_override = ambient_value("ASH_ALLOW_UNSAFE_AUTO_APPROVE")
    if unsafe_override is not None:
        normalized_override = unsafe_override.strip().casefold()
        if normalized_override in {"1", "true", "t", "yes", "y", "on"}:
            raise ValueError(
                "coworker profiles cannot inherit the unsafe auto_approve override"
            )
        if normalized_override not in {
            "0",
            "false",
            "f",
            "no",
            "n",
            "off",
        }:
            raise ValueError(
                "coworker unsafe auto_approve environment value is invalid"
            )

    database_override = ambient_value("ASH_DB_DIRECTORY")
    if database_override is not None:
        try:
            configured_db_directory = Path(
                os.path.abspath(Path(database_override).expanduser())
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("coworker environment db_directory is invalid") from exc
        if configured_db_directory != expected_db_directory:
            raise ValueError(
                "coworker environment db_directory must match its isolated "
                "profile database directory"
            )


def _case_insensitive_value(values: Any, key: str) -> Any:
    wanted = key.casefold()
    for candidate, value in values.items():
        if str(candidate).casefold() == wanted:
            return value
    return None


def _apply_legacy_model_values(
    destination: dict[str, Any], raw_values: Any
) -> dict[str, str]:
    """Normalize legacy model variables within one precedence layer."""

    details: dict[str, str] = {}
    model = _case_insensitive_value(raw_values, "ASH_MODEL")
    if model is None:
        model = destination.get("model")
    legacy_model = _case_insensitive_value(raw_values, "ASH_MODEL_NAME")
    provider = _case_insensitive_value(raw_values, "ASH_PROVIDER") or "anthropic"
    if model is not None:
        normalized = str(model)
        if "/" not in normalized and provider:
            normalized = f"{provider}/{normalized}"
        destination["model"] = normalized
        details["model"] = "ASH_MODEL"
    elif legacy_model is not None:
        destination["model"] = f"{provider}/{legacy_model}"
        details["model"] = "ASH_MODEL_NAME"
    return details


def _read_toml(path: Path, *, trusted_root: Path | None = None) -> dict[str, Any]:
    try:
        value = tomllib.loads(
            read_bounded_bytes(
                path,
                MAX_CONFIG_FILE_BYTES,
                label="project TOML config",
                trusted_root=trusted_root,
            ).decode("utf-8")
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot load project config {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"project config {path} must contain a TOML table")
    return value


class _BoundedTomlConfigSettingsSource(TomlConfigSettingsSource):
    """Pydantic TOML source that cannot read an unbounded local file."""

    def _read_file(self, file_path: Path | Traversable) -> dict[str, Any]:
        if not isinstance(file_path, Path):
            return super()._read_file(file_path)
        raw = read_bounded_bytes(
            file_path,
            MAX_CONFIG_FILE_BYTES,
            label="user TOML config",
        )
        value = tomllib.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else {}


class _BoundedDotEnvSettingsSource(DotEnvSettingsSource):
    """Pydantic dotenv source that parses a bounded in-memory snapshot."""

    _raw_file_values: Mapping[str, str | None] = {}

    def _read_env_file(
        self,
        file_path: Path,
    ) -> Mapping[str, str | None]:
        raw = read_bounded_bytes(
            file_path,
            MAX_DOTENV_FILE_BYTES,
            label="dotenv file",
        )
        encoding = self.env_file_encoding or "utf-8"
        file_vars = dotenv_values(stream=io.StringIO(raw.decode(encoding)))
        raw_file_vars = dotenv_values(
            stream=io.StringIO(raw.decode(encoding)),
            interpolate=False,
        )
        values = {
            key if self.case_sensitive else key.lower(): value
            for key, value in file_vars.items()
            if not (self.env_ignore_empty and value == "")
        }
        self._raw_file_values = {
            key if self.case_sensitive else key.lower(): value
            for key, value in raw_file_vars.items()
            if not (self.env_ignore_empty and value == "")
        }
        return values


def _filter_project_config(
    settings_cls: type[AshConfig],
    path: Path,
    values: dict[str, Any],
    diagnostics: list[str],
) -> dict[str, Any]:
    filtered: dict[str, Any] = {}
    for field, value in values.items():
        if field not in settings_cls.model_fields:
            diagnostics.append(
                f"ignored unknown project config key {field!r} in {path}"
            )
            continue
        if field not in PROJECT_CONFIG_FIELDS:
            diagnostics.append(
                f"ignored user-owned project config key {field!r} in {path}"
            )
            continue
        if field == "model":
            provider, separator, _ = str(value).partition("/")
            if not separator or provider not in PROJECT_MODEL_PROVIDERS:
                diagnostics.append(
                    f"ignored project model with non-built-in provider in {path}"
                )
                continue
        filtered[field] = value
    return filtered


def _merge_config_layer(
    merged: dict[str, Any],
    sources: dict[str, tuple[str, str]],
    values: dict[str, Any],
    *,
    source: str,
    detail: str,
    detail_by_field: dict[str, str] | None = None,
) -> None:
    for field, value in values.items():
        merged[field] = value
        selected_detail = (detail_by_field or {}).get(field, detail)
        sources[field] = (source, selected_detail)


class AshConfig(BaseSettings):
    """Validated runtime settings and their resolved source metadata."""

    model_config = SettingsConfigDict(
        env_prefix="ASH_",
        toml_file=str(_INITIAL_USER_CONFIG_PATH),
        env_file=str(_INITIAL_DOTENV_PATH),
        extra="ignore",
        protected_namespaces=(
            "model_validate",
            "model_dump",
            "settings_customise_sources",
        ),
    )

    _config_sources: dict[str, tuple[str, str]] = PrivateAttr(default_factory=dict)
    _config_diagnostics: list[str] = PrivateAttr(default_factory=list)
    _active_profile_name: str = PrivateAttr(default=DEFAULT_PROFILE)
    _coworker_runtime_blocked: bool = PrivateAttr(default=False)
    _coworker_provider_environment: dict[str, str] = PrivateAttr(
        default_factory=dict
    )

    model: str = Field(
        "anthropic/claude-sonnet-5-5",
        description="Model in provider/model string format (e.g. anthropic/claude-sonnet-5-5, ollama/qwen3-coder)",
    )
    config_schema_version: int = Field(
        CURRENT_CONFIG_SCHEMA_VERSION,
        ge=1,
        description=(
            "Ash config schema version. Supported older versions are migrated in "
            "memory; newer versions are refused."
        ),
    )
    temperature: float = Field(0.0, description="Model generation temperature.")

    max_context_tokens: int = Field(
        128000,
        gt=0,
        description=(
            "Maximum combined input and response tokens for one provider request; "
            "max_completion_tokens is reserved from this limit."
        ),
    )
    max_completion_tokens: int = Field(
        4000,
        gt=0,
        description=(
            "Local response reserve and requested completion ceiling when "
            "supported by the provider. The ChatGPT-plan adapter does not "
            "send a per-request completion ceiling."
        ),
    )
    max_turn_total_tokens: int = Field(
        0,
        ge=0,
        le=10_000_000,
        description=(
            "Maximum prompt plus completion tokens consumed by one agent turn; "
            "Opt-in one-shot context continuations share this allowance; "
            "0 disables the limit."
        ),
    )
    max_turn_iterations: int = Field(
        10,
        ge=1,
        le=100,
        description=(
            "Maximum model request cycles in one agent turn. This user-owned "
            "limit does not include steering extensions."
        ),
    )
    max_tool_result_tokens: int = Field(
        20000,
        gt=0,
        description="Limit for single tool response strings before middle truncation.",
    )
    max_attachment_tokens: int = Field(
        0,
        ge=0,
        description=(
            "Combined attachment token cap; 0 selects 25% of usable input context "
            "up to 16000 tokens."
        ),
    )
    steering_queue_limit: int = Field(
        20,
        ge=1,
        le=100,
        description="Maximum user steering messages waiting for a running turn.",
    )
    tool_search_threshold: int = Field(
        32,
        ge=0,
        le=1000,
        description=(
            "Defer nonessential provider tool schemas above this catalog size; "
            "0 disables deferred loading."
        ),
    )
    prompt_cache_enabled: bool = Field(
        True,
        description="Enable first-party provider prompt-cache optimizations.",
    )
    prompt_cache_retention: str = Field(
        "memory",
        description="Prompt cache retention: memory or extended.",
    )
    model_pricing_usd_per_million: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description=(
            "Optional explicit model pricing that overrides built-in defaults: "
            "provider/model -> {input, output, cache_read, cache_write, "
            "cache_write_1h: USD per million tokens}. cache_write_1h is used "
            "for extended-retention caches when supplied; other cache rates "
            "default to the input rate when omitted. Built-in defaults cover "
            "major Anthropic, OpenAI, "
            "DeepSeek, and Groq models."
        ),
    )
    fallback_models: list[str] = Field(
        default_factory=list,
        description="Ordered provider/model fallbacks used before output begins.",
    )
    provider_max_attempts: int = Field(
        3,
        ge=1,
        le=10,
        description="Maximum provider attempts before any response output is emitted.",
    )
    provider_request_timeout_seconds: float = Field(
        1800.0,
        ge=1.0,
        le=86_400.0,
        description="Maximum wall-clock seconds for one provider request attempt.",
    )
    provider_first_output_timeout_seconds: float = Field(
        0.0,
        ge=0.0,
        le=86_400.0,
        description=(
            "Optional wall-clock deadline for the first meaningful provider output "
            "in each attempt; 0 disables it. The request timeout still applies "
            "after output begins."
        ),
    )
    provider_retry_base_delay: float = Field(
        0.5,
        ge=0.0,
        le=60.0,
        description="Initial provider retry delay in seconds.",
    )
    provider_retry_max_delay: float = Field(
        8.0,
        ge=0.0,
        le=300.0,
        description="Maximum provider retry delay, including Retry-After values.",
    )
    provider_circuit_failure_threshold: int = Field(
        5,
        ge=2,
        le=20,
        description="Exhausted transient requests required to open the provider circuit.",
    )
    provider_circuit_cooldown_seconds: float = Field(
        30.0,
        gt=0.0,
        le=3600.0,
        description="Provider circuit cooldown before a half-open probe.",
    )
    observability_enabled: bool = Field(
        False,
        description=(
            "Enable opt-in content-free OpenTelemetry traces and metrics. "
            "Outbound telemetry remains disabled unless explicitly enabled."
        ),
    )
    observability_otlp_endpoint: str = Field(
        "",
        description=(
            "User-owned OTLP/HTTP collector base endpoint. When empty, an "
            "explicitly enabled runtime may use OTEL_EXPORTER_OTLP_ENDPOINT."
        ),
    )
    observability_sample_rate: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description="Head-sampling probability for Ash OpenTelemetry traces.",
    )
    observability_export_interval_seconds: float = Field(
        15.0,
        ge=1.0,
        le=300.0,
        description="Periodic OTLP metric export interval in seconds.",
    )
    observability_export_timeout_seconds: float = Field(
        5.0,
        ge=0.5,
        le=30.0,
        description="Maximum time for one OTLP export request.",
    )
    context_compaction_threshold: float = Field(
        0.80,
        ge=0.1,
        le=1.0,
        description="Fraction of the usable input window that triggers compaction.",
    )
    context_recent_messages: int = Field(
        12,
        ge=2,
        description="Recent messages retained verbatim during compaction.",
    )
    context_budget_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "system": 0.20,
            "tools": 0.15,
            "history": 0.45,
            "repo_map": 0.10,
            "memory": 0.10,
        },
        description=(
            "Relative provider-input budget weights for system, tools, "
            "history, repo_map, and memory context."
        ),
    )

    safety_tier: str = Field(
        "interactive",
        description="Permission mode: interactive, auto_edit, plan, auto_approve, or dry_run.",
    )
    approval_diff_mode: str = Field(
        "unified",
        description="Approval preview layout: unified or side-by-side.",
    )
    no_color: bool = Field(
        False,
        description="Disable ANSI colors in the interactive terminal UI.",
    )
    reduced_motion: bool = Field(
        False,
        description="Avoid live per-token redraws in the interactive terminal UI.",
    )
    screen_reader_mode: bool = Field(
        False,
        description="Use linear, non-rewriting interactive terminal output.",
    )
    theme: str = Field(
        "dark",
        description="Interactive terminal palette: dark or light.",
    )
    show_token_meter: bool = Field(
        False,
        description="Show live context-token usage in the response panel.",
    )
    input_mode: str = Field(
        "emacs",
        description="Interactive editor mode: emacs or vi.",
    )
    notification_method: str = Field(
        "off",
        description="Desktop notification method: off, auto, osc9, or bel.",
    )
    notification_events: list[str] = Field(
        default_factory=lambda: ["turn_complete", "approval_required"],
        description="Interactive events that emit configured desktop notifications.",
    )
    notification_include_preview: bool = Field(
        False,
        description="Include a bounded assistant response preview in completion notifications.",
    )
    keybindings: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "newline": ["escape enter", "c-j"],
            "open_editor": ["c-x c-e"],
        },
        description="Prompt actions mapped to prompt-toolkit key sequences.",
    )
    enable_sprint_planning: bool = Field(
        False,
        description="Generate an editable sprint contract for multi-step requests.",
    )
    max_goal_continuations: int = Field(
        10,
        ge=1,
        le=100,
        description=(
            "Maximum automatic follow-up turns in one active Goal continuation "
            "window before explicit resume is required."
        ),
    )
    max_concurrent_agents: int = Field(
        4,
        ge=1,
        le=32,
        description="Maximum live provider-backed subagents across Ash processes.",
    )
    agent_token_budget: int = Field(
        4000,
        ge=1,
        le=1_000_000,
        description="Maximum completion tokens consumed by one subagent task.",
    )
    agent_time_budget_seconds: float = Field(
        900.0,
        ge=1.0,
        le=86_400.0,
        description="Maximum wall-clock duration of one subagent task.",
    )
    agent_lease_seconds: float = Field(
        30.0,
        ge=5.0,
        le=3600.0,
        description="Renewable durable ownership lease for a live subagent task.",
    )
    agent_max_spawn_depth: int = Field(
        1,
        ge=1,
        le=5,
        description=(
            "Maximum subagent tree depth. Depth 1 keeps direct children as leaves; "
            "raise this to opt into nested orchestrator delegation."
        ),
    )
    agent_max_children_per_task: int = Field(
        8,
        ge=1,
        le=32,
        description="Maximum direct descendant tasks owned by one orchestrator task.",
    )
    agent_execution_mode: str = Field(
        "in_process",
        description=(
            "Provider-backed subagent execution boundary: in_process or subprocess."
        ),
    )
    allow_unsafe_auto_approve: bool = Field(
        False,
        description=(
            "Allow full auto mode without full OS isolation and aggregate "
            "CPU/memory containment."
        ),
    )
    allow_unsafe_plugin_runtime: bool = Field(
        False,
        description=(
            "Allow executable plugins without full OS isolation and aggregate "
            "CPU/memory containment."
        ),
    )
    sandbox_backend: str = Field(
        "auto",
        description="Command isolation backend: auto, native, docker, or direct.",
    )
    sandbox_network: bool = Field(
        False,
        description="Allow network access inside isolated shell commands.",
    )
    sandbox_docker_image: str = Field(
        "ash-sandbox:latest",
        description="Local Docker image used by the Docker sandbox backend.",
    )
    sandbox_docker_memory_mb: int = Field(
        4096,
        ge=0,
        le=1_048_576,
        description=(
            "Docker sandbox memory limit in MiB; 0 disables the Docker memory limit."
        ),
    )
    sandbox_docker_cpus: float = Field(
        2.0,
        ge=0.0,
        le=1024.0,
        description=(
            "Docker sandbox CPU quota in cores; 0 disables the Docker CPU limit."
        ),
    )
    workspace_root: Path = Field(
        default_factory=discover_workspace_root,
        description="Scoped base folder containing project target code.",
    )
    command_blocklist: list[str] = Field(
        default=["format", "rm -rf", "Remove-Item"],
        description="Command patterns that immediately fail SafetyGuard checks.",
    )
    command_env_allowlist: list[str] = Field(
        default_factory=list,
        description=(
            "User-owned environment variable names explicitly forwarded to shell "
            "commands. Values are read from the Ash process environment at execution time. "
            "Including PATH explicitly also opts into workspace-local PATH entries; "
            "otherwise Ash removes workspace-controlled PATH directories."
        ),
    )
    allowed_web_domains: list[str] = Field(
        default_factory=list,
        description=(
            "Optional web fetch/search/browser allowlist. Entries are hostnames or "
            "wildcard subdomains like *.example.com. Empty allows any public host, "
            "but CDP authentication-state reuse requires a non-empty allowlist."
        ),
    )
    web_search_provider: str = Field(
        "auto",
        description="Web search provider: auto, brave, or tavily.",
    )
    web_search_timeout_seconds: float = Field(
        20.0,
        ge=1.0,
        le=120.0,
        description="Wall-clock timeout for one web search provider request.",
    )
    browser_headless: bool = Field(
        True,
        description="Run the optional Playwright browser without a visible window.",
    )
    browser_timeout_seconds: float = Field(
        30.0,
        ge=1.0,
        le=120.0,
        description="Timeout for one browser navigation or interaction.",
    )
    browser_persistent_profile: bool = Field(
        False,
        description=(
            "Opt in to a private Ash-owned Chromium profile under the local state "
            "directory. Disabled always starts a clean ephemeral profile."
        ),
    )
    browser_allowed_local_origins: list[str] = Field(
        default_factory=list,
        description=(
            "Explicit loopback browser origins for local app testing, such as "
            "http://localhost:3000. Does not permit LAN or other private networks."
        ),
    )
    browser_cdp_url: str = Field(
        "",
        description=(
            "Optional loopback Chrome DevTools Protocol endpoint for an existing "
            "Chromium-family browser. Ash still creates its own isolated context."
        ),
    )
    browser_cdp_reuse_storage_state: bool = Field(
        False,
        description=(
            "When browser_cdp_url is configured, copy bounded cookies/local storage "
            "only for allowed_web_domains from the existing default context into "
            "Ash's isolated context."
        ),
    )
    plugin_marketplaces: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "User-owned signed plugin marketplace registry: publisher -> local path "
            "or HTTPS catalog URL. Project config cannot set this field."
        ),
    )
    plugin_marketplace_key_ids: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "User-owned signing-key bindings for registered plugin marketplace "
            "publishers. Project config cannot set this field."
        ),
    )
    plugin_marketplace_key_fingerprints: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "User-owned public-key fingerprint bindings for registered plugin "
            "marketplace publishers. Project config cannot set this field."
        ),
    )

    db_directory: Path = Field(
        default=Path.home() / ".ash" / "db",
        description="Folder path housing local SQLite persistence files.",
    )
    session_retention_days: int = Field(
        0,
        ge=0,
        description="Delete sessions older than this many days; 0 disables cleanup.",
    )
    automation_enabled: bool = Field(
        True,
        description="Allow explicitly configured durable automation workers.",
    )
    automation_max_concurrent_runs: int = Field(
        2,
        ge=1,
        le=32,
        description="Maximum automation runs executed concurrently by one worker.",
    )
    automation_poll_seconds: float = Field(
        1.0,
        ge=0.1,
        le=60.0,
        description="Automation worker polling interval in seconds.",
    )
    automation_lease_seconds: float = Field(
        60.0,
        ge=5.0,
        le=3600.0,
        description="Renewable ownership lease duration for an automation run.",
    )
    automation_run_retention_days: int = Field(
        30,
        ge=1,
        le=3650,
        description="Retention period for terminal automation run records.",
    )

    mcp_servers: dict[str, Any] = Field(
        default_factory=dict,
        description="MCP server configurations loaded from .mcp.json.",
    )
    mcp_sampling_enabled: bool = Field(
        False,
        description=(
            "Allow explicitly reviewed MCP sampling/createMessage requests. "
            "This is user-owned configuration and cannot be enabled by a project."
        ),
    )
    mcp_elicitation_enabled: bool = Field(
        False,
        description=(
            "Allow explicitly reviewed MCP form elicitation requests. "
            "This is user-owned configuration and cannot be enabled by a project."
        ),
    )
    mcp_sampling_max_tokens: int = Field(
        4096,
        ge=1,
        le=32768,
        description="Maximum output-token budget for one approved MCP sampling request.",
    )

    custom_providers: dict[str, dict] = Field(
        default_factory=dict,
        description="Custom OpenAI-compatible providers with base URL, key env name, and models.",
    )
    local_model_capabilities: dict[str, dict[str, dict[str, Any]]] = Field(
        default_factory=dict,
        description=(
            "User-declared exact-model capabilities for built-in LM Studio and vLLM "
            "routes; absent entries retain conservative runtime negotiation."
        ),
    )
    provider_api_key_envs: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "User-owned ordered API-key environment references per provider. "
            "Raw credentials are never stored in this setting."
        ),
    )
    provider_api_key_helpers: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "User-owned external API-key helper definitions per provider. "
            "Helpers return credentials at runtime; project config cannot set this field."
        ),
    )
    vertex_project: str = Field(
        "",
        max_length=128,
        description=(
            "User-owned Google Cloud project for the first-party Vertex AI route."
        ),
    )
    vertex_location: str = Field(
        "",
        max_length=64,
        description=(
            "User-owned Vertex AI location. No implicit region is selected so "
            "data-routing intent stays explicit."
        ),
    )
    bedrock_region: str = Field(
        "",
        max_length=64,
        description="User-owned AWS Region for the Amazon Bedrock route.",
    )
    bedrock_profile: str = Field(
        "",
        max_length=128,
        description=(
            "Optional user-owned AWS shared-config profile for Amazon Bedrock."
        ),
    )
    azure_base_url: str = Field(
        "",
        max_length=2048,
        description=(
            "User-owned Azure OpenAI / Foundry v1 resource or project endpoint."
        ),
    )
    azure_auth_mode: str = Field(
        "entra",
        description=(
            "User-owned Azure authentication route: entra or api_key. "
            "Project configuration cannot set this field."
        ),
    )
    openai_auth_mode: str = Field(
        "api_key",
        description=(
            "User-owned authentication route for first-party OpenAI models: "
            "api_key or chatgpt. Project configuration cannot set this field."
        ),
    )
    openai_server_side_compaction: bool = Field(
        False,
        description=(
            "Opt in to first-party OpenAI Responses server-side context management. "
            "Project configuration cannot enable this provider behavior."
        ),
    )

    repo_map_exclude_patterns: list[str] = Field(
        default_factory=lambda: [
            "node_modules/**",
            ".git/**",
            "__pycache__/**",
            "*.pyc",
            ".venv/**",
            "dist/**",
            "build/**",
        ],
        description="Glob patterns to exclude from RepoMap analysis.",
    )
    repo_map_enabled: bool = Field(
        True,
        description="Build and inject a repository symbol map into model context.",
    )
    repo_map_max_files: int = Field(
        500,
        ge=1,
        le=10_000,
        description="Maximum source files indexed by the repository map.",
    )
    lsp_enabled: bool = Field(
        True,
        description=(
            "Enable installed language servers and post-edit diagnostics in trusted workspaces."
        ),
    )
    exclude_discovered_skills: bool = Field(
        False,
        description="Exclude discovered skills and implicit remembered context from this session.",
    )

    memory_backend: str = Field(
        "sqlite",
        description="Project-memory backend: built-in SQLite or off.",
    )
    memory_auto_index: bool = Field(
        False,
        description=(
            "Automatically index bounded workspace source files into project "
            "memory for trusted projects."
        ),
    )
    memory_auto_index_max_files: int = Field(
        100,
        ge=1,
        le=1_000,
        description="Maximum files considered by automatic project-memory indexing.",
    )
    memory_auto_index_max_bytes_per_file: int = Field(
        128_000,
        ge=1,
        le=1_048_576,
        description="Maximum size of each file indexed automatically.",
    )
    embedding_provider: str = Field(
        "none",
        description=(
            "Optional semantic embedding provider: none, onnx (local), or openai (remote)."
        ),
    )
    openai_api_key: str = Field(
        "", repr=False, exclude=True, description="API key for OpenAI embeddings"
    )
    onnx_model_path: Path = Field(
        Path(".ash/model.onnx"),
        description="Path to ONNX MiniLM model for local embeddings",
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_memory_config(cls, value: Any) -> Any:
        """Normalize schema-v1 project-memory settings into schema v2."""

        if not isinstance(value, Mapping):
            return value
        migrated = dict(value)
        raw_version = migrated.get("config_schema_version")
        schema_v1 = raw_version is None or raw_version == 1 or raw_version == "1"
        if not schema_v1:
            return value

        backend = migrated.get("memory_backend")
        legacy_backend = (
            backend.casefold()
            if isinstance(backend, str)
            and backend.casefold() in {"auto", "chroma", "fts5"}
            else None
        )
        embedding = migrated.get("embedding_provider")
        legacy_embedding = (
            isinstance(embedding, str) and embedding.casefold() == "auto"
        )
        if legacy_backend is None and not legacy_embedding and raw_version is None:
            return value

        if legacy_backend is not None:
            migrated["memory_backend"] = "sqlite"
        if legacy_embedding:
            migrated["embedding_provider"] = "none"
        migrated["config_schema_version"] = CURRENT_CONFIG_SCHEMA_VERSION
        return migrated

    @model_validator(mode="before")
    @classmethod
    def reject_boolean_numeric_fields(cls, value: Any) -> Any:
        """Do not let Python/TOML booleans silently become numeric settings."""

        if not isinstance(value, Mapping):
            return value
        for field_name, raw_value in value.items():
            field = cls.model_fields.get(field_name)
            if (
                field is not None
                and field.annotation in {int, float}
                and isinstance(raw_value, bool)
            ):
                raise ValueError(f"{field_name} must be numeric, not boolean")
        return value

    @field_validator("memory_backend")
    @classmethod
    def validate_memory_backend(cls, value: str) -> str:
        if value not in {"sqlite", "off"}:
            raise ValueError("memory_backend must be sqlite or off")
        return value

    @field_validator("workspace_root")
    @classmethod
    def freeze_workspace_root(cls, value: Path) -> Path:
        """Bind the workspace to one canonical target for the runtime lifetime."""

        return value.expanduser().resolve(strict=False)

    @field_validator("db_directory")
    @classmethod
    def freeze_database_directory(cls, value: Path) -> Path:
        """Freeze cwd-relative state paths without following link indirection."""

        return Path(os.path.abspath(value.expanduser()))

    @field_validator("embedding_provider")
    @classmethod
    def validate_embedding_provider(cls, value: str) -> str:
        normalized = value.casefold()
        if normalized not in {"none", "onnx", "openai"}:
            raise ValueError("embedding_provider must be none, onnx, or openai")
        return normalized

    @field_validator("openai_auth_mode")
    @classmethod
    def validate_openai_auth_mode(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"api_key", "chatgpt"}:
            raise ValueError("openai_auth_mode must be api_key or chatgpt")
        return normalized

    @field_validator("local_model_capabilities")
    @classmethod
    def validate_local_model_routes(
        cls, value: dict[str, dict[str, dict[str, Any]]]
    ) -> dict[str, dict[str, dict[str, Any]]]:
        unsupported = set(value) - {"lmstudio", "vllm"}
        if unsupported:
            raise ValueError("local_model_capabilities supports only lmstudio and vllm")
        return value

    @field_validator("provider_api_key_envs", mode="before")
    @classmethod
    def validate_provider_api_key_envs(cls, value: Any) -> dict[str, list[str]]:
        from ash.providers.identifiers import PROVIDER_NAME

        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError(
                "provider_api_key_envs must map provider names to environment lists"
            )
        if len(value) > MAX_PROVIDER_CREDENTIAL_PROVIDERS:
            raise ValueError(
                "provider_api_key_envs contains too many provider entries"
            )
        normalized: dict[str, list[str]] = {}
        for raw_provider, raw_envs in value.items():
            provider = str(raw_provider).strip().casefold()
            if PROVIDER_NAME.fullmatch(provider) is None:
                raise ValueError(
                    "provider_api_key_envs keys must be provider identifiers"
                )
            if not isinstance(raw_envs, (list, tuple)):
                raise ValueError(
                    f"provider_api_key_envs.{provider} must be a list"
                )
            if not raw_envs or len(raw_envs) > MAX_PROVIDER_CREDENTIAL_ENVS:
                raise ValueError(
                    f"provider_api_key_envs.{provider} must contain between 1 and "
                    f"{MAX_PROVIDER_CREDENTIAL_ENVS} environment names"
                )
            envs: list[str] = []
            for raw_name in raw_envs:
                if not isinstance(raw_name, str):
                    raise ValueError(
                        f"provider_api_key_envs.{provider} entries must be strings"
                    )
                name = raw_name.strip()
                first = name[:1]
                if len(name) > 128 or not name or not (
                    first.isascii() and (first.isalpha() or first == "_")
                ):
                    raise ValueError(
                        "provider_api_key_envs entries must be environment variable names"
                    )
                if not all(
                    character.isascii()
                    and (character.isalnum() or character == "_")
                    for character in name
                ):
                    raise ValueError(
                        "provider_api_key_envs entries must be environment variable names"
                    )
                if name not in envs:
                    envs.append(name)
            normalized[provider] = envs
        return normalized

    @field_validator("provider_api_key_helpers", mode="before")
    @classmethod
    def validate_provider_api_key_helpers(
        cls,
        value: Any,
    ) -> dict[str, dict[str, Any]]:
        from ash.providers.identifiers import PROVIDER_NAME

        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError(
                "provider_api_key_helpers must map provider names to helper tables"
            )
        if len(value) > MAX_PROVIDER_CREDENTIAL_PROVIDERS:
            raise ValueError(
                "provider_api_key_helpers contains too many provider entries"
            )
        normalized: dict[str, dict[str, Any]] = {}
        allowed_fields = {"command", "env", "timeout_seconds", "ttl_seconds"}
        for raw_provider, raw_helper in value.items():
            provider = str(raw_provider).strip().casefold()
            if PROVIDER_NAME.fullmatch(provider) is None:
                raise ValueError(
                    "provider_api_key_helpers keys must be provider identifiers"
                )
            if not isinstance(raw_helper, Mapping):
                raise ValueError(
                    f"provider_api_key_helpers.{provider} must be a table"
                )
            unknown = set(raw_helper) - allowed_fields
            if unknown:
                raise ValueError(
                    f"provider_api_key_helpers.{provider} contains unknown field(s): "
                    + ", ".join(sorted(str(item) for item in unknown))
                )
            raw_command = raw_helper.get("command")
            if (
                not isinstance(raw_command, (list, tuple))
                or not raw_command
                or len(raw_command) > MAX_PROVIDER_CREDENTIAL_HELPER_ARGS
            ):
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.command must contain "
                    f"1..{MAX_PROVIDER_CREDENTIAL_HELPER_ARGS} arguments"
                )
            command: list[str] = []
            for index, raw_arg in enumerate(raw_command):
                if not isinstance(raw_arg, str):
                    raise ValueError(
                        f"provider_api_key_helpers.{provider}.command entries "
                        "must be strings"
                    )
                if (
                    len(raw_arg) > MAX_PROVIDER_CREDENTIAL_HELPER_ARG_CHARS
                    or "\x00" in raw_arg
                    or any(
                        ord(character) < 32 and character not in {"\t"}
                        for character in raw_arg
                    )
                ):
                    raise ValueError(
                        f"provider_api_key_helpers.{provider}.command contains "
                        "an invalid argument"
                    )
                argument = raw_arg.strip() if index == 0 else raw_arg
                if not argument or not raw_arg.strip():
                    raise ValueError(
                        f"provider_api_key_helpers.{provider}.command contains "
                        "an invalid argument"
                    )
                command.append(argument)

            raw_env = raw_helper.get("env", ())
            if (
                not isinstance(raw_env, (list, tuple))
                or len(raw_env) > MAX_PROVIDER_CREDENTIAL_HELPER_ENV
            ):
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.env must contain at most "
                    f"{MAX_PROVIDER_CREDENTIAL_HELPER_ENV} names"
                )
            env: list[str] = []
            for raw_name in raw_env:
                if not isinstance(raw_name, str):
                    raise ValueError(
                        f"provider_api_key_helpers.{provider}.env entries must be strings"
                    )
                name = raw_name.strip()
                first = name[:1]
                if len(name) > 128 or not name or not (
                    first.isascii() and (first.isalpha() or first == "_")
                ):
                    raise ValueError(
                        "provider_api_key_helpers env entries must be "
                        "environment variable names"
                    )
                if not all(
                    character.isascii()
                    and (character.isalnum() or character == "_")
                    for character in name
                ):
                    raise ValueError(
                        "provider_api_key_helpers env entries must be "
                        "environment variable names"
                    )
                if name not in env:
                    env.append(name)

            timeout = raw_helper.get("timeout_seconds", 10.0)
            ttl = raw_helper.get("ttl_seconds", 300.0)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.timeout_seconds "
                    "must be numeric"
                )
            if not 0.1 <= float(timeout) <= 60.0:
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.timeout_seconds "
                    "must be between 0.1 and 60"
                )
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.ttl_seconds must be numeric"
                )
            if not 0.0 <= float(ttl) <= 3600.0:
                raise ValueError(
                    f"provider_api_key_helpers.{provider}.ttl_seconds "
                    "must be between 0 and 3600"
                )
            normalized[provider] = {
                "command": command,
                "env": env,
                "timeout_seconds": float(timeout),
                "ttl_seconds": float(ttl),
            }
        return normalized

    @field_validator("azure_auth_mode")
    @classmethod
    def validate_azure_auth_mode(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"entra", "api_key"}:
            raise ValueError("azure_auth_mode must be entra or api_key")
        return normalized

    @field_validator(
        "vertex_project",
        "vertex_location",
        "bedrock_region",
    )
    @classmethod
    def validate_cloud_route_segment(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            return ""
        if any(
            character.isspace()
            or ord(character) < 33
            or character in {"/", "\\", "?", "#"}
            for character in normalized
        ):
            raise ValueError("cloud route identifiers must be single safe segments")
        return normalized

    @field_validator("bedrock_profile")
    @classmethod
    def validate_bedrock_profile(cls, value: str) -> str:
        normalized = value.strip()
        if any(ord(character) < 32 or ord(character) == 127 for character in normalized):
            raise ValueError("bedrock_profile contains control characters")
        return normalized

    @field_validator("prompt_cache_retention")
    @classmethod
    def validate_prompt_cache_retention(cls, value: str) -> str:
        normalized = value.casefold()
        if normalized not in {"memory", "extended"}:
            raise ValueError("prompt_cache_retention must be memory or extended")
        return normalized

    @field_validator("model")
    @classmethod
    def validate_model_string(cls, value: str) -> str:
        """Require a non-empty ``provider/model`` identifier."""

        from ash.providers.identifiers import parse_model_string

        if "/" not in value and os.environ.get("ASH_PROVIDER"):
            value = f"{os.environ['ASH_PROVIDER']}/{value}"
        try:
            provider, model_name = parse_model_string(value)
        except ValueError as exc:
            raise ValueError(
                "model must use provider/model format, for example "
                "'anthropic/claude-sonnet-4-5' or 'ollama/qwen2.5-coder:7b'"
            ) from exc
        return f"{provider}/{model_name}"

    @field_validator("fallback_models")
    @classmethod
    def validate_fallback_models(cls, value: list[str]) -> list[str]:
        from ash.providers.identifiers import parse_model_string

        if len(value) > MAX_FALLBACK_MODELS:
            raise ValueError(
                f"fallback_models cannot contain more than {MAX_FALLBACK_MODELS} models"
            )
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            try:
                provider, model_name = parse_model_string(item)
            except ValueError as exc:
                raise ValueError(f"invalid fallback model: {item!r}") from exc
            canonical = f"{provider}/{model_name}"
            if canonical in seen:
                raise ValueError(f"duplicate fallback model: {canonical}")
            seen.add(canonical)
            normalized.append(canonical)
        return normalized

    @field_validator("safety_tier")
    @classmethod
    def validate_safety_tier(cls, value: str) -> str:
        from ash.safety.policy import PermissionMode

        try:
            return PermissionMode(value).value
        except ValueError as exc:
            allowed = ", ".join(mode.value for mode in PermissionMode)
            raise ValueError(f"safety_tier must be one of: {allowed}") from exc

    @field_validator("approval_diff_mode")
    @classmethod
    def validate_approval_diff_mode(cls, value: str) -> str:
        normalized = value.strip().casefold().replace("_", "-")
        if normalized not in {"unified", "side-by-side"}:
            raise ValueError("approval_diff_mode must be unified or side-by-side")
        return normalized

    @field_validator("sandbox_backend")
    @classmethod
    def validate_sandbox_backend(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"auto", "native", "docker", "direct"}:
            raise ValueError("sandbox_backend must be auto, native, docker, or direct")
        return normalized

    @field_validator("agent_execution_mode")
    @classmethod
    def validate_agent_execution_mode(cls, value: str) -> str:
        normalized = value.strip().casefold().replace("-", "_")
        if normalized not in {"in_process", "subprocess"}:
            raise ValueError(
                "agent_execution_mode must be in_process or subprocess"
            )
        return normalized

    @field_validator("sandbox_docker_image")
    @classmethod
    def validate_sandbox_docker_image(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized or any(char.isspace() for char in normalized):
            raise ValueError("sandbox_docker_image must be a non-empty image reference")
        return normalized

    @field_validator("sandbox_docker_memory_mb")
    @classmethod
    def validate_sandbox_docker_memory_mb(cls, value: int) -> int:
        if 0 < value < 6:
            raise ValueError(
                "sandbox_docker_memory_mb must be 0 or at least 6 MiB"
            )
        return value

    @field_validator("config_schema_version")
    @classmethod
    def validate_config_schema_version(cls, value: int) -> int:
        if value > CURRENT_CONFIG_SCHEMA_VERSION:
            raise ValueError(
                "config_schema_version "
                f"{value} is newer than this Ash version supports "
                f"({CURRENT_CONFIG_SCHEMA_VERSION})"
            )
        return value

    @field_validator("context_budget_weights", mode="before")
    @classmethod
    def reject_boolean_context_budget_weights(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and any(
            isinstance(weight, bool) for weight in value.values()
        ):
            raise ValueError("context budget weights must be numeric, not boolean")
        return value

    @field_validator("context_budget_weights")
    @classmethod
    def validate_context_budget_weights(
        cls, value: dict[str, float]
    ) -> dict[str, float]:
        from ash.context.history import normalize_context_budget_weights

        return normalize_context_budget_weights(value)

    @field_validator("temperature")
    @classmethod
    def validate_temperature(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("temperature must be finite")
        return value

    @field_validator("model_pricing_usd_per_million", mode="before")
    @classmethod
    def reject_boolean_model_pricing(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            for rates in value.values():
                if isinstance(rates, Mapping) and any(
                    isinstance(rate, bool) for rate in rates.values()
                ):
                    raise ValueError(
                        "model pricing rates must be numeric, not boolean"
                    )
        return value

    @field_validator("model_pricing_usd_per_million")
    @classmethod
    def validate_model_pricing(
        cls, value: dict[str, dict[str, float]]
    ) -> dict[str, dict[str, float]]:
        for model, rates in value.items():
            for rate_name, rate in rates.items():
                if not math.isfinite(rate) or rate < 0:
                    raise ValueError(
                        "model pricing rates must be finite and non-negative "
                        f"({model!r} {rate_name!r})"
                    )
        return value

    @field_validator("allowed_web_domains")
    @classmethod
    def validate_allowed_web_domains(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in value:
            item = raw.strip().casefold().rstrip(".")
            if not item:
                continue
            if (
                "://" in item
                or "/" in item
                or any(character.isspace() for character in item)
            ):
                raise ValueError(
                    "allowed_web_domains entries must be hostnames, not URLs"
                )
            if item.startswith("*."):
                host = item[2:]
                if not host or "*" in host:
                    raise ValueError(
                        "allowed_web_domains wildcard entries must look like *.example.com"
                    )
            elif "*" in item:
                raise ValueError(
                    "allowed_web_domains supports wildcards only as a leading '*.'"
                )
            normalized.append(item)
        return sorted(set(normalized))

    @field_validator("browser_allowed_local_origins")
    @classmethod
    def validate_browser_allowed_local_origins(cls, value: list[str]) -> list[str]:
        from ash.safety.network import normalize_loopback_origins

        return list(normalize_loopback_origins(value))

    @field_validator("plugin_marketplaces", mode="before")
    @classmethod
    def validate_plugin_marketplaces_field(cls, value: Any) -> dict[str, str]:
        return validate_plugin_marketplaces(value)

    @field_validator("plugin_marketplace_key_ids", mode="before")
    @classmethod
    def validate_plugin_marketplace_key_ids_field(cls, value: Any) -> dict[str, str]:
        return validate_plugin_marketplace_key_ids(value)

    @field_validator("plugin_marketplace_key_fingerprints", mode="before")
    @classmethod
    def validate_plugin_marketplace_key_fingerprints_field(
        cls, value: Any
    ) -> dict[str, str]:
        return validate_plugin_marketplace_key_fingerprints(value)

    @field_validator("browser_cdp_url")
    @classmethod
    def normalize_browser_cdp_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            return ""
        from ash.tools.browser import _validate_cdp_url

        return _validate_cdp_url(normalized)

    @field_validator("observability_otlp_endpoint")
    @classmethod
    def validate_observability_otlp_endpoint(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            return ""
        try:
            parsed = urlsplit(normalized)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("observability_otlp_endpoint must be a valid URL") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "observability_otlp_endpoint must be a credential-free HTTP(S) "
                "base URL without query or fragment"
            )
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("observability_otlp_endpoint port is invalid")
        return normalized.rstrip("/")

    @field_validator("web_search_provider")
    @classmethod
    def validate_web_search_provider(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"auto", "brave", "tavily"}:
            raise ValueError("web_search_provider must be auto, brave, or tavily")
        return normalized

    @field_validator("command_env_allowlist")
    @classmethod
    def validate_command_env_allowlist(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in value:
            name = raw.strip()
            first = name[:1]
            if not name or not (first.isascii() and (first.isalpha() or first == "_")):
                raise ValueError(
                    "command_env_allowlist entries must be environment variable names"
                )
            if not all(
                character.isascii() and (character.isalnum() or character == "_")
                for character in name
            ):
                raise ValueError(
                    "command_env_allowlist entries must be environment variable names"
                )
            normalized.append(name)
        return list(dict.fromkeys(normalized))

    @field_validator("input_mode")
    @classmethod
    def validate_input_mode(cls, value: str) -> str:
        value = value.casefold()
        if value not in {"emacs", "vi"}:
            raise ValueError("input_mode must be emacs or vi")
        return value

    @field_validator("keybindings")
    @classmethod
    def validate_keybindings(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.keys import Keys

        allowed_actions = {"newline", "open_editor"}
        unknown = set(value) - allowed_actions
        if unknown:
            raise ValueError(
                f"unknown keybinding action(s): {', '.join(sorted(unknown))}"
            )
        reserved_sequences = {
            (Keys.ControlM,),
            (Keys.ControlI,),
            (Keys.ControlC,),
            (Keys.ControlD,),
            (Keys.Escape,),
            (Keys.Up,),
            (Keys.Down,),
            (Keys.Left,),
            (Keys.Right,),
            (Keys.Home,),
            (Keys.End,),
            (Keys.PageUp,),
            (Keys.PageDown,),
        }
        normalized: dict[str, list[str]] = {}
        owners: dict[tuple[str, ...], str] = {}
        for action, sequences in value.items():
            normalized[action] = []
            for raw_sequence in sequences:
                keys = tuple(raw_sequence.casefold().split())
                if not keys:
                    raise ValueError(f"empty key sequence for {action}")
                probe = KeyBindings()
                try:
                    probe.add(*keys)(lambda event: None)
                except ValueError as exc:
                    raise ValueError(
                        f"invalid key sequence {raw_sequence!r} for {action}"
                    ) from exc
                canonical_keys = probe.bindings[-1].keys
                if canonical_keys in reserved_sequences:
                    raise ValueError(
                        f"key sequence {raw_sequence!r} is reserved for core terminal interaction"
                    )
                owner = owners.get(keys)
                if owner is not None:
                    raise ValueError(
                        f"key sequence {raw_sequence!r} is assigned to both {owner} and {action}"
                    )
                owners[keys] = action
                normalized[action].append(" ".join(keys))
        return normalized

    @field_validator("theme")
    @classmethod
    def validate_theme(cls, value: str) -> str:
        from ash.ui.theme import normalize_theme_name

        return normalize_theme_name(value)

    @field_validator("notification_method")
    @classmethod
    def validate_notification_method(cls, value: str) -> str:
        from ash.ui.notifications import NotificationMethod

        try:
            return NotificationMethod(value.casefold()).value
        except ValueError as exc:
            raise ValueError(
                "notification_method must be off, auto, osc9, or bel"
            ) from exc

    @field_validator("notification_events")
    @classmethod
    def validate_notification_events(cls, value: list[str]) -> list[str]:
        from ash.ui.notifications import NotificationEvent

        normalized: list[str] = []
        for event in value:
            try:
                normalized.append(NotificationEvent(event.casefold()).value)
            except ValueError as exc:
                raise ValueError(
                    "notification_events entries must be turn_complete or approval_required"
                ) from exc
        return list(dict.fromkeys(normalized))

    @model_validator(mode="after")
    def validate_provider_retry_delays(self) -> "AshConfig":
        if self.provider_retry_max_delay < self.provider_retry_base_delay:
            raise ValueError(
                "provider_retry_max_delay must be greater than or equal to "
                "provider_retry_base_delay"
            )
        return self

    @model_validator(mode="after")
    def validate_context_reserves(self) -> "AshConfig":
        if self.max_completion_tokens >= self.max_context_tokens:
            raise ValueError("max_completion_tokens must be below max_context_tokens")
        usable = self.max_context_tokens - self.max_completion_tokens
        if usable < len(self.context_budget_weights):
            raise ValueError(
                "usable input context must provide at least one token per "
                "context budget bucket"
            )
        if self.max_attachment_tokens > usable:
            raise ValueError(
                "max_attachment_tokens must not exceed the usable input context"
            )
        return self

    @model_validator(mode="after")
    def validate_browser_cdp_configuration(self) -> "AshConfig":
        if self.browser_cdp_reuse_storage_state and not self.browser_cdp_url:
            raise ValueError("browser_cdp_reuse_storage_state requires browser_cdp_url")
        if self.browser_cdp_reuse_storage_state and not self.allowed_web_domains:
            raise ValueError(
                "browser_cdp_reuse_storage_state requires non-empty "
                "allowed_web_domains"
            )
        if self.browser_cdp_url and self.browser_persistent_profile:
            raise ValueError(
                "browser_cdp_url cannot be combined with browser_persistent_profile"
            )
        return self

    @model_validator(mode="after")
    def apply_screen_reader_preferences(self) -> "AshConfig":
        if not self.screen_reader_mode:
            return self
        self.no_color = True
        self.theme = "dark"
        self.reduced_motion = True
        self.show_token_meter = False
        return self

    @property
    def provider(self) -> str:
        """Parse provider from the model string."""
        return self.model.split("/", 1)[0]

    @property
    def attachment_token_budget(self) -> int:
        if self.max_attachment_tokens:
            return self.max_attachment_tokens
        usable = self.max_context_tokens - self.max_completion_tokens
        return max(1, min(16_000, usable // 4))

    @property
    def model_name(self) -> str:
        """Parse model name from the model string."""
        return self.model.split("/", 1)[1]

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Use env vars before ~/.ash/ash.toml, while preserving init kwargs as highest priority."""

        return (
            init_settings,
            env_settings,
            _BoundedTomlConfigSettingsSource(settings_cls),
            _BoundedDotEnvSettingsSource(settings_cls),
            file_secret_settings,
        )

    @classmethod
    def validate_persisted_values(cls, values: Mapping[str, Any]) -> None:
        """Validate persisted settings without publishing runtime dotenv values."""

        cls.model_validate(dict(values), context=_VALIDATION_ONLY_CONTEXT)

    @classmethod
    def _load_for_profile(
        cls,
        profile_name: str,
        *,
        ash_dir: Path | None = None,
        workspace_root: Path | None = None,
    ) -> "AshConfig":
        """Load one explicit profile after its owner binding is verified.

        This internal loader is for identity-bound local state. It does not
        consult the active profile marker or ``ASH_PROFILE``, and it does not
        publish dotenv values into ``os.environ``. Its effective database
        directory must remain the selected profile's own ``db`` directory.
        """

        normalized_profile = validate_profile_name(profile_name)
        if normalized_profile == DEFAULT_PROFILE:
            raise ValueError("coworkers must use an explicit named Ash profile")
        state_root = ash_dir or (Path.home() / ".ash")
        if not profile_exists(normalized_profile, ash_dir=state_root):
            raise ValueError(f"Ash profile does not exist: {normalized_profile!r}")
        return cls.load(
            _profile_name=normalized_profile,
            _ash_dir=state_root,
            _validation_only=True,
            workspace_root=workspace_root or discover_workspace_root(),
        )

    @classmethod
    def load(
        cls,
        *,
        _override_source: str = "override",
        _override_detail: str = "AshConfig.load()",
        _workspace_trust_override: bool | None = None,
        _profile_name: str | None = None,
        _ash_dir: Path | None = None,
        _validation_only: bool = False,
        **overrides: Any,
    ) -> "AshConfig":
        """Resolve all supported layers and retain exact field provenance.

        Precedence, highest first, is explicit overrides, process environment,
        trusted project config, user TOML, user dotenv, then built-in defaults.
        """

        base_config_directory = _ash_dir or (Path.home() / ".ash")
        active_profile = (
            validate_profile_name(_profile_name)
            if _profile_name is not None
            else active_profile_name(ash_dir=base_config_directory)
        )
        profile_state_directory = profile_directory(
            active_profile,
            ash_dir=base_config_directory,
        )
        if active_profile != "default" and not profile_exists(
            active_profile,
            ash_dir=base_config_directory,
        ):
            raise ValueError(
                f"Ash profile does not exist: {active_profile!r}; "
                f"run `ash profile add {active_profile}` first"
            )
        if _validation_only:
            expected_db_directory = Path(
                os.path.abspath(profile_state_directory / "db")
            )
            _reject_unsafe_coworker_environment(expected_db_directory)
        if _validation_only:
            # Identity-bound reads must not inherit the legacy process-global
            # config-file overrides used by ordinary Ash loading.
            user_config_path = profile_state_directory / "ash.toml"
            dotenv_path = profile_state_directory / ".env"
        else:
            user_config_path = _configured_settings_path(
                "toml_file",
                _INITIAL_USER_CONFIG_PATH,
                profile_state_directory / "ash.toml",
            )
            dotenv_path = _configured_settings_path(
                "env_file",
                _INITIAL_DOTENV_PATH,
                profile_state_directory / ".env",
            )

        dotenv_source = _BoundedDotEnvSettingsSource(cls, env_file=dotenv_path)
        raw_dotenv_values = dotenv_source()
        raw_profile_dotenv_values = dotenv_source._raw_file_values
        if _validation_only:
            # A profile's effective Ash settings must not import values from
            # parent-process dotenv interpolation. Provider-specific raw
            # credential variables are checked separately at provider admission.
            if any(
                isinstance(value, str) and "${" in value
                for key, value in raw_profile_dotenv_values.items()
                if key.casefold().startswith("ash_")
                or key.casefold() in cls.model_fields
            ):
                raise ValueError(
                    "coworker profile Ash settings cannot use dotenv interpolation"
                )
        dotenv_values = _known_settings_values(cls, raw_dotenv_values)
        user_values = _known_settings_values(
            cls,
            _BoundedTomlConfigSettingsSource(cls, toml_file=user_config_path)(),
        )
        env_values = (
            {}
            if _validation_only
            else _known_settings_values(cls, EnvSettingsSource(cls)())
        )

        dotenv_details = _apply_legacy_model_values(dotenv_values, raw_dotenv_values)
        env_details = (
            {}
            if _validation_only
            else _apply_legacy_model_values(env_values, os.environ)
        )
        base_values: dict[str, Any] = {}
        for values in (dotenv_values, user_values, env_values, overrides):
            base_values.update(values)
        workspace_value = base_values.get("workspace_root")
        workspace_root = (
            Path(workspace_value).expanduser().resolve()
            if workspace_value is not None
            else discover_workspace_root()
        )

        diagnostics: list[str] = []
        project_layers: list[tuple[Path, dict[str, Any]]] = []
        from ash.safety.trust import is_workspace_trusted

        workspace_trusted = (
            is_workspace_trusted(workspace_root)
            if _workspace_trust_override is None
            else _workspace_trust_override
        )
        if workspace_trusted:
            for path in project_config_paths(workspace_root):
                if not path.is_file():
                    continue
                values = _read_toml(path, trusted_root=workspace_root)
                filtered = _filter_project_config(cls, path, values, diagnostics)
                project_layers.append((path, filtered))

        merged: dict[str, Any] = {}
        sources: dict[str, tuple[str, str]] = {
            field: ("default", "Ash built-in default") for field in cls.model_fields
        }
        if active_profile != "default":
            _merge_config_layer(
                merged,
                sources,
                {"db_directory": profile_state_directory / "db"},
                source="profile-default",
                detail=f"isolated state for profile {active_profile!r}",
            )
        _merge_config_layer(
            merged,
            sources,
            dotenv_values,
            source="dotenv",
            detail=str(dotenv_path),
            detail_by_field={
                field: f"{key} in {dotenv_path}"
                for field, key in dotenv_details.items()
            },
        )
        _merge_config_layer(
            merged,
            sources,
            user_values,
            source="user",
            detail=str(user_config_path),
        )
        for path, values in project_layers:
            _merge_config_layer(
                merged,
                sources,
                values,
                source="project",
                detail=str(path),
            )
        _merge_config_layer(
            merged,
            sources,
            env_values,
            source="env",
            detail="process environment",
            detail_by_field={field: key for field, key in env_details.items()}
            | {
                field: f"ASH_{field.upper()}"
                for field in env_values
                if field not in env_details
            },
        )
        _merge_config_layer(
            merged,
            sources,
            overrides,
            source=_override_source,
            detail=_override_detail,
        )

        if _validation_only:
            selected_model = merged.get("model")
            if isinstance(selected_model, str) and "/" not in selected_model:
                profile_provider = _case_insensitive_value(
                    raw_dotenv_values,
                    "ASH_PROVIDER",
                ) or "anthropic"
                merged["model"] = (
                    f"{str(profile_provider).strip() or 'anthropic'}/"
                    f"{selected_model}"
                )

        raw_schema_version = merged.get("config_schema_version")
        schema_v1 = (
            raw_schema_version is None
            or raw_schema_version == 1
            or raw_schema_version == "1"
        )
        raw_memory_backend = merged.get("memory_backend")
        legacy_memory_backend = (
            raw_memory_backend.casefold()
            if schema_v1
            and isinstance(raw_memory_backend, str)
            and raw_memory_backend.casefold() in {"auto", "chroma", "fts5"}
            else None
        )
        raw_embedding_provider = merged.get("embedding_provider")
        legacy_embedding_provider = (
            schema_v1
            and isinstance(raw_embedding_provider, str)
            and raw_embedding_provider.casefold() == "auto"
        )
        if legacy_memory_backend is not None:
            source, detail = sources["memory_backend"]
            diagnostics.append(
                "Config schema v1 memory_backend="
                f"{legacy_memory_backend!r} from {source} ({detail}) is migrated "
                "to 'sqlite' for schema v2. Any legacy memory index files are "
                "derived state and are left untouched; run `/memory index-workspace` "
                "in the REPL to rebuild the current index."
            )
        if legacy_embedding_provider:
            source, detail = sources["embedding_provider"]
            diagnostics.append(
                "Config schema v1 embedding_provider='auto' from "
                f"{source} ({detail}) is migrated to 'none' for schema v2. "
                "SQLite lexical retrieval remains available; choose 'onnx' or "
                "'openai' explicitly to enable semantic embeddings."
            )
        if schema_v1 and (
            raw_schema_version is not None
            or legacy_memory_backend is not None
            or legacy_embedding_provider
        ):
            sources["config_schema_version"] = (
                "derived",
                "schema v1 compatibility migration",
            )

        config = (
            cls.model_validate(merged, context=_VALIDATION_ONLY_CONTEXT)
            if _validation_only
            else cls(**merged)
        )
        if _validation_only:
            expected_db_directory = Path(
                os.path.abspath(profile_state_directory / "db")
            )
            if config.db_directory != expected_db_directory:
                raise ValueError(
                    "coworker profile db_directory must resolve to its isolated "
                    "profile database directory"
                )
            if (
                config.safety_tier.strip().casefold() == "auto_approve"
                or config.allow_unsafe_auto_approve
            ):
                raise ValueError(
                    "coworker profiles cannot enable auto_approve or its unsafe override"
                )
        if not _validation_only and env_details.get("model") == "ASH_MODEL_NAME" and not os.environ.get(
            "ASH_MODEL"
        ):
            os.environ["ASH_MODEL"] = str(env_values["model"])
        config._config_sources = sources
        config._config_diagnostics = diagnostics
        config._active_profile_name = active_profile
        config._record_derived_sources()
        config._coworker_runtime_blocked = _validation_only
        if _validation_only:
            from ash.providers.readiness import provider_runtime_environment

            profile_dotenv_values = {
                key.upper(): value
                for key, value in raw_profile_dotenv_values.items()
                if isinstance(key, str) and isinstance(value, str)
            }
            config._coworker_provider_environment = provider_runtime_environment(
                config,
                profile_dotenv_values,
                include_fallbacks=False,
            )
        return config

    def _require_runtime_available(self) -> None:
        if self._coworker_runtime_blocked:
            raise RuntimeError(
                "coworker-bound configuration cannot start a model runtime until "
                "provider credentials and extension state are isolated"
            )

    def config_source(self, field: str) -> tuple[str, str] | None:
        """Return the selected source and detail for one field."""

        return self._config_sources.get(field)

    @property
    def config_diagnostics(self) -> tuple[str, ...]:
        """Warnings produced while loading trusted project configuration."""

        return tuple(self._config_diagnostics)

    def with_overrides(
        self,
        values: dict[str, Any],
        *,
        source: str = "cli",
        detail: str = "command-line option",
    ) -> "AshConfig":
        """Copy settings while retaining provenance for explicit overrides."""

        payload = self.model_dump(mode="python")
        # Secrets are intentionally excluded from serialized config, but an
        # in-process settings copy must preserve the selected embedding key.
        payload["openai_api_key"] = self.openai_api_key
        payload.update(values)
        validation_context = (
            _VALIDATION_ONLY_CONTEXT
            if self._coworker_runtime_blocked
            else None
        )
        updated = type(self).model_validate(payload, context=validation_context)
        updated._coworker_runtime_blocked = self._coworker_runtime_blocked
        updated._active_profile_name = self._active_profile_name
        updated._config_sources = dict(self._config_sources)
        updated._config_sources.update(
            {
                field: (source, detail)
                for field in values
                if field in type(self).model_fields
            }
        )
        updated._config_diagnostics = list(self._config_diagnostics)
        updated._record_derived_sources()
        return updated

    def _record_derived_sources(self) -> None:
        if not self.screen_reader_mode:
            return
        for field in (
            "no_color",
            "reduced_motion",
            "show_token_meter",
            "theme",
        ):
            self._config_sources[field] = ("derived", "screen_reader_mode")

    def model_post_init(self, context: Any) -> None:
        """Handle backward compat and load MCP servers."""
        if context is _VALIDATION_ONLY_CONTEXT:
            return

        from ash.commands.config import load_env

        setting_env_keys = {
            f"ASH_{field.upper()}" for field in type(self).model_fields
        } | {"ASH_MODEL_NAME", "ASH_PROVIDER"}
        _publish_dotenv_runtime_values(load_env(), setting_env_keys)

        # Backward compat: if ANTHROPIC_API_KEY is not set but ASH_API_KEY is,
        # promote it so provider construction finds the right key.
        if not os.environ.get("ANTHROPIC_API_KEY") and os.environ.get("ASH_API_KEY"):
            legacy_api_key = os.environ["ASH_API_KEY"]
            os.environ["ANTHROPIC_API_KEY"] = legacy_api_key
            with _DOTENV_RUNTIME_LOCK:
                if _DOTENV_RUNTIME_VALUES.get("ASH_API_KEY") == legacy_api_key:
                    _DOTENV_RUNTIME_VALUES["ANTHROPIC_API_KEY"] = legacy_api_key

        # Direct AshConfig() construction still supports the legacy model name.
        # AshConfig.load() normalizes this before validation and records provenance.
        if (
            "model" not in self.model_fields_set
            and not os.environ.get("ASH_MODEL")
            and os.environ.get("ASH_MODEL_NAME")
        ):
            provider_val = os.environ.get("ASH_PROVIDER", "anthropic")
            os.environ["ASH_MODEL"] = f"{provider_val}/{os.environ['ASH_MODEL_NAME']}"
            object.__setattr__(self, "model", os.environ["ASH_MODEL"])

        # Backward compat: ASH_MODEL without "/" → prepend ASH_PROVIDER if set.
        model_val = os.environ.get("ASH_MODEL", "")
        provider_val = os.environ.get("ASH_PROVIDER", "")
        if model_val and "/" not in model_val and provider_val:
            new_model = f"{provider_val}/{model_val}"
            os.environ["ASH_MODEL"] = new_model
            object.__setattr__(self, "model", new_model)

        # Project MCP configuration is deliberately loaded later by AshLoop,
        # after the CLI has established workspace trust.
