// @vitest-environment node
/**
 * Static guard: Agent Web (Work / Code) on a phone.
 *
 * WHY THIS EXISTS
 * ---------------
 * On a 390px screen the desktop chrome stacked five rows before the content
 * (title + workspace chips + 11 tab-tool icons + browser profile row + URL row
 * + quick-link row) and pushed the actual chat/page out of view. Reported
 * 2026-10-28 with a phone photo next to WorkBuddy / TRAE references; the agreed
 * shape is: one header line (drawer + title + 「工作区 · 会话」 + files), a
 * single row of tabs with ⋯ for everything else, a one-row browser toolbar,
 * and the finished tool flow folded into 「已…」 → bottom 「过程」 sheet.
 *
 * WHAT THIS FILE LOCKS
 * --------------------
 *   R1  the phone header exists, is the only chrome below md, and carries the
 *       workspace dropdown + session subtitle
 *   R2  the desktop header row is `hidden md:flex` (phones never render both)
 *   R3  the tab bar's compact mode hides new/terminal/browser/split and keeps
 *       both in the ⋯ menu
 *   R4  the pane shell feeds the compact flag from the app's 767px breakpoint
 *   R5  the browser pane's phone chrome keeps only the URL row; profile switch,
 *       quick links and notes move into the ⋯ menu
 *   R6  a finished turn's steps render into ProcessSheet on a phone; live turns
 *       still expand inline
 *   R7  a turn running in another session surfaces a phone-only banner that
 *       opens that session (cross-device sync hint), and the evidence it keys
 *       off is still written for non-focused sids
 *   R8  on a phone the page's current-session pointer follows the tab the
 *       operator is looking at, so every live signal (turn timer, stop button,
 *       "thinking") is keyed to the visible session
 *   R9  a live tool-flow header can always compute an elapsed time, even when
 *       neither the page timer nor `started_ms` reached the block
 *
 * Known limits: reads class strings and JSX text, not rendered geometry.
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(__dirname, '../..');
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const PAGE = read('components/AIChatPage.tsx');
const TABBAR = read(path.join('components', 'ai-chat', 'ContentTabBar.tsx'));
const SHELL = read(path.join('components', 'ai-chat', 'WorkspacePaneShell.tsx'));
const BROWSER = read(path.join('components', 'ai-chat', 'BrowserPanel.tsx'));
const ACTIVITY = read(path.join('components', 'ai-chat', 'SoloActivityRow.tsx'));
const SHEET = read(path.join('components', 'ai-chat', 'ProcessSheet.tsx'));
const WS_BAR = read(path.join('components', 'ai-chat', 'WorkspaceTabBar.tsx'));
const TOPBAR = read(path.join('components', 'ai-chat', 'MobileTopBar.tsx'));
const WS_HOOK = read(path.join('hooks', 'useAgentWebSocket.ts'));

describe('phone Agent Web chrome guard', () => {
  it('R1: the phone header is the redesigned top bar, naming the open session', () => {
    // 2026-11-12 redesign: the cramped two-line header became MobileTopBar
    // (☰ · title · ＋ · ⋯). The old md:hidden h-12 block no longer exists.
    expect(PAGE, 'the redesigned phone top bar is not mounted').toContain('<MobileTopBar');
    expect(PAGE, 'the phone header lost the session drawer button').toMatch(
      /<MobileTopBar[\s\S]{0,600}onToggleSidebar=\{toggleSessionSidebar\}/,
    );
    expect(TOPBAR, 'the top bar stopped naming the open session').toContain(
      'mobile-topbar-title',
    );
    expect(PAGE, 'the page no longer feeds the session title').toContain('title={');
    // Workspace switching survives the redesign — conditional row, so a phone
    // with a single workspace keeps the one-line header.
    expect(PAGE, 'workspace switching is unreachable on the phone').toMatch(
      /openWorkspaceIds\.length > 1 \?[\s\S]{0,200}<WorkspaceTabBar\s+compact/,
    );
    expect(WS_BAR, 'WorkspaceTabBar lost its compact trigger').toContain(
      'data-testid="workspace-switch-compact"',
    );
  });

  it('R2: the desktop header row is hidden below md', () => {
    expect(PAGE, 'the desktop chrome still renders on phones').toMatch(
      /className="hidden md:flex h-11 /,
    );
  });

  it('R3: compact tab bar hides the tool icons and keeps them in ⋯', () => {
    expect(TABBAR, 'the tab bar lost its compact mode').toMatch(/compact\?:\s*boolean/);
    for (const [anchor, label] of [
      ['{compact ? null : (\n      <button', 'new-session button'],
    ] as const) {
      expect(TABBAR, `the ${label} is not gated on compact`).toContain(anchor);
    }
    expect(TABBAR, 'terminal/browser shortcuts are not gated on compact').toContain(
      '{onOpenView && !compact ? (',
    );
    expect(TABBAR, 'split buttons are not gated on compact').toContain(
      '{compact ? null : (\n        <>',
    );
    expect(TABBAR, 'the ⋯ menu lost the compact new-session entry').toContain(
      'data-testid="tabbar-new-session"',
    );
    expect(TABBAR, 'the ⋯ menu lost the compact close-tab entry').toContain(
      'data-testid="tabbar-close-active"',
    );
  });

  it('R3b: every tab keeps a visible × on a phone (touch has no hover)', () => {
    // The tab × used to be `opacity-0 group-hover:opacity-100` only, i.e. invisible
    // on touch — a file tab opened from the tool flow could not be closed, so the
    // user could not get back to the session tab.
    const start = TABBAR.indexOf('draggable={false}');
    expect(start, 'the tab close button markup changed shape — re-anchor R3b').toBeGreaterThan(-1);
    const closeBlock = TABBAR.slice(start, TABBAR.indexOf('</button>', start));
    // Wrapping the button in `{compact ? null : (…)}` (the pre-fix shape) hides it
    // again — the wrapper sits before the slice, so match it on the whole file.
    expect(
      TABBAR,
      'the close button is nulled out in compact mode again',
    ).not.toMatch(/\{compact \? null : \(\s*<button[\s\S]{0,160}?draggable=\{false\}/);
    const compactBranch = /className=\{\s*compact\s*\?\s*'([^']*)'/.exec(closeBlock);
    expect(compactBranch, 'the close class is no longer a compact ternary').toBeTruthy();
    expect(compactBranch![1], 'the phone close button lost its touch-sized box').toContain(
      'h-6 w-6',
    );
    expect(compactBranch![1], 'the phone close button is hover-gated').not.toContain('opacity-0');
    // Desktop keeps the hover-only affordance.
    expect(closeBlock, 'desktop lost its hover-reveal ×').toContain(
      'opacity-0 group-hover:opacity-100',
    );
  });

  it('R4: the pane shell derives compact from the app breakpoint hook', () => {
    expect(SHELL, 'the pane shell no longer reads the compact breakpoint').toContain(
      'useIsCompactAgentWeb()',
    );
    expect(SHELL, 'the pane shell no longer passes compact to the tab bar').toContain(
      'compact={compactChrome}',
    );
  });

  it('R5: the browser pane keeps a single URL row on phones', () => {
    expect(BROWSER, 'the profile/cookie row still renders on phones').toContain(
      '{agentId && !compactChrome ? (',
    );
    expect(BROWSER, 'quick links still take a row on phones').toContain(
      'links.length && !compactChrome',
    );
    expect(BROWSER, 'the phone URL row lost its ⋯ menu').toContain(
      'data-testid="browser-more"',
    );
    // The two rows that must NOT appear behind a phone: links and the note.
    expect(BROWSER, 'the browser note row still renders on phones').toContain(
      '{compactChrome ? null : (',
    );
  });

  it('R6: finished tool flow opens the 「过程」 sheet on phones, live stays inline', () => {
    expect(ACTIVITY, 'the phone sheet mode is gone').toMatch(
      /const sheetMode = compactFlow && !isLiveTurn/,
    );
    expect(ACTIVITY, 'the sheet is not rendered for the full step branch').toContain(
      '<ProcessSheet open={sheetOpen}',
    );
    expect(SHEET, 'ProcessSheet lost its backdrop-close').toMatch(
      /os-sheet-backdrop[\s\S]{0,200}onClick={onClose}/,
    );
    expect(SHEET, 'ProcessSheet lost its close control').toContain(
      'data-testid="process-sheet-close"',
    );
    // Live turns must not be trapped behind the sheet.
    expect(ACTIVITY, 'live turns no longer stream inline').toMatch(
      /sheetMode[\s\S]{0,400}<Collapse open=\{outerOpen\}>/,
    );
  });

  it('R7: another session streaming raises a phone-only banner that opens it', () => {
    // Why: the gateway forwards every device's frames, but this client files them
    // by sid — a turn started on the desktop while the phone sits in another
    // session produced no on-screen evidence at all, so the phone looked frozen.
    // Desktop keeps no banner: its session list and panes already show the turn.
    expect(PAGE, 'the remote-session hint is no longer phone-gated').toMatch(
      /if \(!isCompactLayout\) return null;\s*\n\s*const cur = currentSessionId/,
    );
    // It must key off *other* sids. Re-including the focused one would paint the
    // banner over the very conversation the user is already watching.
    expect(PAGE, 'the banner counts the focused session as remote').toContain(
      'streamingSessionIds.filter((sid) => sid && sid !== cur)',
    );
    // Evidence source: a `stream` frame whose sid is not the focused session has
    // to record busy state. Panes drop the frame; the bookkeeping must not, or
    // the banner can never fire. Both marks must sit adjacent in the same `if
    // (sid)` scope, with no focused-sid guard in front of them.
    const busyMark =
      'isStreamingBySessionRef.current = { ...isStreamingBySessionRef.current, [sid]: true };';
    const at = WS_HOOK.indexOf(busyMark);
    expect(at, 'the per-session busy mark is gone — the banner can never fire').toBeGreaterThan(-1);
    expect(WS_HOOK, 'the stream buffer mark and the busy mark drifted apart').toMatch(
      /streamingTextBySessionRef\.current = \{ \.\.\.streamingTextBySessionRef\.current, \[sid\]:[^\n]*\n\s*isStreamingBySessionRef\.current = \{ \.\.\.isStreamingBySessionRef\.current, \[sid\]: true \};/,
    );
    // The marks live under `if (sid) {` — the frame's own sid, never the focused
    // one. Anchor on that line rather than a char window so a guard inserted in
    // between (or folded into it) is caught.
    const scopeStart = WS_HOOK.lastIndexOf('if (sid) {', at);
    expect(scopeStart, 'the stream handler no longer guards on the frame sid').toBeGreaterThan(-1);
    expect(
      WS_HOOK.slice(scopeStart, at),
      'the busy mark is re-gated on the focused session',
    ).not.toMatch(/currentSessionIdRef/);
    // Render + click-through: the banner must sit inside the phone pane and open
    // the session through the same entry point the sidebar uses.
    expect(PAGE, 'the remote-session banner is not rendered').toContain(
      'data-testid="remote-session-banner"',
    );
    expect(PAGE, 'the banner is not click-through to the streaming session').toMatch(
      /data-testid="remote-session-banner"\s*\n\s*onClick=\{\(\) => handleSidebarViewSession\(remoteStreamingSessionId\)\}/,
    );
    expect(PAGE, 'the banner renders unconditionally').toContain(
      '{remoteStreamingSessionId ? (',
    );
  });

  it('R8: the phone pointer follows the visible tab, not the agent\'s last session', () => {
    // Why: the desktop opened a new chat, the phone restored its old tab while
    // `currentSessionId` still named the agent's current session. `isFocusedTurn`
    // compares against that pointer, so a 7-minute turn rendered with no ticking
    // time and no Stop button — the session the operator watched was never "focused".
    expect(PAGE, 'the pointer no longer follows the focused pane\'s session tab').toContain(
      "const sid = (sidebarSelectedSessionId || '').trim();",
    );
    // Phone-only: desktop keeps its pointer pinned to the focused pane.
    expect(PAGE, 'the pointer sync is not gated on the phone layout').toMatch(
      /useEffect\(\(\) => \{\s*\n\s*if \(!isCompactLayout\) return;\s*\n\s*const sid = \(sidebarSelectedSessionId/,
    );
    // A new chat clears the pointer before its tab exists — adopting the tab we
    // are leaving would drag it back and strand the new session.
    expect(PAGE, 'the new-chat guard was dropped from the pointer sync').toMatch(
      /if \(newSessionPendingRef\.current\) return;\s*\n\s*currentSessionIdRef\.current = sid;/,
    );
    expect(PAGE, 'the pointer sync no longer adopts the tab session').toMatch(
      /sidebarSelectedSessionId[\s\S]{0,600}setCurrentSessionId\(sid\)/,
    );
  });

  it('R9: a live tool-flow header always has a start to count from', () => {
    // Without a start the live header drops "· 12s" and the turn reads as stalled.
    expect(ACTIVITY, 'the first-event start fallback is gone').toMatch(
      /function firstEventStartedMs\(block: WorkflowBlock\): number \| undefined/,
    );
    expect(ACTIVITY, 'the live branch no longer uses the start hint').toMatch(
      /const liveStartMs = turnStartedMs\s*\n\s*\?\? \(typeof block\.started_ms === 'number'[^\n]*\n\s*\?\? firstEventStartedMs\(block\);/,
    );
    expect(ACTIVITY, 'the live branch ignores liveStartMs').toMatch(
      /if \(stillLive\) \{\s*\n\s*if \(liveStartMs != null\) \{/,
    );
  });
});
