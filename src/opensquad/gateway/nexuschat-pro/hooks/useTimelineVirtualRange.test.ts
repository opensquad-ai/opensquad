import { describe, expect, it } from 'vitest';
import {
  ALWAYS_RENDER_TAIL,
  LONG_SESSION_WINDOW,
  nextTimelineRange,
  DEFAULT_ESTIMATE,
  WINDOW_AFTER,
  expandTimelineRange,
  isTimelineIndexVirtualizedAway,
  layoutTimelineWindow,
  tailTimelineRange,
} from './useTimelineVirtualRange';

describe('layoutTimelineWindow', () => {
  it('mounts every row when count is within the window threshold', () => {
    const layout = layoutTimelineWindow(WINDOW_AFTER, { start: 0, end: WINDOW_AFTER - 1 });
    expect(layout.padTopPx).toBe(0);
    expect(layout.padMidPx).toBe(0);
    expect(layout.midStart).toBe(0);
    expect(layout.midEnd).toBe(WINDOW_AFTER - 1);
    expect(layout.tailStart).toBe(WINDOW_AFTER);
  });

  it('uses two spacers plus a short tail instead of O(n) placeholders', () => {
    const count = 400;
    const range = { start: 80, end: 120 };
    const layout = layoutTimelineWindow(count, range);
    const midCount = layout.midEnd - layout.midStart + 1;
    const tailCount = count - layout.tailStart;
    expect(layout.padTopPx).toBe(80 * DEFAULT_ESTIMATE);
    expect(layout.midStart).toBe(80);
    expect(layout.midEnd).toBe(120);
    expect(layout.padMidPx).toBe((layout.tailStart - 121) * DEFAULT_ESTIMATE);
    expect(layout.tailStart).toBe(count - ALWAYS_RENDER_TAIL);
    expect(midCount + tailCount).toBeLessThan(50);
    expect(midCount + tailCount).toBe(120 - 80 + 1 + ALWAYS_RENDER_TAIL);
  });

  it('skips the mid slice when the viewport is entirely in the tail', () => {
    const count = 200;
    const layout = layoutTimelineWindow(count, { start: 196, end: 199 });
    expect(layout.midEnd).toBeLessThan(layout.midStart);
    expect(layout.padTopPx).toBe((count - ALWAYS_RENDER_TAIL) * DEFAULT_ESTIMATE);
    expect(layout.padMidPx).toBe(0);
    expect(layout.tailStart).toBe(count - ALWAYS_RENDER_TAIL);
  });
});

describe('expandTimelineRange', () => {
  it('only grows the window so estimated spacers cannot jump the thumb', () => {
    const prev = { start: 80, end: 120 };
    const grown = expandTimelineRange(prev, 40, 150, 400);
    expect(grown).toEqual({ start: 40, end: 150 });
    const same = expandTimelineRange(grown, 90, 110, 400);
    expect(same).toBe(grown);
  });

  it('builds a tail window for stick-to-bottom follow', () => {
    expect(tailTimelineRange(200, 48)).toEqual({ start: 152, end: 199 });
  });
});

describe('isTimelineIndexVirtualizedAway', () => {
  it('keeps the last tail rows even when they are outside the range', () => {
    const count = 100;
    const range = { start: 10, end: 20 };
    expect(isTimelineIndexVirtualizedAway(5, count, range)).toBe(true);
    expect(isTimelineIndexVirtualizedAway(15, count, range)).toBe(false);
    expect(isTimelineIndexVirtualizedAway(99, count, range)).toBe(false);
  });
});

describe('long session window', () => {
  it('tracks fast jumps and bounds the number of mounted rows throughout a long scroll', () => {
    const count = 10_000;
    let prev = tailTimelineRange(count);
    for (const step of [19, 1600, 360, 5000, 7500, ...Array.from({ length: 500 }, (_, i) => 19 * i)]) {
      const visStart = step;
      const visEnd = step + 34;
      prev = nextTimelineRange({ count, prev, scrolling: true, unpin: true, visStart, visEnd });
      const layout = layoutTimelineWindow(count, prev);
      expect(prev.start).toBeLessThanOrEqual(visStart);
      expect(prev.end).toBeGreaterThanOrEqual(visEnd);
      const mounted = layout.midEnd - layout.midStart + 1 + count - layout.tailStart;
      expect(mounted).toBeLessThanOrEqual(LONG_SESSION_WINDOW + ALWAYS_RENDER_TAIL);
    }
  });

  it('reuses an overlapping range and releases it on return to the live tail', () => {
    const prev = { start: 100, end: 220 };
    const opts = { count: 400, prev, scrolling: false, unpin: true, visStart: 120, visEnd: 170 };
    expect(nextTimelineRange(opts)).toBe(prev);
    expect(nextTimelineRange({ ...opts, unpin: false })).toEqual(tailTimelineRange(400));
    expect(nextTimelineRange({ ...opts, count: 120, scrolling: true })).toEqual({ start: 0, end: 119 });
  });
});
