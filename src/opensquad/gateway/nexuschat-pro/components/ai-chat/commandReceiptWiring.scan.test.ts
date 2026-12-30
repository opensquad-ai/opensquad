// @vitest-environment node
/**
 * Static guard: every command that can be silently ignored carries a receipt.
 *
 * WHY THIS EXISTS
 * ---------------
 * Reported repeatedly as "点了没反应": 「新建会话」 (the agent reuses an empty
 * draft and keeps the sid), 「切换会话」 (the target history file is gone), an
 * agent-side failure (only reached the console). All three are legal no-ops or
 * errors that the UI used to swallow. The receipts in utils/commandReceipt turn
 * silence into a notice; this file makes sure the wiring that feeds them cannot
 * drift away.
 *
 * WHAT THIS FILE LOCKS
 * --------------------
 *   R1  the WS layer settles receipts from its single message entry point, and
 *       does it BEFORE the session filter (a frame for another pane still proves
 *       the command landed)
 *   R2  the rotation commands arm a receipt and the page can render the failure
 *   R3  an agent `error` frame is surfaced, not just logged
 *   R4  the runner no longer returns silently when a history file cannot open
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(__dirname, '../..');
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const WS = read(path.join('services', 'aiWebSocket.ts'));
const PAGE = read('components/AIChatPage.tsx');
const HOOK = read(path.join('hooks', 'useAgentWebSocket.ts'));
const RUNNER = read(path.join('..', '..', '..', 'opensquad', 'runner.py'));

describe('command receipt wiring', () => {
  it('R1: the WS entry point settles receipts before any session filtering', () => {
    expect(WS, 'the WS layer stopped settling receipts').toContain(
      'settleCommandReceipts(msg.type, msg);',
    );
    const settleAt = WS.indexOf('settleCommandReceipts(msg.type, msg);');
    const filterAt = WS.indexOf('---- Session-scoped filtering ----');
    expect(filterAt, 'the filter marker changed — re-anchor R1').toBeGreaterThan(-1);
    expect(
      settleAt < filterAt,
      'receipts are settled after the filter, so a frame for another pane looks like silence',
    ).toBe(true);
  });

  it('R2: rotation commands arm a receipt and the failure can be rendered', () => {
    for (const key of ["key: 'rotate-session'", "key: 'switch-session'"]) {
      expect(PAGE, `${key} no longer arms a receipt`).toContain(key);
    }
    expect(PAGE, 'the page stopped registering the failure handler').toContain(
      'setCommandReceiptFailureHandler(',
    );
    expect(PAGE, 'the failure notice is not rendered').toContain(
      'data-testid="command-failure-banner"',
    );
    // Arm before dispatch: a receipt armed after the send races the frame.
    const armAt = PAGE.indexOf("key: 'rotate-session'");
    const sendAt = PAGE.indexOf('wsServiceRef.current?.abandonCurrent();', armAt - 2000);
    expect(armAt, 'the rotation receipt is gone').toBeGreaterThan(-1);
    expect(sendAt, 'the rotation send moved — re-anchor R2').toBeGreaterThan(-1);
    expect(armAt < sendAt, 'the receipt is armed after the command went out').toBe(true);
  });

  it('R3: an agent error frame is surfaced through the same channel', () => {
    expect(HOOK, 'the agent error is back to console-only').toContain(
      'notifyCommandFailure(message);',
    );
  });

  it('R4: the runner reports unreadable history instead of returning quietly', () => {
    // Both silent paths: `__LOAD_SESSION__` and `__SWITCH_AND_REPLY__`.
    const reports = RUNNER.match(/无法打开会话/g) || [];
    expect(reports.length, 'one of the two switch paths is silent again').toBeGreaterThanOrEqual(2);
  });
});
