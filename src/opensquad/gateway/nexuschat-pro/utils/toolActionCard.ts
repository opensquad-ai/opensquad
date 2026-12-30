/**
 * Turn a tool invocation in the workflow stream into a NAVIGABLE action.
 *
 * A plain tool row shows args + result. But some tools create / drive things
 * that live in their own page — a scheduled task, a parallel sub-agent job, an
 * edited file. For those, the workflow row carries a dedicated card whose
 * click opens the right content tab, so the operator can jump straight to
 * e.g. the conversation produced by a scheduled execution.
 *
 * Pure module: classification + target extraction + event dispatch. No React,
 * so it is cheap to test and cannot pull the timeline into a render cycle.
 */

export type ToolActionKind = 'scheduled' | 'parallel' | 'file-edit' | 'context';

export type ToolTarget =
  | 'session'
  | 'scheduled-tasks'
  | 'tasks'
  | 'file';

export interface ToolAction {
  kind: ToolActionKind;
  /** Tool function name, with or without the namespace. */
  toolName: string;
  /** Short human label for the card (task name, file path, job label...). */
  label: string;
  taskId: string;
  execId: string;
  sessionId: string;
  jobId: string;
  filePath: string;
  /** Best destination available from the data we have. */
  primaryTarget: ToolTarget | null;
}

export interface OpenToolTargetDetail {
  target: ToolTarget;
  agentId?: string;
  sessionId?: string;
  taskId?: string;
  execId?: string;
  jobId?: string;
  filePath?: string;
  kind?: ToolActionKind;
}

export const OPEN_TOOL_TARGET_EVENT = 'opensquad-open-tool-target';
export const SELECT_SCHEDULED_TASK_EVENT = 'opensquad-select-scheduled-task';
/** The tasks tab may mount AFTER the click, so the selection also waits here. */
export const PENDING_SCHEDULED_KEY = 'opensquad:pending-scheduled-task';

const SCHEDULED_FNS = new Set([
  'create_task',
  'list_tasks',
  'update_task',
  'delete_task',
  'set_task_enabled',
  'run_task_now',
]);
const PARALLEL_FNS = new Set([
  'delegate_task',
  'delegate_task_submit',
  'delegate_task_result',
  'delegate_task_list',
]);
const FILE_EDIT_RE =
  /(^|__|\.)(replace_in_file|write_file|create_file|edit_file|append_file|delete_file|multi_edit|apply_patch|patch_file)$/i;

/** Strip the ``namespace__`` / ``namespace.`` prefix. */
export function bareToolName(name: string): string {
  const raw = String(name || '').trim();
  const ns = raw.split(/__|\./).pop() || raw;
  return ns;
}

export function classifyToolAction(toolName: string): ToolActionKind | null {
  const raw = String(toolName || '').trim();
  if (!raw) return null;
  const ns = raw.includes('__') ? raw.split('__')[0] : raw.includes('.') ? raw.split('.')[0] : '';
  const fn = bareToolName(raw);

  if (ns === 'scheduled_tasks' || SCHEDULED_FNS.has(fn)) return 'scheduled';
  if (ns === 'delegate_task' || PARALLEL_FNS.has(fn)) return 'parallel';
  if (ns === 'ctx') return 'context';
  if (FILE_EDIT_RE.test(raw) || FILE_EDIT_RE.test(fn)) return 'file-edit';
  return null;
}

/** Tool results arrive as a display string that is often JSON. */
function parseResultObject(result: unknown): Record<string, unknown> {
  if (result && typeof result === 'object') return result as Record<string, unknown>;
  const text = String(result || '').trim();
  if (!text || (text[0] !== '{' && text[0] !== '[')) return {};
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
    if (Array.isArray(parsed) && parsed.length && typeof parsed[0] === 'object') {
      return parsed[0] as Record<string, unknown>;
    }
  } catch {
    /* a plain-text tool result is normal */
  }
  return {};
}

function str(value: unknown): string {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value.trim();
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function nested(obj: Record<string, unknown>, key: string): Record<string, unknown> {
  const v = obj[key];
  return v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
}

/**
 * Pull the ids that let a card jump somewhere useful.
 *
 * ``args`` are the tool arguments; ``result`` is the formatted tool result.
 * ScheduledTaskManager binds ``session_id`` to an execution AFTER it fires, so
 * a freshly triggered task may not have it yet — that is why the scheduled
 * destination is the tasks page (which can then open the run), not a hard
 * requirement on session_id.
 */
export function extractToolAction(
  toolName: string,
  args: Record<string, unknown> | null | undefined,
  result: unknown,
): ToolAction | null {
  const kind = classifyToolAction(toolName);
  if (!kind) return null;
  const a = args && typeof args === 'object' ? args : {};
  const r = parseResultObject(result);
  const task = { ...nested(r, 'task'), ...nested(r, 'execution') };

  const taskId = str(a.task_id) || str(r.task_id) || str(task.id) || str(a.id);
  const execId = str(r.exec_id) || str(r.execution_id) || str(task.id) || str(task.execution_id);
  const sessionId =
    str(r.session_id) || str(r.sid) || str(task.session_id) || str(a.session_id) || str(a.sid);
  const jobId = str(a.job_id) || str(r.job_id) || str(r.id);
  const filePath =
    str(a.path) || str(a.file_path) || str(a.file) || str(r.path) || str(r.file_path);
  const label =
    str(a.name) ||
    str(a.description) ||
    str(task.name) ||
    str(r.label) ||
    str(r.name) ||
    filePath ||
    taskId ||
    jobId ||
    bareToolName(toolName);

  let primaryTarget: ToolTarget | null = null;
  if (kind === 'scheduled') {
    primaryTarget = sessionId ? 'session' : 'scheduled-tasks';
  } else if (kind === 'parallel') {
    primaryTarget = sessionId ? 'session' : 'tasks';
  } else if (kind === 'file-edit') {
    primaryTarget = filePath ? 'file' : null;
  } else {
    primaryTarget = sessionId ? 'session' : null;
  }

  return {
    kind,
    toolName,
    label,
    taskId,
    execId,
    sessionId,
    jobId,
    filePath,
    primaryTarget,
  };
}

/** Ask the workspace shell to open the destination. */
export function openToolTarget(detail: OpenToolTargetDetail): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(OPEN_TOOL_TARGET_EVENT, { detail }));
  if (detail.target === 'scheduled-tasks' && (detail.taskId || detail.execId)) {
    const pick = { taskId: detail.taskId || '', execId: detail.execId || '' };
    try {
      window.sessionStorage.setItem(PENDING_SCHEDULED_KEY, JSON.stringify(pick));
    } catch {
      /* storage disabled — the live event still works when the page is open */
    }
    window.dispatchEvent(new CustomEvent(SELECT_SCHEDULED_TASK_EVENT, { detail: pick }));
  }
}
