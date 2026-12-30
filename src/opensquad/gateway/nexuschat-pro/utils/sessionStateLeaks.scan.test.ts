/**
 * Four display defects that all share one shape: state belonging to session A
 * was applied to whatever the user happened to be looking at.
 *
 *   1. `ChatScrollHud` — the jump buttons sat at `opacity: 0` after 1.5s idle but
 *      stayed hit-testable. The inner column was `pointer-events-auto`
 *      unconditionally, and that overrides the parent's `pointer-events-none`,
 *      so a tap in the bottom-right of the message area hit an invisible button
 *      and the view jumped. Reported as "手机点击没反应".
 *   2. `handleViewSession` — switching sessions cleared the React state
 *      (`setStreamingText('')`) but not `streamingTextRef`, the buffer that only
 *      ever accumulates for the FOCUSED pane. The previous session's half-written
 *      answer stayed in it and was prefixed onto the newly focused session's
 *      stream (or painted in outright by a still-pending 66ms flush).
 *   3. `agent_ready_stage` — the agent emits `{agent_id, stage}` onto the bus, so
 *      gateway_adapter's generic relay puts it in the frame's `content`. The
 *      handler read `msg.data?.stage`, found nothing, and `toolsStage` stayed ''
 *      forever — "tools loading" never appeared and the agent looked stuck.
 *   4. `history_sync {reason:'withdraw'}` — this handler bypasses `onWs`, so
 *      `eventSidRef` is empty and `setTimeline` falls back to the FOCUSED session.
 *      The old code wrote the payload first and assigned the sid afterwards, so
 *      another pane's rewind overwrote the chat on screen and cleared its run
 *      state out from under it.
 *
 * Rules:
 *   H1 the HUD's hit-testing follows its visibility — no `pointer-events-auto`
 *      while it is faded out.
 *   V1 switching sessions cancels the pending flush and empties the focused
 *      stream buffer; per-session buckets are left alone (they are still live).
 *   R1 the ready-stage payload is read from `content` (with `data` as a fallback).
 *   W1 a withdraw is routed by the sid it names, and only clears run state when
 *      that sid is the focused one.
 *
 * Mutations verified:
 *   MH1 restore the unconditional `pointer-events-auto` inner column   → H1
 *   MV1 drop `streamingTextRef.current = ''` from handleViewSession     → V1
 *   MV2 drop `cancelStreamFlush()` from handleViewSession              → V1
 *   MR1 read `msg.data?.stage` again                                   → R1
 *   MW1 call setTimeline before assigning the sid (no eventSidRef)     → W1
 *   MW2 clear run state unconditionally for any withdraw               → W1
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '..');
const read = (...parts: string[]) => fs.readFileSync(path.join(ROOT, ...parts), 'utf8');
const strip = (src: string) =>
  src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

const HUD = read('components', 'ai-chat', 'ChatScrollHud.tsx');
const PAGE = strip(read('components', 'AIChatPage.tsx'));
const WS = strip(read('hooks', 'useAgentWebSocket.ts'));

/** Slice from `open` to the first `close` after it (inclusive). */
const between = (src: string, open: string, close: string) => {
  const at = src.indexOf(open);
  if (at < 0) return '';
  const end = src.indexOf(close, at);
  return end < 0 ? src.slice(at, at + 2000) : src.slice(at, end + close.length);
};

const viewSessionBody = between(PAGE, 'const handleViewSession = async', 'await loadSessionTimelineFast(sessionId);');
const readyStageBody = between(WS, "onWs('agent_ready_stage'", 'setToolsStage(\'ready\');');
const withdrawBody = between(WS, "if (reason === 'withdraw') {", "if (!sid || !currentSessionIdRef.current");

describe('H1 — 隐形的滚动按钮不得吃点击', () => {
  it('the inner column is only hit-testable while the HUD is visible', () => {
    // The whole point: opacity 0 must also mean pointer-events none. A
    // hard-coded `pointer-events-auto` here overrides the parent's `none`.
    expect(HUD).not.toMatch(/className="pointer-events-auto flex flex-col gap-2"/);
    expect(HUD).toMatch(/active \? 'pointer-events-auto' : 'pointer-events-none'/);
  });

  it('the faded-out HUD is hidden from assistive tech too', () => {
    expect(HUD).toMatch(/aria-hidden=\{[!]active\}/);
  });

  it('the parent still opts out of hit-testing entirely', () => {
    expect(HUD).toMatch(/pointer-events-none absolute right-1 bottom-4 z-20/);
  });
});

describe('V1 — 切会话清掉聚焦面板的流式缓冲', () => {
  it('the pending 66ms flush is cancelled before the buffer is emptied', () => {
    const cancel = viewSessionBody.indexOf('cancelStreamFlush()');
    const clear = viewSessionBody.indexOf("streamingTextRef.current = ''");
    expect(cancel).toBeGreaterThan(-1);
    expect(clear).toBeGreaterThan(-1);
    // Cancel first: a timer that fires between the two would repaint the old text.
    expect(cancel).toBeLessThan(clear);
  });

  it('both the ref and the rendered state are cleared', () => {
    expect(viewSessionBody).toContain("streamingTextRef.current = ''");
    expect(viewSessionBody).toContain("setStreamingText('')");
  });

  it('per-session buckets are left alone — that session is still streaming', () => {
    expect(viewSessionBody).not.toMatch(/streamingTextBySessionRef\.current\s*=/);
    expect(viewSessionBody).not.toMatch(/setStreamingTextBySession\(\{\}\)|setStreamingTextBySession\(st\)/);
  });
});

describe('R1 — agent_ready_stage 的 payload 在 content 里', () => {
  it('reads content first, with data as a fallback', () => {
    expect(readyStageBody).toMatch(/\(msg as any\)\.content \?\? \(msg as any\)\.data/);
  });

  it('no longer reads data alone, which is what left toolsStage empty', () => {
    expect(readyStageBody).not.toMatch(/const stage = \(\(msg as any\)\.data\?\.stage\) \|\| '';/);
  });

  it('still maps both stages onto the banner state', () => {
    expect(readyStageBody).toContain("setToolsStage('loading')");
    expect(readyStageBody).toContain("setToolsStage('ready')");
  });
});

describe('W1 — withdraw 按它点名的会话路由', () => {
  it('routes through eventSidRef rather than the focused session', () => {
    // setTimeline mirrors into the rendered timeline whenever eventSidRef is
    // empty — which it is here, since this handler is not wrapped by onWs.
    expect(withdrawBody).toMatch(/eventSidRef\.current = withdrawSid;/);
    expect(withdrawBody).toMatch(/eventSidRef\.current = prevSid;/);
  });

  it('the sid is assigned before the timeline write, not after', () => {
    const assign = withdrawBody.indexOf('const withdrawSid =');
    const write = withdrawBody.indexOf('setTimeline(entries)');
    expect(assign).toBeGreaterThan(-1);
    expect(write).toBeGreaterThan(-1);
    expect(assign).toBeLessThan(write);
  });

  it('run state is only cleared for the pane that is showing it', () => {
    expect(withdrawBody).toMatch(/const affectsFocused = /);
    expect(withdrawBody).toMatch(/if \(affectsFocused\) \{/);
    // The four run-state resets must sit inside that guard.
    const guard = withdrawBody.indexOf('if (affectsFocused) {');
    for (const line of ['setIsStreaming(false)', 'setStreamingText(\'\')', "streamingTextRef.current = ''"]) {
      const at = withdrawBody.indexOf(line);
      expect(at).toBeGreaterThan(guard);
    }
  });

  it('the follow-up hydrate names the session instead of asking for /current', () => {
    expect(withdrawBody).toMatch(/scheduleCurrentSessionHydration\(120, withdrawSid\)/);
  });

  it('that session\'s stream bucket is dropped, so its tail cannot resurface', () => {
    expect(withdrawBody).toMatch(/delete st\[withdrawSid\]/);
  });
});
