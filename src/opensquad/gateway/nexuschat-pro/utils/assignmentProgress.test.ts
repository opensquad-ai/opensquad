import { describe, expect, it } from 'vitest';
import { assignmentProgress } from './assignmentProgress';
import type { CollabBoardItem } from '../services/api';

const build = (status: string, steps: string[], progress = 0): CollabBoardItem => ({
  id: 'item', agent_id: 'frontend', collab_id: 'demo', item_type: 'task',
  status, title: '任务', content: '', visibility: 'public', progress,
  extra: { structured: true, subtasks: steps.map((s, index) => ({ status: s, title: String(index) })) },
});
const t = (key: string) => key;

describe('assignmentProgress', () => {
  it('shows a blocked step even if the overall item still says doing', () => {
    const result = assignmentProgress(build('doing', ['done', 'blocked', 'pending'], 82), t);
    expect(result).toMatchObject({ stage: 'blocked', worker: 'frontend', done: 1, total: 3, current: { title: '1' } });
  });
  it('counts finished steps instead of an obsolete stored percentage', () => {
    expect(assignmentProgress(build('doing', ['done', 'done'], 40), t)).toMatchObject({ stage: 'done', done: 2, total: 2 });
    expect(assignmentProgress(build('done', ['doing', 'pending'], 100), t).stage).toBe('doing');
  });
  it('counts leaf steps and resolves legacy assignments', () => {
    const sample = build('doing', []);
    sample.content = '## 主任务: 发布 (@qa)\n### 子任务: 构建\n### 子任务: 测试';
    expect(assignmentProgress(sample, t)).toMatchObject({ total: 2, worker: 'qa' });
  });
  it('preserves pending and blocked assignments without children', () => {
    for (const status of ['pending', 'blocked']) expect(assignmentProgress(build(status, []), t).stage).toBe(status);
  });
});
