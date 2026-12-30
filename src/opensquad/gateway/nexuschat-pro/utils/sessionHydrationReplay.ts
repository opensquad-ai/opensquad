import type { ChatMessage } from '../components/ai-chat/MessageBubble';
import {
  absorbAssistantFinalText,
  appendWorkflowEvent,
  foldTaskProcessSinceLastUser,
  sealWorkflowAndAppendAssistantMessage,
  stampThoughtDuration,
  timelineHasWorkflowEvent,
  type TimelineEntry,
  type WorkflowEvent,
} from './aiChatTimeline';

/** A write-ahead log, not a delivery queue: live frames still render immediately. */
export type HydrationReplayItem =
  | { kind: 'workflow'; event: WorkflowEvent; status: string | null }
  | { kind: 'final'; message: ChatMessage }
  | { kind: 'thought_duration'; ms: number };
export type SessionHydrationReplay = Map<string, HydrationReplayItem[]>;

/** Replay one session onto its snapshot, without touching any live run/stream state. */
export function replaySessionHydration(
  snapshot: TimelineEntry[],
  items: readonly HydrationReplayItem[],
): TimelineEntry[] {
  let next = snapshot;
  for (const item of items) {
    if (item.kind === 'thought_duration') {
      next = stampThoughtDuration(next, item.ms);
    } else if (item.kind === 'workflow') {
      // Tool deltas/results are upserts, not duplicates of their matching call.
      if (item.event.type === 'tool_call' || item.event.type === 'tool_result'
        || !timelineHasWorkflowEvent(next, item.event)) {
        next = appendWorkflowEvent(next, item.event, item.status);
      }
    } else {
      const msg = item.message;
      const already = next.some((e) => e.kind === 'message' && (
        (msg.message_id && e.data.message_id === msg.message_id)
        || (e.data.role === msg.role && e.data.content === msg.content)
      ));
      const absorbed = msg.role === 'assistant'
        ? absorbAssistantFinalText(next, msg.content, msg.message_id)
        : null;
      next = absorbed || (already ? next : sealWorkflowAndAppendAssistantMessage(next, msg));
      if (msg.end_task) {
        next = foldTaskProcessSinceLastUser(next.map((e) =>
          e.kind === 'message' && e.data.role === 'assistant'
            && ((msg.message_id && e.data.message_id === msg.message_id) || e.data.content === msg.content)
            ? { ...e, data: { ...e.data, end_task: true } }
            : e,
        ));
      }
    }
  }
  return next;
}
