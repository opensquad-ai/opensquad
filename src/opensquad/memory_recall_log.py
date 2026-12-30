"""
Long-term memory recall log.

One row per conversation turn, recording what ``MemoryManager.auto_recall``
actually did: which keywords it extracted, whether the query cache hit, which
memory entry ids matched, and whether those matches were injected into the
prompt (vs. skipped because they were already in context).

This is the read side's only durable view of recall behavior — ``entries.access_count``
counts every ``query()`` hit (manual ``memory_query`` included) with no time
dimension, so it cannot answer "how often did auto-recall actually fire, and
with what".

The DB lives beside the memory store at ``<agent data>/long_memory/recall.db``.
The plugin panel (``plugins/long_memory/query.py``) reads it from the Launcher
process while the agent writes it, so WAL mode is required.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# The user query is stored for context only; a long paste would bloat every row.
_MAX_QUERY_CHARS = 200

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS recall_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    session_id     TEXT DEFAULT '',
    turn           INTEGER DEFAULT 0,
    query          TEXT DEFAULT '',
    keywords       TEXT DEFAULT '[]',
    cache_hit      INTEGER DEFAULT 0,
    matched_count  INTEGER DEFAULT 0,
    recalled_ids   TEXT DEFAULT '[]',
    injected       INTEGER DEFAULT 0,
    injected_chars INTEGER DEFAULT 0,
    skipped_dup    INTEGER DEFAULT 0,
    reason         TEXT DEFAULT ''
);
"""

_CREATE_INDEX = "CREATE INDEX IF NOT EXISTS idx_recall_ts ON recall_events(ts);"

_INSERT = """
INSERT INTO recall_events (
    ts, session_id, turn, query, keywords, cache_hit,
    matched_count, recalled_ids, injected, injected_chars, skipped_dup, reason
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""


class RecallLog:
    """Append-only recall event log.

    Thread-safe (the agent event loop and any background rebuild thread can
    reach it). ``record`` never raises: recall telemetry must not be able to
    break a conversation turn.
    """

    def __init__(self, db_path: str):
        self._db_path = db_path
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=5)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(_CREATE_TABLE)
        self._conn.execute(_CREATE_INDEX)
        self._conn.commit()

    def record(
        self,
        *,
        turn: int,
        keywords: list,
        cache_hit: bool,
        matched_ids: list,
        injected: bool,
        injected_chars: int,
        skipped_dup: int,
        reason: str,
        query: str = "",
        session_id: str = "",
    ) -> None:
        row = (
            datetime.now(timezone.utc).isoformat(),
            session_id or "",
            int(turn or 0),
            (query or "")[:_MAX_QUERY_CHARS],
            json.dumps(list(keywords or []), ensure_ascii=False),
            int(bool(cache_hit)),
            len(matched_ids or []),
            json.dumps(list(matched_ids or []), ensure_ascii=False),
            int(bool(injected)),
            int(injected_chars or 0),
            int(skipped_dup or 0),
            reason or "",
        )
        try:
            with self._lock:
                self._conn.execute(_INSERT, row)
                self._conn.commit()
        except Exception:
            logger.warning("[RecallLog] write failed", exc_info=True)

    def close(self) -> None:
        try:
            with self._lock:
                self._conn.close()
        except Exception:
            pass
