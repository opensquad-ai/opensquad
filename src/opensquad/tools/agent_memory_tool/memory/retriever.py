from __future__ import annotations

"""
Multi-level memory retriever

Four retrieval depths:
    fast     -- Tier 0 exact + Tier 1 fuzzy                      (milliseconds)
    standard -- Tier 0+1 + Tier 2 PPMI association expansion     (hundreds of ms)
    deep     -- Tier 0+1+2 + Tier 3 hidden-chain inference       (seconds)

Long-text intelligent handling:
    When input exceeds long_threshold characters, TF-IDF extracts weighted keywords
    split into core / important / supplement tiers; each Tier uses a different subset:
        Tier 0 exact:  core + important
        Tier 1 fuzzy:  core only
        Tier 2 expand: core only
        Tier 3 chain:  core only
    Supplement words are used for secondary verification during scoring (bonus only, no penalty).

Layered loading strategy (pack as much info as possible within the token budget):
    Most relevant entry:  topic -> keywords -> summary -> body (truncated)
    Next relevant:        topic -> keywords -> summary
    Then:                 topic -> keywords
    Last:                 association hint

Time weight: inverse decay 1/(1+lambda*days)
"""

import time

import numpy as np
import tiktoken

from .chain import discover_hidden_chain
from .storage import MemoryStore, extract_keywords_jieba, extract_keywords_weighted

# ========================
# tiktoken encoder (lazy init)
# ========================
_encoder = None


def _get_encoder():
    global _encoder
    if _encoder is None:
        _encoder = tiktoken.get_encoding("cl100k_base")  # GPT-4 / GPT-3.5 universal
    return _encoder


def count_tokens(text):
    """Precisely count the number of tokens in text."""
    if not text:
        return 0
    return len(_get_encoder().encode(text))


class MemoryRetriever:
    """
    Multi-level memory retriever.

    Binds a MemoryStore and an optional co-occurrence matrix at init time;
    call retrieve() afterwards to query.
    The association matrix and vocab_dict can be set or updated later via
    set_association_matrix().

    Usage:
        retriever = MemoryRetriever(store)
        retriever.set_association_matrix(ppmi_matrix, vocab_dict)

        # Everyday conversation: fast
        result = retriever.retrieve(keywords=["tariff"], depth="fast")

        # Needs association: standard
        result = retriever.retrieve(keywords=["tariff", "trade"], depth="standard")

        # Complex reasoning: deep
        result = retriever.retrieve(keywords=["trump", "tariff", "A-share"], depth="deep")
    """

    def __init__(self, store, ppmi_matrix=None, vocab_dict=None, cooccurrence_matrix=None):
        """
        Args:
            store: MemoryStore -- memory storage instance
            ppmi_matrix: scipy csr_matrix | None -- PPMI matrix (needed for standard/deep)
            vocab_dict: dict | None -- word-to-index mapping
            cooccurrence_matrix: scipy sparse matrix | None -- raw co-occurrence matrix (deep fallback)
        """
        self.store = store
        self.ppmi_matrix = ppmi_matrix
        self.vocab_dict = vocab_dict
        self.cooccurrence_matrix = cooccurrence_matrix
        # Cache reverse mapping idx->word to avoid rebuilding on every _expand_keywords call
        self._idx_to_word = {v: k for k, v in vocab_dict.items()} if vocab_dict else {}

    def set_association_matrix(self, ppmi_matrix, vocab_dict, cooccurrence_matrix=None):
        """Set or update the PPMI association matrix."""
        self.ppmi_matrix = ppmi_matrix
        self.vocab_dict = vocab_dict
        # Update reverse mapping cache
        self._idx_to_word = {v: k for k, v in vocab_dict.items()} if vocab_dict else {}
        if cooccurrence_matrix is not None:
            self.cooccurrence_matrix = cooccurrence_matrix

    # ========================
    # Main entry point
    # ========================

    def retrieve(
        self,
        user_input=None,
        keywords=None,
        depth="standard",
        token_budget=1000,
        time_range=None,
        time_recent=None,
        time_decay=0.1,
        source_filter=None,
        top_n_expand=10,
        top_n_entries=10,
        chain_fuzzy=False,
        long_threshold=80,
        core_ratio=0.2,
        important_ratio=0.4,
        include_detail=None,
        cluster_overlap=0.6,
        max_per_cluster=2,
        min_relevance_share=0.0,
        require_exact_match=False,
        require_distinctive_term=False,
        distinctive_share=0.1,
    ):
        """
        Multi-level memory retrieval.

        Args:
            user_input:    str | None -- raw user input text (keywords auto-extracted)
            keywords:      list[str] | None -- keywords given directly by AI (higher priority)
            depth:         str -- "fast" / "standard" / "deep"
            include_detail: bool | None -- inject each hit's full ``body`` as "Detail".
                Defaults to ``depth != "fast"``: auto-recall (fast) injects
                topic/keywords/summary only, while an explicit memory_query may
                carry the full text. Recovered detail is what blew the injection
                budget (one 500-token body crowded out nine other hits).
            cluster_overlap: float -- keyword containment at/above which two hits
                are treated as the same event cluster (default 0.6).
            max_per_cluster: int -- how many hits one cluster may occupy in the
                final list (default 2).
            min_relevance_share: float -- fraction of the best hit's relevance a
                hit must reach to be kept (default 0.0 = keep all). Opt-in by the
                caller, NOT derived from ``depth``: only automatic recall passes
                it, so an explicit ``memory_query`` — at any depth — always keeps
                the long tail.
            require_exact_match: bool -- drop hits with no exact keyword match
                (default False). Also auto-recall only: fuzzy substring matching
                will otherwise invent hits for a topic the store knows nothing
                about (measured: 10 hits, zero keyword overlap, on a query whose
                terms do not exist in the corpus at all).
            require_distinctive_term: bool -- keep only hits sharing at least one
                *distinctive* query term (default False). Auto-recall only: a term
                carried by a tenth of the corpus pulls its whole cluster in, which
                the relative floor cannot cut (measured: "任务" df=14/81 dragged ten
                unrelated entries into an answer about the memory system).
            distinctive_share: float -- a term is distinctive when its document
                frequency is at most this share of the corpus (default 0.1).
            token_budget:  int -- max tokens for prompt injection
            time_range:    tuple(start_ts, end_ts) | None -- exact time-range filter
            time_recent:   float | None -- last N hours
            time_decay:    float -- time decay coefficient lambda (inverse fn 1/(1+lambda*days))
            source_filter: str | None -- search only a specific agent's memories
            top_n_expand:  int -- take top-N associated words during association expansion
            top_n_entries: int -- max memory entries to return
            chain_fuzzy:   bool -- whether hidden-chain words also do fuzzy matching (default False)
            long_threshold: int -- long-text mode trigger threshold (chars), default 80
            core_ratio:    float -- fraction of extracted words that are core, default 0.2
            important_ratio: float -- fraction of extracted words that are important, default 0.4

        Returns:
            dict -- {
                "prompt_text":       str,       # assembled injection text (<=token_budget)
                "matched_entries":   list[dict], # hit entry details
                "expanded_keywords": list[str],  # association-expanded words (standard/deep)
                "chain":             dict|None,  # inference chain result (deep only)
                "search_stats":      dict,       # search statistics
            }
        """
        if include_detail is None:
            include_detail = depth != "fast"

        t_start = time.time()
        stats = {
            "depth_used": depth,
            "total_entries_scanned": len(self.store),
            "time_filtered": 0,
            "exact_hits": 0,
            "fuzzy_hits": 0,
            "assoc_hits": 0,
            "superseded_filtered": 0,
            "cluster_dupes_dropped": 0,
            "weak_exact_filtered": 0,
            "exact_less_dropped": 0,
            "unselective_dropped": 0,
            "long_text_mode": False,
            "time_ms": 0,
        }

        # === Step 0: Determine query keywords (with long-text intelligent tiering) ===

        # Keywords provided directly by AI (already judged by AI, treated as core)
        ai_keywords = list(keywords) if keywords else []

        # Determine whether long-text mode
        is_long = user_input and isinstance(user_input, str) and len(user_input) > long_threshold

        if is_long:
            # ---- Long-text mode: TF-IDF extraction + tiering ----
            stats["long_text_mode"] = True
            weighted_kws = extract_keywords_weighted(user_input, top_k=25, long_threshold=long_threshold)

            # Remove keywords already given by AI (avoid duplicates)
            ai_set = set(ai_keywords)
            weighted_kws = [(w, s) for w, s in weighted_kws if w not in ai_set]

            total = len(weighted_kws)
            core_count = max(3, int(total * core_ratio))
            important_count = max(3, int(total * important_ratio))

            # Split into three tiers (weighted_kws already sorted by weight descending)
            core_words = [w for w, _ in weighted_kws[:core_count]]
            important_words = [w for w, _ in weighted_kws[core_count : core_count + important_count]]
            supplement_words = [w for w, _ in weighted_kws[core_count + important_count :]]

            # Merge AI keywords into core words (they are key terms already judged by AI)
            core_keywords = ai_keywords + core_words

            # Keyword sets used by each Tier
            tier0_keywords = core_keywords + important_words  # exact: core + important
            tier1_keywords = core_keywords  # fuzzy: core only
            tier2_keywords = core_keywords  # expand: core only
            tier3_keywords = core_keywords  # chain: core only

            stats["core_keywords"] = core_keywords
            stats["important_keywords"] = important_words
            stats["supplement_keywords"] = supplement_words

        else:
            # ---- Short-text mode: original logic unchanged ----
            if ai_keywords and user_input:
                # Both given: merge and deduplicate
                auto_kw = extract_keywords_jieba(user_input)
                merged = list(ai_keywords)
                for w in auto_kw:
                    if w not in merged:
                        merged.append(w)
                query_keywords = merged
            elif ai_keywords:
                query_keywords = ai_keywords
            elif user_input:
                query_keywords = extract_keywords_jieba(user_input)
            else:
                query_keywords = []

            if not query_keywords:
                return self._empty_result(stats, t_start)

            # Short text: all Tiers use the same keyword set
            tier0_keywords = query_keywords
            tier1_keywords = query_keywords
            tier2_keywords = query_keywords
            tier3_keywords = query_keywords
            core_keywords = query_keywords
            supplement_words = []

        if not tier0_keywords:
            return self._empty_result(stats, t_start)

        # === Step 1: Time-range / source pre-filter (SQL, no full-table load) ===
        allowed_ids = None
        if time_range or time_recent or source_filter:
            allowed_ids = set(
                self.store.list_entry_ids(
                    source_filter=source_filter,
                    time_range=time_range,
                    time_recent=time_recent,
                )
            )
            if time_range or time_recent:
                if source_filter:
                    source_count = len(self.store.list_entry_ids(source_filter=source_filter))
                    stats["time_filtered"] = source_count - len(allowed_ids)
                else:
                    stats["time_filtered"] = len(self.store) - len(allowed_ids)

        # === Step 2: Tier 0 exact matching (df-weighted) ===
        exact_weighted = self.store.match_exact_weighted(tier0_keywords)
        if allowed_ids is not None:
            exact_weighted = {eid: v for eid, v in exact_weighted.items() if eid in allowed_ids}
        exact_hits = {eid: weight for eid, (weight, _kws) in exact_weighted.items()}
        stats["exact_hits"] = len(exact_hits)

        # Terms selective enough that matching one is evidence of relevance.
        selective_ids: set = set()
        if require_distinctive_term:
            cutoff = max(1, int(len(self.store) * distinctive_share))
            selective_ids = self.store.selective_match_ids(tier0_keywords, max_df=cutoff)
            stats["selective_cutoff"] = cutoff

        # === Step 3: Tier 1 fuzzy matching ===
        fuzzy_hits = self.store.search_fuzzy(tier1_keywords)
        if allowed_ids is not None:
            fuzzy_hits = {eid: s for eid, s in fuzzy_hits.items() if eid in allowed_ids}
        stats["fuzzy_hits"] = len(fuzzy_hits)

        # === Step 4: Tier 2 association expansion (standard / deep) ===
        expanded_keywords = []
        assoc_hits = {}

        if depth in ("standard", "deep") and self.ppmi_matrix is not None and self.vocab_dict is not None:
            expanded_keywords = self._expand_keywords(tier2_keywords, top_n=top_n_expand)
            if expanded_keywords:
                assoc_exact = self.store.search_exact(expanded_keywords)
                assoc_fuzzy = self.store.search_fuzzy(expanded_keywords)
                # Merge; association-expanded hits have half weight
                for eid, n in assoc_exact.items():
                    if allowed_ids is not None and eid not in allowed_ids:
                        continue
                    assoc_hits[eid] = assoc_hits.get(eid, 0) + n * 0.5
                for eid, s in assoc_fuzzy.items():
                    if allowed_ids is not None and eid not in allowed_ids:
                        continue
                    assoc_hits[eid] = max(assoc_hits.get(eid, 0), s * 0.3)
                stats["assoc_hits"] = len(assoc_hits)

        # === Step 5: Tier 3 hidden-chain inference (deep) ===
        chain_result = None
        if depth == "deep" and self.ppmi_matrix is not None and self.vocab_dict is not None:
            if len(tier3_keywords) >= 2:
                chain_result = discover_hidden_chain(
                    self.ppmi_matrix,
                    self.vocab_dict,
                    tier3_keywords,
                    top_k_candidates=50,
                    alpha=0.85,
                    min_edge_weight=0.1,
                    top_n=10,
                    fallback_matrix=self.cooccurrence_matrix,
                )
                # Also query memory for hidden words on the chain
                if chain_result and chain_result.get("hidden_words"):
                    chain_words = [hw["word"] for hw in chain_result["hidden_words"][:5]]
                    chain_hits = self.store.search_exact(chain_words)
                    for eid, n in chain_hits.items():
                        if allowed_ids is not None and eid not in allowed_ids:
                            continue
                        assoc_hits[eid] = assoc_hits.get(eid, 0) + n * 0.4
                    # Optional: fuzzy match hidden-chain words as well
                    if chain_fuzzy:
                        chain_fuzzy_hits = self.store.search_fuzzy(chain_words)
                        for eid, s in chain_fuzzy_hits.items():
                            if allowed_ids is not None and eid not in allowed_ids:
                                continue
                            assoc_hits[eid] = max(assoc_hits.get(eid, 0), s * 0.2)

        # === Step 6: Combined scoring ===
        all_entry_ids = set(exact_hits.keys()) | set(fuzzy_hits.keys()) | set(assoc_hits.keys())
        if require_exact_match:
            # Fuzzy-only candidates share no query keyword; for auto-recall they
            # are noise (see the param docstring), but an explicit query keeps
            # them — that is what makes "trade" -> "trade war" work.
            exact_only = all_entry_ids & set(exact_hits)
            stats["exact_less_dropped"] = len(all_entry_ids) - len(exact_only)
            all_entry_ids = exact_only
        if require_distinctive_term:
            # Only entries reachable by a selective term; a common term matching
            # on its own is not evidence.
            kept = all_entry_ids & selective_ids
            stats["unselective_dropped"] = len(all_entry_ids) - len(kept)
            all_entry_ids = kept
        if not all_entry_ids:
            return self._empty_result(stats, t_start, expanded_keywords, chain_result)

        # Superseded entries are stale by construction — a newer entry replaced
        # them. Drop them before scoring so the correction takes the slot
        # instead of competing with its own predecessor.
        superseded = self.store.superseded_ids()
        if superseded:
            before = len(all_entry_ids)
            all_entry_ids -= superseded
            stats["superseded_filtered"] = before - len(all_entry_ids)
            if not all_entry_ids:
                return self._empty_result(stats, t_start, expanded_keywords, chain_result)

        now = time.time()
        by_id = self.store.get_many(all_entry_ids)

        # Pass 1: relevance, so the auto-recall floor can be relative. An absolute
        # floor is not portable: ``exact`` is df-weighted, and on a small corpus
        # every term is common, so 1/df collapses and a fixed cut would drop the
        # whole corpus (broken in the time-filter test at N=3).
        candidates = []
        max_relevance = 0.0
        for eid in all_entry_ids:
            entry = by_id.get(eid)
            if entry is None:
                continue
            # The exact component is df-weighted, so a hit on one generic term
            # scores far below a hit on a specific one.
            relevance = exact_hits.get(eid, 0) + fuzzy_hits.get(eid, 0) * 0.6 + assoc_hits.get(eid, 0) * 0.4

            # Long-text mode: supplement-word secondary verification (bonus only, no penalty)
            if supplement_words:
                entry_kws = set(entry.get("keywords") or [])
                entry_text = (entry.get("summary") or "") + (entry.get("body") or "")
                supplement_match = sum(1 for sw in supplement_words if sw in entry_kws or sw in entry_text)
                # Verification multiplier: 1.0 ~ 1.5 (1.5 when all supplement words hit)
                relevance *= 1.0 + 0.5 * (supplement_match / len(supplement_words))

            candidates.append((eid, entry, relevance))
            max_relevance = max(max_relevance, relevance)

        # Automatic recall runs every turn, so it keeps only hits in the same
        # league as the best one — unrelated entries ride in on a single shared
        # phrase and otherwise occupy slots. Callers that want the long tail
        # (any explicit query) leave the share at 0.
        floor = max_relevance * min_relevance_share

        scored_entries = []
        for eid, entry, relevance in candidates:
            if relevance < floor:
                stats["weak_exact_filtered"] += 1
                continue

            # Time dimension (inverse decay, importance-aware)
            entry_importance = entry.get("importance", 3)
            tw = MemoryStore.compute_time_weight(
                entry["timestamp"], decay_lambda=time_decay, now=now, importance=entry_importance
            )

            # Importance factor: importance=3 -> 1.0 (neutral), 5 -> 1.67, 1 -> 0.33
            importance_factor = entry_importance / 3.0

            final_score = relevance * tw * importance_factor

            age_hours = (now - entry["timestamp"]) / 3600.0

            scored_entries.append(
                {
                    "entry_id": eid,
                    "entry": entry,
                    "relevance_score": round(relevance, 4),
                    "time_weight": round(tw, 4),
                    "final_score": round(final_score, 4),
                    "age_hours": round(age_hours, 2),
                }
            )

        # Sort by combined score descending
        scored_entries.sort(key=lambda x: x["final_score"], reverse=True)

        # One case often yields several entries (original + correction + …). Let
        # at most `max_per_cluster` of them occupy slots, so a single event can't
        # monopolise the injection.
        ranked = self._dedupe_clusters(scored_entries, cluster_overlap, max_per_cluster)
        stats["cluster_dupes_dropped"] = len(scored_entries) - len(ranked)
        scored_entries = ranked[:top_n_entries]

        # === Step 7: Layered loading (within token budget) ===
        prompt_text, loaded_info = self._layered_load(
            scored_entries, token_budget, expanded_keywords, chain_result, include_detail=include_detail
        )

        stats["time_ms"] = round((time.time() - t_start) * 1000, 2)

        # Build matched_entries output (exclude raw entry full text to avoid redundancy)
        matched_output = []
        for se in scored_entries:
            entry = se["entry"]
            matched_output.append(
                {
                    "id": se["entry_id"],
                    "entry_id": se["entry_id"],
                    "topic": entry.get("topic"),
                    "keywords": entry.get("keywords"),
                    "relevance_score": se["relevance_score"],
                    "time_weight": se["time_weight"],
                    "importance": entry.get("importance", 3),
                    "final_score": se["final_score"],
                    "timestamp": entry.get("timestamp"),
                    "age_hours": se["age_hours"],
                    "loaded_layers": loaded_info.get(se["entry_id"], []),
                }
            )

        return {
            "prompt_text": prompt_text,
            "matched_entries": matched_output,
            "expanded_keywords": expanded_keywords,
            "chain": chain_result,
            "search_stats": stats,
        }

    # ========================
    # Association expansion
    # ========================

    def _expand_keywords(self, keywords, top_n=10):
        """
        Expand keywords via the PPMI matrix.

        For each input word, find the top_n most associated words by PPMI score
        (excluding the input words themselves).
        Association scores from multiple input words are summed, then top_n are returned.
        """
        if self.ppmi_matrix is None or self.vocab_dict is None:
            return []

        input_set = set(keywords)
        assoc_scores = {}

        for word in keywords:
            if word not in self.vocab_dict:
                continue
            idx = self.vocab_dict[word]
            row = self.ppmi_matrix[idx, :].toarray().flatten()

            # Find non-zero entries
            nonzero = np.where(row > 0)[0]

            for nz_idx in nonzero:
                w = self._idx_to_word.get(nz_idx)
                if w is None or w in input_set:
                    continue
                score = row[nz_idx]
                assoc_scores[w] = assoc_scores.get(w, 0) + score

        # Sort by score descending and take top_n
        sorted_assoc = sorted(assoc_scores.items(), key=lambda x: x[1], reverse=True)
        return [w for w, s in sorted_assoc[:top_n]]

    # ========================
    # Layered loading
    # ========================

    def _dedupe_clusters(self, scored_entries, overlap=0.6, max_per_cluster=2):
        """Collapse near-duplicate hits, keeping the best-ranked ones.

        Two hits belong to the same cluster when they share a topic, or when one
        entry's keyword set is largely contained in the other's (containment, not
        Jaccard, so a correction that merely adds keywords still clusters with its
        original). Entries with no keywords fall back to topic-only matching.
        """
        clusters = []  # {"kws": set, "topic": str, "count": int}
        kept = []
        for se in scored_entries:
            entry = se["entry"]
            kws = {str(k).lower() for k in (entry.get("keywords") or []) if k}
            topic = (entry.get("topic") or "").strip().lower()

            bucket = None
            for cluster in clusters:
                if topic and topic == cluster["topic"]:
                    bucket = cluster
                    break
                inter = len(kws & cluster["kws"])
                if inter:
                    denom = min(len(kws), len(cluster["kws"])) or 1
                    if inter / denom >= overlap:
                        bucket = cluster
                        break

            if bucket is None:
                clusters.append({"kws": kws, "topic": topic, "count": 1})
                kept.append(se)
            elif bucket["count"] < max_per_cluster:
                bucket["count"] += 1
                kept.append(se)
            # else: cluster is full — drop this hit, its slot goes to a distinct one

        return kept

    def _layered_load(
        self, scored_entries, token_budget, expanded_keywords=None, chain_result=None, include_detail=False
    ):
        """
        Layered loading of memory entries within the token budget.

        Load priority: topic -> keywords -> summary -> body (truncated)
        Missing fields are skipped automatically.
        Association word hints are appended at the end if budget allows.

        Args:
            include_detail: inject the top-ranked entry's full ``body`` as
                "Detail". Only for explicit queries — the body is unbounded and
                can consume the whole remaining budget, starving other hits.

        Returns:
            tuple(str, dict) -- (assembled prompt text, {entry_id: [loaded layer names]})
        """
        parts = []
        used_tokens = 0
        loaded_info = {}  # entry_id -> [layer_names]

        # Header marker
        header = "[Memory Context]\n"
        header_tokens = count_tokens(header)
        if header_tokens < token_budget:
            parts.append(header)
            used_tokens += header_tokens

        for i, se in enumerate(scored_entries):
            entry = se["entry"]
            eid = se["entry_id"]
            loaded_info[eid] = []
            remaining = token_budget - used_tokens

            if remaining <= 20:  # Too little space remaining, stop
                break

            entry_parts = []
            entry_prefix = f"\n--- Memory #{i + 1} "
            if entry.get("source"):
                entry_prefix += f"[source:{entry['source']}] "
            # Absolute time
            import time as _time

            ts = entry.get("timestamp")
            if ts:
                abs_time = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(ts))
                entry_prefix += f"[{abs_time}] "

            # Relative time
            age_h = se["age_hours"]
            if age_h < 1:
                entry_prefix += f"[{age_h * 60:.0f}min ago]"
            elif age_h < 24:
                entry_prefix += f"[{age_h:.1f}h ago]"
            else:
                entry_prefix += f"[{age_h / 24:.1f}d ago]"
            entry_prefix += " ---\n"

            prefix_tokens = count_tokens(entry_prefix)
            if prefix_tokens >= remaining:
                break

            entry_parts.append(entry_prefix)
            used_tokens += prefix_tokens
            remaining -= prefix_tokens

            # Layer 1: topic
            if entry.get("topic"):
                text = f"Topic: {entry['topic']}\n"
                t = count_tokens(text)
                if t <= remaining:
                    entry_parts.append(text)
                    used_tokens += t
                    remaining -= t
                    loaded_info[eid].append("topic")

            # Layer 2: keywords
            if entry.get("keywords"):
                text = f"Keywords: {', '.join(entry['keywords'])}\n"
                t = count_tokens(text)
                if t <= remaining:
                    entry_parts.append(text)
                    used_tokens += t
                    remaining -= t
                    loaded_info[eid].append("keywords")

            # Layer 3: summary
            if entry.get("summary"):
                text = f"Summary: {entry['summary']}\n"
                t = count_tokens(text)
                if t <= remaining:
                    entry_parts.append(text)
                    used_tokens += t
                    remaining -= t
                    loaded_info[eid].append("summary")
                elif remaining > 30:
                    # Not enough budget for full summary, truncate
                    truncated = self._truncate_to_tokens(f"Summary: {entry['summary']}", remaining - 5)
                    if truncated:
                        text = truncated + "...\n"
                        t = count_tokens(text)
                        entry_parts.append(text)
                        used_tokens += t
                        remaining -= t
                        loaded_info[eid].append("summary(truncated)")

            # Layer 4: body (explicit queries only, top-ranked entry, sufficient budget)
            if include_detail and i == 0 and entry.get("body") and remaining > 50:
                body_text = f"Detail: {entry['body']}\n"
                t = count_tokens(body_text)
                if t <= remaining:
                    entry_parts.append(body_text)
                    used_tokens += t
                    remaining -= t
                    loaded_info[eid].append("body")
                elif remaining > 80:
                    truncated = self._truncate_to_tokens(f"Detail: {entry['body']}", remaining - 5)
                    if truncated:
                        text = truncated + "...\n"
                        t = count_tokens(text)
                        entry_parts.append(text)
                        used_tokens += t
                        remaining -= t
                        loaded_info[eid].append("body(truncated)")

            parts.extend(entry_parts)

        # Append association word hints (if budget allows)
        if expanded_keywords and (token_budget - used_tokens) > 20:
            hint = f"\n[Associated concepts] {', '.join(expanded_keywords[:8])}\n"
            t = count_tokens(hint)
            if t <= token_budget - used_tokens:
                parts.append(hint)
                used_tokens += t

        # Append inference chain hints (deep mode, if budget allows)
        if chain_result and (token_budget - used_tokens) > 30:
            chain_parts = []

            # Hidden associated words
            hidden = chain_result.get("hidden_words", [])
            if hidden:
                hw_list = [hw["word"] for hw in hidden[:6]]
                chain_parts.append(f"[Hidden associations] {', '.join(hw_list)}")

            # Inference paths
            valid_chains = chain_result.get("chains", [])
            if valid_chains:
                chain_parts.append("[Inference paths]")
                for c in valid_chains[:3]:  # Show at most 3 paths
                    path = c.get("path")
                    if path:
                        chain_parts.append(
                            f"  {c['from']} -> {' -> '.join(path[1:-1])} -> {c['to']}"
                            f" (association strength:{c['total_weight']:.3f})"
                        )

            if chain_parts:
                chain_text = "\n" + "\n".join(chain_parts) + "\n"
                t = count_tokens(chain_text)
                if t <= token_budget - used_tokens:
                    parts.append(chain_text)
                    used_tokens += t

        prompt_text = "".join(parts)
        return prompt_text, loaded_info

    def _truncate_to_tokens(self, text, max_tokens):
        """Truncate text to no more than max_tokens."""
        encoder = _get_encoder()
        tokens = encoder.encode(text)
        if len(tokens) <= max_tokens:
            return text
        truncated_tokens = tokens[:max_tokens]
        return encoder.decode(truncated_tokens)

    # ========================
    # Utilities
    # ========================

    def _empty_result(self, stats, t_start, expanded_keywords=None, chain=None):
        stats["time_ms"] = round((time.time() - t_start) * 1000, 2)
        return {
            "prompt_text": "",
            "matched_entries": [],
            "expanded_keywords": expanded_keywords or [],
            "chain": chain,
            "search_stats": stats,
        }
