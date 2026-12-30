import { describe, expect, it } from 'vitest';
import { groupMessage, mergeGroupPage } from './groupMessages';

const row = (id: string, us = 2) => groupMessage({
  id, group_id: 'g', sender_id: 'a', type: 'TEXT', content: id, timestamp: 1700000000000,
  timestamp_us: 1700000000000000 + us,
});

describe('merging adjacent group messages', () => {
  it('retains live edits when a page overlaps the websocket', () => {
    const edited = { ...row('b'), content: 'live edit' };
    const live = [edited, row('d')];
    const result = mergeGroupPage(live, [row('z', 1), row('a'), row('b'), row('c'), row('c')]);
    expect(result.map(m => m.id)).toEqual(['z', 'a', 'b', 'c', 'd']);
    expect(result[2]).toBe(edited);
    expect(mergeGroupPage(live, [row('b')])).toBe(live);
  });
  it('orders websocket batches and late send acknowledgements by the same sort key', () => {
    const first = mergeGroupPage([], [row('d'), row('a', 3), row('c'), row('c')]);
    expect(mergeGroupPage(first, [row('b')]).map(m => m.id)).toEqual(['b', 'c', 'd', 'a']);
  });
  it('inserts intermediate forward pages before newer push messages', () => {
    expect(mergeGroupPage([row('a'), row('z')], [row('b'), row('c')]).map(m => m.id))
      .toEqual(['a', 'b', 'c', 'z']);
  });
});
