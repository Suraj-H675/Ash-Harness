"""Entry point: ``python -m ash``.

Loads configuration, wires every module together, and runs an interactive
REPL on stdin. The REPL accepts a single user prompt per line and prints
the assistant's final response after tool calls complete. ``exit`` or
``quit`` (or EOF) terminates the session.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
import json
import math
import os
import re
import sys
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from ash.core.redaction import redact_text
from ash.safe_io import read_bounded_bytes, read_bounded_text, strict_json_loads
from ash.mcp.diagnostics import safe_mcp_diagnostic
from ash.safety.scoped_io import atomic_write_scoped_text_chunks
from ash.ui.safe_text import terminal_safe_text
from ash.ui.input_signals import PromptInterrupted

if TYPE_CHECKING:
    from ash.config import AshConfig
    from ash.core.loop import AshLoop
    from ash.core.session import SessionStore
    from ash.safety.guard import SafetyGuard


AVAILABLE_MODELS: list[str] = [
    "anthropic/claude-fable-5-1",
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
    "anthropic/claude-haiku-4-5",
    "openai/gpt-6-astra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6-luna",
    "google/gemini-3.8-flash",
    "ollama/llama3",
    "ollama/qwen2.5-coder:7b",
    "deepseek/deepseek-flash",
    "deepseek/deepseek-v4-pro",
    "groq/openai/gpt-oss-120b",
    "groq/openai/gpt-oss-20b",
    "openai-compatible/<your-model>",
]
MAX_SESSION_IMPORT_BYTES = 50 * 1024 * 1024
MAX_JSON_SCHEMA_BYTES = 1024 * 1024
MAX_CLI_INPUT_BYTES = 1_000_000
MAX_CRON_PROMPT_BYTES = 64 * 1024
DEFAULT_BROWSER_CDP_URL = "http://127.0.0.1:9222"
BROWSER_COMMAND_USAGE = (
    "Usage: /browser [status|inspect [URL]|connect [URL] "
    "[--reuse-storage-state]|disconnect|reset-profile]"
)


@dataclass(frozen=True)
class PluginReloadResult:
    summary: str
    mcp_errors: dict[str, str]
    previous_mcp_runtime_preserved: bool


def _session_usage_lines(usage: Any | None) -> tuple[str, ...]:
    if usage is None:
        return (
            "Tokens: 0 prompt, 0 completion",
            "Prompt cache: 0 read, 0 written",
            "Cost: $0.000000",
        )

    token_line = (
        f"Tokens: {usage.prompt_tokens} prompt, {usage.completion_tokens} completion"
    )
    if usage.has_estimates:
        token_line += (
            f" ({usage.estimated_prompt_tokens} prompt, "
            f"{usage.estimated_completion_tokens} completion estimated)"
        )

    if usage.cost_known:
        cost_line = f"Cost: ${usage.cost_usd:.6f}"
    elif usage.cost_usd > 0:
        cost_line = f"Cost: unknown (known subtotal ${usage.cost_usd:.6f})"
    else:
        cost_line = "Cost: unknown"
    if usage.estimated_cost_usd > 0:
        cost_line += f"; estimated subtotal ${usage.estimated_cost_usd:.6f}"

    return (
        token_line,
        f"Prompt cache: {usage.cache_read_tokens} read, {usage.cache_write_tokens} written",
        cost_line,
    )


def _print_mcp_reload_errors(errors: dict[str, str]) -> None:
    for name, error in sorted(errors.items()):
        print(
            f"{safe_mcp_diagnostic(name)}: {safe_mcp_diagnostic(error)}",
            file=sys.stderr,
        )


def _mcp_reload_message(result: PluginReloadResult) -> str:
    if not result.mcp_errors:
        return "MCP configuration reloaded."
    if result.previous_mcp_runtime_preserved:
        return "MCP configuration reload failed; the previous runtime was preserved."
    return "MCP configuration reloaded with errors."


def _mcp_task_cancel_message(task: dict[str, Any]) -> str:
    server = safe_mcp_diagnostic(task["server"])
    task_id = safe_mcp_diagnostic(task["taskId"])
    if task.get("acknowledged") is True and "status" not in task:
        return f"{server}: {task_id} cancellation acknowledged"
    message = task.get("statusMessage")
    suffix = f": {safe_mcp_diagnostic(message)}" if message else ""
    return f"{server}: {task_id} {task['status']}{suffix}"


def _print_persisted_mcp_task_handles(loop: Any) -> None:
    """Show locally stored MCP task IDs without querying remote servers."""

    handles = loop.session_store.list_persisted_mcp_task_handles(loop.project_root)
    if not handles:
        print("No locally stored MCP task handles.")
        return
    print("Locally stored MCP task handles (last observed status; not queried):")
    for handle in handles:
        print(
            f"  {safe_mcp_diagnostic(handle.disposition)} "
            f"{safe_mcp_diagnostic(handle.server_name)}: "
            f"{safe_mcp_diagnostic(handle.task_id)} "
            f"{safe_mcp_diagnostic(handle.last_status)}; "
            f"tool={safe_mcp_diagnostic(handle.remote_tool_name)}; "
            f"session={safe_mcp_diagnostic(handle.session_id)}; "
            f"call={safe_mcp_diagnostic(handle.call_id)}"
        )


def _emit_config_diagnostics(config: AshConfig) -> None:
    for diagnostic in config.config_diagnostics:
        print(
            f"Warning: {terminal_safe_text(diagnostic, single_line=True)}",
            file=sys.stderr,
        )


def _load_config_or_report(
    *,
    json_output: bool = False,
    event_output: bool = False,
    require_workspace: bool = False,
    **overrides: Any,
) -> tuple[AshConfig | None, int]:
    from ash.config import AshConfig
    from ash.logging import configure_logging

    try:
        config = AshConfig.load(
            _override_source="cli",
            _override_detail="command-line option",
            **overrides,
        )
        if require_workspace:
            _require_existing_workspace(config.workspace_root)
        configure_logging(no_color=config.no_color)
        return config, 0
    except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
        return (
            None,
            _report_cli_error(
                exc,
                json_output=json_output,
                event_output=event_output,
            ),
        )


def _print_classified_error(exc: BaseException) -> None:
    """Render interactive failures through Ash's shared error taxonomy."""

    from ash.exceptions import classify_exception, format_error

    print(format_error(classify_exception(exc)), file=sys.stderr, flush=True)


def _read_default_no_confirmation(prompt: str) -> bool:
    """Read a confirmation from a terminal; a closed input is not consent."""
    try:
        return input(prompt).strip().casefold() in {"y", "yes"}
    except EOFError:
        print(file=sys.stderr)
        return False


def _report_cli_error(
    exc: BaseException,
    *,
    json_output: bool = False,
    event_output: bool = False,
) -> int:
    """Render a command failure through Ash's stable human/JSON error boundary."""

    from ash.exceptions import classify_exception, format_error

    error = classify_exception(exc)
    if event_output:
        from ash.core.events import envelope_event

        print(
            json.dumps(
                envelope_event({"type": "error", "error": error.to_dict()}),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    elif json_output:
        print(json.dumps({"error": error.to_dict()}, sort_keys=True))
    else:
        print(format_error(error), file=sys.stderr)
    return error.exit_code


def _report_session_selection_error(
    exc: KeyError | ValueError, *, json_output: bool
) -> int:
    if not json_output:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    from ash.core.session import SessionResolutionError
    from ash.exceptions import AshError, ErrorCategory

    message = (
        exc.json_message
        if isinstance(exc, SessionResolutionError)
        else "The selected session could not be read in this project."
    )
    return _report_cli_error(
        AshError(
            message,
            category=ErrorCategory.SESSION,
            remedy=(
                "Run `ash sessions list` from the same project to find a saved "
                "session, keeping the same profile and database directory."
            ),
            exit_code=2,
        ),
        json_output=True,
    )


def _require_existing_workspace(workspace_root: Path) -> None:
    if not workspace_root.is_dir():
        from ash.exceptions import AshConfigError

        raise AshConfigError(
            "The configured workspace root is not an existing directory.",
            remedy=(
                "Set ASH_WORKSPACE_ROOT or the workspace_root setting to "
                "an existing directory, or remove the override to use the current project."
            ),
            exit_code=2,
        )


def _config_overrides_from_args(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if getattr(args, "openai_server_side_compaction", None) is not None:
        overrides["openai_server_side_compaction"] = (
            args.openai_server_side_compaction
        )
    if (
        getattr(args, "mode", None) is not None
        and getattr(args, "command", "") != "diff-mode"
    ):
        overrides["safety_tier"] = args.mode
    if getattr(args, "ci", False):
        overrides.update({"no_color": True, "reduced_motion": True})
    elif "NO_COLOR" in os.environ or os.environ.get(
        "ASH_NO_COLOR", ""
    ).strip().casefold() in {"1", "true", "yes", "on"}:
        overrides["no_color"] = True
    if getattr(args, "no_discovered_skills", False):
        overrides["exclude_discovered_skills"] = True
    if getattr(args, "db_directory", None) is not None:
        overrides["db_directory"] = args.db_directory
    if (
        getattr(args, "prompt", None) is not None
        and getattr(args, "max_turn_iterations", None) is not None
    ):
        overrides["max_turn_iterations"] = args.max_turn_iterations
    if getattr(args, "command", "") == "diff-mode" and getattr(args, "mode", None):
        overrides["approval_diff_mode"] = args.mode
    return overrides


def _parse_model_string(model: str) -> tuple[str, str]:
    from ash.providers.registry import parse_model_string

    return parse_model_string(model)


def _prompt_cache_key(config: AshConfig) -> str:
    from ash.providers.registry import prompt_cache_key

    return prompt_cache_key(config)


def _build_tools(
    safety_guard: SafetyGuard,
    project_root: Path | None = None,
    *,
    sandbox_manager: Any | None = None,
    allow_project_extensions: bool = False,
    provider_factory: Any | None = None,
    agent_db_path: Path | None = None,
    allowed_web_domains: list[str] | tuple[str, ...] | None = None,
    repo_map: Any | None = None,
    runtime_config: AshConfig | None = None,
    lsp_manager: Any | None = None,
) -> dict[str, Any]:
    from ash.runtime import build_tools

    return build_tools(
        safety_guard,
        project_root,
        sandbox_manager=sandbox_manager,
        allow_project_extensions=allow_project_extensions,
        provider_factory=provider_factory,
        agent_db_path=agent_db_path,
        allowed_web_domains=allowed_web_domains,
        repo_map=repo_map,
        runtime_config=runtime_config,
        lsp_manager=lsp_manager,
    )


def _build_repo_map(config: AshConfig):
    from ash.runtime import build_repo_map

    return build_repo_map(config)


def _print_model_list(config: AshConfig) -> None:
    """Show models grouped by provider."""
    print(_render_model_list(config))


def _configured_model_catalog(config: AshConfig) -> list[str]:
    """Return configured custom and local models after built-in defaults."""

    catalog = [model for model in AVAILABLE_MODELS if "<your-model>" not in model]
    custom_providers = config.custom_providers
    if isinstance(custom_providers, dict):
        for provider_name in sorted(custom_providers, key=str.casefold):
            provider_config = custom_providers.get(provider_name)
            if not isinstance(provider_config, dict):
                continue
            models = provider_config.get("models", [])
            if not isinstance(models, list):
                continue
            for raw_model in models:
                if not isinstance(raw_model, str) or not raw_model.strip():
                    continue
                catalog.append(f"{provider_name}/{raw_model.strip()}")
    return list(dict.fromkeys(catalog))


def _model_catalog(
    config: AshConfig,
    discovered: list[str] | None = None,
) -> list[str]:
    """Merge static/configured models with a bounded live-discovery result."""

    return list(
        dict.fromkeys(
            [
                *_configured_model_catalog(config),
                *(discovered or []),
            ]
        )
    )


def _grouped_model_catalog(
    config: AshConfig,
    discovered: list[str] | None = None,
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for model_string in _model_catalog(config, discovered):
        provider, model = _parse_model_string(model_string)
        grouped.setdefault(provider, []).append(model)
    return grouped


def _render_model_list(
    config: AshConfig,
    *,
    numbered: bool = False,
    discovered: list[str] | None = None,
    include_heading: bool = True,
) -> str:
    """Render known models for interactive or machine-independent display."""
    from ash.providers.registry import configured_model_capabilities

    # Determine current provider/model
    try:
        current_provider, current_model = _parse_model_string(config.model)
    except ValueError:
        current_provider, current_model = "anthropic", config.model

    lines = ["Available models:"] if include_heading else []
    number = 0
    for prov, models in _grouped_model_catalog(config, discovered).items():
        display_provider = terminal_safe_text(prov.capitalize(), single_line=True)
        lines.append(f"\n{display_provider}:" if lines else f"{display_provider}:")
        for model in models:
            number += 1
            marker = (
                " (current)"
                if prov == current_provider and model == current_model
                else ""
            )
            capabilities = configured_model_capabilities(
                config,
                f"{prov}/{model}",
            )
            labels = [
                label
                for label, enabled in (
                    ("tools", capabilities.native_tools),
                    ("vision", capabilities.vision),
                    ("reasoning", capabilities.reasoning),
                    ("local", capabilities.local),
                )
                if enabled
            ]
            prefix = f"[{number}] " if numbered else ""
            display_model = terminal_safe_text(model, single_line=True)
            lines.append(f"  {prefix}{display_model} [{', '.join(labels)}]{marker}")
    return "\n".join(lines)


def _render_context_budget(report: Any | None) -> str:
    if report is None:
        return ""
    lines = [
        "Budget: "
        f"input={report.input_limit:,}; "
        f"response_reserve={report.completion_reserve:,}; "
        f"combined={report.maximum:,}"
    ]
    for name, item in report.slices.items():
        suffix = " truncated" if item.truncated else ""
        lines.append(f"  {name}: ~{item.used}/{item.limit}{suffix}")
    if report.fragments:
        lines.append("Sources:")
        for fragment in report.fragments:
            lines.append(
                f"  {fragment.kind}: {fragment.source} [{fragment.trust}] "
                f"sha256={fragment.content_sha256[:12]}"
            )
    return "\n".join(lines)


def _render_context_provenance(report: Any | None) -> str:
    """Render bounded per-fragment provider-input provenance."""

    if report is None:
        return "Provenance unavailable; run a turn first."
    lines = ["Provider-input provenance:"]
    for fragment in report.fragments:
        metadata = ", ".join(
            f"{terminal_safe_text(key, single_line=True)}="
            f"{terminal_safe_text(value, single_line=True)}"
            for key, value in fragment.metadata
        )
        suffix = f"; {metadata}" if metadata else ""
        lines.append(
            f"  {fragment.kind} source={fragment.source} trust={fragment.trust.value} "
            f"tokens={fragment.tokens}/{fragment.limit} "
            f"truncated={str(fragment.truncated).lower()} "
            f"sha256={fragment.content_sha256[:12]}{suffix}"
        )
    return "\n".join(lines)


def _context_diagnostics_for_session(
    session_store: Any, session_id: str
) -> dict[str, Any]:
    """Combine a bounded event tail with exact durable state for its latest request."""

    from ash.core.activity import summarize_context_diagnostics

    records = session_store.list_recent_runtime_events(session_id, limit=300)
    diagnostics = summarize_context_diagnostics(records, session_id=session_id)
    request = diagnostics.get("request")
    if not isinstance(request, dict) or request.get("state") != "pending":
        return diagnostics

    turn_id = request.get("turn_id")
    status: str | None = None
    if isinstance(turn_id, str) and 0 < len(turn_id) <= 64:
        try:
            status = session_store.turn_journal_status(session_id, turn_id)
        except Exception:  # noqa: BLE001 - diagnosis stays non-critical
            status = None
    request["state"] = {
        "started": "pending",
        "interrupted": "interrupted",
        "completed": "missing",
    }.get(status or "", "unknown")
    return diagnostics


def _render_context_assembly_details(assembly: dict[str, Any]) -> list[str]:
    """Describe only numeric measurements belonging to this exact assembly."""
    lines: list[str] = []
    limit_values = tuple(
        assembly.get(field)
        for field in ("combined_limit", "response_limit", "input_limit")
    )
    if all(type(value) is int for value in limit_values):
        combined_limit, response_limit, input_limit = limit_values
        lines.append(
            f"  local context limits: combined={combined_limit:,}; "
            f"response reserve={response_limit:,}; input={input_limit:,} tokens"
        )
    component_fields = (
        "message_estimate_tokens",
        "serialized_message_tokens",
        "native_tool_schema_tokens",
        "image_count",
        "image_estimate_tokens",
        "opaque_transport_estimate_tokens",
        "assistant_text_chars",
        "assistant_tool_call_argument_chars",
        "serialized_tool_result_chars",
        "unattributed_tool_call_arguments",
        "non_string_tool_result_messages",
    )
    component_values = {field: assembly.get(field) for field in component_fields}
    if all(type(value) is int for value in component_values.values()):
        opaque_enabled = assembly.get("opaque_transport_estimate_enabled")
        opaque_mode = (
            "enabled" if opaque_enabled is True
            else "disabled" if opaque_enabled is False
            else "unknown"
        )
        lines.append(
            "  local input estimate: "
            f"message={component_values['message_estimate_tokens']:,} tokens "
            f"(serialized={component_values['serialized_message_tokens']:,}; "
            f"images={component_values['image_count']:,}/"
            f"{component_values['image_estimate_tokens']:,}; "
            f"opaque transport ({opaque_mode})="
            f"{component_values['opaque_transport_estimate_tokens']:,}); "
            "native tool schemas="
            f"{component_values['native_tool_schema_tokens']:,} tokens"
        )
        lines.append(
            "  included message text: assistant="
            f"{component_values['assistant_text_chars']:,} chars; "
            "tool-call arguments="
            f"{component_values['assistant_tool_call_argument_chars']:,}; "
            "serialized tool results="
            f"{component_values['serialized_tool_result_chars']:,}"
        )
        lines.append(
            "  unattributed tool arguments/non-string results: "
            f"{component_values['unattributed_tool_call_arguments']:,}/"
            f"{component_values['non_string_tool_result_messages']:,}"
        )
        lines.append(
            "  image and opaque estimates are included in message tokens; "
            "provider capacity remains unverified"
        )
        lines.append(
            "  serialized estimate counts cleaned JSON messages, including "
            "their envelope; image and eligible opaque payload bytes are "
            "excluded"
        )
        lines.append(
            "  formula: current = message estimate + native schemas; "
            "section counts are attribution views, not extra input"
        )
    else:
        lines.append("  local input attribution: unavailable in this stored event")
    omitted = assembly.get("deferred_catalog_omitted_count")
    prior_schema = assembly.get("original_tool_schema_tokens")
    native_schema = assembly.get("native_tool_schema_tokens")
    if all(type(value) is int for value in (omitted, prior_schema, native_schema)):
        lines.append(
            f"  deferred {omitted:,} previously discovered optional tools at admission; "
            f"native schema estimate {prior_schema:,} -> {native_schema:,} tokens"
        )
    return lines


def _render_context_diagnostics(diagnostics: dict[str, Any]) -> str:
    """Render bounded, session-specific request evidence for `/context`."""

    lines: list[str] = []
    assembly = diagnostics.get("assembly")
    if isinstance(assembly, dict):
        current = assembly.get("current")
        maximum = assembly.get("maximum")
        if type(current) is int and type(maximum) is int:
            lines.append(
                f"Last recorded request assembly: ~{current:,}/{maximum:,} "
                "estimated input tokens"
            )
        else:
            lines.append("Last recorded request assembly: estimate unavailable")
        lines.append(
            "  estimator route="
            f"{assembly.get('estimator_route') or 'unknown'}; count mode="
            f"{assembly.get('estimator_count_mode') or 'unknown'}; "
            f"context_id={assembly.get('context_id') or 'unknown'}"
        )
        lines.extend(_render_context_assembly_details(assembly))
    else:
        lines.append("Last recorded request assembly: unavailable")

    request = diagnostics.get("request")
    if isinstance(request, dict):
        state = request.get("state") or "missing"
        usage_source = request.get("usage_source") or "unavailable"
        if state == "interrupted":
            lines.append(
                "Last dispatched request attempt: turn interrupted; "
                "provider outcome=unknown; usage=unavailable"
            )
        elif state in {"missing", "unknown"}:
            lines.append(
                f"Last dispatched request attempt: {state}; "
                "provider outcome=unknown; usage=unavailable"
            )
        else:
            lines.append(
                f"Last dispatched request attempt: {state}; usage={usage_source}"
            )
        requested_completion_limit = request.get("requested_completion_limit")
        if type(requested_completion_limit) is int:
            lines.append(
                "  Local completion allowance for this call: "
                f"{requested_completion_limit:,} tokens; not a guaranteed "
                "provider-side cap or next-request input headroom"
            )
        if usage_source in {"provider", "estimated"}:
            prompt = request.get("prompt_tokens")
            completion = request.get("completion_tokens")
            if type(prompt) is int and type(completion) is int:
                lines.append(
                    f"  input={prompt:,}; completion={completion:,} tokens"
                )
                if (
                    type(requested_completion_limit) is int
                    and requested_completion_limit > 0
                    and completion > requested_completion_limit
                ):
                    label = "Provider-reported" if usage_source == "provider" else "Estimated"
                    lines.append(
                        f"  {label} completion exceeded the local allowance by "
                        f"{completion - requested_completion_limit:,} tokens."
                    )
                read = request.get("cache_read_tokens")
                written = request.get("cache_write_tokens")
                if type(read) is int and type(written) is int:
                    lines.append(
                        f"  prompt cache subsets: {read:,} read, {written:,} written"
                    )
        matched_assembly = request.get("assembly")
        if isinstance(matched_assembly, dict):
            current = matched_assembly.get("current")
            maximum = matched_assembly.get("maximum")
            if type(current) is int and type(maximum) is int:
                lines.append(
                    f"  matched local estimate: ~{current:,}/{maximum:,} input tokens"
                )
                if not isinstance(assembly, dict) or (
                    matched_assembly.get("context_id") != assembly.get("context_id")
                ):
                    lines.extend(_render_context_assembly_details(matched_assembly))
            else:
                lines.append("  matched local estimate: unavailable")
        else:
            lines.append("  matched local estimate: unavailable")
        lines.append(
            f"  route: {request.get('requested_route') or 'unknown'} -> "
            f"{request.get('effective_route') or 'unknown'} "
            f"(parity: {request.get('route_parity') or 'unknown'}); "
            f"context_id={request.get('context_id') or 'unknown'}; "
            f"operation_id={request.get('operation_id') or 'unknown'}"
        )
    else:
        lines.append("Last dispatched request attempt: unavailable")

    rejection = diagnostics.get("rejection")
    if isinstance(rejection, dict):
        cause = rejection.get("cause") or "unknown"
        required = rejection.get("required_input_tokens")
        limit = rejection.get("input_limit")
        total_required = rejection.get("required_total_input_tokens")
        total_limit = rejection.get("total_input_limit")
        native_schemas = rejection.get("native_tool_schema_tokens")
        numeric = ""
        if type(required) is int and type(limit) is int:
            if all(type(x) is int for x in (total_required, total_limit, native_schemas)):
                numeric = (
                    f"; message-only required ~{required:,}/{limit:,}; "
                    f"total input ~{total_required:,}/{total_limit:,} "
                    f"(native schemas {native_schemas:,})"
                )
            else:
                numeric = f"; required ~{required:,}, input ceiling {limit:,}"
        turn_used = rejection.get("turn_tokens_used")
        turn_limit = rejection.get("turn_token_limit")
        turn_budget = (
            f"; cumulative turn budget {turn_used:,}/{turn_limit:,}"
            if type(turn_used) is int and type(turn_limit) is int
            else ""
        )
        lines.append(
            f"Latest local stop: {cause}, scope={rejection.get('scope') or 'unknown'}, "
            f"dispatch={rejection.get('dispatch_status') or 'unknown'}"
            f"{numeric}{turn_budget}; earlier requests may have completed"
        )
        if type(total_required) is int and type(total_limit) is int:
            # Rejection fields were measured without dispatch; the raw
            # message-only limit is not a provider capacity measurement.
            serialized = rejection.get("serialized_message_tokens")
            images = rejection.get("image_estimate_tokens")
            opaque = rejection.get("opaque_transport_estimate_tokens")
            if all(type(x) is int for x in (serialized, images, opaque)):
                lines.append(
                    f"  rejected message estimate: serialized={serialized:,}; "
                    f"images={images:,}; opaque transport={opaque:,} tokens"
                )
            args = rejection.get("assistant_tool_call_argument_chars")
            results = rejection.get("serialized_tool_result_chars")
            if type(args) is int and type(results) is int:
                lines.append(
                    f"  rejected message tool-call arguments={args:,} chars; "
                    f"serialized tool results={results:,} chars"
                )
        lines.append(
            "  protected current turn="
            f"{rejection.get('protected_current_turn')}; opaque replay preserved="
            f"{rejection.get('opaque_provider_replay_state_preserved')}; "
            f"context_id={rejection.get('context_id') or 'unknown'}"
        )
    else:
        lines.append("Latest local stop: none retained")

    turn_usage = diagnostics.get("turn_usage")
    if isinstance(turn_usage, dict):
        prompt = turn_usage.get("prompt_tokens")
        completion = turn_usage.get("completion_tokens")
        if type(prompt) is int and type(completion) is int:
            lines.append(
                f"Last persisted turn cumulative usage ({turn_usage.get('usage_source') or 'unknown'}): "
                f"{prompt:,} prompt, {completion:,} completion tokens"
            )
            read = turn_usage.get("cache_read_tokens")
            written = turn_usage.get("cache_write_tokens")
            if type(read) is int and type(written) is int:
                hit_rate = turn_usage.get("cache_hit_rate")
                hit_text = (
                    f" ({hit_rate:.1%} hit)"
                    if type(hit_rate) in {int, float}
                    else ""
                )
                lines.append(
                    f"  prompt cache subsets: {read:,} read, {written:,} written"
                    f"{hit_text}"
                )
    else:
        lines.append("Last persisted turn cumulative usage: unavailable")
    return "\n".join(lines)


def _render_memory_hit(hit: Any) -> str:
    """Render one project-memory hit without trusting workspace terminal text."""

    path = terminal_safe_text(str(hit.file_path), single_line=True)
    content = terminal_safe_text(str(hit.content)[:300], single_line=True)
    return f"{float(hit.score):.3f} {path}: {content}"


def _render_model_capabilities(model_string: str, config: AshConfig | None = None) -> str:
    """Render one model's capability and budget metadata without network I/O."""

    if config is None:
        from ash.providers.capabilities import infer_capabilities

        provider, model_name = _parse_model_string(model_string)
        capabilities = infer_capabilities(provider, model_name)
    else:
        from ash.providers.registry import configured_model_capabilities

        capabilities = configured_model_capabilities(config, model_string)
    labels = [
        label
        for label, enabled in (
            ("tools", capabilities.native_tools),
            ("vision", capabilities.vision),
            ("reasoning", capabilities.reasoning),
            ("local", capabilities.local),
        )
        if enabled
    ]
    budgets: list[str] = []
    if capabilities.context_window is not None:
        budgets.append(f"context {capabilities.context_window:,}")
    if capabilities.max_input_tokens is not None:
        budgets.append(f"input {capabilities.max_input_tokens:,}")
    if capabilities.max_output_tokens is not None:
        budgets.append(f"output {capabilities.max_output_tokens:,}")
    suffix = f"; {'; '.join(budgets)}" if budgets else ""
    display_model = terminal_safe_text(model_string, single_line=True)
    return f"{display_model}: [{', '.join(labels) or 'unknown'}]{suffix}"


def _provider_has_dynamic_capability_evidence(provider: Any) -> bool:
    """Return whether this provider or a nested failover child was dynamically probed."""

    if getattr(provider, "_dynamic_capabilities", None) is not None:
        return True
    nested = getattr(provider, "providers", None)
    if not isinstance(nested, list):
        return False
    return any(_provider_has_dynamic_capability_evidence(item) for item in nested)


def _render_runtime_capabilities(loop: AshLoop, config: AshConfig) -> str:
    """Render the active provider/model's negotiated capability manifest."""

    provider = loop.provider
    capabilities = provider.capabilities
    model = (
        f"{getattr(provider, 'provider_family', config.provider)}/{provider.model_name}"
    )
    display_model = terminal_safe_text(model, single_line=True)
    lines = [
        f"Runtime capabilities for {display_model}:",
        "  source: dynamic manifest"
        if _provider_has_dynamic_capability_evidence(provider)
        else "  source: static/default registry",
        f"  tools={str(capabilities.native_tools).lower()}",
        f"  vision={str(capabilities.vision).lower()}",
        f"  reasoning={str(capabilities.reasoning).lower()}",
        f"  local={str(capabilities.local).lower()}",
    ]
    if capabilities.context_window is not None:
        lines.append(f"  context_window={capabilities.context_window:,}")
    if capabilities.max_input_tokens is not None:
        lines.append(f"  max_input_tokens={capabilities.max_input_tokens:,}")
    if capabilities.max_output_tokens is not None:
        lines.append(f"  max_output_tokens={capabilities.max_output_tokens:,}")
    return "\n".join(lines)


async def _refresh_runtime_capabilities(loop: AshLoop, config: AshConfig) -> str:
    """Re-probe dynamic local-model capabilities and render the new manifest."""

    provider = loop.provider
    detect = getattr(provider, "detect_capabilities", None)
    if not callable(detect):
        return (
            _render_runtime_capabilities(loop, config)
            + "\n  refresh=unsupported for this provider"
        )
    try:
        try:
            await detect(refresh=True)
        except TypeError as exc:
            if "refresh" not in str(exc):
                raise
            setattr(provider, "_dynamic_capabilities", None)
            await detect()
    except Exception as exc:  # noqa: BLE001 - refresh must not break the REPL
        error = terminal_safe_text(str(exc), single_line=True)
        return (
            _render_runtime_capabilities(loop, config)
            + f"\n  refresh failed: {type(exc).__name__}: {error}"
        )
    refreshed = _render_runtime_capabilities(loop, config)
    return refreshed + "\n  source refreshed"


async def _discover_live_model_catalog(config: AshConfig) -> list[str]:
    """Probe the selected provider's live catalog with a short timeout."""

    from ash.commands.providers import verify_provider_catalog

    verification = await verify_provider_catalog(config)
    prefix = verification.connection.provider
    return [
        f"{prefix}/{model}"
        for model in verification.models
        if isinstance(model, str) and model
    ]


def render_model_catalog_refresh(
    config: AshConfig,
    discovered: list[str],
    *,
    error: str | None = None,
) -> str:
    """Render static plus newly discovered catalogs with explicit provenance."""

    lines = ["Available models:"]
    if error:
        safe_error = terminal_safe_text(error, single_line=True)
        lines.append(f"Live discovery unavailable: {safe_error}")
    if discovered:
        lines.append("\nLive:")
        current = config.model
        for model in sorted(set(discovered)):
            marker = " (current)" if model == current else ""
            display_model = terminal_safe_text(model, single_line=True)
            lines.append(f"  {display_model}{marker}")
        if current.startswith("bedrock/"):
            lines.append(
                "  Bedrock entries are discovery candidates; use ash providers test "
                "to verify Runtime Chat Completions compatibility."
            )
    lines.extend(["", _render_model_list(config, include_heading=False)])
    return "\n".join(lines)


def _sync_repl_model_config(config: AshConfig, loop: AshLoop) -> None:
    """Mirror the loop's active requested route into the REPL view config."""

    runtime_config = getattr(loop, "_config", None)
    if runtime_config is None:
        return
    config.model = runtime_config.model
    config.fallback_models = list(runtime_config.fallback_models)


async def _interactive_model_picker(
    config: AshConfig,
    loop: AshLoop,
    prompt_input: Any,
    write_output: Any,
    *,
    discovered: list[str] | None = None,
) -> Literal["input-closed"] | None:
    """Switch within the active provider, reporting EOF on the linear chooser."""
    active_provider, _active_model = _parse_model_string(config.model)
    catalog = [
        model
        for model in _model_catalog(config, discovered or [])
        if _parse_model_string(model)[0] == active_provider
    ]
    if config.model not in catalog:
        catalog.insert(0, config.model)
    catalog = list(dict.fromkeys(catalog))

    use_prompt_surface = bool(
        getattr(prompt_input, "supports_full_screen_ui", False)
    )
    if use_prompt_surface:
        from ash.ui.picker import FilterPicker, PickerInterrupted, PickerOption

        def picker_options(models: list[str]) -> list[PickerOption]:
            return [
                PickerOption(
                    value=model,
                    label=_parse_model_string(model)[1],
                    description=_render_model_capabilities(model, config),
                    state="current" if model == config.model else "",
                )
                for model in models
            ]

        picker = FilterPicker(
            f"Switch model · {active_provider}",
            picker_options(catalog),
            current_value=config.model,
            hint="type to filter · refreshing live catalog…",
            theme=config.theme,
            no_color=config.no_color,
        )

        async def refresh_picker() -> None:
            try:
                live_models = await _discover_live_model_catalog(config)
            except Exception:  # noqa: BLE001 - picker remains usable with cached choices
                picker.set_hint("type to filter · live catalog unavailable")
                return
            live_for_provider = [
                model
                for model in live_models
                if _parse_model_string(model)[0] == active_provider
            ]
            if live_for_provider:
                # A partial live catalog must not remove the row the user
                # is about to accept from the configured/cached choices.
                refreshed = list(
                    dict.fromkeys([config.model, *live_for_provider, *catalog])
                )
                picker.set_options(picker_options(refreshed))
                picker.set_hint(
                    f"type to filter · {len(live_for_provider)} live model"
                    + ("s" if len(live_for_provider) != 1 else "")
                )
            else:
                picker.set_hint("type to filter · no live models returned")

        refresh_task = asyncio.create_task(refresh_picker())
        try:
            pick = getattr(prompt_input, "pick", None)
            if callable(pick):
                model_str = await pick(picker)
            else:
                model_str = await picker.run_async()
        finally:
            if not refresh_task.done():
                refresh_task.cancel()
                try:
                    await refresh_task
                except asyncio.CancelledError:
                    pass
        if model_str is None or isinstance(model_str, PickerInterrupted):
            return None
    else:
        lines = [f"Available {active_provider} models:"]
        for index, model in enumerate(catalog, 1):
            marker = " (current)" if model == config.model else ""
            lines.append(
                f"  [{index}] "
                f"{terminal_safe_text(_parse_model_string(model)[1], single_line=True)}"
                f"{marker}"
            )
        write_output("\n".join(lines))
        try:
            entered = await prompt_input.read("Pick a number (or 'c' to cancel)> ")
        except EOFError:
            return "input-closed"
        choice = entered.strip()
        if choice.lower() == "c":
            return None
        try:
            number = int(choice)
            if not 1 <= number <= len(catalog):
                raise ValueError("selection outside catalog")
            model_str = catalog[number - 1]
        except ValueError:
            write_output("Invalid selection.", file=sys.stderr)
            return None

    was_current = model_str == config.model
    try:
        loop.switch_model(model_str)
        _sync_repl_model_config(config, loop)
        safe_model = terminal_safe_text(model_str, single_line=True)
        if was_current:
            write_output(f"Model route refreshed: {safe_model}.")
        else:
            write_output(
                "Switched to "
                + safe_model
                + " for this session only. "
                "Run 'ash setup model' to save a default model."
            )
    except Exception as exc:
        from ash.exceptions import classify_exception, format_error

        write_output(format_error(classify_exception(exc)), file=sys.stderr)
    return None


def _render_browser_runtime_status(status: dict[str, Any]) -> str:
    backend = str(status.get("backend") or "unavailable")
    started = "started" if bool(status.get("started")) else "not started"
    if backend == "cdp":
        endpoint = terminal_safe_text(
            str(status.get("cdp_url") or ""),
            single_line=True,
        )
        reuse = "enabled" if bool(status.get("reuse_storage_state")) else "disabled"
        storage_domains = [
            terminal_safe_text(str(item), single_line=True)
            for item in status.get("storage_state_domains", [])
        ]
        return "\n".join(
            (
                "Browser backend: attached via CDP",
                f"Endpoint: {endpoint}",
                f"Storage-state reuse: {reuse}",
                (
                    "Storage-state domains: " + ", ".join(storage_domains)
                    if storage_domains
                    else "Storage-state domains: none"
                ),
                "Context: Ash-owned isolated context",
                f"Session: {started}",
                "Control policy: loopback-only CDP; page traffic uses Ash network policy",
            )
        )
    if backend == "managed":
        profile = terminal_safe_text(
            str(status.get("profile") or "ephemeral"),
            single_line=True,
        )
        return "\n".join(
            (
                "Browser backend: managed Chromium",
                f"Profile: {profile}",
                f"Session: {started}",
                "Page traffic: Ash network policy",
            )
        )
    return "Browser backend: unavailable"


async def _handle_browser_command(
    loop: "AshLoop",
    config: "AshConfig",
    arguments: list[str],
) -> str:
    action = arguments[0].casefold() if arguments else "status"
    if action == "status":
        if len(arguments) != 1 and arguments:
            raise ValueError(BROWSER_COMMAND_USAGE)
        return _render_browser_runtime_status(loop.browser_runtime_status())
    if action == "disconnect":
        if len(arguments) != 1:
            raise ValueError(BROWSER_COMMAND_USAGE)
        status = await loop.configure_browser_runtime(cdp_url=None)
        return _render_browser_runtime_status(status)
    if action == "reset-profile":
        if len(arguments) != 1:
            raise ValueError(BROWSER_COMMAND_USAGE)
        status = await loop.reset_browser_profile()
        result = (
            "Ash browser profile cleared."
            if bool(status.get("profile_reset"))
            else "Ash browser profile was already empty."
        )
        return result + "\n" + _render_browser_runtime_status(status)
    if action == "inspect":
        if len(arguments) > 2:
            raise ValueError(BROWSER_COMMAND_USAGE)
        from ash.tools.browser import inspect_cdp_source

        target = (
            arguments[1]
            if len(arguments) == 2
            else config.browser_cdp_url or DEFAULT_BROWSER_CDP_URL
        )
        inventory = await inspect_cdp_source(
            target,
            timeout_seconds=config.browser_timeout_seconds,
        )
        lines = [
            "CDP source browser (read-only inspection)",
            "Endpoint: "
            + terminal_safe_text(str(inventory["endpoint"]), single_line=True),
        ]
        contexts = inventory["contexts"]
        if not contexts:
            lines.append("Contexts: none")
        for context in contexts:
            index = int(context["index"])
            tabs = list(context["tabs"])
            lines.append(f"Context {index}: {len(tabs)} visible tab(s)")
            for tab_index, tab in enumerate(tabs, 1):
                title = terminal_safe_text(str(tab["title"]), single_line=True)
                url = terminal_safe_text(str(tab["url"]), single_line=True)
                lines.append(f"  [{tab_index}] {title} — {url}")
            if context.get("tabs_truncated"):
                lines.append("  … additional tabs omitted")
        if inventory.get("contexts_truncated"):
            lines.append("… additional contexts omitted")
        lines.append(
            "Ash will not control these tabs directly; --reuse-storage-state "
            "copies bounded state only for user-owned allowed_web_domains into "
            "an isolated Ash context."
        )
        return "\n".join(lines)
    if action != "connect":
        raise ValueError(BROWSER_COMMAND_USAGE)

    cdp_url = ""
    reuse_storage_state = False
    index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--reuse-storage-state":
            reuse_storage_state = True
            index += 1
            continue
        if argument.startswith("-") or cdp_url:
            raise ValueError(BROWSER_COMMAND_USAGE)
        cdp_url = argument
        index += 1
    target = cdp_url or config.browser_cdp_url or DEFAULT_BROWSER_CDP_URL
    if reuse_storage_state and not getattr(config, "allowed_web_domains", []):
        raise ValueError(
            "--reuse-storage-state requires non-empty user-owned "
            "allowed_web_domains so authentication state has an explicit scope"
        )
    status = await loop.configure_browser_runtime(
        cdp_url=target,
        reuse_storage_state=reuse_storage_state,
    )
    return _render_browser_runtime_status(status)


class _SavedRecoveryAttention(TypedDict):
    needs_attention: bool
    interrupted_turns: int
    unknown_calls: int
    unresolved_files: int


def _saved_recovery_attention(
    store: SessionStore, session_id: str,
) -> _SavedRecoveryAttention | None:
    """Summarize saved reports without rerunning recovery or showing their details."""

    from ash.core.session import SessionStorageError

    interrupted_turns = unknown_calls = unresolved_files = 0
    for report in store.interrupted_recovery_reports(session_id):
        if report.get("status") != "needs_attention":
            continue
        unknown = report.get("unknown_calls")
        unresolved = report.get("unresolved_files")
        if not isinstance(unknown, list) or not isinstance(unresolved, list):
            raise SessionStorageError("saved recovery report has invalid attention fields")
        interrupted_turns += 1
        unknown_calls += len(unknown)
        unresolved_files += len(unresolved)

    if not interrupted_turns:
        return None
    return {
        "needs_attention": True,
        "interrupted_turns": interrupted_turns,
        "unknown_calls": unknown_calls,
        "unresolved_files": unresolved_files,
    }


async def _repl(loop: AshLoop, config: AshConfig, sandbox_manager: Any) -> int:
    from sqlite3 import Error as SQLiteError

    from ash.core.session import SessionRuntimeBusyError, SessionStorageError
    from ash.providers.base import ClosedProviderCandidateRejection
    from ash.ui.terminal import TerminalUI
    from ash.commands.custom_commands import CommandSource, CustomCommandCatalog
    from ash.commands.slash import COMMANDS, SlashCommand, parse_slash_command, render_help
    from ash.safety.trust import is_workspace_trusted
    from ash.ui.prompt import PromptInput
    from ash.ui.status import StatusFields, StatusLine
    from ash.ui.turn_input import InteractiveTurnController
    from ash.ui.output import ReplPrinter
    from ash.ui.notifications import TerminalNotifier
    from ash.ui.help_overlay import show_help_overlay

    _sync_repl_model_config(config, loop)
    command_roots = [(Path.home() / ".ash" / "commands", "user")]
    plugin_roots = [(Path.home() / ".ash" / "plugins", "user")]
    if is_workspace_trusted(loop.project_root):
        command_roots.append((loop.project_root / ".ash" / "commands", "project"))
        plugin_roots.append((loop.project_root / ".ash" / "plugins", "project"))
    from ash.plugins.state import load_extension_state
    from ash.plugins.registry import PluginCatalog

    active_plugins = PluginCatalog(
        tuple(plugin_roots),
        disabled_plugins=load_extension_state().disabled_plugins,
    ).discover()
    command_sources: list[tuple[Path, str] | CommandSource] = list(command_roots)
    command_sources.extend(
        CommandSource(
            paths=plugin.command_paths(),
            source=f"plugin:{plugin.manifest.name}",
            namespace=plugin.manifest.name,
        )
        for plugin in active_plugins
    )
    custom_commands = CustomCommandCatalog(tuple(command_sources))
    discovered_commands = custom_commands.discover()

    status_line = StatusLine(loop, config, sandbox_manager)

    def prompt_status() -> str | StatusFields:
        notice = getattr(loop.ui, "prompt_status_notice", lambda: None)()
        return notice or status_line.snapshot()

    thinking_provider = getattr(
        loop.ui,
        "prompt_thinking_view",
        lambda _width: (0, ""),
    )
    dock_provider = getattr(loop.ui, "prompt_dock_view", None)

    prompt_input = PromptInput(
        status_provider=prompt_status,
        context_provider=status_line.context_usage,
        thinking_provider=thinking_provider,
        dock_provider=dock_provider,
        extra_commands={
            command.name: command.description for command in discovered_commands
        },
        model_choices=_model_catalog(config),
        input_mode=config.input_mode,
        keybindings=config.keybindings,
        workspace_root=loop.project_root,
        theme=config.theme,
        no_color=config.no_color,
        transcript=getattr(loop.ui, "transcript", None),
        repo_map=getattr(loop, "repo_map", None),
        mcp_runtime=getattr(loop, "_mcp_runtime", None),
        screen_reader_mode=config.screen_reader_mode,
        reduced_motion=bool(getattr(config, "reduced_motion", False)),
    )
    has_live_surface = bool(getattr(prompt_input, "supports_live_surface", False))
    if not isinstance(loop.ui, TerminalUI):
        raise TypeError("interactive REPL requires TerminalUI")
    terminal_ui = loop.ui
    bind_prompt_surface = getattr(loop.ui, "bind_prompt_surface", None)
    if callable(bind_prompt_surface) and has_live_surface:
        bind_prompt_surface(
            prompt_input.invalidate,
            prompt_input.write_terminal,
            prompt_input.aclose,
        )
        prompt_input.set_effort_provider(
            lambda: tuple(
                loop.provider.capabilities.reasoning_effort.supported
                if loop.provider.capabilities.reasoning_effort is not None
                else ()
            )
        )
    loop.ui.load_session_transcript(loop.current_session)
    print = ReplPrinter(  # noqa: A001
        loop.ui.write_output
        if has_live_surface
        else None
    )

    def transition_feedback(text: str) -> None:
        set_notice = getattr(loop.ui, "set_prompt_notice", None)
        if has_live_surface and callable(set_notice):
            set_notice(text)
        else:
            print(text, flush=True)

    def show_recovery_status() -> None:
        summary = getattr(loop, "recovery_summary", None)
        if summary is not None and getattr(loop, "recovered_turns", False):
            terminal_ui.write_status(
                "Recovered "
                f"{summary.interrupted_turns} interrupted turn(s): "
                f"{summary.compensated_calls} tool call(s) compensated; "
                f"{len(summary.unknown_calls)} unknown tool outcome(s); "
                f"{len(summary.unresolved_files)} unresolved file(s).",
                error=summary.needs_attention,
            )
            if summary.needs_attention:
                terminal_ui.write_status(
                    "Run /recovery to inspect unresolved files and ambiguous external "
                    "outcomes before retrying side effects.",
                    error=True,
                )
                return

        session = loop.current_session
        if session is None:
            return
        try:
            attention = _saved_recovery_attention(loop.session_store, session.session_id)
        except (SessionStorageError, SQLiteError):
            terminal_ui.write_status(
                "Saved recovery reports are unavailable. Before retrying side "
                "effects, check /recovery.",
                error=True,
            )
            return
        if attention is not None:
            terminal_ui.write_status(
                "Saved recovery needs attention: "
                f"{attention['unknown_calls']} unknown tool outcome(s); "
                f"{attention['unresolved_files']} unresolved file(s). "
                "Run /recovery before retrying side effects.",
                error=True,
            )

    show_recovery_status()

    def _print_classified_error(exc: BaseException) -> None:
        """Route interactive classified failures through the active UI surface."""

        from ash.exceptions import classify_exception, format_error

        print(
            format_error(classify_exception(exc)),
            file=sys.stderr,
            flush=True,
        )

    turn_controller = InteractiveTurnController(
        loop,
        prompt_input,
        loop.ui,
        write_status=loop.ui.write_status,
        notifier=TerminalNotifier(
            config.notification_method,
            events=config.notification_events,
        ),
        notification_include_preview=config.notification_include_preview,
    )
    interactions = getattr(loop, "_mcp_interactions", None)
    if interactions is not None:
        interactions.sampling_review = turn_controller.review_mcp_sampling
        interactions.elicitation_callback = turn_controller.request_mcp_elicitation
    live_model_catalogs: dict[str, list[str]] = {}

    async def reload_plugin_components() -> PluginReloadResult:
        nonlocal custom_commands, discovered_commands

        from ash.hooks.config import HookConfigSource, load_command_hooks
        from ash.mcp.server import MCPConfigSource, load_mcp_server_sources
        from ash.plugins.agents import AgentCatalog, AgentSource
        from ash.plugins.skills import (
            ActivateSkillTool,
            ListSkillsTool,
            ReadSkillResourceTool,
            SkillCatalog,
        )
        from ash.plugins.runtime import build_plugin_runtime_tools
        from ash.tools.agent import SpawnAgentTool

        trusted = is_workspace_trusted(loop.project_root)
        refreshed_plugin_roots = [(Path.home() / ".ash" / "plugins", "user")]
        refreshed_command_roots = [(Path.home() / ".ash" / "commands", "user")]
        if trusted:
            refreshed_plugin_roots.append(
                (loop.project_root / ".ash" / "plugins", "project")
            )
            refreshed_command_roots.append(
                (loop.project_root / ".ash" / "commands", "project")
            )
        plugin_catalog = PluginCatalog(
            tuple(refreshed_plugin_roots),
            disabled_plugins=load_extension_state().disabled_plugins,
        )
        plugins = plugin_catalog.discover()
        if plugin_catalog.errors:
            raise ValueError(next(iter(plugin_catalog.errors.values())))

        refreshed_command_sources: list[tuple[Path, str] | CommandSource] = list(
            refreshed_command_roots
        )
        refreshed_command_sources.extend(
            CommandSource(
                paths=plugin.command_paths(),
                source=f"plugin:{plugin.manifest.name}",
                namespace=plugin.manifest.name,
            )
            for plugin in plugins
        )
        next_commands = CustomCommandCatalog(tuple(refreshed_command_sources))
        next_discovered_commands = next_commands.discover()
        if next_commands.errors:
            raise ValueError(next(iter(next_commands.errors.values())))

        agent_sources: list[Path | AgentSource] = [Path.home() / ".ash" / "agents"]
        if trusted:
            agent_sources.append(loop.project_root / ".ash" / "agents")
        agent_sources.extend(
            AgentSource(plugin.agent_paths(), plugin.manifest.name)
            for plugin in plugins
        )
        next_skills = SkillCatalog.for_session(
            loop.project_root,
            include_project=trusted,
            plugins=plugins,
            excluded=loop.exclude_discovered_skills,
        )
        discovered_skills = next_skills.discover()
        if next_skills.errors:
            raise ValueError(next(iter(next_skills.errors.values())))
        next_agents = AgentCatalog(tuple(agent_sources))
        discovered_agents = next_agents.discover()
        if next_agents.errors:
            raise ValueError(next(iter(next_agents.errors.values())))

        project_hook_environment = (("ASH_PROJECT_ROOT", str(loop.project_root)),)
        hook_sources: list[Path | HookConfigSource] = [
            HookConfigSource(
                Path.home() / ".ash" / "hooks.json",
                cwd=loop.project_root,
                environment=project_hook_environment,
                trusted_root=Path.home(),
            )
        ]
        if trusted:
            hook_sources.append(
                HookConfigSource(
                    loop.project_root / ".ash" / "hooks.json",
                    cwd=loop.project_root,
                    environment=project_hook_environment,
                    trusted_root=loop.project_root,
                )
            )
        hook_sources.extend(
            HookConfigSource(
                path,
                cwd=plugin.root,
                environment=(("ASH_PLUGIN_ROOT", str(plugin.root)),),
                trusted_root=plugin.root,
            )
            for plugin in plugins
            for path in plugin.hook_paths()
        )
        next_hooks = load_command_hooks(hook_sources)

        mcp_sources: list[MCPConfigSource] = []
        if trusted:
            mcp_sources.append(MCPConfigSource(loop.project_root / ".mcp.json"))
        mcp_sources.extend(
            MCPConfigSource(
                path,
                namespace=plugin.manifest.name,
                cwd=plugin.root,
                environment=(("ASH_PLUGIN_ROOT", str(plugin.root)),),
            )
            for plugin in plugins
            for path in plugin.mcp_paths()
        )
        next_mcp = load_mcp_server_sources(mcp_sources)
        next_plugin_tools = build_plugin_runtime_tools(
            plugins,
            loop.safety_guard,
            backend_preference=config.sandbox_backend,
            docker_image=config.sandbox_docker_image,
            docker_memory_mb=config.sandbox_docker_memory_mb,
            docker_cpus=config.sandbox_docker_cpus,
            allow_unisolated=config.allow_unsafe_plugin_runtime,
        )

        list_skills_tool = loop.tools.get("list_skills")
        activate_skill_tool = loop.tools.get("activate_skill")
        read_skill_resource_tool = loop.tools.get("read_skill_resource")
        if (
            not isinstance(list_skills_tool, ListSkillsTool)
            or not isinstance(activate_skill_tool, ActivateSkillTool)
            or not isinstance(read_skill_resource_tool, ReadSkillResourceTool)
        ):
            raise RuntimeError("skill tools are unavailable")
        spawn_tool = loop.tools.get("spawn_agent")
        next_hooks.set_event_sink(loop._emit_event)
        await loop.reload_plugin_runtime_tools(next_plugin_tools)
        previous_mcp_runtime = loop._mcp_runtime
        try:
            mcp_errors = await loop.reload_mcp_servers(next_mcp)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            mcp_errors = {"reload": safe_mcp_diagnostic(exc)}
        list_skills_tool.catalog = next_skills
        activate_skill_tool.catalog = next_skills
        read_skill_resource_tool.catalog = next_skills
        if isinstance(spawn_tool, SpawnAgentTool):
            spawn_tool.set_custom_agents(
                {agent.name: agent for agent in discovered_agents}
            )
        loop.hooks = next_hooks
        custom_commands = next_commands
        discovered_commands = next_discovered_commands
        prompt_input.set_extra_commands(
            {
                command.name: command.description
                for command in discovered_commands
            }
        )
        summary = (
            f"Reloaded {len(plugins)} plugin(s): {len(discovered_skills)} skills, "
            f"{len(discovered_agents)} agents, {len(discovered_commands)} commands, "
            f"{len(next_plugin_tools)} executable tools, "
            f"{len(hook_sources)} hook config(s), {len(next_mcp)} MCP server(s)."
        )
        return PluginReloadResult(
            summary=summary,
            mcp_errors=dict(mcp_errors),
            previous_mcp_runtime_preserved=(
                bool(mcp_errors) and loop._mcp_runtime is previous_mcp_runtime
            ),
        )

    if not has_live_surface:
        print(
            "ASH · type /help for commands",
            flush=True,
        )
    no_argument_commands = frozenset(
        {
            "exit",
            "status",
            "recovery",
            "cancel",
            "new",
            "undo",
            "compact",
            "reload-plugins",
            "hooks",
            "commands",
            "sandbox",
            "doctor",
        }
    )
    while True:
        try:
            submitted_input = await prompt_input.read("> ")
        except (EOFError, KeyboardInterrupt, PromptInterrupted):
            print()
            return 0
        user_input = submitted_input.strip()
        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            return 0
        if user_input.startswith("!"):
            command_line = user_input[1:].strip()
            if not command_line:
                continue
            if loop.current_session is None:
                await loop.start_session()
                _sync_repl_model_config(config, loop)
            assert loop.current_session is not None
            await loop.execute_tool(
                "run_command",
                {"command_line": command_line},
            )
            continue

        expand_mentions = False
        custom_expansion = False
        try:
            parsed_command = parse_slash_command(user_input)
            expand_mentions = parsed_command is None
        except ValueError as exc:
            try:
                custom = custom_commands.parse(user_input)
            except ValueError as custom_exc:
                print(f"Error: {custom_exc}", file=sys.stderr, flush=True)
                continue
            if custom is None:
                print(f"Error: {exc}", file=sys.stderr, flush=True)
                continue
            custom_command, custom_arguments = custom
            user_input = custom_command.expand(custom_arguments)
            parsed_command = None
            expand_mentions = True
            custom_expansion = True

        if parsed_command is None and not custom_expansion:
            user_input = submitted_input

        safe_displaced_commands = {"exit", "help", "status"}
        if not (
            parsed_command is not None
            and parsed_command[0].name in safe_displaced_commands
        ):
            verify_project_root = getattr(loop, "_verify_project_root_identity", None)
            if callable(verify_project_root):
                try:
                    verify_project_root()
                except RuntimeError as exc:
                    print(f"Error: {exc}", file=sys.stderr, flush=True)
                    continue

        if parsed_command is not None:
            command, arguments = parsed_command
            invalid_arguments = (
                command.name in no_argument_commands and bool(arguments)
            ) or (
                command.name == "context"
                and arguments not in ([], ["--provenance"])
            )
            if invalid_arguments:
                print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                continue
            if command.name == "exit":
                return 0
            if command.name == "help":
                help_query = " ".join(arguments)
                builtin_names = {
                    name
                    for builtin in COMMANDS
                    for name in (builtin.name, *builtin.aliases)
                }
                help_commands = (
                    *COMMANDS,
                    *(
                        SlashCommand(
                            custom.name,
                            custom.description,
                            f"/{custom.name} [arguments]",
                        )
                        for custom in discovered_commands
                        if custom.name not in builtin_names
                    ),
                )
                if prompt_input.supports_full_screen_ui:
                    await prompt_input.suspend_for_overlay(
                        lambda: show_help_overlay(
                            commands=help_commands,
                            initial_query=help_query,
                            theme=config.theme,
                            no_color=config.no_color,
                        )
                    )
                else:
                    print(
                        render_help(
                            help_query or None,
                            commands=help_commands,
                        ),
                        flush=True,
                    )
                continue
            if command.name == "status":
                session = loop.current_session
                last_incomplete_turn = (
                    loop.session_store.latest_incomplete_turn_reason(session.session_id)
                    if session is not None
                    else None
                )
                try:
                    attention = (
                        _saved_recovery_attention(loop.session_store, session.session_id)
                        if session is not None
                        else None
                    )
                except (SessionStorageError, SQLiteError):
                    recovery_status = "unavailable (see /recovery)"
                else:
                    recovery_status = (
                        f"{attention['unknown_calls']} unknown tool(s), "
                        f"{attention['unresolved_files']} unresolved file(s)"
                        if attention is not None
                        else "none"
                    )
                goal = loop.current_goal
                capabilities = loop.provider.capabilities
                active_model = str(loop.active_model_id)
                model_lines = [
                    "Model: "
                    + terminal_safe_text(active_model, single_line=True)
                ]
                if active_model != config.model:
                    model_lines.append(
                        "Configured route: "
                        + terminal_safe_text(config.model, single_line=True)
                    )
                provider_circuit = loop.provider_circuit_breaker.snapshot(
                    loop._provider_circuit_key
                )
                session_usage = (
                    loop.session_store.get_session_usage(session.session_id)
                    if session is not None
                    else None
                )
                session_title = (
                    terminal_safe_text(
                        redact_text(session.title or "(untitled)"), single_line=True
                    )
                    if session is not None
                    else "(none)"
                )
                print(
                    "\n".join(
                        (
                            *model_lines,
                            f"Workspace: {config.workspace_root}",
                            f"Mode: {loop.safety_tier}",
                            f"Session: {session.session_id if session else '(none)'}",
                            f"Title: {session_title}",
                            *(
                                (f"Last turn stopped: {last_incomplete_turn}",)
                                if last_incomplete_turn is not None
                                else ()
                            ),
                            "Goal: "
                            + (
                                f"{goal.state.value} ({goal.goal_id[:8]})"
                                if goal is not None
                                else "none"
                            ),
                            f"Recovered interrupted turns: {loop.recovered_turns}",
                            f"Recovery attention: {recovery_status}",
                            "Capabilities: "
                            + ", ".join(
                                label
                                for label, enabled in (
                                    ("tools", capabilities.native_tools),
                                    ("vision", capabilities.vision),
                                    ("reasoning", capabilities.reasoning),
                                    ("local", capabilities.local),
                                )
                                if enabled
                            ),
                            "Fallbacks: "
                            + (
                                ", ".join(
                                    terminal_safe_text(model, single_line=True)
                                    for model in config.fallback_models
                                )
                                or "(none)"
                            ),
                            "Provider circuit: "
                            + (
                                f"open ({provider_circuit['retry_after']:.1f}s cooldown)"
                                if provider_circuit["open"]
                                else f"closed ({provider_circuit['failures']} failures)"
                            ),
                            *_session_usage_lines(session_usage),
                        ),
                    ),
                    flush=True,
                )
                continue
            if command.name == "usage":
                if arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                session = loop.current_session
                usage = (
                    loop.session_store.get_session_usage(session.session_id)
                    if session is not None
                    else None
                )
                print("\n".join(_session_usage_lines(usage)), flush=True)
                continue
            if command.name == "effort":
                if len(arguments) > 1:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                support = loop.provider.capabilities.reasoning_effort
                if support is None:
                    print(
                        "Configurable reasoning effort is unavailable for this model.",
                        flush=True,
                    )
                    continue

                selected = arguments[0].casefold() if arguments else None
                if selected is None:
                    from ash.ui.inline_surface import PromptChoice

                    default_description = (
                        f"Use the provider default ({support.default})"
                        if support.default is not None
                        else "Use the provider default"
                    )
                    options = (
                        PromptChoice(
                            "default",
                            (
                                f"Default ({support.default})"
                                if support.default is not None
                                else "Default"
                            ),
                            default_description,
                        ),
                        *(
                            PromptChoice(level, level, "Reasoning effort")
                            for level in support.supported
                        ),
                    )
                    try:
                        if prompt_input.supports_choice_ui:
                            selected = await prompt_input.choose(
                                "Reasoning effort",
                                options,
                                default_value=loop.reasoning_effort or "default",
                            )
                        else:
                            print(
                                "Reasoning effort choices: "
                                + ", ".join(("default", *support.supported)),
                                flush=True,
                            )
                            entered = (
                                await prompt_input.read("Effort (blank or c to cancel)> ")
                            ).strip().casefold()
                            selected = entered if entered and entered != "c" else None
                    except EOFError:
                        print()
                        return 0
                    except PromptInterrupted:
                        selected = None

                if selected is not None:
                    try:
                        loop.set_reasoning_effort(
                            None if selected == "default" else selected
                        )
                    except (ValueError, RuntimeError) as exc:
                        print(str(exc), file=sys.stderr, flush=True)
                    else:
                        print(
                            f"Reasoning effort set to {loop.reasoning_effort_label} "
                            "for this runtime.",
                            flush=True,
                        )
                continue
            if command.name == "settings":
                if arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                active_model = terminal_safe_text(
                    str(loop.active_model_id), single_line=True
                )
                fallbacks = ", ".join(
                    terminal_safe_text(model, single_line=True)
                    for model in config.fallback_models
                ) or "none"
                print(
                    "\n".join(
                        (
                            "Active runtime settings:",
                            f"  Model: {active_model}",
                            f"  Reasoning effort: {loop.reasoning_effort_label}",
                            f"  Fallbacks: {fallbacks}",
                            f"  Permission mode: {loop.safety_tier}",
                            f"  Input: {config.input_mode}",
                            "  Interface: terminal-native",
                            f"  Theme: {config.theme}",
                            f"  Screen reader: {'on' if config.screen_reader_mode else 'off'}",
                            f"  Reduced motion: {'on' if config.reduced_motion else 'off'}",
                            f"  Token meter: {'on' if config.show_token_meter else 'off'}",
                            f"  Notifications: {config.notification_method}",
                            f"  Sandbox: {config.sandbox_backend}",
                            f"  Memory: {config.memory_backend}",
                            "Run `ash config explain` outside the REPL for the complete "
                            "source-aware configuration.",
                        )
                    ),
                    flush=True,
                )
                continue
            if command.name == "recovery":
                from ash.commands.sessions import render_recovery_reports

                session = loop.current_session
                if session is None:
                    print("No active session.")
                    continue
                try:
                    reports = loop.session_store.interrupted_recovery_reports(
                        session.session_id
                    )
                except SessionStorageError as exc:
                    _print_classified_error(exc)
                    continue
                print(render_recovery_reports(reports), flush=True)
                continue
            if command.name == "cancel":
                print("No turn is currently running.", flush=True)
                continue
            if command.name == "retry":
                if arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                session = loop.current_session
                if session is None:
                    print("No user turn to retry.", flush=True)
                    continue
                retry_index = next(
                    (
                        index
                        for index in range(len(session.messages) - 1, -1, -1)
                        if session.messages[index].role == "user"
                        and not bool(session.messages[index].metadata.get("steering"))
                    ),
                    None,
                )
                if retry_index is None:
                    print("No user turn to retry.", flush=True)
                    continue
                retry_message = session.messages[retry_index]
                retry_metadata = dict(retry_message.metadata)
                had_images = bool(retry_metadata.get("images"))
                has_replayable_media = bool(
                    retry_metadata.get("image_blocks")
                    or retry_metadata.get("content_blocks")
                )
                if had_images and not has_replayable_media:
                    print(
                        "Cannot retry the last image turn after it was resumed from "
                        "saved history because image bytes are intentionally not "
                        "persisted. Reattach the image and resend the prompt.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue

                tool_names: set[str] = set()
                for message in session.messages[retry_index:]:
                    calls = message.metadata.get("tool_calls")
                    if message.role != "assistant" or not isinstance(calls, list):
                        continue
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        name = call.get("name")
                        if isinstance(name, str) and name:
                            tool_names.add(name)

                from ash.safety.policy import EDIT_TOOLS, READ_ONLY_TOOLS

                retry_unsafe_read_only = {
                    "activate_skill",
                    "recover_remote_agent_task",
                    "update_goal",
                }
                safe_read_only = READ_ONLY_TOOLS - retry_unsafe_read_only
                unsafe_tools = sorted(
                    tool_names - safe_read_only - EDIT_TOOLS
                )
                if unsafe_tools:
                    print(
                        "Cannot safely retry the last turn because it dispatched "
                        "non-reversible tool(s): "
                        + ", ".join(unsafe_tools)
                        + ". Use /rewind to choose an explicit transcript boundary, "
                        "then resend the request after checking external side effects.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue

                boundary = session.resident_message_offset + retry_index
                try:
                    if tool_names & EDIT_TOOLS:
                        from ash.core.checkpoints import rewind_session_with_files

                        rewound, _restored = rewind_session_with_files(
                            loop.session_store,
                            loop.safety_guard,
                            session.session_id,
                            boundary,
                        )
                    else:
                        rewound = loop.session_store.rewind_session(
                            session.session_id,
                            boundary,
                        )
                    loop.current_session = rewound
                    loop.ui.load_session_transcript(rewound)
                    response = await turn_controller.run(
                        retry_message.content,
                        user_metadata=retry_metadata or None,
                    )
                except EOFError:
                    print()
                    return 0
                except Exception as exc:  # noqa: BLE001
                    _print_classified_error(exc)
                    continue
                continue
            if command.name == "new":
                prior_session = loop.current_session
                prior_provider = loop.provider
                try:
                    session = await loop.start_session(_report_closed_candidate_rejection=True)
                except ClosedProviderCandidateRejection as exc:
                    # Only the unchanged session can keep its transcript.
                    if (
                        loop.current_session is not prior_session
                        or loop.provider is not prior_provider
                    ):
                        raise
                    _print_classified_error(exc.failure)
                    continue
                _sync_repl_model_config(config, loop)
                loop.ui.load_session_transcript(session)
                if not has_live_surface:
                    print("New chat started.", flush=True)
                continue
            if command.name == "sessions":
                if arguments[:1] == ["prune"]:
                    if len(arguments) != 2:
                        print("Usage: /sessions prune <days>", file=sys.stderr)
                        continue
                    try:
                        from ash.commands.sessions import parse_session_retention_days

                        retention_days = parse_session_retention_days(arguments[1])
                    except ValueError:
                        print("Usage: /sessions prune <days>", file=sys.stderr)
                        continue
                    deleted = loop.session_store.cleanup_sessions(
                        retention_days,
                        project_path=str(loop.project_root),
                        protected_session_id=(
                            loop.current_session.session_id
                            if loop.current_session is not None
                            else None
                        ),
                    )
                    print(f"Deleted {deleted} expired session(s).")
                    continue
                if arguments[:1] == ["search"]:
                    query = " ".join(arguments[1:]).strip()
                    if not query:
                        print("Usage: /sessions search QUERY", file=sys.stderr)
                        continue
                    from ash.commands.sessions import render_session_search_hits

                    try:
                        session_hits = loop.session_store.search_session_messages(
                            project_path=loop.project_root,
                            query=query,
                        )
                    except ValueError as exc:
                        print(f"Error: {exc}", file=sys.stderr)
                        continue
                    except SessionStorageError as exc:
                        _print_classified_error(exc)
                        continue
                    print(render_session_search_hits(session_hits), flush=True)
                    continue
                query = " ".join(arguments)
                sessions = loop.session_store.list_sessions(
                    project_path=str(loop.project_root),
                    query=query,
                )
                if not sessions:
                    print("No matching sessions.", flush=True)
                for item in sessions:
                    title = terminal_safe_text(
                        redact_text(item.title or "(untitled)"), single_line=True
                    )
                    session_id = terminal_safe_text(item.session_id, single_line=True)
                    print(
                        f"{session_id}  {title}  "
                        f"{item.message_count} messages  {item.updated_at.isoformat()}",
                        flush=True,
                    )
                continue
            if command.name == "resume":
                prior_session = loop.current_session
                prior_provider = loop.provider
                try:
                    selected_session_id: str | None
                    if arguments:
                        summary = loop.session_store.resolve_session(
                            " ".join(arguments), str(loop.project_root)
                        )
                        selected_session_id = summary.session_id
                    else:
                        if not prompt_input.supports_full_screen_ui:
                            from ash.commands.sessions import render_session_summaries

                            sessions = loop.session_store.list_sessions(
                                project_path=str(loop.project_root),
                                limit=20,
                            )
                            print(render_session_summaries(sessions), flush=True)
                            mode = (
                                "Screen-reader"
                                if config.screen_reader_mode
                                else "Limited terminal"
                            )
                            print(
                                f"{mode} mode uses linear session selection. "
                                "Use /resume <session-id-or-title>.",
                                flush=True,
                            )
                            continue
                        from ash.commands.sessions import pick_session

                        selected_session_id = await prompt_input.suspend_for_overlay(
                            lambda: pick_session(
                                loop.session_store,
                                project_path=str(loop.project_root),
                                theme=config.theme,
                                no_color=config.no_color,
                            )
                        )
                        if selected_session_id is None:
                            print("Resume cancelled.", flush=True)
                            continue
                    session = await loop.start_session(selected_session_id)
                    _sync_repl_model_config(config, loop)
                except (KeyError, ValueError) as exc:
                    _print_classified_error(exc)
                    continue
                except SessionStorageError as exc:
                    # Do not return to the prior transcript after publishing
                    # another session or provider.
                    if (
                        loop.current_session is not prior_session
                        or loop.provider is not prior_provider
                    ):
                        raise
                    _print_classified_error(exc)
                    continue
                loop.ui.load_session_transcript(session)
                transition_feedback("Resumed chat.")
                show_recovery_status()
                continue
            if command.name == "rename":
                if not arguments or loop.current_session is None:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                title = " ".join(arguments)
                try:
                    loop.session_store.rename_session(
                        loop.current_session.session_id,
                        title,
                    )
                except ValueError as exc:
                    print(
                        f"Error: {terminal_safe_text(str(exc), single_line=True)}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                except KeyError as exc:
                    _print_classified_error(exc)
                    continue
                loop.current_session.title = " ".join(title.split())
                print(
                    "Renamed session to "
                    + terminal_safe_text(
                        redact_text(loop.current_session.title), single_line=True
                    ),
                    flush=True,
                )
                continue
            if command.name == "fork":
                if loop.current_session is None:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                try:
                    count: int | None = None
                    revision: str | None = None
                    name_parts = arguments
                    if arguments == ["--task"]:
                        from ash.commands.sessions import (
                            recovery_point_label,
                            render_recovery_points,
                        )
                        from ash.ui.picker import FilterPicker, PickerOption

                        parent_id = loop.current_session.session_id
                        try:
                            revision, points = await asyncio.to_thread(
                                loop.session_store.recovery_points, parent_id,
                            )
                        except SessionStorageError as exc:
                            _print_classified_error(exc)
                            continue
                        if not points or not prompt_input.supports_full_screen_ui:
                            print(render_recovery_points(points), flush=True)
                            continue
                        picker = FilterPicker(
                            "Branch before task",
                            [
                                PickerOption(
                                    value=str(point.message_count),
                                    label=recovery_point_label(point),
                                    state=f"{point.message_count} kept",
                                    description=(
                                        "Keep the original conversation. "
                                        "Files stay at their current versions; no file restore."
                                    ),
                                )
                                for point in points
                            ],
                            hint="Recent tasks · Enter creates branch · Esc clear/back",
                            theme=config.theme, no_color=config.no_color,
                        )
                        selected_point = await prompt_input.pick(picker)
                        if not isinstance(selected_point, str):
                            continue
                        if selected_point not in {str(point.message_count) for point in points}:
                            raise ValueError("Invalid recovery point")
                        if loop.current_session.session_id != parent_id:
                            raise ValueError("Active session changed; choose a task again")
                        count = int(selected_point)
                        name_parts = []
                    elif arguments and arguments[0] == "--task":
                        print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                        continue
                    elif arguments:
                        try:
                            count = int(arguments[0])
                        except ValueError:
                            pass
                        else:
                            name_parts = arguments[1:]
                    forked = loop.session_store.fork_session(
                        loop.current_session.session_id,
                        expected_project_path=loop.project_root,
                        message_count=count,
                        branch_name=" ".join(name_parts),
                        _expected_parent_revision=revision,
                    )
                    session = await loop.start_session(forked.session_id)
                    _sync_repl_model_config(config, loop)
                except (KeyError, ValueError) as exc:
                    _print_classified_error(exc)
                    continue
                loop.ui.load_session_transcript(session)
                transition_feedback(
                    "Forked "
                    + terminal_safe_text(
                        session.branch_name or session.session_id[:8], single_line=True
                    )
                )
                continue
            if command.name == "restart-context":
                if loop.current_session is None:
                    print(
                        "No active source session is available.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                try:
                    # Recovery and handoff must share the parent session
                    # lease. A completed recovery never grants permission to
                    # replay uncertain tools; the atomic fork checks the
                    # durable tool, checkpoint and external-task journals.
                    parent_id = loop.current_session.session_id
                    lease = loop.session_store.acquire_session_runtime_lease(
                        parent_id
                    )
                    try:
                        from ash.core.checkpoints import recover_interrupted_turns
                        from ash.core.session import (
                            INTERACTIVE_CONTEXT_TASK_STOP_REASONS,
                            SessionForkConflictError,
                        )

                        selection = None
                        if not arguments:
                            selection = (
                                loop.session_store.interactive_context_restart_task(
                                    parent_id,
                                    expected_project_path=loop.project_root,
                                )
                            )
                            if selection is None:
                                latest_stop = (
                                    loop.session_store.latest_incomplete_turn_reason(
                                        parent_id
                                    )
                                )
                                if latest_stop is None:
                                    restart_status = "No incomplete turn is recorded."
                                elif (
                                    latest_stop
                                    not in INTERACTIVE_CONTEXT_TASK_STOP_REASONS
                                ):
                                    restart_status = (
                                        "The latest durable stop is "
                                        f"{latest_stop!r}, which is not eligible."
                                    )
                                elif latest_stop == "provider_replay_binding":
                                    restart_status = (
                                        "A provider replay-binding failure is "
                                        "recorded, but its exact original user "
                                        "objective is not eligible for reuse."
                                    )
                                else:
                                    restart_status = (
                                        "A protected context stop is recorded, but "
                                        "its exact original user objective is not "
                                        "eligible for reuse."
                                    )
                                print(
                                    f"{restart_status} The original objective may be missing, "
                                    "transformed, attached, redacted, truncated, "
                                    "ambiguous, or recorded by an older Ash version. "
                                    "Use /restart-context <literal handoff> to write "
                                    "a new handoff explicitly."
                                )
                                continue
                            session_store = loop.session_store
                            existing_children = (
                                session_store.find_interactive_context_restart_children(
                                    selection
                                )
                            )
                            if existing_children:
                                if len(existing_children) == 1:
                                    print(
                                        "A fresh window for this objective was already "
                                        "created. Resume it explicitly with "
                                        f"/resume {existing_children[0]}."
                                    )
                                else:
                                    print(
                                        "Multiple fresh windows for this objective "
                                        "already exist. Inspect /tree and resume the "
                                        "intended child explicitly."
                                    )
                                continue
                            print(
                                "Previous turn stopped before completion "
                                f"(durable reason: {selection.stop_reason})."
                            )
                            print(
                                "Prior user objective (exact stored text; no prior "
                                "assistant or tool content is included):"
                            )
                            print(
                                "\n".join(
                                    "Task | " + terminal_safe_text(line, single_line=True)
                                    for line in selection.objective.split("\n")
                                ),
                                flush=True,
                            )
                            print("End of prior user objective.")
                            print(
                                "Outstanding verification: inspect the current "
                                "workspace and /recovery; decide which objective "
                                "checks remain, then run needed checks through normal "
                                "approval before reporting completion."
                            )
                            try:
                                confirmation = await prompt_input.read(
                                    "Type CARRY to reconcile the parent and create "
                                    "a fresh window; anything else cancels: "
                                )
                            except EOFError:
                                print()
                                return 0
                            except (KeyboardInterrupt, PromptInterrupted):
                                print(
                                    "\nContext restart cancelled; no child was created."
                                )
                                continue
                            if confirmation.strip().casefold() != "carry":
                                print(
                                    "Context restart cancelled; no child was created."
                                )
                                continue
                            if loop.session_store.interactive_context_restart_task(
                                parent_id, expected_project_path=loop.project_root
                            ) != selection:
                                raise SessionForkConflictError(
                                    "the source task changed after review"
                                )
                        # Preview and cancellation are read-only. Only an
                        # explicitly authorized restart may reconcile prior work.
                        loop._verify_project_root_identity()
                        await loop._recover_current_session_before_turn()
                        recover_interrupted_turns(
                            loop.session_store,
                            loop.safety_guard,
                            parent_id,
                            include_quiescent_interrupted=True,
                        )
                        if selection is not None:
                            # Recovery may append terminal records for an
                            # interrupted action. Never silently accept a changed
                            # transcript; require a new review if it differs.
                            restart = loop.session_store.restart_context_from_task(
                                parent_id,
                                expected_project_path=loop.project_root,
                                selection=selection,
                            )
                        else:
                            restart = loop.session_store.restart_context_session(
                                parent_id,
                                expected_project_path=loop.project_root,
                                user_handoff=" ".join(arguments),
                            )
                    finally:
                        lease.close()
                    session = await loop.start_session(restart.session_id)
                    _sync_repl_model_config(config, loop)
                except (ValueError, RuntimeError) as exc:
                    _print_classified_error(exc)
                    continue
                loop.ui.load_session_transcript(session)
                transition_feedback(
                    "Started a new reasoning window. The original session is "
                    "retained for review, including any reconciliation records. "
                    "No previous tool actions or approvals will replay. "
                    "No model turn has started. Review the workspace and "
                    "recovery state, then send the next task when ready."
                )
                continue
            if command.name == "tree":
                if loop.current_session is None or arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                try:
                    tree = loop.session_store.session_tree(loop.current_session.session_id)
                except SessionStorageError as exc:
                    _print_classified_error(exc)
                    continue
                for node in tree:
                    marker = (
                        "*"
                        if node.session_id == loop.current_session.session_id
                        else " "
                    )
                    label = node.branch_name or (
                        "root" if node.parent_session_id is None else "branch"
                    )
                    print(
                        f"{marker} {'  ' * node.depth}"
                        f"{terminal_safe_text(node.session_id, single_line=True)}  "
                        f"{terminal_safe_text(label, single_line=True)}",
                        flush=True,
                    )
                continue
            if command.name == "rewind":
                if loop.current_session is not None and not arguments:
                    from ash.commands.sessions import render_recovery_points

                    try:
                        _, points = await asyncio.to_thread(
                            loop.session_store.recovery_points, loop.current_session.session_id,
                        )
                    except (KeyError, ValueError, SessionStorageError) as exc:
                        _print_classified_error(exc)
                        continue
                    print(render_recovery_points(points), flush=True)
                    continue
                with_files = arguments[1:] == ["--files"]
                if (
                    loop.current_session is None
                    or len(arguments) not in {1, 2}
                    or (len(arguments) == 2 and not with_files)
                ):
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                try:
                    count = int(arguments[0])
                    if with_files:
                        from ash.core.checkpoints import rewind_session_with_files

                        session, restored = rewind_session_with_files(
                            loop.session_store,
                            loop.safety_guard,
                            loop.current_session.session_id,
                            count,
                        )
                    else:
                        restored = []
                        session = loop.session_store.rewind_session(
                            loop.current_session.session_id, count
                        )
                except (RuntimeError, ValueError) as exc:
                    _print_classified_error(exc)
                    continue
                loop.current_session = session
                loop.ui.load_session_transcript(session)
                suffix = f" and restored {len(restored)} file(s)" if with_files else ""
                transition_feedback(
                    f"Rewound transcript to {len(session.messages)} messages{suffix}."
                )
                continue
            if command.name == "undo":
                from ash.core.checkpoints import undo_latest_checkpoint

                if loop.current_session is None:
                    print("Error: no active session", file=sys.stderr)
                    continue
                try:
                    restored = undo_latest_checkpoint(
                        loop.session_store,
                        loop.safety_guard,
                        loop.current_session.session_id,
                    )
                except RuntimeError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    continue
                print(
                    "Restored: " + ", ".join(str(path) for path in restored)
                    if restored
                    else "No file checkpoint is available."
                )
                continue
            if command.name == "copy":
                if arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                session = loop.current_session
                response_message = (
                    next(
                        (
                            message
                            for message in reversed(session.messages)
                            if message.role == "assistant" and message.content
                        ),
                        None,
                    )
                    if session is not None
                    else None
                )
                if response_message is None:
                    print("No assistant response to copy.", flush=True)
                    continue
                from ash.ui.clipboard import ClipboardUnavailable, copy_to_clipboard

                try:
                    backend = copy_to_clipboard(
                        response_message.content,
                        workspace_root=loop.project_root,
                    )
                except (ClipboardUnavailable, OSError, TypeError, ValueError) as exc:
                    print(f"Copy failed: {exc}", file=sys.stderr, flush=True)
                    continue
                print(f"Copied latest assistant response via {backend}.", flush=True)
                continue
            if command.name == "export":
                if loop.current_session is None or len(arguments) > 2:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                export_format = arguments[0] if arguments else "jsonl"
                suffix = ".md" if export_format == "markdown" else ".jsonl"
                raw_path = (
                    arguments[1]
                    if len(arguments) == 2
                    else f"ash-session-{loop.current_session.session_id[:8]}{suffix}"
                )
                try:
                    output_path = atomic_write_scoped_text_chunks(
                        raw_path,
                        loop.session_store.iter_session_export(
                            loop.current_session.session_id,
                            format=export_format,
                        ),
                        loop.safety_guard,
                        overwrite=True,
                        check_destination=loop.session_store.validate_export_destination,
                    )
                except (OSError, ValueError, SessionStorageError) as exc:
                    _print_classified_error(exc)
                    continue
                print(f"Exported to {output_path}", flush=True)
                continue
            if command.name == "import":
                if len(arguments) != 1:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                if loop.exclude_discovered_skills:
                    print(
                        "Cannot import with --no-discovered-skills: a transcript "
                        "cannot establish its original skill scope. Nothing was imported.",
                        file=sys.stderr, flush=True,
                    )
                    continue
                imported = None
                prior_session = loop.current_session
                prior_provider = loop.provider
                try:
                    input_path = loop.safety_guard.validate_path(arguments[0])
                    imported = loop.session_store.import_session_jsonl(
                        read_bounded_bytes(
                            input_path,
                            MAX_SESSION_IMPORT_BYTES,
                            label="session import",
                        ).decode("utf-8"),
                        project_path=str(loop.project_root),
                        session_model=config.model,
                    )
                    session = await loop.start_session(imported.session_id)
                    _sync_repl_model_config(config, loop)
                except SessionRuntimeBusyError as exc:
                    if (
                        imported is None
                        or exc.session_id != imported.session_id
                        or loop.current_session is not prior_session
                        or loop.provider is not prior_provider
                    ):
                        raise
                    print(
                        "The transcript is already imported, but its session is "
                        "active in another Ash process.\n"
                        f"When it is available, use /resume {imported.session_id}. "
                        "Do not run /import again.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                except (OSError, ValueError) as exc:
                    _print_classified_error(exc)
                    continue
                loop.ui.load_session_transcript(session)
                transition_feedback("Imported and resumed chat.")
                continue
            if command.name == "context":
                has_summary = bool(
                    loop.current_session and loop.current_session.context_summary
                )
                if arguments and arguments[0] == "--provenance":
                    print(
                        _render_context_provenance(loop._last_context_budget),
                        flush=True,
                    )
                    continue
                maximum = max(
                    1,
                    int(
                        getattr(
                            loop,
                            "_last_context_maximum",
                            config.max_context_tokens - config.max_completion_tokens,
                        )
                    ),
                )
                budget = _render_context_budget(loop._last_context_budget)
                budget_suffix = f"\n{budget}" if budget else ""
                diagnostics: dict[str, Any] = {}
                if loop.current_session is not None:
                    try:
                        diagnostics = _context_diagnostics_for_session(
                            loop.session_store,
                            loop.current_session.session_id,
                        )
                    except Exception:  # noqa: BLE001 - diagnosis stays non-critical
                        diagnostics = {}
                rendered_diagnostics = _render_context_diagnostics(diagnostics)
                print(
                    f"Context: ~{loop._last_context_tokens}/{maximum} input tokens; "
                    f"summary={'yes' if has_summary else 'no'}\n"
                    f"{rendered_diagnostics}{budget_suffix}",
                    flush=True,
                )
                continue
            if command.name == "compact":
                try:
                    tokens, changed = loop.compact_current_context()
                except (RuntimeError, ValueError) as exc:
                    _print_classified_error(exc)
                    continue
                state = "updated" if changed else "already compact"
                print(
                    f"Context summary {state}; estimated input {tokens} tokens.",
                    flush=True,
                )
                continue
            if command.name == "compact-native":
                if arguments or loop.current_session is None:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                try:
                    checkpoint = await loop.native_compact_current_context()
                    session = await loop.start_session(checkpoint.session_id)
                    _sync_repl_model_config(config, loop)
                except (ValueError, RuntimeError) as exc:
                    _print_classified_error(exc)
                    continue
                loop.ui.load_session_transcript(session)
                transition_feedback(
                    "Provider-native checkpoint installed in a new session. "
                    "Original transcript and audit retained; no tool actions "
                    "or approvals replayed. Continue with your next task."
                )
                continue
            if command.name == "capabilities":
                if arguments not in ([], ["--refresh"]):
                    print(f"Usage: {command.usage}", file=sys.stderr)
                    continue
                output = (
                    await _refresh_runtime_capabilities(loop, config)
                    if arguments == ["--refresh"]
                    else _render_runtime_capabilities(loop, config)
                )
                print(output, flush=True)
                continue
            if command.name == "plan":
                if len(arguments) > 1 or arguments[:1] not in ([], ["on"], ["off"]):
                    print(f"Usage: {command.usage}", file=sys.stderr)
                    continue
                if arguments:
                    enabled = arguments[0] == "on"
                    loop.enable_sprint_planning = enabled
                    if enabled and loop.planner is None:
                        from ash.core.planner import Planner

                        loop.planner = Planner(loop.provider)
                print(
                    "Sprint planning: "
                    + ("enabled" if loop.enable_sprint_planning else "disabled")
                )
                continue
            if command.name == "goal":
                if loop.current_session is None:
                    await loop.start_session()
                    _sync_repl_model_config(config, loop)
                if not arguments:
                    print(loop.render_goal_status(), flush=True)
                    continue
                action = arguments[0].casefold()
                if len(arguments) == 1 and action == "pause":
                    try:
                        goal = loop.pause_goal()
                    except RuntimeError as exc:
                        _print_classified_error(exc)
                    else:
                        print(
                            loop.render_goal_status()
                            if goal is not None
                            else "Goal: none",
                            flush=True,
                        )
                    continue
                if len(arguments) == 1 and action == "clear":
                    try:
                        loop.clear_goal()
                    except (KeyError, RuntimeError) as exc:
                        _print_classified_error(exc)
                    else:
                        print("Goal cleared.", flush=True)
                    continue
                if len(arguments) == 1 and action == "resume":
                    try:
                        goal = loop.resume_goal()
                    except (KeyError, RuntimeError) as exc:
                        _print_classified_error(exc)
                        continue
                    print(loop.render_goal_status(), flush=True)
                    user_input = (
                        "Resume work on the active Goal and continue toward its "
                        f"verified completion: {goal.objective}"
                    )
                    parsed_command = None
                    expand_mentions = False
                else:
                    objective = " ".join(arguments).strip()
                    try:
                        goal = loop.create_goal(objective)
                    except (KeyError, RuntimeError, TypeError, ValueError) as exc:
                        _print_classified_error(exc)
                        continue
                    print(loop.render_goal_status(), flush=True)
                    user_input = goal.objective
                    parsed_command = None
                    expand_mentions = False
            if command.name == "skills":
                result = await loop.tools["list_skills"].run(query=" ".join(arguments))
                print(result.output or "No matching skills.", flush=True)
                continue
            if command.name == "plugins":
                from ash.commands.extensions import (
                    CatalogSelection,
                    PluginAction,
                    manage_local_plugin,
                    render_plugin_action,
                    render_plugin_update_all,
                    safe_plugin_diagnostic,
                    update_all_local_plugins,
                    update_local_plugin,
                )
                from ash.plugins.errors import PluginLifecycleError
                from ash.plugins.state import load_extension_state
                from ash.safety.trust import is_workspace_trusted
                from ash.plugins.catalog import default_catalog_source

                if arguments:
                    action = arguments[0]
                    if action not in {
                        "install",
                        "update",
                        "enable",
                        "disable",
                        "uninstall",
                    }:
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    positional = [
                        item for item in arguments[1:] if not item.startswith("--")
                    ]
                    flags = {item for item in arguments[1:] if item.startswith("--")}
                    ref = (
                        arguments[index + 1]
                        if "--ref" in arguments
                        and (index := arguments.index("--ref")) + 1 < len(arguments)
                        else None
                    )
                    catalog: CatalogSelection = default_catalog_source()
                    if action in {"install", "update"} and catalog is None:
                        from ash.commands.marketplace import (
                            registered_marketplace_selection,
                        )

                        marketplaces = registered_marketplace_selection()
                        if marketplaces:
                            catalog = marketplaces
                    allowed_flags = (
                        {"--replace", "--ref"}
                        if action == "install"
                        else {"--all"}
                        if action == "update"
                        else {"--yes"}
                        if action == "uninstall"
                        else set()
                    )
                    update_all = action == "update" and "--all" in flags
                    expected_positionals = 0 if update_all else 1
                    if (
                        len(positional) != expected_positionals
                        or not flags <= allowed_flags
                    ):
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    try:
                        if action == "update":
                            plugin_result = (
                                update_all_local_plugins(catalog=catalog)
                                if update_all
                                else update_local_plugin(
                                    positional[0],
                                    catalog=catalog,
                                )
                            )
                        else:
                            plugin_result = manage_local_plugin(
                                cast(PluginAction, action),
                                positional[0],
                                replace="--replace" in flags,
                                confirmed="--yes" in flags,
                                git_ref=ref,
                                catalog=catalog,
                            )
                    except (OSError, PluginLifecycleError, RuntimeError, ValueError) as exc:
                        print(f"Error: {safe_plugin_diagnostic(exc)}", file=sys.stderr)
                        continue
                    reload_result = None
                    reload_error: BaseException | None = None
                    if (
                        action != "update"
                        or plugin_result.get("status") == "updated"
                        or plugin_result.get("updated", 0) > 0
                    ):
                        try:
                            reload_result = await reload_plugin_components()
                        except (OSError, RuntimeError, ValueError) as exc:
                            reload_error = exc
                    print(
                        render_plugin_update_all(plugin_result, json_output=False)
                        if update_all
                        else render_plugin_action(plugin_result, json_output=False)
                    )
                    if reload_error is not None:
                        print(
                            "Warning: plugin state was persisted, but live reload failed: "
                            f"{safe_plugin_diagnostic(reload_error)}. "
                            "Run /reload-plugins to retry.",
                            file=sys.stderr,
                        )
                        continue
                    if reload_result is not None:
                        print(reload_result.summary)
                        _print_mcp_reload_errors(reload_result.mcp_errors)
                    continue

                from ash.commands.extensions import render_extension_inventory
                from ash.plugins.inventory import discover_extensions

                print(
                    render_extension_inventory(
                        discover_extensions(loop.project_root),
                        kind="plugins",
                    ),
                    flush=True,
                )
                continue
            if command.name == "reload-plugins":
                if arguments:
                    print(f"Usage: {command.usage}", file=sys.stderr)
                    continue
                try:
                    reload_result = await reload_plugin_components()
                    print(reload_result.summary, flush=True)
                    _print_mcp_reload_errors(reload_result.mcp_errors)
                except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
                    print(
                        f"Error reloading plugins: {safe_mcp_diagnostic(exc)}",
                        file=sys.stderr,
                    )
                continue
            if command.name == "hooks":
                from ash.commands.extensions import render_extension_inventory
                from ash.plugins.inventory import discover_extensions

                inventory = discover_extensions(loop.project_root)
                print(
                    render_extension_inventory(inventory, kind="hooks"),
                    flush=True,
                )
                continue
            if command.name == "commands":
                if not discovered_commands:
                    print("No custom commands discovered.")
                for custom_item in discovered_commands:
                    print(
                        f"/{custom_item.name} [{custom_item.source}] - "
                        f"{custom_item.description}"
                    )
                for path, error in custom_commands.errors.items():
                    print(f"Invalid command {path}: {error}", file=sys.stderr)
                continue
            if command.name == "agents":
                from ash.tools.agent import SpawnAgentTool

                agent_tool = loop.tools.get("spawn_agent")
                if arguments[:1] == ["stop"]:
                    if len(arguments) != 2 or not isinstance(
                        agent_tool, SpawnAgentTool
                    ):
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    stopped = await agent_tool.stop(arguments[1])
                    print(
                        f"Stopped {arguments[1]}."
                        if stopped
                        else f"Agent {arguments[1]} is not running."
                    )
                    continue
                if arguments[:1] == ["resume"]:
                    if len(arguments) != 2 or not isinstance(
                        agent_tool, SpawnAgentTool
                    ):
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    resumed = await agent_tool.resume(arguments[1])
                    print(resumed.output or resumed.error or "Resume failed.")
                    continue
                if arguments:
                    if arguments != ["--full"]:
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                statuses = (
                    agent_tool.detailed_statuses()
                    if arguments == ["--full"]
                    and isinstance(agent_tool, SpawnAgentTool)
                    else agent_tool.statuses()
                    if isinstance(agent_tool, SpawnAgentTool)
                    else []
                )
                if not statuses:
                    print("No subagents have run in this process.")
                for status in statuses:
                    if arguments == ["--full"]:
                        task_id = (
                            status.get("active_task_id")
                            or status.get("latest_task_id")
                            or "-"
                        )
                        print(
                            f"{status['agent_id']} [{status['role']}] "
                            f"{status['status']} task={task_id} "
                            f"tokens={status['used_tokens']}/"
                            f"{status['token_budget']} "
                            f"cost=${status['used_cost_usd']:.6f}: "
                            f"{status['task']}"
                        )
                    else:
                        print(
                            f"{status['agent_id']} [{status['role']}] "
                            f"{status['status']}: {status['task']}"
                        )
                continue
            if command.name == "diff":
                staged = "--staged" in arguments
                unstaged = "--unstaged" in arguments
                turn_diff = "--turn" in arguments
                if sum((staged, unstaged, turn_diff)) > 1:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                paths = [
                    argument
                    for argument in arguments
                    if argument not in {"--staged", "--unstaged", "--turn"}
                ]
                if len(paths) > 1:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                if turn_diff:
                    if paths:
                        print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                        continue
                    if loop.current_session is None:
                        print("No active session.", flush=True)
                        continue
                    from ash.core.checkpoints import diff_latest_checkpoint

                    try:
                        print(
                            diff_latest_checkpoint(
                                loop.session_store,
                                loop.safety_guard,
                                loop.current_session.session_id,
                            ),
                            flush=True,
                        )
                    except RuntimeError as exc:
                        _print_classified_error(exc)
                    continue
                from ash.commands.review import collect_worktree_changes
                from ash.safety.guard import SafetyViolation

                try:
                    changes = await collect_worktree_changes(
                        loop.safety_guard, paths[0] if paths else "",
                        scope="staged" if staged else "unstaged" if unstaged else "all",
                    )
                except (ValueError, OSError, SafetyViolation) as exc:
                    _print_classified_error(exc)
                    continue
                print(
                    terminal_safe_text(redact_text(changes)) or "No changes in requested scope.",
                    flush=True,
                )
                continue
            if command.name == "review":
                from ash.commands.review import (
                    build_review_prompt,
                    collect_review_changes,
                )

                from ash.safety.guard import SafetyViolation

                try:
                    label, changes = await collect_review_changes(
                        loop.project_root, arguments
                    )
                except (ValueError, OSError, SafetyViolation) as exc:
                    _print_classified_error(exc)
                    continue
                if not changes.strip():
                    print(f"No changes found for {label}.", flush=True)
                    continue
                user_input = build_review_prompt(label, changes)
                parsed_command = None
            if command.name == "permissions":
                from ash.commands.permissions import (
                    permission_mode_description,
                    render_permission_modes,
                    render_permission_rules,
                )
                from ash.safety.grants import (
                    PermissionRule,
                    RuleEffect,
                    add_permission_rule,
                    load_permission_rules,
                    remove_permission_rule,
                    remove_permission_rules_for_tool,
                )
                from ash.safety.policy import PermissionMode

                if not arguments:
                    print(f"Permission mode: {loop.permission_policy.mode.value}")
                    print(
                        permission_mode_description(loop.permission_policy.mode)
                    )
                    print("Use /permissions modes to compare all modes.")
                    print(
                        render_permission_rules(
                            loop.project_root,
                            loop.permission_policy.persistent_rules,
                        )
                    )
                    continue
                if len(arguments) == 1 and arguments[0] in {"modes", "help"}:
                    print(render_permission_modes(loop.permission_policy.mode))
                    continue
                if len(arguments) == 2 and arguments[0] in {
                    "allow",
                    "ask",
                    "deny",
                    "revoke",
                    "remove",
                }:
                    action, target = arguments
                    try:
                        if action == "remove":
                            remove_permission_rule(loop.project_root, target)
                        else:
                            if target not in loop.tools:
                                print(
                                    f"Error: unknown tool {target!r}",
                                    file=sys.stderr,
                                )
                                continue
                            if action == "revoke":
                                remove_permission_rules_for_tool(
                                    loop.project_root,
                                    target,
                                    effect=RuleEffect.ALLOW,
                                )
                            else:
                                add_permission_rule(
                                    loop.project_root,
                                    PermissionRule.create(action, target),
                                )
                        loop.permission_policy.set_persistent_rules(
                            load_permission_rules(loop.project_root)
                        )
                        loop.notify_permission_rules_changed(
                            source="slash_permissions",
                            rule_count=len(loop.permission_policy.persistent_rules),
                        )
                    except ValueError as exc:
                        print(f"Error: {exc}", file=sys.stderr)
                        continue
                    print(f"Permission rule {action}: {target}")
                    continue
                if len(arguments) != 1:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                try:
                    mode = PermissionMode(arguments[0])
                except ValueError:
                    allowed = ", ".join(item.value for item in PermissionMode)
                    print(f"Error: mode must be one of: {allowed}", file=sys.stderr)
                    continue
                previous_mode = loop.permission_policy.mode.value
                try:
                    loop.set_permission_mode(mode)
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    continue
                loop.notify_permission_rules_changed(
                    source="permission_mode",
                    rule_count=len(loop.permission_policy.persistent_rules),
                )
                if loop.current_session is not None:
                    loop.session_store.append_audit_log(
                        loop.current_session.session_id,
                        action_type="permission_mode",
                        target_resource=mode.value,
                        details={
                            "previous_mode": previous_mode,
                            "mode": mode.value,
                        },
                        result="SUCCESS",
                    )
                print(f"Permission mode: {mode.value}")
                print(permission_mode_description(mode))
                print(
                    "This mode change applies to the current Ash session only."
                )
                continue
            if command.name == "sandbox":
                manager = sandbox_manager
                sandbox_status = manager.status()
                sandbox_capabilities = ", ".join(
                    f"{name}={'yes' if available else 'no'}"
                    for name, available in sandbox_status["available"].items()
                )
                print(
                    f"Sandbox: {sandbox_status['backend']} "
                    f"(tier {sandbox_status['tier']}); "
                    f"isolated={'yes' if sandbox_status['isolated'] else 'no'}; "
                    f"filesystem={sandbox_status['filesystem']}; "
                    f"network={sandbox_status['network']}; "
                    f"fail_closed={'yes' if sandbox_status['fail_closed'] else 'no'}; "
                    f"{sandbox_capabilities}"
                )
                if sandbox_status["remediation"]:
                    print(f"Action: {sandbox_status['remediation']}")
                continue
            if command.name == "browser":
                try:
                    print(
                        await _handle_browser_command(loop, config, arguments),
                        flush=True,
                    )
                except (RuntimeError, ValueError) as exc:
                    _print_classified_error(exc)
                continue
            if command.name == "doctor":
                from ash.commands.doctor import render_doctor, run_doctor

                print(render_doctor(await run_doctor()), flush=True)
                continue
            if command.name == "mcp":
                json_output = "--json" in arguments
                if json_output:
                    arguments = [item for item in arguments if item != "--json"]
                action = arguments[0] if arguments else "status"
                if (
                    (action == "cancel" and len(arguments) != 3)
                    or (
                        action not in {
                            "cancel",
                            "refresh",
                            "watch",
                            "unwatch",
                            "watches",
                        }
                        and len(arguments) > 1
                    )
                    or (action == "refresh" and len(arguments) > 2)
                    or (action in {"watch", "unwatch"} and len(arguments) != 3)
                    or (action == "watches" and len(arguments) not in {1, 2})
                    or (json_output and action != "status")
                    or action
                    not in {
                        "status",
                        "refresh",
                        "tools",
                        "resources",
                        "prompts",
                        "watch",
                        "unwatch",
                        "watches",
                        "tasks",
                        "cancel",
                        "login",
                        "logout",
                    }
                ):
                    print(f"Usage: {command.usage}", file=sys.stderr)
                    continue
                runtime = loop._mcp_runtime
                if runtime is None:
                    if action == "tasks":
                        _print_persisted_mcp_task_handles(loop)
                        print("No live MCP servers.")
                        continue
                    print("No live MCP servers.")
                    continue
                assert runtime is not None
                if action in {"login", "logout"}:
                    if len(arguments) != 2 or arguments[1] not in loop._mcp_configs:
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    server_name = arguments[1]
                    mcp_config = loop._mcp_configs[server_name]
                    if mcp_config.auth != "oauth":
                        print(
                            f"Error: MCP server {server_name!r} does not use OAuth.",
                            file=sys.stderr,
                        )
                        continue
                    from ash.mcp.oauth import (
                        MCPOAuthError,
                        MCPOAuthTokenStore,
                        authorize_mcp_server,
                    )

                    oauth_store = MCPOAuthTokenStore(server_name)
                    if action == "logout":
                        try:
                            credentials_removed = oauth_store.remove()
                        except (MCPOAuthError, OSError, ValueError) as exc:
                            print(
                                f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                            )
                            continue
                        print(
                            f"Removed OAuth credentials for MCP server {server_name}."
                            if credentials_removed
                            else f"No OAuth credentials stored for {server_name}."
                        )
                    else:
                        try:
                            await authorize_mcp_server(
                                server_name,
                                mcp_config.resolved_url,
                                oauth_config=mcp_config.resolved_oauth,
                                store=oauth_store,
                                timeout_seconds=300.0,
                                manual_paste=True,
                            )
                        except (MCPOAuthError, OSError, ValueError) as exc:
                            print(
                                f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                            )
                            continue
                        print(f"Authorized MCP server {server_name}.")
                    await reload_plugin_components()
                    continue
                if action == "status":
                    statuses = runtime.status_snapshot()
                    if json_output:
                        print(json.dumps({"servers": statuses}, sort_keys=True))
                    else:
                        if not statuses:
                            print("No MCP servers configured.")
                        for status in statuses:
                            suffix = (
                                f"; tools={status['tools']}" if status["tools"] else ""
                            )
                            print(
                                f"{status['name']}: {status['state']} "
                                f"[{status['transport']}/{status['auth']}]{suffix}"
                            )
                            for error in status["errors"]:
                                print(f"  error: {error}", file=sys.stderr)
                    continue
                if action == "refresh":
                    errors: dict[str, str] = {}
                    refresh_target: str | None = (
                        arguments[1] if len(arguments) == 2 else None
                    )
                    try:
                        if (
                            refresh_target is not None
                            and refresh_target not in loop._mcp_configs
                        ):
                            raise ValueError(f"unknown MCP server {refresh_target!r}")
                        if refresh_target is not None:
                            before = set(runtime.clients)
                            errors = await loop.reconnect_mcp_server(refresh_target)
                            refreshed_runtime = loop._mcp_runtime
                            assert refreshed_runtime is not None
                            state = (
                                "connected"
                                if refresh_target in refreshed_runtime.clients
                                else "failed"
                            )
                            transition = (
                                "recovered"
                                if refresh_target not in before and state == "connected"
                                else state
                            )
                            print(f"{refresh_target}: {transition}")
                        else:
                            reload_result = await reload_plugin_components()
                            print(_mcp_reload_message(reload_result))
                            _print_mcp_reload_errors(reload_result.mcp_errors)
                    except Exception as exc:
                        print(
                            f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                        )
                        continue
                    for name, error in sorted(errors.items()):
                        print(
                            f"{safe_mcp_diagnostic(name)}: "
                            f"{safe_mcp_diagnostic(error)}",
                            file=sys.stderr,
                        )
                    continue
                elif action == "tools":
                    for name in sorted(
                        key for key in loop.tools if key.startswith("mcp__")
                    ):
                        print(name)
                elif action in {"watch", "unwatch"}:
                    server_name, uri = arguments[1], arguments[2]
                    try:
                        if action == "watch":
                            await runtime.watch_resource(server_name, uri)
                            print(
                                f"{safe_mcp_diagnostic(server_name)}: watching "
                                f"{safe_mcp_diagnostic(uri)}"
                            )
                        else:
                            await runtime.unwatch_resource(server_name, uri)
                            print(
                                f"{safe_mcp_diagnostic(server_name)}: stopped watching "
                                f"{safe_mcp_diagnostic(uri)}"
                            )
                    except Exception as exc:
                        print(
                            f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                        )
                elif action == "watches":
                    watch_server = arguments[1] if len(arguments) == 2 else None
                    try:
                        watches = runtime.resource_watches(watch_server)
                    except Exception as exc:
                        print(
                            f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                        )
                        continue
                    if not watches:
                        print("No MCP resource watches.")
                    for watch in watches:
                        print(
                            f"{safe_mcp_diagnostic(watch['server'])}: "
                            f"{safe_mcp_diagnostic(watch['uri'])}"
                        )
                elif action == "tasks":
                    _print_persisted_mcp_task_handles(loop)
                    tasks = await runtime.list_tasks()
                    if not tasks:
                        print("No live server MCP tasks.")
                    for task in tasks:
                        message = task.get("statusMessage")
                        suffix = (
                            f": {safe_mcp_diagnostic(message)}" if message else ""
                        )
                        print(
                            f"{safe_mcp_diagnostic(task['server'])}: "
                            f"{safe_mcp_diagnostic(task['taskId'])} "
                            f"{task['status']}{suffix}"
                        )
                elif action == "cancel":
                    try:
                        task = await runtime.cancel_task(arguments[1], arguments[2])
                    except Exception as exc:
                        print(
                            f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                        )
                        continue
                    print(_mcp_task_cancel_message(task))
                else:
                    items = (
                        await runtime.list_resources()
                        if action == "resources"
                        else await runtime.list_prompts()
                    )
                    for capability in items:
                        identifier = capability.get("uri") or capability.get("name")
                        print(f"{capability['server']}: {identifier}")
                continue
            if command.name == "memory":
                from ash.safety.guard import SafetyViolation

                action = arguments[0] if arguments else "status"
                if action == "status" and len(arguments) == 1 or not arguments:
                    state = (
                        "enabled" if loop._memory_pipeline is not None else "disabled"
                    )
                    print(
                        "Memory: "
                        f"{state}; backend={config.memory_backend}; "
                        f"embeddings={config.embedding_provider}"
                    )
                    continue
                if action == "index" and len(arguments) == 2:
                    try:
                        memory_path = loop.safety_guard.validate_path(arguments[1])
                    except (OSError, RuntimeError, ValueError, SafetyViolation) as exc:
                        _print_classified_error(exc)
                        continue
                    if not memory_path.is_file():
                        print(f"Error: not a file: {memory_path}", file=sys.stderr)
                        continue
                    try:
                        indexed = await loop.index_file_for_memory(
                            memory_path,
                            max_bytes_per_file=(
                                loop._config.memory_auto_index_max_bytes_per_file
                                if loop._config is not None
                                else 128_000
                            ),
                        )
                    except (OSError, RuntimeError, ValueError, SafetyViolation) as exc:
                        _print_classified_error(exc)
                        continue
                    if indexed:
                        print(f"Indexed {memory_path}")
                    else:
                        print(
                            f"Skipped {memory_path}: file is unavailable or exceeds "
                            "the memory indexing limit",
                            file=sys.stderr,
                        )
                    continue
                if action == "index-workspace":
                    if len(arguments) > 2:
                        print(f"Usage: {command.usage}", file=sys.stderr)
                        continue
                    limit = (
                        loop._config.memory_auto_index_max_files
                        if loop._config is not None
                        else 100
                    )
                    if len(arguments) == 2:
                        try:
                            limit = int(arguments[1])
                        except ValueError:
                            print(
                                "Error: memory index-workspace LIMIT must be an integer.",
                                file=sys.stderr,
                            )
                            continue
                    if limit < 1 or limit > 10_000:
                        print(
                            "Error: memory index-workspace LIMIT must be between 1 and 10000.",
                            file=sys.stderr,
                        )
                        continue
                    try:
                        indexed = await loop.index_project_memory(max_files=limit)
                    except (OSError, RuntimeError, ValueError, SafetyViolation) as exc:
                        _print_classified_error(exc)
                        continue
                    print(f"Indexed {indexed} workspace file(s).")
                    continue
                if action == "search" and len(arguments) >= 2:
                    try:
                        hits = await loop.search_memory(" ".join(arguments[1:]))
                    except (OSError, RuntimeError, ValueError, SafetyViolation) as exc:
                        _print_classified_error(exc)
                        continue
                    if not hits:
                        print("No memory matches.")
                    for hit in hits:
                        print(_render_memory_hit(hit))
                    continue
                if action == "export" and len(arguments) == 1:
                    if loop._memory_pipeline is None:
                        print("Memory is disabled.")
                    else:
                        print(
                            json.dumps(loop._memory_pipeline.export(), sort_keys=True)
                        )
                    continue
                if action == "clear" and len(arguments) == 1:
                    if loop._memory_pipeline is None:
                        print("Memory is disabled.")
                    else:
                        loop._memory_pipeline.clear()
                        print("Project memory index cleared.")
                    continue
                print(f"Usage: {command.usage}", file=sys.stderr)
                continue
            if command.name == "processes":
                process_tool = loop.tools.get("background_process")
                if process_tool is None:
                    print("Background process runtime is unavailable.", flush=True)
                    continue
                if not arguments:
                    result = await process_tool.run(action="list")
                elif len(arguments) == 2 and arguments[0].casefold() == "stop":
                    result = await process_tool.run(
                        action="stop",
                        job_id=arguments[1],
                    )
                else:
                    print(f"Usage: {command.usage}", file=sys.stderr, flush=True)
                    continue
                if result.success:
                    print(result.output or "Done.", flush=True)
                else:
                    print(
                        "Process command failed: " + (result.error or "unknown error"),
                        file=sys.stderr,
                        flush=True,
                    )
                continue

        # /model with no args → interactive picker (from setup wizard)
        if (
            parsed_command is not None
            and parsed_command[0].name == "model"
            and not parsed_command[1]
        ):
            cached_live_models = [
                model
                for models in live_model_catalogs.values()
                for model in models
            ]
            picker_outcome = await _interactive_model_picker(
                config,
                loop,
                prompt_input,
                print,
                discovered=cached_live_models,
            )
            if picker_outcome == "input-closed":
                print()
                return 0
            continue

        # /model provider/model → switch to full string
        if parsed_command is not None and parsed_command[0].name == "model":
            model_str = " ".join(parsed_command[1]).strip()
            if "/" not in model_str:
                print(
                    "Error: model must be in provider/model format (e.g. anthropic/claude-sonnet-5-5)",
                    file=sys.stderr,
                )
                continue
            try:
                loop.switch_model(model_str)
                _sync_repl_model_config(config, loop)
                print(_render_model_capabilities(model_str, config))
                print(
                    "Switched to "
                    + terminal_safe_text(model_str, single_line=True)
                    + " for this session only. "
                    "Run 'ash setup model' to save a default model.",
                    flush=True,
                )
            except Exception as exc:
                _print_classified_error(exc)
            continue

        # /models → list
        if parsed_command is not None and parsed_command[0].name == "models":
            if arguments not in ([], ["--refresh"]):
                print(
                    f"Usage: {parsed_command[0].usage}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            refresh = arguments == ["--refresh"]
            lines = [_render_model_list(config)]
            custom_models = [
                model
                for model in _configured_model_catalog(config)
                if model.split("/", 1)[0]
                not in {"anthropic", "openai", "deepseek", "groq", "ollama"}
            ]
            for model in custom_models:
                lines.append(_render_model_capabilities(model, config))
            if refresh:
                try:
                    live_models = await _discover_live_model_catalog(config)
                    provider, _model = _parse_model_string(config.model)
                    live_model_catalogs[provider] = live_models
                    prompt_input.set_model_choices(
                        _model_catalog(
                            config,
                            [
                                model
                                for models in live_model_catalogs.values()
                                for model in models
                            ],
                        )
                    )
                    print(render_model_catalog_refresh(config, live_models))
                except Exception as exc:
                    print(
                        render_model_catalog_refresh(
                            config,
                            [],
                            error=str(exc),
                        ),
                        flush=True,
                    )
            else:
                print("\n".join(lines))
            continue

        # Normal turn
        try:
            user_metadata: dict[str, Any] | None = None
            if expand_mentions:
                from ash.commands.attachments import prepare_extended_mentions

                prepared = await prepare_extended_mentions(
                    user_input,
                    loop.safety_guard,
                    allow_images=loop.provider.capabilities.vision,
                    repo_map=loop.repo_map,
                    mcp_runtime=loop._mcp_runtime,
                    token_budget=config.attachment_token_budget,
                    count_tokens=loop.provider.count_tokens,
                )
                user_input = prepared.prompt
                user_metadata = prepared.message_metadata()
                direct_interactive_input = (
                    parsed_command is None
                    and not custom_expansion
                    and prepared.prompt == submitted_input
                    and user_metadata is None
                )
            else:
                direct_interactive_input = False
            response = await turn_controller.run(
                user_input,
                user_metadata=user_metadata,
                direct_interactive_input=direct_interactive_input,
            )
            if response is None:
                continue
        except EOFError:
            print()
            return 0
        except Exception as exc:  # noqa: BLE001
            _print_classified_error(exc)
            continue


def main(argv: list[str] | None = None) -> int:
    """Run one CLI invocation without leaking a one-shot profile override."""

    missing = object()
    previous_profile: str | object = os.environ.get("ASH_PROFILE", missing)
    try:
        return _main_impl(argv)
    finally:
        if previous_profile is missing:
            os.environ.pop("ASH_PROFILE", None)
        else:
            os.environ["ASH_PROFILE"] = str(previous_profile)


def _main_impl(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ash", description="Ash coding harness REPL")
    from ash import __version__

    version = __version__
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if sys.platform == "win32":
        from ash.core.windows_session_list_cli import recognizes_native_session_list, run_native_session_list

        if recognizes_native_session_list(raw_argv):
            return run_native_session_list(raw_argv)
    from ash.cli_parser import configure_parser

    configure_parser(parser, version)
    args, unknown_args = parser.parse_known_args(raw_argv)
    if args.command != "doctor":
        from ash.platform_support import platform_support_error

        unsupported_platform = platform_support_error()
        if unsupported_platform is not None:
            if (
                args.prompt is not None
                and args.output_format in {"json", "stream-json"}
            ):
                from ash.exceptions import AshConfigError

                return _report_cli_error(
                    AshConfigError(unsupported_platform),
                    event_output=True,
                )
            print(f"Error: {unsupported_platform}", file=sys.stderr)
            return 2
    if args.command == "crew" and args.profile is not None:
        parser.error(
            "Crew uses its explicit coworker profile binding; omit the global --profile"
        )
    if args.profile:
        from ash.profiles import validate_profile_name

        try:
            os.environ["ASH_PROFILE"] = validate_profile_name(args.profile)
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "mcp" and getattr(args, "action", None) == "add":
        if "--" in raw_argv:
            separator_index = raw_argv.index("--")
            args, prefix_unknown = parser.parse_known_args(raw_argv[:separator_index])
            if prefix_unknown:
                print(
                    f"Error: unrecognized arguments: {' '.join(prefix_unknown)}",
                    file=sys.stderr,
                )
                return 2
            args.server_command = raw_argv[separator_index + 1 :]
        else:
            args.server_command = []
            if unknown_args:
                if args.transport == "stdio":
                    print(
                        "Error: stdio MCP add requires '-- command [args...]'.",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"Error: unrecognized arguments: {' '.join(unknown_args)}",
                        file=sys.stderr,
                    )
                return 2
    elif unknown_args:
        parser.error(f"unrecognized arguments: {' '.join(unknown_args)}")
    if args.json_schema is not None and args.prompt is None:
        parser.error("--json-schema requires --prompt")
    if args.context_continuations and args.prompt is None:
        parser.error("--context-continuations requires a one-shot prompt")
    if args.context_continuations and args.json_schema is not None:
        parser.error("--context-continuations cannot be used with --json-schema")
    early_event_output = (
        args.prompt is not None
        and args.output_format in {"json", "stream-json"}
    )
    try:
        if args.prompt == "-":
            args.prompt = read_bounded_text(
                sys.stdin,
                MAX_CLI_INPUT_BYTES,
                label="stdin prompt",
            )
        elif args.prompt is None and not sys.stdin.isatty() and args.command is None:
            try:
                piped_prompt = read_bounded_text(
                    sys.stdin,
                    MAX_CLI_INPUT_BYTES,
                    label="piped prompt",
                )
            except OSError:
                piped_prompt = ""
            if piped_prompt.strip():
                args.prompt = piped_prompt
    except (OSError, ValueError) as exc:
        from ash.exceptions import AshError, ErrorCategory

        return _report_cli_error(
            AshError(
                str(exc),
                category=ErrorCategory.IO,
                remedy="Provide a readable prompt within the CLI input size limit.",
                exit_code=2,
            ),
            event_output=early_event_output,
        )
    if args.output_format is None:
        args.output_format = "stream-json" if args.ci and args.prompt is not None else "text"
    if args.ci:
        if args.command is None and args.prompt is None:
            print(
                "Error: --ci requires --prompt, piped stdin, or a subcommand.",
                file=sys.stderr,
            )
            return 2
        if args.command == "setup":
            args.non_interactive = True
    if args.no_discovered_skills and args.command is not None:
        parser.error("--no-discovered-skills applies only to interactive or one-shot sessions")
    if args.reasoning_effort is not None and (
        args.prompt is None or args.command is not None
    ):
        parser.error("--reasoning-effort requires a one-shot prompt")
    if args.turn_time_budget is not None:
        if args.prompt is None or args.command is not None:
            parser.error("--turn-time-budget requires a one-shot prompt")
        if not 30 <= args.turn_time_budget <= 3600:
            parser.error("--turn-time-budget must be between 30 and 3600 seconds")
    if args.max_turn_iterations is not None:
        if args.prompt is None or args.command is not None:
            parser.error("--max-turn-iterations requires a one-shot prompt")
        if not 1 <= args.max_turn_iterations <= 100:
            parser.error("--max-turn-iterations must be between 1 and 100")
    if args.report_after_command is not None:
        if (
            args.prompt is None
            or args.command is not None
            or args.session is not None
            or args.continue_session
            or args.resume is not None
        ):
            parser.error("--report-after-command requires a fresh one-shot prompt")
        if args.json_schema is not None:
            parser.error("--report-after-command cannot be combined with --json-schema")
        if not args.report_after_command.strip() or len(args.report_after_command) > 4096:
            parser.error("--report-after-command must be 1–4096 characters")
    if args.require_check_command is not None:
        if (
            args.prompt is None or args.command is not None
            or args.session is not None or args.continue_session
            or args.resume is not None
        ):
            parser.error("--require-check-command requires a fresh one-shot prompt")
        if (
            args.report_after_command is not None
            or args.json_schema is not None
            or args.context_continuations
        ):
            parser.error(
                "--require-check-command cannot be combined with checkpoint, "
                "JSON-schema or context-continuation options"
            )
        if (
            not args.require_check_command.strip()
            or len(args.require_check_command) > 4096
        ):
            parser.error("--require-check-command must be 1–4096 characters")
    if args.command is None:
        has_session_selector = (
            args.session is not None or args.continue_session or args.resume is not None
        )
        # Reject these before startup can open, prune or fork session storage.
        if args.context_continuations and has_session_selector:
            parser.error("--context-continuations requires a new one-shot session")
        if args.fork_session and not has_session_selector:
            from ash.commands.sessions import FORK_SESSION_SOURCE_REQUIRED

            return _report_cli_error(
                ValueError(FORK_SESSION_SOURCE_REQUIRED),
                event_output=(
                    args.prompt is not None
                    and args.output_format in {"json", "stream-json"}
                ),
            )
        if args.prompt is not None and not args.prompt.strip():
            from ash.exceptions import AshError, ErrorCategory

            return _report_cli_error(
                AshError(
                    "One-shot prompt is blank.",
                    category=ErrorCategory.IO,
                    remedy="Pass text to `--prompt`, or pipe text into `--prompt -`.",
                    exit_code=2,
                ),
                event_output=args.output_format in {"json", "stream-json"},
            )

    if args.command == "crew":
        from ash.commands.crew import run_crew_command

        return run_crew_command(args)

    from ash.config import AshConfig
    from ash.core.session import SessionStore
    from ash.exceptions import AshConfigError, classify_exception, format_error
    from ash.logging import configure_logging

    no_color_logging = (
        args.ci
        or "NO_COLOR" in os.environ
        or os.environ.get("ASH_NO_COLOR", "").strip().casefold()
        in {"1", "true", "yes", "on"}
    )
    # Startup and session commands defer file-creating debug logging until
    # a required workspace is known to be usable.
    if no_color_logging and args.command not in {None, "sessions"}:
        configure_logging(no_color=True)

    if args.command == "setup":
        from ash.commands.setup import cmd_setup

        return cmd_setup(args)

    if args.command == "profile":
        from ash.commands.profile import (
            add_profile,
            remove_profile,
            render_profile_list,
            render_profile_show,
            use_profile,
        )

        try:
            if args.profile_action == "list":
                print(render_profile_list(json_output=args.json))
                return 0
            if args.profile_action == "add":
                print(f"Created profile: {add_profile(args.name)}")
                return 0
            if args.profile_action == "use":
                print(f"Active profile: {use_profile(args.name)}")
                return 0
            if args.profile_action == "show":
                print(render_profile_show(args.name, json_output=args.json))
                return 0
            if args.profile_action == "remove":
                print(f"Removed profile: {remove_profile(args.name, confirmed=args.yes)}")
                return 0
        except (OSError, ValueError) as exc:
            return _report_cli_error(
                AshConfigError(str(exc)),
                json_output=getattr(args, "json", False),
            )
        parser.error(f"unsupported profile action: {args.profile_action}")

    if args.command == "auth":
        if args.auth_provider != "chatgpt":
            parser.error(f"unsupported auth provider: {args.auth_provider}")
        from ash.commands.chatgpt_auth import (
            list_chatgpt_models,
            login_chatgpt,
            logout_chatgpt,
            render_chatgpt_accounts,
            render_chatgpt_models,
            render_chatgpt_status,
            use_chatgpt_account,
        )
        from ash.providers.openai_chatgpt_auth import ChatGPTAuthError

        try:
            action = args.chatgpt_auth_action
            if action == "status":
                print(render_chatgpt_status(json_output=args.json))
                return 0
            if action == "accounts":
                print(render_chatgpt_accounts(json_output=args.json))
                return 0
            if action == "login":
                account = asyncio.run(login_chatgpt(args.client_id))
                payload = {
                    "ok": account.plan_enabled,
                    "email": account.email,
                    "client_id": account.client_id,
                    "plan_enabled": account.plan_enabled,
                }
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    email = terminal_safe_text(
                        account.email or "(email unavailable)",
                        single_line=True,
                    )
                    print(f"ChatGPT account: {email}")
                    print(
                        "ChatGPT plan usage: "
                        + ("enabled" if account.plan_enabled else "not enabled")
                    )
                    if not account.plan_enabled:
                        print(
                            "The registration was retained, but Ash did not switch "
                            "OpenAI inference to ChatGPT-plan auth."
                        )
                return 0 if account.plan_enabled else 2
            if action == "logout":
                cleared_account, remote_confirmed = asyncio.run(logout_chatgpt())
                payload = {
                    "ok": True,
                    "had_active_account": cleared_account is not None,
                    "remote_revocation_confirmed": remote_confirmed,
                }
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print("ChatGPT credentials cleared locally.")
                    if not remote_confirmed:
                        print(
                            "Remote revocation was not confirmed; disconnect Ash in "
                            "ChatGPT Settings if needed."
                        )
                return 0
            if action == "use":
                account = use_chatgpt_account(args.client_id)
                payload = {
                    "ok": account.plan_enabled and account.signed_in,
                    "email": account.email,
                    "client_id": account.client_id,
                    "plan_enabled": account.plan_enabled,
                    "signed_in": account.signed_in,
                }
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(
                        "Active ChatGPT registration: "
                        + terminal_safe_text(account.client_id, single_line=True)
                    )
                return 0 if payload["ok"] else 2
            if action == "models":
                models = asyncio.run(list_chatgpt_models())
                print(render_chatgpt_models(models, json_output=args.json))
                return 0
        except (ChatGPTAuthError, KeyError, OSError, ValueError) as exc:
            message = terminal_safe_text(str(exc), single_line=True)
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
            else:
                print(f"ChatGPT auth failed: {message}", file=sys.stderr)
            return 2
        parser.error(f"unsupported ChatGPT auth action: {args.chatgpt_auth_action}")

    if args.command == "providers":
        from ash.commands.providers import (
            ProviderConfigurationError,
            ProviderVerificationError,
            provider_test_error,
            render_provider_catalog,
            render_provider_test,
            test_provider,
        )

        if args.providers_action == "list":
            print(render_provider_catalog(json_output=args.json))
            return 0
        config, exit_code = _load_config_or_report(json_output=args.json)
        if config is None:
            return exit_code
        try:
            verification = test_provider(
                config,
                model=args.model,
                timeout=args.timeout,
                tools=args.tools,
                reasoning_effort=args.provider_test_reasoning_effort,
            )
        except (ProviderConfigurationError, ProviderVerificationError, ValueError) as exc:
            print(
                provider_test_error(exc, json_output=args.json),
                file=sys.stdout if args.json else sys.stderr,
            )
            return 2
        print(render_provider_test(verification, json_output=args.json))
        return 0 if verification.requested_checks_passed else 1

    if args.command == "doctor":
        from ash.commands.doctor import render_doctor, run_doctor, run_platform_doctor

        if args.platform_only:
            checks = run_platform_doctor()
        else:
            checks = asyncio.run(
                run_doctor(connect=args.connect, db_directory=args.db_directory)
            )
        print(render_doctor(checks, json_output=args.json_output))
        return 1 if any(check.status == "fail" for check in checks) else 0

    if args.command == "ollama":
        from ash.commands.ollama import pull_model, validate_ollama_model

        if args.ollama_action != "pull":
            parser.error("unsupported ollama action")
        if args.timeout <= 0:
            print("Error: timeout must be positive", file=sys.stderr)
            return 2
        try:
            validate_ollama_model(args.model)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        return asyncio.run(pull_model(args.model, timeout_seconds=args.timeout))

    if args.command == "lsp":
        from ash.commands.lsp import inspect_lsp, render_lsp
        from ash.core.redaction import redact_text

        config, exit_code = _load_config_or_report(
            json_output=args.json,
            **_config_overrides_from_args(args),
        )
        if config is None:
            return exit_code
        if args.lsp_action == "query":
            if args.operation != "workspaceSymbol" and not args.file_path:
                parser.error("ash lsp query requires FILE except for workspaceSymbol")
            if args.line < 1 or args.character < 1:
                parser.error("--line and --character must be positive")
            if args.operation == "rename" and not args.new_name.strip():
                parser.error("ash lsp query rename requires --new-name")
            if args.operation != "rename" and args.new_name:
                parser.error("--new-name is only valid for rename")
            if (args.end_line is None) != (args.end_character is None):
                parser.error("--end-line and --end-character must be provided together")
            if args.end_line is not None and (args.end_line < 1 or args.end_character < 1):
                parser.error("--end-line and --end-character must be positive")
            if args.operation != "codeAction" and (
                args.end_line is not None or args.code_action_kind
            ):
                parser.error("code-action range and kind are only valid for codeAction")
            formatting_options_used = (
                bool(args.server)
                or args.tab_size is not None
                or args.insert_spaces is not None
            )
            if args.operation != "formatting" and formatting_options_used:
                parser.error(
                    "--server, --tab-size, and --insert-spaces/--no-insert-spaces "
                    "are only valid for formatting"
                )
            if args.operation == "formatting" and (
                args.tab_size is not None and args.tab_size < 1
            ):
                parser.error("--tab-size must be positive")
        try:
            payload = asyncio.run(
                inspect_lsp(
                    config,
                    action=args.lsp_action,
                    file_path=getattr(args, "file_path", ""),
                    operation=getattr(args, "operation", ""),
                    line=getattr(args, "line", 1),
                    character=getattr(args, "character", 1),
                    query=getattr(args, "query", ""),
                    new_name=getattr(args, "new_name", ""),
                    end_line=getattr(args, "end_line", None),
                    end_character=getattr(args, "end_character", None),
                    code_action_kind=getattr(args, "code_action_kind", ""),
                    server=getattr(args, "server", ""),
                    tab_size=getattr(args, "tab_size", None),
                    insert_spaces=getattr(args, "insert_spaces", None),
                )
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
            return 2
        print(render_lsp(payload, json_output=args.json))
        return 0

    if args.command == "sandbox":
        from ash.commands.sandbox import (
            build_sandbox_image,
            render_sandbox_status,
            sandbox_status,
        )

        json_output = bool(getattr(args, "json", False))
        sandbox_config, exit_code = _load_config_or_report(
            json_output=json_output,
            **_config_overrides_from_args(args)
        )
        if sandbox_config is None:
            return exit_code
        try:
            if args.sandbox_action == "status":
                print(
                    render_sandbox_status(
                        sandbox_status(sandbox_config),
                        json_output=json_output,
                    )
                )
                return 0
            image = args.image or sandbox_config.sandbox_docker_image
            print(f"Building local sandbox image {image}...")
            return build_sandbox_image(image)
        except (OSError, RuntimeError, ValueError) as exc:
            return _report_cli_error(exc, json_output=json_output)

    if args.command == "config":
        from ash.commands.config import explain_config, render_config_explain

        config, exit_code = _load_config_or_report(
            json_output=args.json,
            **_config_overrides_from_args(args)
        )
        if config is None:
            return exit_code
        _emit_config_diagnostics(config)
        print(
            render_config_explain(
                explain_config(config),
                json_output=args.json,
            )
        )
        return 0

    if args.command == "marketplace":
        from ash.commands.marketplace import (
            add_marketplace,
            registered_marketplaces,
            remove_marketplace,
            render_marketplace_action,
            render_marketplaces,
        )

        try:
            if args.marketplace_action == "list":
                print(
                    render_marketplaces(
                        registered_marketplaces(),
                        json_output=args.json,
                    )
                )
                return 0
            if args.marketplace_action == "add":
                print(
                    render_marketplace_action(
                        add_marketplace(args.source, replace=args.replace),
                        json_output=args.json,
                    )
                )
                return 0
            if args.marketplace_action == "remove":
                print(
                    render_marketplace_action(
                        remove_marketplace(args.publisher),
                        json_output=args.json,
                    )
                )
                return 0
        except (OSError, ValueError) as exc:
            from ash.core.redaction import redact_text

            print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
            return 2
        parser.error(f"unsupported marketplace action: {args.marketplace_action}")

    if args.command == "diff-mode":
        from ash.commands.config import mutate_config

        try:
            diff_mode_config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                **_config_overrides_from_args(args),
            )
            approval_diff_mode = diff_mode_config.approval_diff_mode
            mutate_config(
                lambda user_config: user_config.__setitem__(
                    "approval_diff_mode", approval_diff_mode
                )
            )
            print(f"Approval diff mode saved: {approval_diff_mode}")
            return 0
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            error = classify_exception(exc)
            print(format_error(error), file=sys.stderr)
            return error.exit_code

    if args.command == "trust":
        from ash.safety.trust import (
            canonical_workspace,
            is_workspace_trusted,
            set_workspace_trusted,
        )

        try:
            if args.action == "status":
                trusted = is_workspace_trusted(args.path)
                print(
                    f"{canonical_workspace(args.path)}: "
                    f"{'trusted' if trusted else 'untrusted'}"
                )
                return 0 if trusted else 1
            trusted = args.action == "add"
            set_workspace_trusted(args.path, trusted)
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(
            f"{canonical_workspace(args.path)}: {'trusted' if trusted else 'untrusted'}"
        )
        return 0

    if args.command == "reset":
        from ash.commands.reset import reset_local_state

        selected = args.config or args.sessions or args.cache or args.all
        if not selected:
            print(
                "Error: choose --config, --sessions, --cache, or --all", file=sys.stderr
            )
            return 2
        confirmed = args.yes
        if not confirmed and not args.ci and sys.stdin.isatty():
            scope = (
                "default-profile config, sessions, and cache; named profiles and "
                "installed extensions will be retained"
                if args.all
                else "the selected default-profile Ash state"
            )
            try:
                confirmed = _read_default_no_confirmation(f"Remove {scope}? [y/N] ")
            except KeyboardInterrupt:
                print(
                    "\nInterrupted before confirmation. Reset cancelled.",
                    file=sys.stderr,
                )
                return 130
        if not confirmed:
            print("Reset cancelled.", file=sys.stderr)
            return 2
        try:
            removed = reset_local_state(
                config=args.config or args.all,
                sessions=args.sessions or args.all,
                cache=args.cache or args.all,
                confirmed=True,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(f"Removed {len(removed)} path(s).")
        return 0

    if args.command == "repair":
        from ash.commands.update import (
            repair_installation,
            require_managed_release_invocation,
        )

        try:
            require_managed_release_invocation()
            return repair_installation(
                current_version=version,
                json_output=args.json,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    if args.command == "update":
        from ash.commands.update import (
            apply_update,
            check_for_update,
            render_update_status,
            require_managed_release_invocation,
        )

        try:
            if args.apply:
                require_managed_release_invocation()
            update_status = check_for_update(current_version=version)
            if args.apply:
                return apply_update(update_status, json_output=args.json)
        except ValueError as exc:
            if args.json:
                print(json.dumps({"error": str(exc)}, sort_keys=True))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(render_update_status(update_status, json_output=args.json))
        return 0

    if args.command == "metrics":
        from ash.commands.storage import render_local_metrics
        from ash.core.session import SessionStore

        try:
            metrics_config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                **_config_overrides_from_args(args),
            )
            store = SessionStore(metrics_config.db_directory / "sessions.db")
            summary = store.local_metrics_summary()
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            return _report_cli_error(exc, json_output=args.json)
        print(render_local_metrics(summary, json_output=args.json))
        return 0

    if args.command == "storage":
        from ash.commands.storage import (
            backup_database,
            check_database,
            create_debug_bundle,
            redact_turn_journal_inputs,
            render_storage_check,
            restore_database,
        )

        storage_config, exit_code = _load_config_or_report(
            json_output=bool(getattr(args, "json", False)),
            **_config_overrides_from_args(args)
        )
        if storage_config is None:
            return exit_code
        database = storage_config.db_directory / "sessions.db"
        if args.storage_action == "check":
            check = check_database(database)
            print(render_storage_check(check, json_output=args.json))
            return 0 if check.ok else 1
        if args.storage_action == "debug-bundle":
            try:
                bundle_path = create_debug_bundle(storage_config, args.destination)
            except (OSError, RuntimeError) as exc:
                return _report_cli_error(exc)
            print(f"Debug bundle created: {bundle_path}")
            return 0
        if args.storage_action == "backup":
            try:
                backup_path = backup_database(database, args.destination)
            except (OSError, RuntimeError) as exc:
                return _report_cli_error(exc)
            print(f"Backup created: {backup_path}")
            return 0
        is_redaction = args.storage_action == "redact-turn-inputs"
        confirmed = args.yes
        if not confirmed and not args.ci and sys.stdin.isatty():
            prompt = (
                (
                    "Stop other Ash processes first. This irreversibly replaces up "
                    "to 5000 logical journal values for this session; no backup is "
                    "created and old copies may remain. Continue? [y/N] "
                )
                if is_redaction
                else "Stop other Ash processes and restore this session backup? [y/N] "
            )
            try:
                confirmed = input(prompt).strip().casefold() in {"y", "yes"}
            except EOFError:
                # A closed input stream is not consent.
                print()
            except KeyboardInterrupt:
                print(
                    "\nInterrupted before confirmation. No session data was changed.",
                    file=sys.stderr,
                )
                return 130
        if is_redaction:
            if not confirmed:
                print(
                    "Legacy turn-input redaction requires explicit confirmation "
                    "(--yes); no journal values were changed.",
                    file=sys.stderr,
                )
                return 2
            try:
                redaction_result = redact_turn_journal_inputs(
                    database,
                    session_id=args.session_id,
                )
            except (OSError, RuntimeError) as exc:
                return _report_cli_error(exc)
            print(
                f"Replaced {redaction_result.replaced_rows} turn input value(s) in the "
                "selected session's journal."
            )
            if redaction_result.more_rows_remain:
                print(
                    "More values remain; rerun this command to process the next "
                    "batch of up to 5000."
                )
            else:
                print("No additional legacy journal input values remain for this session.")
            if not redaction_result.wal_checkpointed:
                print(
                    "The logical update committed, but SQLite could not finish its "
                    "WAL checkpoint; rerun with other Ash processes stopped."
                )
            print(
                "This changes logical journal values only. Existing backups are "
                "untouched, and SQLite remnants may retain earlier bytes."
            )
            return 0
        try:
            restored, preserved = restore_database(
                database, args.backup, confirmed=confirmed
            )
        except (OSError, RuntimeError) as exc:
            return _report_cli_error(exc)
        print(f"Restored: {restored}")
        for path in preserved:
            print(f"Preserved previous data: {path}")
        print(
            "Restart any Ash process that had this session database open before "
            "the restore."
        )
        return 0

    if args.command == "audit":
        from ash.commands.audit import (
            export_audit_log,
            iter_render_audit_records,
            render_audit_verification,
        )

        try:
            audit_config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                **_config_overrides_from_args(args),
            )
            store = SessionStore(audit_config.db_directory / "sessions.db")
            if not store.session_exists(args.audit_session):
                print(
                    f"Error: session not found: {args.audit_session}",
                    file=sys.stderr,
                )
                return 1
            if args.audit_action == "list":
                for chunk in iter_render_audit_records(
                    args.audit_session,
                    store.iter_audit_logs(args.audit_session),
                    json_output=args.json,
                ):
                    sys.stdout.write(chunk)
                sys.stdout.write("\n")
                sys.stdout.flush()
                return 0
            if args.audit_action == "verify":
                errors = store.verify_audit_log(args.audit_session)
                print(
                    render_audit_verification(
                        args.audit_session,
                        errors,
                        json_output=args.json,
                    )
                )
                return 0 if not errors else 1
            exported = export_audit_log(store, args.audit_session, args.output)
            print(f"Audit log exported: {exported}")
            return 0
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            return _report_cli_error(exc, json_output=getattr(args, "json", False))

    if args.command == "cron":
        from ash.automation.store import AutomationError
        from ash.commands.automation import (
            automation_store,
            create_job_from_cli,
            job_payload,
            render_deliveries,
            render_job,
            render_jobs,
            render_runs,
            render_status,
            run_manual,
            run_payload,
            run_worker,
        )
        from ash.safety.trust import is_workspace_trusted

        config, exit_code = _load_config_or_report(
            json_output=args.json,
            **_config_overrides_from_args(args),
        )
        if config is None:
            return exit_code
        json_output = bool(getattr(args, "json", False))
        try:
            if args.cron_action == "status":
                print(render_status(config, json_output=json_output))
                return 0
            if args.cron_action == "worker":
                if not args.once and not json_output:
                    print(
                        "Automation worker active for "
                        f"{config.workspace_root.resolve()}; press Ctrl+C to stop."
                    )

                def report_finished(run: Any) -> None:
                    if args.once:
                        return
                    if json_output:
                        print(
                            json.dumps(
                                {
                                    "event": "automation.run.finished",
                                    "run": run_payload(run),
                                },
                                sort_keys=True,
                            ),
                            flush=True,
                        )
                    else:
                        print(render_runs([run]), flush=True)

                automation_summary = asyncio.run(
                    run_worker(
                        config,
                        once=args.once,
                        on_run_finished=report_finished,
                    )
                )
                if args.once:
                    if json_output:
                        print(json.dumps(automation_summary.to_dict(), sort_keys=True))
                    else:
                        print(
                            f"Completed {automation_summary.completed} due automation "
                            f"run(s): {automation_summary.succeeded} succeeded, "
                            f"{automation_summary.failed} failed, "
                            f"{automation_summary.cancelled} cancelled, "
                            f"{automation_summary.skipped} skipped."
                        )
                if automation_summary.stopped:
                    return 130
                return 0 if automation_summary.ok else 1
            with automation_store(config) as cron_store:
                if args.cron_action == "list":
                    jobs = cron_store.list_jobs(
                        config.workspace_root,
                        include_disabled=args.include_disabled,
                    )
                    print(render_jobs(jobs, json_output=json_output))
                    return 0
                if args.cron_action == "add":
                    if not config.automation_enabled:
                        raise AutomationError(
                            "automation is disabled by user configuration"
                        )
                    if not is_workspace_trusted(config.workspace_root):
                        raise AutomationError(
                            "workspace must be trusted before creating unattended "
                            "automation; run `ash trust add`"
                        )
                    prompt = (
                        read_bounded_text(
                            sys.stdin,
                            MAX_CRON_PROMPT_BYTES,
                            label="automation prompt",
                        )
                        if args.prompt == "-"
                        else str(args.prompt)
                    )
                    job = create_job_from_cli(
                        config,
                        name=args.name,
                        prompt=prompt,
                        at=args.at,
                        every=args.every,
                        cron=args.cron_expression,
                        timezone_name=args.timezone,
                        misfire_grace_seconds=args.misfire_grace,
                        timeout_seconds=args.timeout,
                        token_budget=args.token_budget,
                        webhook_url=args.webhook_url,
                        webhook_secret_env=args.webhook_secret_env,
                    )
                    print(
                        json.dumps(
                            job_payload(job, include_prompt=True), sort_keys=True
                        )
                        if json_output
                        else f"Created automation {job.name} ({job.job_id})."
                    )
                    return 0
                if args.cron_action == "show":
                    shown_job = cron_store.get_job(
                        args.job, workspace=config.workspace_root
                    )
                    if shown_job is None:
                        raise AutomationError(f"automation not found: {args.job}")
                    print(render_job(shown_job, json_output=json_output))
                    return 0
                if args.cron_action in {"pause", "resume"}:
                    if args.cron_action == "resume" and not config.automation_enabled:
                        raise AutomationError(
                            "automation is disabled by user configuration"
                        )
                    if args.cron_action == "resume" and not is_workspace_trusted(
                        config.workspace_root
                    ):
                        raise AutomationError(
                            "workspace must be trusted before resuming unattended "
                            "automation; run `ash trust add`"
                        )
                    changed_job = cron_store.set_enabled(
                        args.job,
                        workspace=config.workspace_root,
                        enabled=args.cron_action == "resume",
                    )
                    print(
                        json.dumps(job_payload(changed_job), sort_keys=True)
                        if json_output
                        else (
                            f"{args.cron_action.title()}d automation "
                            f"{changed_job.name}."
                        )
                    )
                    return 0
                if args.cron_action == "remove":
                    confirmed = args.yes
                    if not confirmed and not args.ci and sys.stdin.isatty():
                        confirmed = _read_default_no_confirmation(
                            f"Remove automation {args.job}? [y/N] "
                        )
                    if not confirmed:
                        raise AutomationError(
                            "automation removal cancelled; pass --yes"
                        )
                    removed_job = cron_store.remove_job(
                        args.job, workspace=config.workspace_root
                    )
                    print(
                        json.dumps(
                            {
                                "removed": True,
                                "job_id": removed_job.job_id,
                                "name": removed_job.name,
                            },
                            sort_keys=True,
                        )
                        if json_output
                        else (
                            f"Removed automation {removed_job.name} "
                            f"({removed_job.job_id})."
                        )
                    )
                    return 0
                if args.cron_action == "history":
                    job_id = None
                    if args.job:
                        history_job = cron_store.get_job(
                            args.job,
                            workspace=config.workspace_root,
                            include_deleted=True,
                        )
                        if history_job is None:
                            raise AutomationError(f"automation not found: {args.job}")
                        job_id = history_job.job_id
                    runs = cron_store.list_runs(
                        workspace=config.workspace_root,
                        job_id=job_id,
                        limit=args.limit,
                    )
                    print(render_runs(runs, json_output=json_output))
                    return 0
                if args.cron_action == "deliveries":
                    job_id = None
                    if args.job:
                        delivery_job = cron_store.get_job(
                            args.job,
                            workspace=config.workspace_root,
                            include_deleted=True,
                        )
                        if delivery_job is None:
                            raise AutomationError(f"automation not found: {args.job}")
                        job_id = delivery_job.job_id
                    deliveries = cron_store.list_deliveries(
                        workspace=config.workspace_root,
                        job_id=job_id,
                        limit=args.limit,
                    )
                    print(render_deliveries(deliveries, json_output=json_output))
                    return 0
                if args.cron_action == "cancel":
                    run = cron_store.get_run(args.run_id)
                    if (
                        run is None
                        or cron_store.get_job(
                            run.job_id, workspace=config.workspace_root
                        )
                        is None
                    ):
                        raise AutomationError(
                            f"automation run not found: {args.run_id}"
                        )
                    if run.status != "running":
                        raise AutomationError(
                            f"automation run is not running: {args.run_id} "
                            f"(status={run.status})"
                        )
                    run = cron_store.request_cancel(
                        args.run_id, workspace=config.workspace_root
                    )
                    print(
                        json.dumps(run_payload(run), sort_keys=True)
                        if json_output
                        else f"Cancellation requested for {run.run_id}."
                    )
                    return 0
            if args.cron_action == "run":
                if not is_workspace_trusted(config.workspace_root):
                    raise AutomationError(
                        "workspace must be trusted before running unattended "
                        "automation; run `ash trust add`"
                    )
                run = asyncio.run(run_manual(config, args.job))
                print(
                    json.dumps(run_payload(run), sort_keys=True)
                    if json_output
                    else render_runs([run])
                )
                return 0 if run.status == "succeeded" else 1
        except KeyboardInterrupt:
            if not json_output:
                print("Interrupted.", file=sys.stderr)
            return 130
        except (AutomationError, OSError, ValueError) as exc:
            if json_output:
                print(json.dumps({"error": str(exc)}, sort_keys=True))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

    if args.command == "sessions":
        from ash.core.activity import MAX_TIMELINE_EVENTS
        from ash.core.session import (
            SessionResolutionError,
            prepare_session_message_search,
            validate_session_list_limit,
        )
        from ash.commands.sessions import (
            list_session_summaries,
            render_recovery_reports,
            render_session_activity,
            render_session_search_hits,
            render_session_summaries,
            render_session_tree,
        )

        try:
            sessions_config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                **_config_overrides_from_args(args),
            )
            action = args.sessions_action
            if args.handoff is not None and action != "restart-context":
                raise ValueError("--handoff requires sessions restart-context")
            if action == "restart-context" and (
                not args.session or args.handoff is None or args.all_projects
            ):
                raise ValueError(
                    "sessions restart-context requires --session ID and "
                    "--handoff TEXT in the source workspace"
                )
            argument_error = None
            if action == "activity":
                if args.all_projects:
                    argument_error = "session activity is scoped to the current project"
                elif not 1 <= args.limit <= MAX_TIMELINE_EVENTS or args.after_sequence < 0:
                    argument_error = (
                        f"activity requires --limit 1..{MAX_TIMELINE_EVENTS} and "
                        "--after-sequence >= 0"
                    )
            elif action == "search":
                if args.all_projects:
                    argument_error = "transcript search is scoped to the current project"
                elif not args.query.strip():
                    argument_error = "sessions search requires --query TEXT"
            elif action == "list":
                if args.session:
                    argument_error = (
                        "--session requires 'sessions tree' or 'sessions recovery' "
                        "or 'sessions activity'"
                    )
                elif args.limit < 1:
                    argument_error = "limit must be positive"
            if argument_error is not None:
                if not args.json:
                    print(f"Error: {argument_error}", file=sys.stderr)
                    return 2

                from ash.exceptions import AshError, ErrorCategory

                return _report_cli_error(
                    AshError(
                        argument_error,
                        category=ErrorCategory.SESSION,
                        remedy="Run `ash sessions --help` for supported options.",
                        exit_code=2,
                    ),
                    json_output=True,
                )

            # Validate query bounds before construction can create or upgrade storage.
            if action == "list":
                validate_session_list_limit(args.limit)
            elif action == "search":
                prepare_session_message_search(args.query, args.limit)

            if not (action == "list" and args.all_projects):
                _require_existing_workspace(sessions_config.workspace_root)
            if no_color_logging:
                configure_logging(no_color=True)

            store = SessionStore(sessions_config.db_directory / "sessions.db")
            if action == "restart-context":
                from ash.core.context_continuation import restart_context_with_handoff
                from ash.safety.guard import SafetyGuard

                guard = SafetyGuard(sessions_config.workspace_root)
                source = store.resolve_session(args.session, str(guard.project_root))
                child = restart_context_with_handoff(
                    store, guard, source.session_id, args.handoff
                )
                if args.json:
                    print(json.dumps({
                        "session_id": child.session_id,
                        "parent_session_id": source.session_id,
                    }))
                else:
                    print(
                        f"Created a fresh reasoning window {child.session_id} "
                        f"from {source.session_id}.\n"
                        f"Resume it with `ash --resume {child.session_id}`."
                    )
                return 0
            if action == "tree":
                try:
                    selected_summary = (
                        store.resolve_session(
                            args.session, str(sessions_config.workspace_root)
                        )
                        if args.session
                        else store.latest_session(str(sessions_config.workspace_root))
                    )
                    if selected_summary is None:
                        raise SessionResolutionError("no sessions found in this project")
                    tree = store.session_tree(selected_summary.session_id)
                except (KeyError, SessionResolutionError) as exc:
                    return _report_session_selection_error(exc, json_output=args.json)
                print(render_session_tree(tree, json_output=args.json))
                return 0
            if action == "recovery":
                try:
                    selected_summary = (
                        store.resolve_session(
                            args.session, str(sessions_config.workspace_root)
                        )
                        if args.session
                        else store.latest_session(str(sessions_config.workspace_root))
                    )
                    if selected_summary is None:
                        raise SessionResolutionError("no sessions found in this project")
                    reports = store.interrupted_recovery_reports(
                        selected_summary.session_id
                    )
                except (KeyError, SessionResolutionError) as exc:
                    return _report_session_selection_error(exc, json_output=args.json)
                print(render_recovery_reports(reports, json_output=args.json))
                return 0
            if action == "activity":
                try:
                    selected_summary = (
                        store.resolve_session(
                            args.session, str(sessions_config.workspace_root)
                        )
                        if args.session
                        else store.latest_session(str(sessions_config.workspace_root))
                    )
                    if selected_summary is None:
                        raise SessionResolutionError("no sessions found in this project")
                    page = store.list_runtime_events(
                        selected_summary.session_id,
                        after_sequence=args.after_sequence,
                        limit=args.limit + 1,
                    )
                except (KeyError, SessionResolutionError) as exc:
                    return _report_session_selection_error(exc, json_output=args.json)
                print(
                    render_session_activity(
                        selected_summary.session_id,
                        page[: args.limit],
                        after_sequence=args.after_sequence,
                        has_more=len(page) > args.limit,
                        last_incomplete_turn_reason=store.latest_incomplete_turn_reason(
                            selected_summary.session_id
                        ),
                        json_output=args.json,
                    )
                )
                return 0
            if action == "search":
                hits = store.search_session_messages(
                    project_path=sessions_config.workspace_root,
                    query=args.query,
                    limit=args.limit,
                )
                print(render_session_search_hits(hits, json_output=args.json))
                return 0
            sessions = list_session_summaries(
                store,
                project_path=str(sessions_config.workspace_root),
                all_projects=args.all_projects,
                limit=args.limit,
                query=args.query,
            )
            print(render_session_summaries(sessions, json_output=args.json))
            return 0
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            return _report_cli_error(exc, json_output=args.json)

    if args.command == "plans":
        from ash.commands.plans import (
            MAX_PLAN_LIST_LIMIT,
            list_plans,
            render_plan_detail,
            render_plan_summaries,
            render_updated_plan_item,
            show_plan,
            update_plan_item,
        )

        try:
            plans_config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                **_config_overrides_from_args(args),
            )
            action = args.plans_action
            if action == "list" and not 1 <= args.limit <= MAX_PLAN_LIST_LIMIT:
                print(
                    f"Error: limit must be between 1 and {MAX_PLAN_LIST_LIMIT}",
                    file=sys.stderr,
                )
                return 2
            if action == "update" and args.item_idx < 1:
                print("Error: item index must be positive", file=sys.stderr)
                return 2

            store = SessionStore(plans_config.db_directory / "sessions.db")
            if action == "list":
                print(
                    render_plan_summaries(
                        list_plans(
                            store,
                            project_path=str(plans_config.workspace_root),
                            all_projects=args.all_projects,
                            limit=args.limit,
                        ),
                        json_output=args.json,
                    )
                )
            elif action == "show":
                print(
                    render_plan_detail(
                        show_plan(store, args.sprint_id),
                        json_output=args.json,
                    )
                )
            else:
                print(
                    render_updated_plan_item(
                        update_plan_item(
                            store,
                            args.sprint_id,
                            args.item_idx,
                            args.status,
                            notes=args.notes,
                        ),
                        json_output=args.json,
                    )
                )
            return 0
        except KeyError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            return _report_cli_error(exc, json_output=args.json)

    if args.command == "permissions":
        from ash.commands.permissions import (
            add_cli_permission_rule,
            clear_permission_grants,
            remove_cli_permission_rule,
            render_permission_modes,
            render_permission_rules,
            revoke_permission_grant,
        )
        from ash.safety.grants import load_permission_rules

        permissions_config, exit_code = _load_config_or_report(
            json_output=getattr(args, "json", False),
            **_config_overrides_from_args(args)
        )
        if permissions_config is None:
            return exit_code
        workspace = permissions_config.workspace_root
        action = args.permissions_action or "status"
        try:
            if action == "modes":
                print(
                    render_permission_modes(
                        permissions_config.safety_tier,
                        json_output=getattr(args, "json", False),
                    )
                )
                return 0
            if action == "status":
                from ash.safety.grants import load_managed_permission_rules

                load_managed_permission_rules(workspace)
            if action in {"allow", "ask", "deny"}:
                _, rules = add_cli_permission_rule(
                    workspace,
                    action,
                    args.tool_name,
                    exact=args.exact,
                    contains=args.contains,
                    maximum=args.maximum,
                    in_set=getattr(args, "in"),
                    prefix=args.prefix,
                    path_prefix=args.path_prefix,
                    path_glob=args.path_glob,
                    suffix=args.suffix,
                    domain=args.domain,
                    command_prefix=args.command_prefix,
                    except_files=getattr(args, "except_files", None),
                )
            elif action == "revoke":
                revoke_permission_grant(workspace, args.tool_name)
                rules = load_permission_rules(workspace)
            elif action == "remove":
                rules = remove_cli_permission_rule(workspace, args.rule_id)
            elif action == "clear":
                confirmed = args.yes
                if not confirmed and not args.ci and sys.stdin.isatty():
                    try:
                        confirmed = _read_default_no_confirmation(
                            f"Clear all saved user permission rules for {workspace.resolve()} "
                            "(allow, ask and deny)? Managed policy stays in place. [y/N] "
                        )
                    except KeyboardInterrupt:
                        print(
                            "\nInterrupted before confirmation. Permission grant clear cancelled.",
                            file=sys.stderr,
                        )
                        return 130
                if not confirmed:
                    print("Permission grant clear cancelled.", file=sys.stderr)
                    return 2
                clear_permission_grants(workspace)
                rules = []
            else:
                rules = load_permission_rules(workspace)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(
            render_permission_rules(
                workspace,
                rules,
                json_output=getattr(args, "json", False),
            )
        )
        return 0

    if args.command == "agents":
        from ash.agents.tasks import AgentTaskError
        from ash.agents.worktree import WorktreeError
        from ash.commands.agents import (
            apply_agent_branch,
            cancel_agent_graph,
            discard_agent_branch,
            list_agent_approvals,
            list_agent_messages,
            list_agent_branches,
            list_agent_reports,
            list_agent_statuses,
            list_agent_task_events,
            list_agent_tasks,
            render_agent_approvals,
            render_agent_messages,
            render_agent_branches,
            render_agent_reports,
            render_agent_statuses,
            render_agent_task_events,
            render_agent_tasks,
            render_cancelled_agent_graph,
            render_resolved_agent_approval,
            render_sent_agent_message,
            resolve_agent_approval,
            send_agent_message,
        )

        json_output = bool(getattr(args, "json", False))
        agents_config, exit_code = _load_config_or_report(
            json_output=json_output,
            **_config_overrides_from_args(args)
        )
        if agents_config is None:
            return exit_code
        database = agents_config.db_directory / "agents.db"
        worktree_storage = agents_config.db_directory / "worktrees"
        try:
            if args.agents_action == "list":
                print(
                    render_agent_statuses(
                        list_agent_statuses(
                            database,
                            workspace=agents_config.workspace_root,
                        ),
                        json_output=json_output,
                    )
                )
            elif args.agents_action == "reports":
                print(
                    render_agent_reports(
                        list_agent_reports(
                            database,
                            limit=args.limit,
                            workspace=agents_config.workspace_root,
                        ),
                        json_output=json_output,
                    )
                )
            elif args.agents_action == "tasks":
                print(
                    render_agent_tasks(
                        list_agent_tasks(
                            database,
                            workspace=agents_config.workspace_root,
                            task_state=args.state,
                            owner_agent_id=args.owner,
                            graph_id=args.graph_id,
                            limit=args.limit,
                        ),
                        json_output=json_output,
                    )
                )
            elif args.agents_action == "cancel":
                if not args.yes:
                    print(
                        "Error: cancelling an agent graph requires --yes",
                        file=sys.stderr,
                    )
                    return 2
                print(
                    render_cancelled_agent_graph(
                        cancel_agent_graph(
                            database,
                            workspace=agents_config.workspace_root,
                            graph_id=args.graph_id,
                            reason=args.reason,
                        ),
                        json_output=json_output,
                    )
                )
            elif args.agents_action == "events":
                print(
                    render_agent_task_events(
                        list_agent_task_events(
                            database,
                            workspace=agents_config.workspace_root,
                            task_id=args.task_id,
                            event_type=args.event_type,
                            after_sequence=args.after_sequence,
                            limit=args.limit,
                        ),
                        json_output=json_output,
                    )
                )
            elif args.agents_action == "branches":
                branches = asyncio.run(
                    list_agent_branches(
                        agents_config.workspace_root,
                        worktree_storage,
                    )
                )
                if json_output:
                    print(
                        json.dumps(
                            {
                                "branches": [
                                    {"branch": branch, "commit": commit}
                                    for branch, commit in branches
                                ]
                            },
                            sort_keys=True,
                        )
                    )
                else:
                    print(render_agent_branches(branches))
            elif args.agents_action == "apply":
                commit = asyncio.run(
                    apply_agent_branch(
                        agents_config.workspace_root,
                        worktree_storage,
                        args.branch,
                    )
                )
                print(f"Applied {args.branch} ({commit[:12]}).")
            elif args.agents_action == "discard":
                if not args.yes:
                    print(
                        "Error: discarding an agent branch requires --yes",
                        file=sys.stderr,
                    )
                    return 2
                asyncio.run(
                    discard_agent_branch(
                        agents_config.workspace_root,
                        worktree_storage,
                        args.branch,
                    )
                )
                print(f"Discarded {args.branch}.")
            else:
                if args.agents_action == "messages":
                    print(
                        render_agent_messages(
                            list_agent_messages(
                                database,
                                workspace=agents_config.workspace_root,
                                recipient_id=args.recipient,
                                undelivered_only=not args.all_messages,
                                limit=args.limit,
                            ),
                            json_output=json_output,
                        )
                    )
                elif args.agents_action == "approvals":
                    print(
                        render_agent_approvals(
                            list_agent_approvals(
                                database,
                                workspace=agents_config.workspace_root,
                                pending_only=not args.all_approvals,
                                limit=args.limit,
                            ),
                            json_output=json_output,
                        )
                    )
                elif args.agents_action in {"approve", "deny"}:
                    print(
                        render_resolved_agent_approval(
                            resolve_agent_approval(
                                database,
                                workspace=agents_config.workspace_root,
                                request_id=args.request_id,
                                approved=args.agents_action == "approve",
                                feedback=(
                                    args.feedback if args.agents_action == "deny" else ""
                                ),
                            ),
                            json_output=json_output,
                        )
                    )
                else:
                    print(
                        render_sent_agent_message(
                            send_agent_message(
                                database,
                                workspace=agents_config.workspace_root,
                                recipient_id=args.recipient,
                                sender_id=args.sender,
                                message_type=args.message_type,
                                content=args.content,
                                json_content=args.json_content,
                                require_registered=not args.force,
                            ),
                            json_output=json_output,
                        )
                    )
        except (AgentTaskError, ValueError, WorktreeError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "extensions":
        from ash.commands.extensions import (
            inspect_plugin,
            render_catalog_search,
            render_plugin_inspection,
            search_catalog_plugins,
            manage_local_plugin,
            render_plugin_update_all,
            safe_plugin_diagnostic,
            update_all_local_plugins,
            update_local_plugin,
            validate_plugin_for_author,
            render_extension_inventory,
            render_plugin_action,
        )
        from ash.plugins.inventory import discover_extensions
        from ash.plugins.errors import PluginLifecycleError
        from ash.plugins.catalog import PluginCatalogError

        action = args.extensions_action
        if action in {"inspect", "validate"}:
            if not args.extensions_target:
                print(
                    f"Error: `ash extensions {action}` requires a target",
                    file=sys.stderr,
                )
                return 2
            if (
                args.replace
                or args.yes
                or args.extensions_all
                or args.ref
                or args.catalog
            ):
                print(
                    f"Error: `ash extensions {action}` accepts only TARGET and --json",
                    file=sys.stderr,
                )
                return 2
            try:
                if action == "validate":
                    result = validate_plugin_for_author(args.extensions_target)
                else:
                    extension_config, exit_code = _load_config_or_report(
                        json_output=args.json,
                        **_config_overrides_from_args(args),
                    )
                    if extension_config is None:
                        return exit_code
                    result = inspect_plugin(
                        args.extensions_target,
                        workspace=extension_config.workspace_root,
                    )
                print(render_plugin_inspection(result, json_output=args.json))
            except (OSError, PluginLifecycleError, ValueError) as exc:
                print(f"Error: {safe_plugin_diagnostic(exc)}", file=sys.stderr)
                return 2
            return 0
        if action in {"search", "install", "update", "enable", "disable", "uninstall"}:
            if args.extensions_all and action != "update":
                print("Error: --all is only valid with update", file=sys.stderr)
                return 2
            if action == "update" and args.extensions_all and args.extensions_target:
                print(
                    "Error: update accepts a target or --all, not both",
                    file=sys.stderr,
                )
                return 2
            if (
                not args.extensions_target
                and action != "search"
                and not (action == "update" and args.extensions_all)
            ):
                print(
                    f"Error: `ash extensions {action}` requires a target",
                    file=sys.stderr,
                )
                return 2
            if args.replace and action != "install":
                print("Error: --replace is only valid with install", file=sys.stderr)
                return 2
            if args.ref and action == "update":
                print("Error: --ref is only valid with install", file=sys.stderr)
                return 2
            if args.catalog and action not in {"search", "install", "update"}:
                print(
                    "Error: --catalog is only valid with search, install, or update",
                    file=sys.stderr,
                )
                return 2
            if args.yes and action != "uninstall":
                print("Error: --yes is only valid with uninstall", file=sys.stderr)
                return 2
            try:
                catalog_selection = args.catalog
                if action in {"search", "install", "update"} and not catalog_selection:
                    from ash.commands.marketplace import (
                        registered_marketplace_selection,
                    )

                    configured_marketplaces = registered_marketplace_selection()
                    if configured_marketplaces:
                        catalog_selection = configured_marketplaces
                if action == "search":
                    catalogs, entries = search_catalog_plugins(
                        args.extensions_target or "",
                        catalog=catalog_selection,
                    )
                    print(
                        render_catalog_search(
                            catalogs,
                            entries,
                            json_output=args.json,
                        )
                    )
                elif action == "update":
                    if args.extensions_all:
                        result = update_all_local_plugins(catalog=catalog_selection)
                        print(render_plugin_update_all(result, json_output=args.json))
                        if result["errors"]:
                            return 1
                    else:
                        result = update_local_plugin(
                            args.extensions_target,
                            catalog=catalog_selection,
                        )
                        print(render_plugin_action(result, json_output=args.json))
                else:
                    result = manage_local_plugin(
                        action,
                        args.extensions_target,
                        replace=args.replace,
                        confirmed=args.yes,
                        git_ref=args.ref,
                        catalog=catalog_selection,
                    )
                    print(render_plugin_action(result, json_output=args.json))
            except (OSError, PluginCatalogError, PluginLifecycleError) as exc:
                print(f"Error: {safe_plugin_diagnostic(exc)}", file=sys.stderr)
                return 2
        else:
            if (
                args.extensions_target
                or args.replace
                or args.yes
                or args.extensions_all
                or args.ref
                or args.catalog
            ):
                print(
                    "Error: inventory actions do not accept lifecycle arguments",
                    file=sys.stderr,
                )
                return 2
            extension_config, exit_code = _load_config_or_report(
                json_output=args.json,
                **_config_overrides_from_args(args)
            )
            if extension_config is None:
                return exit_code
            inventory = discover_extensions(extension_config.workspace_root)
            print(
                render_extension_inventory(
                    inventory,
                    kind=action,
                    json_output=args.json,
                )
            )
        return 0

    if args.command == "acp":
        try:
            from acp import PROTOCOL_VERSION
            from ash.server.acp import run_acp_agent
        except ModuleNotFoundError as exc:
            if exc.name == "acp" or (exc.name or "").startswith("acp."):
                from ash.install import pipx_install_command

                print(
                    f"Error: ACP support requires `{pipx_install_command('acp')}`.",
                    file=sys.stderr,
                )
                return 2
            raise
        if args.check:
            print(f"Ash ACP protocol v{PROTOCOL_VERSION} is ready.")
            return 0
        try:
            asyncio.run(run_acp_agent())
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Error: ACP server failed: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "a2a":
        try:
            from a2a.client.errors import A2AClientError
            from a2a.utils.constants import PROTOCOL_VERSION_1_0
            from a2a.utils.errors import A2AError
            from ash.commands.a2a import inspect_a2a, send_a2a, serve_a2a
            from ash.core.redaction import redact_urls_in_text
            from httpx import HTTPError
        except ModuleNotFoundError as exc:
            if exc.name == "a2a" or (exc.name or "").startswith("a2a."):
                from ash.install import pipx_install_command

                print(
                    f"Error: A2A support requires `{pipx_install_command('a2a')}`.",
                    file=sys.stderr,
                )
                return 2
            raise
        if args.a2a_action == "check":
            print(f"Ash A2A protocol v{PROTOCOL_VERSION_1_0} is ready.")
            return 0
        try:
            operation = {
                "serve": serve_a2a,
                "inspect": inspect_a2a,
                "send": send_a2a,
            }[args.a2a_action]
            return asyncio.run(operation(args))
        except KeyboardInterrupt:
            return 130
        except (
            A2AClientError,
            A2AError,
            HTTPError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            print(
                f"Error: A2A operation failed: {redact_urls_in_text(str(exc))}",
                file=sys.stderr,
            )
            return 2

    if args.command == "serve":
        from ash.commands.serve import serve_http

        try:
            return asyncio.run(serve_http(args))
        except KeyboardInterrupt:
            return 130
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            error = classify_exception(exc)
            print(format_error(error), file=sys.stderr)
            return error.exit_code

    if args.command == "remote":
        from ash.commands.remote import RemoteClientError, run_remote
        from ash.core.redaction import redact_urls_in_text

        try:
            return asyncio.run(run_remote(args))
        except KeyboardInterrupt:
            return 130
        except (OSError, RemoteClientError, RuntimeError, ValueError) as exc:
            print(
                "Error: remote Ash operation failed: "
                + redact_urls_in_text(str(exc)),
                file=sys.stderr,
            )
            return 2

    if args.command == "mcp":
        from ash.commands.mcp import (
            parse_key_value_options,
            probe_mcp_server,
            render_mcp_probe,
            render_mcp_servers,
            validate_persisted_mcp_credentials,
        )
        from ash.mcp.server import MCPServerConfig, load_mcp_servers, save_mcp_servers

        path = Path.cwd() / ".mcp.json"
        json_output = bool(getattr(args, "json", False))
        try:
            servers = load_mcp_servers(path)
        except (OSError, ValueError) as exc:
            return _report_cli_error(
                AshConfigError(f"invalid MCP configuration: {exc}"),
                json_output=json_output,
            )
        if args.action in {"list", "status"}:
            print(render_mcp_servers(servers, json_output=args.json))
            return 0
        if args.action == "probe":
            if (
                not math.isfinite(args.timeout)
                or args.timeout <= 0
                or args.timeout > 300
            ):
                print(
                    "Error: --timeout must be greater than 0 and at most 300 seconds.",
                    file=sys.stderr,
                )
                return 2
            mcp_config = servers.get(args.server_name)
            if mcp_config is None:
                print(
                    f"Error: MCP server {args.server_name!r} is not configured.",
                    file=sys.stderr,
                )
                return 2
            try:
                result = asyncio.run(
                    probe_mcp_server(
                        mcp_config,
                        workspace=Path.cwd(),
                        timeout=args.timeout,
                    )
                )
            except KeyboardInterrupt:
                return 130
            except Exception as exc:  # noqa: BLE001 - stable MCP probe boundary
                print(
                    f"Error: MCP probe failed for {args.server_name}: "
                    f"{safe_mcp_diagnostic(exc)}",
                    file=sys.stderr,
                )
                return 1
            print(render_mcp_probe(result, json_output=args.json))
            return 0
        if not args.server_name:
            print("Error: server name is required.", file=sys.stderr)
            return 2
        if args.action == "remove":
            if args.server_name not in servers:
                print(
                    f"Error: MCP server {args.server_name!r} is not configured.",
                    file=sys.stderr,
                )
                return 2
            del servers[args.server_name]
            save_mcp_servers(servers, path)
            print(f"Removed MCP server {args.server_name}.")
            return 0
        if args.action in {"login", "logout"}:
            mcp_config = servers.get(args.server_name)
            if mcp_config is None:
                print(
                    f"Error: MCP server {args.server_name!r} is not configured.",
                    file=sys.stderr,
                )
                return 2
            if mcp_config.auth != "oauth":
                print(
                    f"Error: MCP server {args.server_name!r} does not use OAuth.",
                    file=sys.stderr,
                )
                return 2
            from ash.mcp.oauth import (
                MCPOAuthError,
                MCPOAuthTokenStore,
                authorize_mcp_server,
            )

            oauth_store = MCPOAuthTokenStore(args.server_name)
            if args.action == "logout":
                try:
                    credentials_removed = oauth_store.remove()
                except MCPOAuthError as exc:
                    print(
                        f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                    )
                    return 2
                print(
                    f"Removed OAuth credentials for MCP server {args.server_name}."
                    if credentials_removed
                    else f"No OAuth credentials stored for {args.server_name}."
                )
                return 0
            if (
                not math.isfinite(args.timeout)
                or args.timeout <= 0
                or args.timeout > 1800
            ):
                print(
                    "Error: --timeout must be greater than 0 and at most 1800 seconds.",
                    file=sys.stderr,
                )
                return 2
            try:
                opener = (lambda url: False) if args.no_browser else webbrowser.open
                asyncio.run(
                    authorize_mcp_server(
                        args.server_name,
                        mcp_config.resolved_url,
                        oauth_config=mcp_config.resolved_oauth,
                        store=oauth_store,
                        open_browser=opener,
                        timeout_seconds=args.timeout,
                        manual_paste=True,
                        requested_scope=args.scope,
                    )
                )
            except (MCPOAuthError, OSError, ValueError) as exc:
                print(
                    f"Error: {safe_mcp_diagnostic(exc)}", file=sys.stderr
                )
                return 2
            print(f"Authorized MCP server {args.server_name}.")
            return 0
        command_parts = list(args.server_command)
        if command_parts[:1] == ["--"]:
            command_parts = command_parts[1:]
        if args.transport == "stdio" and not command_parts:
            print(
                "Error: stdio MCP add requires '-- command [args...]'.", file=sys.stderr
            )
            return 2
        if args.transport != "stdio" and not args.url:
            print("Error: HTTP/SSE MCP add requires --url.", file=sys.stderr)
            return 2
        try:
            env = parse_key_value_options(args.env, label="--env")
            headers = parse_key_value_options(args.header, label="--header")
            validate_persisted_mcp_credentials(
                env=env,
                headers=headers,
                command_parts=command_parts,
            )
            secret_env = args.oauth_client_secret_env.strip()
            if secret_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", secret_env):
                raise ValueError(
                    "--oauth-client-secret-env must be an environment variable name"
                )
            oauth_client_id = args.oauth_client_id.strip()
            oauth_client_metadata_url = args.oauth_client_metadata_url.strip()
            oauth_issuer = args.oauth_issuer.strip()
            if oauth_client_id and not oauth_issuer:
                raise ValueError("--oauth-client-id requires --oauth-issuer")
            if oauth_client_id and oauth_client_metadata_url:
                raise ValueError(
                    "--oauth-client-id and --oauth-client-metadata-url are mutually exclusive"
                )
            oauth = {
                key: value
                for key, value in {
                    "client_id": oauth_client_id,
                    "client_secret": f"${{{secret_env}}}" if secret_env else "",
                    "client_metadata_url": oauth_client_metadata_url,
                    "issuer": oauth_issuer,
                    "scope": args.oauth_scope,
                    "redirect_port": args.oauth_redirect_port,
                }.items()
                if value not in {"", 0}
            }
            servers[args.server_name] = MCPServerConfig(
                name=args.server_name,
                command=command_parts[0] if command_parts else "",
                args=command_parts[1:],
                env=env,
                transport=args.transport,
                url=args.url,
                headers=headers,
                auth=args.auth,
                oauth=oauth,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        save_mcp_servers(servers, path)
        if args.json:
            print(
                render_mcp_servers(
                    {args.server_name: servers[args.server_name]},
                    json_output=True,
                )
            )
        else:
            print(f"Added MCP server {args.server_name}.")
        return 0

    runtime_overrides = _config_overrides_from_args(args)

    runtime_event_output = (
        args.prompt is not None
        and args.output_format in {"json", "stream-json"}
    )
    structured_schema: dict[str, Any] | None = None
    if args.json_schema is not None:
        try:
            structured_schema = _load_json_schema(args.json_schema)
        except ValueError as exc:
            from ash.exceptions import AshError, ErrorCategory

            return _report_cli_error(
                AshError(
                    str(exc),
                    category=ErrorCategory.OUTPUT,
                    remedy="Supply a valid JSON Schema document with --json-schema.",
                ),
                event_output=runtime_event_output,
            )
        except Exception as exc:  # noqa: BLE001 - preserve the CLI error boundary
            return _report_cli_error(exc, event_output=runtime_event_output)
    loaded_config, config_exit_code = _load_config_or_report(
        require_workspace=True,
        event_output=runtime_event_output,
        **runtime_overrides,
    )
    if loaded_config is None:
        return config_exit_code
    config = loaded_config

    from ash.safety.trust import (
        set_workspace_trusted,
        workspace_trust_state,
    )

    trust_state = workspace_trust_state(config.workspace_root)
    workspace_trusted = trust_state == "trusted"
    loaded_config, config_exit_code = _load_config_or_report(
        require_workspace=True,
        event_output=runtime_event_output,
        _workspace_trust_override=workspace_trusted,
        **runtime_overrides,
    )
    if loaded_config is None:
        return config_exit_code
    config = loaded_config
    if (
        trust_state == "unknown"
        and args.prompt is None
        and not args.ci
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        print(
            "Project-controlled extensions are disabled until you trust this workspace. "
            "Trust enables project .ash extensions, hooks, instructions, and managed "
            "executable configuration.",
            flush=True,
        )
        try:
            answer = input(
                f"Trust project-controlled Ash configuration in "
                f"{terminal_safe_text(str(config.workspace_root.resolve()), single_line=True)}? [y/N] "
            ).strip().casefold()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if answer in {"y", "yes"}:
            try:
                set_workspace_trusted(config.workspace_root, True)
            except (OSError, ValueError) as exc:
                from ash.exceptions import AshError, ErrorCategory

                return _report_cli_error(
                    AshError(
                        f"Could not confirm that workspace trust was saved: {exc}",
                        category=ErrorCategory.CONFIG,
                        remedy=(
                            "Run `ash trust status` from the project root to check "
                            "the recorded decision, then fix the Ash state directory "
                            "before retrying."
                        ),
                        exit_code=2,
                    )
                )
            workspace_trusted = True
            loaded_config, config_exit_code = _load_config_or_report(
                require_workspace=True,
                event_output=runtime_event_output,
                _workspace_trust_override=True,
                **runtime_overrides,
            )
            if loaded_config is None:
                return config_exit_code
            config = loaded_config
        else:
            workspace_trusted = False
            try:
                set_workspace_trusted(config.workspace_root, False)
            except (OSError, ValueError) as exc:
                print(
                    "Warning: could not remember the untrusted workspace decision: "
                    f"{terminal_safe_text(str(exc), single_line=True)}",
                    file=sys.stderr,
                )
            loaded_config, config_exit_code = _load_config_or_report(
                require_workspace=True,
                event_output=runtime_event_output,
                _workspace_trust_override=False,
                **runtime_overrides,
            )
            if loaded_config is None:
                return config_exit_code
            config = loaded_config

    _emit_config_diagnostics(config)

    # First-run detection runs after trust so a trusted project model layer is
    # active immediately. Credentials and provider endpoints remain user-owned.
    from ash.commands.setup import _has_provider_configured

    if not _has_provider_configured(config):
        saved_session_hint = ""
        if args.resume is not None or args.continue_session or args.session is not None:
            saved_session_hint = (
                " Run 'ash sessions list' from the same project to find saved "
                "sessions without a configured provider."
            )
            if args.profile is not None or args.db_directory is not None:
                saved_session_hint += (
                    " Keep the same --profile or --db-directory options, if supplied."
                )
        if (
            args.prompt is not None
            or not sys.stdin.isatty()
            or not sys.stdout.isatty()
        ):
            return _report_cli_error(
                AshConfigError(
                    "Ash is not configured. Run 'ash setup' in an interactive terminal."
                    + saved_session_hint
                ),
                event_output=runtime_event_output,
            )
        print(
            "Ash is not configured yet. "
            "Run 'ash setup' to choose an inference provider and model."
            + saved_session_hint,
            flush=True,
        )
        try:
            reply = input("Press Enter to run setup, or type 'q' to exit: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if reply.casefold() in {"q", "quit", "exit"}:
            return 0
        from ash.commands.setup import cmd_setup

        setup_code = cmd_setup(
            argparse.Namespace(section="model", quick=True, non_interactive=False)
        )
        if setup_code != 0:
            return setup_code
        loaded_config, config_exit_code = _load_config_or_report(
            require_workspace=True,
            event_output=runtime_event_output,
            **runtime_overrides
        )
        if loaded_config is None:
            return config_exit_code
        config = loaded_config
        if not _has_provider_configured(config):
            print(
                "Ash is still not configured. Run 'ash setup' to complete provider setup.",
                file=sys.stderr,
            )
            return 2

    from ash.safety.grants import (
        PermissionGrantError,
        load_managed_permission_rules,
        load_permission_rules,
    )
    from ash.ui.terminal import TerminalUI

    try:
        permission_rules = load_permission_rules(config.workspace_root)
        managed_permission_rules = load_managed_permission_rules(config.workspace_root)
    except PermissionGrantError as exc:
        return _report_cli_error(
            PermissionGrantError(f"invalid permission policy: {exc}"),
            event_output=runtime_event_output,
        )

    db_path = config.db_directory / "sessions.db"
    retention_days = config.session_retention_days
    defer_retention = retention_days > 0 and args.resume == ""

    def retain_selected_session(session_id: str) -> None:
        # A rejected busy or stale target must not prune unrelated history.
        project_path = str(config.workspace_root.resolve())
        session_store.require_session_project(session_id, project_path)
        lease = session_store.acquire_session_runtime_lease(session_id)
        try:
            session_store.require_session_project(session_id, project_path)
            session_store.cleanup_sessions(
                retention_days,
                project_path=project_path,
                protected_session_id=session_id,
            )
        finally:
            lease.close()

    try:
        session_store = SessionStore(db_path)
        if retention_days > 0 and not defer_retention:
            project_path = str(config.workspace_root.resolve())
            protected_session_id = None
            if args.session is not None:
                protected_session_id = args.session
            elif args.resume:
                protected_session_id = session_store.resolve_session(
                    args.resume,
                    project_path,
                ).session_id
            if protected_session_id is not None and not args.fork_session:
                retain_selected_session(protected_session_id)
            else:
                if args.session is not None:
                    session_store.require_session_project(args.session, project_path)
                session_store.cleanup_sessions(
                    retention_days,
                    project_path=project_path,
                    protected_session_id=protected_session_id,
                )
    except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
        return _report_cli_error(
            exc,
            event_output=(
                args.prompt is not None
                and args.output_format in {"json", "stream-json"}
            ),
        )
    startup_session_id = args.session
    if args.continue_session or args.resume is not None or args.fork_session:
        from ash.commands.sessions import render_session_summaries, select_startup_session
        from ash.ui.prompt import terminal_supports_cursor_ui

        cursor_ui_available = terminal_supports_cursor_ui()
        limited_terminal_mode = (
            args.prompt is None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
            and not cursor_ui_available
        )

        if (
            args.resume == ""
            and args.prompt is None
            and (config.screen_reader_mode or limited_terminal_mode)
        ):
            sessions = session_store.list_sessions(
                project_path=str(config.workspace_root),
                limit=20,
            )
            print(render_session_summaries(sessions), flush=True)

        try:
            startup_selection = asyncio.run(
                select_startup_session(
                    session_store,
                    project_path=str(config.workspace_root),
                    continue_session=args.continue_session,
                    resume=args.resume,
                    legacy_session_id=args.session,
                    fork_session=args.fork_session,
                    interactive=(
                        args.prompt is None
                        and cursor_ui_available
                    ),
                    screen_reader_mode=config.screen_reader_mode,
                    limited_terminal_mode=limited_terminal_mode,
                    on_picker_selection=retain_selected_session if defer_retention else None,
                    theme=config.theme,
                    no_color=config.no_color,
                )
            )
        except (KeyError, ValueError) as exc:
            return _report_cli_error(exc, event_output=runtime_event_output)
        except Exception as exc:  # noqa: BLE001 - stable CLI error boundary
            return _report_cli_error(
                exc,
                event_output=(
                    args.prompt is not None
                    and args.output_format in {"json", "stream-json"}
                ),
            )
        if startup_selection.cancelled:
            return 0
        startup_session_id = startup_selection.session_id
    if args.report_after_command is not None and startup_session_id is not None:
        parser.error("--report-after-command requires a fresh one-shot session")
    if args.require_check_command is not None and startup_session_id is not None:
        parser.error("--require-check-command requires a fresh one-shot session")
    if args.prompt is not None:
        from ash.ui.headless import HeadlessUI

        ui: Any = HeadlessUI(output_format=args.output_format)
    else:
        ui = TerminalUI(
            safety_tier=config.safety_tier,
            workspace_root=config.workspace_root,
            show_token_meter=config.show_token_meter,
            no_color=config.no_color,
            reduced_motion=config.reduced_motion,
            theme=config.theme,
            screen_reader_mode=config.screen_reader_mode,
        )
    from ash.runtime import build_runtime
    from ash.sandbox import SandboxBackendUnavailable

    try:
        runtime = build_runtime(
            config,
            ui,
            session_store=session_store,
            permission_rules=permission_rules,
            managed_rules=managed_permission_rules,
            workspace_trusted=workspace_trusted,
            run_maintenance=False,
        )
    except (OSError, ValueError, SandboxBackendUnavailable) as exc:
        return _report_cli_error(exc, event_output=runtime_event_output)
    loop = runtime.loop
    sandbox_manager = runtime.sandbox_manager

    if args.prompt is not None:
        try:
            return asyncio.run(
                _headless_with_sigterm_cleanup(
                    loop,
                    config,
                    prompt=args.prompt,
                    session_id=startup_session_id,
                    ui=ui,
                    schema=structured_schema,
                    reasoning_effort=args.reasoning_effort,
                    context_continuations=args.context_continuations,
                    turn_time_budget=args.turn_time_budget,
                    report_after_command=args.report_after_command,
                    require_check_command=args.require_check_command,
                )
            )
        except KeyboardInterrupt:
            print("Interrupted.", file=sys.stderr)
            return 130
    try:
        return asyncio.run(
            _with_sigterm_cleanup(
                lambda: _bootstrap_and_repl(
                    loop,
                    config,
                    sandbox_manager,
                    session_id=startup_session_id,
                )
            )
        )
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


async def _headless_with_sigterm_cleanup(
    loop: AshLoop,
    config: AshConfig,
    *,
    prompt: str,
    session_id: str | None,
    ui: Any,
    schema: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    context_continuations: int = 0,
    turn_time_budget: int | None = None,
    report_after_command: str | None = None,
    require_check_command: str | None = None,
) -> int:
    return await _with_sigterm_cleanup(
        lambda: _bootstrap_and_headless(
            loop,
            config,
            prompt=prompt,
            session_id=session_id,
            ui=ui,
            schema=schema,
            reasoning_effort=reasoning_effort,
            context_continuations=context_continuations,
            turn_time_budget=turn_time_budget,
            report_after_command=report_after_command,
            require_check_command=require_check_command,
        )
    )


async def _with_sigterm_cleanup(
    operation: Callable[[], Awaitable[int]],
) -> int:
    import signal

    event_loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    terminated = False
    installed = False

    def on_sigterm() -> None:
        nonlocal terminated
        if not terminated and task is not None:
            terminated = True
            task.cancel()

    try:
        event_loop.add_signal_handler(signal.SIGTERM, on_sigterm)
        installed = True
    except (NotImplementedError, RuntimeError):
        pass
    try:
        result_code = await operation()
    except asyncio.CancelledError:
        # Settle worker cleanup while the event loop can still process its
        # callbacks, before asyncio.run() performs its final shutdown.
        await event_loop.shutdown_default_executor()
        if terminated:
            return 143
        raise
    else:
        # A prompt task may consume cancellation while shutting down. The
        # signal still determines the process outcome even if cleanup returned.
        return 143 if terminated else result_code
    finally:
        if installed:
            event_loop.remove_signal_handler(signal.SIGTERM)


async def _bootstrap_and_repl(
    loop: AshLoop,
    config: AshConfig,
    sandbox_manager: Any,
    *,
    session_id: str | None,
) -> int:
    from ash.exceptions import classify_exception, format_error
    from ash.logging import get_logger

    primary_error: BaseException | None = None
    terminal_cancellation: asyncio.CancelledError | None = None
    result_code = 0
    try:
        await loop.start_session(session_id)
        result_code = await _repl(loop, config, sandbox_manager)
    except asyncio.CancelledError as exc:
        primary_error = exc
        raise
    except Exception as exc:  # noqa: BLE001
        primary_error = exc
        error = classify_exception(exc)
        print(format_error(error), file=sys.stderr)
        result_code = error.exit_code
    finally:
        try:
            close_prompt_surface = getattr(loop.ui, "aclose_prompt_surface", None)
            if callable(close_prompt_surface):
                await close_prompt_surface()
        except BaseException as cleanup_error:
            if primary_error is not None:
                get_logger(__name__).warning(
                    "Terminal UI cleanup failed after an earlier REPL failure: {}",
                    cleanup_error,
                )
            elif isinstance(cleanup_error, asyncio.CancelledError):
                # Runtime resources still need cleanup before cancellation
                # can leave the interactive entry point.
                primary_error = terminal_cancellation = cleanup_error
            else:
                error = classify_exception(cleanup_error)
                print(format_error(error), file=sys.stderr)
                result_code = error.exit_code
        try:
            await loop.aclose()
        except BaseException as cleanup_error:
            if primary_error is not None:
                get_logger(__name__).warning(
                    "CLI runtime cleanup failed after an earlier REPL failure: {}",
                    cleanup_error,
                )
            elif isinstance(cleanup_error, asyncio.CancelledError):
                raise
            else:
                error = classify_exception(cleanup_error)
                print(format_error(error), file=sys.stderr)
                result_code = error.exit_code
        if terminal_cancellation is not None:
            raise terminal_cancellation
    return result_code


async def _bootstrap_and_headless(
    loop: AshLoop,
    config: AshConfig,
    *,
    prompt: str,
    session_id: str | None,
    ui: Any,
    schema: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    context_continuations: int = 0,
    turn_time_budget: int | None = None,
    report_after_command: str | None = None,
    require_check_command: str | None = None,
) -> int:
    from ash.exceptions import classify_exception, format_error
    from ash.commands.attachments import PreparedAttachments, prepare_file_mentions
    from ash.core.session import INCOMPLETE_TURN_STOP_REASONS
    from ash.logging import get_logger

    primary_error: BaseException | None = None
    result_payload: dict[str, Any] | None = None
    result_code = 0
    session = None
    try:
        if reasoning_effort is not None:
            loop.set_reasoning_effort(reasoning_effort)
        if context_continuations and session_id is not None:
            raise ValueError("automatic context continuation requires a new session")
        session = await loop.start_session(session_id)
        # A turn may recheck recovery state and clear this summary. Preserve the
        # startup finding for the one-shot operator result.
        startup_recovery = (
            loop.recovery_summary if getattr(loop, "recovered_turns", 0) else None
        )
        recovery_attention = (
            _saved_recovery_attention(loop.session_store, session.session_id)
            if session_id is not None
            else None
        )
        if recovery_attention is not None and ui.output_format == "text":
            print(
                "Warning: the resumed session has "
                f"{recovery_attention['unknown_calls']} unknown tool outcome(s) and "
                f"{recovery_attention['unresolved_files']} unresolved file(s). "
                "Inspect `ash sessions recovery` before retrying side effects.",
                file=sys.stderr,
                flush=True,
            )
        if (
            recovery_attention is not None
            and ui.output_format == "stream-json"
            and (startup_recovery is None or not startup_recovery.needs_attention)
        ):
            ui.emit_event({"type": "session.recovery.attention", **recovery_attention})
        safety_guard = getattr(loop, "safety_guard", None)
        provider = getattr(loop, "provider", None)
        original_user_prompt = prompt
        prepared = (
            prepare_file_mentions(
                prompt,
                safety_guard,
                allow_images=provider.capabilities.vision,
                token_budget=config.attachment_token_budget,
                count_tokens=provider.count_tokens,
            )
            if safety_guard is not None and provider is not None
            else PreparedAttachments(prompt)
        )
        prompt = prepared.prompt
        if schema is not None:
            defer_completion = getattr(ui, "set_defer_runtime_completion", None)
            if callable(defer_completion):
                defer_completion(True)
            prompt = (
                f"{prompt}\n\nReturn only JSON matching this schema:\n"
                f"{json.dumps(schema, ensure_ascii=False)}"
            )
        if require_check_command is not None or context_continuations:
            defer_completion = getattr(ui, "set_defer_runtime_completion", None)
            if callable(defer_completion):
                defer_completion(True)
        user_metadata = prepared.message_metadata()
        completed_restarts = 0
        final_session_id = session.session_id
        from contextlib import nullcontext

        budget_scope = (
            loop.wall_time_budget(float(turn_time_budget))
            if turn_time_budget is not None
            else nullcontext()
        )
        # The required check is evaluated after the model's final answer.
        # Stopping at an early passing test could skip subsequently planned
        # edits, so only the explicitly early-reporting mode uses that gate.
        loop._owner_report_after_command = report_after_command
        loop._owner_required_check_command = require_check_command
        try:
            async with budget_scope:
                if context_continuations:
                    if (
                        schema is not None
                        or user_metadata is not None
                        or prompt != original_user_prompt
                    ):
                        raise ValueError(
                            "automatic context continuation does not support "
                            "attachments or structured output"
                        )
                    from ash.core.context_continuation import run_with_context_continuation

                    loop._safe_edit_preflight = True
                    try:
                        continued = await run_with_context_continuation(
                            loop,
                            prompt,
                            max_continuations=context_continuations,
                            allow_tool_free_finalization=True,
                        )
                    finally:
                        loop._safe_edit_preflight = False
                    response = continued.response
                    completed_restarts = continued.context_continuations
                    final_session_id = continued.session_id
                else:
                    response = (
                        await loop.run_turn(prompt)
                        if user_metadata is None
                        else await loop.run_turn(prompt, user_metadata=user_metadata)
                    )
        finally:
            loop._owner_report_after_command = None
            loop._owner_required_check_command = None
        payload = {
            "response": response,
            "session_id": final_session_id,
            "model": loop.active_model_id,
            "context_tokens": loop._last_context_tokens,
            "usage": loop.last_turn_usage,
        }
        if context_continuations:
            payload["context_continuations"] = completed_restarts
            if continued.task_usage is not None:
                payload["task_usage"] = continued.task_usage
            payload["tool_free_finalized"] = bool(continued.tool_free_finalized)
            if continued.tool_free_finalization_usage is not None:
                payload["tool_free_finalization_usage"] = (
                    continued.tool_free_finalization_usage
                )
        if turn_time_budget is not None:
            payload["turn_time_budget_seconds"] = turn_time_budget
        if report_after_command is not None:
            payload["owner_command_checkpoint"] = bool(
                loop._last_turn_owner_checkpoint
            )
        if require_check_command is not None:
            required_satisfied = (
                loop._last_turn_stop_reason == "completed"
                and loop.session_store.required_check_command_succeeded(
                    final_session_id,
                    expected_project_path=loop.project_root,
                    command_line=require_check_command,
                )
                and not loop.session_store.verify_audit_log(final_session_id)
            )
            payload["required_check_satisfied"] = bool(required_satisfied)
            if not required_satisfied:
                payload["response"] = (
                    f"{response}\n\n"
                    "[Required verification not established. The exact operator-"
                    "selected check did not have a confirmed passing result after "
                    "the final edit, or the turn stopped unfinished. Review edits "
                    "and test evidence before trusting this result.]"
                ).strip()
                result_code = 1
        recovery = startup_recovery or (
            loop.recovery_summary if loop.recovered_turns else None
        )
        if recovery is not None:
            payload["recovery"] = recovery.to_dict()
        if recovery_attention is not None:
            payload["recovery_attention"] = recovery_attention
        if schema is not None:
            payload["structured_output"] = validate_structured_output(response, schema)
        result_payload = payload
        # A one-shot CLI process must not signal success to scripts when Ash
        # stopped before the turn could finish. The turn remains durably
        # completed as an execution boundary, and its stop_reason stays in
        # the existing terminal event for callers to inspect.
        if loop._last_turn_stop_reason in INCOMPLETE_TURN_STOP_REASONS:
            result_code = 1
    except asyncio.CancelledError as exc:
        primary_error = exc
        raise
    except Exception as exc:  # noqa: BLE001
        primary_error = exc
        error = classify_exception(exc)
        # Use the runtime's active session (which may be a continuation child),
        # never an unresolved CLI selector. Only substitute a canonical UUID
        # in shell-command examples; imported nonstandard IDs keep the template.
        if session is not None and "--session SESSION" in error.remedy:
            active = getattr(loop, "current_session", None) or session
            active_id = active.session_id
            if isinstance(active_id, str) and re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", active_id
            ):
                error = replace(
                    error, remedy=error.remedy.replace("--session SESSION", f"--session {active_id}")
                )
        error_payload = error.to_dict()
        interrupted_edit_files = getattr(loop, "_last_interrupted_edit_files", 0)
        if isinstance(interrupted_edit_files, int) and interrupted_edit_files > 0:
            error_payload["edited_files"] = interrupted_edit_files
            error_payload["remedy"] += (
                f" The interrupted turn edited {interrupted_edit_files} file(s). "
                "Review the workspace diff and run relevant tests before "
                "relying on changes; do not blindly replay tool calls."
            )
        if hasattr(ui, "emit_error"):
            ui.emit_error(error_payload)
        elif ui.output_format in {"json", "stream-json"}:
            print(json.dumps({"type": "error", "error": error_payload}), flush=True)
        else:
            print(format_error(error), file=sys.stderr)
            if interrupted_edit_files:
                print(
                    f"Warning: the interrupted turn edited "
                    f"{interrupted_edit_files} file(s); review the workspace "
                    "diff and run relevant tests before relying on changes.",
                    file=sys.stderr,
                )
        result_code = error.exit_code
    finally:
        try:
            await loop.aclose()
        except BaseException as cleanup_error:
            if primary_error is not None:
                get_logger(__name__).warning(
                    "CLI runtime cleanup failed after an earlier headless failure: {}",
                    cleanup_error,
                )
            elif isinstance(cleanup_error, asyncio.CancelledError):
                raise
            else:
                error = classify_exception(cleanup_error)
                if hasattr(ui, "emit_error"):
                    ui.emit_error(error.to_dict())
                elif ui.output_format in {"json", "stream-json"}:
                    print(
                        json.dumps({"type": "error", "error": error.to_dict()}),
                        flush=True,
                    )
                else:
                    print(format_error(error), file=sys.stderr)
                result_code = error.exit_code
                result_payload = None
    if result_payload is not None:
        ui.emit_result(result_payload)
    return result_code


def _load_json_schema(path: Path) -> dict[str, Any]:
    try:
        schema = strict_json_loads(
            read_bounded_bytes(
                path,
                MAX_JSON_SCHEMA_BYTES,
                label="JSON Schema file",
            ).decode("utf-8")
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f"Invalid JSON Schema file: {exc}") from exc
    if not isinstance(schema, dict):
        raise ValueError("JSON Schema root must be an object")
    if "$schema" in schema and not isinstance(schema["$schema"], str):
        raise ValueError("Invalid JSON Schema: $schema must be a string")

    import jsonschema  # type: ignore[import-untyped]

    try:
        jsonschema.validators.validator_for(schema).check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise ValueError("JSON Schema does not conform to its draft") from exc
    return schema


def validate_structured_output(response: str, schema: dict[str, Any]) -> Any:
    import jsonschema  # type: ignore[import-untyped]

    from ash.exceptions import StructuredOutputError

    try:
        value = strict_json_loads(response)
    except (json.JSONDecodeError, ValueError) as exc:
        raise StructuredOutputError(f"Model output is not valid JSON: {exc}") from exc
    try:
        jsonschema.validate(value, schema)
    except jsonschema.ValidationError as exc:
        raise StructuredOutputError(
            f"Model output failed schema validation: {exc.message}"
        ) from exc
    return value
