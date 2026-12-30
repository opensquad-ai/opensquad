import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
  type RefObject,
  type UIEventHandler,
} from 'react';
import {
  layoutTimelineWindow,
  useTimelineVirtualRange,
} from '../../hooks/useTimelineVirtualRange';
import { isFoldAnimating } from '../Collapse';

export type TimelineKeyed = { _uid?: string };

/** Reveal window: kept in sync with --duration-reveal / --reveal-stagger. */
const REVEAL_DURATION_MS = 260;
const REVEAL_STAGGER_MS = 26;
/** Cap the stagger so a long page does not finish revealing half a second
 *  after the last row — beyond this many rows they all start together. */
const REVEAL_MAX_STAGGERED_ROWS = 12;
const REVEAL_TOTAL_MS = REVEAL_DURATION_MS + REVEAL_STAGGER_MS * REVEAL_MAX_STAGGERED_ROWS;

/**
 * How many frames a stick-to-bottom keeps re-checking after a growth signal.
 * Late-landing height (virtual spacer swap, an expanding fold body, a reflow)
 * needs a few frames; the chain self-terminates and is capped so it can never
 * become a permanent rAF loop.
 */
const FOLLOW_FRAMES = 12;

/**
 * Scroll container that mounts only near-viewport + trailing timeline rows.
 * Off-screen gaps are two spacer divs (O(window) React nodes, not O(n)).
 */
export function ChatTimeline<T extends TimelineKeyed>({
  scrollRef,
  entries,
  renderEntry,
  className,
  style,
  onScroll,
  columnClass,
  header,
  footer,
  unpinRef,
  freezeRef,
  revealKey,
}: {
  scrollRef: RefObject<HTMLDivElement | null>;
  entries: T[];
  renderEntry: (entry: T, index: number, key: string, revealStyle?: CSSProperties) => ReactNode;
  className?: string;
  style?: CSSProperties;
  onScroll?: UIEventHandler<HTMLDivElement>;
  columnClass?: string;
  header?: ReactNode;
  footer?: ReactNode;
  /** When true, skip stick-to-bottom (user scrolled away). */
  unpinRef?: RefObject<boolean>;
  /** When true, skip stick-to-bottom (text selection freeze). */
  freezeRef?: RefObject<boolean>;
  /**
   * Identity of the content being shown (the session id). Changing it replays
   * the entrance reveal once — so opening a session fills in instead of
   * appearing all at once. Leave undefined to disable the reveal entirely.
   */
  revealKey?: string | null;
}) {
  const columnRef = useRef<HTMLDivElement>(null);
  const userScrollingRef = useRef(false);
  const userScrollIdleRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 最后一次"程序贴底"写入的 scrollTop。scroll 事件无法区分来源：程序写入
  // （pin）与用户拖动都会触发它。回声事件必须忽略，否则每次贴底都会把自己
  // 记成"用户正在滚动"，随后 180ms 内 pin() 全部 return —— 实时思考块逐 chunk
  // 撑高列时就是"跟一下、停住、再跳一下"（抖动）。FollowScrollBox 用同样的
  // lastSetTop 抑制修过同一个坑。
  const lastPinTopRef = useRef(-1);
  const virt = useTimelineVirtualRange(scrollRef, entries.length, {
    unpinRef,
    scrollingRef: userScrollingRef,
  });
  const layout = layoutTimelineWindow(entries.length, virt);

  // Reveal gate. Deliberately null-gated on content: while the pane is empty
  // there is nothing to reveal, and firing on `revealKey` alone would burn the
  // one-shot window before the rows arrive (both cache-miss and cache-hit
  // paths can hand us the session id first and the entries a tick later).
  // Growing `entries` afterwards keeps the same signature, so streaming and
  // paging never replay it.
  const revealSignature = revealKey && entries.length > 0 ? revealKey : null;
  const [revealing, setRevealing] = useState(false);
  useEffect(() => {
    if (!revealSignature) return;
    setRevealing(true);
    const id = window.setTimeout(() => setRevealing(false), REVEAL_TOTAL_MS);
    return () => window.clearTimeout(id);
  }, [revealSignature]);

  /** Per-row delay for the currently mounted window, or undefined when idle. */
  const revealStyleAt = useMemo(() => {
    if (!revealing) return null;
    return (ordinal: number): CSSProperties => ({
      '--reveal-delay': `${Math.min(ordinal, REVEAL_MAX_STAGGERED_ROWS) * REVEAL_STAGGER_MS}ms`,
    } as CSSProperties);
  }, [revealing]);

  const nodes: ReactNode[] = [];
  // Ordinal among *rendered* rows, not the global index: the visible window of
  // a long history sits at the end of `entries`, so a global index would push
  // every delay past the cap and the stagger would be invisible.
  let revealOrdinal = 0;
  const pushRow = (i: number) => {
    const entry = entries[i];
    if (!entry) return;
    const entryKey = entry._uid || `entry-${i}`;
    const delay = revealStyleAt?.(revealOrdinal);
    revealOrdinal += 1;
    nodes.push(renderEntry(entry, i, entryKey, delay));
  };

  if (layout.padTopPx > 0) {
    nodes.push(
      <div key="virt-pad-top" data-virtual-start={0} className="timeline-virt-pad" style={{ height: layout.padTopPx }} aria-hidden />,
    );
  }
  for (let i = layout.midStart; i <= layout.midEnd; i++) {
    pushRow(i);
  }
  if (layout.padMidPx > 0) {
    nodes.push(
      <div key="virt-pad-mid" data-virtual-start={layout.midEnd + 1} className="timeline-virt-pad" style={{ height: layout.padMidPx }} aria-hidden />,
    );
  }
  for (let i = layout.tailStart; i < entries.length; i++) {
    if (i <= layout.midEnd) continue;
    pushRow(i);
  }

  const markUserScrolling = useCallback(() => {
    userScrollingRef.current = true;
    if (userScrollIdleRef.current) clearTimeout(userScrollIdleRef.current);
    userScrollIdleRef.current = setTimeout(() => {
      userScrollingRef.current = false;
    }, 180);
  }, []);

  const syncUnpin = useCallback(
    (el: HTMLElement) => {
      if (!unpinRef) return;
      const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
      unpinRef.current = dist > 80;
    },
    [unpinRef],
  );

  const handleScroll = useCallback<UIEventHandler<HTMLDivElement>>(
    (e) => {
      const el = e.currentTarget;
      // scrollTop 正是 pin() 刚写入的值 → 程序贴底的回声，不是用户拖动。
      // 把它当成用户滚动会让下一次 pin 被自己挡掉（见 lastPinTopRef）。
      const echo = el.scrollTop === lastPinTopRef.current;
      syncUnpin(el);
      if (!echo) markUserScrolling();
      onScroll?.(e);
    },
    [markUserScrolling, onScroll, syncUnpin],
  );

  useEffect(() => {
    const onUp = () => {
      if (userScrollIdleRef.current) clearTimeout(userScrollIdleRef.current);
      userScrollIdleRef.current = setTimeout(() => {
        userScrollingRef.current = false;
      }, 80);
    };
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    return () => {
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
    };
  }, []);

  // Pin to bottom when the column actually grows (new tools / stream), not on
  // every parent re-render — that forced layout on each tool_call and janked
  // fast tool bursts. Never fight the thumb while the user is dragging.
  // A user-initiated fold expand also grows the column — but there the fold
  // header must stay put (content grows downward), so bail while it animates.
  useEffect(() => {
    const el = scrollRef.current;
    const col = columnRef.current;
    if (!el || !col) return;
    let raf: number | null = null;
    let budget = 0;
    const blocked = () =>
      !!(freezeRef?.current || unpinRef?.current || userScrollingRef.current) || isFoldAnimating();
    // 钉一次只能钉在"当下这个" scrollHeight 上：虚拟占位换挡、行内折叠体展开的
    // 尾帧、字体/换行回流都是在观察者回调之后才落地的高度。没人补就会停在差一截的
    // 位置 —— 贴底时表现为"新的工具调用让滑块突然上涨一截"。所以钉完再盯几帧，
    // 又长了就补上；高度稳定、用户接管、折叠动画期间当场停链（帧数上限兜底）。
    const tick = () => {
      if (raf != null) {
        cancelAnimationFrame(raf);
        raf = null;
      }
      if (blocked()) {
        budget = 0;
        return;
      }
      const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (gap >= 4) {
        el.scrollTop = el.scrollHeight;
        lastPinTopRef.current = el.scrollTop;
      }
      if (budget-- > 0) raf = requestAnimationFrame(tick);
    };
    const follow = () => {
      budget = FOLLOW_FRAMES;
      tick();
    };
    follow();
    const ro = new ResizeObserver(follow);
    ro.observe(col);
    return () => {
      ro.disconnect();
      if (raf != null) cancelAnimationFrame(raf);
      if (userScrollIdleRef.current) clearTimeout(userScrollIdleRef.current);
    };
  }, [scrollRef, freezeRef, unpinRef]);

  return (
    <div
      ref={scrollRef}
      className={['os-chat-scroll', className].filter(Boolean).join(' ')}
      // Marks this as a quotable surface: right-clicking a selection inside it
      // gets the 复制文本 / 添加到会话 menu (see SelectionQuoteMenu).
      data-quote-source="chat"
      style={{ overflowAnchor: 'none', scrollBehavior: 'auto', ...style }}
      onPointerDown={(e) => {
        userScrollingRef.current = true;
        if (e.currentTarget instanceof HTMLElement) syncUnpin(e.currentTarget);
        markUserScrolling();
      }}
      onScroll={handleScroll}
    >
      <div
        ref={columnRef}
        className={[columnClass, revealing ? 'os-revealing' : ''].filter(Boolean).join(' ')}
      >
        {header}
        {nodes}
        {footer}
      </div>
    </div>
  );
}
