"""Why a group/DM send failed, in words the operator can act on.

Background (2026-10-31): the gateway stopped answering WebSocket handshakes and
keepalive pongs for ~72 seconds after the Vite dev server died. Every agent's
bridge went down with it, and `im.send_message` — which had been retrying with
1s/2s/4s — gave up long before the gateway came back. The tool result said

    Failed to send message via bridge (Max retries exceeded or network error).

which reads like the message was rejected by the target. It was not: nothing
ever left the machine. These lock the two halves of the fix —
`ChatProBridge.last_send_error()` records the real cause, and the tool surfaces
it (plus an explicit "NOT delivered" hint) instead of the generic line.
"""

from __future__ import annotations

import pytest
import requests

from opensquad.bridge import ChatProBridge
from opensquad.tools import im

#: The tool treats a target already in this map as a real group id and skips
#: the HTTP lookup, which is what a warm bridge looks like in production.
_GROUP_CACHE = {"gf32bi": {"name": "肉鸽游戏开发小组", "members": {}}}


class _FailingBridge:
    """Bridge stub whose send fails with a recorded reason."""

    _group_cache = _GROUP_CACHE

    def __init__(self, reason: str = "") -> None:
        self.reason = reason

    def send_message(self, content, target_id, target_type="group", file_paths=None):
        return False

    def last_send_error(self) -> str:
        return self.reason


class _SuccessBridge:
    _group_cache = _GROUP_CACHE

    def send_message(self, content, target_id, target_type="group", file_paths=None):
        return True


@pytest.fixture(autouse=True)
def _clear_dedup():
    im._last_send_at.clear()
    yield
    im._last_send_at.clear()


def test_failure_reason_reaches_the_tool_result(monkeypatch):
    reason = (
        "gateway http://127.0.0.1:9555 unreachable (ConnectionError: [WinError 10061]) "
        "— it is probably restarting or stalled"
    )
    monkeypatch.setattr(im, "_bridge", lambda: _FailingBridge(reason))

    result = im.send_message("进度汇总", "gf32bi", "group")

    assert result["status"] == "error"
    assert result["code"] == "send_failed"
    assert reason in result["message"], result
    # The distinction that matters: not delivered, not rejected.
    assert "NOT delivered" in result["hint"]
    assert "gateway problem" in result["hint"]


def test_a_bridge_without_a_reason_keeps_the_legacy_wording(monkeypatch):
    # Older bridges (or a failure with no recorded exception) must not lose the
    # message entirely — the generic line is still better than silence.
    monkeypatch.setattr(im, "_bridge", lambda: _FailingBridge(""))

    result = im.send_message("进度汇总", "gf32bi", "group")

    assert result["status"] == "error"
    assert result["code"] == "send_failed"
    assert "Max retries exceeded" in result["message"]
    # No hint invented out of nothing.
    assert "hint" not in result or not result["hint"]


def test_a_stub_without_last_send_error_still_works(monkeypatch):
    class _Bare:
        _group_cache = _GROUP_CACHE

        def send_message(self, content, target_id, target_type="group", file_paths=None):
            return False

    monkeypatch.setattr(im, "_bridge", lambda: _Bare())

    result = im.send_message("hi", "gf32bi", "group")

    assert result["status"] == "error"
    assert "Max retries exceeded" in result["message"]


def test_success_does_not_grow_a_failure_hint(monkeypatch):
    monkeypatch.setattr(im, "_bridge", lambda: _SuccessBridge())

    result = im.send_message("进度汇总", "gf32bi", "group")

    assert result["status"] == "success"
    assert "hint" not in result


# ── ChatProBridge: the reason itself, and the backoff that outlasts a restart ──


def _bridge(monkeypatch, raise_on_post):
    """A bridge whose HTTP layer always raises `raise_on_post`."""
    bridge = ChatProBridge(base_url="http://127.0.0.1:9555", email="game_qa@ai", password="x")
    monkeypatch.setattr(bridge, "_ensure_token", lambda: True)
    monkeypatch.setattr(bridge._session, "post", lambda *a, **k: (_ for _ in ()).throw(raise_on_post))
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    return bridge, slept


def test_connection_failures_back_off_long_enough_to_outlast_a_restart(monkeypatch):
    # The measured outage was 72s. 1s/2s/4s (7s total) gave up while the
    # gateway was still coming back; these numbers cover a restart.
    err = requests.exceptions.ConnectionError("[WinError 10061] No connection could be made")
    bridge, slept = _bridge(monkeypatch, err)

    assert bridge.send_message("hi", "gf32bi", "group") is False
    assert slept == [3.0, 10.0], slept


def test_a_rejected_request_keeps_the_short_ladder(monkeypatch):
    # A real 4xx/5xx is not a network problem — retrying 25s later helps nobody.
    bridge, slept = _bridge(monkeypatch, RuntimeError("500 Server Error"))

    assert bridge.send_message("hi", "gf32bi", "group") is False
    assert slept == [1.0, 2.0], slept


def test_the_reason_names_the_gateway_and_says_it_is_unreachable(monkeypatch):
    err = requests.exceptions.ConnectionError("[WinError 10061] No connection could be made")
    bridge, _ = _bridge(monkeypatch, err)

    bridge.send_message("hi", "gf32bi", "group")

    reason = bridge.last_send_error()
    assert "127.0.0.1:9555" in reason
    assert "unreachable" in reason
    assert "3 attempts" in reason, reason


def test_a_successful_send_clears_the_previous_reason(monkeypatch):
    bridge = ChatProBridge(base_url="http://127.0.0.1:9555", email="game_qa@ai", password="x")
    monkeypatch.setattr(bridge, "_ensure_token", lambda: True)

    class _Resp:
        status_code = 200
        content = b'{"id": "m1"}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "m1"}

    monkeypatch.setattr(bridge._session, "post", lambda *a, **k: _Resp())
    bridge._last_send_error = "stale reason from a previous failure"

    assert bridge.send_message("hi", "gf32bi", "group") is True
    assert bridge.last_send_error() == ""
