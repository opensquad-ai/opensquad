/** Hide generated titles in the UI only. Keep the exact ID for lookups and exports. */
export function sessionDisplayName(
  id: string, title: string | undefined | null, draft: string, updates: string, tabTitle?: string,
) {
  // The first list refresh can return just the ID while the tab already has the first prompt.
  const stored = title?.trim();
  const label = stored && stored !== id ? stored : tabTitle?.trim();
  if (!label || label === id) return draft;
  if (/^\[BOOT_ONLINE\]\s/.test(label)) return updates;
  return label;
}
