/**
 * ContentTabBar — L2 session + file tabs + split / close-all actions.
 * Many tabs shrink equally (browser-style) instead of horizontal scrolling.
 * Tabs support smooth drag-and-drop reordering (does not trigger file-upload overlay).
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Clock,
  Columns2,
  FileCode2,
  FileDiff,
  Files,
  FileText,
  Globe,
  ListTodo,
  MoreHorizontal,
  MessageSquare,
  Plus,
  StickyNote,
  Rows2,
  Terminal,
  X,
} from 'lucide-react';
import type { ContentTab } from '../../utils/workspaceStore';
import { contentTabKey } from '../../utils/workspaceStore';
import { PANE_VIEWS, PANE_VIEW_SHORTCUT, type PaneViewId } from '../../utils/paneViews';

export const OPENSQUAD_TAB_MIME = 'application/x-opensquad-tab';

export type ContentTabLabel = {
  tab: ContentTab;
  title: string;
  dirty?: boolean;
};

interface ContentTabBarProps {
  tabs: ContentTabLabel[];
  activeKey: string | null;
  onSelect: (tab: ContentTab) => void;
  onClose: (tab: ContentTab) => void;
  onNewSession: () => void;
  /** Reorder: move `from` tab to the position of `to`. */
  onReorder?: (from: ContentTab, to: ContentTab) => void;
  /** Left-right split */
  onSplitRow?: () => void;
  /** Up-down split */
  onSplitCol?: () => void;
  canSplit?: boolean;
  onCloseAll?: () => void;
  onClosePane?: () => void;
  canClosePane?: boolean;
  /** Open one of the pane's views (terminal, browser, …) from the overflow menu. */
  onOpenView?: (view: PaneViewId) => void;
  /**
   * Phone chrome: tabs + one ⋯. New session, the terminal/browser shortcuts and
   * the split actions all need a menu here — 11 icon buttons in a 390px row was
   * the densest strip on the page.
   */
  compact?: boolean;
}

function TabIcon({ kind }: { kind: ContentTab['kind'] }) {
  if (kind === 'session') return <MessageSquare size={13} className="text-primary shrink-0" />;
  if (kind === 'scheduled-tasks') return <Clock size={12} className="text-primary shrink-0" />;
  if (kind === 'tasks') return <ListTodo size={12} className="text-primary shrink-0" />;
  if (kind === 'notes') return <StickyNote size={12} className="text-amber-500 shrink-0" />;
  // The two tools that live beside the files: a shell and a browser view.
  if (kind === 'terminal') return <Terminal size={12} className="text-emerald-500 shrink-0" />;
  if (kind === 'browser') return <Globe size={13} className="text-primary shrink-0" />;
  return <FileCode2 size={12} className="text-amber-500 shrink-0" />;
}

function moveKey(keys: string[], fromKey: string, toKey: string): string[] {
  if (fromKey === toKey) return keys;
  const fromIdx = keys.indexOf(fromKey);
  const toIdx = keys.indexOf(toKey);
  if (fromIdx < 0 || toIdx < 0) return keys;
  const next = [...keys];
  const [moved] = next.splice(fromIdx, 1);
  next.splice(toIdx, 0, moved);
  return next;
}

export const ContentTabBar: React.FC<ContentTabBarProps> = ({
  tabs,
  activeKey,
  onSelect,
  onClose,
  onNewSession,
  onReorder,
  onSplitRow,
  onSplitCol,
  canSplit = true,
  onCloseAll,
  onClosePane,
  canClosePane = false,
  onOpenView,
  compact = false,
}) => {
  const { t } = useTranslation();
  const [menuOpen, setMenuOpen] = useState(false);
  const [dragKey, setDragKey] = useState<string | null>(null);
  const [overKey, setOverKey] = useState<string | null>(null);
  /** Live preview order while dragging (smooth, not jump-on-drop only). */
  const [previewKeys, setPreviewKeys] = useState<string[] | null>(null);
  const dragKeyRef = useRef<string | null>(null);
  const didDragRef = useRef(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const rowRef = useRef<HTMLDivElement>(null);
  const tabElsRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const prevRectsRef = useRef<Map<string, DOMRect>>(new Map());
  /** 自定义拖拽 ghost（只横移）+ 其 document 级 dragover 监听清理器 */
  const dragGhostRef = useRef<HTMLDivElement | null>(null);
  const dragGhostCleanupRef = useRef<(() => void) | null>(null);

  const propKeys = useMemo(() => tabs.map((t) => contentTabKey(t.tab)), [tabs]);
  const byKey = useMemo(() => {
    const m = new Map<string, ContentTabLabel>();
    for (const item of tabs) m.set(contentTabKey(item.tab), item);
    return m;
  }, [tabs]);

  const displayKeys = previewKeys || propKeys;

  // FLIP: animate tabs sliding into their new slots while dragging.
  useEffect(() => {
    const row = rowRef.current;
    if (!row) return;
    const nextRects = new Map<string, DOMRect>();
    for (const key of displayKeys) {
      const el = tabElsRef.current.get(key);
      if (el) nextRects.set(key, el.getBoundingClientRect());
    }
    const prev = prevRectsRef.current;
    if (prev.size > 0 && dragKeyRef.current) {
      for (const [key, nextRect] of nextRects) {
        const prevRect = prev.get(key);
        const el = tabElsRef.current.get(key);
        // 被拖标签也参与 FLIP：系统拖拽影像已隐藏、自定义 ghost 很低调，
        // 被拖标签瞬跳会非常显眼，必须和其他标签一样平滑滑入新槽位。
        if (!prevRect || !el) continue;
        const dx = prevRect.left - nextRect.left;
        if (Math.abs(dx) < 1) continue;
        el.style.transition = 'none';
        el.style.transform = `translateX(${dx}px)`;
        // Force reflow then ease back to 0
        void el.offsetWidth;
        el.style.transition = 'transform 200ms cubic-bezier(0.2, 0.8, 0.2, 1)';
        el.style.transform = 'translateX(0)';
      }
    }
    prevRectsRef.current = nextRects;
  }, [displayKeys.join('|')]);

  useEffect(() => {
    // External order changed while not dragging — drop preview.
    if (!dragKeyRef.current) setPreviewKeys(null);
  }, [propKeys.join('|')]);

  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (menuRef.current?.contains(e.target as Node)) return;
      setMenuOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [menuOpen]);

  const clearDrag = () => {
    dragKeyRef.current = null;
    setDragKey(null);
    setOverKey(null);
    setPreviewKeys(null);
    for (const el of tabElsRef.current.values()) {
      el.style.transition = '';
      el.style.transform = '';
    }
    dragGhostCleanupRef.current?.();
    dragGhostCleanupRef.current = null;
    dragGhostRef.current?.remove();
    dragGhostRef.current = null;
  };

  /** Keep tab DnD from bubbling into the page-level file-upload overlay. */
  const stopPageDrag = (e: React.DragEvent) => {
    e.stopPropagation();
  };

  return (
    <div
      className={`flex items-center gap-0.5 min-w-0 flex-1 px-1 ${compact ? 'h-8' : 'h-9'}`}
      onDragEnter={stopPageDrag}
      onDragOver={stopPageDrag}
      onDrop={stopPageDrag}
    >
      <div
        ref={rowRef}
        className={`flex items-center gap-0.5 min-w-0 flex-1 ${
          compact
            ? 'overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden'
            : 'overflow-hidden'
        }`}
      >
        {displayKeys.map((key) => {
          const item = byKey.get(key);
          if (!item) return null;
          const { tab, title, dirty } = item;
          const active = key === activeKey;
          const isDragging = dragKey === key;
          const isOver = overKey === key && dragKey !== null && dragKey !== key;
          return (
            <div
              key={key}
              ref={(el) => {
                if (el) tabElsRef.current.set(key, el);
                else tabElsRef.current.delete(key);
              }}
              draggable={!!onReorder}
              onDragStart={(e) => {
                stopPageDrag(e);
                if (!onReorder) return;
                if ((e.target as HTMLElement).closest('button')) {
                  e.preventDefault();
                  return;
                }
                didDragRef.current = false;
                dragKeyRef.current = key;
                setDragKey(key);
                setPreviewKeys([...propKeys]);
                e.dataTransfer.effectAllowed = 'move';
                // Custom MIME first so page upload handlers can ignore this drag.
                try {
                  e.dataTransfer.setData(OPENSQUAD_TAB_MIME, key);
                } catch {
                  /* ignore */
                }
                e.dataTransfer.setData('text/plain', key);
                // 隐藏系统拖拽影像（1px 透明），用自定义 ghost 替代：
                // 锁定在标签栏垂直中心、只跟随鼠标横向移动，杜绝纵向乱飘。
                try {
                  const empty = document.createElement('div');
                  empty.style.cssText =
                    'position:fixed;top:-1000px;left:-1000px;width:1px;height:1px;';
                  document.body.appendChild(empty);
                  e.dataTransfer.setDragImage(empty, 0, 0);
                  window.setTimeout(() => empty.remove(), 0);

                  const rowRect = rowRef.current?.getBoundingClientRect();
                  // Ghost = a clone of the source tab element: identical
                  // background, colours, radius and truncation — it should look
                  // exactly like the tab being dragged, not like a white card.
                  const tabEl = tabElsRef.current.get(key);
                  const tabRect = tabEl?.getBoundingClientRect();
                  if (!tabEl || !tabRect) return;
                  const ghost = tabEl.cloneNode(true) as HTMLDivElement;
                  ghost.removeAttribute('data-flip-id');
                  ghost.style.cssText +=
                    'position:fixed;z-index:9999;margin:0;pointer-events:none;' +
                    'transition:none;animation:none;' +
                    'box-shadow:0 2px 10px rgb(0 0 0 / 0.22);' +
                    'transform:translate(-50%,-50%);' +
                    `width:${Math.round(tabRect.width)}px;height:${Math.round(tabRect.height)}px;` +
                    `left:${e.clientX}px;top:${
                      rowRect ? rowRect.top + rowRect.height / 2 : e.clientY
                    }px;`;
                  document.body.appendChild(ghost);
                  dragGhostRef.current = ghost;

                  const onDocDragOver = (ev: DragEvent) => {
                    const g = dragGhostRef.current;
                    if (g) g.style.left = `${ev.clientX}px`;
                  };
                  // 捕获阶段监听：标签栏内部会 stopPropagation（阻断文件上传
                  // 覆盖层），冒泡到 document 的 dragover 永远不会触发 → ghost
                  // 卡死在原地。捕获阶段在事件到达目标前运行，不受影响。
                  document.addEventListener('dragover', onDocDragOver, true);
                  dragGhostCleanupRef.current = () => {
                    document.removeEventListener('dragover', onDocDragOver, true);
                  };
                } catch {
                  /* ignore */
                }
              }}
              onDragEnd={(e) => {
                stopPageDrag(e);
                clearDrag();
                window.setTimeout(() => {
                  didDragRef.current = false;
                }, 0);
              }}
              onDragEnter={(e) => {
                stopPageDrag(e);
                if (!onReorder || !dragKeyRef.current) return;
                e.preventDefault();
              }}
              onDragOver={(e) => {
                stopPageDrag(e);
                if (!onReorder || !dragKeyRef.current) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = 'move';
                const from = dragKeyRef.current;
                if (from === key) return;
                // 中点换位：拖过目标标签水平中点即触发预览调换。
                const rect = e.currentTarget.getBoundingClientRect();
                const ratio = rect.width > 0 ? (e.clientX - rect.left) / rect.width : 0.5;
                const fromIdx = displayKeys.indexOf(from);
                const toIdx = displayKeys.indexOf(key);
                const passed = fromIdx < toIdx ? ratio >= 0.5 : ratio <= 0.5;
                if (!passed) {
                  if (overKey === key) setOverKey(null);
                  return;
                }
                setOverKey(key);
                setPreviewKeys((prev) => {
                  const base = prev || propKeys;
                  const next = moveKey(base, from, key);
                  return next.join('|') === base.join('|') ? prev : next;
                });
              }}
              onDragLeave={(e) => {
                stopPageDrag(e);
                if (overKey === key) setOverKey(null);
              }}
              onDrop={(e) => {
                stopPageDrag(e);
                e.preventDefault();
                const fromKey =
                  dragKeyRef.current ||
                  e.dataTransfer.getData(OPENSQUAD_TAB_MIME) ||
                  e.dataTransfer.getData('text/plain');
                const ordered = previewKeys || propKeys;
                clearDrag();
                if (!onReorder || !fromKey) return;
                const fromTab = byKey.get(fromKey)?.tab;
                if (!fromTab) return;
                // Find a single move that reproduces the live preview order.
                let toKey = key;
                for (const cand of ordered) {
                  if (cand === fromKey) continue;
                  if (moveKey(propKeys, fromKey, cand).join('|') === ordered.join('|')) {
                    toKey = cand;
                    break;
                  }
                }
                if (fromKey === toKey) return;
                const toTab = byKey.get(toKey)?.tab;
                if (!toTab) return;
                didDragRef.current = true;
                onReorder(fromTab, toTab);
              }}
              className={`group flex min-w-0 items-center gap-1 px-1.5 rounded-lg text-[12px] select-none will-change-transform cursor-default ${
                compact ? 'flex-none max-w-[140px] h-6' : 'flex-1 max-w-[180px] sm:px-2 h-7'
              } ${
                active
                  ? 'bg-primary/10 text-primary font-medium'
                  : 'text-textMuted hover:bg-primary/10'
              } ${isDragging ? 'opacity-45 scale-[0.97] shadow-sm z-10' : 'opacity-100 scale-100'} ${
                isOver ? 'ring-1 ring-primary/40 bg-primary/10' : ''
              }`}
              style={{
                transition: isDragging
                  ? 'opacity 150ms ease, transform 150ms ease, box-shadow 150ms ease'
                  : 'opacity 150ms ease, box-shadow 150ms ease, background-color 150ms ease',
              }}
              onClick={() => {
                if (didDragRef.current) return;
                onSelect(tab);
              }}
              title={title}
            >
              <TabIcon kind={tab.kind} />
              {tab.kind === 'file' && title.toLowerCase().endsWith('.md') ? (
                <FileText size={11} className="text-blue-500 shrink-0" />
              ) : null}
              <span className="min-w-0 flex-1 truncate pointer-events-none">{title}</span>
              {dirty ? <span className="w-1.5 h-1.5 rounded-full bg-amber-500 shrink-0" /> : null}
              <button
                type="button"
                draggable={false}
                // 触屏没有 hover：手机上 × 必须常显，否则工具流里点开的文件标签
                // 关不掉，也就回不到刚才的会话标签。桌面保持 hover 才浮现。
                className={
                  compact
                    ? '-mr-1 flex h-6 w-6 shrink-0 items-center justify-center rounded text-textMuted/70 active:bg-primary/20'
                    : 'opacity-0 group-hover:opacity-100 p-0.5 rounded hover:bg-primary/15 transition-opacity shrink-0'
                }
                title={t('common.close')}
                aria-label={t('common.close')}
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(tab);
                }}
                onMouseDown={(e) => e.stopPropagation()}
              >
                <X size={compact ? 13 : 11} />
              </button>
            </div>
          );
        })}
      </div>
      {compact ? null : (
      <button
        type="button"
        onClick={onNewSession}
        className="p-1 rounded-md text-textMuted hover:bg-primary/10 shrink-0"
        title={t('aiChat.newChat')}
      >
        <Plus size={14} />
      </button>
      )}

      {/* The two tools sit next to `+`, always visible: the welcome rows only exist while the
          pane is empty and a menu entry has to be hunted for. */}
      {onOpenView && !compact ? (
        <>
          <button
            type="button"
            data-testid="tabbar-terminal"
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              onOpenView('terminal');
            }}
            className="p-1 rounded-md text-textMuted hover:bg-primary/10"
            title={`${t('aiChat.panelTabs.terminal')} (${PANE_VIEW_SHORTCUT.terminal})`}
          >
            <Terminal size={14} />
          </button>
          <button
            type="button"
            data-testid="tabbar-browser"
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              onOpenView('browser');
            }}
            className="p-1 rounded-md text-textMuted hover:bg-primary/10"
            title={`${t('aiChat.panelTabs.browser')} (${PANE_VIEW_SHORTCUT.browser})`}
          >
            <Globe size={14} />
          </button>
        </>
      ) : null}

      <div
        className={`flex items-center gap-0.5 shrink-0 ${
          compact ? '' : 'pl-1 border-l border-border/50'
        }`}
      >
        {compact ? null : (
        <>
        <button
          type="button"
          disabled={!canSplit || !onSplitRow}
          onMouseDown={(e) => e.stopPropagation()}
          onClick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            onSplitRow?.();
          }}
          className="p-1 rounded-md text-textMuted hover:bg-primary/10 disabled:opacity-30"
          title={t('aiChat.splitLeftRight')}
        >
          <Columns2 size={14} />
        </button>
        <button
          type="button"
          disabled={!canSplit || !onSplitCol}
          onMouseDown={(e) => e.stopPropagation()}
          onClick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            onSplitCol?.();
          }}
          className="p-1 rounded-md text-textMuted hover:bg-primary/10 disabled:opacity-30"
          title={t('aiChat.splitTopBottom')}
        >
          <Rows2 size={14} />
        </button>
        </>
        )}
        <div className="relative" ref={menuRef}>
          <button
            type="button"
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              setMenuOpen((v) => !v);
            }}
            className={`p-1 rounded-md text-textMuted hover:bg-primary/10 ${
              menuOpen ? 'bg-black/[0.06] dark:bg-white/10' : ''
            }`}
            data-testid="tabbar-more"
            title={t('aiChat.more')}
          >
            <MoreHorizontal size={14} />
          </button>
          {menuOpen ? (
            <div className="absolute right-0 top-full mt-1 z-[90] min-w-[180px] py-1 rounded-lg bg-bgLight border border-border shadow-xl text-[12px]">
              {/* The views this pane can open. The welcome rows only exist while the pane is
                  empty, and a shortcut is invisible — so they are also here, where a user
                  with tabs open actually looks. */}
              {onOpenView ? (
                <>
                  <div className="px-3 py-1 text-[10px] uppercase tracking-wide text-textMuted">
                    {t('aiChat.openView')}
                  </div>
                  {PANE_VIEWS.map((view) => {
                    const Icon = view.Icon;
                    return (
                      <button
                        key={view.id}
                        type="button"
                        data-testid={`tabbar-open-${view.id}`}
                        className="w-full flex items-center gap-2 px-3 py-1.5 text-left hover:bg-primary/10"
                        onClick={() => {
                          setMenuOpen(false);
                          onOpenView(view.id);
                        }}
                      >
                        <Icon size={12} className="shrink-0 text-textMuted" />
                        <span className="min-w-0 flex-1 truncate">{t(view.labelKey)}</span>
                        {compact ? null : (
                          <kbd className="shrink-0 font-mono text-[10px] text-textMuted">
                            {PANE_VIEW_SHORTCUT[view.id]}
                          </kbd>
                        )}
                      </button>
                    );
                  })}
                  <div className="my-1 h-px bg-border/60" />
                </>
              ) : null}
              {compact ? (
                <>
                  <button
                    type="button"
                    data-testid="tabbar-new-session"
                    className="w-full px-3 py-1.5 text-left hover:bg-primary/10"
                    onClick={() => {
                      setMenuOpen(false);
                      onNewSession();
                    }}
                  >
                    {t('aiChat.newChat')}
                  </button>
                  {activeKey && byKey.get(activeKey) ? (
                    <button
                      type="button"
                      data-testid="tabbar-close-active"
                      className="w-full px-3 py-1.5 text-left hover:bg-primary/10"
                      onClick={() => {
                        const item = activeKey ? byKey.get(activeKey) : undefined;
                        setMenuOpen(false);
                        if (item) onClose(item.tab);
                      }}
                    >
                      {t('aiChat.closeCurrentTab')}
                    </button>
                  ) : null}
                  <div className="my-1 h-px bg-border/60" />
                </>
              ) : null}
              <button
                type="button"
                className="w-full px-3 py-1.5 text-left hover:bg-primary/10"
                onClick={() => {
                  setMenuOpen(false);
                  onCloseAll?.();
                }}
              >
                {t('aiChat.closeAllTabs')}
              </button>
              {canClosePane ? (
                <button
                  type="button"
                  className="w-full px-3 py-1.5 text-left hover:bg-primary/10"
                  onClick={() => {
                    setMenuOpen(false);
                    onClosePane?.();
                  }}
                >
                  {t('aiChat.closePane')}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
};
