"""A send must never build a URL with an empty destination.

Background (2026-10-31): a tool call arrived with ``target_type=group`` and no
``group_id``. The bridge interpolated the empty string into
``/api/groups/{target}/messages`` and the gateway answered::

    404 Client Error: Not Found for url: http://127.0.0.1:9555/api/groups//messages

The operator read "Not Found" as "the group is gone". The id was recoverable —
the turn itself came from that group — so the fix both recovers it and refuses
to build a malformed request when it cannot.
"""

from __future__ import annotations

import pytest

from opensquad import collab_approval
from opensquad.bridge import ChatProBridge
from opensquad.tools import im

_GROUP_CACHE = {"gf32bi": {"name": "肉鸽游戏开发小组", "members": {}}}


class _RecordingBridge:
    _group_cache = _GROUP_CACHE

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send_message(self, content, target_id, target_type="group", file_paths=None):
        self.calls.append({"target_id": target_id, "target_type": target_type})
        return True


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    im._last_send_at.clear()
    yield
    im._last_send_at.clear()


@pytest.fixture()
def bridge(monkeypatch):
    fake = _RecordingBridge()
    monkeypatch.setattr(im, "_bridge", lambda: fake)
    return fake


def test_a_group_turn_supplies_the_missing_id(monkeypatch, bridge):
    # The model omitted group_id while answering inside group gf32bi.
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "gf32bi")

    result = im.send_message("进度汇总", "", "group")

    assert result["status"] == "success", result
    assert bridge.calls == [{"target_id": "gf32bi", "target_type": "group"}]


def test_no_context_means_no_request_at_all(monkeypatch, bridge):
    # Nothing to recover: refuse before any HTTP is attempted, and say what to
    # pass. A 404 from a malformed URL is not an acceptable error message.
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "")

    result = im.send_message("进度汇总", "", "group")

    assert result["status"] == "error"
    assert result["code"] == "missing_target"
    assert "target_id" in result["message"]
    assert "Nothing was sent" in result["message"]
    assert bridge.calls == []


def test_a_dm_without_a_recipient_is_refused(monkeypatch, bridge):
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "gf32bi")

    result = im.send_message("你好", "   ", "dm")

    assert result["status"] == "error"
    assert result["code"] == "missing_target"
    assert "User Name" in result["message"]
    # The group fallback must not leak into DM sends.
    assert bridge.calls == []


def test_the_refusal_lists_the_groups_so_the_caller_can_retry(monkeypatch, bridge):
    # A dead end is useless to a model; a list of ids turns it into a retry.
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "")
    monkeypatch.setattr(
        im,
        "list_groups",
        lambda **kw: {
            "status": "success",
            "count": 2,
            "groups": [
                {"id": "gf32bi", "name": "肉鸽游戏开发小组"},
                {"id": "g-default", "name": "开发协作组"},
            ],
        },
    )

    result = im.send_message("进度汇总", "", "group")

    assert result["status"] == "error"
    assert "肉鸽游戏开发小组 (gf32bi)" in result["message"], result["message"]
    assert "开发协作组 (g-default)" in result["message"]
    assert bridge.calls == []


def test_an_explicit_id_is_never_overridden_by_context(monkeypatch, bridge):
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "other-group")

    result = im.send_message("hi", "gf32bi", "group")

    assert result["status"] == "success"
    assert bridge.calls == [{"target_id": "gf32bi", "target_type": "group"}]


def test_an_unknown_target_type_is_refused(monkeypatch, bridge):
    monkeypatch.setattr(collab_approval, "resolve_current_group_id", lambda explicit="": "gf32bi")

    result = im.send_message("hi", "", "channel")

    assert result["status"] == "error"
    assert result["code"] == "missing_target"
    assert bridge.calls == []


# ── the bridge's other group-id entry points ─────────────────────────────────


def _bridge_without_network():
    inst = ChatProBridge(base_url="http://127.0.0.1:9555", email="game_qa@ai", password="x")
    posted: list[str] = []
    inst._session.post = lambda url, **k: posted.append(url)  # type: ignore[method-assign]
    inst._session.get = lambda url, **k: posted.append(url)  # type: ignore[method-assign]
    return inst, posted


def test_joining_without_an_id_never_builds_a_url():
    inst, posted = _bridge_without_network()

    result = inst.join_group_api("")

    assert result["ok"] is False
    assert "no group id" in result["detail"]
    assert posted == [], posted


def test_leaving_without_an_id_never_builds_a_url():
    inst, posted = _bridge_without_network()

    result = inst.leave_group_api("  ")

    assert result["ok"] is False
    assert "no group id" in result["detail"]
    assert posted == [], posted


def test_reading_history_without_an_id_never_builds_a_url():
    inst, posted = _bridge_without_network()

    assert inst.get_group_history("") == []
    assert posted == [], posted


# ── the bridge's own guard ───────────────────────────────────────────────────


def test_the_bridge_refuses_an_empty_target_instead_of_building_the_url(monkeypatch):
    bridge_inst = ChatProBridge(base_url="http://127.0.0.1:9555", email="game_qa@ai", password="x")
    posted: list[str] = []
    monkeypatch.setattr(bridge_inst._session, "post", lambda url, **k: posted.append(url))

    assert bridge_inst.send_message("hi", "  ", "group") is False
    assert posted == [], "a request was made with an empty group id"
    reason = bridge_inst.last_send_error()
    assert "no target_id" in reason
    assert "/api/groups//messages" in reason


def test_the_bridge_trims_a_padded_target(monkeypatch):
    bridge_inst = ChatProBridge(base_url="http://127.0.0.1:9555", email="game_qa@ai", password="x")
    seen: list[str] = []

    class _Resp:
        status_code = 200
        content = b'{"id": "m1"}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "m1"}

    monkeypatch.setattr(bridge_inst, "_ensure_token", lambda: True)
    monkeypatch.setattr(bridge_inst._session, "post", lambda url, **k: (seen.append(url), _Resp())[1])

    assert bridge_inst.send_message("hi", "  gf32bi  ", "group") is True
    assert seen and "/api/groups/gf32bi/messages" in seen[0], seen
