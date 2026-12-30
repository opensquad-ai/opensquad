"""browser_use: the agent's tools for the built-in browser.

The tools are thin on purpose — every call is an HTTP POST to the launcher, which owns the
Playwright session — so this file pins the contract that matters: the right endpoint, the right
payload, one browser per agent by default (so the panel and the agent look at the same page),
and that the tools are actually *reachable* by an agent (the mistake that once left
pair_with_node invisible: the module existed, the registration did not).
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import opensquad.tools.browser as bt  # noqa: E402

TINY_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")


@pytest.fixture()
def calls(monkeypatch):
    """Capture the launcher calls instead of making them."""
    recorded: list[tuple[str, dict]] = []

    def _fake_post(path: str, payload: dict):
        recorded.append((path, payload))
        return {"ok": True, "session_id": payload.get("session_id"), "png": TINY_PNG}

    monkeypatch.setattr(bt, "_post", _fake_post)
    monkeypatch.setattr(bt, "_agent_id", lambda: "agent305")
    return recorded


def test_every_tool_posts_to_its_own_endpoint(calls):
    bt.browser_open()
    bt.browser_navigate("https://example.com/x")
    bt.browser_back()
    bt.browser_click(selector="#go")
    bt.browser_click(x=120, y=240)
    bt.browser_type("hello", selector="#box", submit=True)
    bt.browser_press("Enter")
    bt.browser_snapshot()
    bt.browser_screenshot(full_page=True)
    bt.browser_close()

    paths = [p for p, _ in calls]
    assert paths == [
        "/api/agents/agent305/browser/open",
        "/api/agents/agent305/browser/navigate",
        "/api/agents/agent305/browser/back",
        "/api/agents/agent305/browser/click",
        "/api/agents/agent305/browser/click",
        "/api/agents/agent305/browser/type",
        "/api/agents/agent305/browser/press",
        "/api/agents/agent305/browser/snapshot",
        "/api/agents/agent305/browser/screenshot",
        "/api/agents/agent305/browser/close",
    ]
    # the payloads carry what the launcher's handlers read
    assert calls[1][1] == {"session_id": "agent-agent305", "url": "https://example.com/x"}
    assert calls[3][1]["selector"] == "#go"
    assert calls[4][1]["x"] == 120 and calls[4][1]["y"] == 240
    assert calls[5][1]["text"] == "hello" and calls[5][1]["submit"] is True
    assert calls[6][1]["key"] == "Enter"
    assert calls[8][1]["full_page"] is True


def test_one_browser_per_agent_unless_told_otherwise(calls):
    bt.browser_open()

    assert calls[0][1]["session_id"] == "agent-agent305"

    bt.browser_open(session_id="shared-preview")

    assert calls[1][1]["session_id"] == "shared-preview"


def test_a_screenshot_is_saved_where_the_agent_can_use_it(calls, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "opensquad.input_hub.input_hub",
        SimpleNamespace(agent_dir=str(tmp_path)),
        raising=False,
    )

    result = bt.browser_screenshot()

    assert result["ok"] is True
    saved = Path(result["path"])
    assert saved.is_file()
    assert saved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert saved.parent.name == "browser"


def test_a_launcher_failure_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(bt, "_post", lambda path, payload: {"ok": False, "error": "no launcher"})

    result = bt.browser_navigate("https://example.com")

    assert result["ok"] is False and result["error"] == "no launcher"


def test_without_a_launcher_address_the_tool_says_so(monkeypatch):
    monkeypatch.setattr(bt, "_launcher_base", lambda: "")

    result = bt.browser_open()

    assert result["ok"] is False
    assert "launcher address is unknown" in result["error"]


def test_the_tools_are_registered_for_every_agent():
    """Wiring lock (the `invite` lesson): a tools module that is not in the boot tables never
    reaches an agent, however good it is."""
    boot = (_SRC / "opensquad" / "agents_boot.py").read_text(encoding="utf-8")

    assert '"browser": "opensquad.tools.browser"' in boot
    # …and mandatory, so agents created before these tools existed still see them
    mandatory = boot.split("MANDATORY_TOOLS = {", 1)[1].split("}", 1)[0]
    assert '"browser"' in mandatory


def test_the_launcher_dispatches_every_browser_op():
    base = (_SRC / "opensquad" / "launcher" / "management_api" / "_base.py").read_text(encoding="utf-8")
    filesystem = (_SRC / "opensquad" / "launcher" / "management_api" / "_filesystem.py").read_text(encoding="utf-8")

    for op in ("open", "navigate", "back", "click", "type", "press", "snapshot", "screenshot", "frame", "close"):
        assert f"/browser/{op}" in base, op
        assert f"_handle_browser_{op}" in filesystem, op


def test_shared_browser_is_in_the_default_tool_set_and_keeps_the_cdp_endpoint_private():
    from opensquad.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(bt, "browser")
    tools = {d["function"]["name"]: d["function"] for d in registry.generate_openai_tools("high")}
    for op in ("open", "navigate", "snapshot", "screenshot", "scroll", "select", "wait", "tabs"):
        assert "browser__browser_" + op in tools
    for op in ("type", "click", "press"):
        assert "ref" in tools["browser__browser_" + op]["parameters"]["properties"]
    assert not any("cdp_endpoint" in key for key in tools)
    hidden = ToolRegistry()
    hidden.register(bt, "browser", level="hidden")
    assert not any(t["function"]["name"].startswith("browser__") for t in hidden.generate_openai_tools("high"))


def test_screenshot_is_image_data_and_not_a_base64_text_dump(calls, tmp_path, monkeypatch):
    from opensquad._runner._result_formatter import format_result_for_llm

    monkeypatch.setattr("opensquad.input_hub.input_hub", SimpleNamespace(agent_dir=str(tmp_path)))
    result = bt.browser_screenshot()
    assert result["__mcp_multimodal__"] and "png" not in result
    assert result["images"] == [{"mimeType": "image/png", "data": TINY_PNG}]
    assert TINY_PNG not in format_result_for_llm(result)
    assert str(tmp_path) in format_result_for_llm(result)


def test_detaching_or_losing_a_panel_keeps_automation_paused(monkeypatch):
    from opensquad import browser_control as bc

    clock = [1000.0]
    monkeypatch.setattr(bc, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    guard = bc.BrowserControl()
    first, second = "x" * 32, "y" * 32
    guard.take(first)
    clock[0] += guard.OWNER_TTL - 1
    assert not guard.status(second)["available"]
    clock[0] += 2
    assert guard.status(second)["available"]
    with pytest.raises(bc.ControlError, match="taken control"):
        guard.check_agent(reading=True)
    guard.take(second)
    with pytest.raises(bc.ControlError):
        guard.release(first)
    guard.release(second, detach=True)
    assert guard.status()["available"] and guard.status()["paused"]
    guard.take(first)
    guard.release(first)
    assert guard.needs_review
    with pytest.raises(bc.ControlError, match="handed back"):
        guard.check_agent()


def test_shared_mcp_cannot_bypass_handoff_and_follows_the_selected_tab(monkeypatch):
    import asyncio

    from opensquad.browser_control import BrowserControl, ControlError
    from opensquad.tools.mcp_adapter import MCPAdapter

    guard = BrowserControl()
    shared = []
    plugin_calls = []

    def request(operation, **kwargs):
        assert operation == "plugin"
        shared.append(kwargs)
        if kwargs["op"] == "begin":
            try:
                key = guard.begin_plugin(reading=kwargs["reading"], timeout=kwargs["timeout"])
            except ControlError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "reservation": key, "index": 1, "tab_count": 2}
        return {"ok": guard.end_plugin(kwargs["reservation"], reviewed=kwargs.get("reviewed", False))}

    async def call_tool(name, arguments, **kwargs):
        plugin_calls.append((name, arguments))
        with pytest.raises(ControlError, match="still running"):
            guard.take("z" * 32)
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text="ok")])

    monkeypatch.setattr(bt, "_call", request)
    adapter = MCPAdapter()
    adapter._sessions["playwright"] = SimpleNamespace(call_tool=call_tool)
    adapter._shared_browsers.add("playwright")
    owner = "x" * 32

    async def run():
        guard.take(owner)
        assert "taken control" in await adapter.call_tool_async("mcp__playwright__browser_snapshot", {})
        guard.release(owner)
        assert "handed back" in await adapter.call_tool_async("mcp__playwright__browser_click", {})
        assert not plugin_calls
        assert await adapter.call_tool_async("mcp__playwright__browser_snapshot", {}) == "ok"
        assert plugin_calls == [("browser_tabs", {"action": "select", "index": 1}), ("browser_snapshot", {})]
        assert not guard.needs_review
        assert await adapter.call_tool_async("mcp__playwright__browser_tabs", {"action": "select", "index": 0}) == "ok"
        assert shared[-1]["index"] == 0
        guard.take(owner)

    asyncio.run(run())
