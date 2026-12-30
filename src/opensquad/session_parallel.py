"""Parallel multi-session support: turn-local state, concurrency caps, tool write mutex."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
from dataclasses import dataclass, field
from typing import Any

# Ingress classification / primary routing lives in ingress_policy (re-exported
# here so existing ``from opensquad.session_parallel import …`` keeps working).
from opensquad.ingress_policy import (  # noqa: F401
    EXTERNAL_CHANNELS,
    is_external_channel,
    is_external_ingress,
    resolve_primary_session_id,
)

logger = logging.getLogger(__name__)

# Default max concurrent LLM/tool turns per agent process (plan: MAX_PARALLEL_TURNS=4).
MAX_PARALLEL_TURNS = max(1, int(os.environ.get("OPENSQUAD_MAX_PARALLEL_TURNS", "4")))

# Agent-level mutex for filesystem / cwd mutating tools (shared workspace).
_tool_write_lock: asyncio.Lock | None = None


def get_tool_write_lock() -> asyncio.Lock:
    global _tool_write_lock
    if _tool_write_lock is None:
        _tool_write_lock = asyncio.Lock()
    return _tool_write_lock


@dataclass
class TurnLocal:
    """Per-asyncio-Task turn state so concurrent sessions do not clobber each other."""

    sid: str = ""
    chat_api: Any = None
    agent_mode: str = ""
    images: list = field(default_factory=list)
    attachments: list = field(default_factory=list)
    channel: str = ""
    source_chat_id: str = ""
    group_id: str = ""
    user_id: str = ""
    input_source: str = "unknown"
    last_user_input: str = ""
    tool_result_images: list = field(default_factory=list)
    tool_result_image_paths: list = field(default_factory=list)
    turn: int = 0
    round: int = 0
    turn_started_ms: float = 0.0
    workflow_started_ms: float = 0.0
    in_task: bool = False
    awaiting_user_reply: bool = False
    last_user_msg_from_to_user: bool = False
    auto_continue_retries: int = 0
    streamed_user_tag: Any = None
    streamed_user_text: list = field(default_factory=list)
    dynamic_context_prefix: str = ""
    current_tools: Any = None
    current_tool_choice: str = "auto"
    tool_result_generated: bool = False
    parallel_scheduled_mode: bool = False
    sched_any_tool: bool = False
    sched_continue_count: int = 0
    # Per-turn counters that used to live as bare ``self._x`` attributes on
    # AgentRunner. Those are shared by every concurrent session in the process,
    # so two panes clobbered each other's streak (lost update at an ``await``):
    # pane A reset the counter, pane B read a stale value mid-turn. Turn-local
    # storage is the only correct scope — they are reset per user turn.
    auth_fallback_used: bool = False
    format_error_streak: int = 0
    repetition_rewind_count: int = 0
    # Identity of the follow-up offer already sent this turn — (signature,
    # round_id) so a stale entry from an earlier turn cannot suppress a new offer.
    # See ``tools/followup_tools.suggest_followups``.
    followup_offer: tuple[str, int] | None = None


_cv_turn: contextvars.ContextVar[TurnLocal | None] = contextvars.ContextVar("opensquad_turn_local", default=None)


def get_turn_local() -> TurnLocal | None:
    return _cv_turn.get()


def set_turn_local(tl: TurnLocal | None) -> contextvars.Token:
    return _cv_turn.set(tl)


def reset_turn_local(token: contextvars.Token) -> None:
    _cv_turn.reset(token)


class ParallelTurnScheduler:
    """Tracks in-flight session turns and enforces MAX_PARALLEL_TURNS."""

    def __init__(self, max_parallel: int = MAX_PARALLEL_TURNS):
        self.max_parallel = max_parallel
        self._tasks: dict[str, asyncio.Task] = {}
        if max_parallel < 1:
            raise ValueError("max_parallel must be positive")
        self._sem = asyncio.BoundedSemaphore(max_parallel)
        self._reserved: set[str] = set()
        self._started = self._completed = self._failed = self._cancelled = 0
        self._peak_busy = self._timeouts = self._conflicts = 0
        self._wait_seconds = self._run_seconds = 0.0
        self._busy_sessions: set[str] = set()
        # Per-session "turn finished" signals. The dispatcher used to busy-poll
        # (pop → busy → re-push → sleep 50ms), spamming 2 WS frames per cycle
        # for the whole duration of a long turn and pinning the event loop.
        # waiters now sleep on this event instead.
        self._idle_events: dict[str, asyncio.Event] = {}
        # Called whenever a turn stops running (natural end, reap or finish).
        # The dispatcher uses it to wake its own idle wait immediately, instead
        # of discovering the freed slot on its next tick.
        self._on_free: Any = None

    def set_on_free(self, callback: Any) -> None:
        """Register a zero-arg callback fired whenever a turn leaves the busy set."""
        self._on_free = callback

    def _notify_free(self) -> None:
        cb = self._on_free
        if cb is None:
            return
        try:
            cb()
        except Exception:
            logger.debug("[ParallelTurnScheduler] on_free callback failed", exc_info=True)

    @property
    def busy_count(self) -> int:
        return len(self._busy_sessions)

    def has_capacity(self) -> bool:
        """True when another turn could start right now (non-blocking)."""
        self.reap()
        return len(self._busy_sessions) + len(self._reserved) < self.max_parallel

    def _signal_idle(self, sid: str) -> None:
        evt = self._idle_events.pop(sid, None)
        if evt is not None:
            evt.set()

    def _idle_event(self, sid: str) -> asyncio.Event:
        evt = self._idle_events.get(sid)
        if evt is None:
            evt = asyncio.Event()
            self._idle_events[sid] = evt
        return evt

    @property
    def busy_sessions(self) -> set[str]:
        return set(self._busy_sessions)

    def is_session_busy(self, sid: str) -> bool:
        t = self._tasks.get(sid)
        return sid in self._reserved or (t is not None and not t.done())

    def reap(self) -> list[str]:
        """Remove finished tasks; return finished session ids."""
        done = [sid for sid, task in self._tasks.items() if task.done()]
        for sid in done:
            self.finish(sid)
        return done

    def metrics(self) -> dict[str, int | float]:
        """Aggregate counters only. A completed session leaves no per-ID history."""
        return {
            "busy": self.busy_count,
            "reserved": len(self._reserved),
            "peak_busy": self._peak_busy,
            "started": self._started,
            "completed": self._completed,
            "failed": self._failed,
            "cancelled": self._cancelled,
            "timeouts": self._timeouts,
            "conflicts": self._conflicts,
            "wait_ms": round(1000 * self._wait_seconds, 2),
            "run_ms": round(1000 * self._run_seconds, 2),
        }

    async def wait_session_free(self, sid: str, timeout: float = 5.0) -> bool:
        """Wait until *sid* is no longer running a turn.

        Returns True as soon as the session is free (including immediately),
        False on timeout. The timeout bounds any missed-notify risk so the
        dispatcher can never be permanently stalled.
        """
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while True:
            self.reap()
            if not self.is_session_busy(sid):
                return True
            evt = self._idle_event(sid)
            evt.clear()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(evt.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False

    async def acquire_slot(self, sid: str, timeout: float | None = 2.0) -> bool:
        """Wait until a parallel slot is free and this sid is not already running.

        Returns False if *sid* is already busy, or if *timeout* elapses while
        waiting for a free slot (so the dispatcher is never permanently stalled).
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.reap()
        if self.is_session_busy(sid):
            self._conflicts += 1
            return False
        try:
            async with asyncio.timeout(timeout):
                await self._sem.acquire()
        except TimeoutError:
            self._timeouts += 1
            return False
        finally:
            self._wait_seconds += loop.time() - started
        self.reap()
        if self.is_session_busy(sid):
            self._sem.release()
            self._conflicts += 1
            return False
        self._reserved.add(sid)
        return True

    def start(self, sid: str, coro) -> asyncio.Task:
        if sid not in self._reserved:
            if asyncio.iscoroutine(coro):
                coro.close()
            raise RuntimeError("acquire_slot must succeed before starting a turn")
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            task = loop.create_task(coro, name=f"session-turn:{sid}")
        except BaseException:
            self.finish(sid)
            raise
        self._reserved.remove(sid)
        self._busy_sessions.add(sid)
        self._tasks[sid] = task
        self._started += 1
        self._peak_busy = max(self._peak_busy, self.busy_count)

        def on_done(finished: asyncio.Task) -> None:
            # Called even when cancelled before the coroutine gets its first tick.
            # A previous owner must never release the next turn's slot.
            self.finish(sid, owner=finished)
            self._run_seconds += loop.time() - started
            self._completed += 1
            if finished.cancelled():
                self._cancelled += 1
            elif exc := finished.exception():
                self._failed += 1
                logger.error("[ParallelTurnScheduler] turn failed sid=%s: %s", sid, exc, exc_info=exc)
            if self._completed % 100 == 0:
                logger.info("[ParallelTurnScheduler] metrics %s", self.metrics())

        task.add_done_callback(on_done)
        return task

    def request_stop_session(self, sid: str) -> None:
        task = self._tasks.get(sid)
        if task and not task.done():
            task.cancel()

    def finish(self, sid: str, *, owner: asyncio.Task | None = None) -> None:
        """Release a slot once, including an abandoned pre-start reservation."""
        if owner is not None and self._tasks.get(sid) is not owner:
            return
        if sid not in self._tasks and sid not in self._reserved:
            return
        self._tasks.pop(sid, None)
        self._busy_sessions.discard(sid)
        self._reserved.discard(sid)
        self._sem.release()
        self._signal_idle(sid)
        self._notify_free()
