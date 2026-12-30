/**
 * In-memory LRU cache for session timelines so tab switches paint instantly
 * when revisiting a recently viewed session.
 */
import type { TimelineEntry } from './aiChatTimeline';

const CACHE_MAX = 48;
// Relative retention budget, not an estimate of the browser's heap size.
// Charge each row/event plus an extra unit for every 1 Ki characters of text.
const MAX_WEIGHT = 12_000;
const textWeight = (value: unknown) => typeof value === 'string' ? Math.floor(value.length / 1024) : 0;

function timelineWeight(entries: TimelineEntry[]): number {
  let weight = entries.length;
  for (const entry of entries) {
    if (weight > MAX_WEIGHT) break;
    switch (entry.kind) {
      case 'archived_section':
      case 'task_fold':
        weight += timelineWeight(entry.data.entries);
        break;
      case 'message':
        weight += textWeight(entry.data.content);
        for (const image of entry.data.images ?? []) weight += textWeight(image);
        break;
      case 'prompt':
        weight += textWeight(entry.data.system_prompt) + textWeight(entry.data.dynamic_prefix);
        break;
      case 'workflow':
        weight += entry.data.events.length;
        for (const event of entry.data.events) {
          if (weight > MAX_WEIGHT) break;
          weight += textWeight(event.content) + textWeight(event.result)
            + textWeight(event.diffOld) + textWeight(event.diffNew);
        }
        break;
    }
  }
  return weight;
}

/** Default page size for first-paint / prefetch session history. */
export const SESSION_HISTORY_PAGE_SIZE = 80;

export type SessionTimelineCacheMeta = {
  entries: TimelineEntry[];
  /** True when the full timeline is loaded (no more pages / full history). */
  complete: boolean;
  /** Number of live (non-archived) messages represented in the cache. */
  messageCount: number;
  /** Server total_messages when known (from paged API). */
  totalMessages?: number;
  /**
   * Identity (message_id/client_id/id) of the OLDEST message that came from the
   * server's paged `messages` array. Scroll-up anchors its next page on this so
   * the window cannot overlap what is already painted (a tail-relative offset
   * drifts as soon as the live turn appends messages).
   */
  oldestMessageId?: string;
  at: number;
};

type CachedTimeline = { meta: SessionTimelineCacheMeta; weight: number };
const cache = new Map<string, CachedTimeline>();
let totalWeight = 0;

function remove(key: string) {
  const previous = cache.get(key);
  if (!previous) return;
  totalWeight -= previous.weight;
  cache.delete(key);
}

export function sessionTimelineKey(agentId: string, sessionId: string): string {
  return `${agentId}::${sessionId}`;
}

export function getCachedSessionTimeline(
  agentId: string,
  sessionId: string,
): TimelineEntry[] | null {
  return getCachedSessionTimelineMeta(agentId, sessionId)?.entries ?? null;
}

export function getCachedSessionTimelineMeta(
  agentId: string,
  sessionId: string,
): SessionTimelineCacheMeta | null {
  const key = sessionTimelineKey(agentId, sessionId);
  const hit = cache.get(key);
  if (!hit) return null;
  // Map insertion order also resolves multiple reads within one millisecond.
  cache.delete(key);
  cache.set(key, hit);
  hit.meta.at = Date.now();
  return hit.meta;
}

export type PutCachedSessionTimelineOpts = {
  complete?: boolean;
  messageCount?: number;
  totalMessages?: number;
  oldestMessageId?: string;
};

export function putCachedSessionTimeline(
  agentId: string,
  sessionId: string,
  entries: TimelineEntry[],
  opts?: PutCachedSessionTimelineOpts,
): void {
  const key = sessionTimelineKey(agentId, sessionId);
  const prev = cache.get(key)?.meta;
  remove(key);
  const weight = timelineWeight(entries);
  // The open pane owns its full timeline. Never truncate a cached page or keep
  // a stale anchor for a timeline that no longer fits.
  if (weight > MAX_WEIGHT) return;
  const messageCount =
    opts?.messageCount ??
    entries.reduce((count, e) => count + Number(e.kind === 'message'), 0);
  const complete =
    opts?.complete ??
    (opts?.totalMessages != null
      ? messageCount >= opts.totalMessages
      : prev?.complete ?? false);
  const meta: SessionTimelineCacheMeta = {
    entries,
    complete,
    messageCount,
    totalMessages: opts?.totalMessages ?? prev?.totalMessages,
    // Keep the previous anchor when a writer has no paged payload to offer
    // (e.g. a live-stream cache write) — dropping it would force the next
    // scroll-up back onto the drift-prone offset path.
    oldestMessageId: opts?.oldestMessageId ?? prev?.oldestMessageId,
    at: Date.now(),
  };
  cache.set(key, { meta, weight });
  totalWeight += weight;
  while (cache.size > CACHE_MAX || totalWeight > MAX_WEIGHT) {
    const oldest = cache.keys().next();
    if (oldest.done) break;
    remove(oldest.value);
  }
}

export function invalidateCachedSessionTimeline(
  agentId: string,
  sessionId?: string | null,
): void {
  if (sessionId) {
    remove(sessionTimelineKey(agentId, sessionId));
    return;
  }
  const prefix = `${agentId}::`;
  for (const key of cache.keys()) {
    if (key.startsWith(prefix)) remove(key);
  }
}
