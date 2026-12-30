"""Progressive cross-session context index (P0).

The agreed rules, locked here:
  - L1 = user input + FINAL assistant answer only; intermediate assistant text
    (msg_type=api_sync) belongs to L2.
  - L2 = tool stream / thinking / process output / plan / status, drill-down by
    turn_id, filterable and paginated.
  - Keyword search covers BOTH layers, returns handles + snippets, not bodies.
  - Project is an index tag, never a physical directory move.
  - Strictly read-only on session files. tag only changes index metadata.
"""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from opensquad.context_index import ContextIndex


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return path


def _session(sid, messages, events, **extra):
    blob = {
        "id": sid,
        "title": "美术资产与描边",
        "messages": messages,
        "events": events,
        "archived_messages": [],
        "archived_events": [],
        "created_at": "2026-11-01T10:00:00",
        "last_updated": "2026-11-01T10:01:20",
    }
    blob.update(extra)
    return blob


MESSAGES = [
    {"role": "user", "content": "帮我查美术资产", "timestamp": "2026-11-01T10:00:00", "message_id": "m1"},
    {"role": "assistant", "content": "正在检查文件", "type": "api_sync", "timestamp": "2026-11-01T10:00:05"},
    {"role": "assistant", "content": "美术资产已放行", "type": "text", "timestamp": "2026-11-01T10:00:30"},
    {"role": "user", "content": "再看描边方案", "timestamp": "2026-11-01T10:01:00", "message_id": "m2"},
    {"role": "assistant", "content": "描边运行时上色", "type": "text", "timestamp": "2026-11-01T10:01:20"},
]
EVENTS = [
    {
        "type": "tool_call",
        "data": "{'name': 'filesystem__replace_in_file', 'output': '改了 3 个文件'}",
        "timestamp": "2026-11-01T10:00:10",
        "turn_id": "0",
    },
    {"type": "thought", "data": {"text": "先确认描边方案"}, "timestamp": "2026-11-01T10:00:15"},
    {"type": "plan", "data": {"text": "Sprint 2 重标时间标签"}, "timestamp": "2026-11-01T10:00:20"},
    {"type": "tool_result", "data": "{'name': 'grep', 'output': 'ok'}", "timestamp": "2026-11-01T10:00:25"},
    {
        "type": "tool_call",
        "data": "{'name': 'qa__run', 'output': '3 passed', 'job_id': 'job-1'}",
        "timestamp": "2026-11-01T10:00:27",
    },
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    save_dir = tmp_path / "sessions"
    history_dir = tmp_path / "ai_his_talk"
    data_dir = tmp_path / "data"
    db_path = data_dir / ".opensquad" / "context_index.db"
    os.makedirs(data_dir, exist_ok=True)

    from opensquad.system_config import syscfg

    monkeypatch.setattr(syscfg, "workspace_data_dir", lambda name: str(data_dir / name))

    current = _write(save_dir / "current_session.json", _session("sess-a", MESSAGES, EVENTS))
    _write(history_dir / "sess-b.json", _session("sess-b", MESSAGES[2:], EVENTS[:2], origin="scheduled_task"))
    _write(
        data_dir / ".opensquad" / "parallel_jobs.json",
        {
            "jobs": [
                {
                    "job_id": "job-1",
                    "label": "QA 夹具",
                    "status": "done",
                    "sid": "sess-a",
                    "started_at": "2026-11-01T09:00:00",
                }
            ]
        },
    )
    _write(
        data_dir / "scheduled_tasks" / "game_designer_scheduled_tasks.json",
        {
            "tasks": [
                {
                    "id": "task-1",
                    "name": "美术资产巡检",
                    "prompt": "检查描边与高光一致性",
                    "enabled": True,
                    "next_run_ts": 1790000000,
                    "run_count": 3,
                }
            ],
            "executions": [
                {
                    "id": "exec-1",
                    "task_id": "task-1",
                    "task_name": "美术资产巡检",
                    "status": "done",
                    "session_id": "sess-b",
                    "started_at": "2026-11-01T08:00:00",
                    "ended_at": "2026-11-01T08:00:30",
                }
            ],
        },
    )
    idx = ContextIndex(str(db_path), str(save_dir), str(history_dir))
    return idx, current, data_dir


# ── L1 / L2 projection ───────────────────────────────────────────────────────


def test_L1_keeps_user_and_final_only(env):
    idx, _, _ = env
    out = idx.brief("sess-a")
    assert out["total"] == 2
    assert out["turns"][0]["user"] == "帮我查美术资产"
    assert out["turns"][0]["final"] == "美术资产已放行"
    assert "正在检查文件" not in json.dumps(out, ensure_ascii=False), "intermediate assistant leaked into L1"


def test_L2_carries_intermediate_text_and_tool_stream(env):
    idx, _, _ = env
    out = idx.turn("sess-a", "sess-a:0")
    blob = json.dumps(out, ensure_ascii=False)
    assert "正在检查文件" in blob
    assert "filesystem__replace_in_file" in blob
    assert "描边方案" in blob
    assert "Sprint 2 重标" in blob
    assert {d["kind"] for d in out["details"]} >= {"message", "tool_call", "thought", "plan"}


def test_L2_can_be_filtered_and_paged(env):
    idx, _, _ = env
    tools = idx.turn("sess-a", "", types=["tool_call", "tool_result"], limit=1)
    # A tool_call is split into a NAME row (depth 2) and a RESULT row (depth 3),
    # so the count is larger than the raw event count — that split is the point
    # of the depth ladder.
    assert tools["total"] >= 3
    assert len(tools["details"]) == 1
    assert tools["next_offset"] == 1
    assert tools["details"][0]["depth"] in (2, 3)


def test_brief_is_paginated(env):
    idx, _, _ = env
    first = idx.brief("sess-a", limit=1)
    assert first["next_cursor"] == 1
    second = idx.brief("sess-a", cursor=1, limit=1)
    assert second["turns"][0]["user"] == "再看描边方案"


# ── search ───────────────────────────────────────────────────────────────────


def test_chinese_search_hits_L1(env):
    idx, _, _ = env
    hit = idx.search("美术资产", layer="L1")
    assert hit["count"] >= 1
    assert "session_brief(" in hit["hits"][0]["handle"]


def test_search_hits_L2_tool_names_and_returns_a_real_handle(env):
    idx, _, _ = env
    hit = idx.search("filesystem__replace_in_file", layer="L2")
    assert hit["count"] >= 1
    assert hit["hits"][0]["layer"] == "L2"
    assert "turn_detail(" in hit["hits"][0]["handle"]


def test_search_layer_filter_is_respected(env):
    idx, _, _ = env
    only_l2 = idx.search("filesystem__replace_in_file", layer="L1")
    assert only_l2["count"] == 0


def test_search_never_returns_whole_bodies(env):
    idx, _, _ = env
    hit = idx.search("美术资产")
    for h in hit["hits"]:
        assert len(h["snippet"]) <= 160


def test_short_query_uses_like_fallback(env):
    idx, _, _ = env
    assert idx.search("QA", layer="L2")["status"] == "success"


# ── projects, tags, origins ──────────────────────────────────────────────────


def test_projects_are_grouped_without_moving_files(env):
    idx, current, _ = env
    before = os.listdir(os.path.dirname(current))
    p = idx.projects()
    assert p["count"] >= 1
    assert os.listdir(os.path.dirname(current)) == before


def test_a_tag_overrides_the_automatic_project(env):
    idx, _, _ = env
    assert idx.tag_project("sess-a", "roguelike")["scope"] == "index-only"
    names = {g["project"] for g in idx.projects()["projects"]}
    assert "roguelike" in names
    listed = idx.sessions(project="roguelike")
    assert [s["sid"] for s in listed["sessions"]] == ["sess-a"]


def test_scheduled_and_parallel_origins_are_visible(env):
    idx, _, _ = env
    p = {g["project"] for g in idx.projects()["projects"]}
    assert "定时任务" in p
    runs = idx.tasks()
    assert runs["count"] == 2
    assert {t["kind"] for t in runs["tasks"]} == {"scheduled", "parallel"}


# ── read-only and incremental ────────────────────────────────────────────────


def test_session_files_are_never_modified(env):
    idx, current, _ = env
    before = hashlib.sha256(open(current, "rb").read()).hexdigest()
    idx.refresh(force=True)
    idx.brief("sess-a")
    idx.turn("sess-a")
    idx.search("描边")
    idx.tag_project("sess-a", "roguelike")
    assert hashlib.sha256(open(current, "rb").read()).hexdigest() == before


def test_refresh_is_incremental(env):
    idx, _, _ = env
    first = idx.refresh()
    assert first["reindexed"] >= 2
    second = idx.refresh()
    assert second["reindexed"] == 0, "unchanged files were re-projected"


def test_db_connections_are_closed(env):
    """`with sqlite3.connect()` only commits; it leaks the handle on Windows."""
    import sqlite3

    idx, _, _ = env
    with idx._db() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_non_session_json_is_ignored(env):
    """Real history dirs also hold turn_summaries.json (a list), not a session."""
    idx, _, _ = env
    _write(idx.history_dir + "/turn_summaries.json", [{"turn": 1}, {"turn": 2}])
    result = idx.refresh(force=True)
    assert result["reindexed"] >= 1
    sids = {s["sid"] for s in idx.sessions()["sessions"]}
    assert "turn_summaries" not in sids
    assert idx.stats()["status"] == "success"


def test_changed_file_is_reindexed(env):
    idx, current, _ = env
    idx.refresh()
    blob = json.load(open(current, encoding="utf-8"))
    blob["messages"].append({"role": "user", "content": "新增一轮", "timestamp": "2026-11-01T10:02:00"})
    _write(current, blob)
    os.utime(current, None)
    assert idx.refresh()["reindexed"] == 1
    assert idx.brief("sess-a")["total"] == 3


# ── registration (the model must actually see the namespace) ─────────────────


def test_ctx_namespace_is_registered_and_visible():
    from opensquad import agents_boot
    from opensquad import registry as registry_mod

    assert agents_boot.TOOL_MODULES.get("ctx") == "opensquad.tools.context_manager"
    assert "ctx" in agents_boot.MANDATORY_TOOLS
    src = open(registry_mod.__file__, encoding="utf-8").read()
    block = src[src.index("HIGH_FREQ_NAMESPACES = {") : src.index("MEDIUM_FREQ_NAMESPACES = {")]
    assert '"ctx"' in block, "ctx is filtered out of the default high schema"


def test_tool_names_are_not_generic():
    from opensquad.tools import context_manager as cm

    public = [n for n in dir(cm) if not n.startswith("_") and callable(getattr(cm, n))]
    for banned in ("search", "tasks", "projects", "sessions", "brief", "turn", "stats"):
        assert banned not in public, f"generic tool name {banned!r} can collide on bare-name lookup"
    assert {"list_projects", "session_brief", "turn_detail", "search_context"} <= set(public)


def test_ctx_tools_reach_the_default_model_schema():
    """A namespace registered but filtered out of `high` is invisible to the model."""
    from opensquad.registry import ToolRegistry
    from opensquad.tools import context_manager as cm

    reg = ToolRegistry()
    reg.register(cm, "ctx", level="core")
    names = {t["function"]["name"] for t in reg.generate_openai_tools("high")}
    assert {
        "ctx__list_projects",
        "ctx__list_sessions",
        "ctx__session_brief",
        "ctx__turn_detail",
        "ctx__search_context",
        "ctx__list_task_runs",
        "ctx__tag_session_project",
    } <= names


def test_parallel_job_manifest_upserts_and_survives_cleanup(tmp_path, monkeypatch):
    """The manifest is durable history, not a mirror of the in-memory dict."""
    import json

    from opensquad.sub_agent_runner import SubAgentJobManager, _JobEntry
    from opensquad.system_config import syscfg

    data_dir = tmp_path / "data"
    monkeypatch.setattr(syscfg, "workspace_data_dir", lambda name: str(data_dir / name))
    mgr = SubAgentJobManager()
    entry = _JobEntry("job-x", "QA 夹具")
    entry.status = "running"
    mgr._jobs["job-x"] = entry
    mgr._persist_job(entry, sid="sess-x")
    entry.status = "done"
    mgr._persist_job(entry, ended=True)

    path = data_dir / ".opensquad" / "parallel_jobs.json"
    rows = json.load(open(path, encoding="utf-8"))["jobs"]
    assert len(rows) == 1, "upsert created duplicate records"
    assert rows[0]["status"] == "done"
    assert rows[0]["sid"] == "sess-x"
    assert rows[0]["ended_at"]

    del mgr._jobs["job-x"]
    assert len(json.load(open(path, encoding="utf-8"))["jobs"]) == 1, "cleanup erased the history"


# ── P1: task depth ───────────────────────────────────────────────────────────


def test_task_definitions_are_searchable(env):
    idx, _, _ = env
    hit = idx.search("描边与高光", layer="TASK")
    assert hit["count"] >= 1
    assert "task_detail(" in hit["hits"][0]["handle"]


def test_parallel_job_labels_are_searchable(env):
    idx, _, _ = env
    hit = idx.search("QA 夹具", layer="TASK")
    assert hit["count"] >= 1
    assert hit["hits"][0]["kind"] == "parallel_job"


def test_task_detail_returns_definition_and_runs(env):
    idx, _, _ = env
    out = idx.task_detail("scheduled", "task-1")
    assert out["status"] == "success"
    assert out["task"]["name"] == "美术资产巡检"
    assert out["run_count"] == 1
    assert out["runs"][0]["session_id"] == "sess-b"


def test_parallel_task_detail_retrieves_its_own_tool_stream(env):
    idx, _, _ = env
    out = idx.task_detail("parallel", "job-1")
    assert out["status"] == "success"
    assert out["stream_count"] >= 1
    assert any("qa__run" in r["text"] for r in out["tool_stream"])


def test_task_runs_carry_definition_fields(env):
    idx, _, _ = env
    runs = idx.tasks()["tasks"]
    scheduled = next(r for r in runs if r["kind"] == "scheduled")
    assert scheduled["enabled"] is True
    assert scheduled["run_count"] == 3
    assert scheduled["ended_at"]


# ── P2: session management through SessionManager ───────────────────────────


class _FakeSM:
    def __init__(self):
        self.calls: list[tuple] = []

    def get_current_session_id(self):
        return "sess-current"

    def get_focused_session_id(self):
        return "sess-current"

    def get_session_history(self, sid):
        return {"messages": []} if sid != "missing" else None

    def set_title(self, title, sid=None):
        self.calls.append(("rename", title, sid))

    def delete_session(self, sid):
        self.calls.append(("delete", sid))
        return True


@pytest.fixture()
def cm_env(monkeypatch):
    import opensquad.session_manager as sm_mod
    from opensquad.tools import context_manager as cm

    fake = _FakeSM()
    monkeypatch.setattr(sm_mod, "get_session_manager", lambda: fake)
    monkeypatch.setattr(cm, "_sibling_roots", lambda: [])
    refreshed = []
    monkeypatch.setattr(
        cm,
        "_index",
        lambda: type("I", (), {"refresh": lambda _self, force=False: refreshed.append(force)})(),
    )
    return cm, fake, refreshed


def test_rename_uses_session_manager_api(cm_env):
    cm, fake, refreshed = cm_env
    out = cm.rename_session("sess-a", "新标题")
    assert out["api"] == "SessionManager.set_title"
    assert fake.calls == [("rename", "新标题", "sess-a")]
    assert refreshed == [True]


def test_rename_rejects_unknown_session(cm_env):
    cm, fake, _ = cm_env
    assert cm.rename_session("missing", "x")["status"] == "error"
    assert fake.calls == []


def test_delete_requires_explicit_confirmation(cm_env):
    cm, fake, _ = cm_env
    assert cm.delete_session("sess-a")["status"] == "error"
    assert fake.calls == []


def test_delete_refuses_current_session(cm_env):
    cm, fake, _ = cm_env
    assert cm.delete_session("sess-current", confirm=True)["status"] == "error"
    assert fake.calls == []


def test_delete_uses_session_manager_api(cm_env):
    cm, fake, refreshed = cm_env
    out = cm.delete_session("sess-a", confirm=True)
    assert out["api"] == "SessionManager.delete_session"
    assert fake.calls == [("delete", "sess-a")]
    assert refreshed == [True]


# ── P3: cross-agent + proactive context ─────────────────────────────────────


@pytest.fixture()
def multi_env(tmp_path, monkeypatch):
    main_sessions = tmp_path / "main" / "data" / "sessions"
    main_history = tmp_path / "main" / "data" / "ai_his_talk"
    data_dir = tmp_path / "main" / "data"
    db = data_dir / ".opensquad" / "context_index.db"
    _write(main_sessions / "current_session.json", _session("sess-main", MESSAGES, EVENTS))
    other_sessions = tmp_path / "other_agent" / "data" / "sessions"
    other_history = tmp_path / "other_agent" / "data" / "ai_his_talk"
    other_msgs = [
        {"role": "user", "content": "帮我查美术资产", "timestamp": "2026-11-02T09:00:00"},
        {"role": "assistant", "content": "另一个 agent 的答复", "type": "text", "timestamp": "2026-11-02T09:00:10"},
    ]
    _write(other_history / "sess-other.json", _session("sess-other", other_msgs, []))
    os.makedirs(data_dir / "scheduled_tasks", exist_ok=True)
    os.makedirs(data_dir / ".opensquad", exist_ok=True)

    from opensquad.system_config import syscfg

    monkeypatch.setattr(syscfg, "workspace_data_dir", lambda name: str(data_dir / name))
    idx = ContextIndex(
        str(db),
        str(main_sessions),
        str(main_history),
        extra_roots=[("other_agent", str(other_sessions), str(other_history))],
    )
    return idx


def test_sibling_agent_sessions_are_namespaced(multi_env):
    idx = multi_env
    sids = {s["sid"] for s in idx.sessions()["sessions"]}
    assert "sess-main" in sids
    assert "other_agent:sess-other" in sids
    assert idx.list_agents()["count"] == 2


def test_search_default_scope_excludes_other_agents(multi_env):
    idx = multi_env
    own = idx.search("美术资产", layer="L1")
    assert own["count"] >= 1
    assert all(h.get("agent") == "self" for h in own["hits"])


def test_search_scope_all_includes_other_agents(multi_env):
    idx = multi_env
    everything = idx.search("美术资产", layer="L1", scope="all")
    assert any(h["sid"].startswith("other_agent:") for h in everything["hits"])


def test_recall_bundles_L1_and_L2_in_one_call(env):
    idx, _, _ = env
    out = idx.recall("描边", limit=5)
    assert out["status"] == "success"
    assert out["count"] >= 2
    assert any("turns" in c for c in out["contexts"]), "L1 hits were not expanded"
    assert any("details" in c for c in out["contexts"]), "L2 hits were not expanded"


def test_related_sessions_excludes_itself(multi_env):
    idx = multi_env
    out = idx.related_sessions("sess-main", limit=5)
    assert out["status"] == "success"
    assert all(r["sid"] != "sess-main" for r in out["related"])


def test_all_p0_to_p3_tools_are_in_the_model_schema():
    from opensquad.registry import ToolRegistry
    from opensquad.tools import context_manager as cm

    reg = ToolRegistry()
    reg.register(cm, "ctx", level="core")
    names = {t["function"]["name"] for t in reg.generate_openai_tools("high")}
    assert {
        "ctx__task_detail",
        "ctx__list_agents",
        "ctx__recall_context",
        "ctx__find_related_sessions",
        "ctx__rename_session",
        "ctx__delete_session",
    } <= names


# ── depth ladder: process records by level ──────────────────────────────────


def _process_text(idx, sid, depth):
    out = idx.trace(sid, depth=depth, limit=10)
    return json.dumps(out, ensure_ascii=False), out


def test_depth1_is_only_user_input_and_final_answer(env):
    idx, _, _ = env
    blob, out = _process_text(idx, "sess-a", 1)
    assert out["depth"] == 1
    assert "帮我查美术资产" in blob
    assert "美术资产已放行" in blob
    assert "process" not in out["turns"][0], "depth 1 must not carry any process rows"
    assert "filesystem__replace_in_file" not in blob


def test_depth2_adds_tool_names_but_no_results(env):
    idx, _, _ = env
    blob, out = _process_text(idx, "sess-a", 2)
    assert "name=filesystem__replace_in_file" in blob
    assert "改了 3 个文件" not in blob, "tool results leaked into depth 2"
    assert any(r["depth"] == 2 for r in out["turns"][0]["process"])
    assert all(r["depth"] <= 2 for r in out["turns"][0]["process"])


def test_depth3_adds_tool_results(env):
    idx, _, _ = env
    blob, out = _process_text(idx, "sess-a", 3)
    assert "改了 3 个文件" in blob
    # "描边方案" also appears in a later USER message, so assert on the
    # thought-only text and on the depth tags instead.
    assert "先确认描边方案" not in blob, "thinking leaked into depth 3"
    assert all(r["depth"] <= 3 for t in out["turns"] for r in t.get("process", []))


def test_depth4_adds_thinking_and_plans(env):
    idx, _, _ = env
    blob, out = _process_text(idx, "sess-a", 4)
    assert "描边方案" in blob
    assert "Sprint 2 重标" in blob
    assert any(r["depth"] == 4 for r in out["turns"][0]["process"])


def test_the_ladder_is_monotonic(env):
    idx, _, _ = env
    counts = [len(_process_text(idx, "sess-a", d)[1]["turns"][0].get("process", [])) for d in (2, 3, 4)]
    assert counts[0] <= counts[1] <= counts[2]
    assert counts[0] < counts[2]


def test_depth_is_clamped(env):
    idx, _, _ = env
    assert idx.trace("sess-a", depth=99)["depth"] == 4
    assert idx.trace("sess-a", depth=-5)["depth"] == 1


def test_turn_detail_honours_depth(env):
    idx, _, _ = env
    shallow = idx.turn("sess-a", depth=2)
    assert all(d["depth"] <= 2 for d in shallow["details"])
    assert all("改了 3 个文件" not in d["text"] for d in shallow["details"])
    full = idx.turn("sess-a")
    assert len(full["details"]) > len(shallow["details"])


def test_depth_rows_have_a_text_cap(env):
    idx, _, _ = env
    blob, _out = _process_text(idx, "sess-a", 4)
    # 800-char cap on thinking rows, 1000 on result rows; no single row is huge.
    assert len(blob) < 20000


# ── task execution records ──────────────────────────────────────────────────


def test_scheduled_task_trace_reuses_the_session_ladder(env):
    idx, _, _ = env
    out = idx.task_trace("scheduled", "task-1", depth=2)
    assert out["status"] == "success"
    assert out["run_count"] == 1
    run = out["runs"][0]
    assert run["session_id"] == "sess-b"
    assert run["trace"]["depth"] == 2
    assert run["trace"]["turns"]


def test_parallel_task_trace_shows_names_only_at_depth2(env):
    idx, _, _ = env
    out = idx.task_trace("parallel", "job-1", depth=2)
    assert out["status"] == "success"
    assert out["stream_count"] >= 1
    blob = json.dumps(out, ensure_ascii=False)
    assert "name=qa__run" in blob
    assert "3 passed" not in blob, "tool result leaked into depth 2"
    deep = idx.task_trace("parallel", "job-1", depth=3)
    assert "3 passed" in json.dumps(deep, ensure_ascii=False)


def test_task_trace_rejects_bad_kind(env):
    idx, _, _ = env
    assert idx.task_trace("bogus", "x")["status"] == "error"


# ── whole-project batch queries ─────────────────────────────────────────────


def test_project_trace_returns_all_sessions_in_one_call(env):
    idx, _, _ = env
    out = idx.project_trace(depth=1, session_limit=10)
    assert out["status"] == "success"
    assert out["total_sessions"] >= 2
    assert {s["sid"] for s in out["sessions"]} >= {"sess-a", "sess-b"}
    assert all("process" not in s["trace"]["turns"][0] for s in out["sessions"] if s["trace"]["turns"])


def test_project_trace_filters_and_expands_depth(env):
    idx, _, _ = env
    idx.tag_project("sess-a", "roguelike")
    out = idx.project_trace(project="roguelike", depth=2)
    assert out["total_sessions"] == 1
    assert out["sessions"][0]["sid"] == "sess-a"
    assert "name=filesystem__replace_in_file" in json.dumps(out, ensure_ascii=False)


def test_project_trace_is_bounded(env):
    idx, _, _ = env
    out = idx.project_trace(depth=4, session_limit=1, turns_per_session=1)
    assert len(out["sessions"]) <= 1
    for s in out["sessions"]:
        assert len(s["trace"]["turns"]) <= 1


def test_projects_expose_the_source_folder(env, tmp_path):
    idx, current, _ = env
    blob = json.load(open(current, encoding="utf-8"))
    blob["project_dir"] = str(tmp_path / "my_game")
    json.dump(blob, open(current, "w", encoding="utf-8"), ensure_ascii=False)
    os.utime(current, None)
    idx.refresh()
    folders = [g["folder"] for g in idx.projects()["projects"] if g["folder"]]
    assert any("my_game" in f for f in folders)


def test_depth_tools_are_visible_in_the_model_schema():
    from opensquad.registry import ToolRegistry
    from opensquad.tools import context_manager as cm

    reg = ToolRegistry()
    reg.register(cm, "ctx", level="core")
    names = {t["function"]["name"] for t in reg.generate_openai_tools("high")}
    assert {
        "ctx__session_trace",
        "ctx__task_trace",
        "ctx__project_trace",
    } <= names


def test_recall_uses_matching_turn_and_deduplicates_windows(env):
    idx, current, _ = env
    messages = []
    for n in range(7):
        needle = " needle" if n == 5 else ""
        messages.extend(
            [
                {"role": "user", "content": f"prompt {n}{needle}"},
                {"role": "assistant", "content": f"answer {n}{needle}"},
            ]
        )
    _write(current, _session("sess-a", messages, []))
    out = idx.recall("needle")
    assert out["count"] == 1
    hit = out["contexts"][0]
    assert hit["turn_id"] == "sess-a:5"
    assert [t["idx"] for t in hit["turns"]] == [4, 5, 6]
    all_turns = [t["turn_id"] for h in idx.recall("prompt", limit=10)["contexts"] for t in h["turns"]]
    assert len(all_turns) == len(set(all_turns)) == 7
    for context in idx.recall("prompt", limit=10)["contexts"]:
        assert context["turn_id"] in {t["turn_id"] for t in context["turns"]}
    assert not idx.recall("needle", token_budget=1)["contexts"]


def test_recall_centres_late_tool_match(env):
    idx, current, _ = env
    events = [
        {"type": "thought", "data": {"text": f"phase-{n:02d}"}, "timestamp": "2026-11-01T10:00:05"} for n in range(15)
    ]
    _write(current, _session("sess-a", MESSAGES, events))
    result = idx.recall("phase-12")
    assert any("phase-12" in row["text"] for row in result["contexts"][0]["details"])


def test_batches_refresh_only_once_and_do_not_cache_between_calls(env, monkeypatch):
    idx, _, _ = env
    refresh = idx.refresh
    calls = []

    def record(*args, **kw):
        calls.append(True)
        return refresh(*args, **kw)

    monkeypatch.setattr(idx, "refresh", record)
    for action in (
        lambda: idx.project_trace(depth=3),
        lambda: idx.recall("描边"),
        lambda: idx.task_trace("scheduled", "task-1"),
        lambda: idx.related_sessions("sess-a"),
    ):
        calls.clear()
        assert action()["status"] == "success"
        assert len(calls) == 1


def test_task_manifest_cache_survives_reopen_and_partial_writes(env, monkeypatch):
    idx, _, data_dir = env
    idx.refresh()
    path = data_dir / "scheduled_tasks" / "game_designer_scheduled_tasks.json"
    queries = []
    again = ContextIndex(idx.db_path, idx.save_dir, idx.history_dir)
    connect = again._connect

    def record():
        connection = connect()
        connection.set_trace_callback(queries.append)
        return connection

    monkeypatch.setattr(again, "_connect", record)
    assert again.search("美术资产巡检", layer="TASK")["count"] == 1
    assert not any("DELETE FROM fts WHERE layer" in sql for sql in queries)
    path.write_text("{", encoding="utf8")
    assert again.search("美术资产巡检", layer="TASK")["count"] == 1
    _write(str(path), {"tasks": [{"id": "new", "name": "new-task"}], "executions": [{"session_id": "sess-a"}]})
    assert again.search("new-task", layer="TASK")["count"] == 1
    assert again.search("美术资产巡检", layer="TASK")["count"] == 0
    assert again.search("查美术", origin="scheduled_task")["count"] == 1
    path.unlink()
    assert again.search("new-task", layer="TASK")["count"] == 0
    assert again.search("查美术", origin="parallel_task")["count"] == 1


def test_legacy_details_table_migrated_before_index(tmp_path):
    import sqlite3

    path = str(tmp_path / "legacy.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE details(id INTEGER PRIMARY KEY,sid TEXT,turn_id TEXT,kind TEXT,ts TEXT,text TEXT)")
    c.close()
    idx = ContextIndex(path, str(tmp_path / "sessions"), str(tmp_path / "history"))
    with idx._db() as conn:
        assert "job_id" in [r[1] for r in conn.execute("pragma table_info(details)")]
        assert "idx_details_job" in [r[1] for r in conn.execute("pragma index_list(details)")]


def test_session_paging_and_search_filter_before_limit(env):
    idx, _, _ = env
    idx.tag_project("sess-b", "B")
    assert idx.search("描边", project="B", limit=1)["hits"][0]["sid"] == "sess-b"
    assert idx.sessions(cursor=1, limit=1)["total"] == 2
    assert idx.sessions(cursor=2, limit=1)["sessions"] == []
    assert idx.turn("sess-a", types=["tool_result"], offset=99, limit=1)["details"] == []
    assert idx.search("%")["count"] == 0


def test_current_projection_reused_after_reopen_and_preserved_during_save(env, monkeypatch):
    idx, current, _ = env
    idx.refresh()
    opened = []
    load = json.load

    def track(f, *args, **kwargs):
        opened.append(str(f.name))
        return load(f, *args, **kwargs)

    monkeypatch.setattr(json, "load", track)
    again = ContextIndex(idx.db_path, idx.save_dir, idx.history_dir)
    assert again.brief("sess-a")["total"] == 2
    assert str(current) not in opened
    with open(current, "w", encoding="utf8") as stream:
        stream.write("{")
    assert again.brief("sess-a")["total"] == 2
    _write(current, _session("sess-new", MESSAGES, EVENTS))
    assert again.brief("sess-new")["total"] == 2


def test_simultaneous_readers_share_scans_and_next_call_sees_new_data(env, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    idx, _, _ = env
    readers = [ContextIndex(idx.db_path, idx.save_dir, idx.history_dir) for _ in range(4)]
    # Force all four requests to arrive before any scan starts.
    barrier = threading.Barrier(4)
    gate = idx._gate
    original = gate.lock
    local = threading.local()
    scans = []
    refresh = ContextIndex.refresh

    class Lock:
        def __enter__(self):
            if not getattr(local, "started", False):
                local.started = True
                barrier.wait(timeout=10)
            original.acquire()

        def __exit__(self, *args):
            original.release()

    def count(self, *args, **kwargs):
        scans.append(self.db_path)
        return refresh(self, *args, **kwargs)

    monkeypatch.setattr(ContextIndex, "refresh", count)
    for reader in readers:
        monkeypatch.setattr(reader, "_lock", Lock())
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda r: r.search("new_keyword")["count"], readers))
    assert results == [0] * 4
    assert len(scans) == 1
    _write(
        os.path.join(idx.history_dir, "new-id.json"),
        _session("new-id", [{"role": "user", "content": "new_keyword"}], []),
    )
    assert idx.search("new_keyword")["count"] == 1
