import { describe, it, expect, beforeEach, vi } from 'vitest';
import {
  isWorkflowExpandLevel,
  readWorkflowExpandLevel,
  workflowExpandFlags,
  writeWorkflowExpandLevel,
  WORKFLOW_EXPAND_LEVEL_KEY,
} from './workflowExpandPref';

function mockLocalStorage() {
  const store = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => (store.has(k) ? store.get(k)! : null),
    setItem: (k: string, v: string) => {
      store.set(k, String(v));
    },
    removeItem: (k: string) => {
      store.delete(k);
    },
    clear: () => store.clear(),
  });
  return store;
}

describe('workflowExpandPref', () => {
  beforeEach(() => {
    mockLocalStorage();
    vi.stubGlobal('window', {
      dispatchEvent: () => true,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    });
  });

  it('maps progressive flags', () => {
    // plan + process output auto-open at every level; thinking joins at
    // "思考", tools only at "完整".
    expect(workflowExpandFlags('collapsed')).toEqual({
      thoughts: false,
      plan: true,
      process: true,
      tools: false,
      toolResults: false,
    });
    expect(workflowExpandFlags('thoughts')).toEqual({
      thoughts: true,
      plan: true,
      process: true,
      tools: false,
      toolResults: false,
    });
    expect(workflowExpandFlags('tools')).toEqual({
      thoughts: true,
      plan: true,
      process: true,
      tools: true,
      toolResults: false,
    });
    expect(workflowExpandFlags('full')).toEqual({
      thoughts: true,
      plan: true,
      process: true,
      tools: true,
      toolResults: true,
    });
  });

  it('the tools level is the ONLY level that opens tools but hides results', () => {
    const levels = ['collapsed', 'thoughts', 'tools', 'full'] as const;
    const middle = levels
      .map((l) => ({ level: l, ...workflowExpandFlags(l) }))
      .filter((f) => f.tools && !f.toolResults);
    expect(middle.map((m) => m.level)).toEqual(['tools']);
  });

  it('toolResults never exceeds tools (cannot show results on a folded tool)', () => {
    for (const l of ['collapsed', 'thoughts', 'tools', 'full'] as const) {
      const f = workflowExpandFlags(l);
      expect(f.toolResults && !f.tools).toBe(false);
    }
  });

  it('migrates legacy hide-workflow to collapsed', () => {
    localStorage.setItem('ai_chat_show_workflow', 'false');
    expect(readWorkflowExpandLevel()).toBe('collapsed');
  });

  it('defaults to thoughts when no keys', () => {
    expect(readWorkflowExpandLevel()).toBe('thoughts');
  });

  it('persists explicit level', () => {
    writeWorkflowExpandLevel('full');
    expect(localStorage.getItem(WORKFLOW_EXPAND_LEVEL_KEY)).toBe('full');
    expect(readWorkflowExpandLevel()).toBe('full');
    expect(isWorkflowExpandLevel('full')).toBe(true);
    expect(isWorkflowExpandLevel('tools')).toBe(true);
    expect(isWorkflowExpandLevel('nope')).toBe(false);
  });
});
