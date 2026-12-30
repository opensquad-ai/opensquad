/**
 * MobileTopBar — the phone header, redesigned to the reference (2026-11-12):
 * one quiet row — ☰ sessions · title · ＋ new · ⋯ everything else.
 *
 * What it deliberately REPLACES on the phone: the desktop header's workspace
 * tab strip, status badges and file/mode buttons were squeezed into two cramped
 * lines. Workspaces and files stay reachable — they moved into the ⋯ menu —
 * but they no longer fight the title for space.
 *
 * Title priority: the open session's name first (that is what the operator is
 * reading), falling back to the agent name — mirrors the reference where the
 * header names the conversation, not the app.
 */
import React, { useEffect, useRef, useState } from 'react';
import { MoreHorizontal, PanelLeft, Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';

export interface MobileTopBarProps {
  /** Session title, or the agent name when no session is open yet. */
  title: string;
  /** Small muted line under the title (workspace name). */
  subtitle?: string;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  onNewSession: () => void;
  onOpenScheduled: () => void;
  onOpenTasks: () => void;
  onOpenFiles: () => void;
  onOpenStats: () => void;
  onOpenSettings?: () => void;
  uiMode: string;
  onToggleUiMode: () => void;
}

export const MobileTopBar: React.FC<MobileTopBarProps> = ({
  title,
  subtitle,
  sidebarOpen,
  onToggleSidebar,
  onNewSession,
  onOpenScheduled,
  onOpenTasks,
  onOpenFiles,
  onOpenStats,
  onOpenSettings,
  uiMode,
  onToggleUiMode,
}) => {
  const { t } = useTranslation();
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  // Tap-outside close: the menu is absolutely positioned, so a click elsewhere
  // must dismiss it or it floats over the conversation forever.
  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [menuOpen]);

  const items: { key: string; label: string; onClick: () => void }[] = [
    { key: 'scheduled', label: t('aiChat.scheduledTasks'), onClick: onOpenScheduled },
    { key: 'tasks', label: t('taskPanel.title'), onClick: onOpenTasks },
    { key: 'files', label: t('aiChat.chat.files', { defaultValue: '项目文件' }), onClick: onOpenFiles },
    { key: 'stats', label: t('agentTokenStats.menuLabel'), onClick: onOpenStats },
    {
      key: 'mode',
      label:
        uiMode === 'solo'
          ? t('aiChat.uiModeClassic', { defaultValue: '切到 Work 界面' })
          : t('aiChat.uiModeSolo', { defaultValue: '切到 Code 界面' }),
      onClick: onToggleUiMode,
    },
  ];
  if (onOpenSettings) {
    items.push({ key: 'settings', label: t('nav.settings', { defaultValue: '设置' }), onClick: onOpenSettings });
  }

  return (
    <div className="h-12 px-1.5 flex items-center gap-1 bg-panel border-b border-border/40 shrink-0" data-testid="mobile-top-bar">
      <button
        type="button"
        data-testid="mobile-topbar-sessions"
        onClick={onToggleSidebar}
        aria-label={sidebarOpen ? t('aiChat.closeSessions', { defaultValue: '关闭会话列表' }) : t('aiChat.openSessions', { defaultValue: '会话列表' })}
        className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full text-textMain active:bg-black/[0.06] dark:active:bg-white/10"
      >
        <PanelLeft size={19} strokeWidth={1.75} />
      </button>

      <div className="flex min-w-0 flex-1 flex-col justify-center leading-tight">
        <div className="min-w-0 truncate text-[15px] font-semibold text-textMain" data-testid="mobile-topbar-title">
          {title}
        </div>
        {subtitle ? (
          <div className="min-w-0 truncate text-[11px] text-textMuted">{subtitle}</div>
        ) : null}
      </div>

      <button
        type="button"
        data-testid="mobile-topbar-new"
        onClick={onNewSession}
        aria-label={t('aiChat.newChat')}
        title={t('aiChat.newChat')}
        className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full text-textMain active:bg-black/[0.06] dark:active:bg-white/10"
      >
        <Plus size={20} strokeWidth={1.75} />
      </button>

      <div className="relative shrink-0" ref={menuRef}>
        <button
          type="button"
          data-testid="mobile-topbar-more"
          onClick={() => setMenuOpen((v) => !v)}
          aria-label={t('aiChat.more', { defaultValue: '更多' })}
          className="flex h-10 w-10 items-center justify-center rounded-full text-textMain active:bg-black/[0.06] dark:active:bg-white/10"
        >
          <MoreHorizontal size={20} strokeWidth={1.75} />
        </button>
        {menuOpen ? (
          <div
            data-testid="mobile-topbar-menu"
            className="absolute right-0 top-11 z-50 w-44 overflow-hidden rounded-xl border border-border bg-panel py-1 shadow-lg"
          >
            {items.map((item) => (
              <button
                key={item.key}
                type="button"
                onClick={() => {
                  setMenuOpen(false);
                  item.onClick();
                }}
                className="block w-full px-3 py-2 text-left text-[13px] text-textMain active:bg-black/[0.05] dark:active:bg-white/10"
              >
                {item.label}
              </button>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
};
