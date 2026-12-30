/**
 * ScheduledTasksPage — delegated timed tasks manager.
 * Rendered as an L2 "scheduled-tasks" content tab in the middle pane.
 * Three internal sub-views: 新建任务 / 执行列表 / 任务列表.
 *
 * Desktop: list | detail side-by-side.
 * Mobile (≤767px): master–detail — list OR detail fills the viewport.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Check, Clock, Plus, Pencil, Trash2, X, Zap, CheckCircle2, XCircle } from 'lucide-react';
import {
  scheduledTaskAPI,
  type ScheduledExecution,
  type ScheduledTask,
} from '../../services/api';
import { OpenSquadLoader } from '../OpenSquadLoader';
import { getAiWsService, type AIWSMessage } from '../../services/aiWebSocket';
import { useIsMobileViewport } from '../../hooks/useMatchMedia';
import {
  ScheduledTaskForm,
  emptyFormValue,
  taskToFormValue,
  type TaskFormValue,
} from './ScheduledTaskForm';
import { ExecWorkflowView } from './ExecWorkflowView';
import { formatDayLabel, groupByLocalDay } from '../../utils/time';
import { formatElapsed } from '../../utils/formatElapsed';
import type { PaneSessionBridge } from './WorkspacePaneShell';
import {
  SELECT_SCHEDULED_TASK_EVENT,
  PENDING_SCHEDULED_KEY,
} from '../../utils/toolActionCard';

type SubTab = 'new' | 'execution' | 'task';

interface Props {
  agentName: string;
  rootPath: string;
  sessionBridge?: PaneSessionBridge;
}

export const ScheduledTasksPage: React.FC<Props> = ({ agentName, rootPath, sessionBridge }) => {
  const { t, i18n } = useTranslation();
  const isMobile = useIsMobileViewport();
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  const [executions, setExecutions] = useState<ScheduledExecution[]>([]);
  const [sub, setSub] = useState<SubTab>('task');
  const [selTaskId, setSelTaskId] = useState<string | null>(null);
  const [selExecId, setSelExecId] = useState<string | null>(null);
  const [editing, setEditing] = useState<TaskFormValue | null>(null);
  const [loading, setLoading] = useState(false);
  /** Mobile master–detail: false = list, true = detail / form. */
  const [mobileDetail, setMobileDetail] = useState(false);

  const reload = useCallback(async (opts?: { quiet?: boolean }) => {
    if (!opts?.quiet) setLoading(true);
    try {
      const [tr, er] = await Promise.all([
        scheduledTaskAPI.list(agentName),
        scheduledTaskAPI.executions(agentName),
      ]);
      setTasks(tr.tasks || []);
      const nextExecs = (er.executions || []).slice().reverse();
      // Quiet poll: keep previous array identity when fingerprints match so
      // ExecWorkflowView does not re-render every tick (selection / scroll).
      setExecutions((prev) => {
        if (prev.length !== nextExecs.length) return nextExecs;
        for (let i = 0; i < prev.length; i++) {
          const a = prev[i];
          const b = nextExecs[i];
          if (
            a.id !== b.id
            || a.status !== b.status
            || a.session_id !== b.session_id
            || a.started_at !== b.started_at
            || a.ended_at !== b.ended_at
            || a.task_name !== b.task_name
            || a.error !== b.error
          ) {
            return nextExecs;
          }
        }
        return prev;
      });
    } finally {
      if (!opts?.quiet) setLoading(false);
    }
  }, [agentName]);

  useEffect(() => { reload(); }, [reload]);

  /**
   * A tool-action card in the chat workflow can open this page AND select the
   * task / run it just acted on. The tab may mount after the click, so the
   * selection is also parked in sessionStorage and consumed here.
   */
  const [pendingPick, setPendingPick] = useState<{ taskId: string; execId: string } | null>(null);

  useEffect(() => {
    const take = (raw: unknown) => {
      if (!raw || typeof raw !== 'object') return;
      const d = raw as { taskId?: string; execId?: string };
      const pick = { taskId: String(d.taskId || ''), execId: String(d.execId || '') };
      if (!pick.taskId && !pick.execId) return;
      setPendingPick(pick);
    };
    const onSelect = (ev: Event) => take((ev as CustomEvent).detail);
    window.addEventListener(SELECT_SCHEDULED_TASK_EVENT, onSelect as EventListener);
    try {
      const parked = window.sessionStorage.getItem(PENDING_SCHEDULED_KEY);
      if (parked) {
        take(JSON.parse(parked));
        window.sessionStorage.removeItem(PENDING_SCHEDULED_KEY);
      }
    } catch {
      /* storage or JSON unavailable — live event path still works */
    }
    return () => window.removeEventListener(SELECT_SCHEDULED_TASK_EVENT, onSelect as EventListener);
  }, []);

  useEffect(() => {
    if (!pendingPick || loading) return;
    const match = pendingPick.execId
      ? executions.find((e) => e.id === pendingPick.execId)
      : pendingPick.taskId
        ? executions.find((e) => e.task_id === pendingPick.taskId)
        : undefined;
    if (match) {
      // ExecWorkflowView renders this run's conversation — exactly what the
      // operator asked for when clicking a scheduled-task tool call.
      setSelExecId(match.id);
      setSelTaskId(match.task_id || pendingPick.taskId || null);
      setSub('execution');
      setMobileDetail(true);
    } else if (pendingPick.taskId) {
      setSelTaskId(pendingPick.taskId);
      setSub('task');
      setMobileDetail(true);
    }
    setPendingPick(null);
  }, [pendingPick, loading, executions]);

  // Live execution updates from Gateway (session_id bind / terminal status).
  useEffect(() => {
    if (!agentName) return;
    const ws = getAiWsService(agentName);
    ws.connect(agentName);
    const unsub = ws.on('scheduled_execution', (msg: AIWSMessage) => {
      const raw: any = msg.content ?? msg.data ?? msg;
      if (!raw || typeof raw !== 'object' || !raw.id) return;
      const next = raw as ScheduledExecution;
      if (next.status === 'deleted') {
        setExecutions((prev) => prev.filter((e) => e.id !== next.id));
        setSelExecId((cur) => (cur === next.id ? null : cur));
        return;
      }
      setExecutions((prev) => {
        const idx = prev.findIndex((e) => e.id === next.id);
        if (idx < 0) {
          return [next, ...prev];
        }
        const copy = prev.slice();
        copy[idx] = { ...copy[idx], ...next };
        return copy;
      });
    });
    return () => { unsub(); };
  }, [agentName]);

  const selectedTask = useMemo(
    () => tasks.find(t => t.id === selTaskId) || null,
    [tasks, selTaskId],
  );
  const selectedExec = useMemo(
    () => executions.find(e => e.id === selExecId) || null,
    [executions, selExecId],
  );
  /** This task's runs, newest first — the detail pane's execution history. */
  const selectedTaskRuns = useMemo(
    () => (selectedTask ? executions.filter(e => e.task_id === selectedTask.id) : []),
    [executions, selectedTask],
  );

  // 执行列表按本地自然日分组：今天 / 昨天 / M/D（跨年 YYYY/M/D），最新一天在最上面。
  const execDayGroups = useMemo(
    () => groupByLocalDay(executions, (e) => e.started_at),
    [executions],
  );
  const dayLabelLocale: 'zh' | 'en' = String(i18n.language || '').startsWith('en') ? 'en' : 'zh';

  // Quiet poll — slow fallback; WS scheduled_execution is the primary path.
  const watchingRunning = sub === 'execution' && !!selectedExec && selectedExec.status === 'running';
  useEffect(() => {
    const ms = watchingRunning ? 5000 : 15000;
    const id = setInterval(() => { void reload({ quiet: true }); }, ms);
    return () => clearInterval(id);
  }, [reload, watchingRunning]);

  // Task tab: default to the first task so the detail pane is never an empty
  // "select a task" placeholder when the list is non-empty.
  useEffect(() => {
    if (tasks.length === 0) {
      if (selTaskId) setSelTaskId(null);
      return;
    }
    const stillValid = !!selTaskId && tasks.some((t) => t.id === selTaskId);
    if (!stillValid) setSelTaskId(tasks[0].id);
  }, [tasks, selTaskId]);

  // Execution tab: same — default to the newest (first) execution.
  useEffect(() => {
    if (executions.length === 0) {
      if (selExecId) setSelExecId(null);
      return;
    }
    const stillValid = !!selExecId && executions.some((e) => e.id === selExecId);
    if (!stillValid) setSelExecId(executions[0].id);
  }, [executions, selExecId]);

  const startNew = () => {
    setEditing(emptyFormValue(rootPath));
    setSub('new');
    setMobileDetail(true);
  };
  const startEdit = (task: ScheduledTask) => {
    setEditing(taskToFormValue(task));
    setSelTaskId(task.id);
    setSub('new');
    setMobileDetail(true);
  };
  const onSaved = (task: ScheduledTask) => {
    setEditing(null);
    setSelTaskId(task.id);
    setSub('task');
    setMobileDetail(true);
    reload();
  };

  const handleRun = async (task: ScheduledTask) => {
    try {
      await scheduledTaskAPI.runNow(agentName, task.id);
      const er = await scheduledTaskAPI.executions(agentName);
      const nextExecs = (er.executions || []).slice().reverse();
      setExecutions(nextExecs);
      const newest =
        nextExecs.find((e) => e.task_id === task.id && e.status === 'running')
        || nextExecs.find((e) => e.task_id === task.id)
        || nextExecs[0]
        || null;
      if (newest) setSelExecId(newest.id);
      setSub('execution');
      setMobileDetail(true);
    } catch (e: any) {
      // 409 already_running → apiRequest throws; inform instead of silently failing.
      const msg = e?.message || '';
      if (/already_running|409/i.test(msg)) {
        alert(t('scheduledTasks.alreadyRunning'));
      } else {
        alert(t('scheduledTasks.runFailed') + ': ' + msg);
      }
    }
  };
  const handleToggle = async (task: ScheduledTask, enabled: boolean) => {
    await scheduledTaskAPI.setEnabled(agentName, task.id, enabled);
    reload();
  };
  const handleDelete = async (task: ScheduledTask) => {
    if (!confirm(t('scheduledTasks.confirmDelete'))) return;
    await scheduledTaskAPI.remove(agentName, task.id);
    if (selTaskId === task.id) setSelTaskId(null);
    reload();
  };

  // 删除执行记录前需在行内点 ✓ 二次确认（由 ExecRow 内部状态控制）。
  const handleDeleteExec = async (exec: ScheduledExecution) => {
    try {
      await scheduledTaskAPI.removeExecution(agentName, exec.id);
      if (selExecId === exec.id) setSelExecId(null);
      await reload({ quiet: true });
    } catch (e: any) {
      alert(t('scheduledTasks.deleteExecFailed') + ': ' + (e?.message || ''));
    }
  };

  const backToList = () => {
    setMobileDetail(false);
    setEditing(null);
  };

  const showList = !isMobile || !mobileDetail;
  const showDetail = !isMobile || mobileDetail;

  return (
    <div className="flex h-full min-h-0">
      {/* Left: list — full width on mobile when not in detail */}
      <div
        className={`${showList ? 'flex' : 'hidden'} ${
          isMobile ? 'w-full flex-1' : 'w-64 shrink-0'
        } flex-col min-h-0 border-r border-border bg-panel`}
      >
        <div className="px-3 py-3 border-b border-border/60 shrink-0">
          <div className="flex items-center gap-1.5 text-sm font-semibold">
            <Clock size={14} className="text-violet-500" />
            {t('scheduledTasks.title')}
          </div>
          <div className="mt-0.5 text-[10px] text-textMuted truncate" title={rootPath}>{rootPath}</div>
          <button
            type="button"
            onClick={startNew}
            className="mt-2 w-full inline-flex items-center justify-center gap-1.5 px-2 py-1.5 rounded-lg text-[12px] font-medium text-primary border border-primary/40 hover:bg-primary/10"
          >
            <Plus size={13} /> {t('scheduledTasks.newTask')}
          </button>
        </div>

        <div className="px-2 pt-2 shrink-0">
          <div className="inline-flex w-full rounded-lg bg-black/[0.05] dark:bg-white/[0.08] p-[3px]">
            {(['execution', 'task'] as const).map(st => (
              <button
                key={st}
                type="button"
                onClick={() => { setSub(st); setEditing(null); if (isMobile) setMobileDetail(false); }}
                className={`flex-1 px-2 py-1 rounded-md text-[11px] font-medium transition-colors cursor-default ${
                  sub === st ? 'bg-white dark:bg-black/40 shadow-sm text-text' : 'text-textMuted hover:text-text'
                }`}
              >
                {t(`scheduledTasks.tab.${st}`)}
              </button>
            ))}
          </div>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-1.5 py-2 space-y-1">
          {loading && tasks.length === 0 && executions.length === 0 ? (
            <div className="px-2 py-3 text-[11px] text-textMuted flex items-center gap-1.5">
              <OpenSquadLoader size={16} /> {t('scheduledTasks.loading')}
            </div>
          ) : sub === 'execution' ? (
            executions.length === 0 ? (
              <EmptyHint text={t('scheduledTasks.emptyExecution')} />
            ) : (
              execDayGroups.map(group => (
                <React.Fragment key={group.key || 'unknown-day'}>
                  {group.key ? (
                    <div className="px-2 pt-2.5 pb-1 text-[10px] font-medium text-textMuted/80">
                      {formatDayLabel(group.items[0]?.started_at, { locale: dayLabelLocale })}
                    </div>
                  ) : null}
                  {group.items.map(e => (
                    <ExecRow
                      key={e.id}
                      exec={e}
                      active={e.id === selExecId}
                      onClick={() => { setSelExecId(e.id); setEditing(null); setMobileDetail(true); }}
                      onDelete={() => handleDeleteExec(e)}
                    />
                  ))}
                </React.Fragment>
              ))
            )
          ) : tasks.length === 0 ? (
            <EmptyHint text={t('scheduledTasks.emptyTask')} />
          ) : (
            tasks.map(tk => (
              <TaskRow
                key={tk.id}
                task={tk}
                active={tk.id === selTaskId && !editing}
                onClick={() => { setSelTaskId(tk.id); setEditing(null); setSub('task'); setMobileDetail(true); }}
                onToggle={(en) => handleToggle(tk, en)}
              />
            ))
          )}
        </div>
      </div>

      {/* Right: detail — full width on mobile when in detail */}
      <div className={`${showDetail ? 'flex' : 'hidden'} flex-1 min-w-0 min-h-0 flex-col`}>
        {isMobile && (
          <div className="shrink-0 flex items-center gap-2 px-3 py-2 border-b border-border bg-panel">
            <button
              type="button"
              onClick={backToList}
              className="inline-flex items-center gap-1 px-2 py-1.5 rounded-lg text-[12px] font-medium text-textMuted hover:text-text hover:bg-black/[0.04] dark:hover:bg-white/[0.06]"
            >
              <ArrowLeft size={14} />
              {t('scheduledTasks.backToList')}
            </button>
          </div>
        )}
        {editing ? (
          <ScheduledTaskForm
            agentName={agentName}
            rootPath={rootPath}
            value={editing}
            onCancel={() => { setEditing(null); if (isMobile) setMobileDetail(false); }}
            onSaved={onSaved}
          />
        ) : sub === 'execution' && selectedExec ? (
          <ExecWorkflowView
            agentName={agentName}
            rootPath={rootPath}
            exec={selectedExec}
            task={tasks.find((t) => t.id === selectedExec.task_id) || null}
            sessionBridge={sessionBridge}
            onRunAgain={() => {
              const tk = tasks.find((t) => t.id === selectedExec.task_id);
              if (tk) handleRun(tk);
            }}
            onEdit={() => {
              const tk = tasks.find((t) => t.id === selectedExec.task_id);
              if (tk) startEdit(tk);
            }}
            onStopped={reload}
          />
        ) : sub === 'task' && selectedTask ? (
          <TaskDetail task={selectedTask}
            runs={selectedTaskRuns}
            onOpenRun={(id) => { setSelExecId(id); setSub('execution'); setMobileDetail(true); }}
            onEdit={() => startEdit(selectedTask)}
            onRun={() => handleRun(selectedTask)}
            onDelete={() => handleDelete(selectedTask)}
            onToggle={(en) => handleToggle(selectedTask, en)} />
        ) : (
          <div className="flex-1 flex items-center justify-center text-[12px] text-textMuted px-6 text-center">
            {sub === 'execution' ? t('scheduledTasks.selectExecution') : t('scheduledTasks.selectTask')}
          </div>
        )}
      </div>
    </div>
  );
};

const EmptyHint: React.FC<{ text: string }> = ({ text }) => (
  <div className="px-2 py-3 text-[11px] text-textMuted/70">{text}</div>
);

const StatusBadge: React.FC<{ status: string }> = ({ status }) => {
  const { t } = useTranslation();
  const map: Record<string, { c: string; Icon: React.FC<any> }> = {
    running: { c: 'bg-primary/15 text-primary', Icon: OpenSquadLoader },
    success: { c: 'bg-emerald-500/15 text-emerald-600', Icon: CheckCircle2 },
    stopped: { c: 'bg-emerald-500/10 text-emerald-700', Icon: CheckCircle2 },
    failed: { c: 'bg-rose-500/15 text-rose-600', Icon: XCircle },
    missed: { c: 'bg-amber-500/15 text-amber-600', Icon: Clock },
  };
  const m = map[status] || map.success;
  const Icon = m.Icon;
  return (
    <span className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[9px] font-medium ${m.c}`}>
      <Icon size={10} />
      {t(`scheduledTasks.status.${status}`, { defaultValue: status })}
    </span>
  );
};

const fmtDateTime = (ts: number | null) => {
  if (!ts) return '--';
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};

const scheduleSummary = (
  task: ScheduledTask,
  t: (key: string, options?: Record<string, unknown>) => string,
): string => {
  const s = task.schedule || ({} as any);
  if (s.type === 'once') return t('scheduledTasks.repeat.once');
  if (s.type === 'daily') return `${t('scheduledTasks.repeat.daily')} ${s.time || '09:00'}`;
  if (s.type === 'weekly') return `${t('scheduledTasks.repeat.weekly')} ${s.time || '09:00'} (${s.weekdays || ''})`;
  if (s.type === 'interval') return `${t('scheduledTasks.repeat.interval')} ${s.total_seconds || 0}s`;
  return s.type || '';
};

const relTime = (ts: number | null): string => {
  if (!ts) return '--';
  const diff = ts - Date.now() / 1000;
  if (diff <= 0) return '—';
  const h = Math.floor(diff / 3600);
  const m = Math.floor((diff % 3600) / 60);
  if (h >= 24) return `${Math.floor(h / 24)}d ${h % 24}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m`;
  return 'soon';
};

const ExecRow: React.FC<{
  exec: ScheduledExecution;
  active: boolean;
  onClick: () => void;
  onDelete: () => void;
}> = ({ exec, active, onClick, onDelete }) => {
  const { t } = useTranslation();
  // 行内二次删除确认：点垃圾桶 → ✓/✗ → 点 ✓ 才真正删除。
  const [confirming, setConfirming] = useState(false);
  return (
    <div
      role="button"
      tabIndex={0}
      onClick={() => { if (confirming) return; onClick(); }}
      onKeyDown={(ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); if (!confirming) onClick(); } }}
      className={`group w-full text-left px-2 py-1.5 rounded-lg transition-colors cursor-pointer ${active ? 'bg-primary/10' : 'hover:bg-black/[0.04] dark:hover:bg-white/[0.05]'}`}
    >
      <div className="flex items-center justify-between gap-1">
        <span className="text-[11px] font-medium truncate">{exec.task_name}</span>
        <div className="flex items-center gap-1 shrink-0">
          <span className="text-[10px] text-textMuted">{fmtDateTime(exec.started_at)}</span>
          {confirming ? (
            <span className="flex items-center gap-0.5" onClick={(e) => e.stopPropagation()}>
              <button
                type="button"
                title={t('common.confirm')}
                onClick={() => onDelete()}
                className="p-0.5 rounded bg-rose-500 text-white hover:bg-rose-600 transition-colors"
              >
                <Check size={11} />
              </button>
              <button
                type="button"
                title={t('common.cancel')}
                onClick={() => setConfirming(false)}
                className="p-0.5 rounded text-textMuted hover:bg-black/[0.06] dark:hover:bg-white/[0.10] transition-colors"
              >
                <X size={11} />
              </button>
            </span>
          ) : (
            <button
              type="button"
              title={t('scheduledTasks.deleteExec')}
              onClick={(e) => { e.stopPropagation(); setConfirming(true); }}
              className="opacity-100 md:opacity-0 md:group-hover:opacity-100 p-0.5 rounded text-textMuted hover:text-rose-600 hover:bg-rose-500/10 transition-opacity"
            >
              <Trash2 size={11} />
            </button>
          )}
        </div>
      </div>
      <div className="mt-0.5 flex items-center gap-1.5">
        <StatusBadge status={exec.status} />
        {exec.manual && <span className="text-[9px] text-textMuted">{t('scheduledTasks.manual')}</span>}
      </div>
    </div>
  );
};

const TaskRow: React.FC<{ task: ScheduledTask; active: boolean; onClick: () => void; onToggle: (en: boolean) => void }> = ({ task, active, onClick, onToggle }) => {
  const { t } = useTranslation();
  return (
  <div
    onClick={onClick}
    className={`group px-2 py-1.5 rounded-lg cursor-pointer transition-colors ${active ? 'bg-primary/10' : 'hover:bg-black/[0.04] dark:hover:bg-white/[0.05]'}`}
  >
    <div className="flex items-center justify-between gap-1">
      <span className="text-[11px] font-medium truncate">{task.name}</span>
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); onToggle(!task.enabled); }}
        className={`relative w-7 h-4 rounded-full transition-colors shrink-0 ${task.enabled ? 'bg-primary' : 'bg-black/15 dark:bg-white/20'}`}
        title={task.enabled ? t('common.enabled') : t('common.disabled')}
      >
        <span className={`absolute top-0.5 left-0.5 w-3 h-3 rounded-full bg-white shadow transition-transform ${task.enabled ? 'translate-x-3' : ''}`} />
      </button>
    </div>
    <div className="mt-0.5 text-[10px] text-textMuted truncate">{scheduleSummary(task, t)} · {relTime(task.next_run_ts)}</div>
  </div>
  );
};

const InfoCell: React.FC<{ label: string; value: React.ReactNode }> = ({ label, value }) => (
  <div className="space-y-0.5">
    <div className="text-[10px] text-textMuted">{label}</div>
    <div className="text-[11px] font-medium">{value}</div>
  </div>
);

const TaskDetail: React.FC<{
  task: ScheduledTask;
  runs: ScheduledExecution[];
  onOpenRun: (id: string) => void;
  onEdit: () => void;
  onRun: () => void;
  onDelete: () => void;
  onToggle: (en: boolean) => void;
}> = ({ task, runs, onOpenRun, onEdit, onRun, onDelete, onToggle }) => {
  const { t, i18n } = useTranslation();
  // Day dividers inside the history box, newest day first; unknown timestamps
  // share a trailing keyless group so a row can never vanish from the list.
  const runDayGroups = useMemo(
    () => groupByLocalDay(runs, (e) => e.started_at),
    [runs],
  );
  const dayLabelLocale: 'zh' | 'en' = String(i18n.language || '').startsWith('en') ? 'en' : 'zh';
  return (
  <div className="flex flex-col h-full min-h-0">
    <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between px-3 sm:px-4 py-3 border-b border-border shrink-0">
      <div className="min-w-0">
        <div className="flex items-center gap-2 flex-wrap">
          <h3 className="text-sm font-semibold truncate max-w-full">{task.name}</h3>
          <span className={`px-1.5 py-0.5 rounded text-[9px] font-medium shrink-0 ${task.enabled ? 'bg-emerald-500/15 text-emerald-600' : 'bg-black/10 text-textMuted'}`}>
            {task.enabled ? t('common.enabled') : t('common.disabled')}
          </span>
        </div>
        <div className="mt-0.5 text-[10px] text-textMuted truncate">{scheduleSummary(task, t)} · {task.workspace || '--'}</div>
      </div>
      <div className="flex items-center gap-1.5 shrink-0 flex-wrap">
        <button type="button" onClick={onRun} title={t('scheduledTasks.runNow')}
          className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[11px] font-medium border border-border hover:bg-black/5 dark:hover:bg-white/10">
          <Zap size={11} className="text-amber-500" /> {t('scheduledTasks.runNow')}
        </button>
        <button type="button" onClick={onEdit} title={t('scheduledTasks.edit')}
          className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[11px] font-medium border border-border hover:bg-black/5 dark:hover:bg-white/10">
          <Pencil size={11} /> {t('scheduledTasks.edit')}
        </button>
        <button type="button" onClick={onDelete} title={t('common.delete')}
          className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[11px] font-medium border border-rose-500/40 text-rose-600 hover:bg-rose-500/10">
          <Trash2 size={11} />
        </button>
        <button type="button" onClick={() => onToggle(!task.enabled)}
          className={`relative w-9 h-5 rounded-full transition-colors ${task.enabled ? 'bg-primary' : 'bg-black/15 dark:bg-white/20'}`}>
          <span className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white shadow transition-transform ${task.enabled ? 'translate-x-4' : ''}`} />
        </button>
      </div>
    </div>
    <div className="flex-1 min-h-0 overflow-y-auto p-4 space-y-4 text-[12px]">
      <div className="grid grid-cols-2 gap-3 rounded-lg bg-black/[0.02] dark:bg-white/[0.03] p-3">
        <InfoCell label={t('scheduledTasks.info.schedule')} value={scheduleSummary(task, t)} />
        <InfoCell label={t('scheduledTasks.info.nextRun')} value={relTime(task.next_run_ts)} />
        <InfoCell label={t('scheduledTasks.info.lastRun')} value={fmtDateTime(task.last_run_ts)} />
        <InfoCell label={t('scheduledTasks.info.runCount')} value={task.run_count} />
        <InfoCell label={t('scheduledTasks.fDelegate')} value={task.delegate_agent || '--'} />
        <InfoCell label={t('scheduledTasks.fModel')} value={task.model_card || t('scheduledTasks.fModelDefault')} />
      </div>
      <div>
        <div className="flex items-center justify-between gap-2 mb-1">
          <div className="text-[10px] text-textMuted">{t('scheduledTasks.history.title')}</div>
          {runs.length > 0 ? (
            <div className="text-[10px] text-textMuted/80">
              {task.run_count > runs.length
                ? t('scheduledTasks.history.countCapped', { n: runs.length, m: task.run_count })
                : t('scheduledTasks.history.count', { n: runs.length })}
            </div>
          ) : null}
        </div>
        {runs.length === 0 ? (
          <div className="text-[11px] text-textMuted/70">{t('scheduledTasks.emptyExecution')}</div>
        ) : (
          <div
            data-testid="run-history"
            className="max-h-[320px] overflow-y-auto rounded-lg border border-border/60 p-1"
          >
            {runDayGroups.map(group => (
              <React.Fragment key={group.key || 'unknown-day'}>
                {group.key ? (
                  <div
                    data-testid="run-history-day"
                    className="px-2 pt-2 pb-1 text-[10px] font-medium text-textMuted/80"
                  >
                    {formatDayLabel(group.items[0]?.started_at, { locale: dayLabelLocale })}
                  </div>
                ) : null}
                {group.items.map(r => (
                  <RunHistoryRow key={r.id} exec={r} onClick={() => onOpenRun(r.id)} />
                ))}
              </React.Fragment>
            ))}
          </div>
        )}
      </div>
      {task.skills && task.skills.length > 0 && (
        <div>
          <div className="text-[10px] text-textMuted mb-1">{t('scheduledTasks.fSkills')}</div>
          <div className="flex flex-wrap gap-1">
            {task.skills.map(s => (
              <span key={s} className="px-1.5 py-0.5 rounded bg-violet-500/10 text-violet-600 text-[10px] font-medium">{s}</span>
            ))}
          </div>
        </div>
      )}
      <div>
        <div className="text-[10px] text-textMuted mb-1">{t('scheduledTasks.fPrompt')}</div>
        <div className="rounded-lg bg-black/[0.02] dark:bg-white/[0.03] p-3 text-[11px] whitespace-pre-wrap">{task.prompt}</div>
      </div>
    </div>
  </div>
  );
};

/**
 * One row of a task's run history: when it ran, how it ended and how long it
 * took. Clicking opens that run's workflow — the task detail is the place the
 * user knows the task from, so its history must lead to the same view the
 * 执行 tab shows.
 */
const RunHistoryRow: React.FC<{ exec: ScheduledExecution; onClick: () => void }> = ({ exec, onClick }) => {
  const { t } = useTranslation();
  const duration = exec.ended_at ? formatElapsed((exec.ended_at - exec.started_at) * 1000) : null;
  const label = [fmtDateTime(exec.started_at), t('scheduledTasks.history.open')].join(' · ');
  return (
    <button
      type="button"
      onClick={onClick}
      title={label}
      aria-label={label}
      className="w-full flex items-center gap-2 px-2 py-1.5 rounded-lg text-left border-0 bg-transparent hover:bg-black/[0.04] dark:hover:bg-white/[0.05] transition-colors cursor-pointer"
    >
      <StatusBadge status={exec.status} />
      <span className="text-[11px] font-medium tabular-nums shrink-0">{fmtDateTime(exec.started_at)}</span>
      {exec.manual ? (
        <span className="px-1 py-0.5 rounded bg-black/[0.04] dark:bg-white/[0.06] text-[9px] text-textMuted shrink-0">
          {t('scheduledTasks.manual')}
        </span>
      ) : null}
      {exec.error ? (
        <span className="flex-1 min-w-0 truncate text-[10px] text-rose-600/80">{exec.error}</span>
      ) : (
        <span className="flex-1" />
      )}
      <span className="text-[10px] text-textMuted shrink-0 tabular-nums">{duration || ''}</span>
    </button>
  );
};

export default ScheduledTasksPage;
