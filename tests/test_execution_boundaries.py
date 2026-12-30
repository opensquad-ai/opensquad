"""A switch of task, endpoint or launch directory must not silently retarget a command."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from opensquad.cli import api_client
from opensquad.tasks import hooks
from opensquad.tasks.task_scheduler import Task, TaskBlockedError
from opensquad.utils import path_utils
from opensquad.workspace import worktree_manager


def test_login_scoped_to_gateway_and_proxy_mount(monkeypatch):
    monkeypatch.setattr(
        api_client, "load_credentials", lambda: {"gateway_url": "https://A.invalid/team/", "token": "one"}
    )
    assert api_client.GatewayClient("https://a.invalid:443/team").token == "one"
    for target in [
        "http://a.invalid/team",
        "https://a.invalid:81/team",
        "https://b.invalid/team",
        "https://a.invalid/Team",
    ]:
        assert "Authorization" not in api_client.GatewayClient(target)._headers()
        assert api_client.GatewayClient(target, token="two").token == "two"


def test_local_project_requires_confirmation_and_remote_never_gets_local_path(tmp_path):
    folder = tmp_path / "中文 项目"
    folder.mkdir()
    calls = []

    def bind(path, payload):
        calls.append((path, payload))
        return {"status": "success", **payload}

    c = SimpleNamespace(gateway_url="http://localhost:9876", admin_put=bind)
    assert api_client.bind_launch_directory(c, "demo", "s1", str(folder)) == str(folder)
    assert calls == [("agents/demo/working-directory", {"path": str(folder), "session_id": "s1"})]
    for reply in [
        None,
        {"status": "success", "path": str(tmp_path)},
        {"status": "success", "path": str(folder), "session_id": "s2"},
    ]:
        c.admin_put = lambda *args, reply=reply: reply
        with pytest.raises(ValueError):
            api_client.bind_launch_directory(c, "demo", "s1", str(folder))
    c.gateway_url = "https://remote.invalid"
    c.admin_put = lambda *_: pytest.fail("sent client path to remote")
    assert api_client.bind_launch_directory(c, "demo", "s1", str(folder)) is None


def test_isolation_failure_never_falls_back_to_source(tmp_path, monkeypatch):
    def fail(task_id):
        raise OSError("locked")

    monkeypatch.setattr(worktree_manager, "manager_for", lambda *_: SimpleNamespace(create=fail))
    monkeypatch.setattr(worktree_manager.WorktreeManager, "enabled", lambda: True)
    with pytest.raises(TaskBlockedError, match="locked"):
        hooks._prepare_worktree(Task(task_id="blocked"), str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
async def test_parallel_task_project_survives_turn_start_and_cancellation(tmp_path, monkeypatch, order):
    from opensquad.input_hub import input_hub
    from opensquad.session_parallel import TurnLocal, reset_turn_local, set_turn_local
    from opensquad.tools import filesystem, system

    monkeypatch.setattr(input_hub, "agent_dir", str(tmp_path / "agent"))
    monkeypatch.setattr(input_hub, "current_session_id", "", raising=False)
    monkeypatch.setattr(filesystem, "_EXTRA_ALLOWED_DIRS", [])
    monkeypatch.setattr(filesystem, "_publish_allowed_dirs", lambda: None)
    monkeypatch.setattr(hooks, "_create_session", lambda task: "sid-" + task.task_id)
    monkeypatch.setattr(hooks, "_prepare_worktree", lambda task, base: base)
    default = path_utils.get_session_cwd_override()
    both = asyncio.Barrier(2)

    async def worker(name):
        project = tmp_path / name
        project.mkdir()
        task = Task(task_id=name, base_dir=str(project))
        async with hooks._task_env(task) as (sid, _):
            token = set_turn_local(TurnLocal(sid=sid))
            try:
                await both.wait()
                input_hub._check_session_cwd(sid)
                root = await asyncio.to_thread(system._resolve_working_directory, None)
                assert os.path.samefile(root, project)
                (Path(root) / "marker").write_text(name)
                if name == "b":
                    raise asyncio.CancelledError
            finally:
                reset_turn_local(token)

    results = await asyncio.wait_for(asyncio.gather(*(worker(name) for name in order), return_exceptions=True), 10)
    outcomes = dict(zip(order, results, strict=True))
    assert outcomes["a"] is None and isinstance(outcomes["b"], asyncio.CancelledError)
    for name in ("a", "b"):
        assert (tmp_path / name / "marker").read_text() == name
        assert not path_utils.get_session_cwd_for("sid-" + name)
    assert path_utils.get_session_cwd_override() == default


@pytest.mark.asyncio
async def test_completed_task_sessions_release_after_durable_writes(tmp_path):
    from opensquad.session_manager import SessionManager

    manager = SessionManager(str(tmp_path / "save"), str(tmp_path / "history"), cache_size=3)
    original = manager.get_focused_session_id()
    ids = []
    manager.start_async_writer()
    try:
        for i in range(20):
            sid = manager.create_parallel_session(origin="scheduled_task")
            ids.append(sid)
            manager.add_message("user", f"消息 {i}", sid=sid)
            manager.release_background_session(sid)
        pinned = manager.create_parallel_session(origin="task")
        manager.release_background_session(pinned)
        manager.ensure_session_loaded(pinned)
        await asyncio.sleep(0.3)
    finally:
        await manager.stop_async_writer()
    assert set(ids).isdisjoint(manager._live_sessions)
    assert pinned in manager._live_sessions
    assert manager.get_focused_session_id() == original
    fresh = SessionManager(str(tmp_path / "save"), str(tmp_path / "history"), cache_size=3)
    assert [fresh.get_session_history(sid)["messages"][0]["content"] for sid in ids] == [f"消息 {i}" for i in range(20)]


def test_failed_snapshot_keeps_the_live_copy(tmp_path, monkeypatch):
    from opensquad.session_manager import SessionManager

    manager = SessionManager(str(tmp_path / "save"), str(tmp_path / "history"))
    sid = manager.create_parallel_session(origin="task")
    monkeypatch.setattr(manager, "_save_session_data", lambda *a, **kw: False)
    manager.release_background_session(sid)
    assert sid in manager._live_sessions


@pytest.mark.asyncio
async def test_chat_receipts_deduplicate_concurrent_replays_and_allow_failed_retry(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/opensquad/gateway/backend"))
    from app.ai_web.websocket import UserWebSocketHandler

    seen = []

    async def forward(agent, data):
        seen.append((agent, data["session_id"]))
        await asyncio.sleep(0)
        return len(seen) > 1

    handler = UserWebSocketHandler()
    registry = SimpleNamespace(send_to_agent=forward)
    message = {"user_id": "a", "client_id": "once", "session_id": "one"}

    async def deliver(**overrides):
        return await handler._forward_chat_once(registry, "demo", {**message, **overrides})

    assert await deliver() == (False, False)
    assert await asyncio.gather(deliver(), deliver()) == [(True, False), (True, True)]
    assert await deliver(user_id="b") == (True, False)
    assert await deliver(session_id="two") == (True, False)
    assert len(seen) == 4


def test_disabled_cli_history_leaves_existing_records_untouched(tmp_path, monkeypatch):
    from opensquad.cli.tui import input_history

    path = tmp_path / "history"
    path.write_text("old", encoding="utf8")
    monkeypatch.setenv("OPENSQUAD_CLI_HISTORY_LIMIT", "0")
    monkeypatch.setattr(input_history, "LIMIT", input_history._history_limit())
    input_history.append_history(str(path), "secret")
    input_history.record_history(str(path), "secret")
    assert input_history.read_history(str(path)) == []
    assert path.read_text(encoding="utf8") == "old"


@pytest.mark.parametrize(("code", "calls"), [(0, 1), (42, 2), (1, 1)])
def test_playwright_probe_only_installs_for_missing_binary(tmp_path, monkeypatch, code, calls):
    from opensquad.launcher import process_manager as pm

    commands = []
    (tmp_path / "playwright_chromium_installed").touch()

    def run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=code if len(commands) == 1 else 0)

    monkeypatch.setattr(pm, "_plugin_python_executable", lambda: "python-test")
    monkeypatch.setattr(pm, "_build_child_process_env", lambda **kw: {})
    monkeypatch.setattr(pm.syscfg, "workspace_metadata_dir", lambda *_: str(tmp_path))
    monkeypatch.setattr(pm.subprocess, "run", run)
    assert pm._ensure_playwright_browser() == (code != 1)
    assert len(commands) == calls
    if calls > 1:
        assert commands[-1][-2:] == ["install", "chromium"]


def test_copy_workspace_cannot_copy_its_own_staging_tree(tmp_path, monkeypatch):
    from opensquad import _syscfg

    project = tmp_path / "project"
    project.mkdir()
    root = project / "data" / "os-tasks"
    (project / "input.txt").write_text("original")
    monkeypatch.setattr(worktree_manager, "manager_for", lambda _: None)
    monkeypatch.setattr(worktree_manager.syscfg, "workspace_data_dir", lambda *_: str(root))
    monkeypatch.setattr(_syscfg, "raw", lambda: {"worktree": {"copy_fallback": True}})
    workspace = worktree_manager.prepare_task_workspace(str(project), "one")
    folder = Path(workspace["path"])
    assert (folder / "input.txt").read_text() == "original"
    assert not (folder / "data" / "os-tasks").exists()
    assert list(root.iterdir()) == [folder]


def test_missing_project_stops_file_handler_after_one_error(tmp_path, monkeypatch):
    from opensquad.launcher.management_api._agents import AgentsMixin
    from opensquad.launcher.management_api._filesystem import FilesystemMixin
    from opensquad.utils import project_fs

    replies = []

    class Handler(AgentsMixin, FilesystemMixin):
        def _send_json(self, data, status=200):
            replies.append((status, data))

        def _resolve_agent_dir_name(self, name):
            return name

    monkeypatch.setattr(project_fs, "list_dir", lambda *a, **kw: pytest.fail("read after failed project lookup"))
    handler = Handler()
    handler._handle_fs_list("demo", "", str(tmp_path / "gone"))
    assert len(replies) == 1 and replies[0][0] == 404


def test_reopen_while_snapshotting_cancels_eviction(tmp_path, monkeypatch):
    from opensquad.session_manager import SessionManager

    manager = SessionManager(str(tmp_path / "save"), str(tmp_path / "history"))
    sid = manager.create_parallel_session(origin="task")
    snapshot = manager._save_session_data

    def reopen(data, **kwargs):
        assert manager.ensure_session_loaded(sid) is data
        return snapshot(data, **kwargs)

    monkeypatch.setattr(manager, "_save_session_data", reopen)
    manager.release_background_session(sid)
    assert sid in manager._live_sessions
    assert sid not in manager._pending_releases
