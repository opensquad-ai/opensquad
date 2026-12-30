import type { CollabBoardItem } from '../services/api';
import { parseTaskSteps, resolveWorkerId, type ParsedStep } from './taskSteps';

export const stages = ['pending', 'doing', 'blocked', 'done'] as const;
export type Stage = typeof stages[number];

function leaves(steps: ParsedStep[]): ParsedStep[] {
  return steps.flatMap(step => step.children?.length ? leaves(step.children) : [step]);
}

/** Count work items separately from their leaf steps. Ignore stale percentage estimates. */
export function assignmentProgress(item: CollabBoardItem, t: Parameters<typeof parseTaskSteps>[1]) {
  const steps = parseTaskSteps(item, t);
  const units = leaves(steps);
  const done = units.filter(step => step.status === 'done').length;
  const blocker = units.find(step => step.status === 'blocked') ?? steps.find(step => step.status === 'blocked');
  const current = blocker ?? units.find(step => step.status === 'doing') ?? units.find(step => step.status !== 'done');
  let stage: Stage = 'pending';
  if (blocker || item.status === 'blocked' || item.status === 'failed') stage = 'blocked';
  else if (units.length ? done === units.length : item.status === 'done') stage = 'done';
  else if (done || item.status === 'doing' || current?.status === 'doing') stage = 'doing';
  return { item, worker: resolveWorkerId(item), steps, stage, total: units.length, done, current };
}

export type Assignment = ReturnType<typeof assignmentProgress>;
