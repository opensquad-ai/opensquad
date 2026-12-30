"""Exercise the production gateway dispatch loops without connecting a live agent."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import WebSocketDisconnect


class Peer:
    def __init__(self, *frames):
        self.incoming = iter(frames)
        self.received = []

    async def receive_json(self):
        frame = next(self.incoming, None)
        if frame is None:
            raise WebSocketDisconnect()
        return frame

    async def send_json(self, frame):
        self.received.append(frame)


async def test_terminal_conversation_never_enters_web_fallback_history(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/opensquad/gateway/backend"))
    from app.ai_web import websocket as gw
    from app.ai_web.sessions import GatewaySessionCache

    registry = SimpleNamespace(
        get_agent=lambda _: SimpleNamespace(status="online"),
        send_to_agent=AsyncMock(return_value=True),
        increment_today_chats=Mock(),
        set_session_busy=Mock(),
    )
    cache = GatewaySessionCache()
    handler = gw.UserWebSocketHandler()
    agent = gw.AgentWebSocketHandler()
    monkeypatch.setattr(agent, "_unregister_agent", AsyncMock())
    monkeypatch.setattr(gw, "registry", registry)
    monkeypatch.setattr(gw, "gateway_session_cache", cache)
    monkeypatch.setattr(gw, "user_handler", handler)
    monkeypatch.setattr(gw, "_agent_current_session_id", {"demo": "web"})
    multiline = "    第一行\n    第二行"
    cli = Peer(
        {"type": "command", "command": "open_cli_session", "data": {"request_id": "request"}},
        {"type": "chat", "content": multiline, "session_id": "cli"},
    )
    web = Peer({"type": "chat", "content": "Web 消息", "session_id": "web"})
    other = Peer()
    handler.user_connections = {"user:demo": [cli, web], "another:demo": [other]}
    await handler._user_message_loop("user", "demo", cli)
    await handler._user_message_loop("user", "demo", web)
    forwarded = [call.args[1] for call in registry.send_to_agent.await_args_list]
    assert forwarded[0]["command"] == "open_cli_session" and forwarded[0]["user_id"] == "user"
    assert forwarded[1]["content"] == multiline and forwarded[1]["session_id"] == "cli"
    assert forwarded[2]["session_id"] == "web"
    receipt = {
        "type": "info",
        "user_id": "user",
        "sid": "cli",
        "content": {"event": "cli_session_opened", "session_id": "cli", "request_id": "request"},
    }
    await agent._agent_message_loop(
        "demo",
        Peer(
            receipt,
            {"type": "to_user_end_task", "user_id": "user", "sid": "cli", "content": "终端回复"},
            {"type": "message", "user_id": "user", "sid": "web", "content": "Web 回复"},
        ),
    )
    assert receipt in cli.received and receipt not in other.received
    assert any(f.get("content") == "终端回复" and f.get("sid") == "cli" for f in cli.received)
    assert gw._agent_current_session_id["demo"] == "web"
    assert [m["content"] for m in cache.get_history("user", "demo")] == ["Web 消息", "Web 回复"]
    assert not gw._belongs_to_focused_history("unknown", "cli")
    assert gw._belongs_to_focused_history("unknown", "")
