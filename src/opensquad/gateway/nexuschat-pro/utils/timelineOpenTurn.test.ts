/**
 * Stop button must appear whenever THIS session is running — no matter which
 * surface started the turn.
 *
 * Reported 2026-10-31: a group-triggered turn showed a tool card saying
 * `STATUS Running…` while the composer offered a Send arrow and no way to stop
 * it. The button only listened to `busy_sessions` (agent snapshot, ~5s loop) and
 * this client's own stream markers; a turn started elsewhere is in neither.
 * The rendered timeline always knows, and it is per session, which is exactly
 * the restriction the button needs.
 */

import { describe, expect, it } from 'vitest';

import { timelineHasOpenTurn } from './aiChatTimeline';
import type { TimelineEntry } from './aiChatTimeline';

const workflow = (completed: boolean, uid = `wf-${completed}`) =>
  ({
    kind: 'workflow',
    data: { events: [], status: completed ? null : 'working', completed },
    _uid: uid,
  }) as unknown as TimelineEntry;

const message = (uid = 'm1') =>
  ({
    kind: 'message',
    data: { role: 'assistant', content: 'done' },
    _uid: uid,
  }) as unknown as TimelineEntry;

const prompt = (uid = 'p1') =>
  ({ kind: 'prompt', data: { text: 'hi' }, _uid: uid }) as unknown as TimelineEntry;

const hint = (uid = 'h1') =>
  ({ kind: 'status_hint', data: {}, _uid: uid }) as unknown as TimelineEntry;

describe('timelineHasOpenTurn', () => {
  it('R1 an unfinished turn at the tail counts as running', () => {
    expect(timelineHasOpenTurn([workflow(false)])).toBe(true);
  });

  it('R2 a finished turn does not', () => {
    expect(timelineHasOpenTurn([workflow(true)])).toBe(false);
    expect(timelineHasOpenTurn([workflow(true), message()])).toBe(false);
  });

  it('R3 only the tail counts — an old unfinished fold cannot resurrect the button', () => {
    // A workflow left open above the last message is history (it was sealed
    // when the turn ended); a message after it means the turn is over.
    expect(timelineHasOpenTurn([workflow(false, 'old'), message()])).toBe(false);
  });

  it('R4 prompt / status_hint rows at the tail are looked through', () => {
    // Sending a message appends a prompt row after the workflow that is driving
    // it; the turn is still running and the button must stay Stop.
    expect(timelineHasOpenTurn([workflow(false), prompt()])).toBe(true);
    expect(timelineHasOpenTurn([workflow(false), hint()])).toBe(true);
    expect(timelineHasOpenTurn([workflow(false), prompt(), hint()])).toBe(true);
  });

  it('R5 an empty or missing timeline is not running', () => {
    expect(timelineHasOpenTurn([])).toBe(false);
    expect(timelineHasOpenTurn(undefined as unknown as TimelineEntry[])).toBe(false);
  });
});
