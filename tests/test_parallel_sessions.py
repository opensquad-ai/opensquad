"""Tests for parallel multi-session + primary session routing."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from opensquad.input_hub import InputHub
from opensquad.session_manager import SessionManager
from opensquad.session_parallel import (
    MAX_PARALLEL_TURNS,
    ParallelTurnScheduler,
    TurnLocal,
    get_turn_local,
    is_external_channel,
    is_external_ingress,
    reset_turn_local,
    resolve_primary_session_id,
    set_turn_local,
)


def test_is_external_channel():
    assert is_external_channel("telegram")
    assert is_external_channel("telegram_group")
    assert is_external_channel("feishu")
    assert is_external_channel("chatpro")
    assert is_external_channel("chatpro_group")
    assert is_external_channel("chatpro_dm")
    assert not is_external_channel("web")
    assert not is_external_channel("gateway")
    assert not is_external_channel("")


def test_is_external_ingress_sources():
    assert is_external_ingress("group:demo", "")
    assert is_external_ingress("wake", "")
    assert is_external_ingress("chatpro", "")
    assert is_external_ingress("", "chatpro_group")
    assert not is_external_ingress("gateway", "web")
    assert not is_external_ingress("", "web")


def test_start_new_session_archives_previous(tmp_path: Path):
    """A session with content must land in history/ so it appears in the list.

    Empty drafts are deliberately reused on New Session (see
    test_new_session_reuses_empty_draft), so the previous session needs at
    least one message to be archived.
    """
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    first = sm.get_current_session_id()
    assert first and first != "unknown"
    sm.add_message("user", "seed the session")
    assert sm.session_data.get("messages")

    sm.start_new_session()
    second = sm.get_current_session_id()
    assert second != first
    assert (hist / f"{first}.json").is_file()
    # Promote the new draft so it appears in the sidebar listing.
    sm.add_message("user", "second seed")
    listing = sm.get_session_list()
    ids = {s["id"] for s in listing}
    assert first in ids
    assert second in ids


def test_delete_empty_current_abandons(tmp_path: Path):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    first = sm.get_current_session_id()
    assert sm.delete_session(first) is True
    second = sm.get_current_session_id()
    assert second and second != first


def test_primary_session_default_and_rebind(tmp_path: Path):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    first = sm.get_current_session_id()
    assert first and first != "unknown"
    assert sm.get_primary_session_id() == first
    assert (save / "primary_session.json").is_file()

    sm.add_message("user", "seed")
    sm.start_new_session()
    second = sm.get_current_session_id()
    assert second != first
    # New session does not steal primary
    assert sm.get_primary_session_id() == first

    assert sm.set_primary_session_id(second)
    assert sm.get_primary_session_id() == second
    with open(save / "primary_session.json", encoding="utf-8") as f:
        assert json.load(f)["primary_session_id"] == second

    # Promote the new draft so it appears in the sidebar listing.
    sm.add_message("user", "second seed")
    listing = sm.get_session_list()
    primaries = [s for s in listing if s.get("primary")]
    assert len(primaries) == 1
    assert primaries[0]["id"] == second


def test_concurrent_add_message_two_sessions(tmp_path: Path):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    sid_a = sm.get_current_session_id()
    sm.add_message("user", "seed A", sid=sid_a)
    sm.start_new_session()
    sid_b = sm.get_current_session_id()
    # Keep A live
    sm.ensure_session_loaded(sid_a)

    errors: list[BaseException] = []

    def write_a():
        try:
            for i in range(20):
                sm.add_message("user", f"A-{i}", sid=sid_a)
                time.sleep(0.001)
        except BaseException as e:
            errors.append(e)

    def write_b():
        try:
            for i in range(20):
                sm.add_message("user", f"B-{i}", sid=sid_b)
                time.sleep(0.001)
        except BaseException as e:
            errors.append(e)

    t1 = threading.Thread(target=write_a)
    t2 = threading.Thread(target=write_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors

    sm.flush()
    msgs_a = sm.get_messages(sid=sid_a)
    msgs_b = sm.get_messages(sid=sid_b)
    assert any("A-" in (m.get("content") or "") for m in msgs_a)
    assert any("B-" in (m.get("content") or "") for m in msgs_b)
    assert not any("B-" in (m.get("content") or "") for m in msgs_a)
    assert not any("A-" in (m.get("content") or "") for m in msgs_b)


@pytest.mark.asyncio
async def test_input_hub_wait_any_per_session():
    hub = InputHub()
    hub.push("hello-a", source="test", session_id="sid-a", channel="web")
    hub.push("hello-b", source="test", session_id="sid-b", channel="web")

    first = await hub.wait_any(timeout=1.0)
    assert first is not None
    sid1, item1 = first
    assert sid1 in ("sid-a", "sid-b")
    assert "hello" in item1["content"]

    second = await hub.wait_any(timeout=1.0)
    assert second is not None
    sid2, item2 = second
    assert {sid1, sid2} == {"sid-a", "sid-b"}
    assert item1["content"] != item2["content"]


@pytest.mark.asyncio
async def test_parallel_scheduler_slots():
    sched = ParallelTurnScheduler(max_parallel=2)
    assert MAX_PARALLEL_TURNS >= 1

    async def fake_turn(delay: float):
        await asyncio.sleep(delay)

    ok1 = await sched.acquire_slot("s1")
    assert ok1
    sched.start("s1", fake_turn(0.05))
    ok2 = await sched.acquire_slot("s2")
    assert ok2
    sched.start("s2", fake_turn(0.05))
    assert sched.is_session_busy("s1")
    assert "s1" in sched.busy_sessions
    # Same sid while busy → False
    assert await sched.acquire_slot("s1") is False
    await asyncio.sleep(0.12)
    sched.reap()
    assert not sched.is_session_busy("s1")


@pytest.mark.asyncio
async def test_scheduler_finish_idempotent_does_not_double_release():
    sched = ParallelTurnScheduler(max_parallel=1)
    hold = asyncio.Event()

    async def linger():
        await hold.wait()

    assert await sched.acquire_slot("s1")
    sched.start("s1", linger())
    sched.finish("s1")
    sched.finish("s1")
    assert await sched.acquire_slot("s2", timeout=0.2) is True
    hold2 = asyncio.Event()

    async def linger2():
        await hold2.wait()

    sched.start("s2", linger2())
    assert await sched.acquire_slot("s3", timeout=0.05) is False
    hold.set()
    hold2.set()
    await asyncio.sleep(0.02)
    sched.reap()


def test_clear_stop_request_keeps_other_session_latches():
    hub = InputHub()
    hub._stop_requested = True
    hub._stop_sessions.add("sid-b")
    hub.clear_stop_request()
    assert hub.is_stop_requested() is False
    assert hub.is_session_stop_requested("sid-b") is True
    hub.clear_session_stop("sid-a")
    assert hub.is_session_stop_requested("sid-b") is True
    hub.clear_session_stop("sid-b")
    assert hub.is_session_stop_requested("sid-b") is False


def test_request_stop_session_aborts_only_that_sid(monkeypatch):
    seen: dict = {}

    def fake_abort(reason: str, session_id: str | None = None):
        seen["reason"] = reason
        seen["sid"] = session_id
        return {}

    monkeypatch.setattr("opensquad.tools.system.abort_all_tool_processes", fake_abort)
    hub = InputHub()
    hub.request_stop_session("pane-b")
    assert "pane-b" in hub._stop_sessions
    assert seen.get("sid") == "pane-b"
    assert seen.get("reason") == "stop_session"


def test_resolve_primary_session_id(tmp_path: Path):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    first = sm.get_current_session_id()
    sm.add_message("user", "seed")
    sm.start_new_session()
    second = sm.get_current_session_id()
    assert second != first
    assert resolve_primary_session_id(sm) == first
    sm.set_primary_session_id(second)
    assert resolve_primary_session_id(sm) == second


@pytest.mark.asyncio
async def test_message_router_idle_pushes_process_queue_to_primary(tmp_path: Path, monkeypatch):
    """Group @mention while idle must wake primary via __PROCESS_QUEUE__ (not focused)."""
    from opensquad import message_router as mr_mod
    from opensquad.message_queue import get_message_queue

    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    first = sm.get_current_session_id()
    sm.add_message("user", "seed")
    sm.start_new_session()
    second = sm.get_current_session_id()
    assert sm.get_primary_session_id() == first
    assert sm.get_focused_session_id() == second
    assert second != first

    hub = InputHub()

    class _State:
        async def get_state(self):
            return "idle"

        async def get_wake_mode(self):
            return "strict"

    monkeypatch.setattr(mr_mod, "get_state_manager", lambda: _State())
    monkeypatch.setattr(
        mr_mod,
        "get_sleep_controller",
        lambda: type("SC", (), {"wake_up": staticmethod(lambda *_: None)})(),
    )
    monkeypatch.setattr(mr_mod.MessageRouter, "_check_mention", staticmethod(lambda *_: True))
    # trigger_process_queue → push_ingress imports get_input_hub locally
    monkeypatch.setattr("opensquad.input_hub.get_input_hub", lambda: hub)
    monkeypatch.setattr(
        "opensquad.ingress_policy.resolve_primary_session_id",
        lambda _sm=None: first,
    )

    get_message_queue().get_all()

    router = mr_mod.MessageRouter()
    result = await router.route_group_message(
        {
            "id": "m1",
            "group_id": "g1",
            "group_name": "demo-group",
            "sender_id": "u1",
            "sender_name": "alice",
            "content": "@agent305 hello",
            "mentions": [],
        }
    )
    assert result.get("pushed") is True
    assert result.get("action") == "push_trigger"

    popped = await hub.wait_any(timeout=1.0)
    assert popped is not None
    sid, item = popped
    assert sid == first
    assert item["content"] == "__PROCESS_QUEUE__"
    assert item.get("channel") == "chatpro_group"


@pytest.mark.asyncio
async def test_dispatcher_process_queue_starts_primary_turn(tmp_path: Path, monkeypatch):
    """Parallel dispatcher must drain message_queue and schedule primary turn."""
    from opensquad import session_dispatcher as sd
    from opensquad.message_queue import QueueMessage, get_message_queue

    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    primary = sm.get_current_session_id()
    sm.add_message("user", "seed")
    sm.start_new_session()  # focused ≠ primary

    q = get_message_queue()
    q.get_all()
    await q.put(
        QueueMessage(
            id=f"m-dispatcher-{time.time()}",
            type="group",
            source_id="g1",
            source_name="demo",
            sender_id="u1",
            sender_name="alice",
            content="@agent hello",
            timestamp=time.time(),
            mentions=[],
            raw_data={},
            images=[],
        )
    )

    hub = InputHub()
    hub.push("__PROCESS_QUEUE__", source="group:demo", session_id=primary, channel="chatpro_group")

    started: list[tuple[str, object]] = []

    class _Sched:
        busy_sessions: set[str] = set()

        def set_on_free(self, callback):
            # Mirrors ParallelTurnScheduler: the dispatcher registers a wake-up
            # so it never has to poll for a freed slot.
            self._on_free = callback

        def reap(self):
            return None

        def is_session_busy(self, sid: str) -> bool:
            return False

        def has_capacity(self) -> bool:
            return True

        def request_stop_session(self, sid: str):
            return None

        async def acquire_slot(self, sid: str, timeout: float | None = None) -> bool:
            return True

        def start(self, sid: str, coro):
            started.append((sid, coro))
            if asyncio.iscoroutine(coro):
                coro.close()

    class _Runner:
        _agent_id = "agent305"
        _current_images: list = []

        async def _emit(self, *a, **k):
            return None

        async def _emit_busy_sessions(self, busy):
            return None

        async def _handle_agent_level_command(self, item):
            raise AssertionError(f"must not ignore PROCESS_QUEUE: {item}")

        async def _parallel_session_turn(self, sid, item):
            return None

        async def _dispatcher_idle_tick(self):
            return None

    monkeypatch.setattr("opensquad.session_manager.get_session_manager", lambda: sm)
    monkeypatch.setattr(sd, "get_input_hub", lambda: hub)
    monkeypatch.setattr(sd, "ParallelTurnScheduler", lambda max_parallel=4: _Sched())
    monkeypatch.setattr(sd, "resolve_primary_session_id", lambda _sm=None: primary)
    monkeypatch.setattr(sd, "resolve_session_id", lambda **kwargs: primary)

    task = asyncio.create_task(sd.run_parallel_dispatcher(_Runner()))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert started, "expected a primary turn to be scheduled"
    assert started[0][0] == primary


@pytest.fixture
def parallel_guard_runner(tmp_path, monkeypatch):
    """Real turn entry/result handling; no model, gateway or live workspace I/O."""
    from opensquad import agent_mode, event_pipeline, session_model, structured_log
    from opensquad import runner as runner_mod
    from opensquad._runner import _turn_loop

    runner = object.__new__(runner_mod.AgentRunner)
    runner._root_tl = TurnLocal(
        sid="root",
        parallel_scheduled_mode=True,
        sched_any_tool=True,
        sched_continue_count=99,
        auth_fallback_used=True,
    )
    runner._agent_id = "test-scheduled-guard"
    runner._agent_dir = str(tmp_path)
    runner._plugin_manager = None
    runner._parallel_scheduler = None
    runner._session_chat_apis = {}
    runner._session_agent_modes = {}
    runner.tool_call_strategy = SimpleNamespace()
    runner.tool_registry = SimpleNamespace(call=AsyncMock(side_effect=AssertionError("no tool expected")))
    for name in ("_load_history", "_record_task_checkpoint", "_setup_event_dispatch"):
        setattr(runner, name, Mock())
    for name in ("_setup_prompt", "_emit", "_emit_busy_sessions", "_maybe_emit_idle", "_broadcast_token_stats"):
        setattr(runner, name, AsyncMock())

    sm = Mock(session_data={"messages": [], "events": []})
    sm.get_focused_session_id.return_value = ""
    monkeypatch.setattr(runner_mod, "_get_session_manager", lambda: sm)
    monkeypatch.setattr(_turn_loop, "_get_session_manager", lambda: sm)
    state = SimpleNamespace(set_state=AsyncMock())
    monkeypatch.setattr(runner_mod, "_get_state_manager", lambda: state)
    hub = InputHub()
    monkeypatch.setattr(hub, "_check_session_cwd", Mock())
    monkeypatch.setattr(runner_mod, "input_hub", hub)
    monkeypatch.setattr(event_pipeline, "event_pipeline", Mock(drain_sync=Mock(return_value=[])))
    monkeypatch.setattr(structured_log, "set_trace_id", Mock())
    monkeypatch.setattr(agent_mode, "_session_modes", {})
    monkeypatch.setattr(agent_mode, "_mode_provider", None)
    monkeypatch.setattr(agent_mode, "_current_mode", agent_mode.MODE_PLAN)
    # Keep the outer safety limit above the guard budget: it must not end the test.
    monkeypatch.setattr(runner_mod, "syscfg", {"max_turns": runner_mod._SCHED_CONTINUE_MAX + 10})
    monkeypatch.setattr(
        session_model,
        "bind_for_turn",
        AsyncMock(side_effect=lambda _runner, sid, **kwargs: runner._session_chat_apis[sid]),
    )

    def add_api(sid, side_effect):
        api = SimpleNamespace(
            chat=AsyncMock(side_effect=side_effect),
            req=[],
            model="mock-model",
            base_url="",
            enable_repetition_check=False,
        )
        runner._session_chat_apis[sid] = api
        return api

    yield runner, add_api
    runner.tool_registry.call.assert_not_awaited()
    # The entry catches exceptions, so API call counts alone cannot prove success.
    assert not [call for call in runner._emit.await_args_list if call.args[0] == "error"]


def _guard_state(tl):
    return tl.parallel_scheduled_mode, tl.sched_any_tool, tl.sched_continue_count, tl.auth_fallback_used


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
@pytest.mark.parametrize("inherit_turn", [False, True], ids=["root", "old-turn"])
async def test_parallel_turn_scheduled_guard_is_local(parallel_guard_runner, scheduled, inherit_turn):
    from opensquad.runner import _SCHED_CONTINUE_MAX, _SCHED_CONTINUE_PROMPT

    runner, add_api = parallel_guard_runner
    previous = TurnLocal(sid="old", sched_any_tool=True, sched_continue_count=7, auth_fallback_used=True)
    states = []
    turns = []

    async def announce_only(*args, **kwargs):
        tl = get_turn_local()
        turns.append(tl)
        states.append(_guard_state(tl))
        return {"text": "<to_user>我先启动任务监控，然后执行检查。</to_user>", "tool_data": None}

    api = add_api("pane", announce_only)
    token = set_turn_local(previous if inherit_turn else None)
    try:
        await runner._parallel_session_turn(
            "pane", {"content": "检查任务", "user_id": "scheduled-task:exec-1" if scheduled else "user-1"}
        )
        expected_count = _SCHED_CONTINUE_MAX + 1 if scheduled else 1
        assert api.chat.await_count == expected_count
        assert states == [(scheduled, False, i, False) for i in range(expected_count)]
        assert all(tl is turns[0] for tl in turns)
        assert turns[0] is not runner._root_tl and turns[0] is not previous
        assert [call.args[0] for call in api.chat.await_args_list] == ["检查任务"] + [_SCHED_CONTINUE_PROMPT] * (
            expected_count - 1
        )
        assert _guard_state(runner._root_tl) == (True, True, 99, True)
        assert _guard_state(previous) == (False, True, 7, True)
        assert get_turn_local() is (previous if inherit_turn else None)
    finally:
        reset_turn_local(token)


@pytest.mark.asyncio
async def test_parallel_turn_scheduled_guards_survive_interleaving(parallel_guard_runner):
    from opensquad.runner import _SCHED_CONTINUE_MAX

    runner, add_api = parallel_guard_runner
    paused = {sid: asyncio.Event() for sid in ("a", "b")}
    release = asyncio.Event()
    locals_by_sid = {}
    counts = {sid: [] for sid in ("a", "b", "ordinary")}

    async def announce_only(*args, **kwargs):
        tl = get_turn_local()
        locals_by_sid[tl.sid] = tl
        counts[tl.sid].append(tl.sched_continue_count)
        if len(counts[tl.sid]) == 1:
            assert _guard_state(tl) == (tl.sid != "ordinary", False, 0, False)
            # Simulate a fallback already consumed by this turn before a sibling starts.
            tl.auth_fallback_used = True
        if (tl.sid == "a" and tl.sched_continue_count == 1) or (tl.sid == "b" and tl.sched_continue_count == 2):
            paused[tl.sid].set()
            await release.wait()
        return {"text": "<to_user>我先制定检查计划，再开始执行。</to_user>", "tool_data": None}

    for sid in counts:
        add_api(sid, announce_only)

    tasks = []
    token = set_turn_local(None)
    try:
        tasks.append(
            asyncio.create_task(runner._parallel_session_turn("a", {"content": "A", "user_id": "scheduled-task:a"}))
        )
        await asyncio.wait_for(paused["a"].wait(), timeout=2)
        # Tasks inherit their creator's ContextVar value. Starting B must not reset A.
        inherited = set_turn_local(locals_by_sid["a"])
        try:
            tasks.append(
                asyncio.create_task(runner._parallel_session_turn("b", {"content": "B", "user_id": "scheduled-task:b"}))
            )
        finally:
            reset_turn_local(inherited)
        await asyncio.wait_for(paused["b"].wait(), timeout=2)
        inherited = set_turn_local(locals_by_sid["b"])
        try:
            await runner._parallel_session_turn("ordinary", {"content": "普通聊天", "user_id": "user"})
            assert get_turn_local() is locals_by_sid["b"]
        finally:
            reset_turn_local(inherited)

        assert _guard_state(locals_by_sid["a"]) == (True, False, 1, True)
        assert _guard_state(locals_by_sid["b"]) == (True, False, 2, True)
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
        assert counts == {
            "a": list(range(_SCHED_CONTINUE_MAX + 1)),
            "b": list(range(_SCHED_CONTINUE_MAX + 1)),
            "ordinary": [0],
        }
        assert _guard_state(runner._root_tl) == (True, True, 99, True)
        assert get_turn_local() is None
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        reset_turn_local(token)
