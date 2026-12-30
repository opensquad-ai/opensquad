"""Agent bridge 加入群后的 WebSocket 订阅 —— 线程里 join 也必须真正订阅上。

现网 2026-10-31 复现：用户新建群并拉入 4 个 agent，agent 全部 online、在别的群能正常对话，
但群里 @ 它们没有任何反应。agent 日志：

    04:27:52 [Bridge] Joined group gf32bi
    04:27:52 [Bridge] No running event loop, skipping live-subscribe for gf32bi

`join_group_api` 经常在 `asyncio.to_thread(...)` 里被调用（没有事件循环的线程），
`_ws_subscribe_group` 里的 `get_running_loop()` 抛 RuntimeError 后直接 return ——
网关只给「已订阅」的群推 `new_message`，于是 agent 只收到未读数、永远收不到 @ 内容。

这里锁两件事：
  R1 线程里调用时，订阅被调度到持有 WS 的事件循环上（而不是被静默丢弃）；
  R2 已经漏订阅的连接也能自愈：收到未订阅群的 `unread_update` 立即补订阅。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from opensquad.bridge import ChatProBridge  # noqa: E402


class _FakeWS:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, payload: str):
        self.sent.append(payload)

    def groups_subscribed(self) -> list[str]:
        import json

        out = []
        for raw in self.sent:
            data = json.loads(raw)
            if data.get("type") == "subscribe":
                out.append((data.get("data") or {}).get("group_id"))
        return out


async def _noop_refresh():
    return None


def _bridge(ws: _FakeWS) -> ChatProBridge:
    bridge = ChatProBridge(base_url="http://127.0.0.1:9", email="t@t", password="x", agent_name="t")
    bridge._connected = True
    bridge.ws = ws  # type: ignore[assignment]
    bridge._refresh_group_cache = _noop_refresh  # type: ignore[assignment]
    return bridge


def test_join_from_worker_thread_still_subscribes_on_the_ws_loop():
    ws = _FakeWS()
    bridge = _bridge(ws)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    bridge._ws_loop = loop
    try:
        # Called from the main thread: no running loop here, exactly like the
        # asyncio.to_thread path in agent_boot_phases.
        bridge._ws_subscribe_group("gf32bi")

        deadline = time.time() + 3
        while time.time() < deadline and "gf32bi" not in ws.groups_subscribed():
            time.sleep(0.02)

        assert ws.groups_subscribed() == ["gf32bi"]
        assert "gf32bi" in bridge._subscriptions
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=3)
        loop.close()


def test_unread_update_self_heals_a_missing_subscription():
    ws = _FakeWS()
    bridge = _bridge(ws)

    async def scenario():
        await bridge._handle_message({"type": "unread_update", "data": {"group_id": "gf32bi", "unread_count": 2}})
        for _ in range(100):
            if "gf32bi" in ws.groups_subscribed():
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())

    assert ws.groups_subscribed() == ["gf32bi"]
    assert "gf32bi" in bridge._subscriptions


def test_unread_update_for_a_known_group_sends_nothing():
    ws = _FakeWS()
    bridge = _bridge(ws)
    bridge._subscriptions.add("g-known")

    asyncio.run(bridge._handle_message({"type": "unread_update", "data": {"group_id": "g-known"}}))
    asyncio.run(asyncio.sleep(0))

    assert ws.sent == []
