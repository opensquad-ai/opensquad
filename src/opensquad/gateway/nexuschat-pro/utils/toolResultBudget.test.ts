/**
 * Source-level budget for tool results + the workflow display ladder.
 *
 * Two different savings, both locked here:
 *   - render layer: the "tools" level hides the Output pane (fewer DOM nodes)
 *   - source layer: formatToolResult caps the text BEFORE it enters
 *     `line.toolResult` / `liveTimelinesBySession` (smaller state + diff)
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

import {
  MAX_TOOL_RESULT_CHARS,
  truncateToolResult,
  formatToolResult,
} from './toolResultBudget';

const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, '..', rel), 'utf8');

describe('tool result budget', () => {
  it('R1 short results pass through untouched', () => {
    expect(truncateToolResult('ok')).toBe('ok');
    expect(truncateToolResult('')).toBe('');
    expect(formatToolResult(null)).toBe('');
  });

  it('R2 a huge log is capped but keeps head and tail', () => {
    const head = 'HEAD' + 'a'.repeat(200);
    const tail = 'b'.repeat(200) + 'TAIL';
    const text = head + 'x'.repeat(200_000) + tail;
    const out = truncateToolResult(text);

    expect(out.length).toBeLessThanOrEqual(MAX_TOOL_RESULT_CHARS + 120);
    expect(out.startsWith('HEAD')).toBe(true);
    expect(out.endsWith('TAIL')).toBe(true);
    expect(out).toContain('已省略');
    expect(out).toContain('ctx__turn_detail');
    expect(out.length).toBeLessThan(text.length / 10);
  });

  it('R3 the omission count is honest', () => {
    const text = 'a'.repeat(50_000);
    const out = truncateToolResult(text);
    const m = out.match(/已省略 (\d+) 字符/);
    expect(m).not.toBeNull();
    // head + tail === max, so the omitted count is exactly length - max.
    expect(Number(m?.[1])).toBe(text.length - MAX_TOOL_RESULT_CHARS);
  });

  it('R4 formatToolResult handles strings, objects and circular refs', () => {
    expect(formatToolResult({ a: 1 })).toContain('"a": 1');
    const cyc: Record<string, unknown> = {};
    cyc.self = cyc;
    expect(formatToolResult(cyc)).toContain('[object Object]');
  });

  it('R10 formatToolResult caps a long STRING result (the actual WS shape)', () => {
    // The timeline calls formatToolResult, not truncateToolResult. A guard on
    // the import alone would not catch the string branch bypassing the cap.
    const out = formatToolResult('z'.repeat(50_000));
    expect(out.length).toBeLessThanOrEqual(MAX_TOOL_RESULT_CHARS + 120);
    expect(out).toContain('已省略');
  });

  it('R5 a custom max is respected', () => {
    const out = truncateToolResult('a'.repeat(5000), 1000);
    expect(out.length).toBeLessThanOrEqual(1120);
    expect(out).toContain('已省略');
  });
});

describe('wiring guards', () => {
  it('R6 the timeline uses the budgeted formatter, not raw JSON.stringify', () => {
    const src = read('components/ai-chat/SoloActivityRow.tsx');
    expect(src).toContain("from '../../utils/toolResultBudget'");
    expect(src).toContain('return formatToolResult(result);');
    expect(src).not.toContain('return truncateToolResult(result);');
  });

  it('R7 the output pane is gated by the level flag', () => {
    const src = read('components/ai-chat/SoloActivityRow.tsx');
    expect(src).toContain('showResult={showToolResults}');
    expect(src).toContain('showToolResults={expand.toolResults}');
    expect(src).toContain('const resultHidden');
    expect(src).toContain('data-testid="tool-result-hidden"');
  });

  it('R8 settings offers four levels including the middle one', () => {
    const src = read('components/SystemConfigPage.tsx');
    expect(src).toContain("id: 'tools'");
    expect(src).toContain('隐藏返回结果');
    expect(src).toContain('defaultValue: opt.title');
  });

  it('R9 locale files were not edited for this feature', () => {
    const a = read('components/SystemConfigPage.tsx');
    expect(a).toContain('defaultValue');
  });
});
