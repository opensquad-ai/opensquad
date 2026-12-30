"""Real Textual input, layout and worker regressions. No running gateway required."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from textual import events

from opensquad.cli.commands.chat_cmd import AgentBridge
from opensquad.cli.media import PendingMedia
from opensquad.cli.tui import app as app_module
from opensquad.cli.tui import i18n, input_history, themes
from opensquad.cli.tui.app import OpenSquadApp
from opensquad.cli.tui.chat_input import ChatInput
from opensquad.cli.tui.tool_feedback import tool_event
from opensquad.cli.tui.win_ime_patch import _ConsoleDecoder, _key_text


@pytest.fixture
def local_profile(tmp_path, monkeypatch):
    for env in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(env, str(tmp_path))
    monkeypatch.setattr(themes, "THEME_PREF_PATH", tmp_path / "theme.json")
    monkeypatch.setattr(i18n, "LOCALE_PREF_PATH", tmp_path / "lang.json")
    monkeypatch.setattr(i18n, "_current", "zh")
    i18n.save_locale("zh")
    monkeypatch.setattr(app_module, "remember_agent", lambda _: None)
    return tmp_path


@pytest.fixture
async def terminal(local_profile):
    app = OpenSquadApp(client=SimpleNamespace(token="", gateway_url="http://127.0.0.1:1"), agent=None, no_start=True)
    async with app.run_test(size=(80, 26)) as pilot:
        await pilot.pause()
        app.client.token = "test"
        app.agent = "demo"
        yield app, pilot, app.query_one("#chat-input", ChatInput)


def log_text(app, selector="#chat-log"):
    return "\n".join(line.text.rstrip() for line in app.query_one(selector).lines)


async def eventually(check):
    async with asyncio.timeout(8):
        while not check():
            await asyncio.sleep(0.01)


def test_win32_input_units_keep_ime_commits_and_split_surrogates():
    def key(char, down=True, repeat=1, state=0x20):
        return SimpleNamespace(
            bKeyDown=down,
            wRepeatCount=repeat,
            wVirtualKeyCode=0,
            dwControlKeyState=state,
            uChar=SimpleNamespace(UnicodeChar=char),
        )

    assert _key_text(key("中")) == "中"
    assert _key_text(key("文", False)) == ""
    assert _key_text(key("\0")) == ""
    assert _key_text(key("好", repeat=3)) == "好好好"
    assert _key_text(key("\r", state=0x10)) == "\n"
    decoder = _ConsoleDecoder()
    assert decoder.feed("选择\ud83d") == "选择"
    assert decoder.feed("\ude80中文") == "🚀中文"
    assert decoder.feed("\ud800A") == "�A"


def test_multiline_history_roundtrip_legacy_records_and_limit(tmp_path):
    path = tmp_path / "history"
    path.write_text("旧记录\n/agent demo\n", encoding="utf-8")
    values = input_history.read_history(str(path))
    assert values == ["旧记录", "/agent demo"]
    values.extend(["  第一行\n\n  第二行", "@opensquad-json test", "一行\\n文字"])
    input_history.write_history(str(path), values)
    assert input_history.read_history(str(path)) == values
    input_history.write_history(str(path), [str(i) for i in range(509)])
    restored = input_history.read_history(str(path))
    assert len(restored) == 500 and restored[0] == "9"


def test_open_terminals_do_not_overwrite_each_others_history(local_profile):
    def create():
        return OpenSquadApp(
            client=SimpleNamespace(token="", gateway_url="http://127.0.0.1:1"), agent=None, no_start=True
        )

    first, second = create(), create()
    first._push_input_history("窗口一")
    second._push_input_history("窗口二\n  新内容")
    first._push_input_history("继续")
    assert first._input_history == ["窗口一", "继续"]
    assert second._input_history == ["窗口二\n  新内容"]
    assert create()._input_history == ["窗口一", "窗口二\n  新内容", "继续"]


def test_slow_history_storage_does_not_block_the_editor_and_flushes_in_order(local_profile, monkeypatch):
    import threading

    began, resume = threading.Event(), threading.Event()
    append = input_history.append_history
    main = threading.current_thread()

    def slow_append(path, text):
        assert threading.current_thread() != main
        began.set()
        assert resume.wait(3)
        append(path, text)

    app = OpenSquadApp(client=SimpleNamespace(token="", gateway_url="http://127.0.0.1:1"), agent=None, no_start=True)
    monkeypatch.setattr(input_history, "append_history", slow_append)
    try:
        app._push_input_history("较慢的第一条")
        assert began.wait(3)
        app._push_input_history("第二条")
        assert app._input_history == ["较慢的第一条", "第二条"]
    finally:
        resume.set()
    assert input_history.read_history(app._input_history_path()) == app._input_history


def test_history_unreadable_or_read_only_does_not_destroy_previous_messages(tmp_path, monkeypatch):
    path = tmp_path / "history"
    path.write_text("原始消息\n", encoding="utf-8")

    def unreadable(_):
        raise PermissionError

    monkeypatch.setattr(input_history, "_read_history", unreadable)
    input_history.append_history(str(path), "新内容")
    assert path.read_text(encoding="utf-8") == "原始消息\n"
    input_history.append_history(str(path / "not-a-directory"), "保留本地输入")


async def test_ime_enter_never_sends_later_commit_or_duplicate(terminal, monkeypatch):
    app, pilot, w = terminal
    monkeypatch.setattr(app_module, "sys", SimpleNamespace(platform="win32"))
    sent = []
    app._send_solo = sent.append
    for initial in ("", "请说"):
        w.value = initial
        app.on_submit(ChatInput.Submitted(w))
        w.insert_at_cursor("你好")
        await pilot.pause(0.16)
        assert w.value == initial + "你好"
        assert not sent
    app.on_submit(ChatInput.Submitted(w))
    app.on_submit(ChatInput.Submitted(w))
    await pilot.pause(0.16)
    assert [item.line for item in sent] == ["请说你好"]
    assert w.value == "" and not app._send_queue


async def test_paste_edit_send_once_and_recall_multiline(terminal):
    app, pilot, w = terminal
    sent = []
    app._send_solo = sent.append
    source = "/tmp/中文目录\r\n    值 = 1\r\n\r\n    print(值)"
    app.post_message(events.Paste(source))
    await pilot.pause(0.12)
    assert w.value == source.replace("\r\n", "\n")
    assert not sent and not app._slash_items
    assert w.size.height == 4
    await pilot.press("ctrl+j", "你", "好", "shift+enter", "X")
    expected = source.replace("\r\n", "\n") + "\n你好\nX"
    assert w.text == expected
    await pilot.press("enter")
    await eventually(lambda: sent)
    assert len(sent) == 1 and sent[0].line == expected
    assert w.value == ""
    app._load_input_history()
    assert app._input_history == [expected]
    w.value = "下一条"
    await pilot.press("up")
    assert w.value == expected
    await pilot.press("up")
    assert w.cursor_location[0] == 4
    await pilot.press("down", "down")
    assert w.value == "下一条"


async def test_wrapping_and_history_boundaries_on_small_terminal(terminal):
    app, pilot, w = terminal
    app._push_input_history("历史")
    await pilot.resize_terminal(44, 15)
    w.value = "测试" * 80 + "最终行"
    await pilot.pause(0.16)
    assert 1 <= w.size.height <= 3
    assert w.scroll_offset.y > 0
    await pilot.press("up")
    assert w.value.endswith("最终行") and not w.at_history_boundary(previous=False)
    app.log_line(w.value, style="user")
    await pilot.pause()
    assert "最终行" in log_text(app).replace("\n", "").replace("│", "").replace(" ", "")
    await pilot.resize_terminal(100, 32)
    await pilot.pause()
    assert w.size.height >= 4
    assert w.value.endswith("最终行")


async def test_slash_keyboard_and_masked_capture_are_separate(terminal):
    app, pilot, w = terminal
    commands = []
    app._handle_slash = commands.append
    await pilot.press("slash", "h", "e", "l", "tab")
    assert w.value == "/help " and not commands
    await pilot.press("enter")
    await eventually(lambda: commands)
    assert commands == ["/help"]
    for mode in ("key", "password"):
        if mode == "key":
            app._nav_provider_ask_key({"id": "local"})
        else:
            app._start_login("user@example.invalid")
        w.post_message(events.Paste("/private-value中文"))
        await pilot.pause(0.10)
        assert w.password and w.value == "/private-value中文"
        assert not app._slash_items and not w.suggestion
        assert "private-value" not in "".join(row.text for row in app.screen._compositor.render_strips())
        await pilot.press("up", "escape", "ctrl+z")
        assert not w.password and not w.value
        assert app._input_history == ["/help"]


async def test_parallel_results_in_reverse_order_remain_correct_after_ctrl_o(terminal):
    app, pilot, w = terminal
    app.begin_wait("连接中")

    def emit(key, target, result=None):
        event = tool_event(
            {"name": "read_file", "id": key, "args": {"path": target}, "result": result}, result=result is not None
        )
        app._on_tool_event(event)

    emit("a", "甲")
    emit("b", "乙")
    await pilot.pause()
    assert len(app._open_tools) == 2
    assert "2 个工具执行中" in str(app.query_one("#wait-banner").content)
    emit("b", "乙", "乙的结果")
    assert len(app._open_tools) == 1
    # An unrelated result with the same label cannot claim the open id.
    emit("unmatched", "其他", "不相关")
    assert list(app._open_tools) == ["id:a"]
    emit("a", "甲", "Error: 文件不存在 " + "长" * 100)
    assert not app._open_tools
    for _ in range(3):
        collapsed = log_text(app)
        assert "文件不存在" in collapsed and "乙的结果" not in collapsed
        assert collapsed.count("read_file") == 3
        await pilot.press("ctrl+o")
        expanded = log_text(app)
        assert expanded.index("甲") < expanded.index("乙") < expanded.index("其他")
        assert expanded.count("乙的结果") == 1 and expanded.count("不相关") == 1
        assert expanded.count("read_file") == 3
        await pilot.press("ctrl+o")
    app.end_wait()


async def test_live_output_is_literal_and_background_reply_has_normal_width(terminal):
    app, pilot, _ = terminal
    app._on_side_chunk("job:test", "shell", "单测", "[ok] file[a]\nAuthorization: Bearer verysecret\n", fresh=True)
    await pilot.press("ctrl+x")
    await pilot.pause()
    output = log_text(app, "#live-side")
    assert "[ok] file[a]" in output and "verysecret" not in output
    app.log_line("实时输出期间收到的回复", style="agent")
    await pilot.press("escape")
    assert "实时输出期间收到的回复" in log_text(app)


async def test_failed_attachment_restores_draft_without_partial_send(terminal, monkeypatch):
    app, pilot, w = terminal
    wire = []
    app.bridge = AgentBridge(app.client, "demo")
    app.bridge._ws = SimpleNamespace(send=wire.append, close=lambda: None)

    def broken(*_args):
        raise OSError("upload unavailable")

    monkeypatch.setattr(app_module, "upload_for_agent", broken)
    item = PendingMedia("does-not-exist", "image.png")
    app.pending_media = [item]
    app.pending_skill = {"dir": "create"}
    w.value = "请检查图片"
    await pilot.press("ctrl+enter")
    await eventually(lambda: "已恢复草稿" in log_text(app))
    assert not wire and not app._sending
    assert w.value == "请检查图片" and app.pending_media == [item] and app.pending_skill == {"dir": "create"}


async def test_failed_send_preserves_new_draft_and_queues_only_unsent(terminal):
    app, pilot, w = terminal
    b = app.bridge = AgentBridge(app.client, "demo")
    wire = []

    def send(data):
        wire.append(json.loads(data))
        b.turn_done()

    b._ws = SimpleNamespace(send=send, close=lambda: None)
    w.value = "正在编辑"
    old = app_module.PendingTurn("第一条", [], {"dir": "skill"})
    app._send_queue.append(app_module.PendingTurn("第二条", [], None))
    app._finish_send(old, sent=False, completed=False)
    assert w.value == "正在编辑" and app._queue_paused and len(app._send_queue) == 2
    await pilot.press("ctrl+r")
    await eventually(lambda: len(wire) == 2 and not app._sending)
    assert [x["content"] for x in wire] == ["<user_send_skill>skill</user_send_skill>\n\n第一条", "第二条"]
    assert w.value == "正在编辑"
    app._finish_send(old, sent=True, completed=False)
    assert not app._send_queue and w.value == "正在编辑"


async def test_timeout_never_resubmits_inflight_prompt(terminal):
    app, pilot, w = terminal
    b = app.bridge = AgentBridge(app.client, "demo")
    wire = []
    b._ws = SimpleNamespace(send=wire.append, close=lambda: None)
    b.wait_turn = lambda **_: False
    w.value = "只处理一次"
    await pilot.press("ctrl+enter")
    await eventually(lambda: "等待回复超时" in log_text(app) and not app._sending)
    assert not w.value and not app._send_queue and len(wire) == 1


async def test_open_code_over_local_socket_queues_at_boot_and_stops_own_session(local_profile, monkeypatch):
    """Real Textual worker + WebSocket + adapter. The local peer simulates model output."""
    try:
        from websockets.asyncio.server import serve
    except ImportError:  # websockets 12
        from websockets.server import serve

    from opensquad import session_manager
    from opensquad.gateway_adapter import GatewayAdapter
    from opensquad.sdk import BaseAgent
    from opensquad.session_manager import SessionManager

    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    sm = SessionManager(str(local_profile / "sessions"), str(local_profile / "history"))
    monkeypatch.setattr(session_manager, "get_session_manager", lambda: sm)
    original = sm.get_focused_session_id()
    opening = asyncio.Event()
    permit = asyncio.Event()
    finish = asyncio.Event()
    chats, stops, folders = [], [], []

    async def peer(ws):
        adapter = SimpleNamespace(_user_id_by_sid={}, ws=ws, connected=True, _send_seq=0)
        adapter.send_response_to_user = BaseAgent.send_response_to_user.__get__(adapter)

        async def send(kind, payload, sid):
            await ws.send(json.dumps({"type": kind, "content": payload, "sid": sid}, ensure_ascii=False))

        await send("connected", {}, "web")
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("command") == "open_cli_session":
                opening.set()
                await asyncio.wait_for(permit.wait(), timeout=8)
                await GatewayAdapter._handle_command(adapter, {"user_id": "local", **msg})
            if msg.get("command") == "stop_task":
                stops.append(msg["data"])
            if msg["type"] != "chat":
                continue
            sid = msg["session_id"]
            chats.append(msg)
            await send("turn_start", {"turn": len(chats)}, sid)
            if len(chats) == 1:
                await send("tool_call", {"id": "call1", "name": "read_file", "args": {"path": "名字.py"}}, sid)
                await send("message", "来自别的会话", "web")
                await send("turn_elapsed", {}, "web")
                await send("message", "处理中", sid)
                await asyncio.wait_for(finish.wait(), timeout=8)
                await send("tool_result", {"id": "call1", "name": "read_file", "result": "Error: file not found"}, sid)
                await send("to_user_end_task", "第一轮完成", sid)
                await send("turn_elapsed", {}, sid)
            elif len(chats) == 2:
                await send("stream", "第二轮", sid)
                await send("message", "第二轮完成", sid)
                await send("turn_elapsed", {}, sid)
            elif len(chats) == 3:
                await send("tool_call", {"id": "call3", "name": "check"}, sid)
            else:
                await ws.close()

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = SimpleNamespace(
            token="fake",
            gateway_url=f"http://127.0.0.1:{port}",
            ai_ws_url=lambda _: f"ws://127.0.0.1:{port}/",
            admin_get=lambda _: {"agents": [{"dir_name": "demo", "ready": True}]},
            admin_put=lambda path, data: folders.append((path, data)) or {"status": "success", **data},
        )
        app = OpenSquadApp(client=client, agent="demo", no_start=True)
        async with app.run_test(size=(88, 28)) as pilot:
            w = app.query_one("#chat-input", ChatInput)
            await eventually(opening.is_set)
            w.post_message(events.Paste("第一条\r\n    中文"))
            await pilot.pause()
            await pilot.press("ctrl+enter")
            await eventually(lambda: len(app._send_queue) == 1)
            permit.set()
            await eventually(lambda: "id:call1" in app._open_tools)
            assert sm.get_focused_session_id() == original
            sid = app.bridge.session_id
            assert sid and sid != original and folders[0][1]["session_id"] == sid
            w.value = "第二条"
            await pilot.press("ctrl+enter")
            await eventually(lambda: len(app._send_queue) == 1)
            assert len(chats) == 1 and "来自别的会话" not in log_text(app)
            finish.set()
            await eventually(lambda: len(chats) == 2 and not app._sending)
            transcript = log_text(app)
            assert transcript.count("第一轮完成") == transcript.count("第二轮完成") == 1
            assert "file not found" in transcript
            assert [msg["content"] for msg in chats] == ["第一条\n    中文", "第二条"]
            w.value = "停止任务"
            await pilot.press("ctrl+enter")
            await eventually(lambda: "id:call3" in app._open_tools)
            await pilot.press("ctrl+c")
            await eventually(lambda: stops and not app._sending)
            assert stops == [{"session_id": sid}]
            assert "已停止" in log_text(app)
            w.value = "断线"
            await pilot.press("ctrl+enter")
            await eventually(lambda: len(chats) == 4 and not app._sending)
            assert "未能确认回复" in log_text(app)
            assert {msg["session_id"] for msg in chats} == {sid}
            assert not app._send_queue


async def test_approval_does_not_consume_enter_or_replace_chinese_draft(terminal, monkeypatch):
    app, pilot, w = terminal
    monkeypatch.setattr(app_module, "sys", SimpleNamespace(platform="win32"))
    confirmed = []
    app._decision_confirm = lambda: confirmed.append(app._decision.id)
    w.value = "继续整理\n    上次的修改"
    delayed = ChatInput.Submitted(w)
    app.on_submit(delayed)
    app._on_bridge_decision("mode_switch_approval", {"id": "approval", "from_mode": "plan", "to_mode": "build"})
    assert app._decision and not w.value
    app.on_submit(delayed)
    await pilot.pause(0.16)
    assert not confirmed and not app._sending
    for invalid in ("未确认", "0", "⁴", "9" * 4600):
        w.value = invalid
        app.on_submit(ChatInput.Submitted(w, explicit=True))
        assert not confirmed and w.value == invalid
    w.value = "2"
    app.on_submit(ChatInput.Submitted(w, explicit=True))
    assert confirmed == ["approval"] and app._decision.index == 1
    app._clear_decision_by_id("approval")
    assert w.value == "继续整理\n    上次的修改"
    assert not app._decision


async def test_decisions_wait_until_password_capture_is_gone(terminal):
    app, pilot, w = terminal
    app._start_login("demo@example.invalid")
    w.value = "private-password"
    app._on_bridge_decision("mode_switch_approval", {"id": "approval", "from_mode": "plan", "to_mode": "build"})
    assert not app._decision and len(app._decision_queue) == 1
    assert w.password and w.value == "private-password"
    await pilot.press("escape")
    assert not w.password and not w.value and app._decision
    app._clear_decision_by_id("approval")
    await pilot.press("ctrl+z")
    assert not w.value and "private-password" not in log_text(app)


async def test_session_switch_resets_live_output_and_highlights_only_cli(terminal):
    from opensquad.cli.tui.nav_menus import build_session_menu

    app, pilot, w = terminal
    app._on_side_chunk("shell:s1", "shell", "上次运行", "上次运行的私有数据")
    await pilot.press("ctrl+x")
    assert app._live_side_open
    w.value = "保留新草稿"
    app._render_switched_session("new", "切换验收", {"messages": [{"role": "assistant", "content": "历史数据"}]})
    await pilot.pause()
    assert not app._live_side_open and not app._side_hub.list_keys()
    assert w.value == "保留新草稿" and "历史数据" in log_text(app)
    assert "上次运行" not in log_text(app, "#live-side")
    _, items = build_session_menu([{"id": "web", "current": True}, {"id": "new"}], "new", "demo")
    assert [item.mark for item in items] == [" ", "*"]


async def test_paused_queue_survives_ctrl_c_and_ctrl_r_still_works(terminal):
    app, pilot, _ = terminal
    app.bridge = AgentBridge(app.client, "demo")
    app.bridge.session_id = "cli"
    wire = []
    app.bridge._ws = SimpleNamespace(send=wire.append, close=lambda: None)
    app._send_queue.append(app_module.PendingTurn("暂停的消息", [], None))
    app._pause_send_queue()
    sent = []
    app._send_solo = sent.append
    await pilot.press("ctrl+c")
    assert not wire and app._queue_paused and not app._hold_queue_after_stop
    await pilot.press("ctrl+r")
    await eventually(lambda: len(sent) == 1)
    assert sent[0].line == "暂停的消息" and not app._queue_paused


async def test_failed_agent_switch_cannot_route_to_old_socket(terminal):
    app, pilot, w = terminal
    app.bridge = AgentBridge(app.client, "demo")
    app._session_current_id = app.bridge.session_id = "old-session"
    app.client.admin_get = lambda _: {"agents": [{"dir_name": "demo", "ready": True}]}
    wire = []
    app.bridge._ws = SimpleNamespace(send=wire.append, close=lambda: None)
    app._bootstrap_agent("missing")
    await eventually(lambda: not app._booting)
    assert app.bridge is None and not app._session_current_id
    w.value = "只发给新智能体"
    await pilot.press("ctrl+enter")
    await eventually(lambda: "已恢复草稿" in log_text(app))
    assert not wire and w.value == "只发给新智能体"


def test_ui_language_uses_saved_choice_before_chinese_system_default(tmp_path, monkeypatch):
    monkeypatch.setattr(i18n, "LOCALE_PREF_PATH", tmp_path / "pref.json")
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("Chinese (Simplified)_China", "936"))
    assert i18n.load_saved_locale() == "zh"
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    assert i18n.load_saved_locale() == "en"
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    assert i18n.load_saved_locale() == "zh"
    i18n.save_locale("en")
    assert i18n.load_saved_locale() == "en"


def test_console_paste_uses_one_edit_without_losing_cr_tabs_or_split_brackets():
    from textual._xterm_parser import XTermParser

    parser = XTermParser()
    decoder = _ConsoleDecoder()

    def batch(units, raw=True):
        return list(decoder.events(parser, units, text_only=raw))

    chunk = batch("中文\r\tprint(1)\r")
    assert len(chunk) == 1 and isinstance(chunk[0], events.Paste)
    assert chunk[0].text == "中文\r\tprint(1)\r"
    assert not batch("\n")
    assert not batch("\x1b[200~例")
    assert not batch("子\r\n\t长文本")
    bracketed = batch("末尾\x1b[201~")
    assert len(bracketed) == 1 and isinstance(bracketed[0], events.Paste)
    assert bracketed[0].text == "例子\r\n\t长文本末尾"
    assert [key.key for key in batch("a\r", raw=False)] == ["a", "enter"]
    assert [key.key for key in batch("\r")] == ["enter"]
    assert [key.key for key in batch("\x1b[A")] == ["up"]


@pytest.mark.parametrize("tail", ["\r", "\t", "\n"])
def test_raw_paste_ending_one_char_past_a_console_read_is_not_a_shortcut(tail):
    from textual._xterm_parser import XTermParser

    decoder, parser = _ConsoleDecoder(), XTermParser()
    for chunk in ("中" * 1024, "多行\r" + "文" * 1021, tail):
        batch = list(decoder.events(parser, chunk, text_only=True))
        assert len(batch) == 1 and isinstance(batch[0], events.Paste)
        assert batch[0].text == chunk
    decoder.reset_burst()
    assert [key.key for key in decoder.events(parser, "\r", text_only=True)] == ["enter"]


async def test_quiet_after_burst_paints_last_chunk_without_moving_reader(terminal):
    app, pilot, _ = terminal
    app._on_side_chunk("first", "shell", "任务", "".join(f"行{i}\n" for i in range(120)))
    await pilot.press("ctrl+x")
    await pilot.pause()
    side = app.query_one("#live-side")
    side.scroll_to(y=15, animate=False)
    await pilot.pause()
    assert side.scroll_y == 15
    for i in range(8):
        app._on_side_chunk("first", "shell", "任务", f"进度{i}\n")
    await eventually(lambda: "进度7" in log_text(app, "#live-side"))
    await pilot.pause()
    assert side.scroll_y == 15
    app._on_side_chunk("second", "shell", "其他任务", "另一个结果")
    app._on_side_done("first")
    await pilot.pause()
    assert side.scroll_y == 15 and app._live_side_key == "first"
    await pilot.press("up")
    assert "另一个结果" in log_text(app, "#live-side")
