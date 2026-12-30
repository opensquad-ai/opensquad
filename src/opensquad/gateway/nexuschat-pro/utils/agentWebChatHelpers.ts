import type { AIWSMessage } from '../services/aiWebSocket';
import type { ChatMessage, FileAttachment } from '../components/ai-chat/MessageBubble';
import {
  flattenArchivedSections,
  genTimelineUID,
  messageIdentityKey,
  rebaseTimelineUids,
  reconcileLiveWithSnapshot,
  timelineHasWorkflowEvent,
  type TimelineEntry,
  type WorkflowEvent,
} from './aiChatTimeline';

export interface UploadedFile {
  path: string;
  filename: string;
  original_name: string;
  url: string;
  size: number;
  content_type: string;
  is_image: boolean;
  is_audio?: boolean;
  is_video?: boolean;
  type?: string;
  duration?: number;
}

/** Expand any legacy archived_section folds into a flat timeline. */
export { flattenArchivedSections } from './aiChatTimeline';

const MEDIA_DEBUG = false;

export function logMediaDebug(stage: string, payload: unknown) {
  if (!MEDIA_DEBUG) return;
  try {
    console.log(`[AIChatPage][media-debug] ${stage}`, payload);
    console.log(`[AIChatPage][media-debug-json] ${stage} ${JSON.stringify(payload)}`);
  } catch {
    /* ignore */
  }
}

/** Remove storage/replay-only media markers from visible bubble text. */
export function cleanDisplayContent(input: string): string {
  if (typeof input !== 'string' || !input) return input || '';
  let s = input;
  s = s.replace(/\n?\s*<image>[\s\S]*?<\/image>/gi, '');
  s = s.replace(/\n?\s*\[File:\s*.*?\]\(.*?\)/g, '');
  s = s.replace(/\n{3,}/g, '\n\n').trim();
  return s;
}

/** Extract text content from a WS message (handles various nested formats). */
export function extractWsContent(msg: AIWSMessage): string {
  const raw = msg.content ?? msg.data;
  if (typeof raw === 'string') return raw;
  if (typeof raw === 'object' && raw !== null) {
    if ('data' in raw && typeof (raw as { data?: unknown }).data === 'string') {
      return (raw as { data: string }).data;
    }
    if ('content' in raw && typeof (raw as { content?: unknown }).content === 'string') {
      return (raw as { content: string }).content;
    }
    if ('text' in raw && typeof (raw as { text?: unknown }).text === 'string') {
      return (raw as { text: string }).text;
    }
  }
  return '';
}

/** Strong identity key. Only message_id is trusted across snapshots/sessions. */
export { messageIdentityKey } from './aiChatTimeline';

/**
 * Soft reconnect / history_sync hydrate: keep React keys stable and skip
 * no-op replaces so mobile WS flaps do not remount the whole chat tree.
 */
export function stabilizeHydratedTimeline(prev: TimelineEntry[], next: TimelineEntry[]): TimelineEntry[] {
  const rebased = rebaseTimelineUids(prev, next);
  if (
    prev.length === rebased.length
    && prev.every((p, i) => {
      const n = rebased[i];
      if (!n || p.kind !== n.kind || p._uid !== n._uid) return false;
      if (p.kind === 'message' && n.kind === 'message') {
        return p.data.content === n.data.content && p.data.role === n.data.role;
      }
      if (p.kind === 'workflow' && n.kind === 'workflow') {
        return (
          p.data.completed === n.data.completed
          && p.data.status === n.data.status
          && (p.data.events?.length || 0) === (n.data.events?.length || 0)
          && (p.data.elapsed_ms || 0) === (n.data.elapsed_ms || 0)
        );
      }
      return true;
    })
  ) {
    return prev;
  }
  return rebased;
}

/** Merge two messages with the same identity, preferring richer media payload. */
export function mergeChatMessage(base: ChatMessage, incoming: ChatMessage): ChatMessage {
  const uniq = (arr?: string[]) => Array.from(new Set((arr || []).filter(Boolean)));
  const mergedImages = uniq([...(base.images || []), ...(incoming.images || [])]);
  const mergedOutputImages = uniq([...(base.output_images || []), ...(incoming.output_images || [])]);

  const mergeAttachments = (a?: FileAttachment[], b?: FileAttachment[]) => {
    const out: FileAttachment[] = [];
    const seen = new Set<string>();
    for (const item of [...(a || []), ...(b || [])]) {
      const k = `${item?.url || ''}|${item?.path || ''}|${item?.name || ''}`;
      if (!k || seen.has(k)) continue;
      seen.add(k);
      out.push(item);
    }
    return out;
  };

  const mergeAudio = (a?: Array<{ url: string; mime: string }>, b?: Array<{ url: string; mime: string }>) => {
    const out: Array<{ url: string; mime: string }> = [];
    const seen = new Set<string>();
    for (const item of [...(a || []), ...(b || [])]) {
      const k = `${item?.url || ''}|${item?.mime || ''}`;
      if (!item?.url || seen.has(k)) continue;
      seen.add(k);
      out.push(item);
    }
    return out;
  };

  const mergedAttachments = mergeAttachments(base.attachments, incoming.attachments);
  const mergedAudio = mergeAudio(base.output_audio, incoming.output_audio);

  return {
    ...base,
    ...incoming,
    content: (incoming.content && incoming.content.trim().length > 0) ? incoming.content : base.content,
    images: mergedImages.length > 0 ? mergedImages : undefined,
    attachments: mergedAttachments.length > 0 ? mergedAttachments : undefined,
    output_images: mergedOutputImages.length > 0 ? mergedOutputImages : undefined,
    output_audio: mergedAudio.length > 0 ? mergedAudio : undefined,
    message_id: incoming.message_id || base.message_id,
    type: incoming.type || base.type,
    timestamp: incoming.timestamp || base.timestamp,
  };
}

/**
 * Merge existing timeline into a fresh snapshot WITHOUT importing unmatched old messages.
 */
/**
 * Merge FIELDS of messages that exist in both lists (same identity).
 *
 * NOT a timeline reconciliation: the snapshot stays the whole timeline, and
 * only the fields of a message that is already in it are enriched. Nothing is
 * appended, so it cannot duplicate a row.
 *
 * For "the live bucket plus the disk snapshot" use
 * `reconcileLiveWithSnapshot` (aiChatTimeline) — that is the one that decides
 * what is dropped and what is kept, and the compression hydration and the
 * pane's disk/live join both delegate to it.
 */
export function mergeTimelineByMessageIdentity(prev: TimelineEntry[], snapshot: TimelineEntry[]): TimelineEntry[] {
  const next = [...snapshot];
  const msgIndex = new Map<string, number>();

  next.forEach((e, i) => {
    if (e.kind === 'message') {
      msgIndex.set(messageIdentityKey(e.data as ChatMessage), i);
    }
  });

  if (msgIndex.size === 0) {
    return next;
  }

  for (const e of prev) {
    if (e.kind !== 'message') continue;
    const key = messageIdentityKey(e.data as ChatMessage);
    if (!key) continue;
    const idx = msgIndex.get(key);
    if (idx === undefined) continue;
    const merged = mergeChatMessage(next[idx].data as ChatMessage, e.data as ChatMessage);
    next[idx] = { ...next[idx], data: merged } as TimelineEntry;
  }

  return next;
}

/**
 * After context compression, the disk snapshot is authoritative.
 * Keep only in-flight / optimistic live entries that are not yet on disk.
 */
export function mergeCompressionHydration(
  prev: TimelineEntry[],
  snapshot: TimelineEntry[],
): TimelineEntry[] {
  // One implementation, shared with the pane's disk/live join: "the snapshot
  // wins, the live bucket only adds what it does not know".
  //
  // A compression is a TRUNCATION — the snapshot is the folded transcript and
  // is authoritative. The live bucket still holds the pre-compression turns
  // unfolded; rendering both showed the whole conversation twice, and every
  // session switch replayed it once more (reported 2026-10-31: 「切换下别的再
  // 切回来，疯狂重复上下文」 — a page refresh looked fine, because it starts
  // from disk). Only the turn still in flight survives, and it contributes just
  // the events the snapshot lacks.
  return reconcileLiveWithSnapshot(prev, snapshot);
}

/**
 * The runner repeats `status {data: "busy" | "online"}` from
 * `Runner._emit_busy_sessions` every few seconds, and `online` is sent only when
 * the agent's busy set is EMPTY — it is the agent-wide "nothing is running"
 * report. Neither value matched a branch in `handleStatus` (which knows
 * idle/ready/complete/working/thinking), so `agentStatus` stayed `working` after
 * a turn; `isSessionBusy()` falls back to that flag once the busy list is empty,
 * which left the composer showing the red Stop long after the reply rendered.
 */
export function isAgentIdleStatus(raw: unknown): boolean {
  return String(raw ?? '').trim().toLowerCase() === 'online';
}

/**
 * Agent-level status implied by a `busy_sessions` snapshot. An empty snapshot
 * means no session is running, so the agent-wide flags must settle with it:
 * `isSessionBusy()` reads them whenever the list is empty, and a terminal frame
 * carrying a sid the pane does not recognise would otherwise leave it stuck on
 * "executing" forever.
 */
export function settleAgentStatusOnBusySnapshot(snapshot: string[], prev: string): string {
  if (snapshot.length > 0) return prev;
  return prev === 'working' || prev === 'thinking' ? 'connected' : prev;
}
