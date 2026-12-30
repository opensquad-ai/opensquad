import { describe, expect, it } from 'vitest';
import { needsPlanBackup, visibleRevisions } from './boardPlanHistory';

describe('collaboration plan revisions', () => {
  const plan = { agent_id: 'web_user', item_key: 'plan', content: 'first' };
  it('relies on automatic backup for an update but backs up another author or key', () => {
    expect(needsPlanBackup(undefined, 'first')).toBe(false);
    expect(needsPlanBackup(plan, 'second')).toBe(false);
    expect(needsPlanBackup({ ...plan, agent_id: 'pm' }, 'second')).toBe(true);
    expect(needsPlanBackup({ ...plan, item_key: '' }, 'second')).toBe(true);
    expect(needsPlanBackup({ ...plan, agent_id: 'pm' }, 'first')).toBe(false);
  });

  it('merges the legacy copies of one save and retains reversions', () => {
    const revision = (content: string, ms: number) => ({
      content, filename: String(ms), saved_at: new Date(ms).toISOString(),
      title: 'plan', collab_id: '1', size: 5,
    });
    const copies = [revision('a', 4000), revision('a', 3980), revision('a', 3970)];
    const older = [revision('b', 3800), revision('a', 3700), revision('a', 1000)];
    expect(visibleRevisions([...copies, ...older])).toEqual([copies[0], ...older]);
  });
});
