"""
Task Checkpoint — Task state persistence utilities.

All writes use atomic rename (write-to-tmp then rename) to prevent
partial/corrupt reads.
"""

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from typing import Any

from opensquad.distributed_lock import SessionLock

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_SECRET = re.compile(
    r"""(?ix)\bsk-[a-z0-9_-]{12,}|(?:\bbearer\s+|\b(?:api[_-]?key|token|password|secret)["']?\s*[:=]\s*["']?)[^\s"',}]+"""
)


def _preview(value: Any, limit: int) -> str:
    return _SECRET.sub("[redacted]", str(value or ""))[:limit]


def _checkpoint_path(agent_dir: str) -> str:
    return os.path.join(agent_dir, "data", "task_checkpoint.json")


# ---------------------------------------------------------------------------
# Atomic write helper
# ---------------------------------------------------------------------------


def _atomic_write_json(path: str, data: dict):
    """Write JSON atomically: write to temp file then rename."""
    dir_name = os.path.dirname(path)
    os.makedirs(dir_name, exist_ok=True)
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=dir_name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, default=str)
        # On Windows, os.rename fails if target exists; use os.replace instead
        os.replace(tmp_path, path)
    except Exception:
        # Best-effort cleanup
        with contextlib.suppress(Exception):
            os.unlink(tmp_path)
        raise


# ---------------------------------------------------------------------------
# Task Checkpoint
# ---------------------------------------------------------------------------


def write_checkpoint(
    agent_dir: str,
    *,
    active: bool = True,
    task_id: str = "",
    original_request: str = "",
    plan: str = "",
    progress_summary: str = "",
    last_turn_id: int = 0,
    last_tool_call: dict[str, Any] | None = None,
    next_input: str = "",
    context_snapshot: str = "",
    session_id: str = "",
    continuation: bool = False,
):
    """
    Write a task checkpoint to disk.

    Called at key points:
    - New user input (task starts)
    - Pre-tool execution
    - Post-tool execution
    - Plan update
    - Task complete / idle (active=False)

    Args:
        agent_dir: Agent root directory
        active: True if task is in-flight; False when cleared
        task_id: Unique task identifier
        original_request: The user's original input that started this task
        plan: Current plan text (from <plan> tag)
        progress_summary: What has been accomplished so far
        last_turn_id: The turn number of the last checkpoint
        last_tool_call: {"name": str, "args": str, "status": "running"|"completed"|"failed", "result_preview": str}
        next_input: The next_input string that would be fed to the next turn
        context_snapshot: Brief summary of conversation context
        session_id: Current session ID
        continuation: Preserve the original request and last plan for this running session.
    """
    if not agent_dir:
        return
    try:
        with _LOCK, _file_lock(agent_dir):
            records = _read_records(agent_dir)
            old = records.pop(session_id, {})
            if not continuation:
                old = {}
            tool = last_tool_call or old.get("last_tool_call")
            if isinstance(tool, dict):
                tool = {k: _preview(tool.get(k), 500) for k in ("name", "args", "status", "result_preview")}
            data = {
                "active": active,
                "ts": time.time(),
                "iso": datetime.now().isoformat(),
                "task_id": task_id or old.get("task_id", ""),
                "original_request": _preview(old.get("original_request") or original_request, 2000),
                "plan": _preview(plan or old.get("plan"), 3000),
                "progress_summary": _preview(progress_summary or old.get("progress_summary"), 2000),
                "last_turn_id": last_turn_id,
                "last_tool_call": tool,
                "next_input": _preview(next_input, 2000),
                "context_snapshot": _preview(context_snapshot, 1000),
                "session_id": session_id,
            }
            _store(agent_dir, data, records)
    except Exception:
        logger.warning("[Recovery] Failed to save checkpoint", exc_info=True)


def _file_lock(agent_dir: str) -> SessionLock:
    return SessionLock("task_checkpoint", timeout=2, lock_dir=os.path.join(agent_dir, "data"))


def _read_records(agent_dir: str) -> dict[str, dict[str, Any]]:
    # Preserve the legacy flat file for single-session agents and diagnostic readers.
    try:
        with open(_checkpoint_path(agent_dir), encoding="utf-8") as f:
            latest = json.load(f)
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(latest, dict):
        return {}
    others = latest.pop("other_sessions", [])
    records = {str(latest.get("session_id") or ""): latest}
    if isinstance(others, list):
        for item in others:
            if isinstance(item, dict):
                records.setdefault(str(item.get("session_id") or ""), item)
    return records


def _store(agent_dir: str, latest: dict, records: dict) -> None:
    # Only keep unfinished siblings. An inactive primary is retained for diagnostics.
    others = [r for r in records.values() if r.get("active") or r.get("queued_by")]
    if others:
        latest["other_sessions"] = others
    _atomic_write_json(_checkpoint_path(agent_dir), latest)


def read_checkpoints(agent_dir: str) -> list[dict[str, Any]]:
    """Return a consistent snapshot, including other sessions still running."""
    try:
        return list(_read_records(agent_dir).values())
    except OSError:
        logger.warning("[Recovery] Cannot read checkpoint", exc_info=True)
        return []


def read_checkpoint(agent_dir: str, session_id: str | None = None) -> dict[str, Any] | None:
    """Read one session or, for compatibility, the most recently written record."""
    return next(
        (r for r in read_checkpoints(agent_dir) if session_id is None or (r.get("session_id") or "") == session_id),
        None,
    )


def mark_checkpoint_queued(agent_dir: str, checkpoint: dict, boot_id: str, destination: str) -> None:
    """Keep a durable copy until the runner starts the queued turn, even across a second crash."""
    sid = str(checkpoint.get("session_id") or "")
    with _LOCK, _file_lock(agent_dir):
        records = _read_records(agent_dir)
        current = records.pop(sid, None)
        if current != checkpoint:
            return  # The runner already picked it up or newer work arrived.
        if not sid and destination and destination not in records:
            current["session_id"] = destination
        # Keep the original timestamp. A restart loop must never make an old request fresh.
        current.update(active=False, queued_by=boot_id)
        _store(agent_dir, current, records)


def clear_checkpoint(agent_dir: str, session_id: str | None = None) -> None:
    """Retire only the specified session, including an explicitly stopped pending handoff."""
    if not agent_dir:
        return
    try:
        with _LOCK, _file_lock(agent_dir):
            records = _read_records(agent_dir)
            if session_id is None:
                session_id = next(iter(records), "")
            current = records.pop(session_id, None)
            if not current or not (current.get("active") or current.get("queued_by")):
                return
            current.pop("queued_by", None)
            current.update(
                active=False, ts=time.time(), iso=datetime.now().isoformat(), cleared_reason="task_completed_or_idle"
            )
            _store(agent_dir, current, records)
    except Exception:
        logger.warning("[Recovery] Cannot retire checkpoint", exc_info=True)


def build_recovery_prompt(checkpoint: dict[str, Any]) -> str:
    """
    Build a recovery prompt from a checkpoint for auto-resume.
    This prompt is injected into input_hub on startup when a crashed task is detected.

    Returns a formatted string that tells the AI to resume its previous task.
    """
    parts = ["[RECOVERY_MODE] Agent restarted after an unexpected shutdown while a task was in progress."]
    parts.append("Please resume the task from where you left off. Verify the environment state before continuing.")
    parts.append("")

    if checkpoint.get("original_request"):
        parts.append("## Original User Request")
        parts.append(checkpoint["original_request"])
        parts.append("")

    if checkpoint.get("plan"):
        parts.append("## Last Known Plan")
        parts.append(checkpoint["plan"])
        parts.append("")

    if checkpoint.get("progress_summary"):
        parts.append("## Progress Before Crash")
        parts.append(checkpoint["progress_summary"])
        parts.append("")

    last_tool = checkpoint.get("last_tool_call")
    if isinstance(last_tool, dict):
        status = last_tool.get("status", "unknown")
        name = last_tool.get("name", "unknown")
        parts.append("## Last Tool Call")
        parts.append(f"- Tool: {name}")
        parts.append(f"- Status: {status}")
        if last_tool.get("args"):
            parts.append(f"- Args: {_preview(last_tool['args'], 500)}")
        if last_tool.get("result_preview"):
            parts.append(f"- Result preview: {_preview(last_tool['result_preview'], 500)}")
        parts.append("")

        if status == "running":
            parts.append("WARNING: The last tool call was still running when the agent crashed.")
            parts.append("Its effects may be partial. Verify the result before proceeding.")
            parts.append("")

    parts.append("## Instructions")
    parts.append("Check existing approvals and assigned work before retrying. Never replay a side effect blindly.")
    parts.append("1. First verify the current state (check files, running processes, etc.)")
    parts.append("2. Determine what was already completed vs. what needs to be redone")
    parts.append("3. Continue the task to completion")
    parts.append("4. Do NOT start over from scratch unless the environment state is inconsistent")

    return "\n".join(parts)
