/**
 * Command receipts — a user-initiated command must either be confirmed by a
 * frame or be reported as failed.
 *
 * WHY THIS EXISTS
 * ---------------
 * The agent is allowed to answer a command with "nothing to do": `new_session`
 * reuses an empty draft and keeps the sid, a switch can land on the session you
 * are already on, a stop can hit a turn that had just finished. Those no-ops are
 * legal — and from the client they look exactly like a lost command, so the user
 * reads the result as "点了没反应". Repeat offenders: 「新建会话」 (empty-draft
 * reuse), 「切换会话」 (missing history file), 「停止」 (no live turn).
 *
 * The fix is not another special case per command; it is a receipt. Arm one when
 * the command goes out, declare which frames count as "it happened", and turn
 * silence into an explicit notice after a deadline. Any silent no-op — present or
 * future — then surfaces as "没有生效" instead of a dead button.
 *
 * Deliberately framework-free: the WS layer settles receipts from its single
 * message entry point, a React page registers the failure handler.
 */

export type CommandReceiptSpec = {
  /** Dedupe key: arming the same key replaces the previous receipt. */
  key: string;
  /** Operator-facing verb, e.g. 「新建会话」. */
  label: string;
  /** Any inbound frame with one of these types settles the receipt. */
  types: string[];
  /** Optional narrowing — e.g. only the *new* sid counts as success. */
  accept?: (type: string, msg: any) => boolean;
  /** Default 8000ms; rotation commands need more (the agent may be restarting). */
  timeoutMs?: number;
  /** Appended to the failure notice: what the operator can do about it. */
  hint?: string;
};

export type CommandReceiptFailure = {
  key: string;
  /** `agent-error` = the backend said no (its message is `hint`), not a timeout. */
  kind?: 'agent-error';
  label: string;
  hint: string;
  waitedMs: number;
};

const DEFAULT_TIMEOUT_MS = 8000;

type Pending = {
  spec: Required<Pick<CommandReceiptSpec, 'key' | 'label' | 'types'>> & CommandReceiptSpec;
  timer: ReturnType<typeof setTimeout>;
  armedAt: number;
};

const pending = new Map<string, Pending>();
let failureHandler: ((failure: CommandReceiptFailure) => void) | null = null;

/** The page registers how a failure should look; without one we only warn. */
export function setCommandReceiptFailureHandler(
  handler: ((failure: CommandReceiptFailure) => void) | null,
): void {
  failureHandler = handler;
}

function clearEntry(key: string): void {
  const entry = pending.get(key);
  if (!entry) return;
  clearTimeout(entry.timer);
  pending.delete(key);
}

/**
 * Arm a receipt. Returns a cancel function for the paths that know the command
 * never left (validation refused, socket down) — otherwise let it time out.
 */
export function armCommandReceipt(spec: CommandReceiptSpec): () => void {
  const timeoutMs = spec.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  clearEntry(spec.key);
  const armedAt = Date.now();
  const timer = setTimeout(() => {
    const entry = pending.get(spec.key);
    // A newer receipt under the same key supersedes this one.
    if (!entry || entry.armedAt !== armedAt) return;
    pending.delete(spec.key);
    const failure: CommandReceiptFailure = {
      key: spec.key,
      label: spec.label,
      hint: spec.hint || '',
      waitedMs: Math.round((Date.now() - armedAt) / 100) / 10,
    };
    if (failureHandler) failureHandler(failure);
    else console.warn('[commandReceipt] no confirmation:', failure);
  }, timeoutMs);
  pending.set(spec.key, { spec: { ...spec, timeoutMs }, timer, armedAt });
  return () => clearEntry(spec.key);
}

/** Called from the WS entry point for every inbound frame. */
export function settleCommandReceipts(type: string, msg: any): void {
  if (!pending.size || !type) return;
  for (const [key, entry] of [...pending.entries()]) {
    if (!entry.spec.types.includes(type)) continue;
    if (entry.spec.accept && !entry.spec.accept(type, msg)) continue;
    clearEntry(key);
  }
}

export function cancelCommandReceipt(key: string): void {
  clearEntry(key);
}

/** Drop everything — agent switch, socket teardown, page unload. */
export function clearCommandReceipts(): void {
  for (const key of [...pending.keys()]) clearEntry(key);
}

/**
 * Surface a backend `error` frame through the same channel as a timed-out
 * command. Before this, an `error` frame only reached the console: a command
 * that failed server-side (e.g. opening a session whose file is gone) looked
 * exactly like a no-op.
 */
export function notifyCommandFailure(hint: string): void {
  const text = String(hint || '').trim();
  if (!text) return;
  // The agent answered — whatever command was waiting for confirmation is
  // explained by this error, so it must not also fire a "no confirmation"
  // banner a few seconds later.
  clearCommandReceipts();
  const failure: CommandReceiptFailure = {
    key: 'agent-error',
    kind: 'agent-error',
    label: 'Agent error',
    hint: text.slice(0, 240),
    waitedMs: 0,
  };
  if (failureHandler) failureHandler(failure);
  else console.warn('[commandReceipt] agent error:', failure.hint);
}

/** Test/debug surface: what is still waiting for confirmation. */
export function pendingCommandReceiptKeys(): string[] {
  return [...pending.keys()];
}

/** Pull a session id out of any of the frame shapes the gateway forwards. */
export function frameSessionId(msg: any): string {
  if (!msg || typeof msg !== 'object') return '';
  const direct = String((msg as any).sid || '').trim();
  if (direct) return direct;
  const content = (msg as any).content;
  if (typeof content === 'string') return '';
  const bag = content ?? (msg as any).data;
  if (!bag || typeof bag !== 'object') return '';
  return String(bag.id || bag.session_id || bag.sid || '').trim();
}
