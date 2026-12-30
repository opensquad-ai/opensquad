"""Tool-line rendering for the OpenSquad TUI (extracted from app.py)."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from rich.text import Text

from opensquad.cli.tui._host import TuiHost
from opensquad.cli.tui.i18n import t
from opensquad.cli.tui.selectable_rich_log import SelectableRichLog as RichLog
from opensquad.cli.tui.tool_feedback import ToolEvent


class ToolRenderMixin(TuiHost):
    """Mixin methods moved from cli/tui/app.py (see app.py for the app class)."""

    def _shift_chat_starts(self, at: int, delta: int) -> None:
        """A tool may finish out of order. Move *all* later row handles."""
        if not delta or at < 0:
            return
        rows = [
            *self._open_tools.values(),
            *self._detail_blocks,
            getattr(self, "_live_reply", None),
            getattr(self, "_committed_agent_meta", None),
        ]
        seen = set()
        for row in rows:
            if row and id(row) not in seen and row.get("start", -1) >= at:
                row["start"] += delta
                seen.add(id(row))

    def _chat_replace_open(
        self,
        open_meta: dict[str, Any] | None,
        content: Any,
        *,
        follow: bool | None = True,
    ) -> dict[str, Any] | None:
        """Replace a previously written open row (tool/think) in-place when possible."""
        log = self.query_one("#chat-log", RichLog)
        if open_meta:
            start = int(open_meta.get("start", -1))
            strips = int(open_meta.get("strips", 0))
            end = start + strips
            # Prefer rewrite when the open row is still the tail (common path)
            if strips > 0 and start >= 0 and end == len(log.lines):
                self._chat_pop_strips(strips)
                n = self._chat_write_counted(content, follow=follow, shrink=True)
                self._shift_chat_starts(start + 1, n - strips)
                return {"start": start, "strips": n, "name": open_meta.get("name", "")}
            elif strips > 0 and 0 <= start < len(log.lines) and end <= len(log.lines):
                # Content was appended after the open row — splice it out
                try:
                    from textual.geometry import Size

                    tail = list(log.lines[end:]) if end < len(log.lines) else []
                    del log.lines[start:]
                    log._line_cache.clear()
                    log.virtual_size = Size(
                        int(getattr(log, "_widest_line_width", 0) or 0),
                        len(log.lines),
                    )
                    n = self._chat_write_counted(content, follow=False, shrink=True)
                    if tail:
                        log.lines.extend(tail)
                        log.virtual_size = Size(
                            int(getattr(log, "_widest_line_width", 0) or 0),
                            len(log.lines),
                        )
                        log.refresh()
                    # Later open rows that lived in `tail` shift by (n - strips)
                    self._shift_chat_starts(end, n - strips)
                    if follow and getattr(self, "_follow_chat", True) and not self._is_selecting():
                        try:
                            log.scroll_end(animate=False)
                        except Exception:
                            pass
                    return {"start": start, "strips": n, "name": open_meta.get("name", "")}
                except Exception:
                    pass
            else:
                # Stale handle — just append
                pass
        start = len(log.lines)
        n = self._chat_write_counted(content, follow=follow, shrink=True)
        return {"start": start, "strips": n, "name": (open_meta or {}).get("name", "")}

    def _agent_footer_markup(self) -> str:
        """OpenCode-style turn footer: · agent · Build · model · 3.2s."""
        muted = self._theme_hex("text-muted", "#8b949e")
        agent = self._escape_markup(self.agent or "agent")
        mode = getattr(self, "_agent_mode", "build") or "build"
        mode_plain = t("mode_plan") if mode == "plan" else t("mode_build")
        model = self._escape_markup(getattr(self, "_model_label", None) or "—")
        # Prefer live elapsed if turn still open; else frozen last turn
        started = self._turn_started_at
        secs: float | None
        if started is not None:
            secs = time.monotonic() - float(started)
        else:
            secs = getattr(self, "_last_turn_elapsed", None)
        time_bit = ""
        if secs is not None:
            time_bit = f" · [{muted}]{self._escape_markup(self._fmt_duration(float(secs)))}[/]"
        # agent / mode / model all muted grey (no white highlight)
        return (
            f"  [dim]·[/] [{muted}]{agent}[/] · [{muted}]{self._escape_markup(mode_plain)}[/]"
            f" · [{muted}]{model}[/]{time_bit}"
        )

    def _signal_lamp(self, state: str) -> str:
        """Left traffic light for agent/tool blocks.

        progress → yellow · error → red · done → green
        """
        st = (state or "").strip().lower()
        if st in ("error", "fail", "failed", "red"):
            color = self._theme_hex("error", "#f85149")
        elif st in ("done", "ok", "success", "complete", "green"):
            color = self._theme_hex("success", "#3fb950")
        else:
            color = self._theme_hex("warning", "#e3b341")
        return f"[{color}]●[/] "

    def _shimmer_markup(self, plain: str, *, base: str | None = None) -> str:
        """Soft light sweep — small steps at high Hz so motion looks fluid.

        ``base`` selects the resting color. Thinking uses a muted OpenCode tan;
        wait/tool titles keep cool gray.
        """
        text = str(plain or "")
        if not text:
            return ""
        if base:
            # Warm, low-chroma band (OpenCode Thinking depth)
            base_c = base
            soft = "#b49a74"
            mid = "#c4b08c"
            hi = "#d2c4a6"
        else:
            base_c = self._theme_hex("text-muted", "#8b949e")
            soft = "#9aa3ad"
            mid = "#b6bec6"
            hi = "#c9d1d9"
        tick = int(getattr(self, "_shimmer_tick", 0) or 0)
        n = len(text)
        # 1 cell/tick (not 3) — same overall pace with a higher timer rate
        span = max(n + 8, 10)
        pos = tick % span - 2
        out: list[str] = []
        for i, ch in enumerate(text):
            esc = self._escape_markup(ch)
            d = i - pos
            if d == 0:
                out.append(f"[{hi}]{esc}[/]")
            elif d in (-1, 1):
                out.append(f"[{mid}]{esc}[/]")
            elif d in (-2, 2):
                out.append(f"[{soft}]{esc}[/]")
            else:
                out.append(f"[dim {base_c}]{esc}[/]")
        return "".join(out)

    def _tool_text(self, entry: dict[str, Any]) -> Text:
        """Keep the result and reason visible even with details folded."""
        event: ToolEvent = entry["event"]
        state = event.state
        muted = self._theme_hex("text-muted", "#8b949e")
        color = self._theme_hex(
            {"done": "success", "error": "error"}.get(state, "warning"),
            {"done": "#3fb950", "error": "#f85149"}.get(state, "#e3b341"),
        )
        line = Text(overflow="fold", no_wrap=False)
        line.append(f"{event.marker} {t('tool_' + state)}", style=f"bold {color}")
        duration = entry.get("duration")
        if duration is not None:
            label = f"{duration * 1000:.0f}ms" if duration < 1 else f"{duration:.1f}s"
            line.append(f" {label}", style=muted)
        line.append(f"  {event.name}", style="bold")
        if event.target:
            line.append(f"  {event.target}", style=muted)
        if event.summary:
            line.append(f" · {event.summary}", style=color if state == "error" else muted)
        if getattr(self, "_detail_expanded", False):
            for key, value in (("tool_input", event.arguments), ("tool_output", event.detail)):
                if value:
                    line.append(f"\n  {t(key)}  ", style=f"bold {muted}")
                    line.append(value.replace("\n", "\n    "))
        return line

    def _open_key(self, event: ToolEvent) -> str:
        if event.call_id:
            return f"id:{event.call_id}"
        if event.state == "progress":
            self._open_tool_seq += 1
            return f"anonymous:{self._open_tool_seq}"
        # Old agents do not tag every call. FIFO is safe only between
        # untagged calls of the same tool, never across two different IDs.
        return next(
            (
                key
                for key, item in self._open_tools.items()
                if key.startswith("anonymous:") and item["name"] == event.name
            ),
            "",
        )

    def _on_tool_event(self, event: ToolEvent) -> None:
        """All row changes, including matching parallel results, run on the UI thread."""
        if getattr(self, "_think_pending", False):
            self._flush_thinking_to_log()
        key = self._open_key(event)
        previous = self._open_tools.pop(key, None)
        if previous:
            call = previous["event"]
            event = replace(
                event, name=call.name, target=call.target or event.target, arguments=call.arguments or event.arguments
            )
        entry: dict[str, Any] = {"kind": "tool", "event": event, "name": event.name, "state": event.state}
        if previous and event.state != "progress":
            entry["duration"] = max(0.0, event.when - previous["event"].when)

        follow = bool(getattr(self, "_follow_chat", True)) and not self._is_selecting()
        meta = self._chat_replace_open(previous, self._tool_text(entry), follow=follow)
        if meta:
            entry.update(start=meta["start"], strips=meta["strips"])
        if event.state == "progress":
            self._open_tools[key] = entry
        else:
            self._detail_blocks.append(entry)
            if len(self._detail_blocks) > 200:
                del self._detail_blocks[:-150]
        if self._wait_label:
            if self._open_tools:
                self._paint_wait()
            elif previous:
                self.update_wait(t("wait_thinking"))
                self._paint_wait()

    def _tool_wait_label(self) -> str:
        """A single 1 Hz clock, independent of the number of parallel tools."""
        latest = next(reversed(self._open_tools.values()))["event"]
        seconds = int(max(0.0, time.monotonic() - latest.when))
        count = len(self._open_tools)
        prefix = t("tools_running", count=count) if count > 1 else t("tool_progress")
        return f"{prefix} · {latest.name} · {seconds}s · Ctrl+O {t('tool_details')}"

    def _finish_open_tools(self, *, stopped: bool = False) -> None:
        """No yellow rows left behind on disconnect, cancellation or timeout."""
        for entry in list(self._open_tools.values()):
            event = entry["event"]
            if event.channel:
                key = f"shell:{event.call_id}" if event.channel == "shell" and event.call_id else event.channel
                self._side_hub.mark_done(key)
            self._on_tool_event(replace(event, state="stopped" if stopped else "interrupted", when=time.monotonic()))

    def _rewrite_detail_blocks(self) -> None:
        """Ctrl+O updates completed and still-running rows in visual order."""
        blocks = [*self._detail_blocks, *self._open_tools.values()]
        for entry in sorted(blocks, key=lambda row: row.get("start", -1), reverse=True):
            if entry.get("kind") == "thinking":
                content = self._thinking_markup(entry.get("detail", ""), live=False)
            else:
                content = self._tool_text(entry)
            updated = self._chat_replace_open(entry, content, follow=False)
            if updated:
                entry.update(start=updated["start"], strips=updated["strips"])
        if getattr(self, "_follow_chat", True) and not self._is_selecting():
            self.query_one("#chat-log", RichLog).scroll_end(animate=False)
