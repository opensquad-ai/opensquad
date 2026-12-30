"""Tool feedback must preserve the gateway's call identity and real outcome."""

import json
from types import SimpleNamespace

import pytest

from opensquad.cli.commands.chat_cmd import AgentBridge, AgentWsError
from opensquad.cli.tui.side_stream import SideStreamHub
from opensquad.cli.tui.tool_feedback import tool_event


def make_bridge():
    bridge = AgentBridge(SimpleNamespace(), "demo")
    recorded = []
    bridge.on_tool_event = recorded.append
    return bridge, recorded


@pytest.mark.parametrize(
    ("result", "state", "hint"),
    [
        ("Error: file not found", "error", "file not found"),
        ("错误：无权访问", "error", "无权访问"),
        ({"status": "error", "message": "代码错误"}, "error", "代码错误"),
        ({"success": False, "reason": "timeout"}, "error", "timeout"),
        ({"ok": False, "error": {"message": "请先交还浏览器"}}, "error", "请先交还浏览器"),
        ({"status": "error", "reason": "user_stop"}, "stopped", "user_stop"),
        ({"isError": True, "message": "failed"}, "error", "failed"),
        ({"return_code": 7, "status": "success"}, "error", "exit 7"),
        ('{"exit_code":1,"stderr":"not found"}', "error", "not found"),
        ("exit code: 3", "error", "exit 3"),
        ({"status": "success", "data": "error 0, failed 0", "return_code": 0}, "done", "exit 0"),
        ("no error, 0 tests failed", "done", ""),
        ({"status": "running", "job_id": "job42"}, "started", "job42"),
    ],
)
def test_outcomes(result, state, hint):
    event = tool_event({"name": "system__run_session_job", "result": result}, result=True)
    assert event.state == state
    assert hint in event.summary
    assert ("✓" in event.plain()) == (state == "done")


def test_preview_masks_structured_secrets_and_terminal_controls():
    args = {
        "description": "运行测试",
        "command": "tool --password 'abc 123' --token xyz",
        "headers": {"Authorization": "Bearer secretabc"},
        "api_key": "abcdefghij",
    }
    event = tool_event(
        {
            "name": "run_session_job",
            "args": json.dumps(args),
            "result": "Error: \x1b[31mhttps://test:hunter@example.org/?token=hidden\x1b[0m",
        },
        result=True,
    )
    assert event.target == "运行测试"
    for secret in ("abcdefghij", "abc 123", "xyz", "secretabc", "hunter", "hidden", "\x1b"):
        assert secret not in repr(event)
    assert "example.org" in event.summary
    browser = tool_event({"name": "browser_navigate", "args": {"url": "https://example.org/a?x=1#test"}})
    assert browser.target == "https://example.org/a"


def test_duplicate_out_of_order_and_separate_job_reports():
    bridge, events = make_bridge()
    chunks, done = [], []
    bridge.on_side_chunk = lambda *args: chunks.append(args)
    bridge.on_side_done = done.append

    def frame(kind, **kw):
        bridge._handle_message({"type": kind, "content": kw})

    for cid in ("one", "two", "one"):
        frame("tool_call", id=cid, name="system__run_session_job", args=json.dumps({"command": "test " + cid}))
    frame("job_stdout", call_id="two", chunk="hello")
    frame("job_status", call_id="two", state="failed", return_code=5)
    frame("job_status", call_id="one", state="done", return_code=0)
    assert len(events) == 2
    for cid in ("two", "two", "one"):
        frame("tool_result", call_id=cid, result="stdout for " + cid)
    assert [(e.call_id, e.state, e.target) for e in events] == [
        ("one", "progress", "test one"),
        ("two", "progress", "test two"),
        ("two", "error", "test two"),
        ("one", "done", "test one"),
    ]
    assert "exit 5" in events[2].summary
    assert events[2].detail == "stdout for two"
    assert chunks[-1][0] == "shell:two"
    assert set(done) == {"shell:one", "shell:two"}
    frame("job_status", call_id="one", state="done", return_code=0)
    assert len(events) == 4
    bridge.turn_reset()
    frame("tool_result", call_id="one", result="late replay")
    assert len(events) == 4
    frame("tool_call", id="one", name="read_file", args={"path": "another.txt"})
    frame("tool_result", id="one", name="read_file", result="done")
    assert events[-1].target == "another.txt"
    assert len(events) == 6


def test_error_after_edit_preview_is_not_suppressed():
    b, events = make_bridge()
    diffs = []
    b.on_file_diff = diffs.append
    args = {"path": "example.py", "old_str": "before", "new_str": "after"}
    for kind in ("tool_call", "tool_result"):
        b._handle_message(
            {"type": kind, "content": {"id": "edit", "name": "edit_file", "args": args, "result": "Error: no match"}}
        )
    assert diffs
    assert [e.state for e in events] == ["progress", "error"]
    assert "no match" in events[-1].summary


def test_legacy_and_sub_stream_do_not_print_a_green_error():
    bridge, _ = make_bridge()
    lines, side = [], []
    bridge.on_tool_event = None
    bridge.on_line = lines.append
    bridge.on_side_chunk = lambda *args: side.append(args)
    for is_sub in (True, False):
        bridge._handle_message(
            {
                "type": "tool_result",
                "content": {"name": "read_file", "id": "test", "sub_agent": is_sub, "result": "Error: access denied"},
            }
        )
    assert len(lines) == len(side) == 1
    assert "✗" in lines[0] and "✗" in side[0][3]


def test_live_buffers_are_bounded_and_keep_active_commands():
    hub = SideStreamHub()
    hub.append("ongoing", "第一", kind="shell", title="长任务")
    for i in range(80):
        hub.append(str(i), str(i))
        hub.mark_done(str(i))
    hub.append("ongoing", "行\n", kind="shell", title="Shell")
    assert len(hub.streams) <= 32
    assert hub.get("ongoing").dump() == "第一行"
    assert hub.get("ongoing").title == "长任务"


def test_session_receipt_rejects_wrong_request_and_keeps_filtered_frames():
    b, events = make_bridge()
    wire = []

    def send(encoded):
        frame = json.loads(encoded)
        wire.append(frame)
        if frame.get("command") != "open_cli_session":
            return
        for req, sid in (("different", "other"), (frame["data"]["request_id"], "mine")):
            b._handle_message(
                {
                    "type": "info",
                    "sid": sid,
                    "content": {"event": "cli_session_opened", "request_id": req, "session_id": sid},
                }
            )
            if sid == "other":
                assert not b._session_ready.is_set()

    b._ws = SimpleNamespace(send=send)
    assert b.open_cli_session(0.1) == "mine"
    b.send_chat("中文")
    b.send_command("stop_task", {"all": True})
    assert wire[-2] == {"type": "chat", "content": "中文", "session_id": "mine"}
    assert wire[-1]["data"] == {"session_id": "mine"}
    b._handle_message({"type": "current_session", "content": {"id": "web"}})
    b._handle_message({"type": "tool_call", "sid": "web", "content": {"id": "a", "name": "wrong"}})
    b._handle_message({"type": "tool_call", "data": {"sid": "mine", "data": {"id": "b", "name": "correct"}}})
    assert [e.name for e in events] == ["correct"]
    b.watch_session("other")
    b.send_chat("切换")
    assert wire[-1]["session_id"] == "other"


def test_session_receipt_timeout_never_sends_chat_to_unknown_pane():
    b, _ = make_bridge()
    wire = []
    b._ws = SimpleNamespace(send=wire.append)
    with pytest.raises(AgentWsError, match="unconfirmed"):
        b.open_cli_session(timeout=0)
    assert len(wire) == 1
    assert not b._session_request
    assert not b.session_id


def test_only_same_session_completion_releases_next_turn_and_renders_end_task():
    b, _ = make_bridge()
    lines = []
    b.on_line = lines.append
    b.session_id = "one"
    b.turn_reset()
    b._handle_message({"type": "turn_start", "sid": "one", "content": 0})
    b._handle_message({"type": "message", "sid": "one", "content": "中间回复"})
    b._handle_message({"type": "message", "sid": "two", "content": "别的会话"})
    b._handle_message({"type": "turn_elapsed", "sid": "two"})
    b._handle_message({"type": "to_user_end_task", "sid": "one", "content": "最终报告"})
    assert not b.wait_turn(timeout=0)
    assert lines == ["中间回复", "最终报告"]
    b._handle_message({"type": "turn_elapsed", "sid": "one"})
    assert b.wait_turn(timeout=0)
    b.turn_reset()
    b._handle_message({"type": "response", "content": "兼容旧版"})
    assert b.wait_turn(timeout=0)


def test_malformed_exit_codes_do_not_kill_reader_and_input_values_are_hidden():
    event = tool_event({"name": "Shell", "result": {"return_code": "2" * 6000, "data": "找不到文件"}}, result=True)
    assert event.state == "error" and "找不到文件" in event.summary and len(event.summary) < 50
    for name, key in (("browser__browser_type", "text"), ("playwright__browser_fill_form", "fields")):
        ev = tool_event({"name": name, "args": {"ref": "e2", key: "敏感输入"}})
        assert "敏感输入" not in repr(ev) and ev.target == "e2"


def test_isolated_bridge_ignores_pre_handshake_traffic_and_delayed_disconnect():
    b = AgentBridge(SimpleNamespace(), "demo", require_session=True)
    frames, lines = [], []
    b.on_line = lines.append
    b._ws = SimpleNamespace(send=frames.append)
    b._handle_message({"type": "message", "sid": "web", "content": "别的聊天"})
    with pytest.raises(AgentWsError, match="confirmed"):
        b.send_chat("不应发送")
    with pytest.raises(AgentWsError, match="confirmed"):
        b.send_command("stop_task", {"all": True})
    assert not frames and not lines and not b.wait_turn(0)
    b.watch_session("new")
    b.turn_reset()
    b._recv_loop(iter([]))
    assert not b.wait_turn(0) and not b.turn_error


def test_isolated_turn_rejects_delayed_stop_and_handles_agent_crash():
    b = AgentBridge(SimpleNamespace(), "demo", require_session=True)
    b.session_id = "terminal"
    lines = []
    b.on_line = lines.append

    def frame(kind, rid, **payload):
        b._handle_message({"type": kind, "sid": "terminal", "round_id": rid, "content": payload})

    frame("turn_start", 5, started_ms=111)
    b.turn_done()
    b.turn_reset()
    frame("turn_elapsed", 5, started_ms=111)
    frame("turn_cancelled", 5, reason="user_stop")
    assert not b.wait_turn(0)
    frame("turn_start", 6, started_ms=222)
    frame("turn_cancelled", 5, reason="user_stop")
    frame("turn_elapsed", 0, started_ms=111)
    b._handle_message({"type": "message", "content": "没有会话的广播"})
    b._handle_message({"type": "message", "content": {"sid": "web", "text": "有会话的广播"}})
    b._handle_message({"type": "turn_elapsed", "content": {}})
    assert not b.wait_turn(0) and not lines
    frame("turn_cancelled", 0, reason="agent_crash")
    assert b.wait_turn(0) and b.turn_error == "agent_crash"


def test_shell_detail_keeps_lines_and_end_of_long_build_logs():
    log = "开始\n" + "输出行\n" * 6000 + "token=ignored-private-value\n失败位置 line 81"
    body = {"return_code": 7, "data": log, "stderr": "请检查环境变量", "status": "error"}
    event = tool_event({"name": "run_session_job", "result": json.dumps(body)}, result=True)
    assert event.detail.startswith("开始\n") and len(event.detail) <= 12000
    assert "失败位置 line 81\n请检查环境变量" in event.detail
    assert "\n…\n" in event.detail and "ignored-private-value" not in repr(event)
    assert event.state == "error" and "exit 7" in event.summary


def test_live_output_caps_unbroken_lines_and_total_characters():
    hub = SideStreamHub()
    for _ in range(12):
        hub.append("x", "a" * 20000)
        hub.append("x", "b" * 30000 + "\n")
    hub.append("x", "最后一行")
    stream = hub.get("x")
    assert stream.dump().endswith("…\n最后一行")
    assert max(map(len, stream.lines)) <= 16384
    assert sum(map(len, stream.lines)) <= 131072


def test_ui_outcome_survives_result_truncation_and_excludes_images():
    from opensquad._runner._result_formatter import result_for_ui

    body, meta = result_for_ui({"status": "failed", "exit_code": 8, "data": "x" * 5000}, "cut", 12)
    assert body == "cut" and meta == {"status": "failed", "exit_code": 8}
    ev = tool_event({"name": "Shell", "outcome": meta, "result": body}, result=True)
    assert ev.state == "error" and "exit 8" in ev.summary
    body, meta = result_for_ui(
        {"__mcp_multimodal__": True, "images": [{"data": "test-image"}], "text": "a shot"}, "a shot", None
    )
    assert body == "a shot" and not meta
