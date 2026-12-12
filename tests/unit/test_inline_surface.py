import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from ash.ui.inline_surface import (
    ActivityDockView,
    InlinePromptSurface,
    PromptChoice,
    format_context_bar,
)
from ash.ui.picker import FilterPicker, PickerInterrupted, PickerOption
from ash.ui.theme import get_theme
from ash.ui.transcript import Transcript


class SizedDummyOutput(DummyOutput):
    columns = 80
    rows = 20

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)

    def get_rows_below_cursor_position(self) -> int:
        return self.rows


def test_context_bar_represents_usage_and_clamps_bounds() -> None:
    half = format_context_bar(50, 100)
    assert fragment_list_to_text(to_formatted_text(half)) == "────╌╌╌╌  50% "

    full = format_context_bar(120, 100)
    assert fragment_list_to_text(to_formatted_text(full)) == "──────── 100% "

    empty = format_context_bar(-5, 0)
    assert fragment_list_to_text(to_formatted_text(empty)) == "╌╌╌╌╌╌╌╌   0% "
    ascii_bar = format_context_bar(50, 100, ascii_only=True)
    assert fragment_list_to_text(to_formatted_text(ascii_bar)) == "----....  50% "


@pytest.mark.asyncio
async def test_composer_and_status_dock_to_bottom_in_fullscreen_app() -> None:
    with create_pipe_input() as pipe:
        thinking = [""]
        revision = [0]

        def thinking_provider(_width: int):
            return revision[0], thinking[0]

        surface = InlinePromptSurface(
            history=InMemoryHistory(),
            completer=None,
            status_provider=lambda: "model · effort high · ~/repo",
            context_provider=lambda: (25, 100),
            thinking_provider=thinking_provider,
            input_mode="emacs",
            keybindings={
                "newline": ["c-j"],
                "open_editor": ["c-x c-e"],
            },
            theme=get_theme("dark"),
            no_color=True,
            input=pipe,
            output=SizedDummyOutput(),
        )

        def capture_rows() -> dict[int, str]:
            screen = surface.application.renderer._last_screen
            if screen is None:
                return {}
            return {
                y: "".join(cell.char for _x, cell in sorted(cells.items())).rstrip()
                for y, cells in screen.data_buffer.items()
            }

        async def wait_for_render(predicate) -> dict[int, str]:
            ready = asyncio.get_running_loop().create_future()

            def on_render(_app) -> None:
                rows = capture_rows()
                if predicate(rows) and not ready.done():
                    ready.set_result(rows)

            surface.application.after_render += on_render
            try:
                surface.invalidate()
                return await asyncio.wait_for(ready, timeout=2)
            finally:
                surface.application.after_render -= on_render

        pending = asyncio.create_task(surface.read())
        assert surface.application.full_screen is True
        rows = await wait_for_render(
            lambda current: any("›" in text for text in current.values())
            and any("model" in text for text in current.values())
        )
        composer_row = next(y for y, text in rows.items() if "›" in text)
        status_row = next(y for y, text in rows.items() if "model" in text)
        status_text = rows[status_row]

        assert composer_row == 18
        assert status_row == 19
        assert status_text.index("model") < status_text.index("25%")

        thinking[0] = "thinking content"
        revision[0] += 1
        rows = await wait_for_render(
            lambda current: any("thinking content" in text for text in current.values())
            and any("›" in text for text in current.values())
        )
        reasoning_row = next(
            y for y, text in rows.items() if "thinking content" in text
        )
        composer_row_after = next(y for y, text in rows.items() if "›" in text)
        assert composer_row_after == composer_row
        assert reasoning_row + 1 == composer_row_after

        thinking[0] = ""
        revision[0] += 1
        rows = await wait_for_render(
            lambda current: any("›" in text for text in current.values())
            and not any("thinking content" in text for text in current.values())
        )
        assert next(y for y, text in rows.items() if "›" in text) == composer_row

        pipe.send_text("done\r")
        assert await pending == "done"
        await surface.aclose()


@pytest.mark.parametrize("spaces", [0, 9, 30, 100])
def test_approval_wrap_preserves_literal_spaces(spaces: int) -> None:
    from ash.ui.inline_surface import _literal_preview_rows

    command = f"  printf '%s' 'aaaaaaaaaaaaa{' ' * spaces}b'  "
    rows = list(_literal_preview_rows(command, 30))
    assert all(row is not None for row in rows)
    assert "".join(row for row in rows if row is not None) == command
    assert all(get_cwidth(row) <= 30 for row in rows if row is not None)


def test_approval_wrap_keeps_graphemes_intact_or_reports_omission() -> None:
    from ash.ui.inline_surface import _literal_preview_rows

    assert list(_literal_preview_rows("abe\u0301東cd", 4)) == ["abe\u0301", "東cd"]
    assert list(_literal_preview_rows("東", 1)) == [None]


def test_approval_wrap_counts_the_rendered_tab_width() -> None:
    from ash.ui.inline_surface import _literal_preview_rows

    prefix = "+" + "a" * 25
    # Prompt Toolkit displays this tab as the two cells ^I, not as a zero-width glyph.
    assert list(_literal_preview_rows(prefix + "\tTAIL", 30)) == [prefix + "\tTA", "IL"]


def test_approval_transcript_preserves_wrapped_literal_request() -> None:
    from ash.ui.transcript_view import TranscriptView

    literal = f"  printf '%s' 'aaaaaaaaaaaaa{' ' * 150}b'  "
    transcript = Transcript()
    transcript.append("approval", literal, title="run_command")
    view = TranscriptView(transcript)
    try:
        content = view.create_content(30, 10)
        assert content.line_count > 5
        assert "".join(
            fragment_list_to_text(content.get_line(i)) for i in range(content.line_count)
        ) == "run_command  " + literal
    finally:
        view.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [12, 20])
async def test_narrow_approval_discloses_clipping_and_keeps_keyboard_review(rows: int) -> None:
    output = SizedDummyOutput()
    output.rows, output.columns = rows, 30
    context = (
        "Tool: run_command\n"
        "Args:\n"
        "  command_line = 'python3 tests/test_package.py "
        "--fixture packages/a-long-test-fixture "
        + "--checkout-only " * 16
        + "'\n  timeout_seconds = 30"
    )
    transcript = Transcript()
    transcript.append("approval", context, title="run_command")
    with create_pipe_input() as pipe:
        surface = InlinePromptSurface(
            history=InMemoryHistory(), completer=None, status_provider=lambda: "model",
            context_provider=lambda: (0, 100), input_mode="emacs", keybindings={},
            theme=get_theme("dark"), no_color=True, input=pipe, output=output,
            transcript=transcript,
        )

        async def render_when(predicate) -> str:
            ready = asyncio.get_running_loop().create_future()

            def after_render(_app):
                screen = surface.application.renderer._last_screen
                if screen is None:
                    return
                rendered = "\n".join(
                    "".join(cell.char for _x, cell in sorted(cells.items())).rstrip()
                    for _y, cells in sorted(screen.data_buffer.items())
                )
                if predicate(rendered) and not ready.done():
                    ready.set_result(rendered)

            surface.application.after_render += after_render
            try:
                surface.invalidate()
                return await asyncio.wait_for(ready, timeout=2)
            finally:
                surface.application.after_render -= after_render

        task = asyncio.create_task(surface.choose(
            "run_command permission", (
                PromptChoice("allow", "Allow once"),
                PromptChoice("deny", "Deny"),
            ), default_value="deny", context=context,
        ))
        try:
            shown = await render_when(lambda view: "> Deny" in view)
            assert "PgUp: more in transcript" in shown
            assert "> Deny" in shown
            pipe.send_text("\x1b[5~")
            scrolled = await render_when(lambda view: "Ctrl+End" in view)
            assert "> Deny" in scrolled
            pipe.send_text("\x1b[1;5F")
            await render_when(
                lambda view: "Ctrl+End" not in view and "PgUp: more in transcript" in view
            )
            pipe.send_text("\r")
            assert await asyncio.wait_for(task, timeout=2) == "deny"
        finally:
            await surface.aclose()
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("filterable", [True, False])
@pytest.mark.parametrize(("rows", "columns"), [(20, 6), (2, 40)])
async def test_embedded_picker_does_not_accept_an_unseen_choice(
    filterable: bool, rows: int, columns: int,
) -> None:
    output = SizedDummyOutput()
    output.rows, output.columns = rows, columns
    picker = FilterPicker(
        "Select color",
        tuple(PickerOption(str(index), f"Choice {index}") for index in range(8)),
        filterable=filterable,
        output=output,
    )
    with create_pipe_input() as pipe:
        surface = InlinePromptSurface(
            history=InMemoryHistory(), completer=None, status_provider=lambda: "model",
            context_provider=lambda: (0, 100), input_mode="emacs", keybindings={},
            theme=get_theme("dark"), no_color=True, input=pipe, output=output,
        )
        rendered: list[str] = []
        ready = asyncio.Event()

        def observe(app):
            if surface._picker is not picker:
                return
            ready.set()
            for window in app.layout.visible_windows:
                if (
                    window.content is picker._list_control
                    and window.render_info is not None
                    and window.render_info.window_width >= 8
                    and picker._selected in window.render_info.displayed_lines
                ):
                    current = picker.accept()
                    assert current is not None
                    rendered.append(current)

        surface.application.after_render += observe
        task = asyncio.create_task(surface.pick(picker, show_composer=filterable))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            pressed = asyncio.Event()

            def after_key(_processor):
                pressed.set()

            processor = surface.application.key_processor
            processor.after_key_press += after_key
            try:
                pipe.send_text("\r")
                await asyncio.wait_for(pressed.wait(), 2)
            finally:
                processor.after_key_press -= after_key

            # Observe a real post-Enter frame before sending the interrupt.
            # Otherwise Ctrl-C could mask a later blind confirmation.
            assert surface._picker_future is not None and not surface._picker_future.done()
            ready.clear()
            surface.invalidate()
            await asyncio.wait_for(ready.wait(), 2)
            assert surface._picker_future is not None and not surface._picker_future.done()
            pipe.send_bytes(b"\x03")
            assert isinstance(await asyncio.wait_for(task, 2), PickerInterrupted)

            output.rows, output.columns = 8, 40
            ready.clear()
            task = asyncio.create_task(surface.pick(picker, show_composer=filterable))
            await asyncio.wait_for(ready.wait(), 2)
            assert rendered[-1:] == ["0"]
            # Wrap to the final choice, outside the initial visible rows,
            # and confirm in one input read.
            pipe.send_text("\x10\r")
            assert await asyncio.wait_for(task, 2) == "7"
            assert rendered[-1:] == ["7"]

            ready.clear()
            task = asyncio.create_task(surface.pick(picker, show_composer=filterable))
            await asyncio.wait_for(ready.wait(), 2)
            pipe.send_text("\r\x03")
            assert isinstance(await asyncio.wait_for(task, 2), PickerInterrupted)
            assert picker._list_control._pending_confirmation is None
        finally:
            surface.application.after_render -= observe
            await surface.aclose()


def test_transcript_resize_preserves_the_detached_reading_anchor() -> None:
    from ash.ui.transcript_view import TranscriptView

    transcript = Transcript()
    content = (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa "
        "lambda mu nu xi omicron pi rho sigma tau upsilon"
    )
    entry_id = transcript.append("user", content, title="you")
    view = TranscriptView(transcript)
    view.create_content(12, 2)
    view.scroll(-2)

    assert view.detached
    original_offset = view._anchor_offset
    view.create_content(7, 2)
    resized_top = view.top_row(2)
    resized_anchor = view._rows[resized_top]

    assert resized_anchor.entry_id == entry_id
    assert resized_anchor.offset >= original_offset
    assert resized_anchor.offset - original_offset < 7
    view.close()


def test_transcript_reader_anchor_stays_inside_shrinking_history() -> None:
    from ash.ui.transcript_view import TranscriptView

    transcript = Transcript()
    entry_id = transcript.begin("user")
    transcript.append_delta(entry_id, "\n".join(str(i) for i in range(25)))
    view = TranscriptView(transcript)
    view.create_content(10, 10)
    view.scroll(-5)
    assert view.detached

    transcript.replace_content(entry_id, "\n".join(str(i) for i in range(12)))
    view.create_content(10, 10)
    assert view.top_row(10) == 2
    assert view.detached
    view.close()


def test_transcript_wrap_preserves_graphemes_and_narrow_cell_width() -> None:
    from rich.cells import cell_len
    from ash.ui.transcript_view import TranscriptView, _wrap_line_spans

    samples = ("中文字符", "a👨‍💻b", "👩🏾‍🔧", "⚙️", "e\u0301e\u0301")
    for sample in samples:
        for width in (1, 2, 3, 4):
            wrapped = _wrap_line_spans(sample, width)
            assert all(cell_len(chunk) <= width for chunk, _offset in wrapped)
            if width >= 2:
                assert "".join(chunk for chunk, _offset in wrapped) == sample
            for kind in ("user", "assistant", "tool"):
                transcript = Transcript()
                transcript.append(kind, sample)
                view = TranscriptView(transcript)
                content = view.create_content(width, 10)
                rows = [
                    "".join(part for _style, part in content.get_line(i))
                    for i in range(content.line_count)
                ]
                assert all(cell_len(row) <= width for row in rows)
                view.close()


def test_long_transcript_line_wraps_without_reprocessing_each_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.ui.transcript_view as transcript_view_module
    from ash.ui.transcript_view import TranscriptView

    transcript = Transcript()
    text = "x" * 40_000
    entry_id = transcript.begin("assistant", title="ash")
    transcript.append_delta(entry_id, text)
    view = TranscriptView(transcript)
    original_get_cwidth = transcript_view_module.get_cwidth
    calls = 0

    def counted_get_cwidth(value: str) -> int:
        nonlocal calls
        calls += 1
        return original_get_cwidth(value)

    monkeypatch.setattr(transcript_view_module, "get_cwidth", counted_get_cwidth)
    content = view.create_content(80, 24)
    visible_end = "".join(
        text for _style, text in content.get_line(content.line_count - 1)
    )

    assert content.line_count == 502
    assert visible_end.endswith(text[-78:])
    assert calls < len(text) * 2
    view.close()




def test_finalized_assistant_markdown_preserves_rich_styles_and_width() -> None:
    from ash.ui.transcript_view import TranscriptView

    transcript = Transcript()
    tick = chr(96)
    fence = tick * 3
    content = (
        "# Heading\n\n"
        "This is **bold** and *italic* and "
        + tick
        + "code"
        + tick
        + ".\n\n"
        + fence
        + "python\nprint('hi')\n"
        + fence
    )
    transcript.append("assistant", content, title="ash")
    view = TranscriptView(transcript)

    rendered = view.create_content(40, 20)
    lines = [rendered.get_line(index) for index in range(rendered.line_count)]
    styles = [style for line in lines for style, _text in line]
    texts = ["".join(text for _style, text in line) for line in lines]

    assert texts[0] == "ASH"
    assert texts[1].startswith("· ")
    assert any("bold" in style for style in styles)
    assert any("italic" in style for style in styles)
    assert any("bg:#272822" in style for style in styles)
    assert all(get_cwidth(text) <= 40 for text in texts)
    view.close()

def test_composer_height_counts_wrapped_rows() -> None:
    output = SizedDummyOutput()
    output.columns = 20
    surface = InlinePromptSurface(
        history=InMemoryHistory(),
        completer=None,
        status_provider=lambda: "",
        context_provider=lambda: (0, 100),
        thinking_provider=lambda _width: (0, ""),
        input_mode="emacs",
        keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
        theme=get_theme("dark"),
        no_color=True,
        output=output,
    )
    surface.input_buffer.set_document(
        surface.input_buffer.document.__class__("x" * 40, 40),
        bypass_readonly=True,
    )

    assert surface._composer_height() == 3


@pytest.fixture
def repl_status_row(tmp_path, monkeypatch):
    """Render the status providers actually wired by the REPL, without a live terminal."""
    from ash.cli import _repl
    from ash.config import AshConfig

    output = SizedDummyOutput()
    state = SimpleNamespace(mode="interactive", isolated=True)
    config = AshConfig(
        workspace_root=tmp_path, model="openai/gpt-6.2-astra",
        max_context_tokens=1000, max_completion_tokens=500,
    )
    loop = SimpleNamespace(
        project_root=tmp_path, active_model_id=config.model, reasoning_effort_label="effort high",
        permission_policy=state, _last_context_tokens=250, ui=SimpleNamespace(),
    )
    captured = {}

    class Wired(Exception):
        pass

    def capture_prompt(**kwargs):
        captured.update(kwargs)
        raise Wired

    monkeypatch.setattr("ash.ui.prompt.PromptInput", capture_prompt)
    sandbox = SimpleNamespace(is_fully_isolated=lambda: state.isolated)
    with pytest.raises(Wired):
        asyncio.run(_repl(loop, config, sandbox))
    surface = InlinePromptSurface(
        history=InMemoryHistory(), completer=None, status_provider=captured["status_provider"],
        context_provider=captured["context_provider"], input_mode="emacs", keybindings={},
        theme=get_theme("dark"), no_color=True, output=output,
    )

    def render(width, mode="interactive", isolated=True):
        output.columns = width
        state.mode, state.isolated = mode, isolated
        row = fragment_list_to_text(to_formatted_text(surface._status_text()))
        assert get_cwidth(row) <= width
        return row

    yield render
    surface.transcript_view.close()


@pytest.mark.parametrize("width", [32, 40, 48])
def test_repl_status_exposes_permissions_and_limited_isolation_when_narrow(
    repl_status_row, width
):
    ordinary = repl_status_row(width)
    auto = repl_status_row(width, "auto_edit")
    limited = repl_status_row(width, isolated=False)
    both = repl_status_row(width, "auto_edit", False)
    assert len({ordinary, auto, limited, both}) == 4
    assert "auto_edit" in auto and "limited isolation" not in auto
    assert "limited isolation" in limited and "auto_edit" not in limited
    assert "auto_edit" in both and "limited isolation" in both and "50%" in both
    if width >= 40:
        assert "gpt" in both


def test_repl_status_keeps_wide_format_and_warns_even_when_tiny(repl_status_row):
    wide = repl_status_row(220, "auto_edit", False)
    assert wide.startswith(
        " gpt-6.2-astra  ·  effort high  ·  auto_edit  ·  ⚠ limited isolation  ·  "
    )
    assert wide.endswith("  50% ")
    narrow = repl_status_row(26, "auto_edit", False)
    assert "auto_edit" in narrow and "limited iso" in narrow
    for width in (1, 2, 4, 8):
        warning = repl_status_row(width, "auto_edit", False)
        assert warning != repl_status_row(width)
        assert "!" in warning
    for mode in ("plan", "dry_run", "auto_approve"):
        assert mode in repl_status_row(32, mode, False)


def test_status_and_context_stay_inline_and_fit_narrow_terminals() -> None:
    output = SizedDummyOutput()
    output.columns = 40
    surface = InlinePromptSurface(
        history=InMemoryHistory(),
        completer=None,
        status_provider=lambda: "model · effort high · ~/very/long/project",
        context_provider=lambda: (50, 100),
        thinking_provider=lambda _width: (0, ""),
        input_mode="emacs",
        keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
        theme=get_theme("dark"),
        no_color=True,
        output=output,
    )

    status = fragment_list_to_text(to_formatted_text(surface._status_text()))
    assert status.startswith(" model · effort high · ~/ve…")
    assert "  ──╌╌  50% " in status
    assert len(status) == 40

    output.columns = 20
    narrow = fragment_list_to_text(to_formatted_text(surface._status_text()))
    assert len(narrow) == 20
    assert "─╌  50% " in narrow


def test_status_row_never_exceeds_narrow_terminal_width() -> None:
    output = SizedDummyOutput()
    surface = InlinePromptSurface(
        history=InMemoryHistory(),
        completer=None,
        status_provider=lambda: "a long model and path status",
        context_provider=lambda: (100, 100),
        thinking_provider=lambda _width: (0, ""),
        input_mode="emacs",
        keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
        theme=get_theme("light"),
        no_color=True,
        output=output,
    )
    for width in range(1, 17):
        output.columns = width
        rendered = fragment_list_to_text(to_formatted_text(surface._status_text()))
        assert get_cwidth(rendered) <= width
        if width >= 4:
            assert "100%" in rendered


def test_dock_animation_is_width_stable_and_reduced_motion_is_static() -> None:
    output = SizedDummyOutput()
    view = ActivityDockView(
        revision=1,
        activity="Inspecting",
        reasoning="checking the import path",
    )
    surface = InlinePromptSurface(
        history=InMemoryHistory(),
        completer=None,
        status_provider=lambda: "",
        context_provider=lambda: (0, 100),
        dock_provider=lambda: view,
        input_mode="emacs",
        keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
        theme=get_theme("dark"),
        no_color=True,
        output=output,
    )

    frames = []
    for phase in range(3):
        surface._dot_phase = phase
        rendered = fragment_list_to_text(
            to_formatted_text(surface._format_dock(view, 60))
        )
        frames.append(rendered)
    assert len({get_cwidth(frame) for frame in frames}) == 1
    assert all("Inspecting" in frame for frame in frames)
    assert all("checking the import path" in frame for frame in frames)

    surface.reduced_motion = True
    static = fragment_list_to_text(to_formatted_text(surface._format_dock(view, 60)))
    assert static == "Inspecting  ·  checking the import path"

    reasoning_only = ActivityDockView(
        revision=2,
        activity=None,
        reasoning="provider reasoning",
    )
    narrow = fragment_list_to_text(
        to_formatted_text(surface._format_dock(reasoning_only, 8))
    )
    assert narrow.startswith("Reason")
    assert "provider" not in narrow


@pytest.mark.asyncio
async def test_dock_animates_without_events_and_collapses_when_idle() -> None:
    with create_pipe_input() as pipe:
        output = SizedDummyOutput()
        state = [ActivityDockView(revision=0, activity=None, reasoning="")]
        surface = InlinePromptSurface(
            history=InMemoryHistory(),
            completer=None,
            status_provider=lambda: "model · effort high · ~/repo",
            context_provider=lambda: (0, 100),
            dock_provider=lambda: state[0],
            input_mode="emacs",
            keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
            theme=get_theme("dark"),
            no_color=True,
            input=pipe,
            output=output,
        )
        def capture_rows() -> dict[int, str]:
            screen = surface.application.renderer._last_screen
            if screen is None:
                return {}
            return {
                y: "".join(cell.char for _x, cell in sorted(cells.items())).rstrip()
                for y, cells in screen.data_buffer.items()
            }

        async def wait_for_render(predicate) -> dict[int, str]:
            ready = asyncio.get_running_loop().create_future()

            def on_render(_app) -> None:
                rows = capture_rows()
                if predicate(rows) and not ready.done():
                    ready.set_result(rows)

            surface.application.after_render += on_render
            try:
                surface.invalidate()
                return await asyncio.wait_for(ready, timeout=2)
            finally:
                surface.application.after_render -= on_render

        pending = asyncio.create_task(surface.read())
        initial = await wait_for_render(
            lambda rows: any("›" in text for text in rows.values())
        )
        composer_row = next(y for y, text in initial.items() if "›" in text)
        assert composer_row == 18

        state[0] = ActivityDockView(
            revision=1,
            activity="Inspecting",
            reasoning="checking the import path",
        )
        first = await wait_for_render(
            lambda rows: any("Inspecting" in text for text in rows.values())
        )
        first_status_row = next(y for y, text in first.items() if "Inspecting" in text)
        active_composer_row = next(y for y, text in first.items() if "›" in text)
        assert first_status_row + 1 == active_composer_row
        assert "checking the import path" in first[first_status_row]

        await asyncio.sleep(0.5)
        second = capture_rows()
        second_status = next(text for text in second.values() if "Inspecting" in text)
        await asyncio.sleep(0.5)
        third = capture_rows()
        third_status = next(text for text in third.values() if "Inspecting" in text)
        assert len({first[first_status_row], second_status, third_status}) >= 2

        state[0] = ActivityDockView(revision=2, activity=None, reasoning="")
        idle = await wait_for_render(
            lambda rows: any("›" in text for text in rows.values())
            and not any("Inspecting" in text for text in rows.values())
        )
        assert not any("Inspecting" in text for text in idle.values())
        assert next(y for y, text in idle.items() if "›" in text) == composer_row

        pipe.send_text("done\r")
        assert await pending == "done"
        await surface.aclose()


@pytest.mark.asyncio
async def test_transcript_scroll_keeps_bottom_chrome_pinned_and_does_not_follow_reader() -> None:
    with create_pipe_input() as pipe:
        transcript = Transcript()
        for index in range(40):
            transcript.append("user", f"question {index}", title="you")
            transcript.append("assistant", f"answer {index}", title="ash")
        output = SizedDummyOutput()
        surface = InlinePromptSurface(
            history=InMemoryHistory(),
            completer=None,
            status_provider=lambda: "model · repo",
            context_provider=lambda: (10, 100),
            input_mode="emacs",
            keybindings={"newline": ["c-j"], "open_editor": ["c-x c-e"]},
            theme=get_theme("dark"),
            no_color=True,
            input=pipe,
            output=output,
            transcript=transcript,
        )
        pending = asyncio.create_task(surface.read())

        def screen_rows() -> dict[int, str]:
            screen = surface.application.renderer._last_screen
            if screen is None:
                return {}
            return {
                row: "".join(cell.char for _column, cell in sorted(cells.items()))
                for row, cells in screen.data_buffer.items()
            }

        async def wait_for_render(predicate) -> dict[int, str]:
            ready = asyncio.get_running_loop().create_future()

            def on_render(_app) -> None:
                rows = screen_rows()
                if predicate(rows) and not ready.done():
                    ready.set_result(rows)

            surface.application.after_render += on_render
            try:
                surface.invalidate()
                return await asyncio.wait_for(ready, timeout=2)
            finally:
                surface.application.after_render -= on_render

        initial = await wait_for_render(
            lambda rows: any("›" in text for text in rows.values())
            and any("model" in text for text in rows.values())
        )
        composer_row = next(row for row, text in initial.items() if "›" in text)
        status_row = next(row for row, text in initial.items() if "model" in text)
        assert composer_row == 18
        assert status_row == 19

        surface.transcript_view.scroll(-7)
        detached_rows = await wait_for_render(
            lambda rows: any("Ctrl+End" in text for text in rows.values())
        )
        assert surface.transcript_view.detached is True
        assert "Ctrl+End" in "\n".join(detached_rows.values())
        assert next(row for row, text in detached_rows.items() if "›" in text) == composer_row
        assert next(row for row, text in detached_rows.items() if "model" in text) == status_row

        anchor = surface.transcript_view._anchor_id
        live_id = transcript.begin("assistant", title="ash")
        transcript.append_delta(live_id, "new streamed content")
        assert surface.transcript_view.detached is True
        assert surface.transcript_view._anchor_id == anchor

        surface.transcript_view.scroll_to_latest()
        transcript.finalize(live_id)
        assert surface.transcript_view.follow_latest is True
        current = await wait_for_render(
            lambda rows: any("new streamed content" in text for text in rows.values())
        )
        assert "new streamed content" in "\n".join(current.values())
        pipe.send_text("done\r")
        assert await pending == "done"
        await surface.aclose()
