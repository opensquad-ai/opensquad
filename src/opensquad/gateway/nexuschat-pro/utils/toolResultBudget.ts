/**
 * Budget for tool results BEFORE they enter the timeline / React state.
 *
 * Hiding a result in the render layer saves DOM nodes, but the full text is
 * still transferred over WS, parsed, and held in `liveTimelinesBySession`.
 * That is the real cost when a single command emits a 200KB log. Truncating
 * at the source shrinks the state, the diff, and the DOM at once.
 *
 * Head is kept because errors usually start there; tail is kept because the
 * exit status / summary usually ends there. The complete output remains in the
 * on-disk session record, reachable through ctx__turn_detail.
 */

export const MAX_TOOL_RESULT_CHARS = 12_000;
export const RESULT_HEAD_CHARS = 9_000;
export const RESULT_TAIL_CHARS = 2_000;

export function truncateToolResult(text: string, max = MAX_TOOL_RESULT_CHARS): string {
  if (!text || text.length <= max) return text;
  const head = Math.max(0, Math.min(RESULT_HEAD_CHARS, max - RESULT_TAIL_CHARS));
  const tail = Math.max(0, max - head);
  const omitted = text.length - head - tail;
  const marker = `\n\n… 已省略 ${omitted} 字符（完整输出保留在会话记录中，可用 ctx__turn_detail 查询）…\n\n`;
  return text.slice(0, head) + marker + (tail ? text.slice(-tail) : '');
}

export function formatToolResult(result: unknown, max = MAX_TOOL_RESULT_CHARS): string {
  if (result == null) return '';
  if (typeof result === 'string') return truncateToolResult(result, max);
  try {
    return truncateToolResult(JSON.stringify(result, null, 2), max);
  } catch {
    return truncateToolResult(String(result), max);
  }
}
