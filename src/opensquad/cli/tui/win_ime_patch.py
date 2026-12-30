"""
Fix Windows IME (Chinese/Japanese/Korean) commit into Textual Input.

Upstream Textual win32 EventMonitor drops KEY_EVENTs when::

    dwControlKeyState != 0  and  wVirtualKeyCode == 0

IME-committed CJK characters are typically delivered exactly that way
(VK=0), and ``dwControlKeyState`` is often non-zero because NumLock /
CapsLock bits are set. Result: Space/Enter confirms the candidate in the
IME UI, but nothing is inserted into the Textual Input.

See also: Textualize/textual win32 EventMonitor key filter.
"""

from __future__ import annotations

import codecs
import sys
from collections.abc import Iterable
from typing import Any

_PATCHED = False


def _key_text(event: Any) -> str:
    """Convert a Win32 KEY_EVENT_RECORD, including VK=0 IME commits."""
    char = event.uChar.UnicodeChar
    if not event.bKeyDown or not char or char == "\0":
        return ""
    if char == "\r" and event.dwControlKeyState & 0x0010:  # SHIFT_PRESSED
        return "\n"  # Textual's Ctrl+J binding, even in classic conhost.
    return char * max(1, event.wRepeatCount)


class _ConsoleDecoder:
    """A UTF-16 surrogate pair may straddle two ReadConsoleInputW calls."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")
        self.reset_burst()

    def reset_burst(self) -> None:
        """A quiet console separates native pastes from standalone keystrokes."""
        self._skip_lf = False
        self._raw_burst = False

    def feed(self, units: str) -> str:
        return self._decoder.decode(units.encode("utf-16-le", errors="surrogatepass"))

    def events(self, parser: Any, units: str, *, text_only: bool) -> Iterable[Any]:
        """Keep native multiline inserts out of Enter and Tab action handlers."""
        from textual import events

        text = self.feed(units)
        if not text:
            return
        if self._skip_lf and text_only:
            text = text.removeprefix("\n")
        self._skip_lf = False
        if not text:
            return
        # Some console hosts supply raw Unicode records for pasted lines
        # without bracketed-paste delimiters. Physical keys have a VK code.
        # Let the xterm parser consume every unit first: an intermediate chunk
        # of a long bracketed paste produces no events until the closing tag.
        # A single trailing CR or tab may be the entire next console read
        # when the previous read hit the 1024-record boundary. Coalesce long
        # printable chunks as well so a paste doesn't flood the UI with keys.
        self._raw_burst = text_only and "\x1b" not in text and (len(text) > 1 or self._raw_burst)
        if self._raw_burst and (len(text) >= 16 or any(c in text for c in "\r\n\t")):
            decoded = list(parser.feed(text))
            if len(decoded) == len(text) and all(
                isinstance(event, events.Key) and (event.is_printable or event.key in {"enter", "tab", "ctrl+j"})
                for event in decoded
            ):
                self._skip_lf = text.endswith("\r")
                yield events.Paste(text)
            else:
                yield from decoded
        else:
            yield from parser.feed(text)


def apply_win_ime_patch() -> bool:
    """Monkey-patch Textual's Windows EventMonitor. Safe to call multiple times."""
    global _PATCHED
    if _PATCHED or sys.platform != "win32":
        return _PATCHED
    try:
        from textual.drivers import win32
    except ImportError:
        return False

    # Keep the Textual event pump and parser. Normalize the Windows key
    # records before feeding the parser, including across console reads.
    from ctypes import byref, wintypes

    from textual import constants
    from textual._xterm_parser import XTermParser
    from textual.drivers.win32 import (
        INPUT_RECORD,
        KERNEL32,
        STD_INPUT_HANDLE,
        GetStdHandle,
        wait_for_handles,
    )

    def _fixed_run(self: Any) -> None:  # noqa: ANN401
        exit_requested = self.exit_event.is_set
        parser = XTermParser(debug=constants.DEBUG)

        try:
            read_count = wintypes.DWORD(0)
            hIn = GetStdHandle(STD_INPUT_HANDLE)

            MAX_EVENTS = 1024
            KEY_EVENT = 0x0001
            WINDOW_BUFFER_SIZE_EVENT = 0x0004

            arrtype = INPUT_RECORD * MAX_EVENTS
            input_records = arrtype()
            ReadConsoleInputW = KERNEL32.ReadConsoleInputW
            keys: list[str] = []
            decoder = _ConsoleDecoder()

            while not exit_requested():
                for event in parser.tick():
                    self.process_event(event)

                if wait_for_handles([hIn], 100) is None:
                    decoder.reset_burst()
                    continue

                ReadConsoleInputW(hIn, byref(input_records), MAX_EVENTS, byref(read_count))
                read_input_records = input_records[: read_count.value]

                del keys[:]
                text_only = True
                new_size: tuple[int, int] | None = None

                for input_record in read_input_records:
                    event_type = input_record.EventType

                    if event_type == KEY_EVENT:
                        key_event = input_record.Event.KeyEvent
                        if text := _key_text(key_event):
                            # Keep real keys separate even when Windows coalesces
                            # typing and a native paste in the same console read.
                            raw = key_event.wVirtualKeyCode in (0, 0xE7)  # Unicode / VK_PACKET
                            if keys and raw != text_only:
                                for event in decoder.events(parser, "".join(keys), text_only=text_only):
                                    self.process_event(event)
                                keys.clear()
                            text_only = raw
                            keys.append(text)
                    elif event_type == WINDOW_BUFFER_SIZE_EVENT:
                        size = input_record.Event.WindowBufferSizeEvent.dwSize
                        new_size = (size.X, size.Y)

                if keys:
                    for event in decoder.events(parser, "".join(keys), text_only=text_only):
                        self.process_event(event)
                if new_size is not None:
                    self.on_size_change(*new_size)

        except Exception as error:
            self.app.log.error("EVENT MONITOR ERROR", error)

    win32.EventMonitor.run = _fixed_run  # type: ignore[method-assign]
    _PATCHED = True
    return True
