import { useEffect, useState } from 'react';

/** Progressive auto-expand for workflow folds (thought / plan / tool). */
export type WorkflowExpandLevel = 'collapsed' | 'thoughts' | 'tools' | 'full';

export const WORKFLOW_EXPAND_LEVEL_KEY = 'ai_chat_workflow_expand_level';
export const WORKFLOW_EXPAND_LEVEL_EVENT = 'opensquad-workflow-expand-level';

const LEGACY_SHOW_WORKFLOW_KEY = 'ai_chat_show_workflow';

const LEVELS: readonly WorkflowExpandLevel[] = ['collapsed', 'thoughts', 'tools', 'full'];

export function isWorkflowExpandLevel(v: unknown): v is WorkflowExpandLevel {
  return typeof v === 'string' && (LEVELS as readonly string[]).includes(v);
}

/**
 * Map level → which fold kinds auto-open (user toggles always win).
 *
 * 精简 (collapsed): plan + 过程输出 open; thoughts and tools stay folded.
 * 思考 (thoughts): the above plus deep-thinking.
 * 工具调用 (tools): tools unfold — name and INPUT are visible, but the tool
 *                  RESULT is not. This mirrors the backend depth ladder
 *                  (depth 2 = names, depth 3 = results).
 * 完整 (full): everything, tool results included.
 *
 * ``toolResults`` is the only switch that hides content rather than a fold,
 * so a user who wants to see WHAT the agent did without a wall of stdout has
 * a real middle option.
 */
export function workflowExpandFlags(level: WorkflowExpandLevel): {
  thoughts: boolean;
  plan: boolean;
  process: boolean;
  tools: boolean;
  toolResults: boolean;
} {
  switch (level) {
    case 'full':
      return { thoughts: true, plan: true, process: true, tools: true, toolResults: true };
    case 'tools':
      return { thoughts: true, plan: true, process: true, tools: true, toolResults: false };
    case 'thoughts':
      return { thoughts: true, plan: true, process: true, tools: false, toolResults: false };
    default:
      return { thoughts: false, plan: true, process: true, tools: false, toolResults: false };
  }
}

function migrateFromLegacy(): WorkflowExpandLevel {
  try {
    const legacy = localStorage.getItem(LEGACY_SHOW_WORKFLOW_KEY);
    // Classic "hide workflow" → fully collapsed defaults.
    if (legacy === 'false') return 'collapsed';
  } catch {
    /* ignore */
  }
  // Former lightbulb-on expanded thoughts but not tools.
  return 'thoughts';
}

export function readWorkflowExpandLevel(): WorkflowExpandLevel {
  try {
    const raw = localStorage.getItem(WORKFLOW_EXPAND_LEVEL_KEY);
    if (isWorkflowExpandLevel(raw)) return raw;
  } catch {
    /* ignore */
  }
  return migrateFromLegacy();
}

export function writeWorkflowExpandLevel(level: WorkflowExpandLevel): void {
  try {
    localStorage.setItem(WORKFLOW_EXPAND_LEVEL_KEY, level);
  } catch {
    /* ignore */
  }
  try {
    window.dispatchEvent(
      new CustomEvent(WORKFLOW_EXPAND_LEVEL_EVENT, { detail: level }),
    );
  } catch {
    /* ignore */
  }
}

/** Live preference for chat UI + settings panel. */
export function useWorkflowExpandLevel(): [
  WorkflowExpandLevel,
  (level: WorkflowExpandLevel) => void,
] {
  const [level, setLevel] = useState<WorkflowExpandLevel>(() => readWorkflowExpandLevel());

  useEffect(() => {
    const sync = () => setLevel(readWorkflowExpandLevel());
    const onCustom = (e: Event) => {
      const detail = (e as CustomEvent).detail;
      if (isWorkflowExpandLevel(detail)) setLevel(detail);
      else sync();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === WORKFLOW_EXPAND_LEVEL_KEY || e.key === LEGACY_SHOW_WORKFLOW_KEY) sync();
    };
    window.addEventListener(WORKFLOW_EXPAND_LEVEL_EVENT, onCustom);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(WORKFLOW_EXPAND_LEVEL_EVENT, onCustom);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  const setPersisted = (next: WorkflowExpandLevel) => {
    setLevel(next);
    writeWorkflowExpandLevel(next);
  };

  return [level, setPersisted];
}
