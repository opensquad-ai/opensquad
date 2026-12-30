import type { CollabBoardItem, PlanSnapshot } from '../services/api';

// upsert_item archives the overwritten item by (author, type, key). Save
// explicitly only when a new web edit takes over a different author's plan.
export function needsPlanBackup(
  current: Pick<CollabBoardItem, 'agent_id' | 'item_key' | 'content'> | undefined,
  next: string,
): boolean {
  return !!current?.content && current.content !== next &&
    (current.agent_id !== 'web_user' || current.item_key !== 'plan');
}

// Older clients saved the same revision to both plan_history and snapshots.
// Keep the most recent copy without hiding later reversions or deleting files.
export function visibleRevisions(snapshots: PlanSnapshot[]): PlanSnapshot[] {
  return snapshots.filter((item, index) => {
    if (!index) return true;
    const previous = snapshots[index - 1];
    return item.content !== previous.content ||
      !(Math.abs(Date.parse(previous.saved_at) - Date.parse(item.saved_at)) < 1000);
  });
}
