/**
 * BrowserPanel — the browser tab of the right-hand panel.
 *
 * Two renderers, because this app runs both ways:
 *
 * * **Desktop (Electron)**: a real `<webview>` — an actual browser, with cookies, and it
 *   can display sites that refuse to be framed. Enabled by `webviewTag: true` plus a
 *   `will-attach-webview` guard in `electron/main.ts`.
 * * **Browser / LAN client**: a sandboxed `<iframe>`. It is interactive for sites that
 *   permit framing, and blank for the many that send `X-Frame-Options: DENY`. That is a
 *   property of the site, not something this app can override, so the panel says so and
 *   offers to open the page in the system browser instead.
 *
 * A URL on this app's own origin is never framed: with `allow-same-origin` a same-origin
 * guest could reach the parent, so those go straight to the system browser.
 *
 * With an agent selected, start in its shared browser. Observing it is read-only until
 * this panel explicitly takes exclusive control. Personal browsing stays independent.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, ArrowRight, Check, Cookie, ExternalLink, Globe, Home, MoreHorizontal, RotateCw } from 'lucide-react';

import { browserAPI } from '../../services/api';
import { SharedBrowserView } from './SharedBrowserView';
import { useIsCompactAgentWeb } from '../../hooks/useMatchMedia';

export interface BrowserPanelProps {
  /** Quick links, e.g. the local services of this deployment. */
  suggestions?: string[];
  /** The agent whose built-in browser the read-only preview mirrors. Omitted → no preview tab. */
  agentId?: string;
}

const DEFAULT_URL = 'http://localhost:9555';
const QUICK_LINKS = [
  { url: 'http://localhost:9555', label: 'gateway :9555' },
  { url: 'http://localhost:5173', label: 'dev ui :5173' },
  { url: 'http://localhost:9001', label: 'websearch :9001' },
];

export const normalizeUrl = (raw: string): string => {
  const value = String(raw || '').trim();
  if (!value) return '';
  if (/^[a-z]+:\/\//i.test(value)) return value;
  if (/^(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(:\d+)?(\/|$)/i.test(value)) return `http://${value}`;
  if (/^\d{1,3}(\.\d{1,3}){3}(:\d+)?(\/|$)/.test(value)) return `http://${value}`;
  return `https://${value}`;
};

/** True when the URL points at this app itself (must not be framed with same-origin). */
export const isSelfOrigin = (url: string, base?: string): boolean => {
  try {
    const origin = base || window.location.origin;
    return new URL(url, origin).origin === new URL(origin, origin).origin;
  } catch {
    return false;
  }
};

/** The session id the agent's `browser_*` tools default to — `agent-<dir_name>`, see
 *  `opensquad/tools/browser.py`. Guessing it here is what makes the two one browser. */
export const agentBrowserSessionId = (agentId: string): string => `agent-${String(agentId || '').trim()}`;

interface ElectronWebview extends HTMLElement {
  goBack?: () => void;
  goForward?: () => void;
  reload?: () => void;
  canGoBack?: () => boolean;
  canGoForward?: () => boolean;
  src?: string;
}

type PanelMode = 'mine' | 'agent';

export const BrowserPanel: React.FC<BrowserPanelProps> = (props) => (
  <BrowserPanelContent key={props.agentId || ''} {...props} />
);

const BrowserPanelContent: React.FC<BrowserPanelProps> = ({ suggestions, agentId }) => {
  const { t } = useTranslation();
  const [mode, setMode] = useState<PanelMode>(agentId ? 'agent' : 'mine');
  const [address, setAddress] = useState('');
  const [url, setUrl] = useState('');
  const [nonce, setNonce] = useState(0);
  const [refused, setRefused] = useState(false);
  const viewRef = useRef<ElectronWebview | null>(null);

  const [agentUrl, setAgentUrl] = useState('');
  const [controlling, setControlling] = useState(false);
  // Cookie import: the agent's browser is the launcher's Chromium, "My browser" is this
  // window's own — one import feeds both, so the notice covers the pair.
  const [cookieNotice, setCookieNotice] = useState('');
  /** Phone chrome: the profile switch / cookie import / quick links fold into ⋯. */
  const compactChrome = useIsCompactAgentWeb();
  const [moreOpen, setMoreOpen] = useState(false);
  const [importingCookies, setImportingCookies] = useState(false);

  const sessionId = useMemo(() => agentBrowserSessionId(agentId || ''), [agentId]);

  const isElectron = useMemo(() => {
    try {
      return !!window.electronEnv?.isElectron;
    } catch {
      return false;
    }
  }, []);

  const links = useMemo(() => {
    const extra = (suggestions || []).filter(Boolean).map((u) => ({ url: u, label: u }));
    return [...QUICK_LINKS, ...extra];
  }, [suggestions]);

  const go = useCallback(
    (raw?: string) => {
      const next = normalizeUrl(raw !== undefined ? raw : address);
      if (!next) return;
      setAddress(next);
      if (!isElectron && isSelfOrigin(next)) {
        // Same-origin content must not be framed with allow-same-origin.
        setRefused(true);
        setUrl('');
        return;
      }
      setRefused(false);
      setUrl(next);
      setNonce((n) => n + 1);
    },
    [address, isElectron],
  );

  const external = () => {
    const target = refused ? address : url;
    if (!/^https?:\/\//i.test(target)) return;
    window.open(target, '_blank', 'noopener,noreferrer');
  };

  const externalAgentUrl = () => {
    if (!/^https?:\/\//i.test(agentUrl)) return;
    window.open(agentUrl, '_blank', 'noopener,noreferrer');
  };

  const webview = () => {
    const el = viewRef.current;
    return el && typeof el.reload === 'function' ? el : null;
  };

  /** Web build only — Electron hands over the picked file's *path* instead. */
  const readPickedCookieText = (): Promise<string | null> =>
    new Promise((resolve) => {
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = '.txt,.json,text/plain,application/json';
      input.onchange = () => {
        const file = input.files?.[0];
        if (!file) return resolve(null);
        file.text().then(resolve, () => resolve(null));
      };
      input.click();
    });

  const importCookies = useCallback(async () => {
    if (!agentId || importingCookies) return;
    setImportingCookies(true);
    setCookieNotice('');
    try {
      const env = window.electronEnv;
      let source: { path?: string; text?: string } | null = null;
      if (env?.pickCookieFile) {
        const path = await env.pickCookieFile();
        if (path) source = { path };
      } else {
        const text = await readPickedCookieText();
        if (text) source = { text };
      }
      if (!source) return; // the dialog was dismissed

      const res = await browserAPI.importCookies(agentId, sessionId, source);
      if (!res.ok) {
        setCookieNotice(res.error || t('aiChat.browser.importFailed'));
        return;
      }
      // "My browser" is a different Chromium than the agent's, so mirror the cookies into
      // this window's partition too — otherwise only one of the two views is logged in.
      if (res.cookies?.length && env?.importBrowserCookies) {
        await env.importBrowserCookies(res.cookies);
        webview()?.reload?.();
      }
      setCookieNotice(
        t('aiChat.browser.importDone', { count: res.added ?? 0, skipped: res.skipped_total ?? 0 }),
      );
    } catch (err) {
      setCookieNotice(err instanceof Error ? err.message : String(err));
    } finally {
      setImportingCookies(false);
    }
  }, [agentId, importingCookies, sessionId, t]);

  useEffect(() => {
    if (!moreOpen) return;
    const onDown = (e: MouseEvent) => {
      const el = e.target as HTMLElement;
      if (el.closest('[data-testid="browser-more-wrap"]')) return;
      setMoreOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [moreOpen]);

  const modeButton = (value: PanelMode, key: string, testId: string) => (
    <button
      disabled={controlling && value === 'mine'}
      aria-pressed={mode === value}
      title={controlling && value === 'mine' ? t('aiChat.browser.releaseFirst') : t(key)}
      key={value}
      type="button"
      onClick={() => setMode(value)}
      data-testid={testId}
      className={`shrink-0 rounded-lg px-2.5 py-1.5 text-[12px] font-medium disabled:opacity-50 ${
        mode === value
          ? 'bg-primary/10 text-primary'
          : 'text-textMuted hover:bg-primary/10 hover:text-textMain'
      }`}
    >
      {t(key)}
    </button>
  );

  // Phone: profile switch + cookie import + quick links in one menu, so the
  // chrome above the page is a single navigation row.
  const moreMenu = compactChrome ? (
    <div className="relative shrink-0" data-testid="browser-more-wrap">
      <button
        type="button"
        onClick={() => setMoreOpen((v) => !v)}
        className={`rounded p-1 text-textMuted hover:bg-primary/10 ${moreOpen ? 'bg-primary/10' : ''}`}
        title={t('aiChat.more')}
        aria-label={t('aiChat.more')}
        data-testid="browser-more"
      >
        <MoreHorizontal size={15} />
      </button>
      {moreOpen ? (
        <div className="absolute right-0 top-full z-[60] mt-1 min-w-[190px] rounded-lg border border-border bg-bgLight py-1 text-[12px] shadow-xl">
          {agentId && (['agent', 'mine'] as PanelMode[]).map((value) => (
            <button
              key={value}
              disabled={controlling && value === 'mine'}
              type="button"
              className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-primary/10"
              onClick={() => {
                setMode(value);
                setMoreOpen(false);
              }}
            >
              <span className="min-w-0 flex-1 truncate">
                {t(value === 'mine' ? 'aiChat.browser.modeMine' : 'aiChat.browser.modeAgent')}
              </span>
              {mode === value ? <Check size={13} className="shrink-0 text-emerald-500" /> : null}
            </button>
          ))}
          {(agentId || links.length) ? <div className="my-1 h-px bg-border/60" /> : null}
          {mode === 'mine'
            ? links.map((l) => (
                <button
                  key={l.url}
                  type="button"
                  className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-primary/10"
                  onClick={() => {
                    setMoreOpen(false);
                    go(l.url);
                  }}
                >
                  <Home size={12} className="shrink-0 text-textMuted" />
                  <span className="min-w-0 flex-1 truncate font-mono text-[11px]">{l.label}</span>
                </button>
              ))
            : null}
          {agentId ? (
            <button
              type="button"
              disabled={importingCookies || controlling}
              className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-primary/10 disabled:opacity-40"
              onClick={() => {
                setMoreOpen(false);
                void importCookies();
              }}
            >
              <Cookie size={12} className="shrink-0 text-textMuted" />
              <span className="min-w-0 flex-1 truncate">{t('aiChat.browser.importCookies')}</span>
            </button>
          ) : null}
          <div className="my-1 h-px bg-border/60" />
          <button
            type="button"
            className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-primary/10"
            onClick={() => {
              setMoreOpen(false);
              if (mode === 'agent') externalAgentUrl();
              else external();
            }}
          >
            <ExternalLink size={12} className="shrink-0 text-textMuted" />
            <span className="min-w-0 flex-1 truncate">{t('aiChat.browser.openExternal')}</span>
          </button>
        </div>
      ) : null}
    </div>
  ) : null;

  return (
    <div className="flex-1 min-h-0 flex flex-col" data-testid="browser-panel">
      {agentId && !compactChrome ? (
        <div className="flex-shrink-0 flex items-center gap-1 border-b border-border px-1.5 py-1">
          {modeButton('agent', 'aiChat.browser.modeAgent', 'browser-mode-agent')}
          {modeButton('mine', 'aiChat.browser.modeMine', 'browser-mode-mine')}
          <button
            type="button"
            onClick={() => void importCookies()}
            disabled={importingCookies || controlling}
            className="ml-auto shrink-0 inline-flex items-center gap-1 rounded border border-border/60 px-1.5 py-0.5 text-[10px] text-textMuted hover:bg-primary/10 hover:text-textMain disabled:opacity-40"
            title={t('aiChat.browser.importCookiesHint')}
            data-testid="browser-import-cookies"
          >
            <Cookie size={11} />
            {t('aiChat.browser.importCookies')}
          </button>
        </div>
      ) : null}

      {cookieNotice ? (
        <div
          className="shrink-0 border-b border-border px-2 py-1 text-[11px] text-textMuted break-words"
          data-testid="browser-cookie-notice"
        >
          {cookieNotice}
        </div>
      ) : null}

      {mode === 'agent' && agentId ? (
        <SharedBrowserView
          agent={agentId}
          session={sessionId}
          menu={moreMenu}
          normalize={normalizeUrl}
          onControl={setControlling}
          onUrl={setAgentUrl}
        />
      ) : (
        <>
          <div className="flex-shrink-0 flex items-center gap-1 border-b border-border px-1.5 py-1">
            <button
              type="button"
              onClick={() => webview()?.goBack?.()}
              disabled={!isElectron || !url}
              className="shrink-0 rounded p-1 text-textMuted hover:bg-primary/10 disabled:opacity-40"
              title={t('aiChat.browser.back')}
            >
              <ArrowLeft size={12} />
            </button>
            <button
              type="button"
              onClick={() => webview()?.goForward?.()}
              disabled={!isElectron || !url}
              className="shrink-0 rounded p-1 text-textMuted hover:bg-primary/10 disabled:opacity-40"
              title={t('aiChat.browser.forward')}
            >
              <ArrowRight size={12} />
            </button>
            <button
              type="button"
              onClick={() => {
                if (isElectron && url) webview()?.reload?.();
                else if (url) setNonce((n) => n + 1);
              }}
              disabled={!url}
              className="shrink-0 rounded p-1 text-textMuted hover:bg-primary/10 disabled:opacity-40"
              title={t('aiChat.browser.reload')}
              data-testid="browser-reload"
            >
              <RotateCw size={12} />
            </button>
            <input
              value={address}
              onChange={(e) => setAddress(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  go();
                }
              }}
              spellCheck={false}
              autoComplete="off"
              placeholder={t('aiChat.browser.placeholder')}
              data-testid="browser-address"
              className="min-w-0 flex-1 rounded-md border border-border bg-bgLight px-2 py-0.5 font-mono text-[11px] text-textMain outline-none focus:border-primary"
            />
            {compactChrome ? moreMenu : (
            <>
            <button
              type="button"
              onClick={() => go()}
              className="shrink-0 rounded p-1 text-textMuted hover:bg-primary/10"
              title={t('aiChat.browser.go')}
              data-testid="browser-go"
            >
              <Globe size={12} />
            </button>
            <button
              type="button"
              onClick={external}
              disabled={!url}
              className="shrink-0 rounded p-1 text-textMuted hover:bg-primary/10 disabled:opacity-40"
              title={t('aiChat.browser.openExternal')}
              data-testid="browser-open-external"
            >
              <ExternalLink size={12} />
            </button>
            </>
            )}
          </div>

          {agentId && (
            <div className="shrink-0 border-b border-border bg-primary/5 px-2 py-1 text-[11px] text-textMuted">
              {t('aiChat.browser.personalHint')}
            </div>
          )}
          {links.length && !compactChrome ? (
            <div className="flex-shrink-0 flex flex-wrap items-center gap-1 border-b border-border/60 px-1.5 py-1">
              <Home size={10} className="text-textMuted" />
              {links.map((l) => (
                <button
                  key={l.url}
                  type="button"
                  onClick={() => go(l.url)}
                  className="rounded border border-border/60 px-1.5 py-0.5 font-mono text-[10px] text-textMuted hover:bg-primary/10 hover:text-textMain"
                >
                  {l.label}
                </button>
              ))}
            </div>
          ) : null}

          {!isElectron && url ? (
            // In the browser build some sites cannot be embedded at all (X-Frame-Options, or a page
            // script that refuses to be framed — Baidu does the latter, so the area just stays blank
            // with no clue why). Say it where it happens, with the way out next to it.
            <div className="flex-shrink-0 flex items-center gap-1.5 border-b border-border/60 bg-amber-500/[0.07] px-2 py-0.5 text-[10px] text-textMuted">
              <span className="min-w-0 flex-1 truncate">{t('aiChat.browser.framingNote')}</span>
              <button
                type="button"
                onClick={external}
                data-testid="browser-iframe-hint-external"
                className="shrink-0 rounded border border-border px-1.5 py-0.5 text-textMain hover:bg-primary/10"
              >
                {t('aiChat.browser.openExternal')}
              </button>
            </div>
          ) : null}

          <div className="flex-1 min-h-0 relative bg-white dark:bg-neutral-900">
            {!url && !refused ? (
              <div className="h-full flex flex-col items-center justify-center gap-1 px-4 text-center">
                <Globe size={20} className="text-textMuted/50" />
                <div className="text-[11px] text-textMuted">
                  {t('aiChat.browser.empty', { defaultValue: '输入网址后回车，或用上面的本地服务快捷入口。' })}
                </div>
                <div className="text-[10px] text-textMuted/70 max-w-[22rem]">{t('aiChat.browser.framingNote')}</div>
              </div>
            ) : refused ? (
              <div className="h-full flex flex-col items-center justify-center gap-1 px-4 text-center">
                <div className="text-[11px] text-amber-500">{t('aiChat.browser.selfOrigin')}</div>
                <button
                  type="button"
                  onClick={external}
                  className="rounded border border-border px-2 py-0.5 text-[11px] text-textMain hover:bg-primary/10"
                >
                  {t('aiChat.browser.openExternal')}
                </button>
              </div>
            ) : isElectron ? (
              React.createElement('webview', {
                // Electron-only element: a real browser tab, so sites that refuse framing work.
                key: `${url}#${nonce}`,
                ref: (node: ElectronWebview | null) => {
                  viewRef.current = node;
                },
                src: url,
                partition: 'persist:opensquad-browser',
                allowpopups: 'true',
                style: { width: '100%', height: '100%', border: '0' },
                'data-testid': 'browser-webview',
              })
            ) : (
              <iframe
                key={`${url}#${nonce}`}
                src={url}
                title={url}
                data-testid="browser-iframe"
                // no allow-same-origin: a cross-origin guest gets storage, but a same-origin
                // one could reach the parent — and those are refused above.
                sandbox="allow-scripts allow-forms allow-popups allow-modals"
                referrerPolicy="no-referrer"
                className="h-full w-full border-0"
              />
            )}
          </div>

          {compactChrome ? null : (
          <div className="flex-shrink-0 px-2 py-0.5 text-[10px] leading-snug text-textMuted/70">
            {isElectron ? t('aiChat.browser.electronNote') : t('aiChat.browser.framingNote')}
          </div>
          )}
        </>
      )}
    </div>
  );
};

export default BrowserPanel;
