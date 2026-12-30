"""Unit tests for unified IngressPolicy."""

from __future__ import annotations

from pathlib import Path

from opensquad.ingress_policy import (
    classify,
    push_ingress,
    resolve_session_id,
    trigger_process_queue,
)
from opensquad.input_hub import InputHub
from opensquad.session_manager import SessionManager


def test_classify_kinds():
    assert classify("gateway", "feishu_group") == "external"
    assert classify("group:demo", "chatpro_group") == "external"
    assert classify("wake", "") == "external"
    assert classify("reminder", "external") == "external"
    assert classify("gateway", "web") == "web"
    assert classify("system", "") == "system"


def test_resolve_session_id_external_uses_primary(tmp_path: Path):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    primary = sm.get_current_session_id()
    sm.start_new_session()
    focused = sm.get_current_session_id()
    assert primary != focused
    assert sm.get_primary_session_id() == primary

    sid = resolve_session_id(source="gateway", channel="telegram", session_id=focused, sm=sm)
    assert sid == primary

    web_sid = resolve_session_id(source="gateway", channel="web", session_id=focused, sm=sm)
    assert web_sid == focused

    web_empty = resolve_session_id(source="gateway", channel="web", session_id="", sm=sm)
    assert web_empty == focused


def test_trigger_process_queue_pushes_primary(tmp_path: Path, monkeypatch):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    primary = sm.get_current_session_id()
    sm.start_new_session()

    hub = InputHub()
    monkeypatch.setattr("opensquad.input_hub.get_input_hub", lambda: hub)
    monkeypatch.setattr(
        "opensquad.ingress_policy.resolve_primary_session_id",
        lambda _sm=None: primary,
    )

    sid = trigger_process_queue(source="group:demo", channel="chatpro_group")
    assert sid == primary
    popped = hub._try_pop_any()
    assert popped is not None
    got_sid, item = popped
    assert got_sid == primary
    assert item["content"] == "__PROCESS_QUEUE__"
    assert item["channel"] == "chatpro_group"


def test_push_ingress_reminder_is_external(tmp_path: Path, monkeypatch):
    save = tmp_path / "sessions"
    hist = tmp_path / "history"
    save.mkdir()
    hist.mkdir()
    sm = SessionManager(save_dir=str(save), history_dir=str(hist))
    primary = sm.get_current_session_id()
    sm.start_new_session()

    hub = InputHub()
    monkeypatch.setattr("opensquad.input_hub.get_input_hub", lambda: hub)
    monkeypatch.setattr(
        "opensquad.ingress_policy.resolve_primary_session_id",
        lambda _sm=None: primary,
    )

    sid = push_ingress("[Reminder] hi", source="reminder", channel="external")
    assert sid == primary
    popped = hub._try_pop_any()
    assert popped is not None
    assert popped[0] == primary
    assert popped[1]["source"] == "reminder"


def test_session_parallel_reexports():
    from opensquad import session_parallel as sp

    assert sp.is_external_channel("chatpro_group")
    assert sp.is_external_ingress("wake", "")
    assert callable(sp.resolve_primary_session_id)
    assert "chatpro_dm" in sp.EXTERNAL_CHANNELS


def test_unaddressed_task_and_callback_stay_on_owner_session(tmp_path, monkeypatch):
    from opensquad import ingress_policy

    sm = SessionManager(save_dir=str(tmp_path / "sessions"), history_dir=str(tmp_path / "history"))
    primary = sm.get_primary_session_id()
    sm.start_new_session()
    pane = sm.get_current_session_id()
    monkeypatch.setattr(sm, "create_parallel_session", lambda **kw: "unexpected")
    assert resolve_session_id(source="gateway", channel="task", sm=sm) == primary
    assert resolve_session_id(source="gateway", channel="task", session_id=pane, sm=sm) == pane
    monkeypatch.setattr(ingress_policy, "_collab_sessions", ingress_policy.OrderedDict())
    ingress_policy.bind_collaboration_session("one", pane)
    ingress_policy.bind_collaboration_session("one", primary)
    assert ingress_policy.collaboration_session("one") == pane
    assert ingress_policy.collaboration_session("two") == ""
    assert sm.get_current_session_id() == pane


def test_one_invitation_two_transports_both_orders(tmp_path, monkeypatch):
    from opensquad import ingress_policy

    monkeypatch.setattr(ingress_policy, "_recent_invites", ingress_policy.OrderedDict())
    duplicate = ingress_policy.duplicate_collab_invite
    body = '@engine\n[Collaboration Started] Service\nTask ID: A1\njoin_collaboration(card="team")'
    group = "[[COLLAB_TASK]]{...}\n" + body
    assert not duplicate(body, "direct")
    assert duplicate(group, "group")
    assert not duplicate(group, "group")
    assert duplicate(body, "direct")
    assert not duplicate("收到", "direct")
    assert not duplicate("收到", "group")
    assert not duplicate(group, "group")
    assert not duplicate(body.replace("A1", "A2"), "direct")
    assert not duplicate("[Task window] @pm check this", "direct")


def test_early_session_manager_keeps_simultaneous_boot_data_separate(tmp_path, monkeypatch):
    from opensquad.session_manager import _initial_session_manager

    for who in ("first", "second"):
        d = tmp_path / who
        d.mkdir()
        monkeypatch.setenv("OPENSQUAD_AGENT_DIR", str(d))
        sm = _initial_session_manager()
        assert Path(sm.current_session_file).parent == d / "data" / "sessions"
        assert Path(sm.history_dir) == d / "data" / "history"
