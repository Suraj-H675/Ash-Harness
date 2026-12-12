import pytest
import asyncio
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.cells import cell_len

from ash.ui.picker import FilterPicker, PickerInterrupted, PickerOption


class SizedDummyOutput(DummyOutput):
    def __init__(self, columns: int, rows: int = 24) -> None:
        self.columns = columns
        self.rows = rows

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)


def _plain(value) -> str:
    return "".join(fragment[1] for fragment in to_formatted_text(value))


@pytest.mark.asyncio
async def test_filter_picker_filters_navigates_and_selects() -> None:
    options = [
        PickerOption("anthropic", "Anthropic", "Cloud API"),
        PickerOption("ollama", "Ollama", "Local runtime"),
        PickerOption("vllm", "vLLM", "Local runtime"),
    ]
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Provider",
            options,
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run_async())
        pipe.send_text("local")
        pipe.send_bytes(b"\x1b[B")
        pipe.send_text("\r")

        assert await pending == "vllm"


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [4, 5, 6, 7, 24])
async def test_standalone_picker_shows_selected_choice_before_enter(rows: int) -> None:
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Choose an inference provider",
            [PickerOption(str(i), f"Provider {i}", "Local runtime") for i in range(10)],
            input=pipe,
            output=SizedDummyOutput(columns=42, rows=rows),
        )
        visible: list[list[int]] = []

        def on_render(app) -> None:
            if app.is_done:
                return
            visible.append([
                index
                for window in app.layout.visible_windows
                if window.content is picker._list_control and window.render_info
                for index in window.render_info.displayed_lines
            ])

        picker.application.after_render += on_render
        # A single input read can wrap the selection and confirm it before redraw.
        pipe.send_bytes(b"\x1b[A\r")
        assert await asyncio.wait_for(picker.run_async(), 2) == "9"
        assert 0 in visible[0]
        assert 9 in visible[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows", "columns"), [(3, 42), (10, 2), (10, 4), (10, 7), (4, 8)])
async def test_standalone_picker_cannot_accept_a_hidden_choice(rows: int, columns: int) -> None:
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Manage fallback models",
            [PickerOption("remove", "日本語"), PickerOption("keep", "中文測試")],
            input=pipe,
            output=SizedDummyOutput(columns=columns, rows=rows),
        )
        # Cancel only *after* Enter had a frame in which to accept.
        keys = iter((b"\r", b"\x03"))
        picker.application.after_render += lambda app: pipe.send_bytes(next(keys, b""))
        result = await asyncio.wait_for(picker.run_async(), 2)
        assert result == ("remove" if (rows, columns) == (4, 8) else PickerInterrupted())


def test_filter_picker_displays_a_placeholder_for_zero_width_labels() -> None:
    picker = FilterPicker("Provider", [PickerOption("one", "\u200b")], output=DummyOutput())
    assert "> (unnamed)" in _plain(picker._render_row(0, 42))


@pytest.mark.asyncio
async def test_compact_picker_drops_pending_enter_when_filter_changes() -> None:
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Choose a model",
            [PickerOption("one", "Model A"), PickerOption("two", "Model B")],
            input=pipe,
            output=SizedDummyOutput(columns=42, rows=4),
        )

        def cancel_after_edit(app) -> None:
            if not app.is_done and picker.filter_buffer.text == "Model":
                pipe.send_bytes(b"\x03")

        picker.application.after_render += cancel_after_edit
        pipe.send_text("\rModel")
        assert await asyncio.wait_for(picker.run_async(), 2) == PickerInterrupted()


@pytest.mark.asyncio
async def test_filter_picker_escape_clears_filter_before_closing() -> None:
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Provider",
            [
                PickerOption("openai", "OpenAI"),
                PickerOption("ollama", "Ollama"),
            ],
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run_async())
        pipe.send_text("olla")
        pipe.send_bytes(b"\x1b")

        assert picker.filter_buffer.text == ""
        assert pending.done() is False

        pipe.send_bytes(b"\x1b")
        assert await pending is None


@pytest.mark.asyncio
async def test_filter_picker_ctrl_c_returns_interrupted_marker() -> None:
    with create_pipe_input() as pipe:
        picker = FilterPicker(
            "Provider",
            [PickerOption("openai", "OpenAI")],
            input=pipe,
            output=DummyOutput(),
        )
        pending = asyncio.create_task(picker.run_async())
        pipe.send_bytes(b"\x03")

        assert await pending == PickerInterrupted()


def test_filter_picker_starts_on_current_value() -> None:
    picker = FilterPicker(
        "Provider",
        [
            PickerOption("openai", "OpenAI"),
            PickerOption("ollama", "Ollama"),
        ],
        current_value="ollama",
        output=DummyOutput(),
    )

    assert picker._selected_option_value() == "ollama"


def test_filter_picker_can_preselect_without_claiming_current_state() -> None:
    picker = FilterPicker(
        "Permission",
        [
            PickerOption("allow", "Allow once"),
            PickerOption("deny", "Deny"),
        ],
        initial_value="deny",
        output=DummyOutput(),
    )

    content = picker._list_control.create_content(80, 1)
    assert content.cursor_position.y == 1
    row = _plain(content.get_line(content.cursor_position.y))

    assert picker._selected_option_value() == "deny"
    assert "> Deny" in row
    assert "current" not in row


def test_filter_picker_refresh_preserves_filter_and_selected_value() -> None:
    picker = FilterPicker(
        "Model",
        [
            PickerOption("model-a", "model-a"),
            PickerOption("model-b", "model-b"),
        ],
        current_value="model-a",
        output=DummyOutput(),
    )
    picker.filter_buffer.text = "model"
    picker._selected = 1

    picker.set_options(
        [
            PickerOption("model-a", "model-a"),
            PickerOption("model-b", "model-b"),
            PickerOption("model-c", "model-c"),
        ]
    )
    picker.set_hint("3 live models")

    assert picker.filter_buffer.text == "model"
    assert picker._selected_option_value() == "model-b"
    assert "3 live models" in "".join(
        fragment[1] for fragment in picker._title_text()
    )


def test_filter_picker_uses_ash_identity_and_cell_safe_narrow_rows(monkeypatch) -> None:
    output = SizedDummyOutput(columns=28)
    picker = FilterPicker(
        "Model",
        [
            PickerOption(
                "wide",
                "模型👨‍💻-very-long-model-name",
                state="current-provider-with-long-state",
            )
        ],
        output=output,
    )
    monkeypatch.setattr("ash.ui.picker.get_app_or_none", lambda: picker.application)

    title = _plain(picker._title_text())
    row = _plain(picker._list_control.create_content(output.get_size().columns, 1).get_line(0))

    assert title.startswith("ASH  ·  Model")
    assert cell_len(row) <= 28
    assert "模型" in row or "👨‍💻" in row


@pytest.mark.parametrize("columns", [1, 2, 3, 4, 6, 8, 12, 18, 28])
def test_filter_picker_never_overflows_tiny_terminal_rows(monkeypatch, columns) -> None:
    picker = FilterPicker(
        "Model",
        [PickerOption("long", "Example model", state="current")],
        output=SizedDummyOutput(columns=columns),
    )
    monkeypatch.setattr("ash.ui.picker.get_app_or_none", lambda: picker.application)

    row = _plain(picker._list_control.create_content(columns, 1).get_line(0))
    assert cell_len(row) <= columns
    assert row.startswith(">")
    if 4 <= columns <= 12:
        assert "E" in row


@pytest.mark.parametrize("columns", [1, 4, 8, 12, 20, 28, 80])
def test_filter_picker_footer_fits_terminal_width(monkeypatch, columns) -> None:
    picker = FilterPicker(
        "Provider",
        [PickerOption("openai", "OpenAI")],
        output=SizedDummyOutput(columns=columns),
    )
    monkeypatch.setattr("ash.ui.picker.get_app_or_none", lambda: picker.application)

    footer = _plain(picker._render_footer())
    assert cell_len(footer) <= columns
    if columns < 3:
        assert footer == ""
