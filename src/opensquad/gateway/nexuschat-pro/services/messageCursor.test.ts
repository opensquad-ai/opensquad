/**
 * The chat-history cursor contract, client side.
 *
 * Two call sites handed the gateway a cursor in a shape it did not accept:
 *
 * - ``App.tsx`` (mention jump) passed ``Message.timestamp`` — epoch milliseconds
 *   — to ``/messages-around``, whose gateway declaration was ``ISO format``.
 *   Every jump from the group list 400'd.
 * - ``getMessages`` forwarded ``before`` verbatim. When it was not a message id
 *   the gateway resolved it to nothing, dropped the timestamp filter, and
 *   answered with the newest page — indistinguishable from a real page, so
 *   "load more" re-served the same rows forever.
 *
 * These pin the normalization so a future call site cannot reintroduce either
 * shape. The URL is the contract: it is what actually leaves this process.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { messageAPI, setAuthToken } from './api';

const MS = Date.parse('2026-03-04T05:06:07Z');

let fetched: string[] = [];

beforeEach(() => {
  fetched = [];
  setAuthToken('tok');
  (globalThis as any).fetch = vi.fn(async (url: string) => {
    fetched.push(String(url));
    return {
      ok: true,
      status: 200,
      json: async () => [],
      text: async () => '',
      headers: { get: () => 'application/json' },
    };
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as any).fetch;
});

function lastQuery(): URLSearchParams {
  const url = fetched[fetched.length - 1];
  return new URLSearchParams(url.split('?')[1] ?? '');
}

describe('messageAPI.getMessagesAround', () => {
  it('sends epoch milliseconds as ISO, which is what the gateway parses', async () => {
    await messageAPI.getMessagesAround('g_1', MS, 20, 20);
    expect(lastQuery().get('timestamp')).toBe(new Date(MS).toISOString());
  });

  it('leaves an ISO cursor alone', async () => {
    const iso = '2026-03-04T05:06:07.000Z';
    await messageAPI.getMessagesAround('g_1', iso);
    expect(lastQuery().get('timestamp')).toBe(iso);
  });

  it('passes both window sizes through', async () => {
    await messageAPI.getMessagesAround('g_1', MS, 20, 20);
    expect(lastQuery().get('before_limit')).toBe('20');
    expect(lastQuery().get('after_limit')).toBe('20');
  });
});

describe('messageAPI.getMessages', () => {
  it('forwards a message id as before', async () => {
    await messageAPI.getMessages('g_1', 'msg_abc');
    expect(lastQuery().get('before')).toBe('msg_abc');
  });

  it('sends a numeric cursor as ISO, so it cannot be read as a message id', async () => {
    // ChatWindow hands scroll-up its oldest Message.timestamp, which is epoch ms.
    // Forwarding that verbatim made the gateway treat it as an id, fail to find
    // it, and answer with the newest page instead of the previous one.
    await messageAPI.getMessages('g_1', MS, 20);
    expect(lastQuery().get('before')).toBe(new Date(MS).toISOString());
  });

  it('omits before when there is no cursor, so the newest page is asked for', async () => {
    await messageAPI.getMessages('g_1');
    expect(lastQuery().get('before')).toBeNull();
  });

  it('keeps the page size on the URL', async () => {
    await messageAPI.getMessages('g_1', 'msg_abc', 50);
    expect(lastQuery().get('limit')).toBe('50');
  });
});


it('can continue forward from the newest visible message, even for timestamp ties', async () => {
  await messageAPI.getMessages('g_1', undefined, 20, 'm_1+a');
  expect(lastQuery().get('after')).toBe('m_1+a');
  expect(lastQuery().has('before')).toBe(false);
});

it('preserves the exact target while jumping to a mention', async () => {
  await messageAPI.getMessagesAround('g_1', MS, 2, 2, 'm_a/b');
  expect(lastQuery().get('message_id')).toBe('m_a/b');
});
