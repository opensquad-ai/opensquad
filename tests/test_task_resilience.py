"""Regression coverage for independent recovery, supervision and interrupted dispatch."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from opensquad import collab_board as board
from opensquad import peer_bridge, task_recovery
from opensquad.input_hub import input_hub
from opensquad.task_checkpoint import clear_checkpoint, read_checkpoint, write_checkpoint
from opensquad.task_supervisor import TaskSupervisor
from opensquad.tools import collaboration as tools


def test_partial_queue_failure_preserves_only_the_failed_session(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSQUAD_NO_TASK_RECOVERY", raising=False)
    agent = str(tmp_path)
    for sid in ("a", "b", "c"):
        write_checkpoint(agent, original_request=sid, session_id=sid)
    clear_checkpoint(agent, "b")
    messages = []

    def deliver(message, *, source, session_id):
        if session_id == "a":
            raise RuntimeError("queue closed")
        messages.append(session_id)

    assert task_recovery.recover_pending_task(agent, push=deliver)
    assert messages == ["c"]
    assert not task_recovery.recover_pending_task(agent, push=lambda *_a, **_k: False)
    assert read_checkpoint(agent, "a")["active"]
    assert task_recovery.boot_online(agent, push=lambda msg, **kw: messages.append(kw["session_id"])) == "recovery"
    assert messages == ["c", "a"]
    assert task_recovery.pending_checkpoint(agent) is None


def test_handoff_does_not_clear_a_newer_checkpoint(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSQUAD_NO_TASK_RECOVERY", raising=False)
    agent = str(tmp_path)
    write_checkpoint(agent, original_request="first", session_id="s")

    def boot(_message, **_kwargs):
        write_checkpoint(agent, original_request="new", session_id="s")

    assert task_recovery.recover_pending_task(agent, push=boot)
    assert task_recovery.pending_checkpoint(agent)["original_request"] == "new"


def test_recovery_uses_each_original_session_once_under_contention(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSQUAD_NO_TASK_RECOVERY", raising=False)
    agent = str(tmp_path)
    received = []
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda n: write_checkpoint(agent, session_id=str(n), original_request=f"job {n}"), range(8)))

        def boot(_n):
            return task_recovery.recover_pending_task(agent, push=lambda _m, **kw: received.append(kw["session_id"]))

        assert sum(pool.map(boot, range(3))) == 1
    assert sorted(received) == list("01234567")


def test_bad_timestamp_does_not_disable_recovery_of_another_session(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSQUAD_NO_TASK_RECOVERY", raising=False)
    agent = str(tmp_path)
    write_checkpoint(agent, session_id="ok")
    write_checkpoint(agent, session_id="broken")
    path = tmp_path / "data/task_checkpoint.json"
    payload = json.loads(path.read_text("utf8"))
    payload["ts"] = "not a time"
    path.write_text(json.dumps(payload), "utf8")
    seen = []
    assert task_recovery.recover_pending_task(agent, push=lambda _m, **kw: seen.append(kw["session_id"]))
    assert seen == ["ok"]


def test_interrupted_tool_keeps_plan_and_redacts_common_secrets(tmp_path):
    agent = str(tmp_path)
    write_checkpoint(agent, session_id="s", original_request="对账", plan="核对退款")
    write_checkpoint(
        agent,
        session_id="s",
        continuation=True,
        last_tool_call={"name": "charge", "status": "running", "args": "{'password': 'example-password'}"},
    )
    prompt = task_recovery.recovery_message(read_checkpoint(agent, "s"))
    assert "核对退款" in prompt and "对账" in prompt and "running" in prompt and "partial" in prompt
    assert "example-password" not in prompt


@pytest.mark.asyncio
async def test_supervision_runs_from_worker_thread_in_the_right_session(monkeypatch):
    from datetime import datetime

    from opensquad._runner._result_formatter import format_result_for_llm
    from opensquad.tools import system, task_watch

    root = TaskSupervisor()
    root.set_event_loop(asyncio.get_running_loop())
    monkeypatch.setattr(task_watch, "task_supervisor", root)
    monkeypatch.setattr(TaskSupervisor, "_send_heartbeat", lambda *a, **kw: None)
    calls = []
    monkeypatch.setattr(input_hub, "push", lambda _m, **kw: calls.append(kw["session_id"]))
    for sid in ("alpha", "beta"):
        token = system.set_tool_call_context(sid=sid, call_id=f"tool-{sid}")
        try:
            started = await asyncio.to_thread(task_watch.start, sid, check_interval=60)
            assert started["reminder_enabled"]
            status = task_watch.status()
            assert datetime.fromisoformat(status["local_time"]).tzinfo is not None
            receipt = format_result_for_llm(task_watch.update("checked"))
            assert "Watch elapsed" in receipt and "Progress recorded at " in receipt
        finally:
            system.reset_tool_call_context(token)
    a, b = root.for_session("alpha"), root.for_session("beta")
    assert a.current_task.task_id != b.current_task.task_id
    a.current_task.stall_count = b.current_task.stall_count = 2
    root.session_activity("alpha")
    assert a.current_task.stall_count == 0 and b.current_task.stall_count == 2
    b._inject_message("check in")
    task_watch._inject_reminder("check in", a.session_id)
    assert calls == ["beta", "alpha"]
    root.session_activity("beta", stopped=True)
    assert not b.is_active and a.is_active
    assert a.complete()["stalls_recovered"] == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_planned_check_is_session_bound_and_not_an_idle_stall(monkeypatch):
    from opensquad.tools import task_watch

    supervisor = TaskSupervisor("report")
    supervisor.set_event_loop(asyncio.get_running_loop())
    monkeypatch.setattr(task_watch, "_supervisor", lambda: supervisor)
    monkeypatch.setattr(supervisor, "_send_heartbeat", lambda *a, **kw: None)
    messages = []
    woke = asyncio.Event()

    def push(message, *, source, session_id):
        messages.append((message, session_id))
        woke.set()

    monkeypatch.setattr(input_hub, "push", push)
    assert task_watch.update("no monitor", 5)["status"] == "error"
    task_watch.start("check real browser", check_interval=1, max_stalls=1, enable_reminder=False)
    try:
        assert task_watch.update("invalid", -1)["status"] == "error"
        assert task_watch.update("old", wait_seconds=1)["status"] == "success"
        scheduled = await asyncio.to_thread(task_watch.update, "verify 42", 2)
        assert "End this turn" in scheduled["message"] and scheduled["next_check_seconds"] > 0
        assert task_watch.update("other event")["next_check_seconds"] > 0
        await asyncio.wait_for(woke.wait(), timeout=5)
        assert len(messages) == 1 and messages[0][1] == "report" and "verify 42" in messages[0][0]
        assert task_watch.status()["stall_count"] == 0 and task_watch.status()["next_check_seconds"] is None
        task_watch.update("cancel", 1)
        assert task_watch.update("cancel", 0)["next_check_seconds"] is None
        task_watch.update("will finish early", 1)
    finally:
        task_watch.complete("done")
    await asyncio.sleep(1.05)
    assert len(messages) == 1


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(board, "_board_dir", lambda: str(tmp_path))
    monkeypatch.setattr(input_hub, "agent_dir", str(tmp_path / "pm"))
    monkeypatch.setattr(peer_bridge, "owner_bridge", lambda **kw: (None, "offline"))
    monkeypatch.setattr(tools, "_deliver_to_agents", lambda **kw: {"notified": kw["members"]})
    cid = board.create_task(task_name="对账", created_by="pm", group_id="g-local")["task_id"]
    board.set_card_and_skills(collab_id=cid, card="team", project_dir=str(tmp_path))
    for who in ("coder", "qa"):
        board.mark_participant(collab_id=cid, agent_id=who, state="accepted")
    return cid


def _decision(cid, step, state="approved", aid=None):
    board.upsert_item(
        collab_id=cid,
        agent_id="pm",
        item_type="approval",
        title=step,
        status=state,
        item_key=aid or step,
        extra={"approval": {"step": step, "status": state}},
    )


def _bridge(monkeypatch, send, history=()):
    bridge = SimpleNamespace(
        list_groups_api=lambda: [],
        send_message=send,
        last_sent_message_id=lambda: "m1",
        get_group_history=lambda _group, **_kw: history,
    )
    monkeypatch.setattr(peer_bridge, "owner_bridge", lambda **kw: (bridge, ""))


def test_retry_uses_single_approval_id_after_disconnect(project, monkeypatch):
    failed = tools.request_step_approval(project, "requirements")
    assert failed["retryable"] and failed["code"] == "approval_delivery_failed"
    sent = []
    _bridge(monkeypatch, lambda text, **kw: sent.append(text) or True)
    retry = tools.request_step_approval(project, "确定需求")
    assert retry["approval_id"] == failed["approval_id"] and retry["delivery"] == "sent"
    assert tools.request_step_approval(project, "requirements")["reused"]
    assert len(sent) == 1


def test_ack_loss_uses_group_history_instead_of_posting_again(project, monkeypatch):
    history = []

    def uncertain(text, **kw):
        history.append({"id": "sent", "content": text})
        raise TimeoutError("ack lost")

    _bridge(monkeypatch, uncertain, history)
    failed = tools.request_step_approval(project, "requirements")
    assert failed["retryable"]
    retry = tools.request_step_approval(project, "requirements")
    assert retry["message_id"] == "sent" and len(history) == 1


def test_concurrent_approval_and_click_before_ack(project, monkeypatch):
    from opensquad.collab_approval import parse_approval_payload

    entered, release = threading.Event(), threading.Event()
    posts = []

    def send(text, **kw):
        posts.append(text)
        entered.set()
        assert release.wait(5)
        _decision(project, "确定需求", aid=parse_approval_payload(text)["id"])
        return True

    _bridge(monkeypatch, send)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(tools.request_step_approval, project, "requirements")
        assert entered.wait(5)
        try:
            duplicate = tools.request_step_approval(project, "确定需求")
            assert duplicate["reused"] and duplicate["delivery"] == "posting"
        finally:
            release.set()
        assert first.result()["status"] == "approved"
    assert len(posts) == 1 and board.gate_states(project)["确定需求"] == "approved"


def test_gate_amendment_invalidates_decisions_and_wakes_in_issue_order(project, monkeypatch):
    posts = []
    _bridge(monkeypatch, lambda text, **kw: posts.append(text) or True)

    def approve(step, summary):
        result = tools.request_step_approval(project, step, summary=summary)
        assert result["status"] == "pending"
        data = tools.get_approval_status(project, result["approval_id"])
        item = data["item"]
        item["extra"]["wake_pending"] = True
        board.upsert_item(
            collab_id=project,
            agent_id=item["agent_id"],
            item_type="approval",
            item_key=item["item_key"],
            status="approved",
            extra=item["extra"],
        )
        return item

    original = approve("requirements", "v1\n订货")
    approve("plan", "P1")
    dispatch = approve("task_assign", "A1")
    _decision(project, "任务验收")
    assert tools.request_step_approval(project, "确定需求", " v1\r\n订货 ")["reused"]
    assert len(posts) == 3
    revision = tools.request_step_approval(project, "requirements", summary="v2 新增退货")
    aid = revision["approval_id"]
    assert aid != original["item_key"] and revision["status"] == "pending"
    assert tools.request_step_approval(project, "确定需求", "v2 新增退货")["approval_id"] == aid
    assert tools.request_step_approval(project, "requirements", "v3")["code"] == "approval_content_conflict"
    assert len(posts) == 4
    # A late update to the previous assignment cannot reinstate any of its permissions.
    board.upsert_item(
        collab_id=project,
        agent_id=dispatch["agent_id"],
        item_type="approval",
        item_key=dispatch["item_key"],
        status="approved",
        extra=dispatch["extra"],
    )
    states = board.gate_states(project)
    assert states == {"确定需求": "pending", "讨论方案": "missing", "任务分配": "missing", "任务验收": "missing"}
    assert {k: v["state"] for k, v in board.gate_report(project).items()} == states
    assert tools.get_approval_status(project, dispatch["item_key"])["status"] == "superseded"
    assert board.pending_collaboration_wakes(dispatch["agent_id"]) == []
    assert tools.end_collaboration("team", project)["code"] == "gates_not_approved"
    cards = board.board_summary(collab_id=project)["items"]["approval"]
    assert [row["item_key"] for row in cards if not row["extra"].get("superseded")] == [aid]
    revised = approve("requirements", "v2 新增退货")
    assert revised["item_key"] == aid
    assert tools.request_step_approval(project, "plan", "P1")["status"] == "pending"
    assert len(posts) == 5


def test_new_rejection_supersedes_old_approval(project, monkeypatch):
    _decision(project, "讨论方案", aid="old")
    _decision(project, "讨论方案", state="rejected", aid="later")
    _bridge(monkeypatch, lambda text, **kw: True)
    res = tools.request_step_approval(project, "plan", summary="修订")
    assert res["approval_id"] not in {"old", "later"}
    assert res["status"] == "pending"


def test_gate_read_failure_and_model_approval_cannot_authorize_work(project, monkeypatch):
    assert tools.board_update(project, item_type="approval", title="确定需求", status="approved")["status"] == "error"
    monkeypatch.setattr(board, "gate_report", lambda **kw: (_ for _ in ()).throw(TimeoutError()))
    assert tools.assign_task(project, "coder", "明细")["code"] == "gates_not_approved"


def test_dispatch_retry_progress_blocker_and_acceptance(project):
    for step in ("确定需求", "讨论方案"):
        _decision(project, step)
    args = dict(
        collab_id=project,
        task_name="对账",
        item_key="ledger",
        description="退款核对",
        subtasks=[{"title": "汇总"}, {"title": "复算"}],
    )
    result = tools.assign_task(worker_id="coder", **args)
    ids = result["subtask_ids"]
    assert tools.request_step_approval(project, "acceptance")["code"] == "gates_not_approved"
    assert tools.update_task_progress(project, "ledger", ids["汇总"], "doing")["code"] == "gates_not_approved"
    _decision(project, "任务分配")
    assert result["delivery"] == "direct"
    from opensquad._runner._result_formatter import format_result_for_llm

    assert "[item_key] ledger" in format_result_for_llm(result)
    premature = tools.update_task_progress(project, "ledger", ids["汇总"], "done")
    assert premature["code"] == "invalid_subtask_transition"
    assert "doing before done" in format_result_for_llm(premature)
    started = tools.update_task_progress(project, "ledger", ids["汇总"], "doing", 64)
    assert started["overall_progress"] == 32
    receipt = format_result_for_llm(started)
    assert "[overall_progress] 32" in receipt and f"[subtask_id] {ids['汇总']}" in receipt
    assert "file_scope" not in receipt
    blocked = tools.update_task_progress(project, "ledger", ids["汇总"], "blocked", 64, note="等回执")
    assert blocked["item"]["status"] == "blocked" and blocked["item"]["progress"] == 32
    duplicate = tools.assign_task(worker_id="coder", **args)
    assert duplicate["reused"]
    assert duplicate["item"] == {k: v for k, v in blocked["item"].items() if k != "board_rev"}
    assert tools.assign_task(worker_id="qa", **args)["code"] == "assignment_conflict"
    assert tools.request_step_approval(project, "acceptance")["code"] == "tasks_incomplete"
    _decision(project, "任务验收")
    assert tools.end_collaboration("team", project)["code"] == "tasks_incomplete"
    for title, sid in ids.items():
        assert tools.update_task_progress(project, "ledger", sid, "doing", 20)["status"] == "success"
        assert tools.update_task_progress(project, "ledger", sid, "done", note=title)["status"] == "success"
    assert board.board_summary(collab_id=project)["progress"] == 99
    assert tools.end_collaboration("team", project)["code"] == "gates_not_approved"
    _decision(project, "任务验收", aid="verified-after-completion")
    assert tools.end_collaboration("team", project)["status"] == "success"
    assert tools.end_collaboration("team", project)["reused"]
    assert tools.update_task_progress(project, "ledger", sid, "doing")["code"] == "task_closed"
    assert board.get_task(task_id=project)["progress"] == 100
    assert board.board_summary(collab_id=project)["progress"] == 100


def test_board_views_count_public_steps_across_workers_and_preserve_manual_progress(project):
    def check(expected):
        summary = board.board_summary(collab_id=project)
        assert summary["progress"] == summary["task"]["progress"] == expected
        assert board.list_tasks()[0]["progress"] == expected

    def assign(who, steps, visibility="public"):
        return board.upsert_item(
            collab_id=project,
            agent_id=who,
            item_type="task",
            item_key=who,
            extra={"structured": True, "subtasks": steps},
            visibility=visibility,
        )

    board.update_task(task_id=project, progress=12)
    assign("pm", [{"status": "done"}], visibility="private")
    check(12)
    qa = assign("qa", [{"status": "done"}])
    coding = assign("coder", [{"status": "blocked", "progress": 40}, {"status": "pending"}])
    check(47)
    assert board.delete_item(item_id=qa["id"])
    check(20)
    assert board.delete_item(item_id=coding["id"])
    check(12)


def test_crash_between_enqueue_and_run_reoffers_pending_sessions(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSQUAD_NO_TASK_RECOVERY", raising=False)
    agent = str(tmp_path)
    for sid in ("one", "two"):
        write_checkpoint(agent, session_id=sid, original_request="核对" + sid, plan="复核")
    messages = []

    def push(message, **kwargs):
        messages.append((message, kwargs["session_id"]))

    assert task_recovery.recover_pending_task(agent, push=push)
    assert not task_recovery.recover_pending_task(agent, push=push)
    write_checkpoint(agent, session_id="one", continuation=True, original_request=messages[-1][0])
    assert read_checkpoint(agent, "one")["original_request"] == "核对one"
    clear_checkpoint(agent, "one")
    monkeypatch.setattr(task_recovery, "_BOOT_ID", "next-process")
    assert task_recovery.recover_pending_task(agent, push=push)
    assert len(messages) == 3 and messages[-1][1] == "two"
    assert messages[-1][0].count("[RECOVERY_MODE]") == 1


def test_model_title_and_missing_receipts(project, monkeypatch):
    _bridge(monkeypatch, lambda text, **kw: True)
    response = tools.request_step_approval(project, "确定需求：对账口径")
    assert response["step"] == "确定需求"
    assert tools.request_step_approval(project, "requirements")["approval_id"] == response["approval_id"]
    assert board.gate_states(project)["确定需求"] == "pending"
    assert tools.request_step_approval(project, "特别批准：排期")["step"] == "特别批准：排期"


def test_unsplit_assignment_is_reportable_on_new_and_existing_boards(project, monkeypatch, tmp_path):
    for gate in board.GATE_STEPS[:2]:
        _decision(project, gate)
    args = dict(collab_id=project, worker_id="coder", task_name="撰写报告", item_key="report")
    first = tools.assign_task(**args)
    sid = first["subtask_ids"]["撰写报告"]
    assert sid == "st_report_main"
    assert tools.assign_task(**args, subtasks=[])["subtask_ids"] == first["subtask_ids"]
    monkeypatch.setattr(input_hub, "agent_dir", str(tmp_path / "coder"))
    (row,) = tools.board_list_my_tasks(project)["items"]
    assert row["subtasks"][0]["id"] == sid
    # The stored shape is also what old clients wrote. Reading does not rewrite it.
    assert next(r for r in board._read_items() if r["item_key"] == "report")["extra"]["subtasks"] == []
    assert tools.update_task_progress(project, "report", sid, "doing")["code"] == "gates_not_approved"
    _decision(project, "任务分配")
    assert tools.update_task_progress(project, "report", sid, "done")["code"] == "invalid_subtask_transition"
    started = tools.update_task_progress(project, "report", sid, "doing", 80)
    assert started["overall_progress"] == 80
    assert tools._acceptance_blocker(project)["unfinished"] == ["report"]
    done = tools.update_task_progress(project, "report", sid, "done", note="见报告")
    assert done["overall_status"] == "done" and tools._acceptance_blocker(project) is None
    assert tools.assign_task(**args)["item"]["extra"]["subtasks"][0]["note"] == "见报告"


def _dispatch(project, name="ledger", **kwargs):
    for step in board.GATE_STEPS[:3]:
        _decision(project, step)
    return tools.assign_task(project, "coder", "对账", item_key=name, **kwargs)


def test_handoff_only_on_change_and_reconnect_replays_only_current_event(project, monkeypatch):
    sid = _dispatch(project)["subtask_ids"]["对账"]
    calls = []
    monkeypatch.setattr(tools, "_deliver_to_agents", lambda **kw: calls.append(kw) or {"notified": []})

    def report(status):
        return tools.update_task_progress(project, "ledger", sid, status)

    assert report("doing")["status"] == "success"
    assert report("blocked")["delivery"] == "queued"
    assert "delivery" not in report("blocked")
    (old,) = board.pending_collaboration_wakes("pm")
    assert not board.pending_collaboration_wakes("coder")
    report("doing")
    assert not board.pending_collaboration_wakes("pm")
    assert report("done")["delivery"] == "queued"
    board.acknowledge_wake(collab_id=project, item_id=old["item_id"])
    (final,) = board.pending_collaboration_wakes("pm")
    assert "closeout" in final["content"] and "done" in final["content"]
    board.acknowledge_wake(collab_id=project, item_id=final["item_id"])
    assert not board.pending_collaboration_wakes("pm")
    assert "delivery" not in report("done")
    assert [c["members"] for c in calls] == [["pm"], ["pm"]]


def test_closeout_and_stale_acceptance_are_bound_to_reviewed_delivery(project):
    from opensquad._runner._result_formatter import format_result_for_llm

    sid = _dispatch(project)["subtask_ids"]["对账"]
    initial = tools.board_list_tasks(project)
    assert initial["closeout"]["remaining"] == [{"owner": "coder", "key": "ledger", "status": "pending"}]
    tools.update_task_progress(project, "ledger", sid, "doing")
    assert tools.update_task_progress(project, "ledger", sid, "done", note="tested 36")["delivery"] == "direct"
    msg = format_result_for_llm(tools.board_list_tasks(project), tool_name="collaboration__board_list_tasks")
    assert "request_step_approval" in msg and msg.count("tested 36") == 1
    _decision(project, "任务验收", aid="accepted")
    tools.update_task_progress(project, "ledger", sid, "done", note="tested 36")
    assert "end_collaboration" in tools.board_list_tasks(project)["closeout"]["next"]
    tools.update_task_progress(project, "ledger", sid, "doing")
    tools.update_task_progress(project, "ledger", sid, "done", note="tested 37")
    assert tools.get_approval_status(project, "accepted")["status"] == "superseded"
    assert tools.end_collaboration("team", project)["code"] == "gates_not_approved"
    _decision(project, "任务验收", "pending", "awaiting")
    assert "待审" in tools.board_list_tasks(project)["closeout"]["next"]
    tools.add_subtask(project, "ledger", "补交复盘")
    assert tools.get_approval_status(project, "awaiting")["status"] == "superseded"
    assert board.gate_states(project)["任务验收"] == "missing"


def test_private_assignments_block_closeout_without_names(project):
    _dispatch(project, "hidden", visibility="private")
    result = tools.board_list_tasks(project)
    assert result["count"] == 0 and result["closeout"]["private_work_pending"]
    assert "hidden" not in str(result)


def test_batch_reports_partial_failure_without_losing_success(project):
    from opensquad._runner._result_formatter import format_result_for_llm

    ids = _dispatch(project, subtasks=[{"title": "北"}, {"title": "南"}])["subtask_ids"]
    begin = {"subtask_id": ids["北"], "status": "doing"}
    malformed = tools.batch_update_tasks(project, "ledger", [begin, {}])
    assert malformed["status"] == "error"
    assert tools.board_list_tasks(project)["items"][0]["status"] == "pending"
    batch = tools.batch_update_tasks(project, "ledger", [begin, {"subtask_id": ids["南"], "status": "done"}])
    assert batch["status"] == "error" and batch["updated"] == 1
    text = format_result_for_llm(batch, tool_name="collaboration.batch_update_tasks")
    assert ids["南"] in text and "doing before done" in text and len(text) < 600


def test_address_header_and_full_text_on_demand(project, monkeypatch):
    frames = []
    monkeypatch.setattr(tools, "_deliver_to_agents", lambda **kw: frames.append(kw) or {"notified": kw["members"]})
    content = "@coder 请修复下列问题\n引用 @qa 的报告 " + "原文1234" * 500 + "末尾证据"
    receipt = tools.post_task_message(project, content)
    assert frames[0]["members"] == ["coder"]
    assert len(frames[0]["message"]) < 850
    assert receipt["item_id"] in frames[0]["message"] and "末尾证据" in frames[0]["message"]
    assert tools.board_list(project, item_id=receipt["item_id"])["items"][0]["content"] == content
    assert tools._task_mentions("@qa，@coder 请确认 @pm 的建议") == {"qa", "coder"}
    assert tools._task_mentions("请 @qa 处理") == {"qa"}


def test_huge_assignment_keeps_last_blocker_in_model_result(project):
    from opensquad._runner._result_formatter import format_result_for_llm

    ids = _dispatch(project, subtasks=[{"title": f"步骤{i}", "description": "说明" * 110} for i in range(95)])
    last = ids["subtask_ids"]["步骤94"]
    tools.update_task_progress(project, "ledger", last, "blocked", note="等原件")
    text = format_result_for_llm(tools.board_list_tasks(project), tool_name="collaboration.board_list_tasks")
    assert last in text and "等原件" in text and "closeout" in text and len(text) < 9000


def test_breakdown_after_assignment_never_retargets_an_old_report(project):
    for gate in board.GATE_STEPS[:3]:
        _decision(project, gate)
    args = dict(collab_id=project, worker_id="coder", task_name="回归", item_key="check")
    sid = tools.assign_task(**args)["subtask_ids"]["回归"]
    added = tools.add_subtask(project, "check", "手机检查")
    assert added["subtask_id"] == "st_check_1"
    stale = tools.update_task_progress(project, "check", sid, "doing")
    assert stale["code"] == "subtask_not_found" and "st_check_1" in stale["message"]
    retry = tools.assign_task(**args)
    assert retry["subtask_ids"] == {"手机检查": "st_check_1"}
    assert retry["item"]["status"] == "pending"
    assert tools.add_subtask(project, "check", "手机检查")["reused"]


def test_empty_breakdown_cannot_self_approve_from_markdown_or_initial_status(project):
    from opensquad._runner._result_formatter import format_result_for_llm

    for gate in board.GATE_STEPS[:3]:
        _decision(project, gate)
    for key, scope in (("public_job", "public"), ("private_job", "private")):
        receipt = tools.assign_task(
            project, "coder", "验算", item_key=key, description="示例\n[x] 全部通过", status="done", visibility=scope
        )
        assert receipt["item"]["status"] == "pending" and receipt["item"]["progress"] == 0
    blocked = tools.request_step_approval(project, "acceptance")
    assert set(blocked["unfinished"]) == {"public_job", "private_job"}
    message = format_result_for_llm(blocked)
    assert "public_job" in message and "private_job" not in message and "update_task_progress" in message


def test_breakdown_keeps_work_already_in_progress_and_counts_unsplit_assignments(project):
    for gate in board.GATE_STEPS[:3]:
        _decision(project, gate)
    a = tools.assign_task(project, "coder", "编写", item_key="code")
    tools.assign_task(project, "qa", "验算", item_key="qa")
    sid = a["subtask_ids"]["编写"]
    tools.update_task_progress(project, "code", sid, "doing", 80, note="模块已写入")
    assert board._board_progress({"status": "active"}, board._read_items()) == 40
    tools.add_subtask(project, "code", "文档")
    (row,) = board.list_items(collab_id=project, agent_id="coder")
    head, tail = row["extra"]["subtasks"]
    assert head["id"] == sid and head["note"] == "模块已写入" and "implicit" not in head
    assert tail["status"] == "pending" and row["progress"] == 40


def test_offline_assignment_replayed_only_until_ack_or_close(project, monkeypatch):
    for gate in board.GATE_STEPS[:3]:
        _decision(project, gate)
    monkeypatch.setattr(tools, "_deliver_to_agents", lambda **kw: {"notified": []})
    result = tools.assign_task(project, "coder", "复核", item_key="check", subtasks=[{"title": "核算"}])
    assert result["delivery"] == "unconfirmed"
    assert not board.pending_collaboration_wakes("qa")
    (pending,) = board.pending_collaboration_wakes("coder")
    assert pending["collab_id"] == project and "check" in pending["content"]
    board.acknowledge_wake(collab_id=project, item_id=pending["item_id"])
    assert not board.pending_collaboration_wakes("coder")
    tools.assign_task(project, "coder", "第二项", item_key="more", subtasks=[{"title": "复算"}])
    assert board.pending_collaboration_wakes("coder")
    board.update_task(task_id=project, status="archived")
    assert not board.pending_collaboration_wakes("coder")


def test_wal_tracks_the_active_workspace(tmp_path, monkeypatch):
    for workspace in ("one", "two"):
        folder = tmp_path / workspace
        folder.mkdir()
        monkeypatch.setattr(board, "_board_dir", lambda path=folder: str(path))
        assert board._wal_dir() == str(folder / "wal")


def test_duplicate_report_and_correction_keep_the_right_recipients(project, monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(tools, "_deliver_to_agents", lambda **kw: sent.append(kw["members"]))
    monkeypatch.setattr(input_hub, "agent_dir", str(tmp_path / "coder"))
    first = tools.post_task_message(project, "@pm 总数 5600", kind="result")
    retry = tools.post_task_message(project, "@pm 总数 5600", kind="result")
    assert retry["reused"] and retry["item_id"] == first["item_id"]
    fixed = tools.post_task_message(project, "@pm 总数 5624", kind="result")
    assert fixed["item_id"] != first["item_id"]
    assert sent == [["pm"], ["pm"]]
    monkeypatch.setattr(input_hub, "agent_dir", str(tmp_path / "pm"))
    tools.post_task_message(project, "@pm 汇总已完成")
    assert len(sent) == 2
    tools.post_task_message(project, "@qa 请核对南仓")
    assert sent[-1] == ["qa"]


def test_model_repeated_assignment_key_is_repaired_before_and_after_restart(project):
    for step in board.GATE_STEPS[:3]:
        _decision(project, step)
    args = dict(collab_id=project, worker_id="coder", task_name="盘点", subtasks=[{"title": "北仓"}])
    repeated = ["count", "count"]
    assigned = tools.assign_task(**args, item_key=repeated)
    assert assigned["item"]["item_key"] == "count" and assigned["subtask_ids"]["北仓"] == "st_count_1"
    assert tools.assign_task(**args, item_key=["count", "other"])["status"] == "error"
    rows = board._read_items()
    saved = next(i for i in rows if i["item_type"] == "task")
    saved["item_key"] = repeated
    saved["extra"]["subtasks"][0].update(id=f"st_{repeated}_1", status="doing", progress=33)
    board._write_items(rows)
    retry = tools.assign_task(**args, item_key="count")
    assert retry["reused"] and retry["item"]["extra"]["subtasks"][0]["progress"] == 33
    assert tools.update_task_progress(project, "count", "st_count_1", "done")["overall_status"] == "done"
    assert tools.board_list_tasks(project)["count"] == 1


def test_invalid_skill_and_member_arrays_rejected_before_project_creation():
    malformed = ["frontend", {"item": ["coder", "qa"]}]
    assert tools.start_collaboration("team", skills=malformed)["code"] == "skills_invalid"
    for wrong in [["coder", {"agent_id": "qa"}], ["../outside"], ["x\\y"], [""]]:
        assert tools.start_collaboration("team", members=wrong)["code"] == "members_invalid"


def test_original_owner_can_repair_missing_invitations_once(project, monkeypatch):
    sent = []
    _bridge(monkeypatch, lambda text, **kw: sent.append(kw["target_id"]) or True)
    result = tools.invite_members(project, ["coder", "late", "late", "pm"])
    assert result["invited"] == ["late"]
    assert sent == ["g-local"]
    assert tools.invite_members(project, ["late", "qa"])["reused"]
    assert sent == ["g-local"]
    assert board.accepted_members(project) >= {"coder", "qa"}
    assert [p["agent_id"] for p in board.pending_members(project)] == ["late"]
    _decision(project, "任务分配", "approved")
    assert tools.invite_members(project, ["extra"])["code"] == "dispatch_locked"
    monkeypatch.setattr(tools, "_my_agent_id", lambda: "coder")
    assert tools.invite_members(project, ["new"])["code"] == "not_owner"
    assert sent == ["g-local"]


def test_compact_result_keeps_collaboration_routing_details():
    from opensquad._runner._result_formatter import format_result_for_llm

    text = format_result_for_llm(
        {
            "message": "已送审",
            "status": "pending",
            "collab_id": "work1",
            "approval_id": "gate-1",
            "delivery": "sent",
            "task": {"private_data": "hidden"},
        }
    )
    assert all(t in text for t in ("已送审", "gate-1", "work1", "pending", "sent"))
    assert "hidden" not in text
    assert format_result_for_llm({"message": "ok", "other": "private"}) == "ok"


@pytest.mark.parametrize("value", [[], None, 42, {"enabled": False}])
def test_skill_shape_does_not_interrupt_agent_context_loading(value, tmp_path):
    from opensquad.skill_loader import load_skills_from_config

    assert load_skills_from_config({"skills": value}, str(tmp_path), str(tmp_path)) == []


def test_large_board_index_retains_blocker_and_supports_scoped_drill_down(project):
    from opensquad._runner._result_formatter import format_result_for_llm

    task = board.upsert_item(
        collab_id=project,
        agent_id="coder",
        item_type="task",
        item_key="ledger",
        extra={
            "structured": True,
            "subtasks": [
                {"id": "st_ledger_1", "title": "对账", "status": "blocked", "progress": 40, "note": "缺少退款回执"}
            ],
        },
    )
    private = board.upsert_item(
        collab_id=project,
        agent_id="pm",
        item_type="plan",
        content="hidden",
        visibility="private",
    )
    for n in range(15):
        board.upsert_item(
            collab_id=project,
            agent_id="pm",
            item_type="discussion",
            item_key=f"note-{n}",
            content=f"报告-{n} " + "细节" * 9000 + "全文结束",
        )
    all_rows = tools.board_list(project)
    assert all_rows["count"] == 16
    compact = format_result_for_llm(all_rows, tool_name="collaboration__board_list")
    assert len(compact) < 17000 and task["id"] in compact and "缺少退款回执" in compact
    assert "全文结束" not in compact and "hidden" not in compact
    assert format_result_for_llm(all_rows, tool_name="other.board_list") == str(all_rows)
    assert tools.board_list(project, item_id=private["id"])["count"] == 0
    page = tools.board_list(project, item_type="discussion", offset=2, limit=3)
    assert page["total"] == 15 and page["items"] == all_rows["items"][2:5]
    full = tools.board_list(project, item_id=page["items"][0]["id"])
    assert full["count"] == 1 and "全文结束" in format_result_for_llm(full, tool_name="collaboration.board_list")
    assert tools.board_list(project, agent_id="coder")["count"] == 1


@pytest.mark.parametrize("limit", [1, 16, 17, 18, 90, 900, 1499, 5000, 50000])
def test_result_truncation_obeys_even_small_budgets(limit):
    from opensquad._runner._result_formatter import truncate_result_text

    text = "head" + "x" * 60000 + "tail"
    rendered = truncate_result_text(text, limit)
    assert len(rendered) <= limit
    if limit >= 90:
        assert rendered.startswith("head") and rendered.endswith("tail") and "truncated" in rendered


def test_busy_thread_advises_batching_without_silencing_mentions_or_dropping_reports(project, monkeypatch):
    attempts = []
    monkeypatch.setattr(
        tools, "_deliver_to_agents", lambda **kw: attempts.append(kw["members"]) or {"notified": kw["members"]}
    )
    for n in range(7):
        receipt = tools.post_task_message(project, f"第 {n} 轮，邮箱 pm@example.test", kind="progress")
    assert not attempts and "kind='progress'" not in receipt["hint"]
    receipt = tools.post_task_message(project, "@qa 请核对第 8 轮", kind="progress")
    assert attempts == [["qa"]] and "kind='progress'" in receipt["hint"]
    notes = [row for row in board.list_items(collab_id=project) if row["item_type"] == "discussion"]
    assert len(notes) == 8 and not any("busy_thread" in row for row in notes)


def test_missing_mention_does_not_wake_unrelated_members(project, monkeypatch):
    attempts = []
    monkeypatch.setattr(
        tools, "_deliver_to_agents", lambda **kw: attempts.append(kw["members"]) or {"notified": kw["members"]}
    )
    posted = tools.post_task_message(project, "@reviewer 评审")
    assert not attempts
    assert posted["unresolved_mentions"] == ["reviewer"]
    assert "invite_members" in posted["warning"]
    posted = tools.post_task_message(project, "@coder @reviewer 请检查")
    assert posted["notified"] == ["coder"] and posted["posted_at"]
    assert attempts == [["coder"]]
    board.mark_participant(collab_id=project, agent_id="late", name="reviewer", state="accepted")
    posted = tools.post_task_message(project, "@reviewer 评审")
    assert posted["notified"] == ["late"] and not posted["unresolved_mentions"]


@pytest.mark.asyncio
async def test_supervisor_reschedules_for_remaining_inactivity(monkeypatch):
    from opensquad import task_supervisor as module

    clock = [100.0]
    waits = []
    injected = []
    supervisor = TaskSupervisor()
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(supervisor, "_send_heartbeat", lambda *a, **kw: None)
    monkeypatch.setattr(supervisor, "_inject_checkin_message", lambda *a: injected.append(clock[0]))
    task_id = "deadline"
    supervisor._current = module._SupervisedTask(task_id, "check build", check_interval=240)

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            clock[0] += 2
            supervisor.report_activity()
            clock[0] += seconds - 2
        elif len(waits) == 2:
            clock[0] += seconds
        else:
            supervisor.complete()

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    await supervisor._monitor_loop(task_id)
    assert waits == [240, 2, 240]
    assert injected == [342]
