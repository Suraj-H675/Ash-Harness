"""Fullscreen prompt surface with an independently scrollable transcript."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterator

from prompt_toolkit.application import Application, get_app_or_none, run_in_terminal
from prompt_toolkit.application.current import get_app_session
from prompt_toolkit.data_structures import Point
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import (
    AnyFormattedText,
    FormattedText,
    StyleAndTextTuples,
    to_formatted_text,
)
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.history import History
from prompt_toolkit.input.base import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    BufferControl,
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    FormattedTextControl,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.output.base import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
from prompt_toolkit.renderer import HeightIsUnknownError
from prompt_toolkit.utils import get_cwidth

from ash.ui.input_signals import PromptInterrupted
from ash.ui.picker import FilterPicker, PickerInterrupted, PickerOption
from ash.ui.safe_text import terminal_safe_text
from ash.ui.status import StatusFields
from ash.ui.theme import Theme, prompt_style, terminal_styles
from ash.ui.transcript import Transcript
from ash.ui.transcript_view import TranscriptView, wrap_literal_line_spans


ThinkingViewProvider = Callable[[int], tuple[int, AnyFormattedText]]
ContextUsageProvider = Callable[[], tuple[int, int]]
DockViewProvider = Callable[[], "ActivityDockView"]


@dataclass(frozen=True)
class ActivityDockView:
    """Bounded semantic state for the retained prompt's single-line dock."""

    revision: int
    activity: str | None
    reasoning: str


@dataclass(frozen=True)
class PromptChoice:
    value: str
    label: str
    description: str = ""


def format_context_bar(
    used: int,
    maximum: int,
    *,
    cells: int = 8,
    ascii_only: bool = False,
) -> FormattedText:
    maximum = max(1, maximum)
    ratio = min(1.0, max(0.0, used / maximum))
    filled = min(cells, max(0, round(ratio * cells)))
    percent = min(100, max(0, round(ratio * 100)))
    used_line, remaining_line = ("-", ".") if ascii_only else ("─", "╌")
    return FormattedText(
        [
            ("class:context-used", used_line * filled),
            ("class:context-empty", remaining_line * (cells - filled)),
            ("class:status", f" {percent:>3}% "),
        ]
    )


class WheelOnlyVt100Output(Vt100_Output):
    """VT output that enables only basic buttons and SGR wheel reports."""

    def enable_mouse_support(self) -> None:
        self.write_raw("\x1b[?1000h\x1b[?1006h")

    def disable_mouse_support(self) -> None:
        self.write_raw("\x1b[?1000l\x1b[?1006l")


def _wheel_output(output: Output) -> Output:
    if not isinstance(output, Vt100_Output) or isinstance(
        output, WheelOnlyVt100Output
    ):
        return output
    return WheelOnlyVt100Output(
        stdout=output.stdout,
        get_size=output.get_size,
        term=output.term,
        default_color_depth=output.get_default_color_depth(),
        enable_bell=output.enable_bell,
        enable_cpr=output.enable_cpr,
    )


def _truncate_status(value: str, width: int, *, ellipsis: str = "…") -> str:
    if get_cwidth(value) <= width:
        return value
    if width <= 0:
        return ""
    remaining = width - 1
    visible: list[str] = []
    for character in value:
        character_width = get_cwidth(character)
        if character_width > remaining:
            break
        visible.append(character)
        remaining -= character_width
    return "".join(visible) + ellipsis


def _take_cells(value: str, width: int) -> str:
    if width <= 0:
        return ""
    visible: list[str] = []
    remaining = width
    for character in value:
        character_width = get_cwidth(character)
        if character_width > remaining:
            break
        visible.append(character)
        remaining -= character_width
    return "".join(visible)


def _literal_preview_rows(value: str, width: int) -> Iterator[str | None]:
    for line in value.split("\n"):
        for text, _ in wrap_literal_line_spans(line, width):
            yield text


def _compact_safety_status(
    state: StatusFields, width: int, percent: int, *, ascii_only: bool
) -> FormattedText:
    """Fit complete safety labels first; never clip one into a misleading mode."""
    if state.limited_isolation:
        labels = (
            " ".join(filter(None, (state.mode, isolation)))
            for isolation in ("limited isolation", "limited iso", "!iso")
        )
        candidates = (*labels, "limited isolation", "!iso", "!")
    else:
        candidates = (state.mode, "!")
    label = next((item for item in candidates if get_cwidth(item) <= width), "")
    suffix = f" {percent}%"
    remaining = width - get_cwidth(label)
    if get_cwidth(suffix) <= remaining:
        remaining -= get_cwidth(suffix)
    else:
        suffix = ""
    parts = [label]
    # The model is still useful when there are a few cells to identify it.
    if state.model and (remaining >= 4 or get_cwidth(state.model) + 1 <= remaining):
        model = _truncate_status(
            state.model, remaining - 1, ellipsis="~" if ascii_only else "…"
        )
        parts.append(model)
        remaining -= 1 + get_cwidth(model)
        if get_cwidth(state.effort) + 1 <= remaining:
            parts.append(state.effort)
    return FormattedText([("class:status", " ".join(parts) + suffix)])


class InlinePromptSurface:
    """Persistent fullscreen owner for transcript navigation and composition."""

    def __init__(
        self,
        *,
        history: History,
        completer,
        status_provider: Callable[[], str | StatusFields],
        context_provider: ContextUsageProvider,
        thinking_provider: ThinkingViewProvider | None = None,
        dock_provider: DockViewProvider | None = None,
        input_mode: str,
        keybindings: dict[str, list[str]],
        theme: Theme,
        no_color: bool,
        input: Input | None = None,
        output: Output | None = None,
        transcript: Transcript | None = None,
        reduced_motion: bool = False,
        screen_reader_mode: bool = False,
    ) -> None:
        self.status_provider = status_provider
        self.context_provider = context_provider
        self.thinking_provider = thinking_provider or (lambda _width: (0, ""))
        self.dock_provider = dock_provider
        self.reduced_motion = reduced_motion or screen_reader_mode
        self._prompt = "> "
        self._read_context = ""
        self._selection_context = ""
        self._read_future: asyncio.Future[str] | None = None
        self._app_task: asyncio.Task | None = None
        self._app_ready: asyncio.Future[None] | None = None
        self._app_loop: asyncio.AbstractEventLoop | None = None
        self._closing = False
        self._closed = False
        self._app_error: BaseException | None = None
        self._input_enabled = False
        self._running = False
        self._terminal_callbacks: deque[Callable[[], None]] = deque()
        self._terminal_wakeup: asyncio.Event | None = None
        self._dock_wakeup: asyncio.Event | None = None
        self._terminal_loop: asyncio.AbstractEventLoop | None = None
        self._picker_hides_composer = False
        self._picker: FilterPicker | None = None
        self._picker_future: asyncio.Future[str | None | PickerInterrupted] | None = None
        self._thinking_cache_key: tuple[int, int, int] | None = None
        self._thinking_cache: AnyFormattedText = FormattedText([])
        self._dock_view_cache: ActivityDockView | None = None
        self._legacy_dock_visible = False
        self._dot_phase = 0
        self._configured_keybindings = keybindings
        self.transcript_view = TranscriptView(transcript or Transcript())

        self.input_buffer = Buffer(
            history=history,
            auto_suggest=AutoSuggestFromHistory(),
            completer=completer,
            complete_while_typing=True,
            multiline=True,
            read_only=Condition(lambda: not self._input_enabled),
        )
        self.thinking_control = FormattedTextControl(
            self._thinking_text,
            show_cursor=False,
        )
        thinking_window = ConditionalContainer(
            Window(
                self.thinking_control,
                height=1,
                wrap_lines=False,
                always_hide_cursor=True,
                dont_extend_height=True,
            ),
            filter=Condition(self._dock_visible),
        )

        self.composer_input_window = Window(
            BufferControl(buffer=self.input_buffer),
            height=self._composer_height,
            wrap_lines=True,
            style="class:composer",
        )
        composer = VSplit(
            [
                Window(
                    FormattedTextControl(self._composer_label),
                    width=self._composer_label_width,
                    height=self._composer_height,
                    dont_extend_width=True,
                    style="class:composer",
                ),
                self.composer_input_window,
            ]
        )
        picker_active = Condition(lambda: self._picker is not None)
        picker_container = ConditionalContainer(
            DynamicContainer(
                lambda: (
                    self._picker.embedded_container
                    if self._picker is not None
                    else Window(height=0)
                )
            ),
            filter=picker_active,
        )
        context_window = ConditionalContainer(
            Window(
                FormattedTextControl(self._decision_context_text),
                height=self._decision_context_height,
                wrap_lines=False,
                style="class:decision-context",
                dont_extend_height=True,
            ),
            filter=Condition(self._has_decision_context),
        )
        transcript_window = Window(
            content=self.transcript_view,
            height=Dimension(weight=1, min=1),
            wrap_lines=False,
            get_vertical_scroll=lambda _window: self.transcript_view.top_row(
                self.transcript_view._height
            ),
            always_hide_cursor=True,
            style="class:transcript",
        )
        latest_hint = ConditionalContainer(
            Window(
                FormattedTextControl(self._latest_hint),
                height=1,
                dont_extend_height=True,
                style="class:muted",
            ),
            filter=Condition(lambda: self.transcript_view.detached),
        )
        self.status_window = Window(
            FormattedTextControl(self._status_text),
            height=1,
            dont_extend_height=True,
            style="class:status",
        )

        body = HSplit(
            [
                transcript_window,
                latest_hint,
                thinking_window,
                context_window,
                picker_container,
                ConditionalContainer(
                    composer,
                    filter=Condition(lambda: not self._picker_hides_composer),
                ),
                self.status_window,
            ]
        )
        root = FloatContainer(
            content=body,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    content=CompletionsMenu(max_height=6, scroll_offset=1),
                )
            ],
        )
        resolved_output = _wheel_output(output or get_app_session().output)
        self.application: Application[str | None] = Application(
            layout=Layout(root, focused_element=self.input_buffer),
            key_bindings=self._key_bindings(),
            full_screen=True,
            erase_when_done=False,
            editing_mode=EditingMode.VI if input_mode == "vi" else EditingMode.EMACS,
            style=prompt_style(terminal_styles(theme), no_color=no_color),
            mouse_support=True,
            input=input,
            output=resolved_output,
            min_redraw_interval=0.03,
            terminal_size_polling_interval=0.5,
        )
        self.transcript_view.set_invalidator(self.invalidate)

    def write_terminal(self, callback: Callable[[], None]) -> None:
        if not self.application.is_running:
            callback()
            return
        self._terminal_callbacks.append(callback)
        loop = self._terminal_loop
        wakeup = self._terminal_wakeup
        if loop is not None and wakeup is not None:
            loop.call_soon_threadsafe(wakeup.set)

    def _start_terminal_pump(self) -> None:
        self._terminal_loop = asyncio.get_running_loop()
        self._terminal_wakeup = asyncio.Event()
        self._dock_wakeup = asyncio.Event()
        self.application.create_background_task(self._pump_terminal())
        if not self.reduced_motion:
            self.application.create_background_task(self._animate_dock())
        ready = self._app_ready
        if ready is not None and not ready.done():
            ready.set_result(None)

    async def _pump_terminal(self) -> None:
        wakeup = self._terminal_wakeup
        if wakeup is None:
            return
        while self.application.is_running:
            await wakeup.wait()
            wakeup.clear()
            if self._terminal_callbacks:
                await run_in_terminal(self._drain_terminal)

    def _drain_terminal(self) -> None:
        while self._terminal_callbacks:
            self._terminal_callbacks.popleft()()

    async def start(self) -> None:
        if self._closed:
            raise EOFError()
        if self._app_task is not None and not self._app_task.done():
            return
        loop = asyncio.get_running_loop()
        self._app_loop = loop
        self._app_ready = loop.create_future()
        self._app_error = None
        self._closing = False
        self._app_task = loop.create_task(
            self.application.run_async(
                pre_run=self._start_terminal_pump,
                handle_sigint=False,
            )
        )
        self._app_task.add_done_callback(self._application_finished)
        await self._app_ready

    def _application_finished(self, task: asyncio.Task) -> None:
        try:
            task.result()
        except BaseException as exc:
            error = exc
        else:
            error = EOFError()
        if self._closing:
            ready = self._app_ready
            if ready is not None and not ready.done():
                ready.set_exception(EOFError())
            self._resolve_pending_input_on_close()
            return
        self._app_error = error
        ready = self._app_ready
        if ready is not None and not ready.done():
            ready.set_exception(error)
        for future in (self._read_future, self._picker_future):
            if future is not None and not future.done():
                future.set_exception(error)

    async def read(self, prompt: str = "> ", *, context: str = "") -> str:
        if self._running:
            raise RuntimeError("inline prompt surface already owns terminal input")
        await self.start()
        self._running = True
        self._input_enabled = True
        self._prompt = terminal_safe_text(prompt, single_line=True)
        self._read_context = terminal_safe_text(context)[:6000]
        self.input_buffer.cancel_completion()
        self.input_buffer.set_document(Document("", 0), bypass_readonly=True)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        self._read_future = future
        self._thinking_cache_key = None
        self.application.invalidate()
        try:
            return await future
        finally:
            if self._read_future is future:
                self._read_future = None
            self._read_context = ""
            self._input_enabled = False
            self._running = False
            self._drain_terminal()

    async def choose(
        self,
        title: str,
        options: tuple[PromptChoice, ...],
        *,
        default_value: str | None = None,
        context: str = "",
        dismiss_label: str = "cancel",
    ) -> str | None:
        if not options:
            return None
        if default_value is not None and all(
            option.value != default_value for option in options
        ):
            raise ValueError("default choice is not present in options")
        picker = FilterPicker(
            title,
            tuple(
                PickerOption(
                    value=option.value,
                    label=option.label,
                    description=option.description,
                )
                for option in options
            ),
            initial_value=default_value,
            hint="",
            escape_hint=dismiss_label,
            filterable=False,
        )
        selected = await self.pick(
            picker,
            show_composer=False,
            context=context,
        )
        if isinstance(selected, PickerInterrupted):
            raise PromptInterrupted()
        return selected

    async def pick(
        self,
        picker: FilterPicker,
        *,
        show_composer: bool = True,
        context: str = "",
    ) -> str | None | PickerInterrupted:
        if self._running:
            raise RuntimeError("inline prompt surface already owns terminal input")
        if not picker.has_options:
            return None
        await self.start()
        self._running = True
        self._input_enabled = False
        self._picker_hides_composer = not show_composer
        self._selection_context = terminal_safe_text(context)[:6000]
        self._picker = picker
        picker.attach(self.application)
        self.input_buffer.cancel_completion()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str | None | PickerInterrupted] = loop.create_future()
        self._picker_future = future
        self.application.layout.focus(picker.focus_target)
        self.application.invalidate()
        try:
            return await future
        finally:
            if self._picker_future is future:
                self._picker_future = None
            picker.detach()
            self._picker = None
            self._picker_hides_composer = False
            self._selection_context = ""
            self._running = False
            self.application.layout.focus(self.input_buffer)
            self.application.invalidate()
            self._drain_terminal()

    async def suspend_for_overlay(self, callback):
        """Release terminal ownership while a nested screen or editor runs."""

        await self._stop_application()
        result = callback()
        if hasattr(result, "__await__"):
            return await result
        return result

    async def _stop_application(self) -> None:
        task = self._app_task
        if task is None or task.done():
            self._app_task = None
            return
        self._closing = True
        if self.application.is_running:
            self.application.exit(result=None)
        else:
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, EOFError):
            pass
        self._app_task = None

    async def aclose(self) -> None:
        self._closed = True
        self._resolve_pending_input_on_close()
        await self._stop_application()
        self.transcript_view.close()

    def _resolve_pending_input_on_close(self) -> None:
        picker_future = self._picker_future
        if picker_future is not None and not picker_future.done():
            picker_future.set_result(None)
        read_future = self._read_future
        if read_future is not None and not read_future.done():
            read_future.set_exception(EOFError())

    def close(self) -> None:
        """Request shutdown for synchronous compatibility callers."""

        self._closed = True
        task = self._app_task
        if task is not None and not task.done():
            self._closing = True
            self._resolve_pending_input_on_close()
            if self.application.is_running:
                self.application.exit(result=None)
            else:
                task.cancel()

    def invalidate(self) -> None:
        self._thinking_cache_key = None
        self._dock_view_cache = None
        if self.application.is_running:
            self.application.invalidate()
        loop = self._terminal_loop
        wakeup = self._dock_wakeup
        if loop is not None and wakeup is not None:
            loop.call_soon_threadsafe(wakeup.set)

    def clear_visible_screen(self) -> None:
        """Redraw the app-owned view without touching terminal scrollback."""

        self.invalidate()

    def _output_width(self) -> int:
        app = get_app_or_none()
        if app is self.application:
            return max(1, app.output.get_size().columns)
        if hasattr(self, "application"):
            return max(1, self.application.output.get_size().columns)
        return 80

    def _composer_height(self) -> int:
        available = max(1, self._output_width() - self._composer_label_width())
        rows = 0
        for line in self.input_buffer.document.lines:
            width = get_cwidth(line)
            rows += max(1, (width + available - 1) // available)
        return min(8, max(1, rows))

    def _composer_label_width(self) -> int:
        return max(
            3,
            min(16, get_cwidth(self._composer_label_text()) + 1),
        )

    def _composer_label_text(self) -> str:
        if not self._input_enabled:
            return "… "
        prompt = self._prompt.rstrip()
        if prompt in {">", "native>"}:
            label = "› "
        elif prompt.casefold().startswith("steer"):
            label = "STEER › "
        elif prompt.casefold().startswith("plan"):
            label = "PLAN › "
        elif prompt.casefold().startswith("denial"):
            label = "DENY › "
        else:
            words = prompt.split()
            purpose = " ".join(words[:2]).strip("[]?()")
            label = (purpose[:10].upper() + " › ") if purpose else "› "
        return label

    def _composer_label(self) -> FormattedText:
        width = min(self._composer_label_width(), self._output_width())
        label = _take_cells(self._composer_label_text(), width)
        return FormattedText([("class:composer-label", f" {label}")])

    def _has_decision_context(self) -> bool:
        return bool(self._selection_context or self._read_context)

    def _decision_context_rows(self) -> list[str]:
        value = self._selection_context or self._read_context
        if not value:
            return []
        size = self.application.output.get_size()
        rows, width = max(1, size.rows), max(1, size.columns)
        dock = int(self._dock_visible())
        picker = (
            self._picker.embedded_preferred_height(rows)
            if self._picker is not None else 0
        )
        composer = 0 if self._picker_hides_composer else min(8, self._composer_height())
        # Keep a transcript row, its optional scroll hint, the controls, and the status.
        reserve = 2 + int(self.transcript_view.detached)
        limit = min(5, max(0, rows - dock - picker - composer - reserve))
        if not limit:
            return []

        wrapped: list[str] = []
        for row in _literal_preview_rows(value, width):
            if row is None or len(wrapped) == limit:
                # Make clipping visible even if a single logical line wraps several times.
                labels = ("PgUp: more in transcript", "PgUp: more", "PgUp", "…")
                hint = next(label for label in labels if get_cwidth(label) <= width)
                return [*wrapped[: limit - 1], hint]
            wrapped.append(row)
        return wrapped

    def _decision_context_text(self) -> FormattedText:
        return FormattedText(
            [("class:decision-context", "\n".join(self._decision_context_rows()))]
        )

    def _decision_context_height(self) -> int:
        return len(self._decision_context_rows())

    def _latest_hint(self) -> FormattedText:
        return FormattedText([("class:muted", " ↓ latest · Ctrl+End")])

    def _thinking_text(self) -> AnyFormattedText:
        width = self._output_width()
        view = self._dock_view()
        if self.dock_provider is None:
            revision, rendered = self.thinking_provider(width)
            self._legacy_dock_visible = bool(
                fragment_list_to_text(to_formatted_text(rendered)).strip()
            )
            key = (revision, width, -1)
        else:
            rendered = self._format_dock(view, width)
            key = (view.revision, width, self._dot_phase if view.activity else -1)
        if key != self._thinking_cache_key:
            self._thinking_cache_key = key
            self._thinking_cache = rendered
        return self._thinking_cache

    def _dock_view(self) -> ActivityDockView:
        if self._dock_view_cache is not None:
            return self._dock_view_cache
        if self.dock_provider is not None:
            view = self.dock_provider()
        else:
            width = self._output_width()
            revision, rendered = self.thinking_provider(width)
            reasoning = fragment_list_to_text(to_formatted_text(rendered))
            view = ActivityDockView(
                revision=revision,
                activity=None,
                reasoning=reasoning,
            )
            self._legacy_dock_visible = bool(reasoning.strip())
        self._dock_view_cache = view
        return view

    def _dock_visible(self) -> bool:
        view = self._dock_view()
        return bool(view.activity or view.reasoning or self._legacy_dock_visible)

    def _format_dock(self, view: ActivityDockView, width: int) -> FormattedText:
        if width <= 0 or not (view.activity or view.reasoning):
            return FormattedText([])

        fragments: StyleAndTextTuples = []
        remaining = width
        if view.activity:
            dots = (".  ", ".. ", "...")[self._dot_phase % 3]
            dots_width = get_cwidth(dots) if not self.reduced_motion else 0
            if get_cwidth(view.activity) + dots_width <= remaining and dots_width:
                fragments.append(("class:activity", view.activity))
                fragments.append(("class:activity-dots", dots))
                remaining -= get_cwidth(view.activity) + dots_width
            else:
                activity = _take_cells(view.activity, remaining)
                fragments.append(("class:activity", activity))
                remaining -= get_cwidth(activity)
        elif view.reasoning:
            prefix = "Reasoning: "
            if get_cwidth(prefix) <= remaining:
                fragments.append(("class:reasoning-prefix", prefix))
                remaining -= get_cwidth(prefix)
            elif remaining > 0:
                label = (
                    "R"
                    if remaining == 1
                    else _take_cells("Reasoning", remaining - 1) + "…"
                )
                fragments.append(("class:reasoning-prefix", label))
                remaining = 0

        if view.reasoning and remaining > 0:
            separator = "  ·  " if view.activity else ""
            separator_width = get_cwidth(separator)
            if separator_width < remaining:
                fragments.append(("class:muted", separator))
                remaining -= separator_width
                reasoning = _take_cells(view.reasoning, remaining)
                if reasoning:
                    fragments.append(("class:reasoning", reasoning))
        return FormattedText(fragments)

    async def _animate_dock(self) -> None:
        """Advance only the dock row while semantic work remains active."""

        wakeup = self._dock_wakeup
        if wakeup is None:
            return
        loop = asyncio.get_running_loop()
        interval = 0.45
        next_tick = loop.time() + interval
        active_label: str | None = None
        while self.application.is_running:
            wakeup.clear()
            view = self._dock_view()
            if not view.activity:
                active_label = None
                self._dot_phase = 0
                await wakeup.wait()
                next_tick = loop.time() + interval
                continue

            if view.activity != active_label:
                active_label = view.activity
                self._dot_phase = 0
                next_tick = loop.time() + interval
            delay = max(0.0, next_tick - loop.time())
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=delay)
            except asyncio.TimeoutError:
                self._dot_phase = (self._dot_phase + 1) % 3
                self.application.invalidate()
                next_tick += interval
                if next_tick <= loop.time():
                    next_tick = loop.time() + interval

    def _status_text(self) -> FormattedText:
        state = self.status_provider()
        value = terminal_safe_text(
            state.full_text() if isinstance(state, StatusFields) else state,
            single_line=True,
        )
        used, maximum = self.context_provider()
        width = self._output_width()
        ascii_only = not self._output_supports_unicode()
        cells = 8 if width >= 48 else 4 if width >= 32 else 2 if width >= 18 else 0
        percent = min(100, max(0, round(100 * max(0, used) / max(1, maximum))))
        context = format_context_bar(
            used,
            maximum,
            cells=cells,
            ascii_only=ascii_only,
        )
        context_width = get_cwidth(fragment_list_to_text(context))
        prefix_width = 1 if width >= 12 else 0
        separator_width = 2 if value and width >= 20 else 1 if value else 0
        if context_width + prefix_width + separator_width > width:
            context = FormattedText(
                [("class:status", f"{percent}%" if width >= 4 else str(percent)[:width])]
            )
            context_width = get_cwidth(fragment_list_to_text(context))
            prefix_width = 0
            separator_width = 0
        available = max(0, width - context_width - prefix_width - separator_width)
        if (
            isinstance(state, StatusFields)
            and (state.mode or state.limited_isolation)
            and get_cwidth(state.through_safety()) >= available
        ):
            return _compact_safety_status(state, width, percent, ascii_only=ascii_only)
        value = _truncate_status(value, available)
        fragments: StyleAndTextTuples = []
        if prefix_width:
            fragments.append(("class:status", " "))
        if value:
            fragments.append(("class:status", value))
            if separator_width:
                fragments.append(("class:status", "  " if separator_width == 2 else " "))
        fragments.extend(context)
        return FormattedText(fragments)

    def _output_supports_unicode(self) -> bool:
        stdout = getattr(self.application.output, "stdout", None)
        encoding = getattr(stdout, "encoding", None)
        if not encoding:
            return True
        try:
            "─╌…".encode(encoding)
        except (LookupError, UnicodeEncodeError):
            return False
        return True

    def _key_bindings(self) -> KeyBindings:
        bindings = KeyBindings()
        wheel_step = 2

        @bindings.add(Keys.Vt100MouseEvent, eager=True)
        def sgr_mouse(event):
            data = event.data
            if not data.startswith("\x1b[<") or data[-1:] not in {"M", "m"}:
                return NotImplemented
            try:
                button_text, x_text, y_text = data[3:-1].split(";")
                button = int(button_text)
                x = int(x_text) - 1
                y = int(y_text) - 1
            except (TypeError, ValueError):
                return NotImplemented

            if (button & 64) != 0:
                direction = button & 3
                if direction == 1:
                    self.transcript_view.scroll(wheel_step)
                elif direction == 0:
                    self.transcript_view.scroll(-wheel_step)
                return None

            button_kind = {
                0: MouseButton.LEFT,
                1: MouseButton.MIDDLE,
                2: MouseButton.RIGHT,
            }.get(button & 3)
            if button_kind is None:
                return NotImplemented
            modifiers: set[MouseModifier] = set()
            if button & 4:
                modifiers.add(MouseModifier.SHIFT)
            if button & 8:
                modifiers.add(MouseModifier.ALT)
            if button & 16:
                modifiers.add(MouseModifier.CONTROL)
            mouse_type = (
                MouseEventType.MOUSE_DOWN
                if data.endswith("M")
                else MouseEventType.MOUSE_UP
            )

            renderer = event.app.renderer
            if not renderer.height_is_known:
                return NotImplemented
            try:
                y -= renderer.rows_above_layout
            except HeightIsUnknownError:
                return NotImplemented
            if y < 0 or x < 0:
                return NotImplemented
            handlers = renderer.mouse_handlers.mouse_handlers
            if y >= len(handlers) or x >= len(handlers[y]):
                return NotImplemented
            return handlers[y][x](
                MouseEvent(
                    position=Point(x=x, y=y),
                    event_type=mouse_type,
                    button=button_kind,
                    modifiers=frozenset(modifiers),
                )
            )

        @bindings.add(Keys.ScrollUp, eager=True)
        def scroll_up(event) -> None:
            del event
            self.transcript_view.scroll(-wheel_step)

        @bindings.add(Keys.ScrollDown, eager=True)
        def scroll_down(event) -> None:
            del event
            self.transcript_view.scroll(wheel_step)

        @bindings.add(Keys.PageUp, eager=True)
        def page_up(event) -> None:
            del event
            self.transcript_view.scroll(-max(1, self.transcript_view._height - 2))

        @bindings.add(Keys.PageDown, eager=True)
        def page_down(event) -> None:
            del event
            self.transcript_view.scroll(max(1, self.transcript_view._height - 2))

        @bindings.add("c-end", eager=True)
        def latest(event) -> None:
            del event
            self.transcript_view.scroll_to_latest()

        @bindings.add("enter")
        def submit(event) -> None:
            read_future = self._read_future
            if not self._input_enabled or read_future is None:
                return
            self.input_buffer.cancel_completion()
            self.input_buffer.append_to_history()
            if not read_future.done():
                read_future.set_result(self.input_buffer.text)
            self.input_buffer.set_document(Document("", 0), bypass_readonly=True)
            self._input_enabled = False
            self.application.invalidate()

        @bindings.add("tab")
        def complete(event) -> None:
            if not self._input_enabled:
                return
            state = self.input_buffer.complete_state
            if state is not None and state.completions:
                completion = state.current_completion or state.completions[0]
                self.input_buffer.apply_completion(completion)
                return
            self.input_buffer.start_completion(select_first=True)

        def newline(event) -> None:
            if self._input_enabled:
                event.current_buffer.insert_text("\n")

        def open_editor(event) -> None:
            if self._input_enabled:
                event.current_buffer.open_in_editor()

        handlers = {
            "newline": newline,
            "open_editor": open_editor,
        }
        for action, sequences in self._configured_keybindings.items():
            handler = handlers[action]
            for sequence in sequences:
                bindings.add(*sequence.split())(handler)

        @bindings.add("c-c")
        def interrupt(event) -> None:
            if self._picker is not None:
                picker_future = self._picker_future
                if picker_future is not None and not picker_future.done():
                    picker_future.set_result(self._picker.interrupt())
                    self.application.invalidate()
                return
            read_future = self._read_future
            if read_future is not None and not read_future.done():
                read_future.set_exception(PromptInterrupted())
                self.input_buffer.set_document(Document("", 0), bypass_readonly=True)
                self._input_enabled = False
                self.application.invalidate()

        @bindings.add("c-d")
        def eof(event) -> None:
            if self._picker is not None:
                if self._picker_hides_composer:
                    future = self._picker_future
                    if future is not None and not future.done():
                        future.set_result(None)
                return
            if self._input_enabled and not self.input_buffer.text:
                read_future = self._read_future
                if read_future is not None and not read_future.done():
                    read_future.set_exception(EOFError())
                    self._input_enabled = False
                    self.application.invalidate()
            else:
                if self._input_enabled:
                    event.current_buffer.delete()

        picker_active = Condition(lambda: self._picker is not None)

        @bindings.add("up", filter=picker_active, eager=True)
        @bindings.add("c-p", filter=picker_active, eager=True)
        def picker_up(event) -> None:
            del event
            if self._picker is not None:
                self._picker.move(-1)

        @bindings.add("down", filter=picker_active, eager=True)
        @bindings.add("c-n", filter=picker_active, eager=True)
        def picker_down(event) -> None:
            del event
            if self._picker is not None:
                self._picker.move(1)

        @bindings.add("enter", filter=picker_active, eager=True)
        def picker_accept(event) -> None:
            del event
            picker = self._picker
            future = self._picker_future
            if picker is None or future is None or future.done():
                return

            def on_confirm(selected: str) -> None:
                if self._picker is picker and self._picker_future is future and not future.done():
                    future.set_result(selected)

            picker.confirm_embedded(on_confirm)

        @bindings.add("escape", filter=picker_active, eager=True)
        def picker_escape(event) -> None:
            del event
            future = self._picker_future
            if self._picker is None or future is None or future.done():
                return
            if not self._picker.clear_filter():
                future.set_result(None)
            self.application.invalidate()

        return bindings
