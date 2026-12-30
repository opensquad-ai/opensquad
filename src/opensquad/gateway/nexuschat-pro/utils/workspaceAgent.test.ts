import { describe, expect, it } from 'vitest';
import { workspaceAgentId } from './agentStatus';

const first = { agent_id: 'demo-001', dir_name: 'demo', ready: true };
const second = { agent_id: 'pm-002', dir_name: 'pm', ready: true };
const offline = { ...first, ready: false };

describe('entering Work or Code from chat', () => {
  it('opens the only ready agent when a new profile has no previous view', () => {
    expect(workspaceAgentId([offline, second])).toBe('pm-002');
  });

  it('restores the selected agent by ID or folder, including a reconnecting agent', () => {
    expect(workspaceAgentId([first, second], 'demo-001')).toBe('demo-001');
    expect(workspaceAgentId([offline, second], 'demo')).toBe('demo-001');
  });

  it('routes ambiguous, empty and removed selections to the manager', () => {
    expect(workspaceAgentId([first, second])).toBe('');
    expect(workspaceAgentId([offline])).toBe('');
    expect(workspaceAgentId([])).toBe('');
    expect(workspaceAgentId([second], 'removed')).toBe('');
  });
});
