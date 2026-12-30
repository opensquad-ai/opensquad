"""Recall quality filters (P1-P4):

P1 auto-recall injects summary only; Detail (body) is reserved for explicit queries.
P2 an entry a newer entry replaced is not recalled.
P3 one event cluster cannot monopolise the hit list.
P4 memories already injected are not injected again turn after turn.
"""

from opensquad.memory_manager import MemoryManager
from opensquad.tools.agent_memory_tool.memory import AgentMemory


def _am(tmp_path, **kw):
    return AgentMemory(data_dir=str(tmp_path), **kw)


# ── P1: Detail is explicit-query only ──


def test_fast_recall_omits_detail(tmp_path):
    am = _am(tmp_path)
    am.write(topic="GPU fault", keywords=["gpu", "fault"], summary="short summary", body="D" * 2000, source="T")

    fast = am.query(keywords=["gpu"], depth="fast", token_budget=3000)
    assert "short summary" in fast["prompt_text"]
    assert "Detail:" not in fast["prompt_text"]

    standard = am.query(keywords=["gpu"], depth="standard", token_budget=3000)
    assert "Detail:" in standard["prompt_text"]


# ── P2: superseded entries are excluded ──


def test_superseded_entry_not_recalled(tmp_path):
    am = _am(tmp_path)
    old = am.write(topic="case B15B90", keywords=["b15b90", "gpu"], summary="original conclusion", source="T")
    new = am.write(
        topic="case B15B90", keywords=["b15b90", "gpu"], summary="corrected conclusion", source="T", supersedes=old
    )

    result = am.query(keywords=["b15b90", "gpu"], depth="fast", token_budget=3000)
    ids = [e["id"] for e in result["matched_entries"]]
    assert new in ids
    assert old not in ids
    assert "corrected conclusion" in result["prompt_text"]
    assert "original conclusion" not in result["prompt_text"]


def test_superseded_entry_returns_when_replacement_deleted(tmp_path):
    am = _am(tmp_path)
    old = am.write(topic="orphan", keywords=["orphan"], summary="only copy", source="T")
    new = am.write(topic="orphan", keywords=["orphan"], summary="replacement", source="T", supersedes=old)
    am._store.remove(new)

    result = am.query(keywords=["orphan"], depth="fast", token_budget=3000)
    assert old in [e["id"] for e in result["matched_entries"]]


# ── P3: cluster dedup ──


def test_same_cluster_capped_and_slot_freed(tmp_path):
    am = _am(tmp_path)
    # Three near-identical entries (same case) + one distinct, all matching the query.
    for i in range(3):
        am.write(topic=f"B15B90 note {i}", keywords=["b15b90", "gpu", "pcie"], summary=f"note {i}", source="T")
    distinct = am.write(topic="Unrelated", keywords=["b15b90", "driver"], summary="distinct angle", source="T")

    result = am.query(keywords=["b15b90", "gpu", "pcie", "driver"], depth="fast", token_budget=3000, top_n_entries=10)
    ids = [e["id"] for e in result["matched_entries"]]
    cluster = [i for i in ids if i != distinct]
    assert len(cluster) <= 2
    assert distinct in ids


# ── P5': df-weighted exact evidence + relative floor (fast only) ──


def test_generic_term_scores_below_specific_term(tmp_path):
    """Same raw hit count, but the term shared by many entries must lose."""
    am = _am(tmp_path)
    for i in range(5):
        am.write(topic=f"filler {i}", keywords=["common"], summary="filler", source="T")
    am.write(topic="target", keywords=["unique"], summary="the target", source="T")

    result = am.query(keywords=["common", "unique"], depth="fast", token_budget=3000)
    by_topic = {e["topic"]: e["relevance_score"] for e in result["matched_entries"]}
    # Raw counts tie at 1; 1/df separates them (unique df=1, common df=6).
    filler_scores = [s for topic, s in by_topic.items() if topic.startswith("filler")]
    assert filler_scores, "expected the generic-term hit to be recalled"
    assert by_topic["target"] > max(filler_scores)


def test_relative_floor_drops_far_below_best(tmp_path):
    am = _am(tmp_path)
    best = am.write(topic="best", keywords=["alpha", "beta"], summary="on topic", source="T")
    # Topic must not contain the query term, or fuzzy matching reinflates them.
    noise_ids = [am.write(topic=f"item {i}", keywords=["noise"], summary="off topic", source="T") for i in range(10)]

    result = am.query(keywords=["alpha", "beta", "noise"], depth="fast", token_budget=3000, min_relevance_share=0.1)
    ids = [e["id"] for e in result["matched_entries"]]
    assert best in ids
    assert not (set(ids) & set(noise_ids))


def test_relative_floor_keeps_weaker_but_comparable_hits(tmp_path):
    am = _am(tmp_path)
    top = am.write(topic="top", keywords=["alpha", "beta"], summary="top", source="T")
    sibling = am.write(topic="sibling", keywords=["alpha"], summary="sibling", source="T")

    result = am.query(keywords=["alpha", "beta"], depth="fast", token_budget=3000, min_relevance_share=0.1)
    ids = [e["id"] for e in result["matched_entries"]]
    assert top in ids and sibling in ids  # 1.0 vs 2.0 -> 50% of best, well above the 10% floor


def test_relative_floor_does_not_wipe_small_corpus(tmp_path):
    am = _am(tmp_path)
    ids = [am.write(topic=f"note {i}", keywords=["history", f"h{i}"], summary="s", source="T") for i in range(3)]
    result = am.query(keywords=["history"], depth="fast", token_budget=3000, min_relevance_share=0.1)
    assert {e["id"] for e in result["matched_entries"]} == set(ids)


def test_auto_recall_drops_exact_less_hits_but_query_keeps_them(tmp_path):
    """A topic the store knows nothing about must recall nothing.

    Fuzzy substring matching alone produced 10 hits with zero keyword overlap in
    production; that is only acceptable for an explicit query. "war" is used
    rather than "trade" because "trade" is a *prefix* of "trade war" and is now
    a legitimate hit (see the prefix tests).
    """
    am = _am(tmp_path)
    am.write(topic="item", keywords=["trade war"], summary="s", source="T")

    auto = am.query(keywords=["war"], depth="fast", token_budget=3000, require_exact_match=True)
    assert auto["matched_entries"] == []

    explicit = am.query(keywords=["war"], depth="fast", token_budget=3000)
    assert explicit["matched_entries"]  # substring search still spans "war" -> "trade war"


def test_common_term_alone_does_not_justify_a_recall(tmp_path):
    """A term carried by a tenth of the corpus drags its whole cluster in."""
    am = _am(tmp_path)
    # "common" ends up in 10 of 12 entries -> not distinctive (cutoff 1).
    for i in range(10):
        am.write(topic=f"item {i}", keywords=["common"], summary="filler", source="T")
    target = am.write(topic="target", keywords=["gpu fault"], summary="on topic", source="T")

    gated = am.query(
        keywords=["common", "gpu"],
        depth="fast",
        token_budget=3000,
        require_exact_match=True,
        require_distinctive_term=True,
        distinctive_share=0.1,
    )
    assert [e["id"] for e in gated["matched_entries"]] == [target]

    ungated = am.query(keywords=["common", "gpu"], depth="fast", token_budget=3000, require_exact_match=True)
    assert len(ungated["matched_entries"]) > 1


def test_distinctive_share_can_be_widened(tmp_path):
    """The cut-off is a knob: at 100% every indexed term counts as distinctive."""
    am = _am(tmp_path)
    for i in range(10):
        am.write(topic=f"item {i}", keywords=["common"], summary="filler", source="T")

    gated = am.query(
        keywords=["common"],
        depth="fast",
        token_budget=3000,
        require_exact_match=True,
        require_distinctive_term=True,
        distinctive_share=1.0,
    )
    assert gated["matched_entries"]


def test_query_token_matches_a_longer_indexed_keyword(tmp_path):
    am = _am(tmp_path)
    entry = am.write(topic="item", keywords=["重启验证"], summary="s", source="T")

    result = am.query(keywords=["重启"], depth="fast", token_budget=3000, require_exact_match=True)
    assert entry in [e["id"] for e in result["matched_entries"]]
    # And it is the prefix rule doing the work, not a plain exact hit.
    assert am._store.match_exact_weighted(["重启"], prefix=False) == {}


def test_topic_is_indexed_tokenised(tmp_path):
    """A whole-topic-only index left 重启 unable to reach 重启≠新代码."""
    am = _am(tmp_path)
    entry = am.write(topic="重启≠新代码", keywords=["zzz"], summary="s", source="T")

    for word in ("重启", "代码"):
        result = am.query(keywords=[word], depth="fast", token_budget=3000, require_exact_match=True)
        assert entry in [e["id"] for e in result["matched_entries"]], word


def test_topic_token_backfill_is_idempotent(tmp_path):
    am = _am(tmp_path)
    entry = am.write(topic="重启≠新代码", keywords=["zzz"], summary="s", source="T")

    # Simulate a store indexed by the older code: only the whole topic remains.
    am._store._conn.execute("DELETE FROM keyword_index")
    am._store._conn.execute("DELETE FROM meta WHERE key='topic_tokens_indexed_v1'")
    am._store._conn.commit()

    assert am._store.migrate_topic_tokens() == 1
    assert am._store.migrate_topic_tokens() == 0  # marker makes it a no-op
    result = am.query(keywords=["代码"], depth="fast", token_budget=3000, require_exact_match=True)
    assert entry in [e["id"] for e in result["matched_entries"]]


def test_floor_is_opt_in_not_deprived_from_depth(tmp_path):
    """The floor must never be inferred from depth: only auto-recall asks for it.

    A `memory_query` at any depth — including "fast" — keeps the long tail.
    """
    am = _am(tmp_path)
    am.write(topic="best", keywords=["alpha", "beta"], summary="on topic", source="T")
    noise_ids = {am.write(topic=f"item {i}", keywords=["noise"], summary="off topic", source="T") for i in range(10)}

    no_floor = am.query(keywords=["alpha", "beta", "noise"], depth="fast", token_budget=3000)
    assert {e["id"] for e in no_floor["matched_entries"]} & noise_ids

    with_floor = am.query(keywords=["alpha", "beta", "noise"], depth="fast", token_budget=3000, min_relevance_share=0.1)
    assert not ({e["id"] for e in with_floor["matched_entries"]} & noise_ids)


class _RecordingAM:
    def __init__(self, data_dir):
        self._data_dir = data_dir
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(kwargs)
        return {"prompt_text": "BLOCK", "matched_entries": [{"id": "mem_1"}]}


def test_auto_recall_requests_floor_but_query_tool_does_not(tmp_path):
    am = _RecordingAM(str(tmp_path))
    mm = MemoryManager(agent_memory=am, agent_name="T")
    mm._extract_keywords_from_context = lambda messages, query: ["alpha"]

    mm.advance_turn()
    mm.auto_recall([], "alpha", req_length=10)
    assert am.calls[-1]["min_relevance_share"] == 0.1

    mm.query_deep(query_text="alpha", depth="deep")
    assert am.calls[-1].get("min_relevance_share", 0.0) == 0.0


def test_auto_recall_uses_its_own_token_budget(tmp_path):
    am = _RecordingAM(str(tmp_path))
    mm = MemoryManager(agent_memory=am, agent_name="T", config={"auto_recall_token_budget": 600})
    mm._extract_keywords_from_context = lambda messages, query: ["alpha"]

    mm.advance_turn()
    mm.auto_recall([], "alpha", req_length=10)
    assert am.calls[-1]["token_budget"] == 600

    # An explicit query keeps the generous budget it was given.
    mm.query_deep(query_text="alpha", depth="deep")
    assert am.calls[-1]["token_budget"] == 3000


def test_auto_recall_budget_bounds_the_rendered_prompt(tmp_path):
    """The budget bounds what is *rendered*, not the candidate list.

    ``matched_entries`` is the ranked candidate set (and what recall telemetry
    counts); the injected text is what the budget actually caps. Reading the
    panel's match count as "entries injected" overstates it.
    """
    am = _am(tmp_path)
    for i in range(12):
        am.write(topic=f"note {i}", keywords=["alpha", f"tag{i}"], summary="detail " * 300, source="T")

    generous = am.query(keywords=["alpha"], depth="fast", token_budget=3000)
    tight = am.query(keywords=["alpha"], depth="fast", token_budget=600)
    assert 0 < len(tight["prompt_text"]) < len(generous["prompt_text"])
    assert len(tight["matched_entries"]) == len(generous["matched_entries"])


# ── Keyword extraction: intent comes from the user, not from tool output ──


class _NoDataDirAM:
    """No _data_dir -> no recall log, so these stay pure unit tests."""


def _bare_mm():
    return MemoryManager(agent_memory=_NoDataDirAM(), agent_name="T")


def test_tool_and_assistant_content_is_not_mined_for_keywords():
    mm = _bare_mm()
    messages = [
        {"role": "tool", "content": "zzscaffold zzboilerplate tappable suggestions"},
        {"role": "assistant", "content": "zzreply Detail finish"},
    ]
    keywords = mm._extract_keywords_from_context(messages, "alpha beta gamma delta")
    assert {"alpha", "beta"} & set(keywords)  # query keywords were extracted at all
    assert not ({"zzscaffold", "zzboilerplate", "tappable", "zzreply"} & set(keywords))


def test_keyword_poor_followup_falls_back_to_last_user_turn_only():
    mm = _bare_mm()
    messages = [
        {"role": "user", "content": "zzprevious"},
        {"role": "tool", "content": "zzscaffold"},
    ]
    keywords = mm._extract_keywords_from_context(messages, "再详细点")
    assert "zzprevious" in keywords
    assert "zzscaffold" not in keywords


def test_rich_query_does_not_reach_into_context():
    mm = _bare_mm()
    messages = [{"role": "user", "content": "zzprevious"}]
    keywords = mm._extract_keywords_from_context(messages, "alpha beta gamma")
    assert {"alpha", "beta", "gamma"} & set(keywords)
    assert "zzprevious" not in keywords


# ── P4: no repeat injection while still in context ──


class _StubAM:
    def __init__(self, data_dir, matched):
        self._data_dir = data_dir
        self._matched = matched

    def query(self, **kwargs):
        return {"prompt_text": "BLOCK", "matched_entries": list(self._matched)}


def test_same_entries_under_drifting_keywords_not_reinjected(tmp_path):
    matched = [{"id": "mem_1"}, {"id": "mem_2"}]
    mm = MemoryManager(agent_memory=_StubAM(str(tmp_path), matched=matched), agent_name="T")

    # Turn 1: inject.
    mm.advance_turn()
    mm._extract_keywords_from_context = lambda messages, query: ["gpu"]
    assert mm.auto_recall([], "gpu issue", req_length=10) != ""

    # Turn 2: different keywords -> different cache_key, same memories.
    mm.advance_turn()
    mm._extract_keywords_from_context = lambda messages, query: ["gpu", "driver"]
    assert mm.auto_recall([], "gpu driver issue", req_length=14) == ""

    # Turn 3: request length unknown (no chat_api) must still not re-inject.
    mm.advance_turn()
    mm._extract_keywords_from_context = lambda messages, query: ["pcie"]
    assert mm.auto_recall([], "pcie issue", req_length=0) == ""


def test_reinjects_after_previous_injection_left_context(tmp_path):
    matched = [{"id": "mem_1"}]
    mm = MemoryManager(agent_memory=_StubAM(str(tmp_path), matched=matched), agent_name="T")
    mm._extract_keywords_from_context = lambda messages, query: ["gpu"]

    mm.advance_turn()
    assert mm.auto_recall([], "gpu", req_length=10) != ""

    # History was trimmed: req shrank below the length it had at injection.
    mm.advance_turn()
    assert mm.auto_recall([], "gpu", req_length=4) != ""
