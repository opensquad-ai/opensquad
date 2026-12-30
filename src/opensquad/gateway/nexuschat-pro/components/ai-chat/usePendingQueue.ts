import { useCallback, useLayoutEffect, useRef, useState, type SetStateAction } from 'react';
import i18n from 'i18next';
import { WS_BASE_URL } from '../../services/api';

export type PendingDelivery = {
  id: string;
  sessionId?: string;
  steered?: boolean;
  delivery?: 'sending' | 'unknown';
};

// sessionStorage survives reloads without claiming the pending work of another
// open tab. Do not silently replay legacy queues with no account attribution.
export function pendingQueueKey(userId: string | undefined, agentId: string) {
  return userId && agentId
    ? 'ai_chat_pending_queue:v2:' + JSON.stringify([WS_BASE_URL, userId, agentId])
    : '';
}

export function restorePending<T extends PendingDelivery>(raw: string | null): T[] {
  const items = JSON.parse(raw || '[]');
  if (!Array.isArray(items)) return [];
  const seen = new Set<string>();
  return items.filter(m => {
    if (!m || m.steered || typeof m.id !== 'string' || !m.id || seen.has(m.id)
        || typeof m.sessionId !== 'string' || !m.sessionId.trim()
        || typeof m.text !== 'string' || !Array.isArray(m.images)
        || !Array.isArray(m.attachments) || !Array.isArray(m.fileAtts)) return false;
    seen.add(m.id);
    // Commit may have reached the agent before reload. Never blindly replay.
    if (m.delivery) m.delivery = 'unknown';
    return true;
  });
}

export function nextPending<T extends PendingDelivery>(queue: T[], blocked: (sid: string) => boolean) {
  const checked = new Set<string>();
  return queue.find(m => {
    const sid = m.sessionId;
    if (!sid || m.steered || checked.has(sid)) return false;
    checked.add(sid);
    return !m.delivery && !blocked(sid);
  });
}

export function usePendingQueue<T extends PendingDelivery>(
  userId: string | undefined, agentId: string, warn: (message: string) => void,
) {
  const key = pendingQueueKey(userId, agentId);
  const scope = useRef('');
  const pendingMessagesRef = useRef<T[]>([]);
  const [pendingMessages, render] = useState<T[]>([]);
  useLayoutEffect(() => {
    scope.current = key;
    let restored: T[] = [];
    try {
      if (key) restored = restorePending<T>(sessionStorage.getItem(key));
    } catch {
      warn(i18n.t('aiChat.pendingReadError'));
    }
    pendingMessagesRef.current = restored;
    render(restored);
  }, [key, warn]);

  // Write through synchronously. A render/effect gap used to lose the last
  // keystroke on reload and could erase the previous queue during hydration.
  const setPendingMessages = useCallback((action: SetStateAction<T[]>) => {
    const prev = pendingMessagesRef.current;
    const next = typeof action === 'function' ? action(prev) : action;
    if (next === prev) return true;
    try {
      const stored = next.filter(m => !m.steered);
      if (stored.some(m => !m.sessionId) || !scope.current) {
        warn(i18n.t('aiChat.pendingNotReady'));
        return false;
      }
      if (stored.length) sessionStorage.setItem(scope.current, JSON.stringify(stored));
      else sessionStorage.removeItem(scope.current);
    } catch {
      warn(i18n.t('aiChat.pendingSaveError'));
      return false;
    }
    pendingMessagesRef.current = next;
    render(next);
    return true;
  }, [warn]);

  const onChatReceipt = useCallback((msg: { session_id: string; client_id: string; accepted: boolean }) => {
    const target = pendingMessagesRef.current.find(m => m.id === msg.client_id && m.sessionId === msg.session_id);
    if (!target || !target.delivery) return;
    setPendingMessages(prev => msg.accepted
      ? prev.filter(m => m !== target)
      : prev.map(m => m === target ? { ...m, delivery: 'unknown' } : m));
  }, [setPendingMessages]);

  return { pendingMessages, pendingMessagesRef, setPendingMessages, onChatReceipt };
}
