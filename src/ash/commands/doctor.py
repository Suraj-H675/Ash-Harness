"""Local installation and runtime diagnostics for Ash."""

from __future__ import annotations

import importlib.util
import asyncio
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ash.config import AshConfig
from ash.mcp.server import load_mcp_servers
from ash.platform_support import platform_support_error
from ash.providers.readiness import (
    ProviderConfigurationError,
    ProviderVerificationError,
    resolve_provider_connection,
    verify_provider_connection,
)
from ash.providers.openai_chatgpt_verification import verify_chatgpt_plan_connection
from ash.safe_io import validate_unlinked_file_path
from ash.sandbox import SandboxManager
from ash.safety.browser_process import run_browser_subprocess
from ash.safety.environment import resolve_host_executable
from ash.sqlite_utils import PinnedSQLiteDatabase, SQLitePathError
from ash.ui.safe_text import terminal_safe_text


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    status: str
    message: str
    remedy: str = ""


def _check_credentials(config: AshConfig) -> DoctorCheck:
    if config.provider == "openai" and config.openai_auth_mode == "chatgpt":
        from ash.providers.openai_chatgpt_auth import ChatGPTCredentialStore

        state = ChatGPTCredentialStore().credential_state()
        if state in {"usable", "refreshable"}:
            return DoctorCheck(
                "credentials",
                "pass",
                f"ChatGPT plan credentials are {state}",
            )
        remedy = (
            "Run ash auth chatgpt login CLIENT_ID for the saved registration."
            if state in {"signed_out", "expired"}
            else "Run ash auth chatgpt login or ash setup model."
        )
        return DoctorCheck(
            "credentials",
            "fail",
            f"ChatGPT plan credentials are {state}",
            remedy,
        )
    try:
        connection = resolve_provider_connection(config)
    except (ProviderConfigurationError, ValueError) as exc:
        return DoctorCheck("credentials", "fail", str(exc), "Run ash setup.")
    if connection.auth_mode == "none":
        return DoctorCheck("credentials", "pass", connection.credential_description)
    custom = config.custom_providers.get(connection.provider, {})
    if isinstance(custom, dict) and custom.get("api_key") and not custom.get("key_env"):
        return DoctorCheck(
            "credentials",
            "warn",
            "legacy inline custom-provider key is configured",
            "Run ash setup to migrate the key into ~/.ash/.env.",
        )
    return DoctorCheck("credentials", "pass", connection.credential_description)


def _check_web_search(config: AshConfig) -> DoctorCheck:
    keys = {
        "brave": "BRAVE_SEARCH_API_KEY",
        "tavily": "TAVILY_API_KEY",
    }
    selected = config.web_search_provider
    if selected == "auto":
        available = [name for name, key in keys.items() if os.environ.get(key)]
        if available:
            return DoctorCheck(
                "web-search",
                "pass",
                "auto mode; available providers: " + ", ".join(available),
            )
    else:
        key = keys[selected]
        if os.environ.get(key):
            return DoctorCheck(
                "web-search", "pass", f"{selected} selected; {key} is configured"
            )
        return DoctorCheck(
            "web-search",
            "warn",
            f"{selected} selected but {key} is not configured",
            "Run `ash setup web`.",
        )
    return DoctorCheck(
        "web-search",
        "warn",
        "optional live search is not configured",
        "Run `ash setup web` to configure Brave Search or Tavily.",
    )


def _check_observability(config: AshConfig) -> DoctorCheck:
    from ash.observability import (
        ObservabilityError,
        observability_status,
        resolve_observability_endpoints,
    )

    status = observability_status(config)
    if not status.enabled:
        return DoctorCheck(
            "observability",
            "pass",
            "OpenTelemetry export is disabled (default)",
        )
    if not status.available:
        return DoctorCheck(
            "observability",
            "fail",
            "OpenTelemetry export is enabled but the optional runtime is not installed",
            "Install Ash with the observability extra, then rerun ash doctor.",
        )
    try:
        resolve_observability_endpoints(config)
    except ObservabilityError as exc:
        return DoctorCheck(
            "observability",
            "fail",
            str(exc),
            "Set ASH_OBSERVABILITY_OTLP_ENDPOINT or both standard OTLP signal endpoints.",
        )
    return DoctorCheck(
        "observability",
        "pass",
        (
            "OTLP/HTTP traces and metrics are enabled; "
            f"sample_rate={status.sample_rate:g}; content_capture=false"
        ),
    )


def _check_browser(config: AshConfig | None = None) -> DoctorCheck:
    from ash.install import pipx_install_command

    cdp_url = config.browser_cdp_url if config is not None else ""
    if importlib.util.find_spec("playwright") is None:
        remedy = f"Run `{pipx_install_command('browser')}`."
        if not cdp_url:
            remedy += " Then run `ash setup browser`."
        return DoctorCheck(
            "browser",
            "warn",
            "optional Playwright package is not installed",
            remedy,
        )
    if cdp_url:
        probe = """
import asyncio
import sys

from playwright.async_api import async_playwright


async def main() -> None:
    playwright = await async_playwright().start()
    browser = None
    deadline = asyncio.get_running_loop().time() + 3.0
    try:
        while True:
            try:
                browser = await playwright.chromium.connect_over_cdp(
                    sys.argv[1], timeout=1000
                )
                break
            except Exception:
                if asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(0.1)
    finally:
        if browser is not None:
            await browser.close()
        await playwright.stop()


asyncio.run(main())
"""
        try:
            completed = run_browser_subprocess(
                [sys.executable, "-I", "-c", probe, cdp_url],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        if completed is not None and completed.returncode == 0:
            return DoctorCheck(
                "browser",
                "pass",
                "Playwright is installed and the configured loopback CDP endpoint is reachable",
            )
        return DoctorCheck(
            "browser",
            "warn",
            "Playwright is installed but the configured loopback CDP endpoint is not reachable",
            "Start the configured Chromium-family browser with remote debugging, or clear browser_cdp_url.",
        )
    try:
        completed = run_browser_subprocess(
            [sys.executable, "-I", "-m", "playwright", "install", "--list"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        completed = None
    output = (
        (completed.stdout + completed.stderr).casefold()
        if completed is not None
        else ""
    )
    if completed is not None and completed.returncode == 0 and "chromium" in output:
        return DoctorCheck("browser", "pass", "Playwright Chromium is installed")
    return DoctorCheck(
        "browser",
        "warn",
        "Playwright is installed but Chromium is missing",
        "Run `ash setup browser`.",
    )


def _check_storage(config: AshConfig) -> DoctorCheck:
    pinned: PinnedSQLiteDatabase | None = None
    connection: sqlite3.Connection | None = None
    result = DoctorCheck("storage", "fail", "Storage check did not complete")
    try:
        database = config.db_directory / f".doctor-{uuid.uuid4().hex}.sqlite3"
        pinned = PinnedSQLiteDatabase.prepare(
            database,
            label="database probe",
        )
        connection = pinned.connect(
            label="database probe",
            check_same_thread=True,
        )
        connection.execute("CREATE TABLE doctor_probe (value TEXT NOT NULL)")
        connection.execute("INSERT INTO doctor_probe VALUES (?)", ("ok",))
        connection.commit()
        if connection.execute("SELECT value FROM doctor_probe").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("SQLite round-trip verification failed")
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("SQLite integrity check failed")
        pinned.verify(label="database probe")
        result = DoctorCheck("storage", "pass", str(pinned.path.parent))
    except (OSError, sqlite3.Error, ValueError, SQLitePathError) as exc:
        result = DoctorCheck(
            "storage",
            "fail",
            f"Database directory is not writable: {exc}",
            "Run ash storage check; repair the directory permissions or choose "
            "a writable --db-directory or ASH_DB_DIRECTORY before retrying.",
        )

    cleanup_errors: list[str] = []
    if connection is not None:
        try:
            connection.close()
        except (OSError, sqlite3.Error) as exc:
            cleanup_errors.append(str(exc))
    if pinned is not None:
        try:
            with pinned.parent_directory(label="database probe") as directory:
                for suffix in ("-journal", "-wal", "-shm"):
                    name = f"{pinned.path.name}{suffix}"
                    metadata = directory.stat(name)
                    if metadata is not None:
                        directory.unlink(name, expected=metadata)
                metadata = directory.stat(pinned.path.name)
                if metadata is not None:
                    if (
                        int(metadata.st_dev) != pinned.file_device
                        or int(metadata.st_ino) != pinned.file_inode
                    ):
                        raise SQLitePathError(
                            "database probe file identity changed during cleanup"
                        )
                    directory.unlink(pinned.path.name, expected=metadata)
                directory.sync()
        except (OSError, SQLitePathError) as exc:
            cleanup_errors.append(str(exc))
    if cleanup_errors:
        result = DoctorCheck(
            "storage",
            "fail",
            f"{result.message}; cleanup failed: {'; '.join(cleanup_errors)}",
            "Run ash storage check; inspect the database directory before "
            "retrying Ash.",
        )
    return result


def _check_automation(config: AshConfig) -> DoctorCheck:
    if not config.automation_enabled:
        return DoctorCheck(
            "automation", "pass", "Durable automation is disabled by configuration"
        )

    try:
        db = validate_unlinked_file_path(
            config.db_directory / "automation.db", label="automation database"
        )
    except ValueError as exc:
        return DoctorCheck(
            "automation",
            "fail",
            f"Cannot validate automation database: {exc}",
            "Check automation.db permissions and integrity.",
        )
    if not db.exists():
        return DoctorCheck("automation", "pass", "No automation database yet")

    try:
        from ash.automation.store import AUTOMATION_SCHEMA_VERSION

        connection = sqlite3.connect(
            f"{db.as_uri()}?mode=ro",
            uri=True,
            timeout=5,
        )
        try:
            schema_version = int(
                connection.execute("PRAGMA user_version").fetchone()[0]
            )
            if schema_version > AUTOMATION_SCHEMA_VERSION:
                return DoctorCheck(
                    "automation",
                    "fail",
                    f"Automation database schema v{schema_version} is newer than "
                    f"supported v{AUTOMATION_SCHEMA_VERSION}",
                    "Upgrade Ash before operating this automation database.",
                )
            if schema_version < AUTOMATION_SCHEMA_VERSION:
                return DoctorCheck(
                    "automation",
                    "warn",
                    f"Automation database schema v{schema_version} requires "
                    f"migration to v{AUTOMATION_SCHEMA_VERSION}",
                    "Run `ash cron status` once to apply the local migration, then "
                    "rerun `ash doctor`.",
                )
            quick_check = [
                str(row[0]) for row in connection.execute("PRAGMA quick_check")
            ]
            integrity_errors = [
                message for message in quick_check if message.casefold() != "ok"
            ]
            if integrity_errors:
                summary = "; ".join(integrity_errors[:3])
                return DoctorCheck(
                    "automation",
                    "fail",
                    f"Automation database integrity check failed: {summary}",
                    "Back up the database, then repair or replace automation.db.",
                )
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                return DoctorCheck(
                    "automation",
                    "fail",
                    "Automation database contains invalid foreign-key references",
                    "Back up the database, then repair or replace automation.db.",
                )

            workspace = str(config.workspace_root.expanduser().resolve())
            enabled_jobs = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM automation_jobs
                    WHERE workspace = ? AND deleted_at IS NULL AND enabled = 1
                    """,
                    (workspace,),
                ).fetchone()[0]
            )
            stale_after = max(config.automation_poll_seconds * 4, 10)
            recent_worker_heartbeats = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM automation_workers
                    WHERE workspace = ? AND heartbeat_at >= ?
                    """,
                    (workspace, time.time() - stale_after),
                ).fetchone()[0]
            )
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        return DoctorCheck(
            "automation",
            "fail",
            f"Cannot validate automation database: {exc}",
            "Check automation.db permissions and integrity.",
        )

    if enabled_jobs and not recent_worker_heartbeats:
        return DoctorCheck(
            "automation",
            "warn",
            f"Database healthy; {enabled_jobs} enabled job(s), "
            "recent worker heartbeat count: 0",
            "Start or restart `ash cron worker` if schedules should be firing.",
        )
    return DoctorCheck(
        "automation",
        "pass",
        f"Database healthy; {enabled_jobs} enabled job(s), "
        "recent worker heartbeat count: "
        f"{recent_worker_heartbeats}",
    )


def _check_workspace(config: AshConfig) -> DoctorCheck:
    root = config.workspace_root.expanduser().resolve()
    if not root.is_dir():
        return DoctorCheck(
            "workspace",
            "fail",
            f"Not a directory: {root}",
            "Start Ash from an existing project directory or set "
            "ASH_WORKSPACE_ROOT to one.",
        )
    if not os.access(root, os.R_OK | os.W_OK):
        return DoctorCheck(
            "workspace",
            "fail",
            f"Not readable and writable: {root}",
            "Fix the project directory permissions or choose a readable and "
            "writable ASH_WORKSPACE_ROOT.",
        )
    return DoctorCheck("workspace", "pass", str(root))


def _check_mcp(config: AshConfig) -> DoctorCheck:
    path = config.workspace_root / ".mcp.json"
    if not path.exists():
        return DoctorCheck("mcp", "pass", "No project MCP configuration")
    try:
        servers = load_mcp_servers(path)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return DoctorCheck(
            "mcp",
            "fail",
            f"Invalid {path.name}: {exc}",
            "Repair or remove the invalid .mcp.json, then run ash mcp status "
            "and ash doctor again.",
        )
    return DoctorCheck("mcp", "pass", f"{len(servers)} server(s) configured")


def _check_extensions(config: AshConfig) -> DoctorCheck:
    from ash.plugins.inventory import discover_extensions

    inventory = discover_extensions(config.workspace_root)
    if inventory.errors:
        return DoctorCheck(
            "extensions",
            "fail",
            "; ".join(inventory.errors),
            "Run `ash extensions --json`, then fix or remove invalid plugin/hook files.",
        )
    return DoctorCheck(
        "extensions",
        "pass",
        f"{len(inventory.skills)} skill(s), {len(inventory.plugins)} plugin(s), "
        f"{len(inventory.hooks)} hook config(s)",
    )


def _check_a2a(config: AshConfig) -> DoctorCheck:
    from ash.install import pipx_install_command

    from ash.agents.a2a_remote import load_remote_agent_configs
    from ash.safety.trust import is_workspace_trusted

    try:
        agents = load_remote_agent_configs(
            config.workspace_root,
            include_project=is_workspace_trusted(config.workspace_root),
        )
    except (OSError, ValueError) as exc:
        return DoctorCheck(
            "a2a",
            "fail",
            f"Invalid remote-agent configuration: {exc}",
            "Repair ~/.ash/a2a.json or the trusted project's .ash/a2a.json.",
        )
    if not agents:
        return DoctorCheck("a2a", "pass", "No remote A2A agents configured")
    if importlib.util.find_spec("a2a") is None:
        return DoctorCheck(
            "a2a",
            "fail",
            f"{len(agents)} remote agent(s) configured but A2A support is missing",
            f"Run `{pipx_install_command('a2a')}`.",
        )
    missing = sorted(
        {
            agent.token_env
            for agent in agents.values()
            if agent.token_env and not os.environ.get(agent.token_env)
        }
    )
    if missing:
        return DoctorCheck(
            "a2a",
            "warn",
            f"{len(agents)} remote agent(s); unset credentials: {', '.join(missing)}",
            "Set each credential environment variable before delegating.",
        )
    return DoctorCheck("a2a", "pass", f"{len(agents)} remote agent(s) ready")


def _check_lsp(config: AshConfig) -> DoctorCheck:
    from ash.lsp.config import lsp_command_available, load_lsp_server_configs
    from ash.safety.trust import is_workspace_trusted

    if not config.lsp_enabled:
        return DoctorCheck("lsp", "pass", "Managed LSP is disabled by configuration")
    if not is_workspace_trusted(config.workspace_root):
        return DoctorCheck(
            "lsp",
            "warn",
            "Managed LSP is disabled for this untrusted workspace",
            "Run `ash trust add` after reviewing project-controlled executable configuration.",
        )
    try:
        servers = load_lsp_server_configs(config.workspace_root, include_project=True)
    except (OSError, ValueError) as exc:
        return DoctorCheck(
            "lsp",
            "fail",
            f"Invalid language-server configuration: {exc}",
            "Repair ~/.ash/lsp.json or the trusted project's .ash/lsp.json.",
        )
    if not servers:
        return DoctorCheck(
            "lsp",
            "pass",
            "No supported language servers are installed or configured",
        )
    missing = [
        name
        for name, server in servers.items()
        if not lsp_command_available(server, config.workspace_root)
    ]
    if missing:
        return DoctorCheck(
            "lsp",
            "fail",
            "configured server executables are missing: " + ", ".join(sorted(missing)),
            "Install the server or repair its command in lsp.json.",
        )
    return DoctorCheck(
        "lsp",
        "pass",
        "detected/configured servers (not started): " + ", ".join(sorted(servers)),
        "Run `ash lsp diagnostics FILE` to verify a real server handshake.",
    )


async def _check_connectivity(config: AshConfig) -> DoctorCheck:
    try:
        if config.provider == "openai" and config.openai_auth_mode == "chatgpt":
            verification = await verify_chatgpt_plan_connection(config)
        else:
            connection = await asyncio.to_thread(resolve_provider_connection, config)
            if not connection.catalog_endpoint:
                return DoctorCheck(
                    "connectivity",
                    "warn",
                    f"{connection.provider}/{connection.model_name}: no supported live model catalog; "
                    "endpoint and model not verified",
                    "Run ash providers test for a bounded real completion check "
                    "(which may incur provider charges).",
                )
            verification = await asyncio.to_thread(
                verify_provider_connection,
                config,
            )
    except (ProviderConfigurationError, ValueError) as exc:
        return DoctorCheck("connectivity", "fail", str(exc), "Run ash setup.")
    except ProviderVerificationError as exc:
        return DoctorCheck(
            "connectivity",
            "fail",
            str(exc),
            "Run ash providers test for bounded completion diagnostics, or "
            "ash setup model to select or repair the route.",
        )

    connection = verification.connection

    if not verification.selected_model_available:
        return DoctorCheck(
            "connectivity",
            "fail",
            f"{connection.catalog_endpoint}: selected model "
            f"{connection.model_name!r} was not returned by the endpoint",
            "Run ash setup to select an available model or correct ASH_MODEL.",
        )
    return DoctorCheck(
        "connectivity",
        "pass",
        f"{connection.catalog_endpoint}; selected model {connection.model_name!r} is available",
    )


def _platform_runtime_checks() -> list[DoctorCheck]:
    platform_error = platform_support_error()
    return [
        DoctorCheck(
            "platform",
            "fail" if platform_error else "pass",
            f"{platform.system()} {platform.machine()}",
            platform_error or "",
        ),
        DoctorCheck(
            "runtime",
            (
                "pass"
                if (3, 12) <= sys.version_info[:2] < (3, 15)
                else "fail"
            ),
            f"Python {platform.python_version()}",
            (
                "Install a supported Python runtime (3.12 through 3.14)."
                if sys.version_info < (3, 12) or sys.version_info >= (3, 15)
                else ""
            ),
        )
    ]



def run_platform_doctor() -> list[DoctorCheck]:
    """Diagnose host capabilities without configuration or runtime construction."""
    from ash.safety.anchored_fs import supports_anchored_mutation

    checks = _platform_runtime_checks()
    anchored = supports_anchored_mutation()
    checks.append(
        DoctorCheck(
            "anchored-filesystem",
            "pass" if anchored else "fail",
            (
                "Descriptor-anchored mutation primitives available"
                if anchored else "Descriptor-anchored mutation primitives unavailable"
            ),
            "" if anchored else "A verified native filesystem backend is required.",
        )
    )
    return checks


async def run_doctor(
    *, connect: bool = False, db_directory: Path | None = None
) -> list[DoctorCheck]:
    checks = _platform_runtime_checks()
    try:
        if db_directory is None:
            config = AshConfig.load()
        else:
            config = AshConfig.load(
                _override_source="cli",
                _override_detail="command-line option",
                db_directory=db_directory,
            )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            DoctorCheck(
                "config",
                "fail",
                str(exc),
                "Repair ~/.ash/ash.toml or environment settings.",
            )
        )
        return checks
    git = resolve_host_executable(
        "git", workspace_root=config.workspace_root, cwd=config.workspace_root
    )
    checks.extend(
        [
            DoctorCheck(
                "config", "pass", f"model={config.model}; mode={config.safety_tier}"
            ),
            _check_credentials(config),
            _check_web_search(config),
            _check_observability(config),
            _check_browser(config),
            _check_workspace(config),
            _check_storage(config),
            _check_automation(config),
            DoctorCheck(
                "git",
                "pass" if git else "warn",
                git or "git is not installed",
            ),
        ]
    )
    require_resource_containment = (
        config.safety_tier == "auto_approve"
        and not config.allow_unsafe_auto_approve
    )
    sandbox = SandboxManager(
        workspace_root=config.workspace_root,
        network=config.sandbox_network,
        backend_preference=config.sandbox_backend,
        docker_image=config.sandbox_docker_image,
        docker_memory_mb=config.sandbox_docker_memory_mb,
        docker_cpus=config.sandbox_docker_cpus,
        require_resource_containment=require_resource_containment,
    )
    sandbox_status = sandbox.status()
    sandbox_ready = sandbox_status["isolated"] and (
        not require_resource_containment
        or sandbox_status["aggregate_resource_limits"]
    )
    checks.append(
        DoctorCheck(
            "sandbox",
            "pass" if sandbox_ready else "warn",
            (
                f"{sandbox_status['backend']} (tier {sandbox_status['tier']}); "
                f"filesystem={sandbox_status['filesystem']}; "
                f"network={sandbox_status['network']}; "
                "aggregate_resource_limits="
                f"{str(sandbox_status['aggregate_resource_limits']).lower()}; "
                f"fail_closed={str(sandbox_status['fail_closed']).lower()}"
            ),
            str(sandbox_status["remediation"]),
        )
    )
    checks.append(_check_mcp(config))
    checks.append(_check_extensions(config))
    checks.append(_check_a2a(config))
    checks.append(_check_lsp(config))
    if connect:
        checks.append(await _check_connectivity(config))
    return checks


def render_doctor(checks: list[DoctorCheck], *, json_output: bool = False) -> str:
    if json_output:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "ok": not any(check.status == "fail" for check in checks),
            "checks": [asdict(check) for check in checks],
        }
        return json.dumps(payload, indent=2)
    lines = ["Ash doctor"]
    for check in checks:
        status = terminal_safe_text(check.status.upper(), single_line=True)
        name = terminal_safe_text(check.name, single_line=True)
        message = terminal_safe_text(check.message, single_line=True)
        lines.append(f"[{status:4}] {name}: {message}")
        if check.remedy:
            lines.append(
                "       remedy: "
                + terminal_safe_text(check.remedy, single_line=True)
            )
    return "\n".join(lines)
