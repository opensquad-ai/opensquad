import type { MessageResponse } from '../services/api';
import type { Message, MessageType } from '../types';
import { parseTimestampMs } from './time';

export function groupMessage(m: MessageResponse): Message {
  return {
    id: m.id,
    senderId: m.sender_id,
    content: m.content,
    timestamp: parseTimestampMs(m.timestamp),
    timestampUs: m.timestamp_us,
    type: m.type as MessageType,
    attachments: m.attachments?.map(a => ({
      id: a.id,
      name: a.name,
      size: a.size,
      url: a.url,
      type: a.type as 'image' | 'video' | 'file' | 'folder' | 'voice',
      duration: a.duration
    })),
    replyToId: m.reply_to_id,
    isPinned: m.is_pinned,
    isEdited: m.is_edited,
    isDeleted: m.is_deleted,
    canUndo: m.can_undo,
    deletedAt: m.deleted_at ? parseTimestampMs(m.deleted_at) : undefined,
    mentions: m.mentions
  };
}

export function compareMessages(a: Message, b: Message): number {
  const delta = (a.timestampUs ?? a.timestamp * 1000) - (b.timestampUs ?? b.timestamp * 1000);
  return delta || (a.id < b.id ? -1 : a.id === b.id ? 0 : 1);
}

/** Adjacent pages may overlap a websocket delivery. Preserve the live object. */
export function mergeGroupPage(previous: Message[], page: Message[]): Message[] {
  const seen = new Set(previous.map(m => m.id));
  const additions = page.filter(m => {
    if (seen.has(m.id)) return false;
    seen.add(m.id);
    return true;
  });
  if (!additions.length) return previous;
  // Socket batches can arrive out of order, even within one millisecond.
  if (additions.length > 1) additions.sort(compareMessages);
  if (!previous.length || compareMessages(additions[additions.length - 1], previous[0]) < 0) {
    return [...additions, ...previous];
  }
  if (compareMessages(previous[previous.length - 1], additions[0]) < 0) return [...previous, ...additions];
  return [...previous, ...additions].sort(compareMessages);
}

/**
 * Shallow-structural comparison of two Message objects.
 *
 * Why it exists: `React.memo(MessageRow)` can only skip a row when the Message
 * object is the *same reference*. Re-fetching a group's messages rebuilds every
 * object, so a plain switch re-rendered the whole list even when nothing had
 * changed. Comparing first lets us keep the old object and skip the render.
 */
export function sameMessage(a: Message, b: Message): boolean {
  if (a === b) return true;
  if (
    a.id !== b.id ||
    a.senderId !== b.senderId ||
    a.content !== b.content ||
    a.timestamp !== b.timestamp ||
    a.timestampUs !== b.timestampUs ||
    a.type !== b.type ||
    a.status !== b.status ||
    a.replyToId !== b.replyToId ||
    a.isPinned !== b.isPinned ||
    a.isEdited !== b.isEdited ||
    a.isDeleted !== b.isDeleted ||
    a.canUndo !== b.canUndo ||
    a.deletedAt !== b.deletedAt
  ) {
    return false;
  }

  const aMentions = a.mentions;
  const bMentions = b.mentions;
  if ((aMentions?.length ?? 0) !== (bMentions?.length ?? 0)) return false;
  if (aMentions && bMentions && aMentions.some((x, i) => x !== bMentions[i])) return false;

  const aAtt = a.attachments;
  const bAtt = b.attachments;
  if ((aAtt?.length ?? 0) !== (bAtt?.length ?? 0)) return false;
  if (aAtt && bAtt) {
    for (let i = 0; i < aAtt.length; i++) {
      const x = aAtt[i];
      const y = bAtt[i];
      if (
        x.id !== y.id ||
        x.name !== y.name ||
        x.size !== y.size ||
        x.url !== y.url ||
        x.type !== y.type ||
        x.duration !== y.duration
      ) {
        return false;
      }
    }
  }
  return true;
}
