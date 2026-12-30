/**
 * A pending retry must not outlive the session that scheduled it.
 *
 * ``attemptReconnect`` used to keep its ``setTimeout`` handle nowhere. After a
 * logout (``disconnect()``) the timer still fired, dialled with whatever token
 * was current, and raced the next session's ``connect()``. The server then held
 * two live sockets for one user and every group broadcast arrived twice — the
 * same double-bubble symptom the re-entrancy guard in ``websocket.test.ts``
 * fixed for the StrictMode path.
 *
 * Two directions are pinned here: ``disconnect()`` cancels the timer, and a
 * successful handshake clears it so a stale retry cannot fire behind an OPEN
 * socket.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const sockets: FakeSocket[] = [];

class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: ((e: { code: number; reason: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  sent: string[] = [];
  constructor() {
    sockets.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.readyState = 3;
  }
}

vi.mock('./api', () => ({
  getAuthToken: () => 'tok',
  WS_BASE_URL: 'ws://localhost.test',
}));

import { wsService } from './websocket';

describe('WebSocketService reconnect timer lifecycle', () => {
  let originalWS: unknown;

  beforeEach(() => {
    sockets.length = 0;
    vi.useFakeTimers();
    wsService.disconnect();
    originalWS = (globalThis as any).WebSocket;
    (globalThis as any).WebSocket = FakeSocket;
  });

  afterEach(() => {
    (globalThis as any).WebSocket = originalWS;
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('disconnect cancels a scheduled retry', () => {
    const svc = wsService;
    svc.connect();
    sockets[0].readyState = 3;
    sockets[0].onclose?.({ code: 1006, reason: 'network' });
    expect(sockets).toHaveLength(1);

    svc.disconnect();
    vi.advanceTimersByTime(10_000);

    expect(sockets).toHaveLength(1);
  });

  it('a successful handshake clears the pending retry', () => {
    const svc = wsService;
    svc.connect();
    sockets[0].readyState = 3;
    sockets[0].onclose?.({ code: 1006, reason: 'network' });

    // The retry fires and the new socket opens before the timer's next tick.
    vi.advanceTimersByTime(1_000);
    expect(sockets).toHaveLength(2);
    sockets[1].readyState = 1;
    sockets[1].onopen?.();

    // Nothing else should dial: the retry was consumed, not re-armed.
    vi.advanceTimersByTime(30_000);
    expect(sockets).toHaveLength(2);
  });

  it('does not retry after an auth error', () => {
    const svc = wsService;
    svc.connect();
    sockets[0].readyState = 3;
    sockets[0].onclose?.({ code: 4001, reason: 'invalid token' });

    vi.advanceTimersByTime(30_000);
    expect(sockets).toHaveLength(1);
  });
});
