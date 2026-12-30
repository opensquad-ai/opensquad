/**
 * Phone chrome redesign (2026-11-12, reference: ChatGPT-style mobile app).
 *
 * The old phone header squeezed the desktop header into two cramped lines —
 * workspace tab strip, status badges, file/mode buttons all fighting for 390px.
 * The redesign gives the phone a quiet top bar (☰ · title · ＋ · ⋯) and a
 * bottom tab bar with the four places a phone user actually goes.
 *
 * These guards keep the redesign from regressing into clutter or from leaking
 * onto the desktop layout.
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { sessionDisplayName } from '../../utils/sessionDisplay';

const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, '../..', rel), 'utf8');

describe('session display names', () => {
  const display = (title?: string) => sessionDisplayName('20261230_001', title, '新对话', '智能体通知');

  it('keeps internal IDs and automatic notifications out of the title', () => {
    expect(display(undefined)).toBe('新对话');
    expect(display(' 20261230_001 ')).toBe('新对话');
    expect(display('[BOOT_ONLINE] demo is ready')).toBe('智能体通知');
  });

  it('uses a provisional tab title until the list has an actual title', () => {
    expect(sessionDisplayName('id', 'id', '新对话', '通知', '检查改动')).toBe('检查改动');
    expect(sessionDisplayName('id', '需求评审', '新对话', '通知', '检查改动')).toBe('需求评审');
  });

  it('preserves user titles including timestamps and quoted events', () => {
    expect(display('20261230_001 的记录')).toBe('20261230_001 的记录');
    expect(display('检查 [BOOT_ONLINE] 事件')).toBe('检查 [BOOT_ONLINE] 事件');
  });
});
describe('phone top bar', () => {
  it('M1 the cramped desktop header is gone from the phone', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).not.toContain('md:hidden h-12 pl-0.5 pr-1');
    // The workspace strip no longer occupies the header unconditionally — it
    // only pays its row when several workspaces are open.
    expect(src).toMatch(/openWorkspaceIds\.length > 1 \? \([\s\S]{0,120}<div className="px-1\.5 pb-1">/);
  });

  it('M2 the phone header renders the redesigned top bar with a sane title', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).toContain('<MobileTopBar');
    expect(src).toContain('sessionDisplayName(sidebarSelectedSessionId, tabSessionTitles[sidebarSelectedSessionId]');
    expect(src).toContain(': agentProfile?.agent_name || agentId}');
    expect(src).toContain('onToggleSidebar={toggleSessionSidebar}');
    expect(src).toContain('onNewSession={handleNewSessionInWorkspace}');
  });

  it('M3 the ⋯ menu keeps every destination reachable, with its label', () => {
    const src = read('components/ai-chat/MobileTopBar.tsx');
    for (const marker of ['onOpenScheduled', 'onOpenTasks', 'onOpenFiles', 'onOpenStats', 'onToggleUiMode']) {
      expect(src, marker).toContain(marker);
    }
    // A destination whose label was blanked is invisible even though the
    // handler is still wired — bind the check to label + handler together.
    expect(src).toMatch(/key: 'scheduled', label: t\('aiChat\.scheduledTasks'\), onClick: onOpenScheduled/);
    expect(src).toMatch(/key: 'tasks', label: t\('taskPanel\.title'\), onClick: onOpenTasks/);
    // The menu floats over the conversation — it must dismiss on outside taps.
    expect(src).toContain("window.addEventListener('pointerdown', onDown, true)");
  });

  it('M4 no locale files were touched for the new chrome', () => {
    const top = read('components/ai-chat/MobileTopBar.tsx');
    const tab = read('components/ai-chat/MobileTabBar.tsx');
    expect(top).toContain('defaultValue');
    expect(tab).toContain('defaultValue');
  });
});

describe('phone bottom tab bar', () => {
  it('M5 exactly four destinations, thumb-reachable', () => {
    const src = read('components/ai-chat/MobileTabBar.tsx');
    expect(src).toContain("data-testid={`mobile-tab-${id}`}");
    expect(src.match(/id: '(chat|tasks|scheduled|me)'/g)?.length).toBe(4);
    expect(src).toContain('pb-[env(safe-area-inset-bottom)]');
  });

  it('M6 it mounts on the compact layout only, wired to real handlers', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).toMatch(/\{isCompactLayout && activeWorkspace \? \([\s\S]{0,200}<MobileTabBar/);
    expect(src).toContain('onMe={() => onOpenSettings?.()}');
    expect(src).toContain('onTasks={handleOpenTasks}');
    expect(src).toContain('onScheduled={handleOpenScheduledTasks}');
  });

  it('M7 the lit tab follows the focused pane, not a constant', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).toContain('const mobileActiveTab: MobileTabId = useMemo(');
    expect(src).toContain("if (tab?.kind === 'scheduled-tasks') return 'scheduled';");
    expect(src).toContain("if (tab?.kind === 'tasks') return 'tasks';");
  });
});
