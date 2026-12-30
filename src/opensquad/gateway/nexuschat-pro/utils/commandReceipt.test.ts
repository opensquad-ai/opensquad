import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  armCommandReceipt,
  clearCommandReceipts,
  frameSessionId,
  notifyCommandFailure,
  pendingCommandReceiptKeys,
  setCommandReceiptFailureHandler,
  settleCommandReceipts,
  type CommandReceiptFailure,
} from './commandReceipt';

/**
 * Command receipts — the "点了没反应" guard.
 *
 * A command the agent answers with a no-op (empty-draft reuse, a switch to the
 * session you are on) is legal but indistinguishable from a lost command. The
 * receipt turns silence into a notice; these tests pin that contract.
 */
describe('command receipts', () => {
  let failures: CommandReceiptFailure[] = [];

  beforeEach(() => {
    vi.useFakeTimers();
    failures = [];
    setCommandReceiptFailureHandler((f) => failures.push(f));
    clearCommandReceipts();
  });

  afterEach(() => {
    clearCommandReceipts();
    setCommandReceiptFailureHandler(null);
    vi.useRealTimers();
  });

  it('R1 — silence past the deadline becomes one failure, not zero and not three', () => {
    armCommandReceipt({
      key: 'rotate-session',
      label: '新建会话',
      types: ['current_session'],
      timeoutMs: 5000,
      hint: 'Agent 可能离线',
    });
    vi.advanceTimersByTime(4999);
    expect(failures, 'fired before the deadline').toHaveLength(0);
    vi.advanceTimersByTime(1);
    expect(failures).toHaveLength(1);
    expect(failures[0]).toMatchObject({ key: 'rotate-session', label: '新建会话', hint: 'Agent 可能离线' });
    expect(failures[0].waitedMs).toBeGreaterThanOrEqual(5);
    // A fired receipt is gone — no second notice on a later tick.
    vi.advanceTimersByTime(60_000);
    expect(failures).toHaveLength(1);
    expect(pendingCommandReceiptKeys()).toEqual([]);
  });

  it('R2 — a confirming frame settles it and cancels the timer', () => {
    armCommandReceipt({ key: 'rotate-session', label: '新建会话', types: ['current_session'] });
    settleCommandReceipts('current_session', { sid: 'abc' });
    vi.advanceTimersByTime(60_000);
    expect(failures).toHaveLength(0);
    expect(pendingCommandReceiptKeys()).toEqual([]);
  });

  it('R3 — an unrelated frame does not settle, and accept() can veto a matching type', () => {
    armCommandReceipt({
      key: 'switch-session',
      label: '切换会话',
      types: ['current_session'],
      // Only the target sid counts — an unrelated rotation must not look like success.
      accept: (_t, msg) => frameSessionId(msg) === 'target',
    });
    settleCommandReceipts('session_list', {});
    settleCommandReceipts('current_session', { sid: 'other' });
    expect(pendingCommandReceiptKeys(), 'vetoed frame settled the receipt').toEqual(['switch-session']);
    vi.advanceTimersByTime(8000);
    expect(failures).toHaveLength(1);
  });

  it('R4 — re-arming the same key supersedes the older receipt', () => {
    armCommandReceipt({ key: 'rotate-session', label: '新建会话', types: ['current_session'], timeoutMs: 5000 });
    vi.advanceTimersByTime(4000);
    armCommandReceipt({ key: 'rotate-session', label: '新建会话', types: ['current_session'], timeoutMs: 5000 });
    vi.advanceTimersByTime(2000); // the first timer's deadline has passed
    expect(failures, 'the superseded timer fired').toHaveLength(0);
    vi.advanceTimersByTime(3000);
    expect(failures).toHaveLength(1);
  });

  it('R5 — the cancel handle and clearCommandReceipts both stop the timer', () => {
    const cancel = armCommandReceipt({ key: 'a', label: 'A', types: ['current_session'], timeoutMs: 1000 });
    cancel();
    armCommandReceipt({ key: 'b', label: 'B', types: ['current_session'], timeoutMs: 1000 });
    clearCommandReceipts();
    vi.advanceTimersByTime(10_000);
    expect(failures).toHaveLength(0);
    expect(pendingCommandReceiptKeys()).toEqual([]);
  });

  it('R6 — an agent error is surfaced as a failure and supersedes pending receipts', () => {
    armCommandReceipt({ key: 'switch-session', label: '切换会话', types: ['current_session'], timeoutMs: 5000 });
    notifyCommandFailure('无法打开会话 20261030_123456_abcd：文件不存在或已损坏');
    expect(failures).toHaveLength(1);
    expect(failures[0]).toMatchObject({ kind: 'agent-error' });
    expect(failures[0].hint).toContain('文件不存在');
    // The error explains the command; a second "no confirmation" banner would be noise.
    expect(pendingCommandReceiptKeys()).toEqual([]);
    vi.advanceTimersByTime(30_000);
    expect(failures).toHaveLength(1);
  });

  it('R7 — frameSessionId reads every shape the gateway forwards', () => {
    expect(frameSessionId({ sid: 'top' })).toBe('top');
    expect(frameSessionId({ content: { id: 'nested' } })).toBe('nested');
    expect(frameSessionId({ content: { session_id: 'snake' } })).toBe('snake');
    expect(frameSessionId({ data: { sid: 'in-data' } })).toBe('in-data');
    expect(frameSessionId({ content: 'plain text' })).toBe('');
    expect(frameSessionId(null)).toBe('');
  });
});
