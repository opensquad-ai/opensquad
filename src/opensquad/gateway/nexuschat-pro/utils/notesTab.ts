/**
 * Open the notes pad as a content TAB (not a drawer).
 *
 * The pads are ordinary tabs like 定时任务 / 任务面板, so this is a one-line
 * event: AIChatPage owns `openContentTab` and the workspace/pane ids, and the
 * rail + sidebar only know which scope they want.
 */
export const OPEN_NOTES_TAB_EVENT = 'opensquad-open-notes';

export interface OpenNotesTabDetail {
  /** "" (all) | "user" | "agent:<id>" | "group:<id>" */
  scope: string;
  /** Display label for the row that was clicked (used by the page header). */
  title?: string;
}

export function openNotesTab(scope: string, title = ''): void {
  const detail: OpenNotesTabDetail = { scope: scope || 'user', title };
  window.dispatchEvent(new CustomEvent(OPEN_NOTES_TAB_EVENT, { detail }));
}
