import React, { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import type { BrowserInput } from '../../services/api';

interface Props {
  src: string;
  label: string;
  marker?: Point;
  active: boolean;
  naturalSize: boolean;
  viewport: { width: number; height: number };
  keyboard: React.RefObject<HTMLTextAreaElement | null>;
  send: (event: BrowserInput) => void;
}

type Point = { x: number; y: number };

/** Element bounds, not panel size or physical pixels, define the remote coordinate system. */
export function viewportPoint(rect: DOMRect, size: Props['viewport'], x: number, y: number): Point | null {
  if (!rect.width || !rect.height || x < rect.left || y < rect.top || x >= rect.right || y >= rect.bottom) return null;
  return {
    x: Math.floor((x - rect.left) * size.width / rect.width),
    y: Math.floor((y - rect.top) * size.height / rect.height),
  };
}

export const BrowserViewport: React.FC<Props> = ({ src, label, active, naturalSize, viewport, keyboard, send, marker }) => {
  const { t } = useTranslation();
  const surface = useRef<HTMLImageElement>(null);
  const start = useRef<(Point & { id: number; touch: boolean; send: Props['send'] }) | null>(null);
  const composing = useRef(false);
  const lastClick = useRef<{ at: number; x: number; y: number } | null>(null);
  const point = (e: { clientX: number; clientY: number }) => {
    const rect = surface.current?.getBoundingClientRect();
    return rect ? viewportPoint(rect, viewport, e.clientX, e.clientY) : null;
  };

  useEffect(() => {
    const node = surface.current;
    if (!active || !node) return;
    // React's wheel listener is passive. Prevent moving the surrounding chat too.
    const scroll = (e: WheelEvent) => {
      const p = point(e);
      if (!p || e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      const scale = e.deltaMode === 1 ? 24 : e.deltaMode === 2 ? viewport.height : 1;
      send({ kind: 'wheel', ...p, dx: e.deltaX * scale, dy: e.deltaY * scale });
    };
    node.addEventListener('wheel', scroll, { passive: false });
    return () => node.removeEventListener('wheel', scroll);
  });

  function down(e: React.PointerEvent<HTMLImageElement>) {
    const p = point(e);
    if (!active || e.button !== 0 || !e.isPrimary || !p) return;
    e.preventDefault();
    // The callback carries the document and frame visible on pointer-down.
    // A poll may render a replacement target before pointer-up.
    start.current = { ...p, id: e.pointerId, touch: e.pointerType === 'touch', send };
    e.currentTarget.setPointerCapture?.(e.pointerId);
    if (e.pointerType !== 'touch') keyboard.current?.focus({ preventScroll: true });
  }

  function up(e: React.PointerEvent<HTMLImageElement>) {
    const a = start.current;
    start.current = null;
    const b = point(e);
    if (!active || !a || a.id !== e.pointerId || !b) return;
    const { x, y } = a;
    if (Math.hypot(b.x - x, b.y - y) > (a.touch ? 22 : 5)) {
      if (a.touch && !naturalSize) send({ kind: 'wheel', x, y, dx: x - b.x, dy: y - b.y });
      else if (!a.touch) a.send({ kind: 'drag', x, y, endX: b.x, endY: b.y });
      return;
    }
    const prev = lastClick.current;
    const double = !!prev && Date.now() - prev.at < 350 && Math.hypot(prev.x - x, prev.y - y) < 6;
    lastClick.current = double ? null : { at: Date.now(), x, y };
    a.send({ kind: 'click', x, y, double });
  }

  function keyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    e.stopPropagation();
    if (e.nativeEvent.isComposing || composing.current || e.key === 'Process' || e.key === 'Dead' ||
        ['Control', 'Meta', 'Alt', 'Shift', 'Unidentified'].includes(e.key)) return;
    const shortcut = e.ctrlKey || e.metaKey;
    if (shortcut && e.key.toLowerCase() === 'v') return; // handled by onPaste
    if (e.key.length === 1 && !shortcut && !e.altKey) return; // committed text via input
    if (e.key === 'Tab' && e.ctrlKey) return;
    e.preventDefault();
    const key = [shortcut && 'Control', e.altKey && 'Alt', e.shiftKey && 'Shift', e.key].filter(Boolean).join('+');
    send({ kind: 'key', key });
  }

  const commit = (node: HTMLTextAreaElement) => {
    if (node.value) send({ kind: 'text', text: node.value });
    node.value = '';
  };

  return (
    <div className="relative mx-auto max-w-none" style={{ width: naturalSize ? viewport.width : '100%' }}>
      <img
        ref={surface}
        src={src}
        alt={label}
        data-testid="browser-agent-frame"
        draggable={false}
        className={`block w-full select-none ${active ? 'cursor-default' : 'pointer-events-none'}`}
        style={{ touchAction: active && !naturalSize ? 'none' : 'auto' }}
        onPointerDown={active ? down : undefined}
        onPointerUp={active ? up : undefined}
        onPointerCancel={() => { start.current = null; }}
        onPointerMove={active ? (e) => {
          if (start.current || e.pointerType === 'touch') return;
          const p = point(e);
          if (p) send({ kind: 'move', ...p });
        } : undefined}
      />
      {marker && marker.x >= 0 && marker.x < viewport.width && marker.y >= 0 && marker.y < viewport.height && (
        <span
          aria-hidden="true" data-testid="browser-agent-click"
          className="pointer-events-none absolute h-4 w-4 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-primary/60 shadow ring-2 ring-primary"
          style={{ left: (100 * marker.x / viewport.width) + '%', top: (100 * marker.y / viewport.height) + '%' }}
        />
      )}
      {active && (
        <textarea
          ref={keyboard}
          aria-label={t('aiChat.browser.keyboard')}
          data-testid="browser-agent-keyboard"
          autoComplete="off"
          autoCapitalize="off"
          autoCorrect="off"
          spellCheck={false}
          className="pointer-events-none absolute left-0 top-0 h-px w-px resize-none opacity-0"
          onKeyDown={keyDown}
          onKeyUp={(e) => e.stopPropagation()}
          onPaste={(e) => {
            e.preventDefault();
            e.stopPropagation();
            const text = e.clipboardData.getData('text/plain');
            if (text) send({ kind: 'text', text });
          }}
          onCompositionStart={() => { composing.current = true; }}
          onCompositionEnd={(e) => { composing.current = false; commit(e.currentTarget); }}
          onInput={(e) => { if (!composing.current) commit(e.currentTarget); }}
        />
      )}
    </div>
  );
};
