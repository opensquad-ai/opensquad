/**
 * Tool-action cards: classify a tool call, extract its navigable ids, and
 * wire the click through to the right content tab.
 *
 * The point of this feature (2026-11-07): a scheduled / parallel / file-edit
 * tool call in the workflow stream is not just text — clicking it must open
 * the page behind it, e.g. the conversation produced by a scheduled run.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

import {
  classifyToolAction,
  extractToolAction,
  openToolTarget,
  OPEN_TOOL_TARGET_EVENT,
  SELECT_SCHEDULED_TASK_EVENT,
  PENDING_SCHEDULED_KEY,
} from './toolActionCard';

const read = (rel: string) =>
  fs.readFileSync(path.resolve(__dirname, '..', rel), 'utf8');

afterEach(() => vi.unstubAllGlobals());

describe('tool classification', () => {
  it('R1 recognised namespaces and bare names', () => {
    expect(classifyToolAction('scheduled_tasks__run_task_now')).toBe('scheduled');
    expect(classifyToolAction('scheduled_tasks.create_task')).toBe('scheduled');
    expect(classifyToolAction('run_task_now')).toBe('scheduled');
    expect(classifyToolAction('delegate_task__delegate_task_submit')).toBe('parallel');
    expect(classifyToolAction('delegate_task_submit')).toBe('parallel');
    expect(classifyToolAction('filesystem__replace_in_file')).toBe('file-edit');
    expect(classifyToolAction('write_file')).toBe('file-edit');
    expect(classifyToolAction('ctx__recall_context')).toBe('context');
  });

  it('R2 unrelated tools get no card', () => {
    expect(classifyToolAction('filesystem__read_file')).toBeNull();
    expect(classifyToolAction('im__send_message')).toBeNull();
    expect(classifyToolAction('')).toBeNull();
  });
});

describe('target extraction', () => {
  it('R3 a scheduled run with a bound session opens the conversation directly', () => {
    const action = extractToolAction(
      'scheduled_tasks__run_task_now',
      { task_id: 'task-1' },
      JSON.stringify({
        status: 'success',
        task: { id: 'exec-9', name: '美术资产巡检', session_id: '20261107_090000_abcd' },
      }),
    );
    expect(action).not.toBeNull();
    expect(action?.taskId).toBe('task-1');
    expect(action?.execId).toBe('exec-9');
    expect(action?.sessionId).toBe('20261107_090000_abcd');
    expect(action?.primaryTarget).toBe('session');
  });

  it('R4 a freshly triggered task falls back to the tasks page', () => {
    const action = extractToolAction(
      'scheduled_tasks__create_task',
      { name: '每日巡检' },
      JSON.stringify({ status: 'success', task: { id: 'task-42', name: '每日巡检' } }),
    );
    expect(action?.label).toBe('每日巡检');
    expect(action?.taskId).toBe('task-42');
    expect(action?.primaryTarget).toBe('scheduled-tasks');
  });

  it('R5 a parallel job with a sid opens that session', () => {
    const action = extractToolAction(
      'delegate_task__delegate_task_submit',
      { task: 'QA 夹具' },
      JSON.stringify({ job_id: 'job-7', sid: 'sess-parent' }),
    );
    expect(action?.jobId).toBe('job-7');
    expect(action?.primaryTarget).toBe('session');
  });

  it('R6 a file edit exposes the path for the file tab', () => {
    const action = extractToolAction(
      'filesystem__replace_in_file',
      { path: 'src/game/art.gd', description: '描边上色' },
      '3 replacements',
    );
    expect(action?.filePath).toBe('src/game/art.gd');
    expect(action?.label).toBe('描边上色');
    expect(action?.primaryTarget).toBe('file');
  });

  it('R7 plain-text or malformed results do not break extraction', () => {
    expect(extractToolAction('scheduled_tasks__list_tasks', {}, 'ok')?.kind).toBe('scheduled');
    expect(extractToolAction('scheduled_tasks__list_tasks', {}, '{broken')?.primaryTarget).toBe(
      'scheduled-tasks',
    );
  });
});

describe('navigation event', () => {
  it('R8 opens a session tab with the sid', () => {
    const dispatched: Array<{ name: string; detail: unknown }> = [];
    vi.stubGlobal('window', {
      dispatchEvent: (e: CustomEvent) => dispatched.push({ name: e.type, detail: e.detail }),
      sessionStorage: { setItem: () => {}, removeItem: () => {} },
    });
    openToolTarget({ target: 'session', sessionId: 'sess-1', kind: 'scheduled' });

    expect(dispatched).toHaveLength(1);
    expect(dispatched[0].name).toBe(OPEN_TOOL_TARGET_EVENT);
    expect((dispatched[0].detail as { target: string }).target).toBe('session');
  });

  it('R9 a scheduled selection also parks it for a tab that mounts later', () => {
    const dispatched: string[] = [];
    const parked: Record<string, string> = {};
    vi.stubGlobal('window', {
      dispatchEvent: (e: CustomEvent) => dispatched.push(e.type),
      sessionStorage: {
        setItem: (k: string, v: string) => { parked[k] = v; },
        removeItem: () => {},
      },
    });
    openToolTarget({ target: 'scheduled-tasks', taskId: 'task-1', execId: '' });

    expect(dispatched).toEqual([OPEN_TOOL_TARGET_EVENT, SELECT_SCHEDULED_TASK_EVENT]);
    expect(JSON.parse(parked[PENDING_SCHEDULED_KEY])).toEqual({ taskId: 'task-1', execId: '' });
  });
});

describe('wiring (source-level guards)', () => {
  it('R10 the workflow row renders the card', () => {
    const src = read('components/ai-chat/SoloActivityRow.tsx');
    expect(src).toContain('<ToolActionCardForLine line={line} />');
    expect(src).toContain("extractToolAction(");
  });

  it('R11 AIChatPage listens and maps every target to a content tab', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).toContain('OPEN_TOOL_TARGET_EVENT');
    for (const kind of ["kind: 'session'", "kind: 'scheduled-tasks'", "kind: 'tasks'", "kind: 'file'"]) {
      expect(src, `missing ${kind}`).toContain(kind);
    }
    // A [] deps array would capture a stale workspace / pane.
    expect(src).toMatch(
      /onOpenToolTarget as EventListener\);\s*return \(\) => window\.removeEventListener\(OPEN_TOOL_TARGET_EVENT[\s\S]{0,400}?\[agentId, activeWorkspace/,
    );
  });

  it('R12 the tasks page consumes the selection and opens the run conversation', () => {
    const src = read('components/ai-chat/ScheduledTasksPage.tsx');
    expect(src).toContain('SELECT_SCHEDULED_TASK_EVENT');
    expect(src).toContain('PENDING_SCHEDULED_KEY');
    expect(src).toContain('setSelExecId(match.id)');
    // Bind the selection to the execution sub-view: a bare
    // `setSub('execution')` also exists in onOpenRun and would pass alone.
    expect(src).toMatch(
      /setSelExecId\(match\.id\);[\s\S]{0,220}?setSub\('execution'\)/,
    );
  });

  it('R13 no locale files were touched by this feature', () => {
    // Card labels use t(..., { defaultValue }) so shared locale files stay
    // untouched — they are edited by other sessions.
    const card = read('components/ai-chat/ToolActionCard.tsx');
    expect(card).toContain('defaultValue');
    expect(card).not.toContain("from '../../locales");
  });
});
