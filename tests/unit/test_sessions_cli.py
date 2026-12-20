from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import threading
import time

import pytest
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ash.cli import main
from ash.commands.sessions import (
    _search_picker_sessions,
    list_session_summaries,
    parse_session_retention_days,
    pick_session,
    render_recovery_reports,
    render_session_search_hits,
    render_session_summaries,
    render_session_tree,
    select_startup_session,
)
from ash.core.checkpoints import recover_interrupted_turns
from ash.core.session import (
    Message,
    SessionResolutionError,
    SessionStore,
    SessionSummary,
    ToolCallRecord,
    get_db_connection,
)
from ash.safety.guard import SafetyGuard


@pytest.mark.parametrize(
    "query", ("needle-only-in-archived-session", "archived-heading-unique")
)
@pytest.mark.asyncio
async def test_pick_session_can_select_old_project_scoped_transcript_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
) -> None:
    from ash.ui.session_picker import SessionPicker

    project = tmp_path / "project"
    project.mkdir()
    store = SessionStore(tmp_path / "sessions.db")
    archived = store.create_session(str(project))
    store.save_message(
        archived.session_id,
        Message(
            role="user",
            content="needle-only-in-archived-session",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    store.rename_session(archived.session_id, "archived-heading-unique")
    for _ in range(200):
        store.create_session(str(project))

    assert archived.session_id not in {
        summary.session_id
        for summary in store.list_sessions(project_path=str(project), limit=200)
    }
    assert store.search_session_messages(
        project_path=str(project),
        query="needle-only-in-archived-session",
        limit=50,
    )

    with create_pipe_input() as pipe:
        original_picker = SessionPicker

        def picker_with_test_io(*args, **kwargs):
            return original_picker(
                *args,
                input=pipe,
                output=DummyOutput(),
                **kwargs,
            )

        monkeypatch.setattr("ash.ui.session_picker.SessionPicker", picker_with_test_io)
        pending = asyncio.create_task(
            pick_session(store, project_path=str(project))
        )
        await asyncio.sleep(0)
        pipe.send_text(f"{query}\r")

        assert await pending == archived.session_id


@pytest.mark.parametrize("unavailable_index", [False, True], ids=["long-title", "missing-index"])
def test_picker_finds_title_outside_recent_list_without_transcript_results(
    tmp_path: Path, unavailable_index: bool
) -> None:
    title = (
        "Fix duplicate rows"
        if unavailable_index
        else (
            "Fix the wrong editor cursor when opening a project with a blank workspace "
            "and returning to the last tab in the window"
        )
    )
    project = str(tmp_path / "project")
    store = SessionStore(tmp_path / "sessions.db")
    target = store.create_session(project)
    store.rename_session(target.session_id, title)
    newer = store.create_session(project)
    foreign = store.create_session(str(tmp_path / "other-project"))
    store.rename_session(foreign.session_id, title)
    assert store.list_sessions(project_path=project, limit=1)[0].session_id == newer.session_id

    if unavailable_index:
        # This fixture owns its database. Remove only the optional transcript index.
        with closing(store.open_connection()) as conn, conn:
            conn.execute("DROP TABLE messages_fts")
        with pytest.raises(sqlite3.OperationalError, match="no such table: messages_fts"):
            store.search_session_summaries(project_path=project, query=title)
    else:
        with pytest.raises(ValueError, match="terms"):
            store.search_session_summaries(project_path=project, query=title)

    matches = _search_picker_sessions(store, project, title)
    assert [match.session_id for match in matches] == [target.session_id]


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("no such table: sessions"),
        ValueError("invalid stored summary"),
    ],
    ids=["disk-io", "unrelated-table", "summary-hydration"],
)
def test_picker_search_does_not_report_partial_success_on_unrelated_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    project = str(tmp_path)
    store = SessionStore(tmp_path / "sessions.db")
    target = store.create_session(project)
    store.rename_session(target.session_id, "Release checklist")

    def fail_after_metadata(**_kwargs):
        raise error

    monkeypatch.setattr(store, "search_session_summaries", fail_after_metadata)
    with pytest.raises(type(error)) as raised:
        _search_picker_sessions(store, project, "Release checklist")
    assert raised.value is error


@pytest.mark.asyncio
async def test_pick_session_loads_initial_sessions_without_blocking_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(project))
    original_list_sessions = store.list_sessions
    release_read = threading.Event()

    def blocked_list_sessions(
        *, project_path: str, limit: int
    ) -> list[SessionSummary]:
        release_read.wait(timeout=1)
        return original_list_sessions(project_path=project_path, limit=limit)

    class ImmediatePicker:
        def __init__(
            self,
            sessions: list[SessionSummary],
            **_kwargs: object,
        ) -> None:
            self.sessions = sessions

        async def run(self) -> str:
            return self.sessions[0].session_id

    monkeypatch.setattr(store, "list_sessions", blocked_list_sessions)
    monkeypatch.setattr("ash.ui.session_picker.SessionPicker", ImmediatePicker)

    loop = asyncio.get_running_loop()
    heartbeat: asyncio.Future[float] = loop.create_future()
    started_at = loop.time()
    released_at: float | None = None

    def mark_heartbeat() -> None:
        heartbeat.set_result(loop.time())

    def release_blocked_read() -> None:
        nonlocal released_at
        released_at = time.monotonic()
        release_read.set()

    timer = threading.Timer(0.2, release_blocked_read)
    timer.start()
    loop.call_later(0.01, mark_heartbeat)
    pending = asyncio.create_task(pick_session(store, project_path=str(project)))
    try:
        heartbeat_at = await heartbeat
        selected = await pending
        assert released_at is not None
        assert heartbeat_at < released_at
        assert selected == session.session_id
        assert heartbeat_at > started_at
    finally:
        release_read.set()
        timer.cancel()


def test_session_summary_renderer_emits_json(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path), model="openai/gpt-5.2")
    store.rename_session(session.session_id, "Feature Work")
    store.save_message(
        session.session_id,
        Message(role="user", content="hello", timestamp=datetime.now(timezone.utc)),
    )

    summaries = list_session_summaries(store, project_path=str(tmp_path))
    payload = json.loads(render_session_summaries(summaries, json_output=True))

    assert payload["sessions"][0]["session_id"] == session.session_id
    assert payload["sessions"][0]["title"] == "Feature Work"
    assert payload["sessions"][0]["message_count"] == 1
    assert payload["sessions"][0]["model"] == "openai/gpt-5.2"


def test_session_discovery_redacts_credentials_in_persisted_titles(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    store.rename_session(session.session_id, f"Debug {secret}")
    store.save_message(
        session.session_id,
        Message(role="user", content="searchable needle", timestamp=datetime.now(timezone.utc)),
    )

    summaries = list_session_summaries(store, project_path=str(tmp_path))
    hits = store.search_session_messages(project_path=tmp_path, query="needle")
    assert len(hits) == 1
    for rendered in (
        render_session_summaries(summaries),
        render_session_summaries(summaries, json_output=True),
        render_session_search_hits(hits),
        render_session_search_hits(hits, json_output=True),
    ):
        assert secret not in rendered
        assert "[REDACTED]" in rendered

    assert store.load_session(session.session_id).title == f"Debug {secret}"

    child = store.fork_session(session.session_id, branch_name=f"Branch {secret}")
    for rendered in (
        render_session_tree(store.session_tree(session.session_id)),
        render_session_tree(store.session_tree(session.session_id), json_output=True),
    ):
        assert secret not in rendered
        assert "[REDACTED]" in rendered
    assert store.load_session(child.session_id).branch_name == f"Branch {secret}"


def test_session_human_renderers_neutralize_persisted_terminal_controls(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(
        str(tmp_path / "project\u202ehidden\u202c"),
        model="openai/model\x1b]0;owned\x07",
    )
    store.rename_session(session.session_id, "title\x1b[2J\nforged")
    child = store.fork_session(
        session.session_id,
        branch_name="branch\x1b[3J\u202ehidden\u202c",
    )

    summaries = list_session_summaries(store, project_path=None, all_projects=True)
    summary_text = render_session_summaries(summaries)
    tree_text = render_session_tree(store.session_tree(session.session_id))

    assert "\x1b" not in summary_text
    assert "\x1b" not in tree_text
    assert "\u202e" not in summary_text
    assert "\u202e" not in tree_text
    assert "title\\x1b[2J forged" in summary_text
    assert "openai/model\\x1b]0;owned\\x07" in summary_text
    assert "branch\\x1b[3J\\u202ehidden\\u202c" in tree_text
    assert child.session_id in tree_text

    payload = json.loads(render_session_summaries(summaries, json_output=True))
    stored = next(item for item in payload["sessions"] if item["session_id"] == session.session_id)
    assert stored["title"] == "title\x1b[2J forged"
    assert stored["model"] == "openai/model\x1b]0;owned\x07"


def test_recovery_renderer_explains_attention_items() -> None:
    reports = [
        {
            "turn_id": "turn-1",
            "status": "needs_attention",
            "compensated_calls": ["call-edit"],
            "compensated_files": ["src/old.py"],
            "unknown_calls": [
                {"call_id": "call-command", "tool": "run_command"},
            ],
            "unresolved_files": ["src/app.py"],
            "recovered_calls": [
                {
                    "call_id": "call-command",
                    "tool": "run_command",
                    "error": "Tool outcome is ambiguous; inspect before retrying.",
                    "dispatched": True,
                    "ambiguous": True,
                }
            ],
        }
    ]

    rendered = render_recovery_reports(reports)

    assert "needs_attention" in rendered
    assert "Compensated tool calls: 1" in rendered
    assert "Files restored:" in rendered
    assert "src/old.py" in rendered
    assert (
        "inspect the workspace and any affected external systems before deciding "
        "whether to retry"
    ) in rendered
    assert "src/app.py" in rendered
    assert "inspect the items above before manually retrying" in rendered

    payload = json.loads(render_recovery_reports(reports, json_output=True))
    assert payload["reports"][0]["turn_id"] == "turn-1"


def test_sessions_cli_lists_current_project_sessions(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    current = store.create_session(str(tmp_path), model="anthropic/claude-sonnet-4-6")
    store.rename_session(current.session_id, "Current Project")
    other = store.create_session(str(tmp_path / "other"))
    monkeypatch.chdir(tmp_path)

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "--json",
        ]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    ids = {session["session_id"] for session in payload["sessions"]}
    assert ids == {current.session_id}
    assert other.session_id not in ids


def test_sessions_cli_filters_query_and_all_projects(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    first = store.create_session(str(tmp_path))
    second = store.create_session(str(tmp_path / "other"))
    store.rename_session(first.session_id, "frontend fix")
    store.rename_session(second.session_id, "backend fix")
    monkeypatch.chdir(tmp_path)

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "list",
            "--all-projects",
            "--query",
            "backend",
            "--json",
        ]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert [session["session_id"] for session in payload["sessions"]] == [
        second.session_id
    ]


@pytest.mark.parametrize(
    ("query", "matching", "unrelated"),
    [
        ("parse_json", "Repair Parse_JSON", "Repair parseXjson"),
        ("90%", "Coverage 90% achieved", "Coverage 900 lines"),
        ("_", "One_under", "No underscore"),
        ("x!_%", "Literal x!_% token", "Literal x!AZ token"),
    ],
)
def test_sessions_list_queries_are_literal_substrings(
    tmp_path: Path, monkeypatch, capsys, query: str, matching: str, unrelated: str
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    wanted = store.create_session(str(tmp_path))
    store.save_context_summary(wanted.session_id, matching)
    newer = store.create_session(str(tmp_path))
    store.rename_session(newer.session_id, unrelated)
    monkeypatch.chdir(tmp_path)

    assert main([
        "--db-directory", str(db_dir), "sessions", "list",
        "--query", query, "--limit", "1", "--json",
    ]) == 0
    results = json.loads(capsys.readouterr().out)["sessions"]
    assert [result["session_id"] for result in results] == [wanted.session_id]


@pytest.mark.parametrize(
    ("query", "text", "lookalike"),
    [
        ("STRASSE_%", "Reparatur Straße_% prüfen", "Reparatur StraßeAX prüfen"),
        ("ΣΙΓΜΑΣ", "Αρχείο σιγμας", "Αρχείο σίγμας"),
    ],
)
def test_archived_metadata_search_uses_literal_unicode_casefold(
    tmp_path: Path, monkeypatch, capsys, query: str, text: str, lookalike: str
) -> None:
    project = str(tmp_path)
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    by_title = store.create_session(project)
    store.rename_session(by_title.session_id, text)
    by_summary = store.create_session(project)
    store.save_context_summary(by_summary.session_id, text)
    newer = store.create_session(project)
    store.rename_session(newer.session_id, lookalike)
    foreign = store.create_session(str(tmp_path / "other"))
    store.rename_session(foreign.session_id, text)
    wanted = {by_title.session_id, by_summary.session_id}

    monkeypatch.chdir(tmp_path)
    assert main([
        "--db-directory", str(db_dir), "sessions", "list", "--query", query, "--json"
    ]) == 0
    rows = json.loads(capsys.readouterr().out)["sessions"]
    assert {row["session_id"] for row in rows} == wanted
    # This is the resume picker's database search for sessions beyond its recent page.
    assert {
        row.session_id for row in _search_picker_sessions(store, project, query.casefold())
    } == wanted


def test_sessions_cli_searches_current_project_transcript_content(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    project = tmp_path / "project"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    store = SessionStore(db_dir / "sessions.db")
    current = store.create_session(str(project))
    external = store.create_session(str(other))
    timestamp = datetime.now(timezone.utc)
    store.save_message(
        current.session_id,
        Message(
            role="user",
            content="diagnose websocket reconnect regression",
            timestamp=timestamp,
        ),
    )
    store.save_message(
        external.session_id,
        Message(
            role="user",
            content="websocket reconnect from another project",
            timestamp=timestamp,
        ),
    )
    monkeypatch.chdir(project)

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "search",
            "--query",
            "websocket reconnect",
            "--json",
        ]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert [item["session_id"] for item in payload["matches"]] == [
        current.session_id
    ]


def test_sessions_cli_search_rejects_cross_project_scope(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    SessionStore(db_dir / "sessions.db")
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "--db-directory",
                str(db_dir),
                "sessions",
                "search",
                "--query",
                "needle",
                "--all-projects",
            ]
        )
        == 2
    )
    assert "scoped to the current project" in capsys.readouterr().err


def test_sessions_cli_renders_branch_tree_by_title(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    root = store.create_session(str(tmp_path))
    store.rename_session(root.session_id, "feature work")
    child = store.fork_session(root.session_id, branch_name="alternative")
    monkeypatch.chdir(tmp_path)

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "tree",
            "--session",
            "FEATURE WORK",
            "--json",
        ]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert [node["session_id"] for node in payload["sessions"]] == [
        root.session_id,
        child.session_id,
    ]
    assert payload["sessions"][1]["branch_name"] == "alternative"
    assert "alternative" in render_session_tree(store.session_tree(root.session_id))


def test_sessions_cli_renders_persisted_recovery_report(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.rename_session(session.session_id, "recovery target")
    turn_id = "turn-interrupted"
    store.start_turn(session.session_id, turn_id, "run command")
    store.save_tool_call(
        session.session_id,
        ToolCallRecord(
            call_id="call-command",
            tool_name="run_command",
            arguments={"command_line": "build"},
            approved=True,
            executed=False,
            dispatched=True,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id=turn_id,
    )
    store.interrupt_turn(turn_id)
    summary = recover_interrupted_turns(
        store,
        SafetyGuard(tmp_path),
        session.session_id,
    )
    assert summary.needs_attention is True
    monkeypatch.chdir(tmp_path)

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "recovery",
            "--session",
            "RECOVERY TARGET",
            "--json",
        ]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reports"][0]["turn_id"] == turn_id
    assert payload["reports"][0]["status"] == "needs_attention"
    assert payload["reports"][0]["unknown_calls"] == [
        {"call_id": "call-command", "tool": "run_command"}
    ]


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["activity", "--limit", "0"], "activity requires --limit"),
        (["activity", "--limit", "301"], "activity requires --limit"),
        (["activity", "--after-sequence", "-1"], "activity requires --limit"),
        (["activity", "--all-projects"], "session activity is scoped to the current project"),
        (["search", "--query", " "], "sessions search requires --query TEXT"),
        (
            ["search", "--query", "needle", "--all-projects"],
            "transcript search is scoped to the current project",
        ),
        (["list", "--limit", "0"], "limit must be positive"),
        (["list", "--session", "unused"], "--session requires 'sessions tree'"),
    ],
)
@pytest.mark.parametrize("machine", [False, True])
def test_invalid_session_query_options_do_not_open_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    message: str,
    machine: bool,
) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    db = tmp_path / "absent"
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    command = ["--db-directory", str(db), "sessions", *flags]
    if machine:
        command.append("--json")

    assert main(command) == 2
    assert not db.exists()
    output = capsys.readouterr()
    if machine:
        assert output.err == ""
        payload = json.loads(output.out)
        assert set(payload) == {"error"}
        error = payload["error"]
        assert error["category"] == "session"
        assert error["exit_code"] == 2
        assert error["retriable"] is False
        assert message in error["message"]
        assert "ash sessions --help" in error["remedy"]
    else:
        assert output.out == ""
        assert output.err.startswith(f"Error: {message}")

def test_misplaced_session_handoff_keeps_existing_error_without_opening_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    db = tmp_path / "absent"
    assert main([
        "--db-directory", str(db), "sessions", "list", "--handoff", "fixture", "--json",
    ]) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out)["error"]["message"] == (
        "--handoff requires sessions restart-context"
    )
    assert not db.exists()


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["list", "--limit", "1001"], "limit must be between 1 and 1000"),
        (
            ["search", "--query", "fixture", "--limit", "0"],
            "session search limit must be between 1 and 100",
        ),
        (
            ["search", "--query", "fixture", "--limit", "101"],
            "session search limit must be between 1 and 100",
        ),
        (
            ["search", "--query", "a" * 501, "--limit", "101"],
            "session search query exceeds 500 characters",
        ),
        (
            ["search", "--query", " ".join(["term"] * 21)],
            "session search query exceeds 20 terms",
        ),
        (
            ["search", "--query", " ".join(["term"] * 21), "--limit", "101"],
            "session search limit must be between 1 and 100",
        ),
    ],
    ids=[
        "list-limit", "search-zero", "search-limit", "length-first", "terms",
        "limit-before-terms",
    ],
)
@pytest.mark.parametrize("store_exists", [False, True], ids=["absent-db", "v23-db"])
@pytest.mark.parametrize("machine", [False, True], ids=["human", "json"])
def test_invalid_session_query_bounds_leave_storage_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    message: str,
    store_exists: bool,
    machine: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    database = tmp_path / "state" / "sessions.db"
    original = b""
    if store_exists:
        SessionStore(database).create_session(str(tmp_path))
        # Match the supported v23 fixture used by the restart-context regression.
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("ALTER TABLE sessions DROP COLUMN exclude_discovered_skills")
            conn.execute("DELETE FROM schema_migrations WHERE version = 24")
            conn.execute("PRAGMA user_version = 23")
        original = database.read_bytes()

    args = ["--db-directory", str(database.parent), "sessions", *flags]
    if machine:
        args.append("--json")
    assert main(args) == 1
    output = capsys.readouterr()
    if machine:
        assert output.err == ""
        error = json.loads(output.out)["error"]
        assert error["message"] == message
        assert error["exit_code"] == 1
    else:
        assert output.out == ""
        assert message in output.err
    if store_exists:
        assert database.read_bytes() == original
        assert not list(database.parent.glob("sessions.db.before-v*-migration.*.backup"))
    else:
        assert not database.parent.exists()


@pytest.mark.parametrize(
    "flags",
    [
        ["--handoff", "synthetic handoff"],
        ["--session", "fixture-source"],
        ["--all-projects", "--session", "fixture-source", "--handoff", "synthetic handoff"],
    ],
)
@pytest.mark.parametrize("machine", [False, True])
def test_invalid_restart_context_arguments_do_not_create_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    machine: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    database_directory = tmp_path / "not-created"
    command = ["--db-directory", str(database_directory), "sessions", "restart-context", *flags]
    if machine:
        command.append("--json")

    assert main(command) == 1
    output = capsys.readouterr()
    message = (
        "sessions restart-context requires --session ID and "
        "--handoff TEXT in the source workspace"
    )
    if machine:
        assert output.err == ""
        assert json.loads(output.out)["error"]["message"] == message
    else:
        assert output.out == ""
        assert message in output.err
    assert not database_directory.exists()


def test_invalid_restart_context_leaves_older_storage_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    database = tmp_path / "state" / "sessions.db"
    store = SessionStore(database)
    source = store.create_session(str(tmp_path))
    # Use the same synthetic v23 shape as the storage migration regression.
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN exclude_discovered_skills")
        conn.execute("DELETE FROM schema_migrations WHERE version = 24")
        conn.execute("PRAGMA user_version = 23")
    original = database.read_bytes()

    assert main([
        "--db-directory", str(database.parent), "sessions", "restart-context",
        "--session", source.session_id, "--json",
    ]) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert "requires --session ID and --handoff TEXT" in json.loads(output.out)["error"]["message"]
    with closing(sqlite3.connect(database)) as conn:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    backups = list(database.parent.glob("sessions.db.before-v*-migration.*.backup"))
    assert (version, database.read_bytes() == original, len(backups)) == (23, True, 0)


def test_valid_restart_context_creates_child_with_explicit_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("fcntl")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    database = tmp_path / "state" / "sessions.db"
    store = SessionStore(database)
    source = store.create_session(str(tmp_path))
    handoff = "Inspect this synthetic workspace."

    assert main([
        "--db-directory", str(database.parent), "sessions", "restart-context",
        "--session", source.session_id, "--handoff", handoff, "--json",
    ]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    payload = json.loads(output.out)
    assert payload["parent_session_id"] == source.session_id
    child = store.load_session(payload["session_id"])
    assert child.parent_session_id == source.session_id
    assert len(child.messages) == 1 and child.messages[0].content.endswith(handoff)
    assert store.load_session(source.session_id).messages == []


def test_sessions_cli_rejects_invalid_limit(tmp_path: Path, capsys) -> None:
    db_dir = tmp_path / "db"
    SessionStore(db_dir / "sessions.db")

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "--limit",
            "0",
        ]
    )

    assert status == 2
    assert "limit must be positive" in capsys.readouterr().err


@pytest.mark.parametrize(
    "raw",
    ["0", "-1", "²", "9" * 5000],
)
def test_session_prune_days_reject_malformed_or_unbounded_values(raw: str) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        parse_session_retention_days(raw)


def test_session_prune_days_accept_positive_decimal() -> None:
    assert parse_session_retention_days("30") == 30


def test_sessions_cli_rejects_tree_only_session_option(tmp_path: Path, capsys) -> None:
    db_dir = tmp_path / "db"
    SessionStore(db_dir / "sessions.db")

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "sessions",
            "list",
            "--session",
            "unused",
        ]
    )

    assert status == 2
    assert "requires 'sessions tree' or 'sessions recovery'" in capsys.readouterr().err


@pytest.mark.parametrize("work", ["message", "named", "goal", "turn_intent", "permission", "fork"])
def test_continue_prefers_retained_work_over_newer_empty_session(
    tmp_path: Path, work: str
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    project = str(tmp_path / "project")
    retained = store.create_session(project)
    if work == "message":
        store.save_message(
            retained.session_id,
            Message(role="user", content="Retained work", timestamp=datetime.now(timezone.utc)),
        )
    elif work == "named":
        store.rename_session(retained.session_id, "Named empty session")
    elif work == "goal":
        store.create_goal(retained.session_id, "Finish task", max_continuations=3)
    elif work == "turn_intent":
        store.start_turn(retained.session_id, "interrupted-turn", "Work")
    elif work == "permission":
        store.update_session_permission_mode(retained.session_id, "plan")
    elif work == "fork":
        retained = store.fork_session(
            retained.session_id, expected_project_path=project, message_count=0
        )
    empty = store.create_session(project)
    foreign = store.create_session(str(tmp_path / "foreign"))
    store.rename_session(foreign.session_id, "Foreign work")

    selected = asyncio.run(select_startup_session(
        store, project_path=project, continue_session=True
    ))
    assert selected.session_id == retained.session_id
    assert store.latest_session(project).session_id == empty.session_id
    assert store.resolve_session(empty.session_id, project).session_id == empty.session_id
    assert {s.session_id for s in store.list_sessions(project_path=project)} >= {
        empty.session_id, retained.session_id
    }


def test_continue_empty_only_project_preserves_existing_selection_behavior(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    project = str(tmp_path)
    store.create_session(project)
    latest = store.create_session(project)
    selected = asyncio.run(select_startup_session(
        store, project_path=project, continue_session=True
    ))
    assert selected.session_id == latest.session_id


def test_startup_continue_selects_latest_project_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    first = store.create_session(str(tmp_path))
    store.create_session(str(tmp_path))
    store.rename_session(first.session_id, "most recently touched")

    selection = asyncio.run(
        select_startup_session(
            store,
            project_path=str(tmp_path),
            continue_session=True,
        )
    )

    assert selection.session_id == first.session_id
    assert selection.cancelled is False


@pytest.mark.parametrize(
    ("selection_args", "protect_target"),
    [
        (["--session"], True),
        (["--resume"], True),
        (["--continue"], False),
    ],
)
def test_startup_retention_preserves_explicit_target_tree_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selection_args: list[str],
    protect_target: bool,
) -> None:
    home = tmp_path / "home"
    db_dir = tmp_path / "db"
    workspace = tmp_path / "workspace"
    other_workspace = tmp_path / "other-workspace"
    workspace.mkdir()
    other_workspace.mkdir()
    store = SessionStore(db_dir / "sessions.db")
    target = store.create_session(str(workspace), model="lmstudio/local-model")
    store.rename_session(target.session_id, "Explicit target")
    branch = store.fork_session(target.session_id, branch_name="work branch")
    unrelated = store.create_session(str(workspace), model="lmstudio/local-model")
    foreign = store.create_session(str(other_workspace), model="lmstudio/local-model")
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-model")
    monkeypatch.setenv("ASH_SESSION_RETENTION_DAYS", "1")

    class RuntimeReached(RuntimeError):
        pass

    def stop_after_selection(*args, **kwargs) -> None:
        raise RuntimeReached("startup selection completed")

    monkeypatch.setattr("ash.runtime.build_runtime", stop_after_selection)
    arguments = ["--db-directory", str(db_dir), *selection_args]
    if selection_args == ["--session"]:
        arguments.append(target.session_id)
    elif selection_args == ["--resume"]:
        arguments.append("Explicit target")

    if protect_target:
        with pytest.raises(RuntimeReached, match="startup selection completed"):
            main(arguments)
        assert store.load_session(target.session_id).session_id == target.session_id
        assert store.load_session(branch.session_id).session_id == branch.session_id
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(unrelated.session_id)
    else:
        assert main(arguments) == 1
        assert "no session found to continue" in capsys.readouterr().err
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(target.session_id)
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(branch.session_id)
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(unrelated.session_id)

    assert store.load_session(foreign.session_id).session_id == foreign.session_id


@pytest.mark.skipif(os.name != "posix", reason="POSIX session lease contract")
@pytest.mark.parametrize("selector", ["--resume", "--session"])
@pytest.mark.parametrize("event_output", [False, True], ids=["human", "ci"])
def test_busy_startup_resume_preserves_unrelated_expired_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    selector: str, event_output: bool,
) -> None:
    from ash import runtime
    from ash.providers.base import ProviderABC

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    target = store.create_session(str(workspace), model="lmstudio/local-fixture")
    store.rename_session(target.session_id, "Busy synthetic session")
    branch = store.fork_session(target.session_id, branch_name="Saved notes")
    unrelated = store.create_session(str(workspace), model="lmstudio/local-fixture")
    foreign = store.create_session(str(tmp_path / "foreign"))
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute("UPDATE sessions SET updated_at = ?", ("2000-01-01T00:00:00+00:00",))

    class InertProvider(ProviderABC):
        provider_family = "lmstudio"
        model_name = "local-fixture"

        def count_tokens(self, text: str) -> int:
            return len(text)

        def stream_chat(self, *_args: object, **_kwargs: object):
            pytest.fail("busy synthetic session must never invoke a model")

    build_runtime = runtime.build_runtime

    def build_inert_runtime(config, ui, *, session_store, **_kwargs):
        return build_runtime(
            config, ui, provider=InertProvider(), session_store=session_store,
            runtime_capability_profile=runtime.RuntimeCapabilityProfile.TURN_ONLY,
            run_maintenance=False,
        )

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    monkeypatch.setenv("ASH_SESSION_RETENTION_DAYS", "1")
    monkeypatch.setattr(runtime, "build_runtime", build_inert_runtime)
    selected = "Busy synthetic session" if selector == "--resume" else target.session_id
    lease = store.acquire_session_runtime_lease(target.session_id)
    try:
        args = ["--db-directory", str(db_dir), selector, selected]
        if event_output:
            args.extend(["--ci", "--prompt", "fixture only"])
        result = main(args)
    finally:
        lease.close()

    captured = capsys.readouterr()
    assert result == 1
    if event_output:
        assert captured.err == ""
        event = json.loads(captured.out)
        assert event["type"] == "error"
        assert event["error"]["category"] == "session"
        assert event["error"]["retriable"] is True
        assert "active in another Ash process" in event["error"]["message"]
    else:
        assert captured.out == ""
        assert "active in another Ash process" in captured.err
        assert "Wait for the other Ash process" in captured.err
    assert store.session_exists(target.session_id)
    assert store.session_exists(branch.session_id)
    assert store.session_exists(foreign.session_id)
    assert store.session_exists(unrelated.session_id), (
        "refusing a busy startup must not prune unrelated saved history"
    )


@pytest.mark.parametrize("with_store", [False, True], ids=["absent", "expired-session"])
@pytest.mark.parametrize("event_output", [False, True], ids=["human", "ci"])
def test_startup_fork_requires_source_before_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_store: bool,
    event_output: bool,
) -> None:
    from io import StringIO

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(project))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    monkeypatch.setenv("ASH_SESSION_RETENTION_DAYS", "1")
    monkeypatch.setattr("sys.stdin", StringIO(""))
    database = tmp_path / "state" / "sessions.db"
    if with_store:
        store = SessionStore(database)
        expired = store.create_session(str(project))
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                ("2000-01-01T00:00:00+00:00", expired.session_id),
            )

    def unexpected_runtime(*_args: object, **_kwargs: object) -> None:
        pytest.fail("invalid fork started the runtime")

    monkeypatch.setattr("ash.runtime.build_runtime", unexpected_runtime)
    args = ["--db-directory", str(database.parent), "--fork-session"]
    if event_output:
        args.extend(["--ci", "--prompt", "fixture only"])
    assert main(args) == 1
    captured = capsys.readouterr()
    message = "--fork-session requires --continue, --resume, or --session"
    if event_output:
        assert captured.err == ""
        event = json.loads(captured.out)
        assert event["type"] == "error"
        assert event["error"]["category"] == "session"
        assert event["error"]["message"] == message
        assert event["error"]["exit_code"] == 1
    else:
        assert captured.out == ""
        assert f"Error [session]: {message}" in captured.err
    if with_store:
        assert store.session_exists(expired.session_id)
    else:
        assert not database.parent.exists()


@pytest.mark.parametrize("selector", ["--resume", "--continue", "--session"])
def test_context_continuations_rejects_saved_session_before_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selector: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    database = tmp_path / "sessions" / "sessions.db"
    store = SessionStore(database)
    source = store.create_session(str(tmp_path), model="lmstudio/local-fixture")
    store.rename_session(source.session_id, "Fixture draft")

    def unexpected_runtime(*_args: object, **_kwargs: object) -> None:
        pytest.fail("invalid option combination started a runtime")

    monkeypatch.setattr("ash.runtime.build_runtime", unexpected_runtime)
    selection = [selector]
    if selector != "--continue":
        selection.append(source.session_id)
    with pytest.raises(SystemExit) as error:
        main([
            "--db-directory", str(database.parent), "--prompt", "fixture only",
            "--context-continuations", "1", "--fork-session", *selection,
        ])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--context-continuations requires a new one-shot session" in captured.err
    remaining = store.list_sessions(project_path=str(tmp_path))
    assert [session.session_id for session in remaining] == [source.session_id]


def test_conflicting_context_window_options_do_not_create_session_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    database_directory = tmp_path / "absent"

    with pytest.raises(SystemExit) as error:
        main([
            "--db-directory", str(database_directory), "--prompt", "fixture only",
            "--context-continuations", "1", "--resume", "missing-fixture-session",
        ])
    assert error.value.code == 2
    assert "--context-continuations requires a new one-shot session" in capsys.readouterr().err
    assert not database_directory.exists()


@pytest.mark.parametrize("fork_enabled", [False, True], ids=["new-window", "fork"])
def test_valid_context_window_options_reach_runtime_without_inference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fork_enabled: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-fixture")
    database = tmp_path / "sessions" / "sessions.db"
    args = ["--db-directory", str(database.parent), "--prompt", "fixture only"]
    if fork_enabled:
        store = SessionStore(database)
        source = store.create_session(str(tmp_path), model="lmstudio/local-fixture")
        args.extend(["--context-continuations", "0", "--resume", source.session_id, "--fork-session"])
    else:
        args.extend(["--context-continuations", "1"])

    class RuntimeReached(RuntimeError):
        pass

    def stop_before_runtime(*_args: object, **_kwargs: object) -> None:
        raise RuntimeReached

    monkeypatch.setattr("ash.runtime.build_runtime", stop_before_runtime)
    with pytest.raises(RuntimeReached):
        main(args)
    if fork_enabled:
        rows = store.list_sessions(project_path=str(tmp_path))
        assert len(rows) == 2
        assert any(session.parent_session_id == source.session_id for session in rows)


@pytest.mark.parametrize("choice", ["cancel", "accept", "fork", "stale", "busy"])
def test_bare_resume_protects_picker_choice_before_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    target = store.create_session(str(workspace), model="lmstudio/status-fixture")
    store.rename_session(target.session_id, "Expired synthetic target")
    branch = store.fork_session(target.session_id, branch_name="Expired synthetic branch")
    unrelated = store.create_session(str(workspace))
    foreign = store.create_session(str(tmp_path / "foreign"))
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute("UPDATE sessions SET updated_at = ?", ("2000-01-01T00:00:00+00:00",))

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/status-fixture")
    monkeypatch.setenv("ASH_SESSION_RETENTION_DAYS", "1")
    monkeypatch.setattr("ash.ui.prompt.terminal_supports_cursor_ui", lambda: True)
    visible: set[str] = set()

    async def pick(
        picker_store: SessionStore, *, project_path: str, **_kwargs: object,
    ) -> str | None:
        visible.update(
            item.session_id for item in picker_store.list_sessions(project_path=project_path)
        )
        if choice == "stale":
            return "missing-fixture-session"
        if choice in {"accept", "fork", "busy"} and target.session_id in visible:
            return target.session_id
        return None

    monkeypatch.setattr("ash.commands.sessions.pick_session", pick)

    class RuntimeReached(RuntimeError):
        pass

    def stop_before_runtime(*_args: object, **_kwargs: object) -> None:
        raise RuntimeReached

    monkeypatch.setattr("ash.runtime.build_runtime", stop_before_runtime)
    args = ["--db-directory", str(db_dir), "--resume"]
    if choice == "fork":
        args.append("--fork-session")
    lease = (
        store.acquire_session_runtime_lease(target.session_id) if choice == "busy" else None
    )
    result: int | str
    try:
        result = main(args)
    except RuntimeReached:
        result = "selected"
    finally:
        if lease is not None:
            lease.close()

    expected = {"cancel": 0, "accept": "selected", "fork": "selected", "stale": 1, "busy": 1}
    expected_project = {target.session_id, branch.session_id, unrelated.session_id}
    assert {
        "result": result,
        "picker_shows_project": visible == expected_project,
        "target": store.session_exists(target.session_id),
        "branch": store.session_exists(branch.session_id),
        "unrelated": store.session_exists(unrelated.session_id),
        "foreign": store.session_exists(foreign.session_id),
    } == {
        "result": expected[choice],
        "picker_shows_project": True,
        "target": True,
        "branch": True,
        "unrelated": choice in {"cancel", "stale", "busy"},
        "foreign": True,
    }
    tree = store.session_tree(target.session_id)
    assert len(tree) == (3 if choice == "fork" else 2)
    if choice == "fork":
        assert sum(node.parent_session_id == target.session_id for node in tree) == 2

@pytest.mark.parametrize(
    "selection_args",
    [
        ["--session", "missing-session-id"],
        ["--resume", "missing title"],
        ["--resume", "Duplicate title"],
    ],
)
def test_invalid_explicit_resume_does_not_delete_expired_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selection_args: list[str],
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = SessionStore(tmp_path / "db" / "sessions.db")
    sessions = [store.create_session(str(workspace)) for _ in range(2)]
    if selection_args[-1] == "Duplicate title":
        for session in sessions:
            store.rename_session(session.session_id, "Duplicate title")
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_MODEL", "lmstudio/local-model")
    monkeypatch.setenv("ASH_SESSION_RETENTION_DAYS", "1")

    assert main(["--db-directory", str(tmp_path / "db"), *selection_args]) != 0
    assert all(store.session_exists(session.session_id) for session in sessions)


@pytest.mark.parametrize("action", ["tree", "recovery", "activity"])
@pytest.mark.parametrize("case", ["missing", "empty", "ambiguous", "other-project"])
def test_session_selection_errors_are_structured_in_json_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    case: str,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "db"
    store = SessionStore(db / "sessions.db")
    ids: list[str] = []
    selection: list[str] = []
    foreign_workspace = tmp_path / "distinct-foreign-workspace"
    if case == "missing":
        selection = ["--session", "synthetic missing title"]
        expected = "no session named or identified"
    elif case == "empty":
        expected = "no sessions found in this project"
    elif case == "ambiguous":
        for title in ("Duplicate title", "DUPLICATE TITLE"):
            session = store.create_session(str(workspace))
            store.rename_session(session.session_id, title)
            ids.append(session.session_id)
        selection = ["--session", "duplicate title"]
        expected = "is ambiguous"
    else:
        session = store.create_session(str(foreign_workspace))
        ids.append(session.session_id)
        selection = ["--session", session.session_id]
        expected = "session belongs to a different project"

    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.delenv("ASH_PROFILE", raising=False)

    assert main(["--db-directory", str(db), "sessions", action, "--json", *selection]) == 2
    output = capsys.readouterr()
    assert output.err == ""
    payload = json.loads(output.out)
    assert set(payload) == {"error"}
    error = payload["error"]
    assert error["category"] == "session"
    assert error["exit_code"] == 2
    assert error["retriable"] is False
    assert expected in error["message"]
    assert "ash sessions list" in error["remedy"]
    assert foreign_workspace.name not in output.out
    assert str(foreign_workspace) not in output.out
    assert all(store.session_exists(session_id) for session_id in ids)


def test_session_selection_does_not_forward_internal_key_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("ASH_PROFILE", raising=False)
    db = tmp_path / "db"
    store = SessionStore(db / "sessions.db")
    session = store.create_session(str(tmp_path))
    diagnostic = "synthetic internal detail"

    def no_longer_available(*_args: object) -> None:
        raise KeyError(diagnostic)

    monkeypatch.setattr(SessionStore, "session_tree", no_longer_available)
    assert main(["--db-directory", str(db), "sessions", "tree", "--json",
                 "--session", session.session_id]) == 2
    output = capsys.readouterr()
    assert output.err == ""
    assert diagnostic not in output.out
    assert json.loads(output.out)["error"]["message"] == (
        "The selected session could not be read in this project."
    )


def test_session_activity_finds_unicode_title_only_in_current_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "db"
    store = SessionStore(db / "sessions.db")
    target = store.create_session(str(tmp_path))
    unaccented = store.create_session(str(tmp_path))
    foreign = store.create_session(str(tmp_path / "other"))
    store.rename_session(target.session_id, "Équipe Straße")
    store.rename_session(unaccented.session_id, "Equipe Strasse")
    store.rename_session(foreign.session_id, "ÉQUIPE STRASSE")

    result = main(
        ["--db-directory", str(db), "sessions", "activity", "--session", "équipe strasse", "--json"]
    )

    assert result == 0
    assert json.loads(capsys.readouterr().out)["session_id"] == target.session_id


def test_startup_resume_does_not_fork_a_wrong_unicode_title_match(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    first = store.create_session(str(tmp_path))
    second = store.create_session(str(tmp_path))
    store.rename_session(first.session_id, "Straße")
    store.rename_session(second.session_id, "STRASSE")

    with pytest.raises(SessionResolutionError, match="ambiguous"):
        asyncio.run(
            select_startup_session(
                store, project_path=str(tmp_path), resume="strasse", fork_session=True
            )
        )

    assert {s.session_id for s in store.list_sessions(project_path=str(tmp_path))} == {
        first.session_id,
        second.session_id,
    }
    selected = asyncio.run(
        select_startup_session(store, project_path=str(tmp_path), resume=first.session_id)
    )
    assert selected.session_id == first.session_id


def test_startup_resume_supports_name_and_fork(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    original = store.create_session(str(tmp_path))
    store.rename_session(original.session_id, "auth refactor")

    selection = asyncio.run(
        select_startup_session(
            store,
            project_path=str(tmp_path),
            resume="AUTH REFACTOR",
            fork_session=True,
        )
    )

    assert selection.session_id != original.session_id
    assert store.load_session(selection.session_id).title == "auth refactor (fork)"


def test_startup_fork_rejects_legacy_session_from_another_project(
    tmp_path: Path,
) -> None:
    current_project = tmp_path / "current"
    foreign_project = tmp_path / "foreign"
    current_project.mkdir()
    foreign_project.mkdir()
    store = SessionStore(tmp_path / "sessions.db")
    foreign = store.create_session(str(foreign_project))

    with pytest.raises(ValueError, match="different workspace") as exc_info:
        asyncio.run(
            select_startup_session(
                store,
                project_path=str(current_project),
                legacy_session_id=foreign.session_id,
                fork_session=True,
            )
        )

    assert type(exc_info.value) is ValueError
    assert store.session_tree(foreign.session_id)[0].children == ()


def test_bare_resume_requires_tty_and_honors_picker_cancel(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    store.create_session(str(tmp_path))

    with pytest.raises(ValueError, match="interactive terminal"):
        asyncio.run(
            select_startup_session(
                store,
                project_path=str(tmp_path),
                resume="",
                interactive=False,
            )
        )

    async def cancel() -> None:
        return None

    selection = asyncio.run(
        select_startup_session(
            store,
            project_path=str(tmp_path),
            resume="",
            interactive=True,
            picker=cancel,
        )
    )
    assert selection.cancelled is True


def test_bare_resume_rejects_full_screen_picker_in_screen_reader_mode(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    store.create_session(str(tmp_path))

    async def forbidden_picker() -> None:
        raise AssertionError("screen-reader mode must not open the session picker")

    with pytest.raises(ValueError, match="screen-reader mode"):
        asyncio.run(
            select_startup_session(
                store,
                project_path=str(tmp_path),
                resume="",
                interactive=True,
                screen_reader_mode=True,
                picker=forbidden_picker,
            )
        )


def test_bare_resume_rejects_full_screen_picker_in_limited_terminal_mode(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    store.create_session(str(tmp_path))

    async def forbidden_picker() -> None:
        raise AssertionError("limited terminal mode must not open the session picker")

    with pytest.raises(ValueError, match="limited terminal mode"):
        asyncio.run(
            select_startup_session(
                store,
                project_path=str(tmp_path),
                resume="",
                interactive=False,
                limited_terminal_mode=True,
                picker=forbidden_picker,
            )
        )


def test_startup_bare_resume_lists_sessions_linearly_in_screen_reader_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    db_dir = tmp_path / "db"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = SessionStore(db_dir / "sessions.db")
    session = store.create_session(str(workspace), model="ollama/test-model")
    store.rename_session(session.session_id, "Accessible Session")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASH_MODEL", "ollama/test-model")
    monkeypatch.setenv("ASH_SCREEN_READER_MODE", "true")

    status = main(
        [
            "--db-directory",
            str(db_dir),
            "--resume",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert session.session_id in captured.out
    assert "Accessible Session" in captured.out
    assert "screen-reader mode" in captured.err.casefold()
    assert "--resume SESSION" in captured.err


def test_continue_reports_empty_project(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")

    with pytest.raises(ValueError, match="no session found"):
        asyncio.run(
            select_startup_session(
                store,
                project_path=str(tmp_path),
                continue_session=True,
            )
        )


@pytest.mark.parametrize("selection", [("--resume",), ("--continue",), ("--session", "saved")])
def test_resume_without_provider_explains_offline_session_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selection: tuple[str, ...],
) -> None:
    db_dir = tmp_path / "db"
    store = SessionStore(db_dir / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.rename_session(session.session_id, "Saved work")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("ash.commands.setup._has_provider_configured", lambda _: False)

    assert main(["--db-directory", str(db_dir), *selection]) == 2
    captured = capsys.readouterr()
    assert "ash setup" in captured.err
    assert "ash sessions list" in captured.err
    assert "without a configured provider" in captured.err
    assert "same project" in captured.err
    assert "same --profile or --db-directory options" in captured.err
    assert captured.out == ""

    assert main(["--db-directory", str(db_dir), "sessions", "list"]) == 0
    assert session.session_id in capsys.readouterr().out


@pytest.mark.parametrize("workspace_kind", ["missing", "file"])
@pytest.mark.parametrize("interface", ["prompt", "sessions"])
@pytest.mark.parametrize(
    ("debug", "plain"),
    [("0", "none"), ("1", "none"), ("1", "ci"), ("1", "NO_COLOR"), ("1", "ASH_NO_COLOR")],
)
def test_invalid_workspace_precedes_setup_and_session_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workspace_kind: str,
    interface: str,
    debug: str,
    plain: str,
) -> None:
    invalid = tmp_path / "invalid-workspace"
    if workspace_kind == "file":
        invalid.write_text("synthetic ordinary file\n")
    home = tmp_path / "private-home"
    home.mkdir()
    database = tmp_path / "untouched-db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(invalid))
    monkeypatch.setenv("ASH_DEBUG", debug)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("ASH_NO_COLOR", raising=False)
    if plain in {"NO_COLOR", "ASH_NO_COLOR"}:
        monkeypatch.setenv(plain, "1")

    if interface == "prompt":
        args = ["-p", "synthetic validation text", "--output-format", "json"]
    else:
        args = ["sessions", "list", "--json"]
    flags = ["--ci"] if plain == "ci" else []
    code = main([*flags, "--db-directory", str(database), *args])
    rendered = capsys.readouterr()
    assert not database.exists() and list(home.iterdir()) == []
    assert code == 2 and rendered.err == ""
    result = json.loads(rendered.out)
    assert result["error"] == {
        "category": "config",
        "message": "The configured workspace root is not an existing directory.",
        "remedy": (
            "Set ASH_WORKSPACE_ROOT or the workspace_root setting to "
            "an existing directory, or remove the override to use the current project."
        ),
        "exit_code": 2,
        "retriable": False,
    }
    if interface == "prompt":
        assert result["type"] == "error" and result["session_id"] is None


def test_existing_workspace_session_query_remains_available_without_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = tmp_path / "db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    assert main(["--db-directory", str(database), "sessions", "list", "--json"]) == 0
    result = capsys.readouterr()
    assert result.err == "" and json.loads(result.out) == {"sessions": []}


def test_all_projects_can_list_saved_session_after_workspace_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    old_workspace = tmp_path / "no-longer-present"
    database = tmp_path / "db"
    store = SessionStore(database / "sessions.db")
    session = store.create_session(str(old_workspace))
    assert not old_workspace.exists()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(old_workspace))
    assert main([
        "--db-directory", str(database), "sessions", "list", "--all-projects", "--json",
    ]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    visible = json.loads(result.out)["sessions"]
    assert [record["session_id"] for record in visible] == [session.session_id]
