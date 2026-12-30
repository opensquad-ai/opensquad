import { useCallback, useRef, useState } from 'react';

type Paging = { hasMore: boolean; loading: boolean };
type Cursor = { offset: number; anchor: string | null };

/** Each mirrored session owns its own loading flag and oldest message anchor. */
export function useSessionPaging() {
  const [pagingBySid, setPagingBySid] = useState<Record<string, Paging>>({});
  const pagingBySidRef = useRef(pagingBySid);
  const pagingCursorRef = useRef<Record<string, Cursor>>({});

  const setPaging = useCallback((sid: string, patch: Partial<Paging>) => {
    const id = sid.trim();
    if (!id) return;
    const prev = pagingBySidRef.current;
    const cur = prev[id] ?? { hasMore: false, loading: false };
    const next = { ...cur, ...patch };
    if (next.hasMore === cur.hasMore && next.loading === cur.loading) return;
    // A scroll event and a click may arrive before React commits the first request.
    pagingBySidRef.current = { ...prev, [id]: next };
    setPagingBySid(pagingBySidRef.current);
  }, []);

  const setPagingCursor = useCallback((sid: string, patch: Partial<Cursor>) => {
    const id = sid.trim();
    if (!id) return;
    // The identity of this object also invalidates responses from older requests.
    const cur = pagingCursorRef.current[id] ?? { offset: 0, anchor: null };
    pagingCursorRef.current[id] = { ...cur, ...patch };
  }, []);

  return { pagingBySid, pagingBySidRef, setPaging, pagingCursorRef, setPagingCursor };
}
