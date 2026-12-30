"""Deterministic tests for _runner/_turn_loop.py::TurnLoop.

Drives the turn-result logic with a fake runner (no LLM, no gateway):
- tool-call path: fake tool_registry.call resolves synchronously
- plain-text path: <thought> + <to_user> response
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import opensquad.runner as runner_module
from opensquad._runner._turn_loop import (
    FORMAT_ERROR_MAX_STREAK,
    FORMAT_ERROR_STOP_HINT,
    NO_OUTPUT_RETRY_MAX,
    NO_OUTPUT_STOP_HINT,
    TurnLoop,
)

DOTS_DIRECTORY_TREE = (
    "<dots_function_call>\n"
    '<invoke name="mcp__filesystem__directory_tree">\n'
    '<parameter name="path">.</parameter>\n'
    "</invoke>\n"
    "</dots_function_call>"
)


def _make_fake_runner():
    """Minimal AgentRunner stand-in carrying only what the turn loop touches."""
    runner = MagicMock()
    runner._agent_id = "test-agent"
    runner._agent_dir = ""
    runner._current_turn = 1
    runner._current_round = 2
    runner._current_input_source = "test"
    runner._emit = AsyncMock()
    runner.chat_api = MagicMock()  # enable_repetition_check defaults False
    runner.chat_api.enable_repetition_check = False
    runner.task_manager = MagicMock()
    runner.tool_registry = MagicMock()
    runner.tool_registry.call = AsyncMock(return_value="ok result")
    runner._plugin_manager = None
    runner._summarize_result = lambda name, result: result
    runner._truncate_result_text = lambda text, max_len: text
    runner._get_tool_output_max_chars = lambda: 4000
    runner._is_leaked_tool_params = lambda text: False
    runner._is_repeated_content = lambda text: False
    runner._streamed_user_text = []
    runner._streamed_user_tag = None
    runner._format_error_streak = 0
    runner._last_user_input = ""
    runner._in_task = False
    runner._awaiting_user_reply = False
    runner._last_user_msg_from_to_user = False
    runner._auto_continue_retries = 0
    runner._no_output_retries = 0
    # Real tag helpers stay bound to the real implementations
    runner._extract_tag = runner_module.AgentRunner._extract_tag.__get__(runner, runner_module.AgentRunner)
    runner._filter_native_tokens = runner_module.AgentRunner._filter_native_tokens
    runner._remove_all_tags = runner_module.AgentRunner._remove_all_tags.__get__(runner, runner_module.AgentRunner)
    return runner


@pytest.fixture
def turn_loop(monkeypatch):
    """TurnLoop bound to a fake runner; patches module-level singletons."""
    fake = _make_fake_runner()
    fake_sm = MagicMock()
    fake_sm.get_session_list.return_value = []
    fake_sm.get_current_session_id.return_value = "test-session"
    fake._injected_session_manager = fake_sm
    fake._injected_state_manager = MagicMock()
    monkeypatch.setattr(runner_module, "_active_runner", fake)
    loop = TurnLoop(fake)
    return loop, fake, fake_sm


async def test_plain_text_turn_stops_and_persists_thought(turn_loop):
    loop, fake, fake_sm = turn_loop
    response = "<thought>I should reply briefly.</thought><to_user>Hello there</to_user>"

    stop, next_input, went_to_sleep = await loop.handle_turn_result(response)

    assert stop is True
    assert next_input == ""
    assert went_to_sleep is False
    # thought persisted to session
    fake_sm.add_event.assert_any_call(
        "thought",
        {"text": "I should reply briefly."},
        turn_id=1,
        round_id=2,
    )
    # user-visible text emitted
    to_user_calls = [c.args[0] for c in fake._emit.await_args_list if c.args and c.args[0] == "to_user_final"]
    assert to_user_calls, "expected a to_user_final emission"
    assert "Hello there" in str(fake._emit.await_args_list[-1].args[1])


async def test_tool_call_executes_via_registry_and_returns_continue(turn_loop):
    loop, fake, fake_sm = turn_loop
    response = "<thought>Calling a tool.</thought>"
    tool_data = [("system.echo", {"text": "hi"})]

    stop, next_input, went_to_sleep = await loop.handle_turn_result(response, tool_data_from_api=tool_data)

    # tool executed
    fake.tool_registry.call.assert_awaited_once_with("system.echo", {"text": "hi"})
    # tool_call + tool_result events persisted and emitted
    emitted_types = [c.args[0] for c in fake._emit.await_args_list if c.args]
    assert "tool_call" in emitted_types
    assert "tool_result" in emitted_types
    # add_event is synchronous -> call_args_list, not await_args_list
    types_persisted = [c.args[0] for c in fake_sm.add_event.call_args_list if c.args]
    assert types_persisted.count("tool_call") >= 1
    assert types_persisted.count("tool_result") >= 1
    # no stop requested after tool execution
    assert stop is False
    assert next_input == ""


async def test_tool_result_includes_return_value(turn_loop):
    loop, fake, fake_sm = turn_loop
    await loop.handle_turn_result("<to_user>done</to_user>", tool_data_from_api=[("system.echo", {"text": "hi"})])
    result_events = [c.args[1] for c in fake_sm.add_event.call_args_list if c.args and c.args[0] == "tool_result"]
    assert result_events, "expected at least one tool_result persisted"
    assert any("ok result" in str(r.get("result", "")) for r in result_events)


async def test_stop_requested_cancels_remaining_tools(turn_loop, monkeypatch):
    loop, fake, fake_sm = turn_loop

    def stop_requested():
        return True

    from opensquad.input_hub import input_hub as _hub

    monkeypatch.setattr(_hub, "is_stop_requested", stop_requested)
    monkeypatch.setattr(_hub, "is_session_stop_requested", lambda sid: False)

    await loop.handle_turn_result(
        "<to_user>x</to_user>",
        tool_data_from_api=[("tool.a", {}), ("tool.b", {})],
    )

    # First tool skipped due to stop; remaining ones cancelled with marker
    fake.tool_registry.call.assert_not_awaited()
    emitted = [c.args[1] for c in fake._emit.await_args_list if c.args and c.args[0] == "tool_result"]
    assert emitted and any("Cancelled" in str(e.get("result", "")) for e in emitted)


def _bind_real_leak_guard(fake):
    fake._is_leaked_tool_params = runner_module.AgentRunner._is_leaked_tool_params.__get__(
        fake, runner_module.AgentRunner
    )


async def test_dots_tool_call_executes_even_when_stream_left_a_json_leak(turn_loop):
    """Parse the raw response first; a streamed JSON leftover must not format_error."""
    loop, fake, fake_sm = turn_loop
    _bind_real_leak_guard(fake)
    fake._streamed_user_text = ['{"path": "."}']

    stop, next_input, went_to_sleep = await loop.handle_turn_result(DOTS_DIRECTORY_TREE)

    fake.tool_registry.call.assert_awaited()
    called_name = fake.tool_registry.call.await_args.args[0]
    assert called_name == "mcp__filesystem__directory_tree"
    emitted_names = [c.args[1].get("name") for c in fake._emit.await_args_list if c.args and c.args[0] == "tool_call"]
    assert "format_error" not in emitted_names
    assert stop is False
    assert went_to_sleep is False
    assert next_input == ""


async def test_hollow_dots_stream_executes_full_response_tools(turn_loop):
    loop, fake, fake_sm = turn_loop
    _bind_real_leak_guard(fake)
    fake._streamed_user_text = ["<dots_function_call>\n\n</dots_function_call>"]

    stop, next_input, _ = await loop.handle_turn_result(DOTS_DIRECTORY_TREE)

    fake.tool_registry.call.assert_awaited()
    assert fake.tool_registry.call.await_args.args[0] == "mcp__filesystem__directory_tree"
    emitted_names = [c.args[1].get("name") for c in fake._emit.await_args_list if c.args and c.args[0] == "tool_call"]
    assert "format_error" not in emitted_names
    assert stop is False
    assert next_input == ""


async def test_format_error_stops_after_max_streak(turn_loop):
    loop, fake, fake_sm = turn_loop
    _bind_real_leak_guard(fake)
    leaked = "<message>hello</message>"
    fake._streamed_user_text = [leaked]

    for i in range(FORMAT_ERROR_MAX_STREAK - 1):
        stop, next_input, went_to_sleep = await loop.handle_turn_result(leaked)
        assert stop is False, f"streak {i + 1} should retry"
        assert went_to_sleep is False
        assert "Error:" in next_input
        assert fake._format_error_streak == i + 1

    stop, next_input, went_to_sleep = await loop.handle_turn_result(leaked)
    assert stop is True
    assert next_input == ""
    assert went_to_sleep is False
    assert fake._format_error_streak == FORMAT_ERROR_MAX_STREAK
    finals = [c.args[1] for c in fake._emit.await_args_list if c.args and c.args[0] == "to_user_final"]
    assert any(FORMAT_ERROR_STOP_HINT in str(text) for text in finals)
    fake.tool_registry.call.assert_not_awaited()


# ── "no usable output" loop ────────────────────────────────────────────────
# A turn that yields neither visible text nor a runnable tool call used to
# return the bare string "Error: No output produced" as next_input. The caller
# feeds that to chat(..., skip_add_user=True) for every turn after the first, so
# the model never saw it: measured 2026-09-17, a session re-sent a byte-identical
# 5-message history 198 times and only stopped because max_turns (200) ran out.


async def test_no_output_correction_reaches_the_model(turn_loop):
    """The retry prompt must be appended to the conversation, not just returned."""
    loop, fake, fake_sm = turn_loop

    stop, next_input, went_to_sleep = await loop.handle_turn_result("")

    assert stop is False
    assert went_to_sleep is False
    assert fake._no_output_retries == 1
    assert fake.chat_api.add_user_message.call_count == 1, "correction was not delivered to the model"
    delivered = fake.chat_api.add_user_message.call_args[0][0]
    assert "[System Prompt]" in delivered
    assert next_input  # non-empty keeps the caller looping


async def test_no_output_names_the_tool_it_could_not_resolve(turn_loop):
    """A generic 'no output' is unactionable; the raw name is what lets the model fix it."""
    loop, fake, fake_sm = turn_loop

    stop, next_input, _ = await loop._handle_no_output(
        '<tool_call>mcp__windows-cli__execute_command\n  <arguments>{"command": "dir"}</arguments>\n</tool_call>'
    )

    assert stop is False
    delivered = fake.chat_api.add_user_message.call_args[0][0]
    assert "mcp__windows-cli__execute_command" in delivered


async def test_no_output_stops_after_the_retry_budget(turn_loop):
    """The cap is the whole point: without it the loop runs to max_turns."""
    loop, fake, fake_sm = turn_loop

    for i in range(NO_OUTPUT_RETRY_MAX):
        stop, _, _ = await loop.handle_turn_result("")
        assert stop is False, f"attempt {i + 1} should still retry"
        assert fake._no_output_retries == i + 1

    stop, next_input, went_to_sleep = await loop.handle_turn_result("")
    assert stop is True
    assert next_input == ""
    assert went_to_sleep is False
    finals = [c.args[1] for c in fake._emit.await_args_list if c.args and c.args[0] == "to_user_final"]
    assert any(NO_OUTPUT_STOP_HINT in str(text) for text in finals)
    fake.tool_registry.call.assert_not_awaited()


async def test_real_output_resets_the_no_output_budget(turn_loop):
    loop, fake, fake_sm = turn_loop
    fake._no_output_retries = NO_OUTPUT_RETRY_MAX

    await loop.handle_turn_result("<thought>ok</thought><to_user>done</to_user>")

    assert fake._no_output_retries == 0


async def test_a_runnable_tool_call_resets_the_no_output_budget(turn_loop):
    """Progress is progress: a tool that actually runs must clear the counter."""
    loop, fake, fake_sm = turn_loop
    fake._no_output_retries = NO_OUTPUT_RETRY_MAX

    await loop.handle_turn_result(DOTS_DIRECTORY_TREE)

    assert fake._no_output_retries == 0
    fake.tool_registry.call.assert_awaited()


@pytest.mark.parametrize(
    ("tool_name", "raw", "state"),
    [
        ("system__run_session_job", {"status": "error", "return_code": 7, "data": "执行失败\n第二行"}, "error"),
        ("system__run_session_job", {"status": "success", "return_code": 0, "data": "error count = 0"}, "done"),
        ("read_file", {"status": "error", "message": "文件不存在"}, "error"),
        (
            "browser__browser_click",
            {"ok": False, "status": "error", "code": "user_in_control", "error": "handoff"},
            "paused",
        ),
        (
            "browser__browser_click",
            {"ok": False, "status": "error", "code": "refresh_required", "error": "stale ref"},
            "review",
        ),
    ],
)
async def test_tool_outcome_reaches_terminal_independent_of_model_text(turn_loop, tool_name, raw, state):
    from opensquad._runner._result_formatter import format_result_for_llm
    from opensquad.cli.tui.tool_feedback import tool_event

    loop, runner, store = turn_loop
    runner.tool_registry.call.return_value = raw
    await loop.handle_turn_result("<thought>tool check</thought>", tool_data_from_api=[(tool_name, {"ref": "e1"})])
    wire = next(c.args[1] for c in runner._emit.await_args_list if c.args[0] == "tool_result")
    persisted = next(c.args[1] for c in store.add_event.call_args_list if c.args[0] == "tool_result")
    assert wire == persisted
    assert wire["outcome"]["status"] == raw["status"]
    assert runner.chat_api.add_tool_result.call_args.kwargs["result"] == format_result_for_llm(raw)
    result = tool_event(wire, result=True)
    assert result.state == state
    if "return_code" in raw:
        assert f"exit {raw['return_code']}" in result.summary
        assert result.detail == raw["data"]
    if state != "done":
        assert result.marker != "✓"


@pytest.mark.asyncio
async def test_board_index_and_failure_details_reach_the_model(turn_loop):
    loop, runner, _ = turn_loop
    rows = [{"collab_id": "team", "item_type": "discussion", "content": "notes" * 800, "id": str(i)} for i in range(12)]
    rows.append(
        {"collab_id": "team", "id": "blocked-task", "item_key": "ledger", "item_type": "task", "status": "blocked"}
    )
    runner.tool_registry.call.return_value = {"status": "success", "items": rows}
    await loop.handle_turn_result("", tool_data_from_api=[("collaboration__board_list", {"collab_id": "team"})])
    text = runner.chat_api.add_tool_result.call_args.kwargs["result"]
    assert "item_id" in text and "blocked-task" in text and "ledger" in text and len(text) < 17000
    runner.tool_registry.call.return_value = {
        "status": "error",
        "collab_id": "team",
        "item_key": "ledger",
        "message": "failed",
        "reason": "unavailable",
    }
    await loop.handle_turn_result("", tool_data_from_api=[("collaboration__board_list", {"collab_id": "team"})])
    receipt = runner.chat_api.add_tool_result.call_args.kwargs["result"]
    assert all(value in receipt for value in ("failed", "team", "ledger", "unavailable"))


@pytest.mark.asyncio
async def test_checkpoint_marks_tool_running_before_execution_and_persists_failure(turn_loop):
    loop, runner, _ = turn_loop
    name = "system.echo"
    args = {"text": "hi"}

    async def fail(_name, _args):
        runner._record_tool_checkpoint.assert_called_once_with(name, args, "running")
        return {"status": "error", "message": "temporarily offline"}

    runner.tool_registry.call = fail
    await loop.handle_turn_result("", tool_data_from_api=[(name, args)])
    assert runner._record_tool_checkpoint.call_args.args[:3] == (name, args, "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_args", [[], ["oops"], None, 42, "not json"])
async def test_malformed_arguments_do_not_abort_the_rest_of_a_batch(turn_loop, bad_args):
    loop, runner, _ = turn_loop
    await loop.handle_turn_result("", tool_data_from_api=[("system.echo", bad_args), ("system.echo", '{"text": "hi"}')])
    runner.tool_registry.call.assert_awaited_once_with("system.echo", {"text": "hi"})
    assert runner.chat_api.add_tool_result.call_count == 2
    assert "JSON object" in runner.chat_api.add_tool_result.call_args_list[0].kwargs["result"]
    assert [entry.args[2] for entry in runner._record_tool_checkpoint.call_args_list] == [
        "failed",
        "running",
        "completed",
    ]
