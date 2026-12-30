// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { getAiWsService, releaseAiWsService } from '../../services/aiWebSocket';
import { pendingQueueKey, usePendingQueue, type PendingDelivery } from './usePendingQueue';

afterEach(() => {
  releaseAiWsService('agent');
  vi.restoreAllMocks();
  sessionStorage.clear();
});

describe('pending delivery', () => {
  it('recovers a parked turn on refresh, isolates users and waits for the matching ack', async () => {
    const item = { id:'queued', text:'中文', sessionId:'one', images:[], attachments:[], fileAtts:[] };
    type Row = typeof item & PendingDelivery;
    const warn = vi.fn();
    let queue!: ReturnType<typeof usePendingQueue<Row>>;
    function Probe({ user }: {user:string}) {
      queue = usePendingQueue<Row>(user, 'agent', warn);
      return null;
    }
    const root = createRoot(document.createElement('div'));
    const show = (user:string) => act(async () => { root.render(createElement(Probe, {user})); });
    await show('A');
    await act(async () => {
      expect(queue.setPendingMessages([item])).toBe(true);
      expect(sessionStorage.getItem(pendingQueueKey('A', 'agent'))).toContain('中文');
    });
    await show('B');
    expect(queue.pendingMessages).toHaveLength(0);
    await show('A');
    expect(queue.pendingMessages).toEqual([item]);
    await act(async () => { queue.setPendingMessages([{...item, delivery:'sending'}]); });
    await act(async () => { root.render(null); });
    await show('A');
    expect(queue.pendingMessages[0].delivery).toBe('unknown');
    await act(async () => { queue.onChatReceipt({ session_id:'two', client_id:item.id, accepted:true }); });
    expect(queue.pendingMessages).toHaveLength(1);
    await act(async () => { queue.onChatReceipt({ session_id:'one', client_id:item.id, accepted:true }); });
    expect(queue.pendingMessages).toHaveLength(0);
    vi.spyOn(Storage.prototype,'setItem').mockImplementation(() => { throw new Error('quota'); });
    expect(queue.setPendingMessages([item])).toBe(false);
    expect(warn).toHaveBeenCalled();
    expect(queue.pendingMessages).toHaveLength(0);
    await act(async () => root.unmount());
  });

  it('retains the failed head and entire tail, refusing overflow without evicting messages', () => {
    const service = getAiWsService('agent');
    const internals = service as unknown as {
      agentId:string; status:string; ws:unknown; _flushPendingOutbound:()=>void;
    };
    const received: string[] = [];
    const socket = { readyState:WebSocket.CONNECTING as number, close:vi.fn(), send(raw:string) {
      const id = JSON.parse(raw).client_id;
      if (id === '2' && !socket.close.mock.calls.length) throw new Error('disconnected');
      received.push(id);
    } };
    Object.assign(internals,{agentId:'agent',status:'connecting',ws:socket});
    const send = (i:number) => service.sendMessage('text',undefined,undefined,{client_id:String(i)});
    for (let i=1;i<=32;i++) expect(send(i)).toBe(true);
    expect(send(33)).toBe(false);
    socket.readyState=WebSocket.OPEN;
    internals._flushPendingOutbound();
    expect(received).toEqual(['1']);
    internals._flushPendingOutbound();
    expect(received).toEqual(Array.from({length:32},(_,i)=>String(i+1)));
  });
});
