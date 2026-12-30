"""
opensquad/memory_manager.py - Long-term memory lifecycle manager

Core responsibilities:
    1. Automatically extract keywords from recent context (user + assistant messages)
    2. Query AgentMemory and manage query cache
    3. Sliding window: auto-evict memories after N turns
    4. Render active memories as prompt text (constrained by token budget)
    5. Asynchronously rebuild PPMI matrix in background after writes (non-blocking)

Data flow:
    [Each conversation turn]
      |- advance_turn()             # Advance turn counter + evict expired memories
      |- auto_recall(messages, query) # Extract keywords -> cache check -> query -> cache
      |- render_active_memories()   # Render all active memories -> inject {{MEMORY_CONTEXT}}
      +- [Agent calls memory_write]
            |- write_memory()       # Synchronous write to SQLite
            +- _background_rebuild()# Background thread rebuilds matrix
"""

import hashlib
import logging
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from opensquad.memory_recall_log import RecallLog
from opensquad.utils.path_utils import current_session_id

logger = logging.getLogger(__name__)


@dataclass
class _RecallWindow:
    """Short-lived context; the agent's persistent knowledge index stays shared."""

    turn_counter: int = 0
    active_memories: list[tuple] = field(default_factory=list)
    query_cache: dict[str, dict] = field(default_factory=dict)
    injection_log: dict[str, int] = field(default_factory=dict)
    injected_ids: dict[str, tuple[int, int]] = field(default_factory=dict)
    request_length: int = 0


class MemoryManager:
    """
    Long-term memory lifecycle manager.

    Args:
        agent_memory: AgentMemory instance (from agent_memory_tool)
        agent_name: str - current agent name (shared marker for multi-agent)
        config: dict - optional configuration overrides
            token_budget: int    - token limit per injection (default 3000)
            window_size: int     - number of turns a memory stays active (default 5)
            context_depth: int   - context depth for keyword extraction (default 4)
            cache_ttl: int       - cache expiry in turns (default 8)
    """

    def __init__(self, agent_memory, agent_name: str, config: dict | None = None):
        self._am = agent_memory
        self._agent_name = agent_name

        cfg = config or {}
        self._token_budget = cfg.get("token_budget", 3000)
        # Automatic recall needs its own, much tighter budget: it runs every turn
        # and its tail is filler, whereas token_budget bounds an explicit
        # memory_query where the caller asked for depth. At ~139 tokens per entry
        # (topic+keywords+summary) 600 fits ~4 entries.
        self._auto_recall_token_budget = cfg.get("auto_recall_token_budget", 600)
        self._window_size = cfg.get("window_size", 5)
        self._context_depth = cfg.get("context_depth", 4)
        self._cache_ttl = cfg.get("cache_ttl", 8)

        # Auto-recall keeps only hits reaching this share of the best hit's
        # relevance. Opted in here rather than inside the retriever so that
        # explicit memory_query calls — at any depth — keep the long tail.
        self._min_relevance_share = cfg.get("min_relevance_share", 0.1)
        # Below this many query keywords, recall tops up from the user's last
        # turn (see _extract_keywords_from_context).
        self._min_query_keywords = cfg.get("min_query_keywords", 3)
        # A recall must share a term this rare with the query (share of corpus).
        self._distinctive_df_share = cfg.get("distinctive_df_share", 0.1)

        # State
        self._windows: OrderedDict[str, _RecallWindow] = OrderedDict()
        self._windows_lock = threading.Lock()
        self._window_limit = max(1, int(cfg.get("session_window_limit", 128)))

        self._rebuild_lock = threading.Lock()
        self._rebuilding = False

        # Recall telemetry (one row per turn). Optional: a failure here must not
        # disable memory itself, so it is opened defensively and may stay None.
        self._recall_log: RecallLog | None = None
        data_dir = getattr(agent_memory, "_data_dir", "") or ""
        telemetry = os.environ.get("OPENSQUAD_RECALL_LOG", "summary").strip().lower()
        self._log_queries = telemetry == "full"
        if data_dir and telemetry not in ("0", "off", "false"):
            try:
                self._recall_log = RecallLog(os.path.join(data_dir, "recall.db"))
            except Exception:
                logger.warning("[MemoryManager] recall log unavailable", exc_info=True)

    # ================================================================
    # Public API
    # ================================================================

    def _window(self) -> _RecallWindow:
        sid = current_session_id()
        with self._windows_lock:
            if sid not in self._windows:
                self._windows[sid] = _RecallWindow()
                if len(self._windows) > self._window_limit:
                    self._windows.popitem(last=False)
            self._windows.move_to_end(sid)
            return self._windows[sid]

    def advance_turn(self):
        """
        Call at the start of each conversation turn.
        Advances the turn counter and cleans up expired cache.
        """
        state = self._window()
        state.turn_counter += 1
        self._evict_expired_cache()
        self._prune_active_memories()

    def _prune_active_memories(self):
        """BUG-6: bound ``_active_memories`` growth.

        ``window_size`` (default 5 turns) previously never took effect, so the
        active-memory list grew without bound on long-running sessions.  Prune
        entries older than ``window_size`` turns and cap the list at a hard
        maximum so a pathological recall burst cannot blow up memory.
        """
        state = self._window()
        if not state.active_memories:
            return
        cutoff = state.turn_counter - self._window_size
        state.active_memories = [item for item in state.active_memories if item[2] >= cutoff]
        # Hard cap (e.g. 4x the window) as a defensive ceiling.
        max_entries = max(8, self._window_size * 4)
        if len(state.active_memories) > max_entries:
            state.active_memories = state.active_memories[-max_entries:]

    def auto_recall(self, recent_messages: list, current_query: str, req_length: int = 0) -> str:
        """
        Automatic memory recall (Layer 1).

        1. Extract keywords from recent_messages + current_query
        2. Check cache -> return cached result on hit
        3. Query AgentMemory (fast mode)
        4. Add result to active memory window

        Args:
            recent_messages: list[dict] - recent conversation messages ({"role": ..., "content": ...})
            current_query: str - current user input
            req_length: int - current chat_api.req message count, used for dedup injection detection

        Returns:
            str - memory prompt text to inject this turn (already-in-context memories are filtered out)
        """
        state = self._window()
        if req_length and req_length < state.request_length:
            # A truncated or compressed context no longer contains the prior injections.
            state.injection_log.clear()
            state.injected_ids.clear()
            state.active_memories.clear()
        state.request_length = req_length
        if not current_query or not current_query.strip():
            text, stats = self._render_active(current_req_length=req_length)
            self._record_recall([], cache_hit=False, matched_ids=[], stats=stats, reason="no_query")
            return text

        # 1. Extract keywords
        keywords = self._extract_keywords_from_context(recent_messages, current_query)
        if not keywords:
            text, stats = self._render_active(current_req_length=req_length)
            self._record_recall([], cache_hit=False, matched_ids=[], stats=stats, reason="no_keywords")
            return text

        # 2. Compute cache key
        cache_key = self._make_cache_key(keywords)
        cache_hit = cache_key in state.query_cache
        matched_ids: list = []

        # 3. Check cache
        if cache_hit:
            cached = state.query_cache[cache_key]
            # Cache hit: ensure it is in the active window (may already be)
            entry = cached["result"]
            matched = entry.get("matched_entries", [])
            matched_ids = [e.get("id") for e in matched if e.get("id")]
            if not self._is_active(cache_key):
                prompt_text = entry.get("prompt_text", "")
                if prompt_text.strip() and matched:
                    state.active_memories.append(
                        (prompt_text, cache_key, state.turn_counter, len(matched), frozenset(matched_ids))
                    )
            logger.debug("[MemoryManager] Recall cache hit")
        else:
            # 4. Query AgentMemory
            try:
                result = self._am.query(
                    keywords=keywords,
                    user_input=current_query,
                    depth="fast",
                    token_budget=self._auto_recall_token_budget,
                    auto_parse_time=True,
                    min_relevance_share=self._min_relevance_share,
                    require_exact_match=True,
                    require_distinctive_term=True,
                    distinctive_share=self._distinctive_df_share,
                )

                prompt_text = result.get("prompt_text", "")
                matched = result.get("matched_entries", [])
                matched_ids = [e.get("id") for e in matched if e.get("id")]

                # Cache result
                state.query_cache[cache_key] = {
                    "result": result,
                    "turn": state.turn_counter,
                }

                # Add to active window
                if prompt_text.strip() and matched:
                    state.active_memories.append(
                        (prompt_text, cache_key, state.turn_counter, len(matched), frozenset(matched_ids))
                    )
                    logger.info(f"[MemoryManager] Recalled {len(matched)} memories")
                else:
                    logger.debug("[MemoryManager] No relevant memories")

            except Exception as e:
                logger.warning(f"[MemoryManager] Auto recall failed: {e}")

        text, stats = self._render_active(current_req_length=req_length)
        if stats["injected"]:
            reason = "injected"
        elif stats["skipped_dup"]:
            reason = "dedup_only"
        else:
            reason = "no_match"
        self._record_recall(
            keywords, cache_hit=cache_hit, matched_ids=matched_ids, stats=stats, reason=reason, query=current_query
        )
        return text

    def render_active_memories(self, current_req_length: int = 0) -> str:
        """Render the current memory blocks to be injected as prompt text."""
        return self._render_active(current_req_length=current_req_length)[0]

    def _render_active(self, current_req_length: int = 0) -> tuple[str, dict]:
        """
        Render active memories and report what happened (for recall telemetry).

        Uses _injection_log to detect whether a memory is already in chat_api.req:
        - current_req_length > req length at last injection -> injection message still in context -> skip (no re-injection)
        - Otherwise (never injected or already compressed away) -> inject normally, record new injection position

        If current_req_length is not provided (default 0) -> full output, backward compatible.

        Returns (text, stats) where stats = {injected, injected_chars, skipped_dup}.
        """
        state = self._window()
        stats = {"injected": False, "injected_chars": 0, "skipped_dup": 0}
        if not state.active_memories:
            return "", stats

        # Deduplicate (keep only the latest entry per cache_key)
        seen_keys = set()
        unique = []
        for item in reversed(state.active_memories):
            if item[1] not in seen_keys:
                seen_keys.add(item[1])
                unique.append(item)
        unique.reverse()

        # Filter memories already in context, collect parts to inject
        parts = []
        total_count = 0
        for item in unique:
            prompt_text, cache_key, _, matched_count, entry_ids = item
            last_inj = state.injection_log.get(cache_key, -1)  # -1 = never injected
            if last_inj >= 0 and current_req_length > last_inj:
                # Last injected message is still in req, skip (avoid re-injection)
                logger.debug(
                    f"[MemoryManager] Skip re-injection for {cache_key[:8]}... "
                    f"(req_len={current_req_length} > last_inj={last_inj})"
                )
                stats["skipped_dup"] += 1
                continue
            # Same memories may reappear under a new cache_key when the turn's
            # keywords drift; suppress those too.
            if entry_ids and not self._needs_injection(entry_ids, current_req_length):
                logger.debug(f"[MemoryManager] Skip already-injected entries for {cache_key[:8]}...")
                stats["skipped_dup"] += 1
                continue
            # Need to inject: record current req length
            state.injection_log[cache_key] = current_req_length
            self._remember_injected(entry_ids, current_req_length)
            parts.append(prompt_text)
            total_count += matched_count

        if not parts:
            return "", stats

        result = [f"[Long-term Memory Auto-Recall | Total: {total_count}]"]
        result.extend(parts)
        result.append("(For deeper memory search, use the memory_query tool with depth='deep')")

        text = "\n".join(result)
        stats["injected"] = True
        stats["injected_chars"] = len(text)
        return text, stats

    def _record_recall(
        self, keywords: list, *, cache_hit: bool, matched_ids: list, stats: dict, reason: str, query: str = ""
    ) -> None:
        """Persist one recall event. Silent when telemetry is off or unavailable."""
        state = self._window()
        if self._recall_log is None:
            return
        self._recall_log.record(
            turn=state.turn_counter,
            session_id=current_session_id(),
            query=query if self._log_queries else "",
            keywords=keywords if self._log_queries else [],
            cache_hit=cache_hit,
            matched_ids=matched_ids,
            injected=stats["injected"],
            injected_chars=stats["injected_chars"],
            skipped_dup=stats["skipped_dup"],
            reason=reason,
        )

    def write_memory(
        self,
        topic: str | None = None,
        summary: str | None = None,
        keywords: list | None = None,
        body: str | None = None,
        entry_type: str = "knowledge",
        category: str | None = None,
        importance: int = 3,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """
        Write a memory entry + rebuild matrix in background thread.

        Automatically appends source=agent_name.
        Write is synchronous (SQLite); matrix rebuild is asynchronous.
        """
        if not self._am:
            return {"status": "error", "message": "Long-term memory system not initialized"}

        try:
            auto_extract = keywords is None or len(keywords) == 0
            entry_id = self._am.write(
                topic=topic,
                keywords=keywords,
                summary=summary,
                body=body,
                source=self._agent_name,
                auto_extract_keywords=auto_extract,
                entry_type=entry_type,
                category=category,
                importance=importance,
                supersedes=supersedes,
            )

            # Asynchronously rebuild matrix in background
            self._trigger_background_rebuild()

            return {
                "status": "success",
                "entry_id": entry_id,
                "message": f"Written to long-term memory [{entry_type}] topic='{topic}', importance={importance}",
            }
        except Exception as e:
            return {"status": "error", "message": f"Write failed: {e}"}

    def log_memory(
        self,
        content: str,
        detail: str | None = None,
        category: str | None = None,
        tags: list | None = None,
        importance: int = 2,
    ) -> dict[str, Any]:
        """
        Record a log memory entry + rebuild matrix in background.
        """
        if not self._am:
            return {"status": "error", "message": "Long-term memory system not initialized"}

        try:
            entry_id = self._am.log(
                content=content,
                detail=detail,
                category=category,
                tags=tags,
                source=self._agent_name,
                importance=importance,
            )

            self._trigger_background_rebuild()

            return {
                "status": "success",
                "entry_id": entry_id,
                "message": f"Log recorded [{category or 'uncategorized'}] {content[:30]}...",
            }
        except Exception as e:
            return {"status": "error", "message": f"Log recording failed: {e}"}

    def query_deep(
        self,
        query_text: str | None = None,
        keywords: list | None = None,
        depth: str = "standard",
        token_budget: int | None = None,
    ) -> dict[str, Any]:
        """
        Active deep query (Layer 2) - called by agent tool.
        Not managed by sliding window; returns results directly.
        """
        if not self._am:
            return {"status": "error", "message": "Long-term memory system not initialized"}

        budget = token_budget or self._token_budget

        try:
            result = self._am.query(
                keywords=keywords,
                user_input=query_text,
                depth=depth,
                token_budget=budget,
                auto_parse_time=True,
            )

            output = {
                "status": "success",
                "prompt_text": result.get("prompt_text", ""),
                "matched_count": len(result.get("matched_entries", [])),
                "expanded_keywords": result.get("expanded_keywords", []),
            }

            chain = result.get("chain")
            if chain:
                output["reasoning_chain"] = chain

            stats = result.get("search_stats", {})
            if stats:
                output["stats"] = stats

            return output
        except Exception as e:
            return {"status": "error", "message": f"Query failed: {e}"}

    def find_chain(self, anchor_words: list) -> dict[str, Any]:
        """Chain reasoning - discover hidden associations."""
        if not self._am:
            return {"status": "error", "message": "Long-term memory system not initialized"}

        try:
            chain = self._am.find_chain(anchor_words)
            if chain:
                return {
                    "status": "success",
                    "chain": chain,
                    "message": f"Found association chain for {' <-> '.join(anchor_words)}",
                }
            return {
                "status": "success",
                "chain": None,
                "message": f"No association chain found between {' <-> '.join(anchor_words)}",
            }
        except Exception as e:
            return {"status": "error", "message": f"Chain reasoning failed: {e}"}

    def save(self):
        """Persist matrix data (SQLite entries are stored in real time)."""
        if self._am and self._am._data_dir:
            try:
                self._am.save(self._am._data_dir)
                logger.info("[MemoryManager] Memory data saved")
            except Exception as e:
                logger.warning(f"[MemoryManager] Save failed: {e}")

    # ================================================================
    # Internal methods
    # ================================================================

    def _extract_keywords_from_context(self, messages: list, query: str) -> list:
        """
        Extract the keywords that drive automatic recall.

        The user's current turn is the only statement of intent. Assistant and
        tool messages carry the agent's own scaffolding — tool results dumped
        tokens like "suggestions"/"tappable"/"Detail" (verbatim, from a state
        payload), and those matched unrelated memories better than the user's
        actual words did. So context is used only to rescue a keyword-poor
        follow-up ("再详细点"), and then only from the user's own last turn.

        Strategy:
            1. Keywords from the current query.
            2. If that yields fewer than _MIN_QUERY_KEYWORDS, top up from the most
               recent user-role message within the context_depth window.
            3. Deduplicate, take top-15.
        """
        from opensquad.tools.agent_memory_tool.memory.storage import extract_keywords_jieba

        keywords: list[str] = []

        def _add(text: str) -> None:
            for word in extract_keywords_jieba(text, min_len=2):
                if word not in keywords:
                    keywords.append(word)

        try:
            if query and query.strip():
                _add(query.strip())

            if len(keywords) < self._min_query_keywords and messages:
                recent = messages[-self._context_depth :]
                for msg in reversed(recent):
                    if msg.get("role") != "user":
                        continue
                    content = msg.get("content", "")
                    if isinstance(content, str) and content.strip():
                        _add(content[:500])
                    break
        except Exception as e:
            logger.warning(f"[MemoryManager] Keyword extraction failed: {e}")
            return []

        return keywords[:15]

    def _make_cache_key(self, keywords: list) -> str:
        """Generate a cache key from a keyword list (sorted then hashed)."""
        sorted_kw = sorted(set(keywords))
        raw = "|".join(sorted_kw)
        # MD5 is used here only as a short, collision-resistant *cache key* —
        # never for authentication or integrity. `usedforsecurity=False` states
        # that intent explicitly (and silences bandit B324).
        return hashlib.md5(raw.encode("utf-8"), usedforsecurity=False).hexdigest()

    def _is_active(self, cache_key: str) -> bool:
        """Check whether a cache_key is already in the active window."""
        state = self._window()
        return any(item[1] == cache_key for item in state.active_memories)

    def _evict_expired_cache(self):
        """Evict expired query cache entries and their corresponding injection log entries."""
        state = self._window()
        expired_keys = [k for k, v in state.query_cache.items() if state.turn_counter - v["turn"] > self._cache_ttl]
        for k in expired_keys:
            del state.query_cache[k]
            state.injection_log.pop(k, None)
        if expired_keys:
            logger.debug(f"[MemoryManager] Evicted {len(expired_keys)} cache entries")
        # Entry-level injection memory ages out with the same TTL.
        cutoff = state.turn_counter - self._cache_ttl
        state.injected_ids = {eid: v for eid, v in state.injected_ids.items() if v[0] >= cutoff}

    def _needs_injection(self, entry_ids, current_req_length: int) -> bool:
        """Whether any of `entry_ids` must be injected this turn.

        An entry is skipped while its previous injection is presumed still in
        context. It is re-injected only when we can prove the previous injection
        left — the request shrank to/below the length it had back then. A zero
        length means "unknown" (no chat_api), which is treated as still-present:
        the old code re-injected every turn in that case, which is the reported
        "same batch re-injected each turn".
        """
        state = self._window()
        for entry_id in entry_ids:
            last = state.injected_ids.get(entry_id)
            if last is None or 0 < current_req_length <= last[1]:
                return True
        return False

    def _remember_injected(self, entry_ids, current_req_length: int) -> None:
        state = self._window()
        for entry_id in entry_ids:
            state.injected_ids[entry_id] = (state.turn_counter, current_req_length)

    def _trigger_background_rebuild(self):
        """Rebuild the PPMI matrix in a background thread (non-blocking)."""
        if self._rebuilding:
            logger.debug("[MemoryManager] Rebuild already in progress, skipping")
            return

        def _do_rebuild():
            try:
                self._rebuilding = True
                with self._rebuild_lock:
                    self._am.rebuild_matrices()
                    # Persist matrix
                    if self._am._data_dir:
                        self._am.save(self._am._data_dir)
                logger.info("[MemoryManager] Background matrix rebuild completed")
            except Exception as e:
                logger.warning(f"[MemoryManager] Background rebuild failed: {e}")
            finally:
                self._rebuilding = False

        thread = threading.Thread(target=_do_rebuild, daemon=True)
        thread.start()
