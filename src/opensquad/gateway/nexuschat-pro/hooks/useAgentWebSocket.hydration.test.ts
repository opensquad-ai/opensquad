// @vitest-environment happy-dom
import React, { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAgentWebSocket, type AgentWebWsCtx } from './useAgentWebSocket';
import { sealWorkflowAndAppendAssistantMessage, type TimelineEntry } from '../utils/aiChatTimeline';

const mocks = vi.hoisted(() => {
  const handlers = new Map<string, Set<(msg: any) => void>>();
  return {
    handlers,
    service: {
      connect: vi.fn(), setActiveSession: vi.fn(), requestTokenStats: vi.fn(),
      onAuthExpired: vi.fn(() => () => {}), onStatusChange: vi.fn(() => () => {}),
      on: vi.fn((type: string, callback: (msg: any) => void) => {
        const callbacks = handlers.get(type) || new Set();
        callbacks.add(callback);
        handlers.set(type, callbacks);
        return () => callbacks.delete(callback);
      }),
    },
    getCurrentSession: vi.fn(), getSessionHistoryPaged: vi.fn(),
  };
});
vi.mock('../services/aiWebSocket', () => ({ getAiWsService: () => mocks.service, releaseAiWsService: vi.fn() }));
vi.mock('../services/api', () => ({ agentSessionAPI: {
  getCurrentSession: mocks.getCurrentSession, getSessionHistoryPaged: mocks.getSessionHistoryPaged,
} }));
vi.mock('../utils/voiceCallPersist', () => ({
  cancelPendingVoiceHangup: vi.fn(), clearVoiceCallPersist: vi.fn(), readVoiceCallPersist: () => null,
  schedulePendingVoiceHangup: vi.fn(), writeVoiceCallPersist: vi.fn(),
}));
vi.mock('../components/ai-chat/OptionsApprovalCard', () => ({ hydrateOptionsProposalsFromEvents: () => [] }));
vi.mock('../components/ai-chat/FollowupSuggestions', () => ({ hydrateFollowupsFromEvents: () => [], parseFollowupSuggestions: () => [] }));
vi.mock('../components/ai-chat/PlanBlock', () => ({ parsePlanContent: () => [] }));

function deferred<T = any>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
const ref = <T,>(current: T) => ({ current });
const user = (content: string): TimelineEntry => ({ kind: 'message', _uid: content, data: { role: 'user', content } });
const session = (messages: any[] = [], events: any[] = []) => ({ messages, events, has_more: false });
const assistant = (content: string, message_id: string) => ({ role: 'assistant', content, message_id });

let root: Root;
let ctx: AgentWebWsCtx;
let buckets: Record<string, TimelineEntry[]>;
let currentRequests: ReturnType<typeof deferred>[];
let targetedRequests: Array<{ sid: string; request: ReturnType<typeof deferred> }>;

// This host supplies the hook's React state boundary, not hydration logic.
// All event handling, snapshot reconstruction, replay and dedup are production code.
async function mount(focus: string | null = 'B', initial: Record<string, TimelineEntry[]> = {}) {
  ctx = {};
  const noop = () => {};
  for (const name of [
    'applyTokenStats', 'cancelStreamFlush', 'clearOutboundTurnPending',
    'pinComposerLanding', 'scheduleRefreshSessionChanges', 'scheduleStreamFlush',
    'setActiveGoal', 'setAgentMode', 'setAgentModeBySession', 'setAgentStatus', 'setBusySessions',
    'setCardNameBySession', 'setCurrentCardName', 'setCurrentSessionId', 'setFollowupSuggestions',
    'setPaging', 'setPagingCursor', 'setIsCompressingContext', 'setIsLoadingSession', 'setIsStreaming',
    'setIsStreamingBySession', 'setModeApprovals', 'setModelName', 'setModelNameBySession',
    'setOptionsProposals', 'setPendingPrimarySessionId', 'setPlanSteps', 'setPrimarySessionId',
    'setReasoningBySession', 'setReasoningEffort', 'setSessionBootstrapped', 'setSessionExpired',
    'setSessionLoadingLabel', 'setSessionTitleUpdate', 'setShellStreams', 'setStreamingText',
    'setStreamingTextBySession', 'setSwitchingModel', 'setSwitchingModelBySession', 'setToolsStage',
    'setTurnStartedMs', 'setViewingHistorySession', 'setWsStatus', 'clearVoiceConnectTimer',
    'armVoiceConnectTimeout', 'setVoiceBindings', 'setVoicePanelOpen', 'setVoiceRealtimeStatus',
    'setVoiceRealtimeError', 'setVoiceTranscript', 'stopAutoTts',
  ]) ctx[name] = vi.fn(noop);
  Object.assign(ctx, {
    agentCurrentSessionIdRef: ref(null), busySessionsRef: ref([]),
    compressionHydrationPendingRef: ref(false), currentSessionIdRef: ref(focus),
    diskSessionLoadedRef: ref(false), eventSidRef: ref(''), filePushDedupRef: ref(new Map()),
    finalizingBySidRef: ref({}), getBootRestoreSessionId: () => '',
    hydrateCurrentSessionRef: ref(null), isHydratingSessionRef: ref(false),
    isStreamingBySessionRef: ref({}), loadingSessionIdRef: ref(null),
    modelSwitchRevertRef: ref(null), newSessionGuardRef: ref(null), newSessionPendingRef: ref(false),
    pageActiveRef: ref(true), pendingFilePushesRef: ref([]), pendingHydrationMediaRef: ref([]),
    pendingHydrationReplayRef: ref(new Map()), pendingPrimarySessionIdRef: ref(null),
    pendingSessionTitleRef: ref(null), refreshSessionChangesRef: ref(noop), repliedBySidRef: ref({}),
    sessionBootstrapDoneRef: ref(false), sessionReloadSeqRef: ref(0), sessionReloadTimerRef: ref(null),
    streamUiFlushTimerRef: ref(null), streamingTextBySessionRef: ref({}), streamingTextRef: ref(''),
    summaryStreamCacheRef: ref(new Map()), turnStartedMsRef: ref(undefined), userStoppedBySidRef: ref({}),
    viewingHistorySessionRef: ref(false), wsServiceRef: ref(null), voicePageHideRef: ref(false),
    voiceResumeProbeRef: ref(false), voiceCaptionRef: ref(''), speakFinalReplyRef: ref(vi.fn()),
    lastAutoSpokenRef: ref(null), t: (key: string) => key,
    finalizeWorkflowAndAddMessage: sealWorkflowAndAppendAssistantMessage,
  });
  ctx.eventSidKey = (sid?: string) => sid || ctx.eventSidRef.current;
  ctx.isSidStopped = (sid?: string) => !!ctx.userStoppedBySidRef.current[ctx.eventSidKey(sid)];
  ctx.isSidFinalizing = (sid?: string) => !!ctx.finalizingBySidRef.current[ctx.eventSidKey(sid)];
  ctx.clearSessionRunState = (sid: string) => {
    delete ctx.streamingTextBySessionRef.current[sid];
    delete ctx.isStreamingBySessionRef.current[sid];
  };
  function Host() {
    const [state, setState] = useState(initial);
    buckets = state;
    ctx.setTimeline = (update: any) => {
      const sid = ctx.eventSidRef.current || ctx.currentSessionIdRef.current;
      setState((prev) => ({ ...prev, [sid]: typeof update === 'function' ? update(prev[sid] || []) : update }));
    };
    useAgentWebSocket('agent-test', ctx);
    return null;
  }
  root = createRoot(document.createElement('div'));
  await act(async () => { root.render(React.createElement(Host)); });
}
async function emit(type: string, sid: string, content: any, extra: Record<string, any> = {}) {
  await act(async () => {
    for (const handler of mocks.handlers.get(type) || []) handler({ type, sid, content, ...extra });
  });
}
async function tick(ms = 20) { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); }
async function resolveCurrent(sid: string, data = session(), index = 0) {
  await act(async () => { currentRequests[index].resolve({ current_session_id: sid, session: data }); });
}
async function hydrate(sid: string, compression = false) {
  await act(async () => {
    ctx.compressionHydrationPendingRef.current = compression;
    ctx.hydrateCurrentSessionRef.current({ targetSid: sid });
  });
}
async function resolveTarget(index: number, data = session()) {
  await act(async () => { targetedRequests[index].request.resolve({ session: data }); });
}
const serialized = (sid: string) => JSON.stringify(buckets[sid] || []);
const messages = (sid: string) => (buckets[sid] || []).filter((e) => e.kind === 'message').map((e) => e.data.content);

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 16));
  vi.stubGlobal('cancelAnimationFrame', (id: number) => clearTimeout(id));
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  mocks.handlers.clear();
  currentRequests = [];
  targetedRequests = [];
  mocks.getCurrentSession.mockReset().mockImplementation(() => {
    const request = deferred(); currentRequests.push(request); return request.promise;
  });
  mocks.getSessionHistoryPaged.mockReset().mockImplementation((_agent: string, sid: string) => {
    const request = deferred(); targetedRequests.push({ sid, request }); return request.promise;
  });
});
afterEach(async () => {
  if (root) await act(async () => { root.unmount(); });
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('real useAgentWebSocket hydration with concurrent sessions', () => {
  it('unknown /current target retains attribution, live delivery, optimistic users and final dedup', async () => {
    await mount(null, { A: [user('optimistic-A')] });
    await emit('thought', 'A', 'reason-A');
    await emit('tool_call', 'A', { id: 'tool-A', name: 'read_A', arguments: {} });
    await emit('tool_call', 'B', { id: 'tool-B', name: 'read_B', arguments: {} });
    await emit('tool_result', 'B', { id: 'tool-B', name: 'read_B', result: 'result-B' });
    await emit('to_user_final', 'B', 'answer-B', { message_id: 'final-B' });
    await emit('to_user_final', 'A', 'answer-A', { message_id: 'final-A' });
    expect(messages('B')).toContain('answer-B'); // no wait for A's HTTP
    await resolveCurrent('A', session([assistant('answer-A', 'final-A')]));
    expect(messages('A').filter((m) => m === 'answer-A')).toHaveLength(1);
    expect(messages('A')).toContain('optimistic-A');
    expect(serialized('A')).toContain('tool-A');
    expect(serialized('A')).toContain('reason-A');
    expect(serialized('A')).not.toContain('tool-B');
    expect(serialized('A')).not.toContain('answer-B');
    expect(serialized('B')).toContain('result-B');
    expect(serialized('B')).not.toContain('answer-A');
    expect(ctx.pendingHydrationReplayRef.current.size).toBe(0);
  });

  it('targeted full replace and compression never clean a sibling or newer-turn stream', async () => {
    await mount('B');
    await resolveCurrent('B');
    for (const compression of [false, true]) {
      const index = targetedRequests.length;
      await hydrate('A', compression);
      await emit('stream', 'B', 'ongoing-B');
      await emit('thought', 'A', `reason-A-${index}`);
      await emit('tool_call_delta', 'A', { id: `call-${index}`, name: 'write_A', arguments: '{' });
      await emit('tool_call', 'A', { id: `call-${index}`, name: 'write_A', arguments: { path: 'a' } });
      await emit('tool_result', 'A', { id: `call-${index}`, name: 'write_A', result: 'done' });
      await emit('to_user_final', 'A', `answer-A-${index}`, { message_id: `final-${index}` });
      await tick(301);
      await emit('stream', 'A', 'new-turn-A');
      const streams = { ...ctx.streamingTextBySessionRef.current };
      const resets = ctx.setIsStreaming.mock.calls.length;
      await resolveTarget(index);
      expect(ctx.currentSessionIdRef.current).toBe('B');
      expect(ctx.streamingTextBySessionRef.current).toEqual(streams);
      expect(ctx.isStreamingBySessionRef.current).toEqual({ A: true, B: true });
      expect(ctx.setIsStreaming.mock.calls.length).toBe(resets);
      expect(messages('A')).toContain(`answer-A-${index}`);
      expect(serialized('A')).toContain(`reason-A-${index}`);
      expect(serialized('A')).toContain('done');
      expect(serialized('B')).not.toContain(`answer-A-${index}`);
    }
  });

  it('three failed HTTP attempts and the bootstrap failsafe preserve both live buckets', async () => {
    await mount('B');
    await emit('thought', 'A', 'failure-reason-A');
    await emit('to_user_final', 'B', 'failure-answer-B', { message_id: 'failure-B' });
    await act(async () => { currentRequests[0].reject(new Error('offline')); });
    await tick(2000);
    await act(async () => { currentRequests[1].reject(new Error('offline')); });
    await tick(4000);
    await tick(6100); // overlay failsafe must not stop the write-ahead log
    await emit('to_user_final', 'A', 'failure-answer-A', { message_id: 'failure-A' });
    expect(ctx.isHydratingSessionRef.current).toBe(true);
    await act(async () => { currentRequests[2].reject(new Error('offline')); });
    expect(messages('A')).toContain('failure-answer-A');
    expect(messages('B')).toContain('failure-answer-B');
    expect(serialized('A')).not.toContain('failure-answer-B');
    expect(ctx.isHydratingSessionRef.current).toBe(false);
    expect(ctx.pendingHydrationReplayRef.current.size).toBe(0);
  });

  it.each(['A', 'B'])('superseding A with %s carries the log and ignores late stale responses', async (replacement) => {
    await mount('B');
    await resolveCurrent('B');
    await hydrate('A');
    await emit('thought', 'A', 'before-supersede-A');
    await emit('to_user_final', 'A', 'before-supersede-answer-A', { message_id: 'supersede-A' });
    await hydrate(replacement);
    await emit('tool_call', 'B', { id: 'supersede-tool-B', name: 'read_B' });
    await resolveTarget(1);
    await resolveTarget(0, session([assistant('STALE-A', 'stale')]));
    expect(messages('A')).toContain('before-supersede-answer-A');
    expect(serialized('A')).toContain('before-supersede-A');
    expect(serialized('A')).not.toContain('STALE-A');
    expect(serialized('A')).not.toContain('supersede-tool-B');
    expect(serialized('B')).toContain('supersede-tool-B');
    expect(serialized('B')).not.toContain('before-supersede-answer-A');
  });

  it('late workflow frames after snapshot commit keep their own sid even when focus changes', async () => {
    await mount('B');
    await resolveCurrent('A');
    await emit('tool_call', 'B', { id: 'late-B', name: 'read_B' });
    ctx.currentSessionIdRef.current = 'A';
    await tick();
    await emit('tool_result', 'B', { id: 'late-B', name: 'read_B', result: 'late-result-B' });
    await emit('response', 'B', 'late-answer-B', { message_id: 'late-final-B' });
    expect(serialized('B')).toContain('late-result-B');
    expect(messages('B')).toContain('late-answer-B');
    expect(serialized('A')).not.toContain('late-B');
  });

  it('stream prose consumed by a tool batch survives a later snapshot', async () => {
    await mount('A');
    await emit('stream', 'A', 'Let me inspect the workspace first.');
    await emit('tool_call', 'A', { id: 'stream-tool-A', name: 'read_A' });
    await tick();
    await emit('to_user_final', 'A', 'Inspection complete.', { message_id: 'stream-final-A' });
    await resolveCurrent('A');
    expect(serialized('A')).toContain('Let me inspect the workspace first.');
    expect(serialized('A')).toContain('stream-tool-A');
    expect(messages('A')).toContain('Inspection complete.');
  });

  it('end_task finals also survive the snapshot and remain folded', async () => {
    await mount();
    await emit('tool_call', 'A', { id: 'end-tool-A', name: 'read_A' });
    await emit('to_user_end_task', 'A', 'end-answer-A', { message_id: 'end-A' });
    await resolveCurrent('A');
    expect(serialized('A')).toContain('end-answer-A');
    expect(serialized('A')).toContain('end-tool-A');
    expect(serialized('A')).toContain('"end_task":true');
  });
});
