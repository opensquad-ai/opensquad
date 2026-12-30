import { type RefObject, useLayoutEffect, useRef, useState } from 'react';
import { messageAPI } from '../services/api';
import type { Message } from '../types';
import { groupMessage } from '../utils/groupMessages';

const PAGE_SIZE = 20;
type HistoryWindow = { groupId: string; after?: string; jumping?: boolean; loading?: boolean };

/** Keep the cursor on the contiguous history page even when newer socket rows arrive. */
export function useGroupHistoryWindow(
  groupId: string,
  messages: Message[],
  replace: (group: string, page: Message[], afterId?: string) => void,
  restoring: RefObject<boolean>,
) {
  const [hasMoreFuture, setHasMoreFuture] = useState(true);
  const [isLoadingFuture, setIsLoadingFuture] = useState(false);
  const windowRef = useRef<HistoryWindow>({ groupId });

  useLayoutEffect(() => {
    windowRef.current = { groupId };
    restoring.current = false;
    setHasMoreFuture(true);
    setIsLoadingFuture(false);
    return () => {
      // Invalidate outstanding responses, even when the user returns to this group.
      windowRef.current = { groupId: '' };
    };
  }, [groupId, restoring]);

  const loadMessagesAround = async (targetId: string, timestamp: number) => {
    if (windowRef.current.groupId !== groupId) return;
    const request: HistoryWindow = { groupId, jumping: true, after: windowRef.current.after };
    windowRef.current = request;
    restoring.current = true;
    setIsLoadingFuture(false);
    try {
      const page = await messageAPI.getMessagesAround(groupId, timestamp, PAGE_SIZE, PAGE_SIZE, targetId);
      if (windowRef.current !== request) return;
      const center = page.findIndex(m => m.id === targetId);
      if (center === -1) return;
      request.after = page.at(-1)?.id;
      replace(groupId, page.map(groupMessage));
      setHasMoreFuture(page.length - center - 1 >= PAGE_SIZE);
    } catch (error) {
      console.error('Failed to load messages around target:', error);
    } finally {
      request.jumping = false;
      setTimeout(() => {
        if (windowRef.current === request) restoring.current = false;
      }, 300);
    }
  };

  const loadMoreFutureMessages = async () => {
    const request = windowRef.current;
    if (request.groupId !== groupId || request.loading || request.jumping || !hasMoreFuture) return;
    const anchor = request.after ?? messages.at(-1)?.id;
    if (!anchor) return;
    request.loading = true;
    setIsLoadingFuture(true);
    try {
      const page = await messageAPI.getMessages(groupId, undefined, PAGE_SIZE, anchor);
      if (windowRef.current !== request) return;
      if (page.length) {
        request.after = page[page.length - 1].id;
        replace(groupId, page.map(groupMessage), anchor);
      }
      setHasMoreFuture(page.length === PAGE_SIZE);
    } catch (error) {
      console.error('Failed to load future messages:', error);
    } finally {
      request.loading = false;
      if (windowRef.current === request) setIsLoadingFuture(false);
    }
  };

  return { loadMessagesAround, loadMoreFutureMessages, hasMoreFuture, isLoadingFuture };
}
