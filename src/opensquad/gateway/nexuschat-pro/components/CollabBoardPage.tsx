import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  X, Search, RefreshCw, ChevronDown, FileText, Target, ListChecks, History, Columns3,
  Trash2, Menu, Plus, ArrowUpRight, Layers, CheckCircle2, ArrowLeft,
} from 'lucide-react';
import { marked } from 'marked';
import { sanitizeHtml } from '../utils/safeHtml';
import { useTranslation } from 'react-i18next';
import { OpenSquadLoader } from './OpenSquadLoader';
import { collabBoardAPI, CollabBoardItem, CollabBoardTask, PlanSnapshot } from '../services/api';
import { useBoardResource } from './useBoardResource';
import { needsPlanBackup, visibleRevisions } from './boardPlanHistory';
import CollabAssignments from './CollabAssignments';
import './collabBoard.css';

interface Props {
  onBack: () => void;
  onDetails: (id: string) => void;
  paused?: boolean;
  onEditing: (editing: boolean) => void;
}

type TabId = 'requirements' | 'plan' | 'tasks';

const TABS: { id: TabId; label: string; icon: React.ReactNode }[] = [
  { id: 'tasks', label: 'collabBoard.tabProgress', icon: <Columns3 size={15} /> },
  { id: 'requirements', label: 'collabBoard.document', icon: <Target size={15} /> },
  { id: 'plan', label: 'collabBoard.plan', icon: <FileText size={15} /> },
];

const formatTime = (iso?: string) => {
  if (!iso) return '-';
  try {
    const d = new Date(iso);
    return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  } catch {
    return iso;
  }
};

const buildRequirementFallback = (items: CollabBoardItem[], t: (key: string, opts?: Record<string, any>) => string) => {
  if (items.length === 0) {
    return [
      t('collabBoard.reqDocTitle'),
      '',
      t('collabBoard.reqDocGuide'),
      t('collabBoard.reqDocGoal'),
      t('collabBoard.reqDocScope'),
      t('collabBoard.reqDocConstraints'),
      t('collabBoard.reqDocDoD'),
    ].join('\n');
  }

  const lines: string[] = [t('collabBoard.reqDocTitle'), ''];
  items.forEach((it, idx) => {
    lines.push(`## ${idx + 1}. ${it.title || t('collabBoard.unnamedReq')}`);
    lines.push(t('collabBoard.reqStatus', { status: it.status || t('collabBoard.pendingConfirm') }));
    lines.push(t('collabBoard.reqSubmitter', { agent: it.agent_id || 'unknown' }));
    lines.push(t('collabBoard.reqUpdateTime', { time: formatTime(it.updated_at) }));
    lines.push('');
    lines.push(it.content || t('collabBoard.noDescription'));
    lines.push('');
  });
  return lines.join('\n');
};

interface MarkdownSectionProps {
  title: string;
  subtitle: string;
  value: string;
  placeholder: string;
  onSave: (next: string) => Promise<void>;
  snapshots?: PlanSnapshot[];
  onEdit: (editing: boolean, busy: boolean) => void;
}

const MarkdownSection: React.FC<MarkdownSectionProps> = ({
  title,
  subtitle,
  value,
  placeholder,
  onSave,
  snapshots,
  onEdit,
}) => {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [selectedSnapshot, setSelectedSnapshot] = useState<PlanSnapshot | null>(null);
  const [saveError, setSaveError] = useState(false);
  const original = useRef(value);
  const conflict = editing && value !== original.current;
  useEffect(() => {
    if (!editing) setDraft(value || '');
  }, [value, editing]);

  const renderedHtml = useMemo(() => {
    const src = selectedSnapshot?.content ?? value;
    if (!src?.trim()) return '';
    return sanitizeHtml(marked.parse(src, { breaks: true }) as string);
  }, [value, selectedSnapshot]);

  const handleSave = async () => {
    if (saving || conflict) return;
    setSaving(true);
    setSaveError(false);
    onEdit(true, true);
    try {
      await onSave(draft);
      setEditing(false);
      onEdit(false, false);
      setSelectedSnapshot(null);
    } catch {
      setSaveError(true);
      onEdit(true, false);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="os-board-doc">
      <div className="os-board-doc-heading">
        <div>
          <h3>{title}</h3>
          <p>{subtitle}</p>
        </div>
        {!editing ? (
          <button type="button" className="os-board-action" onClick={() => {
            original.current = value;
            setEditing(true);
            setDraft(value);
            setSaveError(false);
            onEdit(true, false);
            setSelectedSnapshot(null);
          }}>
            {t('collabBoard.editMarkdown')}
          </button>
        ) : (
          <div className="flex gap-1">
            <button
              onClick={handleSave}
              disabled={saving || conflict}
              className="os-board-action is-primary"
            >
              {saving ? t('collabBoard.saving') : t('collabBoard.save')}
            </button>
            <button
              disabled={saving}
              onClick={() => { setEditing(false); onEdit(false, false); setSaveError(false); }}
              className="os-board-action"
            >
              {t('collabBoard.cancel')}
            </button>
          </div>
        )}
      </div>
      {(conflict || saveError) && <p role="alert">{t(conflict ? 'collabBoard.editorChanged' : 'collabBoard.saveError')}</p>}
      {selectedSnapshot && (
        <button type="button" className="os-board-action mb-3" onClick={() => setSelectedSnapshot(null)}>
          <ArrowLeft size={14} />{t('collabBoard.liveDoc')}
        </button>
      )}
      {editing ? (
        <textarea
          aria-label={title}
          disabled={saving}
          value={draft}
          onChange={e => setDraft(e.target.value)}
          rows={16}
          placeholder={placeholder}
          className="w-full px-3 py-2 rounded bg-bgPage border border-border text-sm text-textMain font-mono"
        />
      ) : renderedHtml ? (
        <div
          className="prose prose-sm dark:prose-invert max-w-none text-[14px] text-textMain leading-relaxed"
          dangerouslySetInnerHTML={{ __html: renderedHtml }}
        />
      ) : (
        <div className="text-xs text-textMuted py-8 text-center">{t('collabBoard.noContent')}</div>
      )}

      {snapshots && !editing && (
        <>
          <button type="button" aria-expanded={historyOpen}
            onClick={() => setHistoryOpen(v => !v)}
            className="mt-3 w-full flex items-center justify-between px-3 py-2 rounded-lg bg-bgPage border border-border text-xs text-textMuted hover:bg-primary/5 transition-colors"
          >
            <span className="flex items-center gap-1.5">
              <History size={12} />
              {t('collabBoard.planHistory', { count: snapshots.length })}
            </span>
            <ChevronDown size={12} className={`transition-transform ${historyOpen ? '' : '-rotate-90'}`} />
          </button>

          {historyOpen && (
            <div className="mt-2 space-y-1 max-h-48 overflow-auto">
              {snapshots.map(s => (
                <button
                  key={s.filename}
                  onClick={() => setSelectedSnapshot(selectedSnapshot?.filename === s.filename ? null : s)}
                  className={`w-full text-left px-3 py-2 rounded text-[11px] transition-colors ${
                    selectedSnapshot?.filename === s.filename
                      ? 'bg-primary/10 text-primary'
                      : 'bg-bgPage text-textMuted hover:bg-primary/5'
                  }`}
                >
                  <div className="flex items-center justify-between">
                    <span>{s.title}</span>
                    <span className="text-[10px] text-textMuted/60">{formatTime(s.saved_at)}</span>
                  </div>
                </button>
              ))}
              {snapshots.length === 0 && (
                <div className="text-[11px] text-textMuted py-2 text-center">{t('collabBoard.noHistory')}</div>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
};


type BoardTask = CollabBoardTask;
type Editing = { active: boolean; busy: boolean };

function TaskDialog({ task, onCancel, onConfirm }: {
  task?: BoardTask;
  onCancel: () => void;
  onConfirm: (name: string) => Promise<void>;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDialogElement>(null);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState(false);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} aria-labelledby="board-prompt" className="os-board-dialog"
      onCancel={event => { event.preventDefault(); if (!busy) onCancel(); }}>
      <form onSubmit={async e => {
        e.preventDefault();
        if (busy || (!task && !name.trim())) return;
        setBusy(true);
        setFailure(false);
        try { await onConfirm(name.trim()); }
        catch { setFailure(true); setBusy(false); }
      }}>
        <h3 id="board-prompt">{t(task ? 'collabBoard.deleteTask' : 'collabBoard.newHeading')}</h3>
        {task ? <p>{t('collabBoard.confirmDeleteTask', { name: task.task_name || task.task_id })}</p> : (
          <input autoFocus aria-label={t('collabBoard.enterTaskName')} placeholder={t('collabBoard.enterTaskName')}
            value={name} onChange={e => setName(e.target.value)} disabled={busy} />
        )}
        {failure && <p role="alert">{t('collabBoard.saveError')}</p>}
        <div>
          <button type="button" className="os-board-action" disabled={busy} autoFocus={!!task}
            onClick={onCancel}>{t('common.cancel')}</button>
          <button type="submit" disabled={busy || (!task && !name.trim())}
            className={`os-board-action ${task ? 'is-danger' : 'is-primary'}`}>
            {busy ? t('common.loading') : t(task ? 'common.delete' : 'collabBoard.create')}
          </button>
        </div>
      </form>
    </dialog>
  );
}

const planHistory = async (id: string) => visibleRevisions((await collabBoardAPI.listPlanSnapshots(id)).snapshots || []);

function BoardContent({ task, tab, editing, onEdit, paused, refreshKey }: {
  task: BoardTask;
  tab: TabId;
  editing: Editing;
  onEdit: (active: boolean, busy: boolean) => void;
  paused: boolean;
  refreshKey: number;
}) {
  const { t } = useTranslation();
  const id = task.task_id;
  const fetchItems = useCallback(async () =>
    (await collabBoardAPI.listItems(id, '', 'all')).items || [], [id, refreshKey]);
  const fetchHistory = useCallback(() => planHistory(id), [id, refreshKey]);
  const items = useBoardResource(fetchItems, paused || editing.busy);
  const history = useBoardResource(fetchHistory, paused || editing.busy || tab !== 'plan');
  const assignments = useMemo(() => items.data?.filter(i => i.item_type === 'task') || [], [items.data]);
  const requirements = items.data?.filter(i => i.item_type === 'requirement') || [];
  const doc = items.data?.find(i => i.item_type === 'requirement_doc') || requirements[0];
  const plan = items.data?.find(i => i.item_type === 'plan');
  const save = async (type: 'requirement_doc' | 'plan', value: string) => {
    if (type === 'plan' && plan && needsPlanBackup(plan, value)) {
      await collabBoardAPI.savePlanSnapshot({
        collab_id: id, content: plan.content, title: plan.title || t('collabBoard.planDocName'),
        agent_id: plan.agent_id || 'web_user',
      });
    }
    await collabBoardAPI.upsertItem({
      collab_id: id, task_name: task.task_name || id, agent_id: 'web_user',
      item_type: type, item_key: type,
      title: t(type === 'plan' ? 'collabBoard.planDocName' : 'collabBoard.reqDocName'),
      content: value, status: 'doing', progress: 0, visibility: 'public',
    });
    await items.refresh();
  };
  return (
    <>
      {items.failed && <div role="alert">{t('collabBoard.readError')}</div>}
      {!items.data && !items.failed && (
        <div className="os-board-empty"><OpenSquadLoader size={28} />{t('common.loading')}</div>
      )}
      {items.data && tab === 'tasks' && <CollabAssignments items={assignments} />}
      {items.data && tab === 'requirements' && (
        <MarkdownSection key="requirements" title={t('collabBoard.reqDocName')}
          subtitle={t('collabBoard.reqAreaSubtitle')}
          value={doc?.content || buildRequirementFallback(requirements, t)}
          placeholder={t('collabBoard.reqAreaPlaceholder')} onEdit={onEdit}
          onSave={next => save('requirement_doc', next)} />
      )}
      {items.data && tab === 'plan' && (
        <>
          {history.failed && <div role="alert">{t('collabBoard.historyError')}</div>}
          <MarkdownSection key="plan" title={t('collabBoard.planDocName')}
            subtitle={t('collabBoard.planAreaSubtitle')} value={plan?.content || ''}
            placeholder={t('collabBoard.planAreaPlaceholder')} onEdit={onEdit}
            onSave={next => save('plan', next)} snapshots={history.data || []} />
        </>
      )}
    </>
  );
}

const loadTasks = async () => (await collabBoardAPI.listTasks()).tasks || [];
const closed = (task: BoardTask) => !!task.closed_at || ['done', 'failed', 'archived'].includes(task.status || '');

export const CollabBoardPage: React.FC<Props> = ({ onBack, onDetails, onEditing, paused = false }) => {
  const { t } = useTranslation();
  const [selected, setSelected] = useState('');
  const [query, setQuery] = useState('');
  const [tab, setTab] = useState<TabId>('tasks');
  const [mobileMenu, setMobileMenu] = useState(false);
  const [dialog, setDialog] = useState<'create' | BoardTask | null>(null);
  const [editing, setEditing] = useState<Editing>({ active: false, busy: false });
  const [refreshKey, setRefreshKey] = useState(0);
  const list = useBoardResource(loadTasks, paused || editing.active || !!dialog);
  const tasks = list.data || [];
  const active = tasks.find(task => task.task_id === selected) ?? tasks.find(task => !closed(task)) ?? tasks[0];
  useEffect(() => {
    onEditing(editing.active);
    return () => onEditing(false);
  }, [onEditing, editing.active]);
  useEffect(() => {
    if (active && !list.busy && !dialog && list.data && !tasks.some(task => task.task_id === selected)) {
      setSelected(active.task_id);
    }
  }, [active, dialog, list.busy, list.data, selected, tasks]);
  const shown = tasks.filter(task => [task.task_name, task.task_id]
    .some(field => field?.toLowerCase().includes(query.trim().toLowerCase())));
  const sections = [
    { title: t('collabBoard.active'), tasks: shown.filter(task => !closed(task)) },
    { title: t('collabBoard.closed'), tasks: shown.filter(closed) },
  ];
  const scrollArea = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (scrollArea.current) scrollArea.current.scrollTop = 0;
  }, [active?.task_id, tab]);

  const canLeave = () => {
    if (editing.busy || (editing.active && !window.confirm(t('collabBoard.discard')))) return false;
    setEditing({ active: false, busy: false });
    return true;
  };
  const close = () => { if (canLeave()) onBack(); };
  const choose = (task: BoardTask) => {
    if (task.task_id !== active?.task_id && !canLeave()) return;
    setSelected(task.task_id);
    setQuery('');
    setMobileMenu(false);
  };
  const refresh = () => {
    if (!editing.active) void list.refresh();
    setRefreshKey(i => i + 1);
  };
  const commitDialog = async (name: string) => {
    if (!dialog) return;
    if (dialog === 'create') {
      const { task } = await collabBoardAPI.createTask({ task_name: name, created_by: 'web_user' });
      setSelected(task.task_id);
      setTab('requirements');
    } else {
      await collabBoardAPI.deleteTask(dialog.task_id);
      setSelected('');
      setTab('tasks');
    }
    await list.refresh();
    setDialog(null);
    setQuery('');
    setMobileMenu(false);
  };
  const create = () => setDialog('create');
  const mobilePicker = mobileMenu || (!active && tasks.length > 0);
  return (
    <div className="os-board" role="dialog" aria-label={t('collabBoard.title')} aria-modal="true"
      data-picker={mobilePicker} data-testid="collab-board"
      onKeyDown={e => {
        if (dialog || paused || e.key !== 'Escape' || e.nativeEvent.isComposing) return;
        e.stopPropagation();
        if (query) setQuery('');
        else if (mobileMenu) setMobileMenu(false);
        else close();
      }}>
      <aside>
        <div className="os-board-brand">
          <Columns3 size={20} /><h1>{t('collabBoard.title')}</h1>
          <button type="button" className="os-board-icon os-board-mobile" aria-label={t('common.back')}
            onClick={() => setMobileMenu(false)}><X size={18} /></button>
        </div>
        <button type="button" className="os-board-action is-primary" disabled={editing.active} onClick={create}>
          <Plus size={16} />{t('collabBoard.newTask')}
        </button>
        <div className="os-board-search">
          <Search size={15} />
          <input type="search" value={query} placeholder={t('collabBoard.search')}
            aria-label={t('collabBoard.search')} onChange={e => setQuery(e.target.value)} />
        </div>
        <nav aria-label={t('collabBoard.collaborations')}>
          {sections.map(section => !!section.tasks.length && (
            <div key={section.title}>
              <h2>{section.title}<span>{section.tasks.length}</span></h2>
              {section.tasks.map(task => (
                <button type="button" key={task.task_id} onClick={() => choose(task)}
                  aria-current={active?.task_id === task.task_id ? 'page' : undefined}
                  title={`${task.task_name} · ${task.task_id}`}>
                  {task.status === 'done' ? <CheckCircle2 size={16} /> : <Layers size={16} />}
                  <span>{task.task_name || task.task_id}</span>
                </button>
              ))}
            </div>
          ))}
          {query && !shown.length && <p>{t('collabBoard.noMatches')}</p>}
        </nav>
      </aside>
      <main>
        <header>
          <button type="button" className="os-board-icon os-board-mobile" onClick={() => setMobileMenu(true)}
            aria-label={t('collabBoard.list')}><Menu size={19} /></button>
          <h2 title={active?.task_name}>{active?.task_name || active?.task_id || t('collabBoard.title')}</h2>
          {active && (
            <span className="os-task-badge" data-state={active.status || 'active'}>
              {t(`collabBoard.${active.status || 'active'}`, { defaultValue: active.status || '' })}
            </span>
          )}
          {active && (
            <button type="button" className="os-board-action os-board-details" aria-label={t('collabBoard.details')}
              title={t('collabBoard.details')} onClick={() => onDetails(active.task_id)}>
              <span>{t('collabBoard.details')}</span><ArrowUpRight size={16} />
            </button>
          )}
          <button type="button" className="os-board-icon" onClick={refresh} disabled={list.busy || editing.busy}
            aria-label={t('collabBoard.refresh')} title={t('collabBoard.refresh')}>
            <RefreshCw size={16} className={list.busy ? 'animate-spin' : ''} />
          </button>
          {active && (
            <button type="button" className="os-board-icon is-delete" disabled={editing.active}
              aria-label={t('collabBoard.deleteTask')} title={t('collabBoard.deleteTask')}
              onClick={() => setDialog(active)}><Trash2 size={16} /></button>
          )}
          <button type="button" className="os-board-icon" aria-label={t('common.close')} onClick={close}>
            <X size={19} />
          </button>
        </header>
        {list.failed && <div role="alert">{t('collabBoard.readError')}</div>}
        {active ? (
          <>
            <div className="os-board-tabs" role="group" aria-label={t('collabBoard.title')}>
              {TABS.map(item => (
                <button type="button" key={item.id} aria-pressed={tab === item.id}
                  onClick={() => { if (tab !== item.id && canLeave()) setTab(item.id); }}>
                  {item.icon}{t(item.label)}
                </button>
              ))}
            </div>
            <div className="os-board-scroll" ref={scrollArea}>
              <BoardContent key={active.task_id} task={active} tab={tab} refreshKey={refreshKey}
                editing={editing} onEdit={(active, busy) => setEditing({ active, busy })}
                paused={paused || !!dialog} />
            </div>
          </>
        ) : list.data ? (
          <div className="os-board-empty">
            <ListChecks size={36} strokeWidth={1.5} />
            <h3>{t('collabBoard.emptyTitle')}</h3><p>{t('collabBoard.emptyHint')}</p>
            <button type="button" className="os-board-action is-primary" onClick={create}>
              <Plus size={16} />{t('collabBoard.newHeading')}
            </button>
          </div>
        ) : !list.failed && <div className="os-board-empty"><OpenSquadLoader size={32} /></div>}
      </main>
      {dialog && <TaskDialog task={dialog === 'create' ? undefined : dialog}
        onCancel={() => setDialog(null)} onConfirm={commitDialog} />}
    </div>
  );
};
