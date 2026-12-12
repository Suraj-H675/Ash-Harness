"""Small keyboard-first filtered picker used by interactive Ash surfaces."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.application import Application, get_app_or_none
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText, StyleAndTextTuples
from prompt_toolkit.input.base import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    BufferControl,
    ConditionalContainer,
    FormattedTextControl,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.base import Output
from rich.cells import cell_len, set_cell_size
from ash.ui.safe_text import terminal_safe_text
from ash.ui.theme import get_theme, overlay_styles, prompt_style


@dataclass(frozen=True)
class PickerOption:
    """One selectable row in a :class:`FilterPicker`."""

    value: str
    label: str
    description: str = ""
    keywords: tuple[str, ...] = ()
    state: str = ""


@dataclass(frozen=True)
class PickerInterrupted:
    """Distinguish Ctrl-C from picker actions that return no selection."""


def visible_picker_label(label: str, fallback: str) -> str:
    """Start a compact label at its first visible cell, even for zero-width text."""
    for index, char in enumerate(label):
        if not char.isspace() and cell_len(char):
            return label[index:]
    return fallback


class SelectedRowsControl(UIControl):
    """Render selectable rows lazily; terminal geometry keeps selection visible."""

    # Search and Filter need seven label cells plus the input cursor.
    _MIN_COLUMNS = 8

    def __init__(
        self,
        count: Callable[[], int],
        selected: Callable[[], int],
        render_row: Callable[[int, int], StyleAndTextTuples],
        *,
        focusable: bool = False,
    ) -> None:
        self._count = count
        self._selected = selected
        self._render_row = render_row
        self._focusable = focusable
        self._pending_confirmation: tuple[
            Application[Any], Callable[[Application[Any]], None]
        ] | None = None

    def is_focusable(self) -> bool:
        return self._focusable

    def has_room(self, app: Application[Any]) -> bool:
        """Allow a title, optional filter, one choice, and a footer."""
        size = app.output.get_size()
        # Only pickers without a separate filter focus the list directly.
        return size.rows >= (3 if self._focusable else 4) and size.columns >= self._MIN_COLUMNS

    def cancel_selection(self) -> None:
        if self._pending_confirmation is not None:
            app, callback = self._pending_confirmation
            self._pending_confirmation = None
            app.after_render -= callback

    def confirm_selection(
        self,
        app: Application[Any],
        selected_value: Callable[[], str | None],
        *,
        on_confirm: Callable[[str], None] | None = None,
    ) -> None:
        """Deliver the requested value only after its row has been drawn."""
        self.cancel_selection()
        value = selected_value() if self.has_room(app) else None
        if value is None or app.is_done:
            return

        def after_render(rendered: Application[Any]) -> None:
            self.cancel_selection()
            if rendered.is_done or value != selected_value():
                return
            for window in rendered.layout.visible_windows:
                info = window.render_info
                if window.content is not self or info is None:
                    continue
                if (
                    self.has_room(rendered)
                    and info.window_width >= self._MIN_COLUMNS
                    and self._selected() in info.displayed_lines
                ):
                    if on_confirm is None:
                        rendered.exit(result=value)
                    else:
                        on_confirm(value)
                return

        # Down and Enter can arrive in the same read, before the list scrolls.
        self._pending_confirmation = (app, after_render)
        app.after_render += after_render
        app.invalidate()

    def preferred_height(
        self, width: int, max_available_height: int, wrap_lines: bool,
        get_line_prefix: Any,
    ) -> int:
        return min(max_available_height, max(1, self._count()))

    def create_content(self, width: int, height: int) -> UIContent:
        count = max(1, self._count())
        return UIContent(
            get_line=lambda index: self._render_row(index, width),
            line_count=count,
            cursor_position=Point(x=0, y=min(max(0, self._selected()), count - 1)),
            show_cursor=False,
        )


class FilterPicker:
    """Filtered picker for standalone and persistent terminal surfaces."""

    def __init__(
        self,
        title: str,
        options: Sequence[PickerOption],
        *,
        current_value: str | None = None,
        initial_value: str | None = None,
        filter_label: str = "Filter",
        hint: str = "type to filter",
        escape_hint: str = "clear/back",
        filterable: bool = True,
        theme: str = "dark",
        no_color: bool = False,
        input: Input | None = None,
        output: Output | None = None,
    ) -> None:
        self.title = terminal_safe_text(title, single_line=True)
        self._hint = terminal_safe_text(hint, single_line=True)
        self.filter_label = terminal_safe_text(filter_label, single_line=True)
        self.escape_hint = terminal_safe_text(escape_hint, single_line=True)
        self.filterable = filterable
        self._options = tuple(options)
        self._current_value = current_value
        self._initial_value = (
            initial_value if initial_value is not None else current_value
        )
        self._filtered = list(self._options)
        self._selected = self._initial_selection(self._filtered)
        self.filter_buffer = Buffer(multiline=False)
        self.filter_buffer.on_text_changed += self._on_filter_changed

        self._title_control = FormattedTextControl(self._title_text)
        title_row = Window(
            self._title_control,
            height=1,
        )
        filter_row = VSplit(
            [
                Window(
                    FormattedTextControl(
                        FormattedText([("class:label", f"{self.filter_label} ")])
                    ),
                    width=max(4, len(self.filter_label) + 1),
                    height=1,
                ),
                Window(BufferControl(buffer=self.filter_buffer), height=1),
            ]
        )
        filter_container = ConditionalContainer(
            filter_row, filter=Condition(lambda: self.filterable)
        )
        self._list_control = SelectedRowsControl(
            lambda: len(self._filtered),
            lambda: self._selected,
            self._render_row,
            focusable=not filterable,
        )
        self._detail_control = FormattedTextControl(self._render_detail)
        self._footer_control = FormattedTextControl(self._render_footer)
        self._embedded_list_window = Window(
            self._list_control,
            height=Dimension(min=1, max=4 if filterable else 5),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        list_window = Window(
            self._list_control,
            height=Dimension(min=1),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        footer_row = Window(self._footer_control, height=1, style="class:footer")
        root = HSplit(
            [
                title_row,
                filter_container,
                Window(height=1, char="─", style="class:separator"),
                list_window,
                Window(self._detail_control, height=2, wrap_lines=True, style="class:detail"),
                footer_row,
            ],
            # Keep the same focus and scroll position when a split terminal
            # can fit the list but not its separator and description.
            window_too_small=HSplit([title_row, filter_container, list_window, footer_row]),
        )
        self.embedded_container = HSplit(
            [
                title_row,
                filter_container,
                self._embedded_list_window,
                ConditionalContainer(
                    Window(
                        self._detail_control,
                        height=1,
                        wrap_lines=False,
                        style="class:detail",
                    ),
                    filter=Condition(self._show_embedded_details),
                ),
                ConditionalContainer(
                    Window(self._footer_control, height=1, style="class:footer"),
                    filter=Condition(self._show_embedded_details),
                ),
            ]
        )
        self.application: Application[Any] = Application(
            layout=Layout(root, focused_element=self.focus_target),
            key_bindings=self._key_bindings(),
            full_screen=True,
            erase_when_done=False,
            style=prompt_style(
                overlay_styles(get_theme(theme)),
                no_color=no_color,
            ),
            input=input,
            output=output,
        )
        self._standalone_application = self.application
        self._embedded = False

    def run(self) -> str | None | PickerInterrupted:
        try:
            return self.application.run()
        finally:
            self._list_control.cancel_selection()

    async def run_async(self) -> str | None | PickerInterrupted:
        try:
            return await self.application.run_async()
        finally:
            self._list_control.cancel_selection()

    @property
    def focus_target(self) -> Buffer | UIControl:
        return self.filter_buffer if self.filterable else self._list_control

    @property
    def has_options(self) -> bool:
        return bool(self._options)

    def attach(self, application: Application[Any]) -> None:
        """Use a persistent host application while this picker is active."""

        self.application = application
        self._embedded = True

    def detach(self) -> None:
        """Restore the standalone application after an embedded selection."""

        self._list_control.cancel_selection()
        self.application = self._standalone_application
        self._embedded = False

    def move(self, offset: int) -> None:
        if not self._filtered:
            return
        self._list_control.cancel_selection()
        self._selected = (self._selected + offset) % len(self._filtered)
        self.application.invalidate()

    def accept(self) -> str | None:
        """Return the selected row, or None to keep an unmatched filter open."""
        return self._selected_option_value()

    def confirm_embedded(self, on_confirm: Callable[[str], None]) -> None:
        self._list_control.confirm_selection(
            self.application, self.accept, on_confirm=on_confirm,
        )

    def clear_filter(self) -> bool:
        if not self.filterable or not self.filter_buffer.text:
            return False
        self.filter_buffer.text = ""
        return True

    def interrupt(self) -> PickerInterrupted:
        return PickerInterrupted()

    def set_options(self, options: Sequence[PickerOption]) -> None:
        """Replace rows while preserving the active filter and selection when possible."""

        selected = self._selected_option_value()
        self._options = tuple(options)
        self._refilter(preferred_value=selected)

    def set_hint(self, hint: str) -> None:
        self._hint = terminal_safe_text(hint, single_line=True)
        self.application.invalidate()

    def _title_text(self) -> FormattedText:
        fragments: list[tuple[str, str]] = []
        if not self._embedded:
            fragments.extend([("class:title", "ASH"), ("class:muted", "  ·  ")])
        fragments.append(("class:title", self.title))
        if self._hint:
            fragments.extend([("", "  "), ("class:muted", self._hint)])
        return FormattedText(fragments)

    def _search_text(self, option: PickerOption) -> str:
        return " ".join(
            (option.value, option.label, option.description, option.state, *option.keywords)
        ).casefold()

    def _initial_selection(self, options: Sequence[PickerOption]) -> int:
        if self._initial_value is not None:
            for index, option in enumerate(options):
                if option.value == self._initial_value:
                    return index
        return 0

    def _on_filter_changed(self, _: Buffer) -> None:
        self._refilter(preferred_value=self._selected_option_value())

    def _refilter(self, *, preferred_value: str | None = None) -> None:
        self._list_control.cancel_selection()
        terms = self.filter_buffer.text.casefold().split()
        self._filtered = [
            option
            for option in self._options
            if all(term in self._search_text(option) for term in terms)
        ]
        self._selected = 0
        if preferred_value is not None:
            for index, option in enumerate(self._filtered):
                if option.value == preferred_value:
                    self._selected = index
                    break
        elif not terms:
            self._selected = self._initial_selection(self._filtered)
        self.application.invalidate()

    def _selected_option_value(self) -> str | None:
        if not self._filtered:
            return None
        return self._filtered[min(self._selected, len(self._filtered) - 1)].value

    def _render_row(self, index: int, columns: int) -> StyleAndTextTuples:
        if not self._filtered:
            return [("class:empty", " No matches")]
        option = self._filtered[index]
        selected = index == self._selected
        style = "class:selected" if selected else ""
        marker = ("> " if selected else "  ")[:columns]
        current = option.value == self._current_value
        state = terminal_safe_text(
            option.state or ("current" if current else ""), single_line=True
        )
        label = visible_picker_label(
            terminal_safe_text(option.label, single_line=True), "(unnamed)"
        )
        row_budget = max(0, columns - cell_len(marker))
        suffix = ""
        if state and row_budget >= 12:
            state_budget = min(
                cell_len(state),
                max(3, row_budget // 3),
                max(1, row_budget - 4),
            )
            suffix = "  " + _fit_cell_text(state, state_budget)
        label = _fit_cell_text(label, max(0, row_budget - cell_len(suffix)))
        fragments: StyleAndTextTuples = [
            (style, marker),
            (f"{style} class:option".strip(), label),
        ]
        if suffix:
            fragments.append(
                ("class:current" if current and not selected else style, suffix)
            )
        return fragments

    def embedded_preferred_height(self, rows: int) -> int:
        """Reserve room for context without assuming the list's rendered height."""
        overhead = 1 + int(self.filterable)
        if rows < 12:
            return overhead + 1
        return overhead + min(4 if self.filterable else 5, max(1, len(self._filtered))) + 2

    def _render_detail(self) -> FormattedText:
        if not self._filtered:
            query = terminal_safe_text(self.filter_buffer.text, single_line=True)
            return FormattedText([("class:empty", f" No matches for {query!r}")])
        option = self._filtered[self._selected]
        description = terminal_safe_text(option.description)
        state = terminal_safe_text(option.state, single_line=True)
        fragments: list[tuple[str, str]] = []
        if description:
            fragments.append(("", " " + description))
        if state:
            if fragments:
                fragments.append(("", "\n"))
            fragments.append(("class:meta", " " + state))
        return FormattedText(fragments or [("class:muted", " ")])

    def _render_footer(self) -> FormattedText:
        app = get_app_or_none()
        columns = app.output.get_size().columns if app is self.application else 80
        if columns < cell_len("Esc"):
            return FormattedText([])
        hints = (
            (
                "↑/↓ move  Enter select  Esc clear/back  Ctrl-C cancel",
                "↑/↓ move  Enter select  Esc clear  Ctrl-C cancel",
                "Enter select  Esc clear  Ctrl-C cancel",
                "Enter  Esc clear",
                "Enter  Esc",
                "Esc",
            )
            if self.escape_hint == "clear/back"
            else (
                f"↑/↓ move Enter select Esc {self.escape_hint} Ctrl-C cancel",
                f"↑/↓ Enter select Esc {self.escape_hint} Ctrl-C cancel",
                f"Enter select Esc {self.escape_hint} Ctrl-C",
                f"Enter Esc {self.escape_hint}",
                "Esc",
            )
        )
        hint = next((item for item in hints if cell_len(item) <= columns), hints[-1])
        return FormattedText([("", _fit_cell_text(hint, columns))])

    def _show_embedded_details(self) -> bool:
        app = get_app_or_none()
        return (
            self._embedded
            and app is self.application
            and app.output.get_size().rows >= 12
        )

    def _key_bindings(self) -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("up", eager=True)
        @bindings.add("c-p", eager=True)
        def previous(_: Any) -> None:
            self.move(-1)

        @bindings.add("down", eager=True)
        @bindings.add("c-n", eager=True)
        def next_(_: Any) -> None:
            self.move(1)

        @bindings.add("enter", eager=True)
        def accept(event: Any) -> None:
            self._list_control.confirm_selection(event.app, self.accept)

        @bindings.add("escape", eager=True)
        def escape(event: Any) -> None:
            if self.clear_filter():
                return
            event.app.exit(result=None)

        @bindings.add("c-c", eager=True)
        def cancel(event: Any) -> None:
            event.app.exit(result=self.interrupt())
        return bindings


def _fit_cell_text(value: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_len(value) <= width:
        return value
    if width == 1:
        return "…"
    return set_cell_size(value, width - 1).rstrip() + "…"
