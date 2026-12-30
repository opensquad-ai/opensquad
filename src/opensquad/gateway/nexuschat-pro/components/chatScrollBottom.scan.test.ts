/**
 * 「一键向下」 must actually reach the bottom of the group chat.
 *
 * Reported 2026-10-31: the button only moved the view part of the way. Two
 * separate causes, both locked here:
 *
 *   1. `messagesEndRef.scrollIntoView()` defaults to `block: 'start'`, which
 *      aligns the end marker with the TOP of the viewport — the last screenful
 *      ends up above the fold, so the button lands one screen short.
 *   2. The list grows WHILE it scrolls (lazy images, a history page landing).
 *      Measured: 1102px of content appeared between the click and the end of
 *      the smooth scroll, so even a perfect scroll to the bottom missed it.
 *
 * The fix is a stick-to-bottom *intent*: the button pins the view, the content
 * height is watched, and the pin is dropped only when the operator scrolls up
 * on their own.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';

import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '..');
const CHAT = readFileSync(path.join(ROOT, 'components', 'ChatWindow.tsx'), 'utf8');
const HUD = readFileSync(path.join(ROOT, 'components', 'ai-chat', 'ChatScrollHud.tsx'), 'utf8');

describe('group chat: the scroll-to-bottom button', () => {
  it('R1 scrolls the CONTAINER to its full height, not the end marker', () => {
    // A bare scrollIntoView() aligns to the top of the viewport by default.
    expect(CHAT, 'the button stopped scrolling the container').toMatch(
      /scrollToBottom = useCallback\(\(\) => \{[\s\S]{0,600}?container\.scrollTo\(\{ top: container\.scrollHeight/,
    );
    const button = CHAT.slice(CHAT.indexOf('const scrollToBottom = useCallback'));
    expect(button.slice(0, 800), 'the bare scrollIntoView came back').not.toMatch(
      /scrollIntoView\(\{ behavior: 'smooth' \}\)/,
    );
  });

  it('R2 records the stick-to-bottom intent when the button is used', () => {
    const button = CHAT.slice(CHAT.indexOf('const scrollToBottom = useCallback'));
    expect(button.slice(0, 800), 'the button no longer records the intent').toContain(
      'stickToBottomRef.current = true',
    );
  });

  it('R3 watches the content height so a growing list stays pinned', () => {
    expect(CHAT, 'the content-height observer is gone').toContain('new ResizeObserver(');
    expect(CHAT, 'the observer no longer re-pins the view').toMatch(
      /new ResizeObserver\([\s\S]{0,800}?stickToBottomRef\.current[\s\S]{0,400}?scrollTo\(\{ top: el\.scrollHeight/,
    );
    // It must observe the CONTENT, not the viewport: the container's own height
    // does not change when a lazy image lands.
    expect(CHAT, 'the observer watches the wrong element').toContain(
      'container.firstElementChild as HTMLElement | null',
    );
  });

  it('R4 drops the intent only when the operator scrolls up themselves', () => {
    expect(CHAT, 'a manual upward scroll no longer unpins').toMatch(
      /if \(moved < -8\) \{\s*stickToBottomRef\.current = false;/,
    );
    // …and re-arms it when the view is back at the bottom.
    expect(CHAT, 'returning to the bottom no longer re-arms the intent').toMatch(
      /distanceToBottom <= 4\) \{\s*stickToBottomRef\.current = true;/,
    );
  });

  it('R5 both scroll containers bind the same callback ref', () => {
    // The skeleton and the real list share one ref; a plain object ref cannot
    // tell the observer that the node was replaced, and the observer would
    // keep watching the detached skeleton.
    const bindings = CHAT.match(/ref=\{scrollContainerRef\}/g) || [];
    expect(bindings, 'a scroll container still uses the object ref').toHaveLength(0);
    expect((CHAT.match(/ref=\{setScrollContainer\}/g) || []).length).toBeGreaterThanOrEqual(2);
    expect(CHAT, 'the callback ref does not record the node').toContain(
      'scrollContainerRef.current = el;',
    );
  });

  it('R6 the agent side already had the right shape — keep it that way', () => {
    expect(HUD, 'the agent-side HUD stopped scrolling the container').toContain(
      'el.scrollTo({ top: el.scrollHeight, behavior: \'smooth\' })',
    );
  });
});
