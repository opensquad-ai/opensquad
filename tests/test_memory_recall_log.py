"""Recall telemetry: MemoryManager writes one recall_events row per turn,
and the long_memory panel query aggregates it.

The writer (``opensquad.memory_recall_log.RecallLog`` + instrumentation in
``MemoryManager.auto_recall``) and the reader (``plugins.long_memory.query``)
run in different processes, so these tests pin both halves against the same
on-disk schema.
"""

import json
import os
import sqlite3

from opensquad.memory_manager import MemoryManager
from opensquad.memory_recall_log import RecallLog
from plugins.long_memory import query as lm_query


class _StubAM:
    """Minimal AgentMemory stand-in: only `query()` and the data dir are used."""

    def __init__(self, data_dir, matched=None):
        self._data_dir = data_dir
        self._matched = matched or []

    def query(self, **kwargs):
        return {
            "prompt_text": "MEMORY BLOCK" if self._matched else "",
            "matched_entries": list(self._matched),
        }


def _events(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM recall_events ORDER BY id")]
    finally:
        conn.close()


# ── Writer ──


def test_recall_log_persists_and_never_raises(tmp_path):
    db_path = str(tmp_path / "recall.db")
    log = RecallLog(db_path)
    log.record(
        turn=1,
        keywords=["alpha"],
        cache_hit=False,
        matched_ids=["mem_1"],
        injected=True,
        injected_chars=42,
        skipped_dup=0,
        reason="injected",
        query="hello",
    )

    rows = _events(db_path)
    assert len(rows) == 1
    row = rows[0]
    assert json.loads(row["keywords"]) == ["alpha"]
    assert json.loads(row["recalled_ids"]) == ["mem_1"]
    assert row["matched_count"] == 1
    assert row["injected"] == 1
    assert row["injected_chars"] == 42
    assert row["reason"] == "injected"

    # A closed connection must be swallowed, not raised into the turn.
    log.close()
    log.record(
        turn=2,
        keywords=[],
        cache_hit=False,
        matched_ids=[],
        injected=False,
        injected_chars=0,
        skipped_dup=0,
        reason="no_query",
        query="x" * 5000,
    )


def test_auto_recall_records_injected_event(tmp_path):
    mm = MemoryManager(agent_memory=_StubAM(str(tmp_path), matched=[{"id": "mem_7"}]), agent_name="T")
    mm._extract_keywords_from_context = lambda messages, query: ["alpha"]
    mm.advance_turn()

    text = mm.auto_recall([], "what about alpha?")

    assert "MEMORY BLOCK" in text
    rows = _events(str(tmp_path / "recall.db"))
    assert len(rows) == 1
    assert rows[0]["reason"] == "injected"
    assert rows[0]["injected"] == 1
    assert json.loads(rows[0]["recalled_ids"]) == ["mem_7"]


def test_auto_recall_records_no_match(tmp_path):
    mm = MemoryManager(agent_memory=_StubAM(str(tmp_path)), agent_name="T")
    mm._extract_keywords_from_context = lambda messages, query: ["zzz"]
    mm.advance_turn()

    assert mm.auto_recall([], "unrelated") == ""
    row = _events(str(tmp_path / "recall.db"))[0]
    assert row["reason"] == "no_match"
    assert row["injected"] == 0
    assert row["matched_count"] == 0


def test_auto_recall_records_no_keywords(tmp_path):
    mm = MemoryManager(agent_memory=_StubAM(str(tmp_path)), agent_name="T")
    mm._extract_keywords_from_context = lambda messages, query: []
    mm.advance_turn()

    mm.auto_recall([], "hi")
    assert _events(str(tmp_path / "recall.db"))[0]["reason"] == "no_keywords"


def test_auto_recall_without_data_dir_does_not_record_or_raise(tmp_path):
    class _NoDirAM:
        def query(self, **kwargs):
            return {"prompt_text": "", "matched_entries": []}

    mm = MemoryManager(agent_memory=_NoDirAM(), agent_name="T")
    assert mm._recall_log is None
    mm._extract_keywords_from_context = lambda messages, query: ["a"]
    mm.advance_turn()
    assert mm.auto_recall([], "hi") == ""


# ── Reader (plugin query) ──


_ENTRIES_SCHEMA = """
CREATE TABLE entries (
    id TEXT PRIMARY KEY, entry_type TEXT, topic TEXT, summary TEXT, body TEXT,
    source TEXT, category TEXT, timestamp REAL, date_str TEXT, keywords_json TEXT,
    access_count INTEGER DEFAULT 0, last_accessed REAL, importance INTEGER, supersedes TEXT
)
"""


def _make_agent(root, agent_id, entries, events):
    agent_dir = os.path.join(root, "agents", "a1")
    os.makedirs(agent_dir, exist_ok=True)
    with open(os.path.join(agent_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"agent_id": agent_id, "agent_name": "A1"}, f)

    mem_dir = os.path.join(agent_dir, "data", "long_memory")
    os.makedirs(mem_dir, exist_ok=True)

    conn = sqlite3.connect(os.path.join(mem_dir, "memory.db"))
    conn.execute(_ENTRIES_SCHEMA)
    for e in entries:
        conn.execute(
            "INSERT INTO entries (id, entry_type, topic, timestamp, importance) VALUES (?, ?, ?, ?, ?)",
            (e["id"], e["entry_type"], e["topic"], e["timestamp"], e.get("importance", 3)),
        )
    conn.commit()
    conn.close()

    log = RecallLog(os.path.join(mem_dir, "recall.db"))
    for ev in events:
        log.record(**ev)
    log.close()
    return root


def test_query_recall_aggregates(tmp_path):
    root = str(tmp_path)
    _make_agent(
        root,
        "a1-001",
        entries=[
            {"id": "mem_1", "entry_type": "knowledge", "topic": "T1", "timestamp": 1000.0},
            {"id": "mem_2", "entry_type": "experience", "topic": "T2", "timestamp": 2000.0},
        ],
        events=[
            dict(
                turn=1,
                keywords=["alpha", "beta"],
                cache_hit=False,
                matched_ids=["mem_1"],
                injected=True,
                injected_chars=400,
                skipped_dup=0,
                reason="injected",
                query="q1",
            ),
            dict(
                turn=2,
                keywords=["gamma"],
                cache_hit=True,
                matched_ids=[],
                injected=False,
                injected_chars=0,
                skipped_dup=0,
                reason="no_match",
                query="q2",
            ),
        ],
    )

    result = lm_query.query_data(root, {"agent_id": "a1-001", "dataset": "recall", "range": "all"})

    summary = result["recall"]["summary"]
    assert summary["turns"] == 2
    assert summary["injected_turns"] == 1
    assert summary["hit_rate"] == 0.5
    assert summary["cache_hits"] == 1
    assert summary["unique_keywords"] == 3

    assert {k["keyword"] for k in result["recall"]["top_keywords"]} == {"alpha", "beta", "gamma"}
    top = result["recall"]["top_entries"]
    assert [(t["id"], t["count"], t["topic"]) for t in top] == [("mem_1", 1, "T1")]
    assert {r["reason"] for r in result["recall"]["reasons"]} == {"injected", "no_match"}
    assert len(result["recall"]["recent"]) == 2


def test_entries_dataset_attaches_recall_heat(tmp_path):
    root = str(tmp_path)
    _make_agent(
        root,
        "a1-001",
        entries=[
            {"id": "mem_1", "entry_type": "knowledge", "topic": "T1", "timestamp": 1000.0},
            {"id": "mem_2", "entry_type": "experience", "topic": "T2", "timestamp": 2000.0},
        ],
        events=[
            dict(
                turn=1,
                keywords=["a"],
                cache_hit=False,
                matched_ids=["mem_1"],
                injected=True,
                injected_chars=10,
                skipped_dup=0,
                reason="injected",
            ),
            dict(
                turn=2,
                keywords=["a"],
                cache_hit=False,
                matched_ids=["mem_1", "mem_2"],
                injected=True,
                injected_chars=10,
                skipped_dup=0,
                reason="injected",
            ),
        ],
    )

    result = lm_query.query_data(root, {"agent_id": "a1-001"})
    heat = {m["id"]: (m["recall_count"], bool(m["last_recalled_at"])) for m in result["memories"]}
    assert heat["mem_1"] == (2, True)
    assert heat["mem_2"] == (1, True)


def test_recall_dataset_without_log_reports_missing(tmp_path):
    root = str(tmp_path)
    agent_dir = os.path.join(root, "agents", "a1")
    os.makedirs(agent_dir)
    with open(os.path.join(agent_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"agent_id": "a1-001", "agent_name": "A1"}, f)

    result = lm_query.query_data(root, {"agent_id": "a1-001", "dataset": "recall"})
    assert result["recall"]["summary"]["turns"] == 0
    assert result["meta"]["error"] == "Recall log not found"


def test_recall_dataset_unknown_agent(tmp_path):
    result = lm_query.query_data(str(tmp_path), {"agent_id": "nope", "dataset": "recall"})
    assert result["recall"]["summary"]["turns"] == 0
    assert "not found" in result["meta"]["error"]


def test_shared_knowledge_has_independent_injection_windows(tmp_path, monkeypatch):
    from opensquad.session_parallel import TurnLocal, reset_turn_local, set_turn_local

    monkeypatch.delenv("OPENSQUAD_RECALL_LOG", raising=False)
    store = _StubAM(str(tmp_path), matched=[{"id": "first"}])
    mm = MemoryManager(store, "demo")
    mm._extract_keywords_from_context = lambda messages, query: [query]

    def recall(sid, query, length):
        token = set_turn_local(TurnLocal(sid=sid))
        try:
            mm.advance_turn()
            return mm.auto_recall([], query, req_length=length)
        finally:
            reset_turn_local(token)

    assert "MEMORY BLOCK" in recall("a", "private", 10)
    assert recall("a", "private", 13) == ""
    assert "MEMORY BLOCK" in recall("b", "private", 14)
    store._matched = []
    assert recall("c", "unrelated", 3) == ""
    mm._recall_log.close()
    rows = _events(str(tmp_path / "recall.db"))
    assert all(row["query"] == "" and row["keywords"] == "[]" for row in rows)
    monkeypatch.setenv("OPENSQUAD_RECALL_LOG", "off")
    assert MemoryManager(store, "demo")._recall_log is None
