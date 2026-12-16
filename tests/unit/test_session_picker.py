import asyncio
from datetime import datetime, timedelta, timezone
import threading

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.output import DummyOutput
from rich.cells import cell_len

from ash.core.session import SessionPreviewMessage, SessionSummary
from ash.ui.session_picker import SessionPicker


class SizedDummyOutput(DummyOutput):
    def __init__(self, columns: int, rows: int = 24) -> None:
        self.columns = columns
        self.rows = rows

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)


def _summary(session_id: str, title: str) -> SessionSummary:
    now = datetime.now(timezone.utc)
    return SessionSummary(
        session_id=session_id,
        project_path="/workspace",
        title=title,
        created_at=now - timedelta(hours=1),
        updated_at=now,
        message_count=4,
        model="openai/gpt-5",
    )


def _plain(value) -> str:
    return "".join(fragment[1] for fragment in to_formatted_text(value))


@pytest.mark.asyncio
async def test_no_match_enter_keeps_search_open_and_allows_recovery() -> None:
    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
            search_sessions=lambda _: (),
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        pipe.send_text("unmatched\r")
        try:
            for _ in range(100):
                if picker._query == "unmatched" and picker._accept_task is None and picker._search_task is None:
                    break
                await asyncio.sleep(0.01)
            assert picker._query == "unmatched"
            assert picker._accept_task is None
            assert not pending.done()
            picker.search_buffer.text = "backend"
            pipe.send_text("\r")
            assert await asyncio.wait_for(pending, 2) == "second-id"
        finally:
            if not pending.done():
                pipe.send_bytes(b"\x03")
                await asyncio.wait_for(pending, 2)


@pytest.mark.asyncio
async def test_session_picker_navigates_and_selects() -> None:
    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
            input=pipe,
            output=DummyOutput(),
        )
        pending = picker.run()
        pipe.send_bytes(b"\x1b[B")
        pipe.send_text("\r")

        assert await pending == "second-id"


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows", "columns"), [(3, 42), (10, 2), (10, 4), (4, 8)])
async def test_session_picker_cannot_resume_a_hidden_session(rows: int, columns: int) -> None:
    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "日本語")],
            input=pipe,
            output=SizedDummyOutput(columns=columns, rows=rows),
        )
        keys = iter((b"\r", b"\x03"))
        picker.application.after_render += lambda app: pipe.send_bytes(next(keys, b""))
        result = await asyncio.wait_for(picker.run(), 2)
        assert result == ("first-id" if (rows, columns) == (4, 8) else None)


def test_session_picker_displays_a_placeholder_for_zero_width_titles() -> None:
    picker = SessionPicker([_summary("first-id", "\u200b")], output=DummyOutput())
    assert "> (untitled)" in _plain(picker._render_row(0, 42))


@pytest.mark.asyncio
async def test_pending_resume_rechecks_size_when_transcript_search_finishes() -> None:
    output = SizedDummyOutput(columns=42, rows=6)

    def search_sessions(_query: str) -> tuple[SessionSummary, ...]:
        output.rows = 3  # split shrank after Enter, before the match arrived
        return (_summary("archived-id", "Archived"),)

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("recent-id", "Recent")],
            search_sessions=search_sessions,
            input=pipe,
            output=output,
        )

        def cancel_after_search(app) -> None:
            if (
                not app.is_done
                and picker._selected_session_id() == "archived-id"
                and picker._accept_task is None
            ):
                pipe.send_bytes(b"\x03")

        picker.application.after_render += cancel_after_search
        pipe.send_text("needle\r")
        assert await asyncio.wait_for(picker.run(), 2) is None
        assert picker._selected_session_id() == "archived-id"


@pytest.mark.asyncio
async def test_session_picker_filters_without_loading_transcripts() -> None:
    loaded: list[str] = []

    def load_preview(session_id: str) -> tuple[SessionPreviewMessage, ...]:
        loaded.append(session_id)
        raise AssertionError("search must not load transcripts")

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
            load_preview=load_preview,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("backend\r")

        assert await pending == "second-id"
        assert loaded == []


@pytest.mark.asyncio
async def test_session_picker_can_match_transcript_search_without_loading_transcripts() -> None:
    loaded: list[str] = []
    queries: list[str] = []

    def search_sessions(query: str) -> tuple[SessionSummary, ...]:
        queries.append(query)
        return (_summary("first-id", "Frontend"),) if query == "websocket reconnect" else ()

    def load_preview(session_id: str) -> tuple[SessionPreviewMessage, ...]:
        loaded.append(session_id)
        raise AssertionError("search must not load transcripts")

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
            load_preview=load_preview,
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = picker.run()
        pipe.send_text("websocket reconnect\r")

        assert await pending == "first-id"
        assert queries[-1] == "websocket reconnect"
        assert loaded == []


def test_session_picker_resets_selection_when_query_changes() -> None:
    picker = SessionPicker(
        [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
        output=DummyOutput(),
    )
    picker._move(1)

    picker.search_buffer.text = "e"

    assert picker._selected_session_id() == "first-id"


@pytest.mark.asyncio
async def test_session_picker_transcript_search_failure_keeps_metadata_search_available() -> None:
    def search_sessions(query: str) -> tuple[SessionSummary, ...]:
        raise RuntimeError(f"search unavailable for {query}")

    picker = SessionPicker(
        [_summary("first-id", "Frontend"), _summary("second-id", "Backend")],
        search_sessions=search_sessions,
        output=DummyOutput(),
    )
    picker.search_buffer.text = "backend"

    await picker._search_latest_query()

    assert picker._selected_session_id() == "second-id"
    footer = _plain(picker._render_footer())
    assert "Recent only" in footer and "search failed" in footer and "retry" in footer
    assert "backend" not in footer

    picker.search_buffer.text = ""
    assert "Recent only" not in _plain(picker._render_footer())


@pytest.mark.asyncio
async def test_history_failure_is_not_an_empty_result_and_editing_retries() -> None:
    def search_sessions(query: str) -> tuple[SessionSummary, ...]:
        if query == "arch":
            raise OSError("private storage details")
        if query == "archive":
            return (_summary("older-id", "Archive"),)
        return ()

    picker = SessionPicker(
        [_summary("recent-id", "Recent")],
        search_sessions=search_sessions,
        output=DummyOutput(),
    )
    picker.search_buffer.text = "arch"
    await picker._search_latest_query()
    row = _plain(picker._render_row(0, 80))
    assert "Search failed" in row and "retry" in row
    assert "private storage details" not in row
    assert picker._selected_session_id() is None

    picker.search_buffer.text = "archive"
    await picker._search_latest_query()
    assert picker._selected_session_id() == "older-id"
    assert "Recent only" not in _plain(picker._render_footer())

    picker.search_buffer.text = "absent"
    await picker._search_latest_query()
    assert "No matching sessions" in _plain(picker._render_row(0, 80))


@pytest.mark.asyncio
async def test_session_picker_previews_on_demand_and_cancels() -> None:
    loaded: list[str] = []

    def load_preview(session_id: str) -> tuple[SessionPreviewMessage, ...]:
        loaded.append(session_id)
        return (SessionPreviewMessage(role="assistant", content="preview"),)

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend")],
            load_preview=load_preview,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_bytes(b"\x00")
        for _ in range(100):
            if loaded:
                break
            await asyncio.sleep(0.01)
        pipe.send_bytes(b"\x03")

        assert await pending is None
        assert loaded == ["first-id"]


def test_session_picker_sanitizes_persisted_list_metadata() -> None:
    summary = _summary("first-id", "s\x1b[2J\u202ex\u202c\nf")
    summary.model = "openai/model\x1b]0;owned\x07\nforged-model"
    picker = SessionPicker([summary], output=DummyOutput())

    rendered = _plain(picker._list_control.create_content(80, 1).get_line(0))

    assert "\x1b[2J" not in rendered
    assert "\x1b]0;" not in rendered
    assert "\u202e" not in rendered
    assert "\n" not in rendered
    assert "s\\x1b" in rendered
    assert "openai/model\\x1b]0;owned" in rendered


def test_session_picker_redacts_credentials_in_titles() -> None:
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    picker = SessionPicker(
        [_summary("first-id", f"Investigate {secret}")], output=DummyOutput()
    )

    rendered = _plain(picker._list_control.create_content(80, 1).get_line(0))
    assert secret not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.asyncio
async def test_session_picker_sanitizes_and_redacts_transcript_preview() -> None:
    secret = "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz"

    def load_preview(_session_id: str) -> tuple[SessionPreviewMessage, ...]:
        return (
            SessionPreviewMessage(
                role="assistant",
                content=f"answer\x1b[2J\u202ehidden\u202c {secret}",
            ),
        )

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "Frontend")],
            load_preview=load_preview,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_bytes(b"\x00")
        for _ in range(100):
            rendered = _plain(picker._render_preview())
            if "answer" in rendered:
                break
            await asyncio.sleep(0.01)
        pipe.send_bytes(b"\x03")
        assert await pending is None

    assert "\x1b[2J" not in rendered
    assert "\u202e" not in rendered
    assert "answer\\x1b[2J\\u202ehidden\\u202c" in rendered
    assert "sk-proj-" not in rendered


def test_session_picker_uses_ash_identity_and_cell_safe_narrow_rows(
    monkeypatch,
) -> None:
    summary = _summary("abcdefgh-1234", "会議👨‍💻-extremely-long-session-title")
    summary.model = "custom/非常に長いモデル名-with-extra-suffix"
    output = SizedDummyOutput(columns=34)
    picker = SessionPicker([summary], output=output)
    monkeypatch.setattr(
        "ash.ui.session_picker.get_app_or_none",
        lambda: picker.application,
    )

    title = _plain(picker.application.layout.container.children[0].content.text)
    row = _plain(picker._list_control.create_content(34, 1).get_line(0))

    assert title.startswith("ASH  ·  Resume session")
    assert cell_len(row) <= 34
    assert "会議" in row or "👨‍💻" in row


@pytest.mark.parametrize("columns", [1, 2, 3, 4, 6, 8, 12, 18, 28, 34])
def test_session_picker_prioritizes_titles_and_fits_tiny_terminals(
    monkeypatch, columns
) -> None:
    picker = SessionPicker(
        [_summary("first-id", "Frontend work")],
        output=SizedDummyOutput(columns=columns),
    )
    monkeypatch.setattr(
        "ash.ui.session_picker.get_app_or_none",
        lambda: picker.application,
    )

    row = _plain(picker._list_control.create_content(columns, 1).get_line(0))
    assert cell_len(row) <= columns
    assert row.startswith(">")
    if 4 <= columns <= 12:
        assert "F" in row
        assert "msg" not in row


@pytest.mark.asyncio
async def test_session_picker_redacts_and_bounds_preview_load_errors() -> None:
    secret = "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz"

    def fail_preview(_session_id: str) -> tuple[SessionPreviewMessage, ...]:
        raise RuntimeError("backend failed \x1b[2J " + secret + " X" * 500)

    picker = SessionPicker(
        [_summary("first-id", "Frontend work")],
        load_preview=fail_preview,
        output=DummyOutput(),
    )
    picker._previewed_id = "first-id"
    picker._preview_generation = 1

    await picker._load_preview_for_selection()
    rendered = _plain(picker._render_preview())

    assert rendered.startswith("Could not load preview: backend failed")
    assert "sk-proj-" not in rendered
    assert "\x1b[2J" not in rendered
    assert "\\x1b[2J" in rendered
    assert len(rendered) <= 350


@pytest.mark.asyncio
async def test_session_picker_enter_does_not_wait_for_search_when_metadata_match_is_visible() -> None:
    search_started = threading.Event()
    release_search = threading.Event()
    search_finished = threading.Event()

    def search_sessions(_query: str) -> tuple[SessionSummary, ...]:
        search_started.set()
        release_search.wait(timeout=15)
        search_finished.set()
        return ()

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("frontend-id", "Frontend")],
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("slow")
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(search_started.wait, 1), 1
            )
            picker.search_buffer.text = "frontend"
            pipe.send_text("\r")
            assert await asyncio.wait_for(pending, 3) == "frontend-id"
            assert not search_finished.is_set()
        finally:
            release_search.set()


@pytest.mark.asyncio
async def test_session_picker_enter_does_not_wait_for_search_after_clearing_query() -> None:
    search_started = threading.Event()
    release_search = threading.Event()
    search_finished = threading.Event()

    def search_sessions(_query: str) -> tuple[SessionSummary, ...]:
        search_started.set()
        release_search.wait(timeout=15)
        search_finished.set()
        return ()

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("recent-id", "Recent")],
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("slow")
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(search_started.wait, 1), 1
            )
            picker.search_buffer.text = ""
            pipe.send_text("\r")
            assert await asyncio.wait_for(pending, 3) == "recent-id"
            assert not search_finished.is_set()
        finally:
            release_search.set()


@pytest.mark.asyncio
async def test_session_picker_query_change_cancels_pending_acceptance() -> None:
    search_started = threading.Event()
    release_search = threading.Event()
    search_finished = threading.Event()

    def search_sessions(_query: str) -> tuple[SessionSummary, ...]:
        search_started.set()
        release_search.wait(timeout=15)
        search_finished.set()
        return ()

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("frontend-id", "Frontend")],
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("slow\r")
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(search_started.wait, 1), 1
            )
            picker.search_buffer.text = "frontend"
            await asyncio.sleep(0)
            assert not pending.done()
            assert picker._accept_task is None
            pipe.send_text("\r")
            assert await asyncio.wait_for(pending, 3) == "frontend-id"
            assert not search_finished.is_set()
        finally:
            release_search.set()


@pytest.mark.asyncio
async def test_session_picker_repeated_enter_exits_only_once_during_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archived = _summary("archived-id", "Archived")
    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("recent-id", "Recent")],
            search_sessions=lambda _query: (archived,),
            input=pipe,
            output=DummyOutput(),
        )
        exit_calls: list[str | None] = []
        original_exit = picker.application.exit

        def record_exit(*, result: str | None = None) -> None:
            exit_calls.append(result)
            original_exit(result=result)

        monkeypatch.setattr(picker.application, "exit", record_exit)
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("needle\r\r")

        assert await asyncio.wait_for(pending, 2) == archived.session_id
        assert exit_calls == [archived.session_id]


@pytest.mark.asyncio
async def test_session_picker_search_keeps_loop_live_and_escape_responsive() -> None:
    started = threading.Event()
    release = threading.Event()
    search_finished = threading.Event()
    queries: list[str] = []

    def search_sessions(query: str) -> tuple[SessionSummary, ...]:
        queries.append(query)
        started.set()
        release.wait(timeout=15)
        search_finished.set()
        return ()

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("recent-id", "Recent")],
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        picker.search_buffer.text = "s"
        picker.search_buffer.text = "slow query"
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 1), 1)
            assert queries == ["slow query"]
            heartbeat = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_later(0.02, heartbeat.set_result, True)
            assert await asyncio.wait_for(heartbeat, 0.2)

            pipe.send_bytes(b"\x1b")
            # Raw Escape may wait for terminal-sequence disambiguation. The
            # behavior under test is exit before the blocked search returns.
            assert await asyncio.wait_for(pending, 3) is None
            assert not search_finished.is_set()
        finally:
            release.set()


@pytest.mark.asyncio
async def test_session_picker_discards_stale_preview_after_selection_moves() -> None:
    old_started = threading.Event()
    old_finished = threading.Event()
    release_old = threading.Event()
    new_started = threading.Event()
    active_lock = threading.Lock()
    active_loads = 0
    maximum_active_loads = 0

    def load_preview(session_id: str) -> tuple[SessionPreviewMessage, ...]:
        nonlocal active_loads, maximum_active_loads
        with active_lock:
            active_loads += 1
            maximum_active_loads = max(maximum_active_loads, active_loads)
        try:
            if session_id == "first-id":
                old_started.set()
                release_old.wait(timeout=2)
                old_finished.set()
                content = "stale preview"
            else:
                new_started.set()
                content = "fresh preview"
            return (SessionPreviewMessage(role="assistant", content=content),)
        finally:
            with active_lock:
                active_loads -= 1

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("first-id", "First"), _summary("second-id", "Second")],
            load_preview=load_preview,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_bytes(b"\x00")
        try:
            assert await asyncio.wait_for(asyncio.to_thread(old_started.wait, 1), 1)
            pipe.send_bytes(b"\x1b[B\x00")
            assert not await asyncio.to_thread(new_started.wait, 0.05)
            release_old.set()
            assert await asyncio.wait_for(asyncio.to_thread(new_started.wait, 1), 1)
            for _ in range(100):
                rendered = _plain(picker._render_preview())
                if "fresh preview" in rendered:
                    break
                await asyncio.sleep(0.01)
            assert "fresh preview" in rendered

            assert await asyncio.wait_for(
                asyncio.to_thread(old_finished.wait, 1), 1
            )
            await asyncio.sleep(0.05)
            assert maximum_active_loads == 1
            assert "fresh preview" in _plain(picker._render_preview())
            assert "stale preview" not in _plain(picker._render_preview())
            pipe.send_bytes(b"\x03")
            assert await pending is None
        finally:
            release_old.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_failed", [False, True])
async def test_session_picker_discards_stale_search_results(old_failed) -> None:
    old_started = threading.Event()
    old_finished = threading.Event()
    release_old = threading.Event()

    def search_sessions(query: str) -> tuple[SessionSummary, ...]:
        if query == "old":
            old_started.set()
            release_old.wait(timeout=2)
            old_finished.set()
            if old_failed:
                raise OSError("stale search error")
            return (_summary("stale-id", "Stale"),)
        if query == "new":
            return (_summary("fresh-id", "Fresh"),)
        return ()

    with create_pipe_input() as pipe:
        picker = SessionPicker(
            [_summary("recent-id", "Recent")],
            search_sessions=search_sessions,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run())
        await asyncio.sleep(0)
        pipe.send_text("old")
        try:
            assert await asyncio.wait_for(asyncio.to_thread(old_started.wait, 1), 1)
            picker.search_buffer.text = "new"
            release_old.set()
            assert await asyncio.wait_for(
                asyncio.to_thread(old_finished.wait, 1), 1
            )
            for _ in range(100):
                if any(item.session_id == "fresh-id" for item in picker._filtered):
                    break
                await asyncio.sleep(0.01)

            assert [item.session_id for item in picker._filtered] == ["fresh-id"]
            assert "Recent only" not in _plain(picker._render_footer())
            pipe.send_bytes(b"\x03")
            assert await pending is None
        finally:
            release_old.set()


@pytest.mark.parametrize("columns", [1, 4, 8, 12, 20, 34, 80])
@pytest.mark.parametrize("failed", [False, True])
def test_session_picker_footer_fits_terminal_width(monkeypatch, columns, failed) -> None:
    picker = SessionPicker(
        [_summary("first-id", "Frontend")],
        output=SizedDummyOutput(columns=columns),
    )
    monkeypatch.setattr("ash.ui.session_picker.get_app_or_none", lambda: picker.application)

    picker._search_failed = failed
    footer = _plain(picker._render_footer())
    assert cell_len(footer) <= columns
    if columns < 3:
        assert footer == ""
    else:
        assert "Esc" in footer
    if failed and columns >= 8:
        assert any(tag in footer for tag in ("Recent only", "Partial", "Fail"))
