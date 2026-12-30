import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  getGroups: vi.fn(),
  getGroup: vi.fn(),
}));

vi.mock('../services/api', () => ({
  groupAPI: { getGroups: mocks.getGroups, getGroup: mocks.getGroup },
}));

import {
  collectAgentImDirectory,
  loadAgentImDirectory,
  resetAgentImDirectoryCache,
} from './agentImDirectory';

const getGroups = mocks.getGroups;
const getGroup = mocks.getGroup;

const agentMember = (agentId: string, name: string, avatar: string | null = null) => ({
  id: `user-${agentId}`,
  name,
  avatar,
  status: 'online',
  is_agent: true,
  agent_id: agentId,
});

const human = { id: 'u1', name: '老板', avatar: null, status: 'online' };

describe('agent IM directory', () => {
  beforeEach(() => {
    resetAgentImDirectoryCache();
    getGroups.mockReset();
    getGroup.mockReset();
  });

  it('R1 an agent that only lives in a project group still resolves', () => {
    // The reported bug: game_qa-001 is in the project group, not `g-default`,
    // and the private-chat entry answered 「还没有 IM 账号」.
    const directory = collectAgentImDirectory([
      { members: [human, agentMember('game_impl-001', '实现')] }, // g-default
      { members: [human, agentMember('game_qa-001', '测试')] }, // project group
    ]);
    expect(directory['game_qa-001']).toEqual({ name: '测试', avatar: null });
    expect(directory['game_impl-001']).toEqual({ name: '实现', avatar: null });
  });

  it('R2 humans are ignored and the first sighting of an agent wins', () => {
    const directory = collectAgentImDirectory([
      { members: [human, agentMember('a-1', '首选名', 'http://x/a.png')] },
      { members: [agentMember('a-1', '项目群别名'), { id: 'u2', name: '另一个用户', avatar: null, status: 'online' }] },
      null,
      undefined,
    ]);
    expect(Object.keys(directory)).toEqual(['a-1']);
    expect(directory['a-1']).toEqual({ name: '首选名', avatar: 'http://x/a.png' });
  });

  it('R3 the loader reads every group once, then serves the cache', async () => {
    getGroups.mockResolvedValue([
      { id: 'g-default' },
      { id: 'g-project' },
    ] as never);
    getGroup.mockImplementation((async (id: string) =>
      id === 'g-default'
        ? { members: [agentMember('agent305-001', '305')] }
        : { members: [agentMember('game_qa-001', '测试')] }) as never);

    const first = await loadAgentImDirectory();
    expect(first['game_qa-001']?.name).toBe('测试');
    expect(getGroups).toHaveBeenCalledTimes(1);
    expect(getGroup).toHaveBeenCalledTimes(2);

    const second = await loadAgentImDirectory();
    expect(second).toBe(first); // cache hit, no extra requests
    expect(getGroups).toHaveBeenCalledTimes(1);

    // A miss followed by `force` re-reads — the agent may have just joined.
    await loadAgentImDirectory({ force: true });
    expect(getGroups).toHaveBeenCalledTimes(2);
  });

  it('R4 one unreadable group does not take the directory down', async () => {
    getGroups.mockResolvedValue([{ id: 'g-default' }, { id: 'g-broken' }] as never);
    getGroup.mockImplementation((async (id: string) => {
      if (id === 'g-broken') throw new Error('500');
      return { members: [agentMember('game_qa-001', '测试')] };
    }) as never);

    const directory = await loadAgentImDirectory();
    expect(directory['game_qa-001']?.name).toBe('测试');
  });
});
