import { describe, expect, it } from 'vitest';
import { mergeDiskHistoryWithLiveTail, type TimelineEntry } from './aiChatTimeline';

/**
 * Joining a turn halfway through (switching agents, opening the app mid-turn).
 *
 * Reported 2026-10-31: 「切换智能体…只能看到刚切换时才展示出的，之前的都看不见」.
 * The pane cancelled its history fetch the moment the first live frame arrived and
 * painted the tail alone; the head was on disk the whole time.
 */
const msg = (text: string, ts: number): TimelineEntry =>
  ({ kind: 'message', data: { role: 'user', content: text, timestamp: new Date(ts).toISOString() }, _uid: `m-${text}` } as never);

const fold = (label: string, ts: number, completed: boolean): TimelineEntry =>
  ({
    kind: 'workflow',
    data: {
      events: [{ type: 'tool_call', content: { name: label }, timestamp: ts }],
      status: completed ? null : 'working',
      completed,
    },
    _uid: `w-${label}`,
  } as never);

describe('mergeDiskHistoryWithLiveTail', () => {
  it('R1 the disk head is kept in front of the live tail', () => {
    const disk = [msg('早先的问题', 1000), fold('read', 1100, true), msg('第二轮', 1200)];
    const live = [fold('edit', 2000, false)];
    const merged = mergeDiskHistoryWithLiveTail(disk, live);
    expect(merged.length).toBeGreaterThanOrEqual(disk.length);
    expect(merged[0]).toEqual(disk[0]);
    // The live fold is last — the disk head was not dropped.
    expect(merged[merged.length - 1]).toMatchObject({ kind: 'workflow' });
  });

  it('R2 an empty side degrades to the other one', () => {
    const disk = [msg('a', 1000)];
    const live = [fold('edit', 2000, false)];
    expect(mergeDiskHistoryWithLiveTail([], live)).toEqual(live);
    expect(mergeDiskHistoryWithLiveTail(disk, [])).toEqual(disk);
  });

  it('R3 disk rows already shown live are not painted twice', () => {
    const shared = msg('同一条', 1500);
    const disk = [msg('早先', 1000), shared];
    const live = [shared, fold('edit', 2000, false)];
    const merged = mergeDiskHistoryWithLiveTail(disk, live);
    const texts = merged
      .filter((e) => e.kind === 'message')
      .map((e) => String((e as never as { data: { content: string } }).data.content));
    expect(texts.filter((t) => t === '同一条')).toHaveLength(1);
  });
});
