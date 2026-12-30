/**
 * ONE rule for showing a session: the disk snapshot is authoritative, and the
 * live bucket may only add what the snapshot does not already carry.
 *
 * Two bugs came from the opposite rule, and both are locked here:
 *
 *   - After a compression the snapshot holds the folded transcript while the
 *     live bucket still holds the pre-compression turns unfolded. Rendering
 *     both showed the conversation twice, and every session switch replayed
 *     it once more (reported 2026-10-31: 「切换下别的再切回来，疯狂重复
 *     上下文」 — a refresh looked fine because it starts from disk).
 *   - Switching agents mid-turn showed only the frames that arrived after the
 *     switch, because the live bucket REPLACED the disk head instead of
 *     joining it (「只能看到刚切换时才展示出来的」).
 *
 * The same implementation serves both: the pane's disk/live join and the
 * compression hydration must not drift apart again.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  flattenArchivedSections,
  mergeDiskHistoryWithLiveTail,
  reconcileLiveWithSnapshot,
  type TimelineEntry,
} from './aiChatTimeline';
import { mergeCompressionHydration } from './agentWebChatHelpers';

const ROOT = path.resolve(__dirname, '..');
const HELPERS = readFileSync(path.join(ROOT, 'utils', 'agentWebChatHelpers.ts'), 'utf8');
const TIMELINE = readFileSync(path.join(ROOT, 'utils', 'aiChatTimeline.ts'), 'utf8');

const msg = (role: string, content: string, ts: number, id?: string): TimelineEntry =>
  ({
    kind: 'message',
    data: { role, content, timestamp: ts, ...(id ? { message_id: id } : {}) },
    _uid: `${role}-${content}`,
  }) as unknown as TimelineEntry;

const archived = (entries: TimelineEntry[]): TimelineEntry =>
  ({
    kind: 'archived_section',
    data: { entries },
    _uid: 'archived',
  }) as unknown as TimelineEntry;

const countText = (entries: TimelineEntry[], text: string): number =>
  flattenArchivedSections(entries).filter(
    (e) => e.kind === 'message' && (e.data as { content?: string }).content === text,
  ).length;

describe('reconcileLiveWithSnapshot', () => {
  it('R1 the folded turns are not rendered twice after a compression', () => {
    // The snapshot carries the old turns INSIDE the archived section — that is
    // what 「上下文已压缩」 renders. The live bucket still holds them unfolded.
    const snapshot = [
      archived([msg('user', '旧问题1', 1000), msg('user', '旧问题2', 2000)]),
      msg('user', '继续', 5000),
    ];
    const live = [
      msg('user', '旧问题1', 1000),
      msg('user', '旧问题2', 2000),
      msg('user', '继续', 5000),
    ];

    const merged = reconcileLiveWithSnapshot(live, snapshot);

    expect(countText(merged, '旧问题1')).toBe(1);
    expect(countText(merged, '旧问题2')).toBe(1);
    expect(countText(merged, '继续')).toBe(1);

    // The folded block must STAY folded: the old turns may not reappear as
    // ordinary rows on top of it (that is what "重复上下文" looked like).
    expect(
      merged.some((e) => e.kind === 'archived_section'),
      'the 「上下文已压缩」 block was unfolded',
    ).toBe(true);
    const topLevelOld = merged.filter(
      (e) => e.kind === 'message' && (e.data as { content?: string }).content === '旧问题1',
    );
    expect(topLevelOld, 'the pre-compression turn was rendered again unfolded').toHaveLength(0);
  });

  it('R2 the disk head the live tail does not reach is kept', () => {
    // Switching agents mid-turn: the disk holds the head of the conversation,
    // the live bucket only the frames that arrived after the switch.
    const snapshot = [
      msg('user', '最早的一条', 1000),
      msg('assistant', '回答一', 2000),
    ];
    const live = [msg('assistant', '回答二', 9000)];

    const merged = reconcileLiveWithSnapshot(live, snapshot);

    expect(countText(merged, '最早的一条')).toBe(1);
    expect(countText(merged, '回答一')).toBe(1);
    expect(countText(merged, '回答二')).toBe(1);
  });

  it('R3 a turn still in flight survives, and only its new events', () => {
    const snapshot = [msg('user', 'hi', 1000)];
    const live = [
      {
        kind: 'workflow',
        data: {
          events: [
            { type: 'process_output', content: '正在写文件', timestamp: 2000 },
            { type: 'thought', content: '新的一步', timestamp: 3000 },
          ],
          status: 'working',
          completed: false,
        },
        _uid: 'wf-1',
      } as unknown as TimelineEntry,
    ];

    const merged = reconcileLiveWithSnapshot(live, snapshot);

    const wf = merged.find((e) => e.kind === 'workflow');
    expect(wf, 'the in-flight turn was dropped').toBeTruthy();
    const events = (wf as Extract<TimelineEntry, { kind: 'workflow' }>).data.events;
    expect(events.length).toBe(2);
  });

  it('R4 an empty side is a no-op', () => {
    const snapshot = [msg('user', 'x', 1)];
    expect(reconcileLiveWithSnapshot([], snapshot)).toEqual(snapshot);
    expect(reconcileLiveWithSnapshot(snapshot, [])).toEqual(snapshot);
  });
});

describe('both merge paths use the one implementation', () => {
  it('R5 the compression hydration delegates', () => {
    expect(HELPERS).toMatch(
      /export function mergeCompressionHydration\([\s\S]{0,1500}?return reconcileLiveWithSnapshot\(prev, snapshot\);/,
    );
  });

  it('R6 the pane disk/live join delegates', () => {
    expect(TIMELINE).toMatch(
      /export function mergeDiskHistoryWithLiveTail\([\s\S]{0,400}?return reconcileLiveWithSnapshot\(live, disk\);/,
    );
  });

  it('R7 the two entry points behave identically', () => {
    const snapshot = [
      archived([msg('user', '旧', 1000)]),
      msg('user', '继续', 5000),
    ];
    const live = [msg('user', '旧', 1000), msg('user', '继续', 5000)];
    expect(mergeCompressionHydration(live, snapshot)).toEqual(
      mergeDiskHistoryWithLiveTail(snapshot, live),
    );
  });
});
