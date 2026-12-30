import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  CheckCircle2, ChevronDown, Circle, CircleAlert, CircleDot, Columns3, ListChecks, Users,
} from 'lucide-react';
import type { CollabBoardItem } from '../services/api';
import { assignmentProgress, stages, type Stage, type Assignment } from '../utils/assignmentProgress';
import { type ParsedStep } from '../utils/taskSteps';
import './collabAssignments.css';

const icons = { pending: Circle, doing: CircleDot, blocked: CircleAlert, done: CheckCircle2 };

function StageIcon({ stage }: { stage: string }) {
  const { t } = useTranslation();
  const key = stages.find(s => s === stage) || 'pending';
  const Icon = icons[key];
  return <Icon className="os-stage-icon" data-stage={key} size={15} aria-label={t(`collabBoard.${key}`)} />;
}

function StepList({ steps }: { steps: ParsedStep[] }) {
  return (
    <ul className="os-task-steps">
      {steps.map((step, i) => (
        <li key={i}>
          <div><StageIcon stage={step.status} /><span>{step.title}</span></div>
          {step.detail && <p>{step.detail}</p>}
          {!!step.children?.length && <StepList steps={step.children} />}
        </li>
      ))}
    </ul>
  );
}

function AssignmentCard({ entry, byOwner }: { entry: Assignment; byOwner: boolean }) {
  const { t } = useTranslation();
  const { item, steps, stage, worker, total, done, current } = entry;
  const title = item.title || item.item_key || t('collabBoard.unnamedTask');
  const name = worker === 'unassigned' ? t('collabBoard.unassigned') : `@${worker}`;
  const note = current?.title === title ? current.detail : current?.title;
  return (
    <details className="os-assignment" data-stage={stage} data-testid="assignment-card">
      <summary>
        <span className="os-assignment-heading">
          <strong>{title}</strong><ChevronDown size={15} />
        </span>
        {note && <span className="os-assignment-note">{note}</span>}
        <span className="os-assignment-meta">
          {byOwner ? (
            <span className="os-stage-label"><StageIcon stage={stage} />{t(`collabBoard.${stage}`)}</span>
          ) : (
            <span className="os-task-worker" title={name}>
              <b aria-hidden="true">{worker.slice(0, 1).toUpperCase()}</b><span>{name}</span>
            </span>
          )}
          {total > 0 && <span title={t('collabBoard.steps')}><ListChecks size={14} /> {done}/{total}</span>}
        </span>
      </summary>
      <StepList steps={steps} />
    </details>
  );
}

const CollabAssignments: React.FC<{ items: CollabBoardItem[] }> = ({ items }) => {
  const { t } = useTranslation();
  const [byOwner, setByOwner] = useState(false);
  const [worker, setWorker] = useState('');
  const [blockedOnly, setBlockedOnly] = useState(false);
  const rows = useMemo(() => items.map(item => assignmentProgress(item, t))
    .sort((a, b) => (b.item.updated_at || '').localeCompare(a.item.updated_at || '')), [items, t]);
  const owners = [...new Set(rows.map(row => row.worker))].sort();
  const selected = owners.includes(worker) ? worker : '';
  const scoped = selected ? rows.filter(row => row.worker === selected) : rows;
  const blocked = scoped.filter(row => row.stage === 'blocked');
  const done = scoped.filter(row => row.stage === 'done').length;
  const visible = blockedOnly ? blocked : scoped;
  const groups = byOwner
    ? owners.map(id => ({
        id, title: id === 'unassigned' ? t('collabBoard.unassigned') : `@${id}`,
        rows: visible.filter(row => row.worker === id),
      })).filter(group => group.rows.length)
    : stages.filter(id => !blockedOnly || id === 'blocked').map(id => ({
        id, title: t(`collabBoard.${id}`), rows: visible.filter(row => row.stage === id),
      }));
  if (!rows.length) return (
    <div className="os-board-empty">
      <ListChecks size={30} strokeWidth={1.5} />
      <h3>{t('collabBoard.noTaskAssign')}</h3><p>{t('collabBoard.noWork')}</p>
    </div>
  );
  return (
    <div className="os-assignment-view">
      <div className="os-assignment-tools">
        <div className="os-stage-counts">
          <span><CheckCircle2 size={16} />{t('collabBoard.completeCount', { done, total: scoped.length })}</span>
          <button type="button" aria-pressed={blockedOnly} data-testid="only-blocked"
            title={t('collabBoard.blockedFilter')} disabled={!blocked.length && !blockedOnly}
            onClick={() => setBlockedOnly(!blockedOnly)}>
            <CircleAlert size={14} />{t('collabBoard.blockedCount', { count: blocked.length })}
          </button>
        </div>
        <div className="os-assignment-filters">
          <select aria-label={t('collabBoard.allPeople')} value={selected} onChange={e => setWorker(e.target.value)}>
            <option value="">{t('collabBoard.allPeople')}</option>
            {owners.map(id => <option key={id} value={id}>{id === 'unassigned' ? t('collabBoard.unassigned') : `@${id}`}</option>)}
          </select>
          <div role="group" aria-label={t('collabBoard.view')}>
            <button type="button" aria-pressed={!byOwner} onClick={() => setByOwner(false)}>
              <Columns3 size={14} />{t('collabBoard.byStatus')}
            </button>
            <button type="button" aria-pressed={byOwner} onClick={() => setByOwner(true)}>
              <Users size={14} />{t('collabBoard.byPerson')}
            </button>
          </div>
        </div>
      </div>
      {!visible.length ? <div className="os-board-empty">{t('collabBoard.noneBlocked')}</div> : (
        <div className="os-assignments" data-single={groups.length === 1} data-pair={groups.length === 2}>
          {groups.map(group => (
            <section key={group.id} className="os-task-lane" data-stage={byOwner ? undefined : group.id}>
              <h3>
                {byOwner ? <Users size={15} /> : <StageIcon stage={group.id as Stage} />}
                <span title={group.title}>{group.title}</span><small>{group.rows.length}</small>
              </h3>
              {group.rows.map(row => <AssignmentCard key={row.item.id} entry={row} byOwner={byOwner} />)}
              {!group.rows.length && <p>{t('collabBoard.emptyLane')}</p>}
            </section>
          ))}
        </div>
      )}
    </div>
  );
};

export default CollabAssignments;
