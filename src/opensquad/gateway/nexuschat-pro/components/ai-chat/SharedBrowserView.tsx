import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft, ArrowRight, Bot, ExternalLink, Hand, Keyboard, Loader2, Maximize, Minimize,
  Monitor, MonitorPlay, PanelsTopLeft, RotateCw, X, ZoomIn, ZoomOut,
} from 'lucide-react';
import { BrowserViewport } from './BrowserViewport';
import { useSharedBrowser } from './useSharedBrowser';

interface Props {
  agent: string;
  session: string;
  menu: React.ReactNode;
  normalize: (raw: string) => string;
  onControl: (mine: boolean) => void;
  onUrl: (url: string) => void;
}

const icon = 'inline-flex shrink-0 items-center justify-center rounded-lg p-2 text-textMuted hover:bg-primary/10 hover:text-textMain disabled:opacity-40';

function tabLabel(url: string) {
  try {
    const u = new URL(url);
    return u.host + (u.pathname === '/' ? '' : u.pathname) || url;
  } catch {
    return url;
  }
}

export function SharedBrowserView({ agent, session, menu, normalize, onControl, onUrl }: Props) {
  const { t } = useTranslation();
  const label = (key: string) => t(`aiChat.browser.${key}`);
  const host = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLDivElement>(null);
  const keyboard = useRef<HTMLTextAreaElement>(null);
  const { frame, problem, changing, sending, control, send, refresh } = useSharedBrowser(agent, session, host);
  const [naturalSize, setNaturalSize] = useState(false);
  const [full, setFull] = useState(false);
  const [draft, setDraft] = useState<string | null>(null);
  const address = useRef<HTMLInputElement>(null);
  const url = frame.url && frame.url !== 'about:blank' ? frame.url : '';
  const mine = !!frame.control?.mine;
  const paused = !!frame.control?.paused;
  const occupied = paused && !mine && !frame.control?.available;
  const active = mine && frame.ok && !!frame.document_id && !changing;
  const ready = !!frame.control && frame.ok;
  const tabs = frame.tabs || [];
  const marker = !paused && frame.ok && frame.last_action?.kind === 'click' &&
    frame.captured_at && frame.last_action.at && frame.captured_at - frame.last_action.at < 1.5
    ? frame.last_action.point : undefined;
  const blank = frame.url === 'about:blank';
  const canOpen = /^https?:\/\//i.test(url);
  const state = mine ? 'inControl' : occupied ? 'occupied' : paused ? 'paused'
    : frame.headed ? 'windowOpen' : frame.ok ? 'watching' : 'connecting';

  useEffect(() => {
    onControl(mine);
    if (!mine) setDraft(null);
    return () => onControl(false);
  }, [mine, onControl]);

  useEffect(() => {
    onUrl(url);
  }, [url, onUrl]);

  useEffect(() => {
    if (active && blank) address.current?.focus();
  }, [active, blank]);

  useEffect(() => {
    const change = () => setFull(document.fullscreenElement === host.current);
    document.addEventListener('fullscreenchange', change);
    return () => document.removeEventListener('fullscreenchange', change);
  }, []);

  const customSize = !!frame.viewport && (frame.viewport.width !== 1280 || frame.viewport.height !== 800);
  const layoutLabel = label(customSize ? 'desktopLayout' : 'panelLayout');
  const resize = () => {
    const surface = canvas.current;
    if (!surface) return;
    setNaturalSize(false);
    send({
      kind: 'resize',
      width: customSize ? 1280 : Math.max(300, Math.min(1920, surface.clientWidth)),
      height: customSize ? 800 : Math.max(240, Math.min(1440, surface.clientHeight)),
    });
  };
  const fitLabel = label(naturalSize ? 'fit' : 'actualSize');
  const expandLabel = label(full ? 'exitFull' : 'full');
  const action = changing ? (mine ? 'releasing' : 'taking') : mine ? 'handBack' : paused && !occupied ? 'resumeControl' : 'takeControl';
  const note = problem || (mine ? 'controlHint' : frame.headed ? 'windowOpen'
    : paused ? 'pausedHint' : frame.title || 'agentReadOnly');
  return (
    <div ref={host} className="flex min-h-0 min-w-0 flex-1 flex-col bg-bgLight text-textMain" data-testid="shared-browser">
      <div className={`os-control-bar flex shrink-0 items-center gap-1 px-2 py-1.5 ${mine ? 'bg-primary/10' : 'bg-panel'}`}>
        <div className="flex min-w-0 flex-1 items-center gap-2 text-[13px] font-medium" role="status">
          {changing || sending || (!frame.ok && !problem) ? (
            <Loader2 size={14} className="shrink-0 animate-spin text-primary" />
          ) : (
            <span className={`h-2 w-2 shrink-0 rounded-full ${problem || occupied ? 'bg-amber-500' : mine ? 'bg-primary' : 'bg-emerald-500'}`} />
          )}
          <span className="truncate">{label(state)}</span>
        </div>
        {active && !blank && (
          <button type="button" className={icon} title={label('keyboard')} aria-label={label('keyboard')}
            onClick={() => keyboard.current?.focus({ preventScroll: true })} data-testid="browser-keyboard">
            <Keyboard size={15} />
          </button>
        )}
        {active && (
          <button type="button" className={icon} title={layoutLabel} aria-label={layoutLabel}
            onClick={resize} data-testid="browser-resize">
            {customSize ? <Monitor size={15} /> : <PanelsTopLeft size={15} />}
          </button>
        )}
        <button type="button" className={icon} title={fitLabel} aria-label={fitLabel}
          disabled={!frame.src || blank} onClick={() => setNaturalSize(!naturalSize)}>
          {naturalSize ? <ZoomOut size={15} /> : <ZoomIn size={15} />}
        </button>
        {typeof document !== 'undefined' && document.fullscreenEnabled && (
          <button type="button" className={icon} title={expandLabel} aria-label={expandLabel}
            onClick={() => {
              if (full) void document.exitFullscreen();
              else void host.current?.requestFullscreen().catch(() => setNaturalSize(true));
            }}>
            {full ? <Minimize size={15} /> : <Maximize size={15} />}
          </button>
        )}
        {!frame.headed && (
          <button type="button" data-testid={mine ? 'browser-release' : 'browser-take'}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-primary px-3 py-2 text-[12px] font-medium text-onPrimary hover:brightness-105 disabled:opacity-50"
            title={label(mine ? 'returnHint' : 'takeHint')}
            disabled={!ready || changing || occupied}
            onClick={() => control(mine ? 'release' : 'take')}>
            {mine ? <Bot size={14} /> : <Hand size={14} />}
            {label(action)}
          </button>
        )}
      </div>
      {tabs.length > 1 && (
        <div className="flex shrink-0 items-center gap-1 overflow-x-auto border-b border-border px-1.5 py-1" data-testid="browser-tabs">
          {tabs.map((tab, i) => (
            <div key={tab.id} className={`flex shrink-0 items-center rounded-md text-[11px] ${tab.active ? 'bg-primary/10 text-textMain' : 'text-textMuted'}`}>
              <button type="button" className="max-w-[160px] truncate px-2 py-1 disabled:cursor-default"
                title={tab.url} disabled={!active || tab.active} aria-current={tab.active ? 'page' : undefined}
                onClick={() => send({ kind: 'tab', tab: tab.id })}>
                {i + 1} · {tabLabel(tab.url)}
              </button>
              {active && <button type="button" className="rounded p-1 hover:bg-primary/10" aria-label={label('closeTab')}
                onClick={() => send({ kind: 'close_tab', tab: tab.id })}><X size={12} /></button>}
            </div>
          ))}
        </div>
      )}
      <div className="flex shrink-0 items-center gap-1 border-b border-border px-1.5 py-1.5 bg-panel">
        {mine && <>
          <button type="button" className={icon} title={label('back')} aria-label={label('back')} disabled={!active}
            onClick={() => send({ kind: 'back' })}><ArrowLeft size={14} /></button>
          <button type="button" className={icon} title={label('forward')} aria-label={label('forward')} disabled={!active}
            onClick={() => send({ kind: 'forward' })}><ArrowRight size={14} /></button>
        </>}
        <button type="button" className={icon} title={label(active ? 'reload' : 'refreshFrame')}
          aria-label={label(active ? 'reload' : 'refreshFrame')} data-testid="browser-agent-refresh"
          onClick={() => active ? send({ kind: 'reload' }) : refresh()}><RotateCw size={14} /></button>
        {mine ? (
          <input ref={address} data-testid="browser-agent-address" type="text" inputMode="url" autoComplete="off" spellCheck={false}
            className="min-w-0 flex-1 rounded-lg border border-border bg-bgLight px-3 py-1.5 text-[12px] outline-none focus:border-primary"
            placeholder={label('placeholder')} aria-label={label('placeholder')} value={draft ?? url}
            disabled={!active} onChange={(e) => setDraft(e.target.value)} onFocus={(e) => e.target.select()}
            onBlur={() => setDraft(null)}
            onKeyDown={(e) => {
              e.stopPropagation();
              if (e.nativeEvent.isComposing) return;
              if (e.key === 'Escape') e.currentTarget.blur();
              if (e.key !== 'Enter') return;
              e.preventDefault();
              const target = normalize(e.currentTarget.value);
              if (target) send({ kind: 'navigate', url: target });
              e.currentTarget.blur();
            }} />
        ) : (
          <span data-testid="browser-agent-url" className="min-w-0 flex-1 truncate px-3 py-1.5 rounded-lg bg-bgLight text-[12px] text-textMain" title={url}>
            {url || label(paused ? 'paused' : 'agentIdle')}
          </span>
        )}
        {menu || <button type="button" disabled={!canOpen} className={icon} title={label('openExternal')}
          aria-label={label('openExternal')} data-testid="browser-agent-external"
          onClick={() => { if (canOpen) window.open(url, '_blank', 'noopener,noreferrer'); }}>
          <ExternalLink size={14} />
        </button>}
      </div>
      <div ref={canvas} className="relative min-h-0 flex-1 overflow-auto overscroll-contain bg-black/[0.035] dark:bg-black/20">
        {frame.src && !blank && !(paused && !mine) ? (
          <BrowserViewport marker={marker} key={frame.document_id} src={frame.src} active={active} send={send}
            viewport={frame.viewport || { width: 1280, height: 800 }} naturalSize={naturalSize}
            keyboard={keyboard} label={frame.title || url || label('modeAgent')} />
        ) : (
          <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center">
            <MonitorPlay size={26} className="text-textMuted/60" />
            <div className="text-[13px] font-medium">{label(problem || (blank ? 'agentIdle' : state))}</div>
            <div className="max-w-sm text-[12px] leading-relaxed text-textMuted">
              {label(paused && !mine ? 'pausedHint' : mine ? 'startHere' : 'watchHint')}
            </div>
            {problem && <button type="button" onClick={refresh} className="rounded-md border border-border px-3 py-1 text-[12px]">{label('retry')}</button>}
          </div>
        )}
      </div>
      {frame.src && <div className={`shrink-0 border-t border-border px-2 py-1 text-[11px] leading-relaxed ${problem ? 'text-amber-600 dark:text-amber-400' : 'text-textMuted'}`}
        data-testid="browser-agent-status" role={problem ? 'alert' : undefined}>
        {!problem && !mine && !paused && !frame.headed && frame.title
          ? <span className="block truncate" title={frame.title}>{frame.title}</span> : label(note)}
      </div>}
    </div>
  );
}
