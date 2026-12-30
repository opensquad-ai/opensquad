import React, { useState, useEffect, useCallback } from 'react';
import {
  ArrowLeft, RefreshCw, AlertCircle, Database,
  Trash2, Search, ChevronDown,
  BrainCircuit, BookOpen, Zap, FileText, Info,
  X, ChevronUp, Clock,
  BarChart3, Flame, History, Percent, List,
} from 'lucide-react';
import { pluginAPI } from '../../../services/api';
import { OpenSquadLoader } from '../../OpenSquadLoader';

// ─── Types ───

interface AgentItem {
  agent_id: string;
  agent_name: string;
  dir_name: string;
}

interface MemoryEntry {
  id: string;
  entry_type: string;
  topic: string | null;
  summary: string | null;
  body: string | null;
  source: string | null;
  category: string | null;
  importance: number;
  timestamp: number;
  date_str: string | null;
  created_at: string;
  keywords: string[];
  access_count: number;
  recall_count?: number;
  last_recalled_at?: string;
}

interface QueryResponse {
  agents: AgentItem[];
  memories: MemoryEntry[];
  total: number;
  meta: { error?: string; db_path?: string; query_time_ms: number; limit: number; offset: number };
}

interface RecallSummary {
  turns: number;
  injected_turns: number;
  hit_rate: number;
  cache_hits: number;
  avg_matched: number;
  injected_chars: number;
  unique_keywords: number;
}

interface RecallStats {
  summary: RecallSummary;
  timeline: { bucket: string; turns: number; injected: number }[];
  top_keywords: { keyword: string; count: number }[];
  top_entries: { id: string; topic: string; entry_type: string; count: number; last_ts: string }[];
  reasons: { reason: string; count: number }[];
  recent: {
    ts: string; session_id: string; turn: number; query: string; keywords: string[];
    cache_hit: boolean; matched_count: number; injected: boolean; injected_chars: number; reason: string;
  }[];
}

interface RecallResponse {
  agents: AgentItem[];
  recall: RecallStats;
  meta: { error?: string; db_path?: string; range: string; query_time_ms: number };
}

type Tab = 'memories' | 'recall';

const RECALL_RANGES = ['1h', '6h', '24h', '7d', '30d', 'all'] as const;

const REASON_LABELS: Record<string, string> = {
  injected: 'Injected',
  no_match: 'No match',
  dedup_only: 'Already in context',
  no_keywords: 'No keywords',
  no_query: 'Empty query',
};

function formatTs(ts: string): string {
  if (!ts) return '-';
  const d = new Date(ts);
  if (isNaN(d.getTime())) return ts;
  return d.toLocaleString();
}

// ─── Helpers ───

const TYPE_ICONS: Record<string, React.ReactNode> = {
  knowledge: <BookOpen size={14} />,
  experience: <Zap size={14} />,
  log: <FileText size={14} />,
};

const TYPE_COLORS: Record<string, string> = {
  knowledge: 'text-blue-400 bg-blue-500/10',
  experience: 'text-amber-400 bg-amber-500/10',
  log: 'text-gray-400 bg-gray-500/10',
};

function importanceLabel(n: number): { label: string; color: string } {
  if (n >= 5) return { label: 'Critical', color: 'text-red-400 bg-red-500/10' };
  if (n >= 4) return { label: 'High', color: 'text-orange-400 bg-orange-500/10' };
  if (n >= 3) return { label: 'Medium', color: 'text-yellow-400 bg-yellow-500/10' };
  if (n >= 2) return { label: 'Low', color: 'text-blue-400 bg-blue-500/10' };
  return { label: 'Trivial', color: 'text-gray-400 bg-gray-500/10' };
}

function typeLabel(t: string): string {
  const map: Record<string, string> = {
    knowledge: 'Knowledge',
    experience: 'Experience',
    log: 'Log',
  };
  return map[t] || t;
}

function stripHtml(s: string): string {
  return s?.replace(/<[^>]*>/g, '') || '';
}

// ─── Component ───

const LongMemoryPanel: React.FC<{ onBack: () => void }> = ({ onBack }) => {
  const [agents, setAgents] = useState<AgentItem[]>([]);
  const [selectedAgent, setSelectedAgent] = useState<string>('');
  const [memories, setMemories] = useState<MemoryEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [sort, setSort] = useState('date_desc');
  const [typeFilter, setTypeFilter] = useState('');
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [initialLoading, setInitialLoading] = useState(true);
  const [tab, setTab] = useState<Tab>('memories');
  const [recall, setRecall] = useState<RecallStats | null>(null);
  const [recallRange, setRecallRange] = useState('all');
  const [recallLoading, setRecallLoading] = useState(false);
  const [recallError, setRecallError] = useState<string | null>(null);

  // ── Fetch memories ──
  const loadMemories = useCallback(async (agentId: string, searchTerm?: string, sortBy?: string, typeF?: string) => {
    setLoading(true);
    setError(null);
    try {
      const params: Record<string, string> = { agent_id: agentId };
      if (searchTerm) params.search = searchTerm;
      if (sortBy) params.sort = sortBy;
      if (typeF) params.type = typeF;
      const result: QueryResponse = await pluginAPI.getPluginData('long_memory', params);
      setAgents(result.agents || []);
      setMemories(result.memories || []);
      setTotal(result.total || 0);
    } catch (e: any) {
      setError(e.message || 'Failed to load data');
    } finally {
      setLoading(false);
      setInitialLoading(false);
    }
  }, []);

  // Initial load (agent list only)
  useEffect(() => {
    let cancelled = false;
    (async () => {
      setInitialLoading(true);
      try {
        const result: QueryResponse = await pluginAPI.getPluginData('long_memory', {});
        if (!cancelled) {
          setAgents(result.agents || []);
          setMemories([]);
          setTotal(0);
        }
      } catch (e: any) {
        if (!cancelled) setError(e.message || 'Failed to load data');
      } finally {
        if (!cancelled) setInitialLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, []);

  // Fetch memories when agent, search, sort, or type filter changes
  useEffect(() => {
    if (selectedAgent) {
      loadMemories(selectedAgent, search || undefined, sort, typeFilter || undefined);
    }
  }, [selectedAgent, search, sort, typeFilter, loadMemories]);

  // ── Fetch recall stats ──
  const loadRecall = useCallback(async (agentId: string, range: string) => {
    setRecallLoading(true);
    setRecallError(null);
    try {
      const result: RecallResponse = await pluginAPI.getPluginData('long_memory', {
        agent_id: agentId,
        dataset: 'recall',
        range,
      });
      setAgents(result.agents || []);
      setRecall(result.recall || null);
      if (result.meta?.error) setRecallError(result.meta.error);
    } catch (e: any) {
      setRecallError(e.message || 'Failed to load recall stats');
    } finally {
      setRecallLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab === 'recall' && selectedAgent) loadRecall(selectedAgent, recallRange);
  }, [tab, selectedAgent, recallRange, loadRecall]);

  // Refresh handler
  const handleRefresh = useCallback(() => {
    setSelectedIds(new Set());
    if (tab === 'recall') {
      if (selectedAgent) loadRecall(selectedAgent, recallRange);
      return;
    }
    if (selectedAgent) {
      loadMemories(selectedAgent, search || undefined, sort, typeFilter || undefined);
    } else {
      (async () => {
        try {
          const result: QueryResponse = await pluginAPI.getPluginData('long_memory', {});
          setAgents(result.agents || []);
        } catch (_) {}
      })();
    }
  }, [selectedAgent, search, sort, typeFilter, loadMemories, tab, recallRange, loadRecall]);

  // ── Delete handler ──
  const handleDelete = useCallback(async (id: string) => {
    if (!selectedAgent) return;
    setDeleting(true);
    try {
      await pluginAPI.pluginAction('long_memory', 'delete', { agent_id: selectedAgent, id });
      setConfirmDelete(null);
      setSelectedIds(prev => { const s = new Set(prev); s.delete(id); return s; });
      loadMemories(selectedAgent, search || undefined, sort, typeFilter || undefined);
    } catch (e: any) {
      setError(e.message || 'Delete failed');
    } finally {
      setDeleting(false);
    }
  }, [selectedAgent, search, sort, typeFilter, loadMemories]);

  // ── Bulk delete ──
  const handleBulkDelete = useCallback(async () => {
    if (!selectedAgent || selectedIds.size === 0) return;
    setDeleting(true);
    try {
      await pluginAPI.pluginAction('long_memory', 'delete_multi', {
        agent_id: selectedAgent,
        ids: Array.from(selectedIds),
      });
      setSelectedIds(new Set());
      setConfirmDelete(null);
      loadMemories(selectedAgent, search || undefined, sort, typeFilter || undefined);
    } catch (e: any) {
      setError(e.message || 'Bulk delete failed');
    } finally {
      setDeleting(false);
    }
  }, [selectedAgent, selectedIds, search, sort, typeFilter, loadMemories]);

  // ── Toggle select all on current page ──
  const toggleSelectAll = useCallback(() => {
    if (selectedIds.size === memories.length && memories.every(m => selectedIds.has(m.id))) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(memories.map(m => m.id)));
    }
  }, [memories, selectedIds]);

  // ── Toggle single selection ──
  const toggleSelect = useCallback((id: string) => {
    setSelectedIds(prev => {
      const s = new Set(prev);
      if (s.has(id)) s.delete(id);
      else s.add(id);
      return s;
    });
  }, []);

  // Empty state (no agent selected or initial)
  const showEmpty = !loading && !error && memories.length === 0 && selectedAgent;

  // ── Recall Stats view ──
  const renderRecall = () => {
    if (!selectedAgent) {
      return (
        <div className="flex flex-col items-center justify-center h-64 gap-3">
          <Database className="text-textMuted/30" size={48} />
          <p className="text-textMuted text-sm">Select an agent to view recall statistics</p>
        </div>
      );
    }
    if (recallLoading && !recall) {
      return (
        <div className="flex flex-col items-center justify-center h-64 gap-3">
          <OpenSquadLoader size={40} />
          <p className="text-textMuted text-sm">Loading...</p>
        </div>
      );
    }
    if (!recall || recall.summary.turns === 0) {
      return (
        <div className="flex flex-col items-center justify-center h-64 gap-3">
          <BarChart3 className="text-textMuted/30" size={48} />
          <p className="text-textMuted text-sm">{recallError || 'No recall events in this range'}</p>
          <p className="text-textMuted/60 text-xs">
            Statistics appear once the agent answers with the long_memory tool enabled.
          </p>
        </div>
      );
    }

    const s = recall.summary;
    const maxTimeline = Math.max(1, ...recall.timeline.map(t => t.turns));
    const maxKeyword = Math.max(1, ...recall.top_keywords.map(k => k.count));
    const maxEntry = Math.max(1, ...recall.top_entries.map(e => e.count));
    const reasonTotal = Math.max(1, ...recall.reasons.map(r => r.count));

    const cards = [
      { icon: <History size={16} />, label: 'Turns', value: s.turns.toLocaleString(), sub: `${s.injected_turns} injected` },
      { icon: <Percent size={16} />, label: 'Recall rate', value: `${Math.round(s.hit_rate * 100)}%`, sub: 'turns with injection' },
      { icon: <Flame size={16} />, label: 'Avg matched', value: s.avg_matched, sub: `${s.cache_hits} cache hits` },
      { icon: <BookOpen size={16} />, label: 'Injected chars', value: s.injected_chars.toLocaleString(), sub: `${s.unique_keywords} keywords` },
    ];

    return (
      <div className="p-4 space-y-4 max-w-5xl">
        {/* Summary */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          {cards.map(c => (
            <div key={c.label} className="bg-panel border border-border rounded-xl p-3">
              <div className="flex items-center gap-1.5 text-textMuted text-xs mb-1">
                {c.icon} {c.label}
              </div>
              <div className="text-xl font-bold text-textMain">{c.value}</div>
              <div className="text-[11px] text-textMuted/70 truncate">{c.sub}</div>
            </div>
          ))}
        </div>

        {/* Timeline */}
        {recall.timeline.length > 1 && (
          <div className="bg-panel border border-border rounded-xl p-3">
            <div className="text-xs font-medium text-textMuted mb-2">Recalls per {recall.timeline[0].bucket.length > 10 ? 'hour' : 'day'}</div>
            <div className="flex items-end gap-1 h-24">
              {recall.timeline.map(t => (
                <div key={t.bucket} className="flex-1 flex flex-col items-center justify-end h-full group" title={`${t.bucket}: ${t.turns} turns, ${t.injected} injected`}>
                  <div className="w-full bg-primary/20 rounded-t" style={{ height: `${(t.turns / maxTimeline) * 100}%` }}>
                    <div className="w-full bg-primary rounded-t" style={{ height: `${(t.injected / Math.max(1, t.turns)) * 100}%` }} />
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Outcome breakdown */}
        <div className="bg-panel border border-border rounded-xl p-3">
          <div className="text-xs font-medium text-textMuted mb-2">Injection outcome</div>
          <div className="space-y-2">
            {recall.reasons.map(r => (
              <div key={r.reason} className="flex items-center gap-3 text-sm">
                <span className="w-40 shrink-0 text-textMain">{REASON_LABELS[r.reason] || r.reason}</span>
                <div className="flex-1 h-2 bg-bgLight rounded-full overflow-hidden">
                  <div className="h-full bg-violet-500/70 rounded-full" style={{ width: `${(r.count / reasonTotal) * 100}%` }} />
                </div>
                <span className="w-10 text-right text-textMuted text-xs">{r.count}</span>
              </div>
            ))}
          </div>
        </div>

        {/* Top recalled memories */}
        {recall.top_entries.length > 0 && (
          <div className="bg-panel border border-border rounded-xl p-3">
            <div className="text-xs font-medium text-textMuted mb-2">Top recalled memories</div>
            <div className="space-y-2">
              {recall.top_entries.map(e => (
                <div key={e.id} className="flex items-center gap-3 text-sm">
                  <span className={`inline-flex items-center justify-center w-6 h-6 rounded-lg shrink-0 ${TYPE_COLORS[e.entry_type] || 'text-gray-400'}`}>
                    {TYPE_ICONS[e.entry_type] || <Info size={12} />}
                  </span>
                  <span className="w-64 shrink-0 truncate text-textMain" title={e.topic}>{e.topic}</span>
                  <div className="flex-1 h-2 bg-bgLight rounded-full overflow-hidden">
                    <div className="h-full bg-amber-500/70 rounded-full" style={{ width: `${(e.count / maxEntry) * 100}%` }} />
                  </div>
                  <span className="w-10 text-right text-textMuted text-xs">{e.count}</span>
                  <span className="w-36 text-right text-textMuted/70 text-[11px] whitespace-nowrap">{formatTs(e.last_ts)}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Top keywords */}
        {recall.top_keywords.length > 0 && (
          <div className="bg-panel border border-border rounded-xl p-3">
            <div className="text-xs font-medium text-textMuted mb-2">Top recall keywords</div>
            <div className="flex flex-wrap gap-1.5">
              {recall.top_keywords.map(k => (
                <span key={k.keyword} className="text-xs px-2 py-0.5 bg-primary/10 text-primary rounded-full" title={`${k.count} times`}>
                  {k.keyword}
                  <span className="ml-1 text-primary/60">{k.count}</span>
                  <span className="sr-only">{` (weight ${(k.count / maxKeyword).toFixed(2)})`}</span>
                </span>
              ))}
            </div>
          </div>
        )}

        {/* Recent recalls */}
        <div className="bg-panel border border-border rounded-xl p-3">
          <div className="text-xs font-medium text-textMuted mb-2">Recent recalls</div>
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-textMuted uppercase tracking-wider border-b border-border">
                  <th className="text-left py-1.5 pr-3 font-medium">Time</th>
                  <th className="text-left py-1.5 pr-3 font-medium">Keywords</th>
                  <th className="text-right py-1.5 pr-3 font-medium">Matched</th>
                  <th className="text-left py-1.5 pr-3 font-medium">Outcome</th>
                  <th className="text-right py-1.5 font-medium">Chars</th>
                </tr>
              </thead>
              <tbody>
                {recall.recent.map((e, i) => (
                  <tr key={`${e.ts}-${i}`} className="border-b border-border/40">
                    <td className="py-1.5 pr-3 text-textMuted whitespace-nowrap">{formatTs(e.ts)}</td>
                    <td className="py-1.5 pr-3 text-textMain max-w-[280px]">
                      <span className="truncate block" title={e.query || e.keywords.join(', ')}>
                        {e.keywords.length > 0 ? e.keywords.join(', ') : (e.query || '-')}
                      </span>
                    </td>
                    <td className="py-1.5 pr-3 text-right text-textMuted">
                      {e.matched_count}
                      {e.cache_hit && <span className="ml-1 text-[10px] text-sky-400">cache</span>}
                    </td>
                    <td className="py-1.5 pr-3">
                      <span className={`px-1.5 py-0.5 rounded-full text-[10px] ${
                        e.injected ? 'bg-emerald-500/10 text-emerald-400' : 'bg-bgLight text-textMuted'
                      }`}>
                        {REASON_LABELS[e.reason] || e.reason || '-'}
                      </span>
                    </td>
                    <td className="py-1.5 text-right text-textMuted">{e.injected_chars || '-'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    );
  };

  return (
    <div className="flex-1 h-full bg-bgLight flex flex-col overflow-hidden">
      {/* ── Header ── */}
      <div className="px-4 py-3 border-b border-border bg-panel flex items-center gap-3 shrink-0">
        <button
          onClick={onBack}
          className="p-2 rounded-lg text-textMuted hover:bg-primary/10 hover:text-primary transition-colors"
        >
          <ArrowLeft size={20} />
        </button>
        <div className="flex items-center gap-3 flex-1">
          <div className="w-9 h-9 bg-violet-500/15 rounded-xl flex items-center justify-center">
            <BrainCircuit className="text-violet-400" size={20} />
          </div>
          <div>
            <h1 className="text-base font-bold text-textMain">Memory Management</h1>
            <p className="text-xs text-textMuted">
              {tab === 'recall'
                ? (recall ? `${recall.summary.turns} turns analyzed` : 'Auto-recall statistics')
                : (total > 0 ? `${total} memories` : 'Long-term memory manager')}
            </p>
          </div>
        </div>

        {/* Agent selector */}
        <div className="flex items-center gap-2">
          <span className="text-xs text-textMuted">Agent:</span>
          <select
            value={selectedAgent}
            onChange={e => { setSelectedAgent(e.target.value); setSelectedIds(new Set()); }}
            className="px-2 py-1.5 text-sm bg-bgLight border border-border rounded-lg text-textMain focus:outline-none focus:border-primary max-w-[160px]"
          >
            <option value="">-- Select --</option>
            {agents.map(a => (
              <option key={a.agent_id} value={a.agent_id}>{a.agent_name}</option>
            ))}
          </select>
        </div>

        <button
          onClick={handleRefresh}
          className="p-2 rounded-lg text-textMuted hover:bg-primary/10 hover:text-primary transition-colors"
          title="Refresh"
        >
          {loading || recallLoading ? <OpenSquadLoader size={18} /> : <RefreshCw size={18} />}
        </button>
      </div>

      {/* ── Tabs ── */}
      <div className="px-4 py-2 border-b border-border bg-panel/50 flex items-center gap-2 shrink-0">
        <button
          onClick={() => setTab('memories')}
          className={`px-3 py-1.5 text-sm rounded-lg flex items-center gap-1.5 transition-colors ${
            tab === 'memories' ? 'bg-primary/15 text-primary font-medium' : 'text-textMuted hover:bg-bgLight'
          }`}
        >
          <List size={14} /> Memories
        </button>
        <button
          onClick={() => setTab('recall')}
          className={`px-3 py-1.5 text-sm rounded-lg flex items-center gap-1.5 transition-colors ${
            tab === 'recall' ? 'bg-primary/15 text-primary font-medium' : 'text-textMuted hover:bg-bgLight'
          }`}
        >
          <BarChart3 size={14} /> Recall Stats
        </button>
        <div className="flex-1" />
        {tab === 'recall' && (
          <select
            value={recallRange}
            onChange={e => setRecallRange(e.target.value)}
            className="px-2 py-1.5 text-sm bg-bgLight border border-border rounded-lg text-textMain focus:outline-none focus:border-primary"
          >
            {RECALL_RANGES.map(r => (
              <option key={r} value={r}>{r === 'all' ? 'All time' : `Last ${r}`}</option>
            ))}
          </select>
        )}
      </div>

      {/* ── Toolbar ── */}
      {tab === 'memories' && selectedAgent && (
        <div className="px-4 py-2 border-b border-border bg-panel/50 flex items-center gap-3 shrink-0 flex-wrap">
          {/* Search */}
          <div className="relative flex-1 min-w-[160px] max-w-xs">
            <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-textMuted" />
            <input
              type="text"
              value={search}
              onChange={e => setSearch(e.target.value)}
              placeholder="Search memories..."
              className="w-full pl-8 pr-3 py-1.5 text-sm bg-bgLight border border-border rounded-lg text-textMain placeholder:text-textMuted/50 focus:outline-none focus:border-primary"
            />
            {search && (
              <button
                onClick={() => setSearch('')}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-textMuted hover:text-textMain"
              >
                <X size={14} />
              </button>
            )}
          </div>

          {/* Type filter */}
          <select
            value={typeFilter}
            onChange={e => setTypeFilter(e.target.value)}
            className="px-2 py-1.5 text-sm bg-bgLight border border-border rounded-lg text-textMain focus:outline-none focus:border-primary"
          >
            <option value="">All Types</option>
            <option value="knowledge">Knowledge</option>
            <option value="experience">Experience</option>
            <option value="log">Log</option>
          </select>

          {/* Sort */}
          <select
            value={sort}
            onChange={e => setSort(e.target.value)}
            className="px-2 py-1.5 text-sm bg-bgLight border border-border rounded-lg text-textMain focus:outline-none focus:border-primary"
          >
            <option value="date_desc">Newest First</option>
            <option value="date_asc">Oldest First</option>
            <option value="importance">Importance</option>
          </select>

          {/* Bulk delete */}
          {selectedIds.size > 0 && (
            <button
              onClick={() => setConfirmDelete('__bulk__')}
              className="px-3 py-1.5 text-sm bg-red-500/10 text-red-400 rounded-lg hover:bg-red-500/20 transition-colors flex items-center gap-1.5"
            >
              <Trash2 size={14} />
              Delete {selectedIds.size}
            </button>
          )}
        </div>
      )}

      {/* ── Content ── */}
      <div className="flex-1 overflow-y-auto">
        {tab === 'recall' ? renderRecall() : initialLoading ? (
          <div className="flex flex-col items-center justify-center h-64 gap-3">
            <OpenSquadLoader size={40} />
            <p className="text-textMuted text-sm">Loading...</p>
          </div>
        ) : error && memories.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-64 gap-3">
            <AlertCircle className="text-red-400" size={32} />
            <p className="text-red-400 text-sm">{error}</p>
            <button onClick={handleRefresh} className="text-xs text-primary hover:underline">Retry</button>
          </div>
        ) : !selectedAgent ? (
          <div className="flex flex-col items-center justify-center h-64 gap-3">
            <Database className="text-textMuted/30" size={48} />
            <p className="text-textMuted text-sm">Select an agent to view memories</p>
          </div>
        ) : showEmpty ? (
          <div className="flex flex-col items-center justify-center h-64 gap-3">
            <BrainCircuit className="text-textMuted/30" size={48} />
            <p className="text-textMuted text-sm">No memories found</p>
            {search && <p className="text-textMuted/60 text-xs">Try a different search term</p>}
          </div>
        ) : memories.length > 0 ? (
          <table className="w-full text-sm">
            <thead className="sticky top-0 bg-bgLight z-10">
              <tr className="border-b border-border text-textMuted text-xs uppercase tracking-wider">
                <th className="w-10 px-3 py-2 text-left">
                  <input
                    type="checkbox"
                    checked={memories.length > 0 && memories.every(m => selectedIds.has(m.id))}
                    onChange={toggleSelectAll}
                    className="rounded border-border accent-primary"
                  />
                </th>
                <th className="w-8 px-1 py-2" />
                <th className="px-2 py-2 text-left">Topic</th>
                <th className="px-2 py-2 text-left hidden sm:table-cell">Summary</th>
                <th className="w-20 px-2 py-2 text-left hidden md:table-cell">Category</th>
                <th className="w-16 px-2 py-2 text-center hidden lg:table-cell">Imp</th>
                <th className="w-16 px-2 py-2 text-center hidden lg:table-cell" title="Times surfaced by auto-recall">Recalls</th>
                <th className="w-28 px-2 py-2 text-left hidden md:table-cell">Date</th>
                <th className="w-12 px-2 py-2" />
              </tr>
            </thead>
            <tbody>
              {memories.map(m => {
                const isExpanded = expandedId === m.id;
                const isSelected = selectedIds.has(m.id);
                return (
                  <React.Fragment key={m.id}>
                    <tr
                      className={`border-b border-border/50 hover:bg-panel/50 transition-colors cursor-pointer ${
                        isSelected ? 'bg-primary/5' : ''
                      }`}
                      onClick={() => setExpandedId(isExpanded ? null : m.id)}
                    >
                      <td className="px-3 py-2.5" onClick={e => e.stopPropagation()}>
                        <input
                          type="checkbox"
                          checked={isSelected}
                          onChange={() => toggleSelect(m.id)}
                          className="rounded border-border accent-primary"
                        />
                      </td>
                      <td className="px-1 py-2.5">
                        <span className={`inline-flex items-center justify-center w-7 h-7 rounded-lg ${TYPE_COLORS[m.entry_type] || 'text-gray-400'}`}>
                          {TYPE_ICONS[m.entry_type] || <Info size={14} />}
                        </span>
                      </td>
                      <td className="px-2 py-2.5 max-w-[200px]">
                        <div className="flex items-center gap-1.5">
                          <span className="text-textMain font-medium truncate">{m.topic || '(untitled)'}</span>
                          <span className={`text-[10px] px-1.5 py-0.5 rounded-full ${TYPE_COLORS[m.entry_type] || ''} shrink-0`}>
                            {typeLabel(m.entry_type)}
                          </span>
                        </div>
                      </td>
                      <td className="px-2 py-2.5 max-w-[300px] hidden sm:table-cell">
                        <span className="text-textMuted truncate block">
                          {stripHtml(m.summary || m.body || '').substring(0, 80)}
                          {(m.summary || '').length > 80 || (!m.summary && (m.body || '').length > 80) ? '...' : ''}
                        </span>
                      </td>
                      <td className="px-2 py-2.5 hidden md:table-cell">
                        {m.category ? (
                          <span className="text-xs text-textMuted bg-bgLight px-2 py-0.5 rounded-full">
                            {m.category}
                          </span>
                        ) : (
                          <span className="text-textMuted/40 text-xs">-</span>
                        )}
                      </td>
                      <td className="px-2 py-2.5 text-center hidden lg:table-cell">
                        <span className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium ${importanceLabel(m.importance).color}`}>
                          {importanceLabel(m.importance).label}
                        </span>
                      </td>
                      <td className="px-2 py-2.5 text-center hidden lg:table-cell">
                        {(m.recall_count || 0) > 0 ? (
                          <span className="inline-flex items-center gap-1 text-[11px] text-amber-400">
                            <Flame size={11} /> {m.recall_count}
                          </span>
                        ) : (
                          <span className="text-textMuted/40 text-xs">-</span>
                        )}
                      </td>
                      <td className="px-2 py-2.5 hidden md:table-cell">
                        <span className="text-textMuted text-xs whitespace-nowrap">{m.created_at}</span>
                      </td>
                      <td className="px-2 py-2.5 text-right" onClick={e => e.stopPropagation()}>
                        <div className="flex items-center gap-0.5">
                          <button
                            onClick={e => { e.stopPropagation(); setConfirmDelete(m.id); }}
                            className="p-1.5 rounded-lg text-textMuted hover:bg-red-500/10 hover:text-red-400 transition-colors"
                            title="Delete"
                          >
                            <Trash2 size={14} />
                          </button>
                          {isExpanded ? <ChevronUp size={14} className="text-textMuted" /> : <ChevronDown size={14} className="text-textMuted" />}
                        </div>
                      </td>
                    </tr>
                    {/* Expanded detail row */}
                    {isExpanded && (
                      <tr key={`${m.id}-detail`}>
                        <td colSpan={9} className="bg-panel/30 px-4 py-4 border-b border-border/50">
                          <div className="max-w-3xl space-y-3">
                            {/* Keywords */}
                            {m.keywords && m.keywords.length > 0 && (
                              <div className="flex items-start gap-2">
                                <span className="text-xs text-textMuted shrink-0 mt-0.5">Keywords:</span>
                                <div className="flex flex-wrap gap-1">
                                  {m.keywords.map(kw => (
                                    <span key={kw} className="text-xs px-2 py-0.5 bg-primary/10 text-primary rounded-full">
                                      {kw}
                                    </span>
                                  ))}
                                </div>
                              </div>
                            )}
                            {/* Full body */}
                            {m.body && (
                              <div>
                                <span className="text-xs text-textMuted block mb-1">Content:</span>
                                <div className="text-sm text-textMain bg-bgLight rounded-lg p-3 max-h-48 overflow-y-auto whitespace-pre-wrap font-mono text-xs leading-relaxed">
                                  {m.body}
                                </div>
                              </div>
                            )}
                            {!m.body && m.summary && (
                              <div>
                                <span className="text-xs text-textMuted block mb-1">Summary:</span>
                                <p className="text-sm text-textMain">{m.summary}</p>
                              </div>
                            )}
                            {/* Stats */}
                            <div className="flex items-center gap-4 text-xs text-textMuted">
                              <span className="flex items-center gap-1">
                                <Clock size={12} /> {m.created_at}
                              </span>
                              <span>ID: {m.id}</span>
                              {m.access_count > 0 && <span>Accessed: {m.access_count}x</span>}
                              {(m.recall_count || 0) > 0 && (
                                <span className="flex items-center gap-1 text-amber-400">
                                  <Flame size={12} /> Recalled {m.recall_count}x
                                </span>
                              )}
                              {m.last_recalled_at && <span>Last recall: {formatTs(m.last_recalled_at)}</span>}
                              {m.source && <span>Source: {m.source}</span>}
                            </div>
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        ) : null}
      </div>

      {/* ── Delete confirmation modal ── */}
      {confirmDelete && (
        <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
          <div className="bg-panel rounded-xl border border-border p-6 max-w-sm w-full shadow-xl">
            <div className="flex items-center gap-3 mb-4">
              <div className="w-10 h-10 rounded-full bg-red-500/15 flex items-center justify-center">
                <Trash2 className="text-red-400" size={20} />
              </div>
              <div>
                <h3 className="text-base font-bold text-textMain">Delete Memory</h3>
                <p className="text-xs text-textMuted">
                  {confirmDelete === '__bulk__'
                    ? `Delete ${selectedIds.size} selected memories?`
                    : 'This will permanently delete this memory entry.'}
                </p>
              </div>
            </div>
            <p className="text-sm text-textMuted mb-5">
              {confirmDelete === '__bulk__'
                ? 'These memories will be removed from the database and will no longer surface during conversations.'
                : `Memory "${memories.find(m => m.id === confirmDelete)?.topic || confirmDelete}" will be permanently removed.`}
            </p>
            <div className="flex justify-end gap-2">
              <button
                onClick={() => setConfirmDelete(null)}
                disabled={deleting}
                className="px-4 py-2 text-sm text-textMain bg-bgLight rounded-lg hover:bg-border transition-colors"
              >
                Cancel
              </button>
              <button
                onClick={() => confirmDelete === '__bulk__' ? handleBulkDelete() : handleDelete(confirmDelete)}
                disabled={deleting}
                className="px-4 py-2 text-sm bg-red-500 text-white rounded-lg hover:bg-red-600 transition-colors flex items-center gap-1.5"
              >
                {deleting ? <OpenSquadLoader size={14} /> : <Trash2 size={14} />}
                Delete
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

// ─── React adapter for PluginViewContainer ───

import { createRoot } from 'react-dom/client';

let root: ReturnType<typeof createRoot> | null = null;

export function mount(el: HTMLElement, props: { onBack: () => void }) {
  root = createRoot(el);
  root.render(<LongMemoryPanel onBack={props.onBack} />);
}

export function unmount(_el: HTMLElement) {
  if (root) {
    root.unmount();
    root = null;
  }
}
