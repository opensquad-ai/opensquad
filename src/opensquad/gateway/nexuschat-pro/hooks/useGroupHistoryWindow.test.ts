// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { messageAPI } from '../services/api';
import { groupMessage } from '../utils/groupMessages';
import { useGroupHistoryWindow } from './useGroupHistoryWindow';

vi.mock('../services/api', () => ({
  messageAPI: { getMessages: vi.fn(), getMessagesAround: vi.fn() },
}));

const row = (id: string) => ({
  id, group_id: 'a', sender_id: 'u', content: id, type: 'TEXT', timestamp: 1700000000000,
});
const replace = vi.fn();
const restoring = { current: false };
let root: Root;
let api: ReturnType<typeof useGroupHistoryWindow>;
function Harness({ id }: { id: string }) {
  api = useGroupHistoryWindow(id, [groupMessage(row('socket-tail'))], replace, restoring);
  return null;
}
function show(id: string) {
  act(() => root.render(React.createElement(Harness, { id })));
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.clearAllMocks();
  root = createRoot(document.createElement('div'));
  show('a');
});

afterEach(() => {
  act(() => root.unmount());
  vi.unstubAllGlobals();
});

describe('group history requests', () => {
  it('discards a jump if the group changed even after switching back', async () => {
    let resolve!: (rows: ReturnType<typeof row>[]) => void;
    vi.mocked(messageAPI.getMessagesAround).mockReturnValueOnce(new Promise(done => { resolve = done; }));
    let pending!: Promise<void>;
    act(() => { pending = api.loadMessagesAround('target', 1700000000000); });
    show('b');
    show('a');
    await act(async () => { resolve([row('target')]); await pending; });
    expect(replace).not.toHaveBeenCalled();
    expect(restoring.current).toBe(false);
  });

  it('continues from the last contiguous page and coalesces concurrent scroll events', async () => {
    const page = [row('target'), ...Array.from({ length: 20 }, (_, i) => row('m' + i))];
    vi.mocked(messageAPI.getMessagesAround).mockResolvedValueOnce(page);
    await act(async () => api.loadMessagesAround('target', 1700000000000));
    vi.mocked(messageAPI.getMessages).mockResolvedValueOnce([row('m20')]);
    await act(async () => {
      await Promise.all([api.loadMoreFutureMessages(), api.loadMoreFutureMessages()]);
    });
    expect(messageAPI.getMessages).toHaveBeenCalledTimes(1);
    expect(messageAPI.getMessages).toHaveBeenCalledWith('a', undefined, 20, 'm19');
    expect(replace).toHaveBeenLastCalledWith('a', [groupMessage(row('m20'))], 'm19');
    expect(api.hasMoreFuture).toBe(false);
  });
});
