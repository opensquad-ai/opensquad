"""Agent-facing progressive context tools (``ctx__*``).

These are the read-only surface over :mod:`opensquad.context_index`. Every
layer returns locators plus short text, so an agent can see all of its own
history without paying for whole transcripts:

    projects -> sessions -> brief (L1) -> turn (L2) -> search / tasks

``tag_project`` is the only write, and it writes INDEX METADATA ONLY — it never
modifies a session file or SessionManager state. Session rename / archive /
delete are deliberately out of scope for P0.

The index is opened per call (cheap: SQLite open + mtime scan). No module-level
cached instance, so a hot reload of built-in tools cannot leave a stale path.
"""

from __future__ import annotations

import os
from typing import Any


def _sibling_roots() -> list[tuple[str, str, str]]:
    """Other agents under the same workspace, for P3 cross-agent scope."""
    from opensquad.system_config import syscfg

    try:
        sessions = syscfg.workspace_sessions_dir()
    except Exception:
        return []
    data_dir = os.path.dirname(sessions)
    parent = os.path.dirname(os.path.dirname(data_dir))
    roots: list[tuple[str, str, str]] = []
    if not os.path.isdir(parent):
        return roots
    for name in sorted(os.listdir(parent)):
        sd = os.path.join(parent, name, "data", "sessions")
        hd = os.path.join(parent, name, "data", "ai_his_talk")
        if not os.path.isdir(sd):
            continue
        if os.path.abspath(sd) == os.path.abspath(sessions):
            continue
        roots.append((name, sd, hd))
    return roots


def _index():
    """Build an index bound to THIS agent's real session directories."""
    from opensquad.context_index import ContextIndex
    from opensquad.session_manager import get_session_manager
    from opensquad.system_config import syscfg

    sm = get_session_manager()
    db_dir = syscfg.workspace_data_dir(".opensquad")
    os.makedirs(db_dir, exist_ok=True)
    return ContextIndex(
        db_path=os.path.join(db_dir, "context_index.db"),
        save_dir=sm.save_dir,
        history_dir=sm.history_dir,
        extra_roots=_sibling_roots(),
    )


def list_projects() -> dict[str, Any]:
    """List this agent's project folders (index tags, not physical directories).

    Returns project name, session count and last activity. Start here: it is
    the cheapest way to see what work exists.
    """
    try:
        return _index().projects()
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def list_sessions(project: str = "", cursor: int = 0, limit: int = 20) -> dict[str, Any]:
    """List sessions in a project (or all), newest first.

    Args:
        project: Filter by project name from list_projects(). Empty = all.
        cursor: Pagination offset from a previous call's next_cursor.
        limit: Max rows (default 20, max 100).

    Returns sid, title, preview, origin, turn count and next_cursor.
    """
    try:
        return _index().sessions(project=project, cursor=cursor, limit=limit)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def session_brief(sid: str, cursor: int = 0, limit: int = 20) -> dict[str, Any]:
    """L1: the conversation's main thread — user input + final answer per turn.

    This is the cheapest way to understand a whole session. Intermediate
    assistant text, tool calls, thinking and plans are NOT here; use
    ``turn_detail(sid, turn_id)`` with the returned turn_id to drill into them.

    Args:
        sid: Session id from list_sessions().
        cursor: Turn offset from a previous call's next_cursor.
        limit: Max turns (default 20, max 100).
    """
    if not (sid or "").strip():
        return {"status": "error", "message": "sid 不能为空（用 list_sessions() 查询）"}
    try:
        return _index().brief(sid.strip(), cursor=cursor, limit=limit)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def turn_detail(
    sid: str,
    turn_id: str = "",
    types: str = "",
    offset: int = 0,
    limit: int = 30,
    depth: int = 0,
) -> dict[str, Any]:
    """L2: what the agent actually did inside a turn — tools, thinking, plans, status.

    Args:
        sid: Session id.
        turn_id: Turn handle from session_brief() or search_context(). Empty = whole session.
        types: Comma-separated kind filter, e.g. "tool_call,tool_result,thought".
               Empty = all kinds.
        offset: Detail offset from a previous call's next_offset.
        limit: Max rows (default 30, max 100).
        depth: 0 = all details (default); 2 = tool names only;
               3 = + tool results; 4 = + thinking / plans / status.
    """
    if not (sid or "").strip():
        return {"status": "error", "message": "sid 不能为空（用 list_sessions() 查询）"}
    wanted = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    try:
        return _index().turn(
            sid.strip(),
            turn_id=(turn_id or "").strip(),
            types=wanted,
            offset=offset,
            limit=limit,
            depth=(depth or None),
        )
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def search_context(
    query: str,
    layer: str = "both",
    project: str = "",
    origin: str = "",
    limit: int = 20,
    scope: str = "self",
) -> dict[str, Any]:
    """Keyword search across all sessions, in L1 / L2 / task definitions.

    Args:
        query: Substring to find (Chinese and English both work).
        layer: "L1" (user input + final answers), "L2" (tool stream / thinking
               / plans / status), "task" (scheduled/parallel definitions),
               "both" or "all".
        project: Optional project filter.
        origin: Optional source filter, e.g. "scheduled_task" / "parallel_task".
        limit: Max hits (default 20, max 100).
        scope: "self" = only this agent (default); "all" = every agent in the
               workspace. Other agent sids carry an agent prefix.

    Returns snippets plus a ready-to-use handle — never full bodies, so a
    broad search cannot blow up the context.
    """
    try:
        return _index().search(
            query=query,
            layer=layer,
            project=project,
            origin=origin,
            limit=limit,
            scope=scope,
        )
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def list_task_runs(kind: str = "all", limit: int = 20) -> dict[str, Any]:
    """List scheduled-task executions and parallel sub-agent jobs.

    Both map onto the same session model: follow the returned sid with
    session_brief() / turn_detail() / search_context() to read what the task actually did.

    Args:
        kind: "all" | "scheduled" | "parallel".
        limit: Max rows (default 20, max 100).
    """
    try:
        return _index().tasks(kind=kind, limit=limit)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def tag_session_project(sid: str, project: str) -> dict[str, Any]:
    """Label a session's project in the index (metadata only).

    A tag overrides the automatic project guess, but it NEVER moves or edits
    the session file. Use it to organise sessions without touching history.

    Args:
        sid: Session id.
        project: Project name to assign.
    """
    try:
        return _index().tag_project(sid, project)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def task_detail(kind: str, task_id: str, detail_limit: int = 20) -> dict[str, Any]:
    """P1: full task definition / run history, and a parallel job's tool stream.

    Args:
        kind: "scheduled" | "parallel".
        task_id: Task id from list_task_runs() or a TASK search hit.
        detail_limit: Max tool-stream rows for a parallel job (default 20).
    """
    try:
        return _index().task_detail(kind=kind, task_id=task_id, detail_limit=detail_limit)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def list_agents() -> dict[str, Any]:
    """P3: agents represented in this workspace's index, with session counts."""
    try:
        return _index().list_agents()
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def recall_context(query: str, limit: int = 5, scope: str = "self", token_budget: int = 4096) -> dict[str, Any]:
    """P3: ONE call that gathers relevant history instead of drilling layer by layer.

    Searches L1 + L2 + task definitions, then follows each hit to collect a
    compact bundle of turns / tool details / task info. Use this when you need
    to remember what happened before without spending a tool call per layer.

    Args:
        query: What to recall (Chinese/English substring).
        limit: Max context bundles (default 5).
        scope: "self" or "all" (cross-agent).
        token_budget: Estimated context token budget (default 4096, maximum 16384).
    """
    try:
        return _index().recall(query=query, limit=limit, scope=scope, token_budget=token_budget)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def find_related_sessions(sid: str, limit: int = 5) -> dict[str, Any]:
    """P3: surface other sessions that discussed the same topic as this one.

    Uses the newest user input of ``sid`` as the query and returns other
    sessions (any agent in the workspace), so prior work on the same subject
    is visible without an explicit search command.

    Args:
        sid: Current session id.
        limit: Max related sessions (default 5).
    """
    try:
        return _index().related_sessions(sid=sid, limit=limit)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def rename_session(sid: str, title: str) -> dict[str, Any]:
    """P2: rename a session through SessionManager's API.

    This is the ONLY sanctioned write path: no session file is opened for
    writing here. Sessions with a locked title keep their title.

    Args:
        sid: Session id from list_sessions().
        title: New title.
    """
    from opensquad.session_manager import get_session_manager

    sid = (sid or "").strip()
    title = (title or "").strip()
    if not sid or not title:
        return {"status": "error", "message": "sid 与 title 都不能为空"}
    try:
        sm = get_session_manager()
        if sid != sm.get_current_session_id() and sm.get_session_history(sid) is None:
            return {"status": "error", "message": f"会话 {sid} 不存在"}
        sm.set_title(title, sid=sid)
        idx = _index()
        idx.refresh(force=True)
        return {"status": "success", "sid": sid, "title": title, "api": "SessionManager.set_title"}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def delete_session(sid: str, confirm: bool = False) -> dict[str, Any]:
    """P2: delete a HISTORY session through SessionManager's API.

    Guard rails: an explicit ``confirm=True`` is required, and the current /
    focused session can never be deleted (it may hold in-flight work).

    Args:
        sid: Session id from list_sessions().
        confirm: Must be true — this permanently removes history.
    """
    from opensquad.session_manager import get_session_manager

    sid = (sid or "").strip()
    if not sid:
        return {"status": "error", "message": "sid 不能为空"}
    if not confirm:
        return {"status": "error", "message": "删除需显式 confirm=True（不可撤销）"}
    try:
        sm = get_session_manager()
        if sid == sm.get_current_session_id() or sid == sm.get_focused_session_id():
            return {"status": "error", "message": "当前/聚焦会话不可删除"}
        ok = sm.delete_session(sid)
        if not ok:
            return {"status": "error", "message": f"会话 {sid} 删除失败（可能不存在或非空）"}
        _index().refresh(force=True)
        return {"status": "success", "sid": sid, "api": "SessionManager.delete_session"}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def session_trace(
    sid: str,
    depth: int = 1,
    cursor: int = 0,
    limit: int = 10,
    process_limit: int = 20,
) -> dict[str, Any]:
    """A session's execution record at a chosen depth (the cheap way to inspect a run).

    Depth ladder — each level ADDS to the previous one:
      1  user input + agent final answer            (smallest, start here)
      2  + tool invocation NAMES                   (what the agent did)
      3  + tool call RESULTS                      (what came back)
      4  + deep thinking / plans / process output / status changes

    Args:
        sid: Session id from list_sessions() or a task run.
        depth: 1..4 (default 1). Out-of-range values are clamped.
        cursor: Turn offset from next_cursor.
        limit: Max turns (default 10).
        process_limit: Max process rows per turn (default 20).
    """
    try:
        return _index().trace(
            sid=sid,
            depth=depth,
            cursor=cursor,
            limit=limit,
            process_limit=process_limit,
        )
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def task_trace(
    kind: str,
    task_id: str,
    depth: int = 2,
    run_limit: int = 3,
    turn_limit: int = 10,
) -> dict[str, Any]:
    """Execution process records of a scheduled task or a parallel job.

    Scheduled executions each produced their own session — their conversations
    and tool streams are returned through the SAME depth ladder as
    session_trace(). Parallel jobs are read from their job_id-tagged events.

    Args:
        kind: "scheduled" | "parallel".
        task_id: Task id from list_task_runs() or task_detail().
        depth: 2..4 (default 2 = tool names; 3 adds results, 4 adds thinking).
        run_limit: Max scheduled executions to return (default 3).
        turn_limit: Max turns per execution / max stream rows multiplier.
    """
    try:
        return _index().task_trace(
            kind=kind,
            task_id=task_id,
            depth=depth,
            run_limit=run_limit,
            turn_limit=turn_limit,
        )
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def project_trace(
    project: str = "",
    depth: int = 1,
    session_limit: int = 10,
    turns_per_session: int = 5,
    cursor: int = 0,
) -> dict[str, Any]:
    """ALL sessions in a project, with their process records, in ONE call.

    Use this instead of calling session_trace() once per sid. Hard caps keep a
    large project from flooding the context: at most 20 sessions, 20 turns each,
    and the same per-depth text limits.

    Args:
        project: Project name from list_projects(). Empty = all projects.
        depth: 1..4 (see session_trace).
        session_limit: Max sessions per call (default 10, hard cap 20).
        turns_per_session: Max turns per session (default 5, hard cap 20).
        cursor: Session offset from next_cursor.
    """
    try:
        return _index().project_trace(
            project=project,
            depth=depth,
            session_limit=session_limit,
            turns_per_session=turns_per_session,
            cursor=cursor,
        )
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def index_stats() -> dict[str, Any]:
    """Index sizes and refresh timestamp (for debugging)."""
    try:
        return _index().stats()
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
