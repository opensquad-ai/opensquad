// @vitest-environment jsdom
/**
 * The tool Output pane used to print the model-facing result verbatim. The
 * runner renders dict results with Python's `str()` (`format_result_for_llm`),
 * so `content: '95: a\n96: b'` reached the UI as the two characters `\n` and
 * the whole result collapsed into one endless line. Display now decodes those
 * escapes; the data itself (and the failure heuristics built on it) is untouched.
 */
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { SoloActivityRow, decodeResultEscapes } from './SoloActivityRow';
import type { WorkflowBlock } from '../../utils/aiChatTimeline';
import '../../i18n';

describe('decodeResultEscapes — display-only decoding of tool output', () => {
  it('turns Python-repr newlines into real line breaks', () => {
    const raw = String.raw`{'status': 'success', 'content': '95: a\n96: b'}`;
    expect(decodeResultEscapes(raw)).toBe("{'status': 'success', 'content': '95: a\n96: b'}");
  });

  it('keeps an escaped backslash before n (literal \\n in the tool content)', () => {
    const raw = String.raw`{'pattern': '\\n'}`;
    expect(decodeResultEscapes(raw)).toBe(String.raw`{'pattern': '\n'}`);
    expect(decodeResultEscapes(raw)).not.toContain('\n');
  });

  it('decodes a repr-escaped Windows path without inventing a line break', () => {
    const raw = String.raw`{'cwd': 'c:\\projects\\demo\\work'}`;
    expect(decodeResultEscapes(raw)).toBe(String.raw`{'cwd': 'c:\projects\demo\work'}`);
  });

  it('decodes \\r, \\t, quotes and unicode escapes', () => {
    const raw = String.raw`a\tb\r\nc\u2002d\'e`;
    expect(decodeResultEscapes(raw)).toBe("a\tb\r\nc\u2002d'e");
  });

  it('leaves unknown escapes (regex \\d, \\w) intact', () => {
    expect(decodeResultEscapes(String.raw`\d+\w?`)).toBe(String.raw`\d+\w?`);
  });
});

describe('SoloActivityRow — Output pane renders the decoded text', () => {
  it('shows real line breaks instead of literal \\n', () => {
    const block: WorkflowBlock = {
      events: [
        {
          _uid: 'c1',
          type: 'tool_call',
          content: { name: 'websearch__search', call_id: 'call-1', args: {} },
          result: String.raw`{'status': 'success', 'content': '95: a\n96: b'}`,
          resultStatus: 'success',
          timestamp: 1_700_000_000_000,
        },
      ],
      status: null,
      completed: false,
      started_ms: 1_700_000_000_000,
    };
    const html = renderToStaticMarkup(
      React.createElement(SoloActivityRow, {
        block,
        uiMode: 'classic',
        embedVisualizations: false,
        turnDelivered: false,
        expandLevel: 'full',
      }),
    );
    expect(html).toContain('95: a\n96: b');
    expect(html).not.toContain(String.raw`95: a\n96: b`);
  });
});
