import { afterEach, describe, expect, it } from 'vitest';
import type { TimelineEntry } from './aiChatTimeline';
import {
  getCachedSessionTimeline as get,
  getCachedSessionTimelineMeta as meta,
  invalidateCachedSessionTimeline as invalidate,
  putCachedSessionTimeline as put,
} from './sessionTimelineCache';

const agent = 'test-cache';
const row: TimelineEntry = { kind: 'message', _uid: 'r', data: { role: 'user', content: 'hello' } };
const rows = (n: number): TimelineEntry[] => Array(n).fill(row);

afterEach(() => invalidate(agent));

describe('session timeline cache', () => {
  it('evicts by last access even when the clock does not tick', () => {
    for (let n = 0; n < 48; ++n) put(agent, String(n), [row]);
    get(agent, '0');
    put(agent, '48', [row]);
    expect(get(agent, '1')).toBeNull();
    expect(get(agent, '0')).toEqual([row]);
  });

  it('accounts for nested history, events and large text across sessions', () => {
    put(agent, 'fold', [{ kind: 'archived_section', _uid: 'f',
      data: { messageCount: 6000, eventCount: 0, entries: rows(6000) } }]);
    put(agent, 'tools', [{ kind: 'workflow', _uid: 'w',
      data: { completed: true, status: null, events: Array(5000).fill({ content: 'done' }) } }]);
    expect(meta(agent, 'fold')).toBeTruthy();
    put(agent, 'large', [{ ...row, data: { ...row.data, content: 'a'.repeat(1024 * 1100) } }]);
    expect(meta(agent, 'tools')).toBeNull();
    expect(meta(agent, 'fold')).toBeTruthy();
  });

  it('reclaims weight on replacement and invalidation, preserving paged metadata', () => {
    put(agent, 'a', rows(8500), { oldestMessageId: 'm1', totalMessages: 9000 });
    put(agent, 'a', [row]);
    put(agent, 'b', rows(8000));
    expect(meta(agent, 'a')).toMatchObject({ messageCount: 1, oldestMessageId: 'm1', totalMessages: 9000 });
    invalidate(agent, 'b');
    put(agent, 'c', rows(9000));
    expect(meta(agent, 'a')).toBeTruthy();
  });

  it('keeps other sessions and drops stale data when a page outgrows the cache', () => {
    put(agent, 'a', [row]);
    put(agent, 'b', [row]);
    put(agent, 'a', rows(12001));
    expect(get(agent, 'a')).toBeNull();
    expect(get(agent, 'b')).toEqual([row]);
  });
});
