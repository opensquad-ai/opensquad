import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from 'react';

export const DEFAULT_ESTIMATE = 96;
export const DEFAULT_OVERSCAN = 14;
export const ALWAYS_RENDER_TAIL = 8;
/** Native layout is smoother than estimated spacers; only window huge sessions. */
export const WINDOW_AFTER = 80;
/** While the user is dragging the main thumb, mount everything up to this
 *  count so estimated 96px spacers cannot fight native scrollbar geometry. */
export const FULL_MOUNT_WHILE_SCROLLING = 240;
/** Rows kept mounted while stick-to-bottom follow is active. */
export const FOLLOW_TAIL = 48;
/** Maximum ordinary window, excluding the always-mounted streaming tail. */
export const LONG_SESSION_WINDOW = 128;

export type VirtualRange = { start: number; end: number };

export type TimelineWindowLayout = {
  padTopPx: number;
  midStart: number;
  midEnd: number;
  padMidPx: number;
  tailStart: number;
};

export function fullTimelineRange(count: number): VirtualRange {
  return { start: 0, end: Math.max(0, count - 1) };
}

export function tailTimelineRange(count: number, visible = FOLLOW_TAIL): VirtualRange {
  if (count <= 0) return { start: 0, end: 0 };
  return { start: Math.max(0, count - visible), end: count - 1 };
}

/** Grow the window to cover the viewport. Never shrink — spacer height
 *  changes against a 96px estimate are what make the main thumb jitter. */
export function expandTimelineRange(
  prev: VirtualRange,
  visStart: number,
  visEnd: number,
  count: number,
): VirtualRange {
  const start = Math.max(0, Math.min(prev.start, visStart));
  const end = Math.min(Math.max(0, count - 1), Math.max(prev.end, visEnd));
  return prev.start === start && prev.end === end ? prev : { start, end };
}

export function nextTimelineRange(opts: {
  count: number;
  prev: VirtualRange;
  scrolling: boolean;
  unpin: boolean;
  visStart: number;
  visEnd: number;
  windowAfter?: number;
  fullMountLimit?: number;
}): VirtualRange {
  const windowAfter = opts.windowAfter ?? WINDOW_AFTER;
  const fullMountLimit = opts.fullMountLimit ?? FULL_MOUNT_WHILE_SCROLLING;
  if (opts.count <= windowAfter) {
    const next = fullTimelineRange(opts.count);
    return opts.prev.start === next.start && opts.prev.end === next.end ? opts.prev : next;
  }
  const { count, prev } = opts;
  if (count > fullMountLimit) {
    if (!opts.unpin) {
      const next = tailTimelineRange(count);
      return prev.start === next.start && prev.end === next.end ? prev : next;
    }
    const first = Math.max(0, Math.min(count - 1, opts.visStart));
    const last = Math.min(count - 1, Math.max(first, opts.visEnd));
    const size = Math.min(count, Math.max(LONG_SESSION_WINDOW, last - first + 1));
    // Leave the DOM alone until the viewport (including overscan) leaves it.
    if (prev.start <= first && prev.end >= last && prev.end < count &&
        prev.end - prev.start + 1 <= size) return prev;
    const start = Math.max(0, Math.min(count - size, Math.floor((first + last + 1 - size) / 2)));
    return { start, end: start + size - 1 };
  }
  if (opts.scrolling) {
    const next = fullTimelineRange(count);
    return prev.start === next.start && prev.end === next.end ? prev : next;
  }
  if (!opts.unpin) {
    const next = { start: Math.min(prev.start, count - 1), end: count - 1 };
    return prev.start === next.start && prev.end === next.end ? prev : next;
  }
  return expandTimelineRange(opts.prev, opts.visStart, opts.visEnd, opts.count);
}

type ScrollAnchor = { index: number; top: number };

/**
 * Markdown, tool folds and hidden rows have very different heights. Locate the
 * first visible row in the mounted window. A scrollbar drag may land entirely
 * in a spacer, in which case its own top is the origin for the estimate.
 */
function visibleAnchor(el: HTMLElement, estimatePx: number): ScrollAnchor | null {
  const top = el.getBoundingClientRect().top;
  const items = el.querySelectorAll<HTMLElement>('[data-timeline-index], [data-virtual-start]');
  for (const item of items) {
    const rect = item.getBoundingClientRect();
    if (rect.bottom <= top || !rect.height) continue;
    if (rect.top >= top + el.clientHeight) break;
    if (item.dataset.virtualStart !== undefined) {
      const offset = Math.max(0, Math.floor((top - rect.top) / estimatePx));
      return { index: Number(item.dataset.virtualStart) + offset, top: rect.top + offset * estimatePx };
    }
    return { index: Number(item.dataset.timelineIndex), top: rect.top };
  }
  return null;
}

/**
 * Render only timeline rows near the scrollport. Off-screen rows become
 * fixed-height spacers so long sessions do not mount thousands of bubbles.
 */
export function useTimelineVirtualRange(
  scrollRef: RefObject<HTMLElement | null>,
  count: number,
  opts?: {
    estimatePx?: number;
    overscan?: number;
    unpinRef?: RefObject<boolean | null>;
    scrollingRef?: RefObject<boolean>;
  },
): VirtualRange {
  const estimatePx = opts?.estimatePx ?? DEFAULT_ESTIMATE;
  const overscan = opts?.overscan ?? DEFAULT_OVERSCAN;
  const unpinRef = opts?.unpinRef;
  const scrollingRef = opts?.scrollingRef;
  const [range, setRange] = useState<VirtualRange>(() =>
    count <= WINDOW_AFTER ? fullTimelineRange(count) : tailTimelineRange(count),
  );

  const rangeRef = useRef(range);
  const anchorRef = useRef<ScrollAnchor | 'tail' | null>(null);

  useLayoutEffect(() => {
    rangeRef.current = range;
    const anchor = anchorRef.current;
    anchorRef.current = null;
    const el = scrollRef.current;
    if (!anchor || !el) return;
    if (anchor === 'tail') {
      // A thumb jump to the bottom can replace a tall spacer with real rows
      // while normal scroll-follow is suspended for the drag.
      if (!unpinRef?.current) el.scrollTop = el.scrollHeight;
      return;
    }
    const rows = el.querySelectorAll<HTMLElement>('[data-timeline-index]');
    for (const row of rows) {
      // A prompt or merged workflow may not have a visible row of its own.
      const index = Number(row.dataset.timelineIndex);
      if (index < anchor.index) continue;
      if (index > range.end && anchor.index < range.end) break;
      el.scrollTop += row.getBoundingClientRect().top - anchor.top;
      break;
    }
  }, [range, scrollRef, unpinRef]);

  useEffect(() => {
    if (count <= WINDOW_AFTER) {
      setRange(fullTimelineRange(count));
      return;
    }
    const el = scrollRef.current;
    if (!el) {
      setRange(tailTimelineRange(count));
      return;
    }

    let raf = 0;
    const update = () => {
      const top = el.scrollTop;
      const h = el.clientHeight || 600;
      const unpin = unpinRef?.current ?? (el.scrollHeight - top - h > 80);
      const anchor = count > FULL_MOUNT_WHILE_SCROLLING && unpin ? visibleAnchor(el, estimatePx) : null;
      const first = anchor?.index ?? Math.floor(top / estimatePx);
      const prev = rangeRef.current;
      const next = nextTimelineRange({
        count,
        prev,
        scrolling: !!scrollingRef?.current,
        unpin,
        visStart: Math.max(0, first - overscan),
        visEnd: Math.min(count - 1, first + Math.ceil(h / estimatePx) + overscan),
      });
      if (next === prev) return;
      anchorRef.current = !unpin && count > FULL_MOUNT_WHILE_SCROLLING ? 'tail' : anchor;
      setRange(next);
    };

    const onScroll = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        update();
      });
    };

    const onPointerDown = () => {
      if (scrollingRef) scrollingRef.current = true;
      update();
    };

    update();
    const resize = new ResizeObserver(onScroll);
    resize.observe(el);
    el.addEventListener('scroll', onScroll, { passive: true });
    el.addEventListener('pointerdown', onPointerDown);
    return () => {
      resize.disconnect();
      el.removeEventListener('scroll', onScroll);
      el.removeEventListener('pointerdown', onPointerDown);
      if (raf) cancelAnimationFrame(raf);
    };
  }, [scrollRef, count, estimatePx, overscan, unpinRef, scrollingRef]);

  return range;
}

/**
 * Collapse a virtual range into O(window) mounted rows: pad + mid + pad + tail.
 * `midEnd < midStart` means the mid slice is empty (viewport is in the tail).
 */
export function layoutTimelineWindow(
  count: number,
  range: VirtualRange,
  estimatePx = DEFAULT_ESTIMATE,
  alwaysTail = ALWAYS_RENDER_TAIL,
  windowAfter = WINDOW_AFTER,
): TimelineWindowLayout {
  if (count <= 0) {
    return { padTopPx: 0, midStart: 0, midEnd: -1, padMidPx: 0, tailStart: 0 };
  }
  if (count <= windowAfter) {
    return { padTopPx: 0, midStart: 0, midEnd: count - 1, padMidPx: 0, tailStart: count };
  }
  const tailStart = Math.max(0, count - alwaysTail);
  let midStart = Math.max(0, Math.min(range.start, count - 1));
  let midEnd = Math.min(range.end, count - 1);
  if (midEnd >= tailStart) {
    midEnd = tailStart - 1;
  }
  if (midStart >= tailStart || midEnd < midStart) {
    return {
      padTopPx: tailStart * estimatePx,
      midStart: 0,
      midEnd: -1,
      padMidPx: 0,
      tailStart,
    };
  }
  return {
    padTopPx: midStart * estimatePx,
    midStart,
    midEnd,
    padMidPx: Math.max(0, tailStart - (midEnd + 1)) * estimatePx,
    tailStart,
  };
}

export function isTimelineIndexVirtualizedAway(
  index: number,
  count: number,
  range: VirtualRange,
): boolean {
  if (count <= WINDOW_AFTER) return false;
  if (index >= count - ALWAYS_RENDER_TAIL) return false;
  return index < range.start || index > range.end;
}
