/**
 * Dedicated workflow card for tools that create / drive something with its own
 * page: scheduled tasks, parallel sub-agent jobs, file edits, context queries.
 *
 * The plain tool row still shows args + result. This card sits next to it and
 * turns the invocation into a navigation entry point — clicking it opens the
 * task's execution conversation, the tasks page, or the edited file.
 */
import React from 'react';
import {
  ArrowUpRight,
  CalendarClock,
  FilePenLine,
  GitBranch,
  Search,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import {
  openToolTarget,
  type ToolAction,
  type ToolActionKind,
  type ToolTarget,
} from '../../utils/toolActionCard';

const KIND_ICON: Record<ToolActionKind, React.ComponentType<{ size?: number; className?: string }>> = {
  scheduled: CalendarClock,
  parallel: GitBranch,
  'file-edit': FilePenLine,
  context: Search,
};

const KIND_LABEL: Record<ToolActionKind, string> = {
  scheduled: '定时任务',
  parallel: '并行任务',
  'file-edit': '文件编辑',
  context: '上下文检索',
};

const TARGET_LABEL: Record<ToolTarget, string> = {
  session: '查看会话内容',
  'scheduled-tasks': '查看定时任务',
  tasks: '查看并行任务',
  file: '查看文件',
};

const TARGET_KIND: Record<ToolTarget, string> = {
  session: 'session',
  'scheduled-tasks': 'scheduled-tasks',
  tasks: 'tasks',
  file: 'file',
};

export interface ToolActionCardProps {
  action: ToolAction;
  agentId?: string;
  running?: boolean;
  status?: 'success' | 'error' | 'running';
}

export const ToolActionCard: React.FC<ToolActionCardProps> = ({
  action,
  agentId = '',
  running = false,
  status = 'success',
}) => {
  const { t } = useTranslation();
  const Icon = KIND_ICON[action.kind];
  const primary = action.primaryTarget;

  const go = (target: ToolTarget) => {
    openToolTarget({
      target,
      agentId,
      kind: action.kind,
      sessionId: action.sessionId || undefined,
      taskId: action.taskId || undefined,
      execId: action.execId || undefined,
      jobId: action.jobId || undefined,
      filePath: action.filePath || undefined,
    });
  };

  const secondary: ToolTarget[] =
    action.kind === 'scheduled' && primary !== 'scheduled-tasks'
      ? ['scheduled-tasks']
      : action.kind === 'parallel' && primary !== 'tasks'
        ? ['tasks']
        : [];

  const stateLabel = running || status === 'running'
    ? t('toolActionCard.running', { defaultValue: '进行中' })
    : status === 'error'
      ? t('toolActionCard.failed', { defaultValue: '失败' })
      : t('toolActionCard.done', { defaultValue: '已完成' });

  return (
    <div
      className="mt-1 mb-1.5 ml-4 flex items-center gap-2 rounded-md border border-border/40 bg-bgLight px-2.5 py-1.5"
      data-testid="tool-action-card"
      data-action-kind={action.kind}
      data-target={primary || ''}
    >
      <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded bg-primary/10 text-primary">
        <Icon size={13} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="shrink-0 text-[11px] font-medium text-textMain">
            {t(`toolActionCard.kind.${action.kind}`, { defaultValue: KIND_LABEL[action.kind] })}
          </span>
          <span className="truncate text-[11px] text-textMuted" title={action.label}>
            {action.label}
          </span>
        </div>
        <div className="text-[10px] text-textMuted">
          {t(`toolActionCard.state`, { defaultValue: stateLabel })}
          {action.toolName ? ` · ${action.toolName}` : ''}
        </div>
      </div>
      {primary && (
        <button
          type="button"
          onClick={() => go(primary)}
          className="flex shrink-0 items-center gap-0.5 rounded border border-primary/30 bg-primary/5 px-1.5 py-1 text-[10px] text-primary hover:bg-primary/10 transition-colors"
          data-testid="tool-action-primary"
          title={TARGET_LABEL[primary]}
        >
          {t(`toolActionCard.target.${TARGET_KIND[primary]}`, { defaultValue: TARGET_LABEL[primary] })}
          <ArrowUpRight size={10} />
        </button>
      )}
      {secondary.map((target) => (
        <button
          key={target}
          type="button"
          onClick={() => go(target)}
          className="shrink-0 rounded border border-border/50 px-1.5 py-1 text-[10px] text-textMuted hover:text-textMain transition-colors"
          data-testid="tool-action-secondary"
        >
          {t(`toolActionCard.target.${TARGET_KIND[target]}`, { defaultValue: TARGET_LABEL[target] })}
        </button>
      ))}
    </div>
  );
};
