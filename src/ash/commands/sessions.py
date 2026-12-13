"""Session listing helpers for the top-level CLI."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from ash.core.activity import summarize_operational_events
from ash.core.redaction import redact_text, redact_value
from ash.core.session import (
    SessionLineage,
    SessionRecoveryPoint,
    SessionSearchHit,
    SessionStore,
    SessionSummary,
    StoredRuntimeEvent,
    normalize_session_search_query,
)
from ash.ui.safe_text import terminal_safe_text


FORK_SESSION_SOURCE_REQUIRED = "--fork-session requires --continue, --resume, or --session"


@dataclass(frozen=True)
class StartupSessionSelection:
    session_id: str | None
    cancelled: bool = False


def recovery_point_label(point: SessionRecoveryPoint) -> str:
    text = terminal_safe_text(redact_text(point.prompt_excerpt), single_line=True)
    text = text.strip() or "(empty prompt)"
    return text[:160] + ("…" if len(text) > 160 else "")


def render_recovery_points(points: tuple[SessionRecoveryPoint, ...]) -> str:
    """Linear, non-mutating task discovery, including screen-reader mode."""
    lines = ["Before task (messages to keep; up to 50 recent prompts):"]
    if not points:
        lines.append("No eligible task boundaries found.")
    for point in points:
        lines.append(f"{point.message_count}  {recovery_point_label(point)}")
    lines.extend((
        "Prefer /fork --task or /fork N: preserve the original conversation and files.",
        "/rewind N removes later conversation history, not files.",
        "/rewind N --files also attempts to restore eligible checkpointed edits.",
        "Shell commands and external effects are not reversed by these commands.",
    ))
    return "\n".join(lines)


def parse_session_retention_days(raw: str) -> int:
    """Parse the positive day count accepted by ``/sessions prune``."""

    if not raw.isdigit():
        raise ValueError("retention days must be a positive integer")
    try:
        retention_days = int(raw)
    except ValueError as exc:
        raise ValueError("retention days must be a positive integer") from exc
    if retention_days < 1:
        raise ValueError("retention days must be a positive integer")
    return retention_days


def _search_picker_sessions(
    store: SessionStore, project_path: str, query: str
) -> tuple[SessionSummary, ...]:
    metadata = store.list_sessions(project_path=project_path, query=query, limit=50)
    # A valid title can exceed transcript search's separate query bounds.
    try:
        transcript_query = normalize_session_search_query(query)
    except ValueError:
        return tuple(metadata)
    try:
        transcript = store.search_session_summaries(
            project_path=project_path, query=transcript_query, limit=50
        )
    except sqlite3.OperationalError as exc:
        # Only a missing optional FTS index leaves the metadata result sufficient.
        # Do not turn I/O, schema, or summary-hydration errors into a success.
        if (
            exc.args != ("no such table: messages_fts",)
            or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR
        ):
            raise
        return tuple(metadata)
    return tuple(
        {item.session_id: item for item in (*metadata, *transcript)}.values()
    )


async def pick_session(
    store: SessionStore,
    *,
    project_path: str,
    initial_query: str = "",
    limit: int = 200,
    theme: str = "dark",
    no_color: bool = False,
) -> str | None:
    """Open the session picker for one project."""

    from ash.ui.session_picker import SessionPicker

    sessions = await asyncio.to_thread(
        store.list_sessions,
        project_path=project_path,
        limit=limit,
    )
    if not sessions:
        raise ValueError("no sessions found in this project")

    return await SessionPicker(
        sessions,
        load_preview=store.load_session_preview,
        search_sessions=partial(_search_picker_sessions, store, project_path),
        initial_query=initial_query,
        theme=theme,
        no_color=no_color,
    ).run()


async def select_startup_session(
    store: SessionStore,
    *,
    project_path: str,
    continue_session: bool = False,
    resume: str | None = None,
    legacy_session_id: str | None = None,
    fork_session: bool = False,
    interactive: bool = False,
    screen_reader_mode: bool = False,
    limited_terminal_mode: bool = False,
    picker: Callable[[], Awaitable[str | None]] | None = None,
    on_picker_selection: Callable[[str], None] | None = None,
    theme: str = "dark",
    no_color: bool = False,
) -> StartupSessionSelection:
    """Resolve startup continuation flags, notifying a picker choice before any fork."""

    session_id = legacy_session_id
    if continue_session:
        latest = store.latest_continuation_session(project_path)
        if latest is None:
            raise ValueError("no session found to continue in this project")
        session_id = latest.session_id
    elif resume is not None:
        if resume:
            session_id = store.resolve_session(resume, project_path).session_id
        else:
            if screen_reader_mode:
                raise ValueError(
                    "--resume without a session uses a full-screen picker, which is "
                    "unavailable in screen-reader mode; run `ash sessions list`, then "
                    "use `ash --resume SESSION`"
                )
            if limited_terminal_mode:
                raise ValueError(
                    "--resume without a session uses a full-screen picker, which is "
                    "unavailable in limited terminal mode; run `ash sessions list`, "
                    "then use `ash --resume SESSION`"
                )
            if not interactive:
                raise ValueError(
                    "--resume without a session requires an interactive terminal"
                )
            selected = await (
                picker()
                if picker is not None
                else pick_session(
                    store,
                    project_path=project_path,
                    theme=theme,
                    no_color=no_color,
                )
            )
            if selected is None:
                return StartupSessionSelection(None, cancelled=True)
            session_id = selected
            if on_picker_selection is not None:
                on_picker_selection(session_id)

    if fork_session:
        if session_id is None:
            raise ValueError(FORK_SESSION_SOURCE_REQUIRED)
        session_id = store.fork_session(
            session_id, expected_project_path=project_path
        ).session_id
    return StartupSessionSelection(session_id)


def list_session_summaries(
    store: SessionStore,
    *,
    project_path: str,
    all_projects: bool = False,
    limit: int = 20,
    query: str = "",
) -> list[SessionSummary]:
    return store.list_sessions(
        project_path=None if all_projects else project_path,
        limit=limit,
        query=query,
    )


def render_session_summaries(
    sessions: list[SessionSummary],
    *,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps(
            {
                "sessions": [
                    redact_value(session.model_dump(mode="json"))
                    for session in sessions
                ]
            },
            sort_keys=True,
        )
    if not sessions:
        return "No matching sessions."
    lines: list[str] = []
    for session in sessions:
        session_id = terminal_safe_text(session.session_id, single_line=True)
        title = terminal_safe_text(
            redact_text(session.title or "(untitled)"), single_line=True
        )
        model = terminal_safe_text(
            redact_text(session.model or "unknown"), single_line=True
        )
        project_path = terminal_safe_text(
            redact_text(session.project_path), single_line=True
        )
        lines.append(
            f"{session_id}  {title}  {session.message_count} messages  "
            f"{model}  {session.updated_at.isoformat()}  {project_path}"
        )
    return "\n".join(lines)


def render_session_activity(
    session_id: str,
    events: list[StoredRuntimeEvent],
    *,
    after_sequence: int,
    has_more: bool,
    last_incomplete_turn_reason: str | None = None,
    json_output: bool = False,
) -> str:
    """Show bounded, content-free tool/model timing for one session event page."""

    activity = summarize_operational_events(events)
    next_cursor = events[-1].sequence if events else after_sequence
    payload = {
        "session_id": session_id,
        "after_sequence": after_sequence,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "last_incomplete_turn_reason": last_incomplete_turn_reason,
        "activity": activity,
    }
    if json_output:
        return json.dumps(redact_value(payload), sort_keys=True)
    if not events and last_incomplete_turn_reason is None:
        return "No stored runtime activity for this session at this cursor."
    lines = [
        f"Session {terminal_safe_text(session_id, single_line=True)} — "
        f"activity after sequence {after_sequence}",
    ]
    if last_incomplete_turn_reason is not None:
        lines.append(f"Last turn stopped: {last_incomplete_turn_reason}")
    if not events:
        lines.append("No stored runtime activity for this session at this cursor.")
        return "\n".join(lines)
    lines.extend([
        f"Model requests: {activity['model_requests']} started, "
        f"{activity['model_requests_completed']} completed, "
        f"{activity['completed_model_seconds']:.2f}s measured",
        f"Completed tool time: {activity['completed_tool_seconds']:.3f}s; "
        f"failed/cancelled model time: {activity['unsuccessful_model_seconds']:.3f}s",
    ])
    if activity["completed_requests_with_first_output"]:
        lines.append(
            "Model first-output split: "
            f"{activity['completed_model_first_output_seconds']:.3f}s waiting, "
            f"{activity['completed_model_after_first_output_seconds']:.3f}s after "
            f"first output ({activity['completed_requests_with_first_output']} "
            "matched requests)"
        )
    for item in activity["timeline"]:
        details = " ".join(
            f"{key}={value}"
            for key, value in item.items()
            if key not in {"type", "at_seconds"}
        )
        lines.append(
            f"  +{item['at_seconds']:.3f}s  {item['type']}"
            + (f"  {details}" if details else "")
        )
    if activity["timeline_truncated"]:
        lines.append("  [Content-free activity timeline capped at 300 events]")
    lines.append(f"Next cursor: {next_cursor}" + (" (more events)" if has_more else ""))
    return "\n".join(lines)


def render_session_search_hits(
    hits: list[SessionSearchHit],
    *,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps(
            {"matches": [redact_value(hit.model_dump(mode="json")) for hit in hits]},
            sort_keys=True,
        )
    if not hits:
        return "No matching session messages."
    lines: list[str] = []
    for hit in hits:
        title = terminal_safe_text(
            redact_text(hit.title or "(untitled)"), single_line=True
        )
        excerpt = terminal_safe_text(redact_text(hit.excerpt), single_line=True)
        lines.append(
            f"{hit.session_id}  {title}  {hit.role}  "
            f"{hit.timestamp.isoformat()}  {excerpt}"
        )
    return "\n".join(lines)


def render_session_tree(
    tree: list[SessionLineage],
    *,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps(
            {"sessions": [redact_value(node.model_dump(mode="json")) for node in tree]},
            sort_keys=True,
        )
    lines: list[str] = []
    for node in tree:
        session_id = terminal_safe_text(node.session_id, single_line=True)
        label = terminal_safe_text(
            redact_text(
                node.branch_name
                or ("root" if node.parent_session_id is None else "branch")
            ),
            single_line=True,
        )
        lines.append(f"{'  ' * node.depth}{session_id}  {label}")
    return "\n".join(lines)


def render_recovery_reports(
    reports: list[dict[str, object]],
    *,
    json_output: bool = False,
) -> str:
    """Render persisted interrupted-turn recovery decisions for one session."""

    if json_output:
        return json.dumps({"reports": reports}, sort_keys=True)
    if not reports:
        return "No interrupted-turn recovery reports for this session."

    lines: list[str] = []
    for index, report in enumerate(reports, 1):
        turn_id = terminal_safe_text(
            str(report.get("turn_id", "unknown")),
            single_line=True,
        )
        status = terminal_safe_text(
            str(report.get("status", "interrupted")),
            single_line=True,
        )
        if index > 1:
            lines.append("")
        lines.append(f"Recovery {index}: turn {turn_id} — {status}")

        compensated = report.get("compensated_calls")
        if isinstance(compensated, list) and compensated:
            lines.append(f"  Compensated tool calls: {len(compensated)}")

        compensated_files = report.get("compensated_files")
        if isinstance(compensated_files, list) and compensated_files:
            lines.append("  Files restored:")
            for path in compensated_files:
                lines.append(
                    "    - "
                    + terminal_safe_text(str(path), single_line=True)
                )

        unknown = report.get("unknown_calls")
        if isinstance(unknown, list) and unknown:
            lines.append("  Unknown outcomes needing inspection:")
            for item in unknown:
                if not isinstance(item, dict):
                    continue
                tool = terminal_safe_text(
                    str(item.get("tool", "tool")),
                    single_line=True,
                )
                call_id = terminal_safe_text(
                    str(item.get("call_id", "")),
                    single_line=True,
                )
                if tool == "run_command":
                    inspection = (
                        "inspect the workspace and any affected external systems"
                    )
                elif tool.startswith("mcp__"):
                    inspection = "inspect the remote service"
                else:
                    inspection = "inspect the affected system"
                lines.append(
                    f"    - {tool} ({call_id}): {inspection} before deciding "
                    "whether to retry; Ash did not replay the call."
                )

        unresolved = report.get("unresolved_files")
        if isinstance(unresolved, list) and unresolved:
            lines.append("  Files needing inspection:")
            for path in unresolved:
                lines.append(
                    "    - "
                    + terminal_safe_text(str(path), single_line=True)
                )

        recovered = report.get("recovered_calls")
        if isinstance(recovered, list) and recovered:
            lines.append("  Recovered tool decisions:")
            for item in recovered:
                if not isinstance(item, dict):
                    continue
                tool = terminal_safe_text(
                    str(item.get("tool", "tool")),
                    single_line=True,
                )
                ambiguous = bool(item.get("ambiguous"))
                outcome = "ambiguous" if ambiguous else "recorded"
                error = redact_text(str(item.get("error", "") or ""))
                suffix = (
                    ": " + terminal_safe_text(error, single_line=True)
                    if error
                    else ""
                )
                lines.append(f"    - {tool}: {outcome}{suffix}")

        if status == "needs_attention":
            lines.append(
                "  Next: inspect the items above before manually retrying any "
                "side effect."
            )
    return "\n".join(lines)
