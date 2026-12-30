/**
 * Tool-call markup must never reach the chat bubble as plain text.
 *
 * Reported 2026-10-31: a turn ended with the bare tag
 * `<filesystem__replace_in_file>` sitting in the conversation — the tool call
 * had run (the summary said 「编辑 16 个文件」), but the markup the model
 * echoed into the assistant body was rendered verbatim.
 *
 * The stripper only knew the DOTTED spelling (`<system.run_session_job>`);
 * this codebase names its tools `{namespace}__{function}`
 * (opensquad/registry.py), so every own-format tag leaked through. The list of
 * namespaces was hard-coded, which also meant every tool added later leaked
 * until someone remembered to extend it.
 */
import { describe, expect, it } from 'vitest';

import { composeAssistantDisplayContent } from './aiChatTimeline';

describe('leaked tool markup', () => {
  it('R1 the project own tool-name spelling is stripped', () => {
    // The exact shape from the report.
    expect(composeAssistantDisplayContent('<filesystem__replace_in_file>')).toBe('');
    expect(composeAssistantDisplayContent('前面的话\n<filesystem__replace_in_file>\n后面的话')).toBe(
      '前面的话\n后面的话',
    );
  });

  it('R2 a paired own-format tag is stripped with its body', () => {
    const text = [
      '<filesystem__replace_in_file>',
      'path=src/game.gd',
      'content=...',
      '</filesystem__replace_in_file>',
      'done',
    ].join('\n');
    const out = composeAssistantDisplayContent(text);
    expect(out).not.toContain('filesystem__replace_in_file');
    expect(out).not.toContain('src/game.gd');
    expect(out).toContain('done');
  });

  it('R3 any namespace works — no hard-coded list to extend', () => {
    for (const name of [
      'long_memory__remember',
      'memory__recall',
      'websearch__query',
      'some_new_tool__do_thing',
    ]) {
      expect(composeAssistantDisplayContent(`<${name}>`), name).toBe('');
    }
  });

  it('R4 the dotted spelling still works', () => {
    expect(composeAssistantDisplayContent('<system.run_session_job>ls</system.run_session_job>')).toBe('');
  });

  it('R5 ordinary prose is untouched', () => {
    // Double underscores in prose are common; only the TAG form is markup.
    expect(composeAssistantDisplayContent('变量名是 snake__case 这样的写法')).toBe(
      '变量名是 snake__case 这样的写法',
    );
    expect(composeAssistantDisplayContent('a < b and c > d')).toBe('a < b and c > d');
  });
});
