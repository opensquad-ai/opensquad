/**
 * MobileTabBar — the phone's bottom navigation (reference redesign, 2026-11-12):
 * four fixed destinations — 会话 / 任务 / 定时任务 / 我的.
 *
 * Before this, every destination was squeezed into the phone header as icons or
 * lived only behind drawers; the reference shows the four places a phone user
 * actually goes, as a thumb-reachable bar.
 *
 * ``active`` maps the focused pane's content-tab kind onto these four — the bar
 * reflects where you are instead of being a static decoration.
 */
import React from 'react';
import { Clock, ListTodo, MessageSquare, UserCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';

export type MobileTabId = 'chat' | 'tasks' | 'scheduled' | 'me';

export interface MobileTabBarProps {
  active: MobileTabId;
  onChat: () => void;
  onTasks: () => void;
  onScheduled: () => void;
  onMe: () => void;
}

const TABS: { id: MobileTabId; Icon: typeof MessageSquare; labelKey: string; fallback: string }[] = [
  { id: 'chat', Icon: MessageSquare, labelKey: 'mobileTab.chat', fallback: '会话' },
  { id: 'tasks', Icon: ListTodo, labelKey: 'taskPanel.title', fallback: '任务' },
  { id: 'scheduled', Icon: Clock, labelKey: 'aiChat.scheduleLabel', fallback: '定时任务' },
  { id: 'me', Icon: UserCircle, labelKey: 'mobileTab.me', fallback: '我的' },
];

export const MobileTabBar: React.FC<MobileTabBarProps> = ({ active, onChat, onTasks, onScheduled, onMe }) => {
  const { t } = useTranslation();
  const handlers: Record<MobileTabId, () => void> = {
    chat: onChat,
    tasks: onTasks,
    scheduled: onScheduled,
    me: onMe,
  };
  return (
    <nav
      data-testid="mobile-tab-bar"
      className="shrink-0 bg-panel border-t border-border/60 pb-[env(safe-area-inset-bottom)]"
    >
      <div className="grid grid-cols-4">
        {TABS.map(({ id, Icon, labelKey, fallback }) => {
          const isActive = id === active;
          return (
            <button
              key={id}
              type="button"
              data-testid={`mobile-tab-${id}`}
              onClick={handlers[id]}
              aria-current={isActive ? 'page' : undefined}
              className={`flex flex-col items-center gap-0.5 py-1.5 transition-colors ${
                isActive ? 'text-textMain' : 'text-textMuted/70'
              }`}
            >
              <span
                className={`flex h-7 w-12 items-center justify-center rounded-full ${
                  isActive ? 'bg-black/[0.08] dark:bg-white/[0.14]' : ''
                }`}
              >
                <Icon size={17} strokeWidth={isActive ? 2 : 1.6} />
              </span>
              <span className="text-[10px] leading-none">{t(labelKey, { defaultValue: fallback })}</span>
            </button>
          );
        })}
      </div>
    </nav>
  );
};
