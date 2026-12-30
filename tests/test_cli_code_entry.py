"""Command entry, non-interactive output and independent session behavior."""

from __future__ import annotations

import asyncio
import json
from argparse import Namespace
from types import SimpleNamespace

import pytest

from opensquad.cli import api_client, runtime_boot, tui
from opensquad.cli.commands import chat_cmd


def mock_auth(monkeypatch):
    client = SimpleNamespace(token="local", gateway_url="http://127.0.0.1:1")
    monkeypatch.setattr(api_client, "GatewayClient", lambda **kw: client)
    monkeypatch.setattr(runtime_boot.httpx.Client, "get", lambda *args, **kw: None)
    return client


def test_interactive_code_enters_editor_before_waiting_for_agent(monkeypatch):
    client = mock_auth(monkeypatch)
    called = []
    monkeypatch.setattr(runtime_boot, "ensure_auth", lambda c, interactive: called.append(interactive) or True)
    monkeypatch.setattr(runtime_boot, "ensure_agent", lambda *args, **kw: pytest.fail("blocking agent wait"))
    monkeypatch.setattr(tui, "run_tui", lambda **kw: called.append(kw))
    monkeypatch.setattr(tui.app, "_quiet_tui_loggers", lambda: None)
    runtime_boot.run_code(Namespace(no_start=True, agent="demo"))
    assert called == [True, dict(client=client, gateway=client.gateway_url, agent="demo", no_start=True)]


def test_code_message_has_no_stdin_prompt_and_routes_startup_logs_to_stderr(monkeypatch, capsys):
    mock_auth(monkeypatch)
    prompts = []
    monkeypatch.setattr(runtime_boot, "ensure_auth", lambda c, interactive: prompts.append(interactive) or True)
    monkeypatch.setattr(api_client, "remember_agent", lambda name: None)
    monkeypatch.setattr(runtime_boot, "ensure_agent", lambda c, preferred: print("boot progress") or preferred)
    monkeypatch.setattr(tui.app, "_quiet_tui_loggers", lambda: None)

    def emit(c, agent, message, *, isolated):
        assert isolated and agent == "demo" and message == "你好"
        print("回答")

    monkeypatch.setattr(chat_cmd, "_oneshot", emit)
    runtime_boot.run_code(Namespace(no_start=True, agent="demo", message="你好"))
    output = capsys.readouterr()
    assert prompts == [False] and output.out == "回答\n" and "boot progress" in output.err


def test_running_agent_can_finish_registering_without_restart(monkeypatch):
    ready = iter((False, True))
    client = SimpleNamespace(
        admin_get=lambda _: {"agents": [{"dir_name": "demo", "process_status": "running", "ready": next(ready)}]},
        admin_post=lambda *args: pytest.fail("restarted running agent"),
    )
    assert runtime_boot.ensure_agent(client, "demo", timeout=1) == "demo"


@pytest.mark.parametrize("fails", [False, True])
async def test_oneshot_waits_for_own_session_and_emits_each_token_once(monkeypatch, capsys, fails):
    try:
        from websockets.asyncio.server import serve
    except ImportError:
        from websockets.server import serve

    for env in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(env, "localhost,127.0.0.1")
    frames = []

    async def peer(ws):
        async def send(kind, payload, sid="cli"):
            await ws.send(json.dumps({"type": kind, "content": payload, "sid": sid}, ensure_ascii=False))

        await send("connected", {})
        await send("message", "其他客户端", "web")
        async for raw in ws:
            frame = json.loads(raw)
            frames.append(frame)
            if frame.get("command") == "open_cli_session":
                await send(
                    "info",
                    {"event": "cli_session_opened", "session_id": "cli", "request_id": frame["data"]["request_id"]},
                )
            elif frame["type"] == "chat":
                await send("turn_start", {"turn": 1, "started_ms": 42})
                await send("turn_elapsed", {}, "web")
                await asyncio.sleep(0.04)
                if fails:
                    await send("error", {"message": "请求未完成"})
                else:
                    await send("stream", "流式")
                    await send("stream", "中文")
                    await send("to_user_end_task", "流式中文结果")
                    await send("turn_elapsed", {"started_ms": 42, "ended_ms": 142})

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = SimpleNamespace(
            ai_ws_url=lambda _: f"ws://127.0.0.1:{port}",
            gateway_url=f"http://127.0.0.1:{port}",
            admin_put=lambda path, data: {"status": "success", **data},
        )

        def run():
            try:
                return chat_cmd._oneshot(client, "demo", "提问", isolated=True)
            except SystemExit as exc:
                return exc.code

        code = await asyncio.wait_for(asyncio.to_thread(run), timeout=10)
        output = capsys.readouterr()
    assert frames[-1] == {"type": "chat", "content": "提问", "session_id": "cli"}
    if fails:
        assert code == 1 and "请求未完成" in output.err and not output.out
    else:
        assert code is None and output.out == "流式中文结果\n"


def test_oneshot_timeout_exits_unsuccessfully_without_resending(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(chat_cmd.AgentBridge, "connect", lambda self: self.turn_done())
    monkeypatch.setattr(chat_cmd.AgentBridge, "send_chat", lambda self, prompt: sent.append(prompt))
    wait = chat_cmd.AgentBridge.wait_turn
    monkeypatch.setattr(chat_cmd.AgentBridge, "wait_turn", lambda self, timeout: wait(self, 0))
    with pytest.raises(SystemExit) as err:
        chat_cmd._oneshot(SimpleNamespace(), "demo", "只发一次")
    assert err.value.code == 1 and sent == ["只发一次"]
    assert "300s" in capsys.readouterr().err


@pytest.mark.parametrize("blank", ["", "  ", "\r\n"])
def test_empty_one_shot_never_turns_into_an_interactive_login(monkeypatch, capsys, blank):
    monkeypatch.setattr(runtime_boot, "_prepare_code", lambda *a: pytest.fail("booted an interactive terminal"))
    with pytest.raises(SystemExit) as error:
        runtime_boot.run_code(Namespace(message=blank))
    assert error.value.code == 2 and "-m" in capsys.readouterr().err


@pytest.mark.parametrize("endpoint", ["https://example.invalid", "http://localhost:9876", "http://127.0.0.1:9555/api"])
def test_other_gateway_never_starts_or_recycles_local_services(monkeypatch, endpoint):
    monkeypatch.setenv("PORT_GATEWAY", "9555")
    client = mock_auth(monkeypatch)
    monkeypatch.setattr(runtime_boot, "ensure_services", lambda **kw: pytest.fail("touched local services"))
    assert runtime_boot.prepare_code_session(gateway=endpoint, agent="test", skip_login=True, wait_for_agent=False) == (
        client,
        "test",
    )
    monkeypatch.setenv("OPENSQUAD_GATEWAY_URL", endpoint)
    assert not runtime_boot._uses_local_services(None)
    assert runtime_boot._uses_local_services("http://localhost:9555/")


def test_terminal_does_not_stop_another_installation(monkeypatch, capsys):
    monkeypatch.setenv("PORT_GATEWAY", "19055")
    monkeypatch.setenv("PORT_LAUNCHER", "19060")
    monkeypatch.setattr(runtime_boot, "_port_open", lambda host, port: True)
    monkeypatch.setattr(runtime_boot, "_frozen_backend_exe", lambda: None)
    monkeypatch.setattr(runtime_boot, "_pid_on_port", lambda port: 42)
    monkeypatch.setattr(
        runtime_boot, "_proc_ident", lambda pid: {"exe": "python", "cmdline": ["python", "other/run.py"]}
    )
    monkeypatch.setattr(runtime_boot, "_recycle_running_stack", lambda *a, **kw: pytest.fail("stopped another stack"))
    with pytest.raises(SystemExit) as error:
        runtime_boot.prepare_code_session(gateway="http://127.0.0.1:19055")
    assert error.value.code == 1 and "--no-start" in capsys.readouterr().err


@pytest.mark.parametrize("running_gateway", [False, True])
def test_terminal_boot_uses_the_current_package_and_only_starts_missing_services(
    monkeypatch, tmp_path, running_gateway
):
    import os
    import sys
    from pathlib import Path

    from opensquad import workspace_utils
    from opensquad.cli.commands import start_cmd
    from opensquad.system_config import syscfg

    root = tmp_path / "site-packages"
    package = root / "opensquad"
    gateway = package / "gateway" / "backend" / "run.py"
    launcher = package / "launcher_main.py"
    registry = package / "gateway" / "plugin_registry" / "main.py"
    for path in (gateway, launcher, registry):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
    workspace = tmp_path / "工作区"
    workspace.mkdir()
    for key in ("OPENSQUAD_WORKSPACE", "OPENSQUAD_USER_DATA", "PYTHONUTF8", "PYTHONPATH"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    monkeypatch.setenv("PORT_GATEWAY", "19055")
    monkeypatch.setenv("PORT_LAUNCHER", "19060")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(workspace_utils, "bootstrap_workspace", lambda: str(workspace))
    monkeypatch.setattr(syscfg, "set_workspace", lambda *_: None)
    monkeypatch.setattr(start_cmd, "_package_dir", lambda: str(package))
    monkeypatch.setattr(start_cmd, "_setup_local_mode", lambda *_: pytest.fail("rewrote workspace configuration"))
    monkeypatch.setattr(runtime_boot, "_frozen_backend_exe", lambda: None)
    monkeypatch.setattr(runtime_boot, "_port_open", lambda host, port: running_gateway and port == 19055)
    monkeypatch.setattr(runtime_boot, "_pid_on_port", lambda port: 42 if port == 19055 else None)
    monkeypatch.setattr(
        runtime_boot, "_proc_ident", lambda pid: {"exe": sys.executable, "cmdline": [sys.executable, str(gateway)]}
    )
    monkeypatch.setattr(runtime_boot, "_wait_port", lambda *a, **kw: True)
    monkeypatch.setattr(runtime_boot, "_wait_gateway_lite", lambda base: base == "http://127.0.0.1:19055")
    monkeypatch.setattr(runtime_boot, "_recycle_running_stack", lambda *a, **kw: pytest.fail("stopped running peer"))
    monkeypatch.setattr(runtime_boot.time, "sleep", lambda _: None)
    launched = []

    def spawn(args, *, cwd, **kw):
        script = Path(args[1])
        assert script.is_file() and Path(cwd) in (root, script.parent)
        assert os.environ["PYTHONPATH"].split(os.pathsep)[0] == str(root)
        assert os.environ["PYTHONUTF8"] == "1"
        if script == gateway:
            assert kw["env"]["OPENSQUAD_PORT"] == "19055"
        if script == launcher:
            assert args[-2:] == ["--mgmt-port", "19060"]
        launched.append(script)
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(runtime_boot.subprocess, "Popen", spawn)
    assert runtime_boot.ensure_services(terminal=True)
    assert launched == ([registry, launcher] if running_gateway else [gateway, registry, launcher])


def test_code_uses_matching_sources_when_previous_desktop_build_is_stale(monkeypatch, tmp_path):
    import os
    import time

    bundle = tmp_path / "run.exe"
    bundle.touch()
    monkeypatch.setattr(runtime_boot, "_frozen_backend_exe", lambda: str(bundle))
    monkeypatch.delenv("OPENSQUAD_SOURCE_MODE", raising=False)
    os.utime(bundle, (1, 1))
    assert runtime_boot._select_backend(terminal=True) is None
    assert runtime_boot._select_backend(terminal=False) == str(bundle)
    monkeypatch.setenv("OPENSQUAD_SOURCE_MODE", "0")
    assert runtime_boot._select_backend(terminal=True) == str(bundle)
    monkeypatch.delenv("OPENSQUAD_SOURCE_MODE")
    new_time = time.time() + 3600
    os.utime(bundle, (new_time, new_time))
    assert runtime_boot._select_backend(terminal=True) == str(bundle)
