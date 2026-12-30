"""Multiline composer for the Textual chat, with explicit submission."""

from __future__ import annotations

from collections.abc import Callable

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.message import Message
from textual.widgets import TextArea

from opensquad.cli.tui.slash_suggest import slash_completions


class ChatInput(TextArea):
    """Keep edits local until Enter. A paste is always one edit, never a submit."""

    class Submitted(Message):
        def __init__(self, control: ChatInput, *, explicit: bool = False) -> None:
            super().__init__()
            self._control = control
            self.value = control.value
            self.context = control.submit_context()
            self.explicit = explicit

        @property
        def control(self) -> ChatInput:
            return self._control

    def __init__(self, *, placeholder: str, id: str, submit_context: Callable[[], tuple]) -> None:
        self.submit_context = submit_context
        self._password = False
        super().__init__(id=id, placeholder=placeholder, compact=True, highlight_cursor_line=False)

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        # Replace the undo stack too. Ctrl+Z must never reveal a previous password
        # or bring back a message that was already submitted.
        self.load_text(text)
        self.move_cursor(self.document.end)

    @property
    def password(self) -> bool:
        return self._password

    @password.setter
    def password(self, enabled: bool) -> None:
        if self._password != enabled:
            self.value = ""
            self._password = enabled
            self.refresh()

    def get_line(self, line_index: int) -> Text:
        if self.password:
            return Text("•" * cell_len(self.document.get_line(line_index)), end="", no_wrap=True)
        return super().get_line(line_index)

    def action_copy(self) -> None:
        if not self.password:
            super().action_copy()

    def action_cut(self) -> None:
        if not self.password:
            super().action_cut()

    def update_suggestion(self) -> None:
        self.suggestion = ""
        if self.password or self.document.line_count != 1 or not self.cursor_at_end_of_text:
            return
        value = self.document.get_line(0)
        if value.startswith(("/", "+")):
            matches = slash_completions(value, limit=1)
            if matches and matches[0][0].startswith(value):
                self.suggestion = matches[0][0][len(value) :]

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        if not self.cursor_at_end_of_text or not self.selection.is_empty:
            self.suggestion = ""

    def at_history_boundary(self, *, previous: bool) -> bool:
        row = self.wrapped_document.location_to_offset(self.cursor_location).y
        return row == (0 if previous else self.wrapped_document.height - 1)

    def insert_at_cursor(self, text: str) -> None:
        if self.read_only or not text:
            return
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
        if self.password:
            text = text.partition("\n")[0]
        if text:
            self.replace(text, *self.selection, maintain_selection_offset=False)

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        self.insert_at_cursor(event.text)

    def action_paste(self) -> None:
        self.insert_at_cursor(self.app.clipboard)

    def on_key(self, event: events.Key) -> None:
        if event.key in ("enter", "ctrl+enter"):
            self.post_message(self.Submitted(self, explicit=event.key == "ctrl+enter"))
        elif event.key in ("ctrl+j", "shift+enter", "alt+enter"):
            self.insert_at_cursor("\n")
        else:
            return  # Leave editing, selection and undo to TextArea.
        event.stop()
        event.prevent_default()
