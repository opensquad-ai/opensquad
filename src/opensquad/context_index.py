"""Progressive, read-only index over one agent's sessions.

The data already lives in ``data/sessions/*.json`` and
``data/ai_his_talk/{sid}.json`` (SessionManager's save_dir / history_dir).
What was missing is a cheap way to see it without loading whole transcripts:

    projects -> sessions -> L1 turns -> L2 turn details -> keyword search

Design rules (agreed 2026-11-07):

* **Projection, not a copy.** Sessions stay where they are. The index stores
  short text plus locators; ``turn_detail`` can go back to the session file
  when the full body is needed.
* **Project is a tag, not a directory.** Moving session files into per-project
  folders would break SessionManager / AgentSessionReader path assumptions and
  reintroduce the disk-vs-memory drift we fixed repeatedly. Tags live here.
* **Strictly read-only on sessions.** The only thing this module ever writes
  is its own SQLite file. ``tag_project`` changes index metadata, not history.
* **FTS5 trigram** gives Chinese substring matching with no extra dependency
  (``sqlite3`` is stdlib; trigram needs SQLite >= 3.34).

L1 (brief) is the user input and the FINAL assistant answer of each turn.
Intermediate assistant messages (``msg_type=api_sync``, written by
chat_api.py:839) and tool-result messages belong to L2, following the same
judgement as ``demoteIntermediateAssistantMessages`` in the frontend.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import sqlite3
import threading
import time
import weakref
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable

# Text budgets: every layer returns locators + short text, never whole bodies.
BRIEF_TEXT_LIMIT = 300
DETAIL_TEXT_LIMIT = 2000
SNIPPET_LIMIT = 120
MAX_LIMIT = 100
# Per-row text caps on the depth ladder. Names are tiny, results and thinking
# are not: cap them so a depth-4 trace cannot flood the model context.
DEPTH_TEXT_LIMIT = {2: 200, 3: 1000, 4: 800}
DEPTH_MEANING = {
    1: "用户输入 + agent 最终输出",
    2: "+ 工具流调用名称",
    3: "+ 工具调用返回结果",
    4: "+ 深度思考 / 计划 / 过程输出 / 状态",
}

# Message types that are process, not conversation.
_NON_PRIMARY_MSG_TYPES = frozenset({"api_sync", "tool_result", "context_summary"})

_L2_EVENT_TYPES = frozenset(
    {
        "tool_call",
        "tool_result",
        "thought",
        "process_output",
        "plan",
        "prompt_update",
        "option",
        "info",
        "turn_usage",
        "turn_summary",
        "state",
    }
)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value)


def _event_data(evt: dict) -> dict:
    """Persisted event payloads are often a Python dict repr, not JSON."""
    raw = evt.get("data")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = ast.literal_eval(raw)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, SyntaxError):
            pass
        return {"text": raw}
    return {}


def _event_body(evt: dict) -> str:
    """Readable text from a persisted event whose ``data`` may be a dict repr."""
    raw = evt.get("data")
    data = _event_data(evt)
    if not data and raw is not None:
        data = {"text": _text(raw)}

    parts: list[str] = []
    for key in ("name", "tool", "text", "content", "output", "command", "summary", "status"):
        val = data.get(key)
        if val not in (None, ""):
            parts.append(f"{key}={_text(val)}")
    if not parts:
        parts.append(_text(raw))
    return " | ".join(parts)


def _clip(s: str, limit: int) -> str:
    s = _text(s).strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f" …(+{len(s) - limit})"


# Depth ladder for an agent's process record. Each level ADDS to the previous
# one, so a caller pays only for the detail it actually needs:
#   1  user input + final answer                (turns table, no details)
#   2  + tool invocation NAMES                  (tool_call, name only)
#   3  + tool RESULTS                          (tool_result / output)
#   4  + thinking, plans, process output, status
DEPTH_TOOL_NAME = 2
DEPTH_TOOL_RESULT = 3
DEPTH_THINKING = 4
THINKING_KINDS = frozenset(
    {
        "thought",
        "think",
        "reasoning",
        "plan",
        "process_output",
        "info",
        "option",
        "prompt_update",
        "state",
        "turn_usage",
        "turn_summary",
    }
)


def _tool_detail_rows(kind: str, evt: dict) -> list[tuple[int, str, str]]:
    """Split one tool event into depth-tagged rows.

    A single ``tool_call`` event usually carries BOTH the name and the output.
    Keeping them as one row would force depth 3 to expose the result even when
    the caller only asked for names, which defeats the whole ladder.
    """
    data = _event_data(evt)
    name = _text(data.get("name") or data.get("tool") or data.get("command"))
    result_parts = [
        _text(data.get(key))
        for key in ("output", "result", "content", "text", "error", "summary", "status")
        if data.get(key) not in (None, "")
    ]
    result = " | ".join(p for p in result_parts if p)

    if kind == "tool_call":
        rows: list[tuple[int, str, str]] = []
        if name:
            rows.append((DEPTH_TOOL_NAME, "tool_call", f"name={name}"))
        if result:
            rows.append((DEPTH_TOOL_RESULT, "tool_result", result))
        if not rows:
            rows.append((DEPTH_TOOL_NAME, "tool_call", _event_body(evt)))
        return rows
    if kind == "tool_result":
        prefix = f"name={name} | " if name else ""
        return [(DEPTH_TOOL_RESULT, "tool_result", prefix + (result or _event_body(evt)))]
    return []


def _is_primary_user(msg: dict) -> bool:
    if str(msg.get("role") or "") != "user":
        return False
    return str(msg.get("type") or "") not in _NON_PRIMARY_MSG_TYPES


def _is_final_assistant(msg: dict) -> bool:
    if str(msg.get("role") or "") != "assistant":
        return False
    return str(msg.get("type") or "") not in _NON_PRIMARY_MSG_TYPES


def _ts(value: Any) -> str:
    return _text(value).strip()


_META_JSON_FILES = frozenset({"turn_summaries.json", "primary_session.json", "session_index.json"})


def _session_files(
    save_dir: str,
    history_dir: str,
    cached_current: tuple[str, float] | None,
) -> list[tuple[str, str, float | None]]:
    """Collect identities and timestamps in one pass, preferring the live file."""
    out: list[tuple[str, str, float | None]] = []
    current = os.path.join(save_dir, "current_session.json")
    current_sid: str | None = None
    try:
        mtime = os.stat(current).st_mtime
    except FileNotFoundError:
        pass
    except OSError:
        if cached_current:
            current_sid = cached_current[0]
            out.append((current_sid, current, None))
    else:
        if cached_current and cached_current[1] == mtime:
            current_sid = cached_current[0]
        else:
            try:
                with open(current, encoding="utf-8") as fh:
                    current_sid = str(json.load(fh).get("id") or "current").strip()
            except (OSError, ValueError, AttributeError):
                # Preserve the last good projection while a save is incomplete.
                current_sid = cached_current[0] if cached_current else "current"
        out.append((current_sid, current, mtime))
    if os.path.isdir(history_dir):
        with os.scandir(history_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".json") or name in _META_JSON_FILES or name[:-5] == current_sid:
                    continue
                try:
                    stamp = entry.stat().st_mtime
                except OSError:
                    out.append((name[:-5], entry.path, None))
                else:
                    out.append((name[:-5], entry.path, stamp))
    return out


def _derive_project(data: dict, sid: str) -> str:
    """Automatic project guess; a tag always overrides this (see tag_project)."""
    for key in ("project", "project_dir", "workspace", "cwd"):
        val = _text(data.get(key)).strip()
        if val:
            return os.path.basename(val.rstrip("\\/")) or val
    origin = _text(data.get("origin")).strip()
    if origin == "scheduled_task":
        return "定时任务"
    if origin:
        return origin.replace("_", " ")
    return "未分类"


def _session_origin(data: dict, sid: str, scheduled_sids: set[str], parallel_sids: set[str]) -> str:
    origin = _text(data.get("origin")).strip()
    if origin:
        return origin
    if sid in scheduled_sids:
        return "scheduled_task"
    if sid in parallel_sids:
        return "parallel_task"
    return "normal"


class _IndexGate:
    """Coordinate short-lived readers that write to the same SQLite index."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.scan_started = 0.0
        self.roots: tuple = ()


_gates: weakref.WeakValueDictionary[str, _IndexGate] = weakref.WeakValueDictionary()
_gates_lock = threading.Lock()


def _gate_for(db_path: str) -> _IndexGate:
    key = os.path.normcase(os.path.abspath(db_path))
    with _gates_lock:
        gate = _gates.get(key)
        if gate is None:
            gate = _IndexGate()
            _gates[key] = gate
        return gate


class ContextIndex:
    """SQLite-backed progressive index. One instance per agent process."""

    def __init__(
        self,
        db_path: str,
        save_dir: str,
        history_dir: str,
        extra_roots: list[tuple[str, str, str]] | None = None,
    ):
        self.db_path = db_path
        self.save_dir = save_dir
        self.history_dir = history_dir
        # (agent_id, save_dir, history_dir) for sibling agents (P3). Their sids
        # are namespaced as "agent:sid" so two agents can share one index.
        self.extra_roots = list(extra_roots or [])
        self._gate = _gate_for(db_path)
        self._lock = self._gate.lock
        self._reader: sqlite3.Connection | None = None
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        with self._lock:
            self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _db(self):
        """A connection that is actually CLOSED.

        ``with sqlite3.connect(...) as conn`` only commits/rolls back — it does
        not close the handle. Since every tool call opens a fresh ContextIndex,
        that leaked one file handle per call and kept the .db locked on Windows.
        """
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _reading(self):
        """Nested queries share one refresh and a consistent SQLite snapshot."""
        requested = time.perf_counter()
        with self._lock:
            if self._reader is not None:
                yield self._reader
                return
            # A competing reader that *started* scanning after this request
            # already covered it. No TTL: sequential calls still see new files.
            roots = (self.save_dir, self.history_dir, *self.extra_roots)
            if self._gate.scan_started < requested or self._gate.roots != roots:
                started = time.perf_counter()
                self.refresh()
                self._gate.roots = roots
                self._gate.scan_started = started
            with self._db() as conn:
                conn.execute("BEGIN")
                self._reader = conn
                try:
                    yield conn
                finally:
                    self._reader = None

    def _init_schema(self) -> None:
        with self._db() as conn:
            # A new ContextIndex is created for every tool call. Once the
            # migration commits, opening the index needs only a read.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='index_meta'").fetchone():
                if conn.execute("SELECT 1 FROM index_meta WHERE key='schema' AND value='1'").fetchone():
                    return
            conn.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS sessions (
                    sid TEXT PRIMARY KEY,
                    title TEXT, project TEXT, origin TEXT,
                    created_at TEXT, last_updated TEXT,
                    mtime REAL, path TEXT, turns INTEGER, preview TEXT
                );
                CREATE TABLE IF NOT EXISTS project_tags (
                    sid TEXT PRIMARY KEY, project TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    turn_id TEXT PRIMARY KEY,
                    sid TEXT, idx INTEGER,
                    user_text TEXT, final_text TEXT,
                    ts_start TEXT, ts_end TEXT
                );
                CREATE TABLE IF NOT EXISTS details (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sid TEXT, turn_id TEXT, kind TEXT, ts TEXT, text TEXT,
                    job_id TEXT DEFAULT '', agent TEXT DEFAULT 'self'
                );
                CREATE INDEX IF NOT EXISTS idx_details_sid_turn ON details(sid, turn_id);
                CREATE INDEX IF NOT EXISTS idx_turns_sid_idx ON turns(sid, idx);
                CREATE INDEX IF NOT EXISTS idx_sessions_recent ON sessions(last_updated DESC, sid);
                CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
                """
            )
            # P1/P3 added columns. The index is fully derived from session
            # files, so an old db is upgraded in place instead of being dropped.
            for table, column, decl in (
                ("sessions", "source_origin", "TEXT"),
                ("sessions", "agent", "TEXT DEFAULT 'self'"),
                ("turns", "agent", "TEXT DEFAULT 'self'"),
                ("details", "job_id", "TEXT DEFAULT ''"),
                ("details", "agent", "TEXT DEFAULT 'self'"),
                ("details", "depth", "INTEGER DEFAULT 4"),
                ("sessions", "project_path", "TEXT DEFAULT ''"),
            ):
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_details_job ON details(job_id)")
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5("
                    "body, sid UNINDEXED, turn_id UNINDEXED, layer UNINDEXED, "
                    "kind UNINDEXED, pos UNINDEXED, tokenize='trigram')"
                )
            except sqlite3.OperationalError:
                # Older SQLite without trigram: fall back to unicode61.
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5("
                    "body, sid UNINDEXED, turn_id UNINDEXED, layer UNINDEXED, "
                    "kind UNINDEXED, pos UNINDEXED)"
                )
            conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES ('schema','1')")
            conn.commit()

    # -- task-origin lookups (read-only, best effort) -------------------------

    @staticmethod
    def _task_files() -> list[tuple[str, int, int]]:
        from opensquad.system_config import syscfg

        directory = syscfg.workspace_data_dir("scheduled_tasks")
        paths: list[str] = []
        if os.path.isdir(directory):
            paths.extend(
                os.path.join(directory, n) for n in sorted(os.listdir(directory)) if n.endswith("_scheduled_tasks.json")
            )
        jobs = os.path.join(syscfg.workspace_data_dir(".opensquad"), "parallel_jobs.json")
        if os.path.isfile(jobs):
            paths.append(jobs)
        files = []
        for path in paths:
            stat = os.stat(path)
            files.append((path, stat.st_mtime_ns, stat.st_size))
        return files

    def _refresh_tasks(self, conn: sqlite3.Connection, force: bool) -> tuple[set[str], set[str]]:
        """Skip JSON parsing and FTS writes for unchanged task manifests."""
        row = conn.execute("SELECT value FROM index_meta WHERE key='tasks'").fetchone()
        previous = json.loads(row[0]) if row else {}
        old_sids = set(previous.get("scheduled", [])), set(previous.get("parallel", []))
        try:
            signature = json.dumps(files := self._task_files())
            if not force and signature == previous.get("signature"):
                return old_sids
            scheduled: set[str] = set()
            parallel: set[str] = set()
            entries = []
            for path, _, _ in files:
                with open(path, encoding="utf-8") as fh:
                    blob = json.load(fh)
                if not isinstance(blob, dict):
                    raise ValueError("invalid task manifest")
                for run in blob.get("executions") or []:
                    if sid := _text(run.get("session_id")).strip():
                        scheduled.add(sid)
                for task in blob.get("tasks") or []:
                    tid = _text(task.get("id"))
                    body = " | ".join(
                        filter(None, (_text(task.get(k)) for k in ("name", "prompt", "workspace", "skills")))
                    )
                    if body.strip():
                        entries.append((body[:4000], f"task:scheduled:{tid}", tid, "scheduled_task"))
                for job in blob.get("jobs") or []:
                    if sid := _text(job.get("sid")).strip():
                        parallel.add(sid)
                    jid = _text(job.get("job_id"))
                    body = f"{_text(job.get('label'))} | {_text(job.get('status'))}"
                    entries.append((body[:2000], f"task:parallel:{jid}", jid, "parallel_job"))
        except (OSError, ValueError, AttributeError, TypeError):
            # A partial save must never erase the last good index.
            logging.getLogger(__name__).warning("Task index refresh deferred", exc_info=True)
            return old_sids
        conn.execute("DELETE FROM fts WHERE layer='TASK'")
        conn.executemany("INSERT INTO fts(body,sid,turn_id,layer,kind,pos) VALUES (?,?,?,'TASK',?,0)", entries)
        for sid in (old_sids[0] ^ scheduled) | (old_sids[1] ^ parallel):
            conn.execute(
                "UPDATE sessions SET origin=? WHERE sid=? AND source_origin=''",
                (_session_origin({}, sid, scheduled, parallel), sid),
            )
        cache = {"signature": signature, "scheduled": sorted(scheduled), "parallel": sorted(parallel)}
        conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES ('tasks',?)", (json.dumps(cache),))
        return scheduled, parallel

    def task_detail(self, kind: str, task_id: str, detail_limit: int = 20) -> dict:
        """Full definition / runs for one task, plus its parallel tool stream."""
        kind = (kind or "").lower()
        task_id = (task_id or "").strip()
        if kind not in ("scheduled", "parallel") or not task_id:
            return {"status": "error", "message": "kind=scheduled|parallel 且 task_id 不能为空"}
        try:
            from opensquad.system_config import syscfg

            if kind == "scheduled":
                sched_dir = syscfg.workspace_data_dir("scheduled_tasks")
                definition: dict = {}
                runs: list[dict] = []
                if os.path.isdir(sched_dir):
                    for name in os.listdir(sched_dir):
                        if not name.endswith("_scheduled_tasks.json"):
                            continue
                        with open(os.path.join(sched_dir, name), encoding="utf-8") as fh:
                            blob = json.load(fh)
                        for t in blob.get("tasks") or []:
                            if _text(t.get("id")) == task_id:
                                definition = dict(t)
                        for e in blob.get("executions") or []:
                            if _text(e.get("task_id")) == task_id or _text(e.get("id")) == task_id:
                                runs.append(dict(e))
                if not definition and not runs:
                    return {"status": "error", "message": f"定时任务 {task_id} 不存在"}
                runs.sort(key=lambda r: _text(r.get("started_at")), reverse=True)
                return {
                    "status": "success",
                    "kind": kind,
                    "task": definition,
                    "run_count": len(runs),
                    "runs": runs[:MAX_LIMIT],
                    "hint": "用 session_brief(runs[i].session_id) 读取每次执行的对话",
                }

            jobs_path = os.path.join(syscfg.workspace_data_dir(".opensquad"), "parallel_jobs.json")
            job: dict = {}
            if os.path.isfile(jobs_path):
                with open(jobs_path, encoding="utf-8") as fh:
                    for rec in json.load(fh).get("jobs") or []:
                        if _text(rec.get("job_id")) == task_id:
                            job = dict(rec)
            if not job:
                return {"status": "error", "message": f"并行任务 {task_id} 不存在"}
            with self._reading() as conn:
                stream = conn.execute(
                    "SELECT sid, turn_id, kind, ts, text FROM details WHERE job_id=? ORDER BY id LIMIT ?",
                    (task_id, max(1, min(detail_limit, MAX_LIMIT))),
                ).fetchall()
            return {
                "status": "success",
                "kind": kind,
                "task": job,
                "stream_count": len(stream),
                "tool_stream": [dict(r) for r in stream],
                "hint": "用 turn_detail(task.sid) 读取该会话的完整过程",
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    # -- incremental rebuild --------------------------------------------------

    def refresh(self, force: bool = False) -> dict:
        """Re-project only session files whose mtime changed. Never writes them."""
        started = time.perf_counter()
        roots = [("self", self.save_dir, self.history_dir)] + self.extra_roots
        all_files: list[tuple[str, str, str, float | None]] = []
        changed = 0
        with self._lock, self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scheduled_sids, parallel_sids = self._refresh_tasks(conn, force)
            known = {}
            current_by_path: dict[str, tuple[str, float]] = {}
            for row in conn.execute("SELECT sid,mtime,path,source_origin,agent FROM sessions"):
                sid, path, stamp = row["sid"], row["path"], row["mtime"]
                known[sid] = (stamp, path) if row["source_origin"] is not None else None
                if path and path.endswith("current_session.json"):
                    raw_sid = sid if row["agent"] == "self" else sid.removeprefix(f"{row['agent']}:")
                    current_by_path[path] = (raw_sid, stamp)
            for agent, save_dir, history_dir in roots:
                cached = current_by_path.get(os.path.join(save_dir, "current_session.json"))
                for sid, path, mtime in _session_files(save_dir, history_dir, cached):
                    key = sid if agent == "self" else f"{agent}:{sid}"
                    all_files.append((agent, key, path, mtime))
            live_sids = {key for _a, key, _p, _mtime in all_files}
            for stale in set(known) - live_sids:
                self._drop_session(conn, stale)
            for agent, sid, path, mtime in all_files:
                if mtime is None:
                    continue
                if not force and known.get(sid) == (mtime, path):
                    continue
                try:
                    with open(path, encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    continue
                # Not every *.json in these directories is a session: real
                # agent folders also hold turn_summaries.json (a LIST) and
                # other metadata. Only a dict carrying a transcript counts.
                if not isinstance(data, dict) or not any(
                    k in data for k in ("messages", "events", "archived_messages", "archived_events")
                ):
                    continue
                self._project_session(
                    conn, sid, path, mtime, data, scheduled_sids, parallel_sids, agent=agent, replace=sid in known
                )
                changed += 1
            conn.commit()
        elapsed_ms = (time.perf_counter() - started) * 1000
        logging.getLogger(__name__).log(
            logging.INFO if elapsed_ms >= 250 else logging.DEBUG,
            "context.refresh scanned=%d reindexed=%d duration_ms=%.1f",
            len(all_files),
            changed,
            elapsed_ms,
        )
        return {"scanned": len(all_files), "reindexed": changed}

    def _drop_session(self, conn: sqlite3.Connection, sid: str) -> None:
        conn.execute("DELETE FROM details WHERE sid=?", (sid,))
        conn.execute("DELETE FROM turns WHERE sid=?", (sid,))
        conn.execute("DELETE FROM sessions WHERE sid=?", (sid,))
        conn.execute("DELETE FROM fts WHERE sid=?", (sid,))

    def _project_session(
        self,
        conn: sqlite3.Connection,
        sid: str,
        path: str,
        mtime: float,
        data: dict,
        scheduled_sids: set[str],
        parallel_sids: set[str],
        agent: str = "self",
        replace: bool = True,
    ) -> None:
        if replace:
            self._drop_session(conn, sid)
        messages = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
        events = [e for e in (data.get("events") or []) if isinstance(e, dict)]
        archived_messages = [m for m in (data.get("archived_messages") or []) if isinstance(m, dict)]
        archived_events = [e for e in (data.get("archived_events") or []) if isinstance(e, dict)]

        user_idxs = [i for i, m in enumerate(messages) if _is_primary_user(m)]
        turn_rows: list[tuple[str, int, str, str, str, str]] = []
        for k, ui in enumerate(user_idxs):
            end = user_idxs[k + 1] if k + 1 < len(user_idxs) else len(messages)
            final_text = ""
            for m in messages[ui + 1 : end]:
                if _is_final_assistant(m):
                    candidate = _text(m.get("content")).strip()
                    if candidate and not candidate.startswith("[Error:"):
                        final_text = candidate
            turn_rows.append(
                (
                    f"{sid}:{k}",
                    k,
                    _text(messages[ui].get("content")).strip(),
                    final_text,
                    _ts(messages[ui].get("timestamp")),
                    _ts(messages[end - 1].get("timestamp")) if end > ui else "",
                )
            )

        conn.executemany(
            "INSERT INTO turns(turn_id, sid, idx, user_text, final_text, ts_start, ts_end, agent) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(t[0], sid, t[1], t[2], t[3], t[4], t[5], agent) for t in turn_rows],
        )

        # L1 index entries.
        for turn_id, _idx, user_text, final_text, _a, _b in turn_rows:
            if user_text:
                conn.execute(
                    "INSERT INTO fts(body, sid, turn_id, layer, kind, pos) VALUES (?,?,?,?,?,?)",
                    (user_text[:4000], sid, turn_id, "L1", "user", 0),
                )
            if final_text:
                conn.execute(
                    "INSERT INTO fts(body, sid, turn_id, layer, kind, pos) VALUES (?,?,?,?,?,?)",
                    (final_text[:4000], sid, turn_id, "L1", "final", 0),
                )

        # L2: intermediate assistant text + every process event, split by turn.
        # Rows carry a DEPTH so the agent can ask for names only, names+results,
        # or the full thinking trace (see the depth ladder above).
        detail_rows: list[tuple[str, str, str, str, str, int, str]] = []
        for i, m in enumerate(messages):
            if _is_primary_user(m) or _is_final_assistant(m):
                continue
            body = _text(m.get("content")).strip()
            if not body:
                continue
            detail_rows.append(
                (
                    self._turn_for(m, i, user_idxs, sid),
                    "message",
                    _ts(m.get("timestamp")),
                    body,
                    _text(m.get("job_id")),
                    DEPTH_THINKING,
                    sid,
                )
            )
        starts = [_ts(messages[i].get("timestamp")) for i in user_idxs]
        ordered_starts = starts if all(starts) and starts == sorted(starts) else []
        for e in events + archived_events:
            kind = _text(e.get("type")) or "event"
            ts = _ts(e.get("timestamp"))
            if ordered_starts and ts:
                k = bisect_right(ordered_starts, ts) - 1
                turn = f"{sid}:{k}" if k >= 0 else f"{sid}:unassigned"
            else:
                turn = self._turn_for(e, -1, user_idxs, sid, messages=messages)
            job_id = _text(_event_data(e).get("job_id"))
            split = _tool_detail_rows(kind, e)
            if split:
                for depth, split_kind, split_body in split:
                    if split_body.strip():
                        detail_rows.append((turn, split_kind, ts, split_body, job_id, depth, sid))
            elif kind in THINKING_KINDS or _event_body(e).strip():
                body = _event_body(e)
                if body.strip():
                    detail_rows.append((turn, kind, ts, body, job_id, DEPTH_THINKING, sid))
        for m in archived_messages:
            body = _text(m.get("content")).strip()
            if body:
                detail_rows.append(
                    (f"{sid}:archived", "archived_message", _ts(m.get("timestamp")), body, "", DEPTH_THINKING, sid)
                )

        conn.executemany(
            "INSERT INTO details(sid, turn_id, kind, ts, text, job_id, agent, depth) VALUES (?,?,?,?,?,?,?,?)",
            [
                (sid, t, k, ts, _clip(body, DETAIL_TEXT_LIMIT), job, agent, depth)
                for t, k, ts, body, job, depth, sid in detail_rows
            ],
        )
        # FTS sees a bounded slice; the full body stays in the session file.
        for pos, (turn_id, kind, _ts_, body, _job, _depth, _sid) in enumerate(detail_rows):
            conn.execute(
                "INSERT INTO fts(body, sid, turn_id, layer, kind, pos) VALUES (?,?,?,?,?,?)",
                (body[:2000], sid, turn_id, "L2", kind, pos),
            )

        preview = ""
        for m in reversed(messages):
            if _is_primary_user(m):
                preview = re.sub(r"<image>.*?</image>", "[image]", _text(m.get("content")))[:80]
                break
        conn.execute(
            "INSERT INTO sessions(sid, title, project, origin, created_at, last_updated, "
            "mtime, path, turns, preview, agent, project_path, source_origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                _text(data.get("title")) or "(未命名)",
                _derive_project(data, sid),
                _session_origin(data, sid, scheduled_sids, parallel_sids),
                _ts(data.get("created_at")),
                _ts(data.get("last_updated")),
                mtime,
                path,
                len(turn_rows),
                preview,
                agent,
                _text(data.get("project_dir") or data.get("workspace") or data.get("cwd")),
                _text(data.get("origin")).strip(),
            ),
        )

    @staticmethod
    def _turn_for(
        item: dict,
        msg_idx: int,
        user_idxs: list[int],
        sid: str,
        *,
        messages: list[dict] | None = None,
    ) -> str:
        """Locate the turn owning a row, by message index or timestamp."""
        if msg_idx >= 0:
            owner = max(0, bisect_right(user_idxs, msg_idx) - 1)
            return f"{sid}:{owner}"
        stamp = _ts(item.get("timestamp"))
        if stamp and user_idxs and messages:
            for k, ui in enumerate(user_idxs):
                start = _ts(messages[ui].get("timestamp"))
                end = _ts(messages[user_idxs[k + 1]].get("timestamp")) if k + 1 < len(user_idxs) else ""
                if start and stamp >= start and (not end or stamp < end):
                    return f"{sid}:{k}"
        return f"{sid}:unassigned"

    # -- progressive read API -------------------------------------------------

    def projects(self) -> dict:
        with self._reading() as conn:
            rows = conn.execute("""
                SELECT coalesce(nullif(t.project,''), nullif(s.project,''),'未分类') AS name,
                       count(*) AS sessions, max(s.last_updated) AS last_activity, max(s.project_path) AS folder
                FROM sessions s LEFT JOIN project_tags t USING (sid)
                GROUP BY name ORDER BY last_activity DESC, name
            """).fetchall()
        items = [
            {
                "project": r["name"],
                "sessions": r["sessions"],
                "last_activity": r["last_activity"] or "",
                "folder": r["folder"] or "",
            }
            for r in rows[:50]
        ]
        return {"status": "success", "count": len(rows), "projects": items}

    def sessions(self, project: str = "", cursor: int = 0, limit: int = 20) -> dict:
        cursor, limit = max(0, cursor), max(1, min(limit, MAX_LIMIT))
        source = """ FROM (
            SELECT s.sid,s.title,coalesce(nullif(t.project,''),nullif(s.project,''),'未分类') AS project,
                   s.origin,s.created_at,s.last_updated,s.turns,s.preview
            FROM sessions s LEFT JOIN project_tags t USING (sid)
        )"""
        if project:
            source += " WHERE project=?"
        args = (project,) if project else ()
        with self._reading() as conn:
            total = conn.execute("SELECT count(*)" + source, args).fetchone()[0]
            rows = conn.execute(
                "SELECT *" + source + " ORDER BY last_updated DESC, sid LIMIT ? OFFSET ?", (*args, limit, cursor)
            )
            page = [{**dict(row), "preview": _clip(row["preview"] or "", SNIPPET_LIMIT)} for row in rows]
        return {
            "status": "success",
            "total": total,
            "cursor": cursor,
            "next_cursor": cursor + limit if cursor + limit < total else None,
            "sessions": page,
        }

    @staticmethod
    def _turn_page(conn: sqlite3.Connection, sid: str, cursor: int, limit: int) -> tuple[int, list[sqlite3.Row]]:
        total = conn.execute("SELECT count(*) FROM turns WHERE sid=?", (sid,)).fetchone()[0]
        page = conn.execute(
            "SELECT turn_id,idx,user_text,final_text,ts_start FROM turns WHERE sid=? ORDER BY idx LIMIT ? OFFSET ?",
            (sid, limit, cursor),
        ).fetchall()
        return total, page

    def brief(self, sid: str, cursor: int = 0, limit: int = 20) -> dict:
        cursor, limit = max(0, cursor), max(1, min(limit, MAX_LIMIT))
        with self._reading() as conn:
            total, page = self._turn_page(conn, sid, cursor, limit)
        turns = [
            {
                "turn_id": r["turn_id"],
                "idx": r["idx"],
                "user": _clip(r["user_text"], BRIEF_TEXT_LIMIT),
                "final": _clip(r["final_text"], BRIEF_TEXT_LIMIT),
                "ts": r["ts_start"],
            }
            for r in page
        ]
        return {
            "status": "success",
            "sid": sid,
            "total": total,
            "cursor": cursor,
            "next_cursor": cursor + limit if cursor + limit < total else None,
            "turns": turns,
            "hint": "用 turn_detail(sid, turn_id) 下钻该轮的工具流/思考/计划",
        }

    def turn(
        self,
        sid: str,
        turn_id: str = "",
        types: Iterable[str] | None = None,
        offset: int = 0,
        limit: int = 30,
        depth: int | None = None,
    ) -> dict:
        offset, limit = max(0, offset), max(1, min(limit, MAX_LIMIT))
        wanted = sorted({t.strip() for t in (types or []) if t.strip()})
        clause = " FROM details WHERE sid=? AND depth<=?"
        args: list[Any] = [sid, self._depth_cap(depth)]
        if turn_id:
            clause += " AND turn_id=?"
            args.append(turn_id)
        if wanted:
            clause += " AND kind IN (" + ",".join("?" for _ in wanted) + ")"
            args.extend(wanted)
        with self._reading() as conn:
            total = conn.execute("SELECT count(*)" + clause, args).fetchone()[0]
            page = conn.execute(
                "SELECT turn_id,kind,ts,text,depth" + clause + " ORDER BY id LIMIT ? OFFSET ?", (*args, limit, offset)
            ).fetchall()
        return {
            "status": "success",
            "sid": sid,
            "turn_id": turn_id or "(all)",
            "total": total,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
            "details": [
                {
                    "turn_id": r["turn_id"],
                    "kind": r["kind"],
                    "ts": r["ts"],
                    "depth": r["depth"],
                    "text": _clip(r["text"], DEPTH_TEXT_LIMIT.get(r["depth"], DETAIL_TEXT_LIMIT)),
                }
                for r in page
            ],
        }

    @staticmethod
    def _depth_cap(depth: int | None) -> int:
        if depth is None:
            return DEPTH_THINKING
        try:
            d = int(depth)
        except (TypeError, ValueError):
            return DEPTH_THINKING
        return max(1, min(d, DEPTH_THINKING))

    def trace(self, sid: str, depth: int = 1, cursor: int = 0, limit: int = 10, process_limit: int = 20) -> dict:
        """A session's execution record at a chosen depth.

        depth 1 = user input + final answer only
        depth 2 = + tool invocation names
        depth 3 = + tool results
        depth 4 = + thinking / plans / process output / status

        Each level ADDS to the previous one, so an agent pays only for the
        detail it needs. Rows are grouped by turn and capped per depth.
        """
        depth = self._depth_cap(depth)
        sid = (sid or "").strip()
        if not sid:
            return {"status": "error", "message": "sid 不能为空"}
        cursor, limit = max(0, cursor), max(1, min(limit, MAX_LIMIT))
        process_limit = max(1, min(process_limit, MAX_LIMIT))
        with self._reading() as conn:
            total, page = self._turn_page(conn, sid, cursor, limit)
            turns: list[dict] = []
            for tr in page:
                entry = {
                    "turn_id": tr["turn_id"],
                    "idx": tr["idx"],
                    "ts": tr["ts_start"],
                    "user": _clip(tr["user_text"], BRIEF_TEXT_LIMIT),
                    "final": _clip(tr["final_text"], BRIEF_TEXT_LIMIT),
                }
                if depth >= 2:
                    proc = conn.execute(
                        "SELECT kind, ts, text, depth FROM details "
                        "WHERE sid=? AND turn_id=? AND depth<=? ORDER BY id LIMIT ?",
                        (sid, tr["turn_id"], depth, process_limit + 1),
                    ).fetchall()
                    entry["process"] = [
                        {
                            "depth": r["depth"],
                            "kind": r["kind"],
                            "ts": r["ts"],
                            "text": _clip(r["text"], DEPTH_TEXT_LIMIT.get(r["depth"], DETAIL_TEXT_LIMIT)),
                        }
                        for r in proc[:process_limit]
                    ]
                    entry["process_truncated"] = len(proc) > process_limit
                turns.append(entry)
        return {
            "status": "success",
            "sid": sid,
            "depth": depth,
            "depth_meaning": DEPTH_MEANING[depth],
            "total": total,
            "cursor": cursor,
            "next_cursor": cursor + limit if cursor + limit < total else None,
            "turns": turns,
            "hint": "depth 2/3/4 逐级展开；下一次用 next_cursor 翻页",
        }

    def task_trace(self, kind: str, task_id: str, depth: int = 2, run_limit: int = 3, turn_limit: int = 10) -> dict:
        """Execution records for a scheduled task or a parallel job, at a depth.

        Scheduled executions produce their own session (session_id), so their
        full conversation + tool stream is available through the SAME ladder as
        any other session. Parallel jobs tag their events with job_id, so their
        stream is read straight from details.
        """
        kind = (kind or "").lower()
        task_id = (task_id or "").strip()
        if kind not in ("scheduled", "parallel") or not task_id:
            return {"status": "error", "message": "kind=scheduled|parallel 且 task_id 不能为空"}
        depth = self._depth_cap(depth)
        if depth < 2:
            depth = 2
        run_limit = max(1, min(run_limit, MAX_LIMIT))
        turn_limit = max(1, min(turn_limit, MAX_LIMIT))

        with self._reading():
            detail = self.task_detail(kind, task_id, detail_limit=1)
            if detail.get("status") != "success":
                return detail

            if kind == "scheduled":
                runs = [r for r in detail.get("runs") or [] if _text(r.get("session_id"))]
                runs.sort(key=lambda r: _text(r.get("started_at")), reverse=True)
                out = []
                for run in runs[:run_limit]:
                    tid = _text(run.get("session_id"))
                    t = self.trace(tid, depth=depth, limit=turn_limit)
                    out.append(
                        {
                            "exec_id": _text(run.get("id")),
                            "status": _text(run.get("status")),
                            "started_at": _text(run.get("started_at")),
                            "session_id": tid,
                            "trace": t,
                        }
                    )
                return {
                    "status": "success",
                    "kind": kind,
                    "task": detail.get("task", {}),
                    "depth": depth,
                    "depth_meaning": DEPTH_MEANING[depth],
                    "run_count": len(runs),
                    "runs": out,
                    "hint": "若 run_count=0，说明执行尚未绑定会话；稍后重试或用 list_task_runs 查状态",
                }

            cap = self._depth_cap(depth)
            with self._reading() as conn:
                rows = conn.execute(
                    "SELECT sid, turn_id, kind, ts, text, depth FROM details "
                    "WHERE job_id=? AND depth<=? ORDER BY id LIMIT ?",
                    (task_id, cap, run_limit * turn_limit),
                ).fetchall()
            return {
                "status": "success",
                "kind": kind,
                "task": detail.get("task", {}),
                "depth": depth,
                "depth_meaning": DEPTH_MEANING[depth],
                "stream_count": len(rows),
                "stream": [
                    {
                        "sid": r["sid"],
                        "turn_id": r["turn_id"],
                        "depth": r["depth"],
                        "kind": r["kind"],
                        "ts": r["ts"],
                        "text": _clip(r["text"], DEPTH_TEXT_LIMIT.get(r["depth"], DETAIL_TEXT_LIMIT)),
                    }
                    for r in rows
                ],
                "hint": "用 session_trace(task.sid, depth) 读取该并行任务所在会话的完整过程",
            }

    def search(
        self,
        query: str,
        layer: str = "both",
        project: str = "",
        origin: str = "",
        limit: int = 20,
        scope: str = "self",
    ) -> dict:
        """Keyword search over L1 / L2 / TASK. Returns locators + snippets."""
        q = (query or "").strip()
        if not q:
            return {"status": "error", "message": "query 不能为空"}
        limit = max(1, min(limit, MAX_LIMIT))
        layer = (layer or "both").upper()
        if layer not in ("L1", "L2", "TASK", "BOTH", "ALL"):
            return {"status": "error", "message": "layer 只能是 L1 / L2 / task / both / all"}
        clauses = ["(fts.layer='TASK' OR s.sid IS NOT NULL)"]
        args: list[Any] = []
        if layer == "BOTH":
            clauses.append("fts.layer!='TASK'")
        elif layer != "ALL":
            clauses.append("fts.layer=?")
            args.append(layer)
        if (scope or "self").lower() != "all":
            clauses.append("coalesce(s.agent,'self')='self'")
        if project:
            clauses.append("effective_project=?")
            args.append(project)
        if origin:
            clauses.append("s.origin=?")
            args.append(origin)
        sql = """
            SELECT fts.sid,fts.turn_id,fts.layer,fts.kind,fts.pos,fts.body,coalesce(s.agent,'self') AS agent,
              CASE WHEN fts.layer='TASK' THEN '任务'
                   ELSE coalesce(nullif(t.project,''),nullif(s.project,''),'未分类') END AS effective_project
            FROM fts LEFT JOIN sessions s ON s.sid=fts.sid LEFT JOIN project_tags t ON t.sid=s.sid
            WHERE """ + " AND ".join(clauses)
        with self._reading() as conn:
            like = " AND instr(lower(fts.body),lower(?))>0 LIMIT ?"
            if len(q) >= 3:
                try:
                    phrase = '"' + q.replace('"', '""') + '"'
                    hits = conn.execute(sql + " AND fts MATCH ? LIMIT ?", (*args, phrase, limit))
                except sqlite3.OperationalError:
                    hits = conn.execute(sql + like, (*args, q, limit))
            else:
                hits = conn.execute(sql + like, (*args, q, limit))
            out = []
            for h in hits:
                body = h["body"] or ""
                head = max(0, body.casefold().find(q.casefold()) - 30)
                sid, tid = h["sid"], h["turn_id"]
                if h["layer"] == "TASK":
                    tk = "scheduled" if h["kind"] == "scheduled_task" else "parallel"
                    handle = f"task_detail({tk!r}, {tid!r})"
                elif h["layer"] == "L1":
                    pos = tid.rsplit(":", 1)[-1]
                    handle = f"session_brief({sid!r}, cursor={int(pos) if pos.isdigit() else 0})"
                else:
                    handle = f"turn_detail({sid!r}, {tid!r})"
                out.append(
                    {
                        "sid": sid,
                        "turn_id": tid,
                        "project": h["effective_project"],
                        "layer": h["layer"],
                        "kind": h["kind"],
                        "agent": h["agent"],
                        "pos": h["pos"],
                        "snippet": body[head : head + SNIPPET_LIMIT].strip(),
                        "handle": handle,
                    }
                )
        return {"status": "success", "query": q, "count": len(out), "hits": out}

    def tasks(self, kind: str = "all", limit: int = 20) -> dict:
        """Scheduled / parallel tasks mapped onto the same session model."""
        limit = max(1, min(limit, MAX_LIMIT))
        kind = (kind or "all").lower()
        if kind not in ("all", "scheduled", "parallel"):
            return {"status": "error", "message": "kind 只能是 all / scheduled / parallel"}
        items: list[dict] = []
        try:
            from opensquad.system_config import syscfg

            sched_dir = syscfg.workspace_data_dir("scheduled_tasks")
            if kind in ("all", "scheduled") and os.path.isdir(sched_dir):
                defs: dict[str, dict] = {}
                for name in os.listdir(sched_dir):
                    if not name.endswith("_scheduled_tasks.json"):
                        continue
                    with open(os.path.join(sched_dir, name), encoding="utf-8") as fh:
                        blob = json.load(fh)
                    for t in blob.get("tasks") or []:
                        defs[_text(t.get("id"))] = t
                    for rec in blob.get("executions") or []:
                        tid = _text(rec.get("task_id"))
                        definition = defs.get(tid) or {}
                        items.append(
                            {
                                "kind": "scheduled",
                                "id": _text(rec.get("id")),
                                "task_id": tid,
                                "label": _text(rec.get("task_name")) or _text(definition.get("name")),
                                "status": _text(rec.get("status")),
                                "started_at": _text(rec.get("started_at")),
                                "ended_at": _text(rec.get("ended_at")),
                                "error": _text(rec.get("error")),
                                "enabled": definition.get("enabled"),
                                "next_run_ts": definition.get("next_run_ts"),
                                "run_count": definition.get("run_count"),
                                "sid": _text(rec.get("session_id")),
                                "handle": f"session_brief({_text(rec.get('session_id'))})"
                                if rec.get("session_id")
                                else f"task_detail('scheduled', '{tid}')",
                            }
                        )
            jobs_path = os.path.join(syscfg.workspace_data_dir(".opensquad"), "parallel_jobs.json")
            if kind in ("all", "parallel") and os.path.isfile(jobs_path):
                with open(jobs_path, encoding="utf-8") as fh:
                    for rec in json.load(fh).get("jobs") or []:
                        items.append(
                            {
                                "kind": "parallel",
                                "id": _text(rec.get("job_id")),
                                "label": _text(rec.get("label")),
                                "status": _text(rec.get("status")),
                                "started_at": _text(rec.get("started_at")),
                                "sid": _text(rec.get("sid")),
                                "handle": f"turn_detail({_text(rec.get('sid'))})" if rec.get("sid") else "",
                            }
                        )
        except Exception as exc:
            # Keep the same shape on failure so callers never KeyError on
            # "count" when the task files or syscfg are unavailable.
            return {"status": "error", "message": str(exc), "kind": kind, "count": 0, "tasks": []}
        items.sort(key=lambda x: x["started_at"], reverse=True)
        return {"status": "success", "kind": kind, "count": min(len(items), limit), "tasks": items[:limit]}

    def project_trace(
        self,
        project: str = "",
        depth: int = 1,
        session_limit: int = 10,
        turns_per_session: int = 5,
        cursor: int = 0,
    ) -> dict:
        """ALL sessions in a project, with their process records, in ONE call.

        The progressive API is cheap for exploring one session, but an agent
        that needs the whole project's history would otherwise burn a tool
        round-trip per sid. This batches it while keeping the same depth ladder
        and hard caps, so a big project cannot flood the context.
        """
        depth = self._depth_cap(depth)
        session_limit = max(1, min(session_limit, 20))
        turns_per_session = max(1, min(turns_per_session, 20))
        with self._reading():
            listing = self.sessions(project=project, cursor=cursor, limit=session_limit)
            if listing.get("status") != "success":
                return listing
            out: list[dict] = []
            for item in listing["sessions"]:
                tr = self.trace(item["sid"], depth=depth, limit=turns_per_session)
                out.append(
                    {
                        "sid": item["sid"],
                        "title": item["title"],
                        "last_updated": item["last_updated"],
                        "turns_total": tr.get("total", 0),
                        "trace": tr,
                    }
                )
            return {
                "status": "success",
                "project": project or "(all)",
                "depth": depth,
                "depth_meaning": DEPTH_MEANING[depth],
                "total_sessions": listing["total"],
                "cursor": cursor,
                "next_cursor": listing["next_cursor"],
                "sessions": out,
                "hint": "depth 2/3/4 逐级展开；用 next_cursor 翻下一批会话",
            }

    def list_agents(self) -> dict:
        """Agents represented in the index (P3 cross-agent scope)."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT agent, count(*) AS sessions, max(last_updated) AS last_activity "
                "FROM sessions GROUP BY agent ORDER BY last_activity DESC"
            ).fetchall()
        return {
            "status": "success",
            "count": len(rows),
            "agents": [dict(r) for r in rows],
            "hint": "search_context(..., scope='all') 可跨 agent 检索；其它 agent 的 sid 带 'agent:' 前缀",
        }

    def recall(self, query: str, limit: int = 5, scope: str = "self", token_budget: int = 4096) -> dict:
        """ONE call that gathers relevant L1/L2/TASK context across sessions.

        Progressive disclosure is cheap for exploration but costs a round trip
        per layer. ``recall`` does the drill-down internally and returns a
        compact, ready-to-read bundle — this is what lets the agent decide on
        its own that it needs older context without five tool calls.
        """
        from opensquad._runner._compression import estimate_tokens

        limit = max(1, min(limit, MAX_LIMIT))
        with self._reading() as conn:
            hits = self.search(query, layer="ALL", scope=scope, limit=min(MAX_LIMIT, limit * 4))
            if hits.get("status") != "success":
                return hits
            bundle: list[dict[str, Any]] = []
            expanded: set[tuple[str, str, str]] = set()
            included: set[str] = set()
            remaining = max(1, min(token_budget, 16384))
            for h in hits["hits"]:
                sid, tid, layer = h["sid"], h["turn_id"], h["layer"]
                key = (sid, tid, layer)
                if key in expanded or (layer == "L1" and tid in included):
                    continue
                expanded.add(key)
                item = {k: h[k] for k in ("sid", "turn_id", "agent", "layer", "kind", "snippet", "handle")}
                if layer == "L1":
                    # The last component is the turn ordinal, even for namespaced agent:sid keys.
                    idx = int(tid.rsplit(":", 1)[-1])
                    turns = self.brief(sid, cursor=max(0, idx - 1), limit=3)["turns"]
                    item["turns"] = [t for t in turns if t["turn_id"] not in included]
                    if not item["turns"]:
                        continue
                elif layer == "L2":
                    # FTS pos follows the session's detail insertion order. Centre the
                    # five-row window on the hit, even deep inside a long tool trace.
                    pos = conn.execute(
                        "SELECT count(*) FROM details WHERE sid=? AND turn_id=? AND id < "
                        "(SELECT id FROM details WHERE sid=? ORDER BY id LIMIT 1 OFFSET ?)",
                        (sid, tid, sid, h["pos"]),
                    ).fetchone()[0]
                    item["details"] = self.turn(sid, turn_id=tid, offset=max(0, pos - 2), limit=5)["details"]
                else:
                    kind = "scheduled" if h["kind"] == "scheduled_task" else "parallel"
                    item["task"] = self.task_detail(kind, tid, detail_limit=5).get("task", {})
                cost = estimate_tokens(json.dumps(item, ensure_ascii=False)) + 1
                if cost > remaining:
                    # Retain a usable locator and matching snippet under a tight budget.
                    item = {k: item[k] for k in ("sid", "turn_id", "agent", "layer", "kind", "snippet", "handle")}
                    cost = estimate_tokens(json.dumps(item, ensure_ascii=False)) + 1
                    if cost > remaining:
                        break
                remaining -= cost
                included.update(t["turn_id"] for t in item.get("turns", []))
                bundle.append(item)
                if len(bundle) >= limit:
                    break
        return {"status": "success", "query": query, "count": len(bundle), "contexts": bundle}

    def related_sessions(self, sid: str, limit: int = 5) -> dict:
        """Find other sessions that discussed what this one is discussing now.

        Uses the most recent user input as the query, so the agent can surface
        prior work on the same topic without being told to search.
        """
        sid = (sid or "").strip()
        if not sid:
            return {"status": "error", "message": "sid 不能为空"}
        with self._reading() as conn:
            rows = conn.execute("SELECT user_text FROM turns WHERE sid=? ORDER BY idx DESC LIMIT 1", (sid,)).fetchall()
            if not rows or not (rows[0]["user_text"] or "").strip():
                return {"status": "success", "count": 0, "related": [], "query": ""}
            q = rows[0]["user_text"].strip()[:80]
            hits = self.search(q, layer="L1", scope="all", limit=max(1, min(limit, MAX_LIMIT)) * 3)
            seen: set[str] = set()
            related: list[dict] = []
            for h in hits.get("hits") or []:
                if h["sid"] == sid or h["sid"] in seen:
                    continue
                seen.add(h["sid"])
                related.append(
                    {
                        "sid": h["sid"],
                        "agent": h.get("agent", "self"),
                        "project": h["project"],
                        "snippet": h["snippet"],
                        "handle": h["handle"],
                    }
                )
                if len(related) >= limit:
                    break
            return {"status": "success", "query": q, "count": len(related), "related": related}

    def tag_project(self, sid: str, project: str) -> dict:
        """Index metadata only. Never touches a session file."""
        sid = (sid or "").strip()
        project = (project or "").strip()
        if not sid or not project:
            return {"status": "error", "message": "sid 与 project 都不能为空"}
        with self._lock, self._db() as conn:
            conn.execute(
                "INSERT INTO project_tags(sid, project) VALUES (?,?) "
                "ON CONFLICT(sid) DO UPDATE SET project=excluded.project",
                (sid, project),
            )
            conn.commit()
        return {"status": "success", "sid": sid, "project": project, "scope": "index-only"}

    def stats(self) -> dict:
        with self._reading() as conn:
            return {
                "status": "success",
                "sessions": conn.execute("SELECT count(*) FROM sessions").fetchone()[0],
                "turns": conn.execute("SELECT count(*) FROM turns").fetchone()[0],
                "details": conn.execute("SELECT count(*) FROM details").fetchone()[0],
                "indexed_at": datetime.now().isoformat(timespec="seconds"),
            }
