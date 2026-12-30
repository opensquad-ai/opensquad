import { useCallback, useMemo, useRef } from 'react';
import { mergeWorkflowBlocks } from '../components/ai-chat/SoloActivityRow';
import type { TimelineEntry, WorkflowBlock } from '../utils/aiChatTimeline';

type Group = { blocks: WorkflowBlock[]; merged: WorkflowBlock };

/** Keep merged groups stable while streaming and let discarded timelines be collected. */
export function useWorkflowGroups(entries: TimelineEntry[]) {
  const lastIncompleteWorkflowIdx = useMemo(() => {
    for (let j = entries.length - 1; j >= 0; j--) {
      const entry = entries[j];
      if (entry.kind === 'workflow' && !entry.data.completed) return j;
    }
    return -1;
  }, [entries]);

  const groups = useRef(new WeakMap<WorkflowBlock, Group>());
  const getMergedWorkflow = useCallback((blocks: WorkflowBlock[]): WorkflowBlock => {
    const head = blocks[0];
    if (blocks.length === 1) return head;
    const hit = groups.current.get(head);
    if (hit && hit.blocks.length === blocks.length && hit.blocks.every((b, k) => b === blocks[k])) {
      return hit.merged;
    }
    const merged = mergeWorkflowBlocks(blocks);
    groups.current.set(head, { blocks, merged });
    return merged;
  }, []);

  return { lastIncompleteWorkflowIdx, getMergedWorkflow };
}
