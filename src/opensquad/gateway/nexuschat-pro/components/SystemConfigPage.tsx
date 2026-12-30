import React, { useState, useEffect, useCallback, useRef, Suspense } from 'react';
import {
  X, Save, RefreshCw, Plus, FolderOpen, ExternalLink, Search, ArrowLeft, Menu,
  CheckCircle, AlertCircle, Palette, Info, SlidersHorizontal, Cable, Settings2,
  Check, Sun, Moon, Monitor,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { systemConfigAPI, versionAPI } from '../services/api';
import { getSystemConfigCached, peekSystemConfig, setSystemConfigCache } from '../services/configCache';
import { APP_VERSION } from '../utils/appVersion';
import {
  offerDesktopUpdate,
} from '../services/desktopUpdateOverlay';
import {
  loadUpdatePrefs,
  saveUpdatePrefs,
  subscribeUpdatePrefs,
  type UpdatePrefs,
} from '../services/updatePrefs';
import WorkspaceManager from './WorkspaceManager';
import { OpenSquadLoader } from './OpenSquadLoader';
import { ThemeSettingsPanel } from './ThemeSettingsModal';
import { SoftOverlay } from './SoftOverlay';
import {
  type WorkflowExpandLevel,
  readWorkflowExpandLevel,
  writeWorkflowExpandLevel,
} from '../utils/workflowExpandPref';
import { setLanguage } from '../i18n';
import { loadThemePrefs, updateThemePrefs } from '../utils/themeStore';
import './systemConfig.css';
import { SETTINGS_APP_NAV_ITEMS, visibleAppNavItems } from '../utils/appNavItems';
import { usePluginNavItems } from '../utils/usePluginNavItems';
import { usePluginEnabled } from '../utils/usePluginEnabled';

const PluginManagerPage = React.lazy(() =>
  import('./PluginManagerPage').then((m) => ({ default: m.PluginManagerPage })),
);
const ServiceManagerPage = React.lazy(() =>
  import('./ServiceManagerPage').then((m) => ({ default: m.ServiceManagerPage })),
);
const McpManagerPage = React.lazy(() =>
  import('./McpManagerPage').then((m) => ({ default: m.McpManagerPage })),
);
const ModsManagerPage = React.lazy(() =>
  import('./ModsManagerPage').then((m) => ({ default: m.ModsManagerPage })),
);
const SkillManagerPage = React.lazy(() =>
  import('./SkillManagerPage').then((m) => ({ default: m.SkillManagerPage })),
);
const RolesPage = React.lazy(() => import('./RolesPage'));
const ModelsPage = React.lazy(() => import('./ModelsPage'));
const LogsManagerPage = React.lazy(() =>
  import('./LogsManagerPage').then((m) => ({ default: m.LogsManagerPage })),
);
const MarketHubPage = React.lazy(() => import('./MarketHubPage'));
const PluginViewContainer = React.lazy(() =>
  import('./plugin-views/PluginViewContainer').then((m) => ({ default: m.PluginViewContainer })),
);

interface SystemConfigPageProps {
  isOpen: boolean;
  onClose: () => void;
  /** Optional tab to open when modal becomes visible */
  initialTab?: TabKey;
  /** Optional app panel (plugins / logs / …) to open inside settings */
  initialAppView?: string | null;
}

type TabKey = 'general' | 'theme' | 'workspace' | 'ports' | 'advanced' | 'about';

const NAV_ITEMS: { key: TabKey; i18nKey: string; icon: React.ReactNode }[] = [
  { key: 'general', i18nKey: 'systemConfig.tabs.general', icon: <Settings2 size={16} strokeWidth={1.75} /> },
  { key: 'theme', i18nKey: 'systemConfig.tabs.theme', icon: <Palette size={16} strokeWidth={1.75} /> },
  { key: 'workspace', i18nKey: 'systemConfig.tabs.workspace', icon: <FolderOpen size={16} strokeWidth={1.75} /> },
  { key: 'ports', i18nKey: 'systemConfig.tabs.ports', icon: <Cable size={16} strokeWidth={1.75} /> },
  { key: 'advanced', i18nKey: 'systemConfig.tabs.advanced', icon: <SlidersHorizontal size={16} strokeWidth={1.75} /> },
  { key: 'about', i18nKey: 'systemConfig.tabs.about', icon: <Info size={16} strokeWidth={1.75} /> },
];

const SETTINGS_TAB_KEY = 'opensquad_settings_tab';
const VALID_TABS = new Set<TabKey>(['general', 'theme', 'workspace', 'ports', 'advanced', 'about']);

function readSavedTab(): TabKey {
  try {
    const saved = localStorage.getItem(SETTINGS_TAB_KEY);
    if (saved && VALID_TABS.has(saved as TabKey)) return saved as TabKey;
  } catch {}
  return 'general';
}

// ---------- small reusable bits ----------

const Toggle: React.FC<{ label: string; value: boolean; onChange: (v: boolean) => void }> = ({ label, value, onChange }) => (
  <button type="button" className="os-pref-switch" role="switch" aria-checked={value}
    aria-label={label} onClick={() => onChange(!value)}><span /></button>
);

const FieldRow: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <label className="os-pref-field"><span>{label}</span><div>{children}</div></label>
);

const TextInput: React.FC<{
  value: string | number;
  onChange: (v: string) => void;
  type?: string;
  placeholder?: string;
}> = ({ value, onChange, type = 'text', placeholder }) => (
  <input
    type={type}
    value={value}
    onChange={e => onChange(e.target.value)}
    placeholder={placeholder}
    className="w-full px-3 py-1.5 bg-bgLight border border-border rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary/40"
  />
);

// ---------- Tab: General ----------

const WORKFLOW_EXPAND_OPTIONS: {
  id: WorkflowExpandLevel;
  titleKey: string;
  descKey: string;
  /** defaultValue fallback so a new level works before locale files catch up. */
  title: string;
  desc: string;
}[] = [
  {
    id: 'collapsed',
    titleKey: 'systemConfig.general.workflowExpand.collapsed',
    descKey: 'systemConfig.general.workflowExpand.collapsedDesc',
    title: '精简',
    desc: '折叠思考与工具流',
  },
  {
    id: 'thoughts',
    titleKey: 'systemConfig.general.workflowExpand.thoughts',
    descKey: 'systemConfig.general.workflowExpand.thoughtsDesc',
    title: '思考',
    desc: '展开深度思考',
  },
  {
    id: 'tools',
    titleKey: 'systemConfig.general.workflowExpand.tools',
    descKey: 'systemConfig.general.workflowExpand.toolsDesc',
    title: '工具调用',
    desc: '展开工具名称与输入，隐藏返回结果',
  },
  {
    id: 'full',
    titleKey: 'systemConfig.general.workflowExpand.full',
    descKey: 'systemConfig.general.workflowExpand.fullDesc',
    title: '完整',
    desc: '展开全部，含工具返回结果',
  },
];

const GeneralTab: React.FC<{
  level: WorkflowExpandLevel;
  onChange: (level: WorkflowExpandLevel) => void;
}> = ({ level, onChange }) => {
  const { t, i18n } = useTranslation();
  const [mode, setMode] = useState(() => loadThemePrefs().mode);
  const activeLang = i18n.language.startsWith('zh') ? 'zh' : 'en';
  return (
    <div className="os-pref-general">
      <h3>{t('systemConfig.interfaceHeading')}</h3>
      <div className="os-pref-box">
        <section className="os-pref-row">
          <div>
            <h4>{t('systemConfig.general.language.title')}</h4>
            <p>{t('systemConfig.general.language.hint')}</p>
          </div>
          <select value={activeLang} aria-label={t('systemConfig.general.language.title')}
            onChange={e => setLanguage(e.target.value === 'en' ? 'en' : 'zh')}>
            <option value="zh">简体中文</option>
            <option value="en">English</option>
          </select>
        </section>
        <section className="os-pref-row">
          <div>
            <h4>{t('themeSettings.appearanceMode')}</h4>
            <p>{t('systemConfig.modeHint')}</p>
          </div>
          <div className="os-pref-segments" role="group" aria-label={t('themeSettings.appearanceMode')}>
            {([['light', Sun], ['dark', Moon], ['system', Monitor]] as const).map(([id, Icon]) => (
              <button key={id} type="button" aria-pressed={mode === id}
                onClick={() => setMode(updateThemePrefs({ mode: id }).mode)}>
                <Icon size={15} />{t(`themeSettings.mode.${id}`)}
              </button>
            ))}
          </div>
        </section>
      </div>
      <h3>{t('systemConfig.workflowHeading')}</h3>
      <fieldset className="os-pref-box os-pref-options">
        <legend className="sr-only">{t('systemConfig.general.workflowExpand.title')}</legend>
        {WORKFLOW_EXPAND_OPTIONS.map(opt => (
          <label key={opt.id} data-picked={level === opt.id}>
            <input type="radio" name="workflow-display" value={opt.id} checked={level === opt.id}
              onChange={() => onChange(opt.id)} />
            <span>
              <strong>{t(opt.titleKey, { defaultValue: opt.title })}</strong>
              <span>{t(opt.descKey, { defaultValue: opt.desc })}</span>
            </span>
          </label>
        ))}
      </fieldset>
      {/* Desktop only: this is the switch that makes "reboot → agents come back and carry
          on" work, so it lives where the language switch is. Hidden (not faked) outside
          Electron, and it shows the OS's own answer rather than the stored preference. */}
      {window.electronEnv?.getStartupPrefs ? <StartupToggle /> : null}
    </div>
  );
};

// ---------- Startup (login item) ----------

/**
 * Whether the app starts with the OS login.
 *
 * The value shown is what the *OS* reports (`getLoginItemSettings`), not the file we wrote:
 * a login item can be disabled from Task Manager's startup tab, and pretending otherwise is
 * how a user ends up trusting a switch that does nothing.
 */
const StartupToggle: React.FC = () => {
  const { t } = useTranslation();
  const [prefs, setPrefs] = useState<{ openAtLogin: boolean } | null>(null);

  useEffect(() => {
    const env = window.electronEnv;
    if (!env?.getStartupPrefs) return;
    let alive = true;
    void env
      .getStartupPrefs()
      .then((next) => {
        if (alive) setPrefs(next);
      })
      .catch(() => {
        /* leave it hidden rather than guess */
      });
    return () => {
      alive = false;
    };
  }, []);

  if (!prefs) return null;
  return (
    <section className="os-pref-box os-pref-startup">
      <h4 className="text-sm font-semibold text-textMain">{t('systemConfig.general.openAtLogin.title')}</h4>
      <p className="mt-1 text-xs leading-relaxed text-textMuted">
        {t('systemConfig.general.openAtLogin.hint')}
      </p>
      <div className="mt-3 flex items-center justify-between gap-3">
        <p className="text-sm text-textMain">{t('systemConfig.general.openAtLogin.label')}</p>
        <Toggle label={t('systemConfig.general.openAtLogin.label')}
          value={prefs.openAtLogin}
          onChange={(value) => {
            const env = window.electronEnv;
            if (!env?.setStartupPrefs) return;
            void env
              .setStartupPrefs({ openAtLogin: value })
              .then(setPrefs)
              .catch(() => {
                /* the OS refused (managed machine): keep showing the real state */
              });
          }}
        />
      </div>
    </section>
  );
};

// ---------- Tab: Ports ----------

// Plugin-specific ports moved to plugin manager panel
const PLUGIN_PORT_KEYS = new Set(['whisper', 'websearch']);

const PortsTab: React.FC<{
  ports: Record<string, number>;
  hosts: Record<string, string>;
  onChange: (ports: Record<string, number>, hosts: Record<string, string>) => void;
}> = ({ ports, hosts, onChange }) => {
  const { t } = useTranslation();
  const allKeys = Array.from(new Set([...Object.keys(ports), ...Object.keys(hosts)]))
    .filter(k => !PLUGIN_PORT_KEYS.has(k));
  return (
    <div className="os-pref-box os-pref-ports">
      {allKeys.map(key => (
        <section key={key}>
          <h4 className="capitalize">{key}</h4>
          {ports[key] !== undefined && (
            <label>
              {t('systemConfig.port')}
              <TextInput type="number" value={ports[key]}
                onChange={v => onChange({ ...ports, [key]: Number(v) }, hosts)} />
            </label>
          )}
          {hosts[key] !== undefined && (
            <label>
              {t('systemConfig.bindAddress')}
              <TextInput value={hosts[key]} placeholder="0.0.0.0"
                onChange={v => onChange(ports, { ...hosts, [key]: v })} />
            </label>
          )}
        </section>
      ))}
    </div>
  );
};

// ---------- Tab: Advanced ----------

const AdvancedTab: React.FC<{
  config: Record<string, any>;
  onChange: (patch: Record<string, any>) => void;
  newDir: string;
  setNewDir: (path: string) => void;
}> = ({ config, onChange, newDir, setNewDir }) => {
  const { t } = useTranslation();
  const logging = config.logging || {};
  const filesystem = config.filesystem || {};
  const workspaceDirs: string[] = filesystem.workspace_dirs || [];

  const addDir = () => {
    const trimmed = newDir.trim();
    if (!trimmed || workspaceDirs.includes(trimmed)) return;
    onChange({ filesystem: { ...filesystem, workspace_dirs: [...workspaceDirs, trimmed] } });
    setNewDir('');
  };

  const removeDir = (idx: number) => {
    onChange({ filesystem: { ...filesystem, workspace_dirs: workspaceDirs.filter((_, i) => i !== idx) } });
  };

  return (
    <div className="space-y-6">
      {/* Logging */}
      <div className="os-pref-box os-pref-advanced">
        <h3>{t('systemConfig.advanced.logging')}</h3>
        <FieldRow label={t('systemConfig.advanced.logDir')}>
          <TextInput value={logging.log_dir ?? ''} placeholder={t('systemConfig.advanced.logDirPlaceholder')} onChange={v => onChange({ logging: { ...logging, log_dir: v } })} />
        </FieldRow>
        <FieldRow label={t('systemConfig.advanced.maxFileSize')}>
          <TextInput type="number" value={logging.max_size_mb ?? 3} onChange={v => onChange({ logging: { ...logging, max_size_mb: Number(v) } })} />
        </FieldRow>
        <FieldRow label={t('systemConfig.advanced.backupCount')}>
          <TextInput type="number" value={logging.backup_count ?? 5} onChange={v => onChange({ logging: { ...logging, backup_count: Number(v) } })} />
        </FieldRow>
        <FieldRow label={t('systemConfig.advanced.logLevel')}>
          <div className="flex items-center gap-2">
            <select
              value={logging.log_level ?? 'INFO'}
              onChange={e => {
                const newLevel = e.target.value;
                onChange({ logging: { ...logging, log_level: newLevel } });
                systemConfigAPI.setLogLevel(newLevel).catch(() => {});
              }}
              className="flex-1 px-3 py-1.5 bg-bgLight border border-border rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary/40"
            >
              {['DEBUG', 'INFO', 'WARNING', 'ERROR'].map(l => <option key={l} value={l}>{l}</option>)}
            </select>
            <span className="text-xs text-green-600 whitespace-nowrap">{t('systemConfig.advanced.instantEffect')}</span>
          </div>
        </FieldRow>
        <FieldRow label={t('systemConfig.toolDebug')}>
          <Toggle label={t('systemConfig.toolDebug')} value={!!logging.tool_call_debug}
            onChange={v => onChange({ logging: { ...logging, tool_call_debug: v } })} />
        </FieldRow>
      </div>

      {/* Filesystem global workspace whitelist */}
      <div className="os-pref-box os-pref-advanced">
        <h3>{t('systemConfig.advanced.fsWhitelist')}</h3>
        <p className="text-xs text-textMuted mb-3 leading-relaxed">
          {t('systemConfig.advanced.fsWhitelistDesc')}
        </p>
        <div className="flex flex-col gap-1.5 mb-3">
          {workspaceDirs.length === 0 && (
            <p className="text-xs text-textMuted/60 italic py-1">{t('systemConfig.advanced.noExtraDirs')}</p>
          )}
          {workspaceDirs.map((dir, idx) => (
            <div key={idx} className="flex items-center gap-2 bg-panel border border-border rounded-lg px-3 py-2 group">
              <FolderOpen size={13} className="text-primary shrink-0" />
              <span className="flex-1 text-sm font-mono text-textMain truncate" title={dir}>{dir}</span>
              <button
                type="button"
                onClick={() => removeDir(idx)}
                aria-label={`${t('common.delete')} ${dir}`}
                className="p-1.5 text-textMuted hover:text-red-500 transition-all shrink-0"
              >
                <X size={14} />
              </button>
            </div>
          ))}
        </div>
        <div className="flex gap-2">
          <input
            value={newDir}
            onChange={e => setNewDir(e.target.value)}
            aria-label={t('systemConfig.advanced.addDirPlaceholder')}
            onKeyDown={e => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) addDir(); }}
            placeholder={t('systemConfig.advanced.addDirPlaceholder')}
            className="flex-1 px-3 py-1.5 bg-bgLight border border-border rounded-lg text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary/40"
          />
          <button
            type="button"
            aria-label={t('systemConfig.addFolder')}
            onClick={addDir}
            disabled={!newDir.trim()}
            className="px-3 py-1.5 bg-primary/10 text-primary rounded-lg hover:bg-primary/20 transition-colors disabled:opacity-40 flex items-center gap-1"
          >
            <Plus size={14} />
          </button>
        </div>
      </div>
    </div>
  );
};

// ---------- Tab: About ----------

const VERSION_CHECK_CACHE_KEY = 'opensquad_version_check_v1';

interface VersionInfoState {
  current: string;
  channel: 'stable' | 'dev' | 'pre-release' | 'local' | 'unknown';
  latest: string | null;
  url: string | null;
  update_available: boolean;
  check_skipped: boolean;
  skip_reason: string | null;
  check_failed: boolean;
  check_error: string | null;
  download_url: string | null;
  download_name: string | null;
  download_size: number | null;
}

const AboutTab: React.FC = () => {
  const { t } = useTranslation();
  const isDesktopApp = Boolean(window.electronEnv?.isElectron) && !import.meta.env.DEV;
  const [updatePrefs, setUpdatePrefs] = useState<UpdatePrefs | null>(null);
  useEffect(() => {
    void loadUpdatePrefs();
    return subscribeUpdatePrefs(setUpdatePrefs);
  }, []);
  const [versionInfo, setVersionInfo] = useState<VersionInfoState>(() => {
    try {
      const cached = sessionStorage.getItem(VERSION_CHECK_CACHE_KEY);
      if (cached) {
        const parsed = JSON.parse(cached);
        return {
          current: parsed.current ?? APP_VERSION,
          channel: parsed.channel ?? 'unknown',
          latest: parsed.latest ?? null,
          url: parsed.url ?? null,
          update_available: Boolean(parsed.update_available),
          check_skipped: Boolean(parsed.check_skipped),
          skip_reason: parsed.skip_reason ?? null,
          check_failed: Boolean(parsed.check_failed),
          check_error: parsed.check_error ?? null,
          download_url: parsed.download_url ?? null,
          download_name: parsed.download_name ?? null,
          download_size: parsed.download_size ?? null,
        };
      }
    } catch {}
    return {
      current: APP_VERSION,
      channel: 'unknown',
      latest: null,
      url: null,
      update_available: false,
      check_skipped: false,
      skip_reason: null,
      check_failed: false,
      check_error: null,
      download_url: null,
      download_name: null,
      download_size: null,
    };
  });
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [updateChecked, setUpdateChecked] = useState(() => {
    try {
      return Boolean(sessionStorage.getItem(VERSION_CHECK_CACHE_KEY));
    } catch {
      return false;
    }
  });

  // Hand the manual "update available" result to the shared update UI: it opens
  // the changelog popup and the progress notification (background download;
  // install only on the user's confirmation). No window.confirm here.
  const promptAndInstallUpdate = useCallback(async (info: VersionInfoState) => {
    if (!info.download_url || !info.download_name) {
      setError(t('systemConfig.about.desktopUpdateAssetMissing'));
      return;
    }
    offerDesktopUpdate({
      version: info.latest ?? '',
      releaseUrl: info.url ?? undefined,
      downloadUrl: info.download_url,
      fileName: info.download_name,
    });
  }, [t]);

  const handleCheck = async () => {
    if (versionInfo.check_skipped) {
      return;
    }
    setChecking(true);
    setError(null);
    try {
      const platform = window.electronEnv?.platform;
      const arch = window.electronEnv?.arch;
      const data = await versionAPI.check(isDesktopApp ? platform : undefined, isDesktopApp ? arch : undefined);
      const next: VersionInfoState = {
        current: data.current || APP_VERSION,
        channel: data.channel,
        latest: data.latest,
        url: data.url,
        update_available: data.update_available,
        check_skipped: data.check_skipped,
        skip_reason: data.skip_reason,
        check_failed: Boolean(data.check_failed),
        check_error: data.check_error ?? null,
        download_url: data.download_url ?? null,
        download_name: data.download_name ?? null,
        download_size: data.download_size ?? null,
      };
      setVersionInfo(next);
      setUpdateChecked(true);
      sessionStorage.setItem(VERSION_CHECK_CACHE_KEY, JSON.stringify(next));

      if (
        isDesktopApp &&
        next.update_available &&
        next.download_url &&
        next.download_name
      ) {
        await promptAndInstallUpdate(next);
      }
    } catch (e: any) {
      setError(e?.message || t('systemConfig.about.checkUpdateFailed'));
    } finally {
      setChecking(false);
    }
  };

  /**
   * True when the page assets disagree with the running install.
   *
   * `APP_VERSION` is the constant baked into this bundle; `versionInfo.current`
   * is what the backend reports. They are built from the same pyproject.toml, so
   * in a healthy install they match — a mismatch means the browser/Electron cache
   * served a bundle from an earlier build (the field report behind the
   * Cache-Control work: the UI kept rendering the previous release).
   */
  const bundleVersion = APP_VERSION;
  const servedVersion = versionInfo.current;
  const versionStale =
    Boolean(servedVersion) &&
    servedVersion !== 'unknown' &&
    Boolean(bundleVersion) &&
    bundleVersion !== 'unknown' &&
    bundleVersion !== '0.0.0' &&
    bundleVersion !== servedVersion;

  return (
    <div className="space-y-6">
      {/* Current Version */}
      <div className="rounded-xl border border-border bg-bgLight px-6 py-5">
        <div className="flex items-center gap-3 mb-4">
          <div className="w-12 h-12 rounded-xl bg-primary/10 flex items-center justify-center">
            <span className="text-2xl font-bold text-primary">OS</span>
          </div>
          <div>
            <h3 className="text-lg font-bold text-textMain">OpenSquad</h3>
            <p className="text-sm text-textMuted">Local-first Multi-Agent Collaboration Framework</p>
          </div>
        </div>
        <div className="flex items-center gap-2 text-sm flex-wrap">
          <span className="text-textMuted">{t('systemConfig.about.currentVersion')}</span>
          {/* The backend reports the installed version; APP_VERSION is only the
              constant baked into this bundle. A cached bundle would otherwise
              keep claiming the old version long after the install moved on. */}
          <span className="font-mono font-semibold text-textMain px-2 py-0.5 bg-primary/10 rounded">
            v{versionInfo.current}
          </span>
          {versionInfo.channel && versionInfo.channel !== 'unknown' && (
            <span
              className={`text-xs font-medium px-2 py-0.5 rounded ${
                versionInfo.channel === 'stable'
                  ? 'bg-green-100 text-green-700'
                  : 'bg-blue-100 text-blue-700'
              }`}
              title={`Release channel: ${versionInfo.channel}`}
            >
              {t(`systemConfig.about.channel.${versionInfo.channel}`)}
            </span>
          )}
        </div>
        {versionStale && (
          <p className="mt-3 text-xs text-amber-600">
            {t('systemConfig.about.staleBundleHint', {
              bundle: bundleVersion,
              served: servedVersion,
            })}
          </p>
        )}
      </div>

      {/* Update Check */}
      <div className="rounded-xl border border-border bg-bgLight px-6 py-5">
        <p className="text-xs font-bold text-textMuted uppercase mb-4">{t('systemConfig.about.versionCheck')}</p>
        <button
          onClick={handleCheck}
          disabled={checking || versionInfo.check_skipped}
          className="w-full py-2.5 bg-primary/10 text-primary rounded-lg font-medium hover:bg-primary/20 transition-colors flex items-center justify-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed"
        >
          {checking ? <OpenSquadLoader size={16} /> : <RefreshCw size={16} />}
          {checking ? t('systemConfig.about.checking') : t('systemConfig.about.checkUpdate')}
        </button>

        {/* Auto-update preferences — desktop only. These make updates land
            without interrupting work: download in the background, then apply
            on the next quit (or, optionally, once the app is idle). */}
        {isDesktopApp && updatePrefs && (
          <div className="mt-4 pt-4 border-t border-border space-y-3">
            <p className="text-xs font-bold text-textMuted uppercase">
              {t('systemConfig.about.updatePrefsTitle')}
            </p>
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0">
                <p className="text-sm text-textMain">{t('systemConfig.about.updatePrefsAutoDownload')}</p>
                <p className="text-xs text-textMuted">{t('systemConfig.about.updatePrefsAutoDownloadHint')}</p>
              </div>
              <Toggle label={t('systemConfig.about.updatePrefsAutoDownload')}
                value={updatePrefs.autoDownload}
                onChange={(v) => { void saveUpdatePrefs({ autoDownload: v }); }}
              />
            </div>
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0">
                <p className="text-sm text-textMain">{t('systemConfig.about.updatePrefsInstallOnQuit')}</p>
                <p className="text-xs text-textMuted">{t('systemConfig.about.updatePrefsInstallOnQuitHint')}</p>
              </div>
              <Toggle label={t('systemConfig.about.updatePrefsInstallOnQuit')}
                value={updatePrefs.installOnQuit}
                onChange={(v) => { void saveUpdatePrefs({ installOnQuit: v }); }}
              />
            </div>
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0">
                <p className="text-sm text-textMain">{t('systemConfig.about.updatePrefsAutoInstallIdle')}</p>
                <p className="text-xs text-textMuted">{t('systemConfig.about.updatePrefsAutoInstallIdleHint')}</p>
              </div>
              <Toggle label={t('systemConfig.about.updatePrefsAutoInstallIdle')}
                value={updatePrefs.autoInstallWhenIdle}
                onChange={(v) => { void saveUpdatePrefs({ autoInstallWhenIdle: v }); }}
              />
            </div>
          </div>
        )}

        {error && (
          <div className="mt-3 px-4 py-2 bg-red-50 border border-red-200 rounded-lg text-sm text-red-600 flex items-center gap-2">
            <AlertCircle size={16} />
            {error}
          </div>
        )}

        {versionInfo.check_skipped && (
          <div className="mt-3 px-4 py-3 bg-blue-50 border border-blue-200 rounded-lg text-sm text-blue-800">
            <div className="font-medium mb-1">{t('systemConfig.about.checkSkippedTitle')}</div>
            <p className="text-xs text-blue-700">
              {versionInfo.skip_reason || t('systemConfig.about.checkSkippedGeneric')}
            </p>
          </div>
        )}

        {updateChecked && !checking && !error && !versionInfo.check_skipped && versionInfo.check_failed && (
          <div className="mt-4 px-4 py-3 bg-amber-50 border border-amber-200 rounded-lg text-amber-800">
            <div className="flex items-center gap-2 text-sm font-medium">
              <AlertCircle size={16} />
              {t('systemConfig.about.checkUpdateFailed')}
            </div>
            <p className="text-xs text-amber-700 mt-1">{t('systemConfig.about.checkFailedHint')}</p>
            {versionInfo.url && (
              <a
                href={versionInfo.url}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-xs text-primary hover:underline mt-2"
              >
                {t('systemConfig.about.viewRelease')} <ExternalLink size={12} />
              </a>
            )}
          </div>
        )}

        {updateChecked && !checking && !error && !versionInfo.check_skipped && !versionInfo.check_failed && (
          <div className="mt-4 space-y-3">
            {versionInfo.update_available ? (
              <div className="px-4 py-3 bg-amber-50 border border-amber-200 rounded-lg space-y-3">
                <div className="flex items-center gap-2 text-amber-700 font-medium text-sm">
                  <AlertCircle size={16} />
                  {t('systemConfig.about.newVersion', { version: versionInfo.latest })}
                </div>
                <p className="text-xs text-amber-600">{t('systemConfig.about.updateHint')}</p>
                {isDesktopApp && versionInfo.download_url && versionInfo.download_name && (
                  <button
                    type="button"
                    onClick={() => promptAndInstallUpdate(versionInfo)}
                    className="w-full py-2 bg-primary text-white rounded-lg text-sm font-medium hover:bg-primary/90 transition-colors"
                  >
                    {t('systemConfig.about.desktopUpdateNow')}
                  </button>
                )}
                {isDesktopApp && !versionInfo.download_url && (
                  <p className="text-xs text-amber-600">{t('systemConfig.about.desktopUpdateAssetMissing')}</p>
                )}
                {versionInfo.url && (
                  <a
                    href={versionInfo.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1 text-xs text-primary hover:underline"
                  >
                    {t('systemConfig.about.viewRelease')} <ExternalLink size={12} />
                  </a>
                )}
              </div>
            ) : (
              <div className="px-4 py-3 bg-green-50 border border-green-200 rounded-lg flex items-center gap-2 text-green-700 text-sm">
                <CheckCircle size={16} />
                {t('systemConfig.about.alreadyLatest')}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Links */}
      <div className="rounded-xl border border-border bg-bgLight px-6 py-5">
        <p className="text-xs font-bold text-textMuted uppercase mb-3">{t('systemConfig.about.links')}</p>
        <div className="space-y-2">
          <a
            href="https://github.com/opensquad-ai/opensquad"
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-2 text-sm text-textMuted hover:text-primary transition-colors"
          >
            <ExternalLink size={14} /> {t('systemConfig.about.github')}
          </a>
          <a
            href="https://github.com/opensquad-ai/opensquad/issues"
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-2 text-sm text-textMuted hover:text-primary transition-colors"
          >
            <ExternalLink size={14} /> {t('systemConfig.about.issues')}
          </a>
          <a
            href="https://github.com/opensquad-ai/opensquad-plugins"
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-2 text-sm text-textMuted hover:text-primary transition-colors"
          >
            <ExternalLink size={14} /> {t('systemConfig.about.pluginStore')}
          </a>
        </div>
      </div>
    </div>
  );
};

// ---------- Main Modal ----------

export const SystemConfigPage: React.FC<SystemConfigPageProps> = ({
  isOpen,
  onClose,
  initialTab,
  initialAppView = null,
}) => {
  const { t } = useTranslation();
  const [activeTab, setActiveTab] = useState<TabKey>(() =>
    initialTab && VALID_TABS.has(initialTab) ? initialTab : readSavedTab(),
  );
  const [activeAppView, setActiveAppView] = useState<string | null>(null);
  const pluginNavItems = usePluginNavItems();
  const pluginEnabled = usePluginEnabled();

  const [query, setQuery] = useState('');
  const [menuOpen, setMenuOpen] = useState(false);
  const [config, setConfig] = useState<Record<string, any> | null>(peekSystemConfig);
  const [newDir, setNewDir] = useState('');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [generalLevel, setGeneralLevel] = useState<WorkflowExpandLevel>(readWorkflowExpandLevel);
  const [initialLevel, setInitialLevel] = useState(generalLevel);
  const [changed, setChanged] = useState(false);
  const sequence = useRef(0);
  const content = useRef<HTMLDivElement>(null);
  const navigation = useRef<HTMLInputElement>(null);
  const showingApp = !!activeAppView;
  const serverPage = !showingApp && (activeTab === 'ports' || activeTab === 'advanced');
  const dirtyConfig = changed || !!newDir.trim();
  const dirty = dirtyConfig || generalLevel !== initialLevel;
  const selectConfigTab = (tab: TabKey) => { setActiveAppView(null); setActiveTab(tab); };
  const selectAppView = setActiveAppView;
  const backFromApp = () => setActiveAppView(null);

  const load = useCallback(async (force: boolean) => {
    const request = ++sequence.current;
    setLoading(true);
    setError(null);
    try {
      const response = await getSystemConfigCached(force);
      if (sequence.current !== request) return;
      setConfig(response);
      setNewDir('');
      setChanged(false);
      setSaved(false);
    } catch (e: any) {
      if (sequence.current === request) setError(e?.message || '');
    } finally {
      if (sequence.current === request) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!isOpen) return;
    setActiveAppView(initialAppView);
    if (initialTab && VALID_TABS.has(initialTab)) setActiveTab(initialTab);
    const current = readWorkflowExpandLevel();
    setInitialLevel(current);
    setGeneralLevel(current);
    setNewDir('');
    setChanged(false);
    setSaved(false);
    setQuery('');
    setMenuOpen(false);
    const cached = peekSystemConfig();
    setConfig(cached);
    void load(!!cached);
    return () => { sequence.current++; };
  }, [isOpen, initialAppView, initialTab, load]);

  useEffect(() => {
    try { localStorage.setItem(SETTINGS_TAB_KEY, activeTab); } catch {}
    if (content.current) content.current.scrollTop = 0;
  }, [activeTab, activeAppView]);

  useEffect(() => {
    if (menuOpen) navigation.current?.focus();
  }, [menuOpen]);

  const patch = (updates: Record<string, any>) => {
    // A delayed background refresh must never replace edits to the cached values.
    sequence.current++;
    setLoading(false);
    setConfig(prev => prev ? { ...prev, ...updates } : prev);
    setChanged(true);
    setSaved(false);
    setError(null);
  };

  const close = () => {
    if (!saving && (!dirty || window.confirm(t('systemConfig.discard')))) onClose();
  };

  const handleSave = async () => {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      if (dirtyConfig && config) {
        const filesystem = config.filesystem || {};
        const dirs = filesystem.workspace_dirs || [];
        const dir = newDir.trim();
        // Use the same snapshot for persistence, the cache and the editor.
        const next = dir && !dirs.includes(dir)
          ? { ...config, filesystem: { ...filesystem, workspace_dirs: [...dirs, dir] } }
          : config;
        await systemConfigAPI.update(next);
        setSystemConfigCache(next);
        setConfig(next);
        setNewDir('');
        setChanged(false);
        setSaved(true);
      }
      if (generalLevel !== initialLevel) {
        writeWorkflowExpandLevel(generalLevel);
        setInitialLevel(generalLevel);
      }
      if (!serverPage && !dirtyConfig) onClose();
    } catch (e: any) {
      setError(e?.message || t('systemConfig.saveFailed'));
    } finally {
      setSaving(false);
    }
  };
  const appFallback = (
    <div className="flex h-full min-h-[12rem] items-center justify-center text-textMuted">
      <OpenSquadLoader size={22} />
    </div>
  );

  const configNavItems = NAV_ITEMS.map((item) => ({
    key: item.key,
    label: t(item.i18nKey),
    icon: item.icon,
    active: !showingApp && activeTab === item.key,
    onSelect: () => selectConfigTab(item.key),
  }));
  const appNavItems = [
    ...visibleAppNavItems(SETTINGS_APP_NAV_ITEMS, pluginEnabled).map((item) => {
      const Icon = item.icon;
      return {
        key: item.view,
        label: t(item.i18nKey),
        icon: <Icon size={16} strokeWidth={1.75} />,
        active: activeAppView === item.view,
        onSelect: () => selectAppView(item.view),
      };
    }),
    ...pluginNavItems.map((item) => ({
      key: `plugin-nav-${item.name}-${item.view}`,
      label: item.label,
      icon: (
        <span className="flex h-4 w-4 shrink-0 items-center justify-center rounded bg-primary/15 text-[9px] font-bold text-primary">
          {(item.label || item.name).charAt(0).toUpperCase()}
        </span>
      ),
      active: activeAppView === item.view,
      onSelect: () => selectAppView(item.view),
    })),
  ];
  const all = [...configNavItems, ...appNavItems];
  const keyword = query.trim().toLocaleLowerCase();
  const terms: Record<string, string> = {
    general: [t('systemConfig.general.language.title'), t('systemConfig.workflowHeading'), t('systemConfig.general.openAtLogin.title'), 'language workflow 语言 工具调用 思考'].join(' '),
    theme: [t('systemConfig.themeIntro'), 'theme dark 颜色 深色 浅色 外观 缩放'].join(' '),
    ports: [t('systemConfig.portsIntro'), 'gateway launcher registry host'].join(' '),
    advanced: [t('systemConfig.advancedIntro'), t('systemConfig.advanced.fsWhitelist'), 'logging debug'].join(' '),
    workspace: t('systemConfig.workspaceIntro'), about: t('systemConfig.aboutIntro'),
  };
  const matches = (item: typeof all[number]) =>
    [item.label, item.key, terms[item.key]].some(text => text?.toLocaleLowerCase().includes(keyword));
  const runtime = ['services', 'ports', 'logs', 'advanced', 'about'];
  const groups = [
    { title: t('systemConfig.prefs'), items: configNavItems.filter(i => !runtime.includes(i.key)) },
    { title: t('systemConfig.agents'), items: appNavItems.filter(i => !runtime.includes(i.key)) },
    { title: t('systemConfig.runtime'), items: runtime.flatMap(k => all.filter(i => i.key === k)) },
  ].map(group => ({ ...group, items: group.items.filter(matches) })).filter(group => group.items.length);
  const select = (item: typeof all[number]) => {
    item.onSelect();
    setQuery('');
    setMenuOpen(false);
  };
  const title = all.find(item => item.active)?.label || t('systemConfig.title');
  const invalidPort = !!config?.ports && Object.entries(config.ports as Record<string, number>)
    .some(([key, port]) => !PLUGIN_PORT_KEYS.has(key) && (!Number.isInteger(port) || port < 1 || port > 65535));
  const prompt = newDir.trim() ? t('systemConfig.addedOnSave')
    : dirtyConfig ? t('systemConfig.unsaved') : saved && serverPage ? t('systemConfig.saved')
    : serverPage ? t('systemConfig.restartHint')
    : activeTab === 'theme' ? t('systemConfig.liveHint') : t('systemConfig.workflowHint');
  return (
    <SoftOverlay open={isOpen} onBackdrop={close} zClass="z-[100]" className="!p-0"
      panelClassName="w-full h-full">
      <div className="os-modal-shell mobile-safe-shell !rounded-none !border-0 os-preferences"
        data-menu-open={menuOpen} role="dialog" aria-modal="true" aria-label={t('systemConfig.title')}
        onKeyDown={e => {
          if (e.key !== 'Escape' || e.defaultPrevented || e.nativeEvent.isComposing) return;
          if (menuOpen) { e.stopPropagation(); setMenuOpen(false); }
          else if (!showingApp && !(e.target instanceof HTMLSelectElement)) close();
        }}>
        <aside className="os-pref-rail">
          <button type="button" className="os-pref-back" onClick={close}>
            <ArrowLeft size={17} />{t('systemConfig.backToApp')}
          </button>
          <h1>{t('systemConfig.title')}</h1>
          <div className="os-pref-search">
            <Search size={15} />
            <input ref={navigation} aria-label={t('systemConfig.search')} placeholder={t('systemConfig.search')}
              value={query} onChange={e => setQuery(e.target.value)}
              onKeyDown={e => {
                if (e.nativeEvent.isComposing) return;
                if (e.key === 'Escape' && query) { e.stopPropagation(); setQuery(''); }
                if (e.key === 'Enter' && groups.length) select(groups[0].items[0]);
              }} />
            {query && <button type="button" aria-label={t('common.clear')} onClick={() => setQuery('')}><X size={14} /></button>}
          </div>
          <nav aria-label={t('systemConfig.title')}>
            {groups.map(group => (
              <div key={group.title}>
                <h2>{group.title}</h2>
                {group.items.map(item => (
                  <button type="button" key={item.key} title={item.label} data-testid={`setting-${item.key}`}
                    aria-current={item.active ? 'page' : undefined} onClick={() => select(item)}>
                    {item.icon}<span>{item.label}</span>
                  </button>
                ))}
              </div>
            ))}
            {!groups.length && <p role="status">{t('systemConfig.noMatch')}</p>}
          </nav>
          <button className="os-pref-mobile" type="button" onClick={() => setMenuOpen(false)}>
            <ArrowLeft size={16} />{title}
          </button>
        </aside>
        <div className="os-pref-main">
          <header className="os-pref-head">
            <button type="button" className="os-pref-mobile" data-testid="settings-menu"
              aria-label={t('systemConfig.title')} onClick={() => setMenuOpen(true)}><Menu size={19} /></button>
            <span>{t('systemConfig.title')}<span aria-hidden="true">/</span><strong>{title}</strong></span>
            <button type="button" onClick={close} disabled={saving} aria-label={t('common.close')}>
              <X size={19} />
            </button>
          </header>
          {error !== null && <div className="os-pref-error" role="alert">{error || t('systemConfig.loadFailed')}</div>}
          {showingApp ? (
            <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-bgLight">
              <Suspense fallback={appFallback}>
                <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
                  {activeAppView === 'plugins' ? (
                    <PluginManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'mods' ? (
                    <ModsManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'services' ? (
                    <ServiceManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'mcp' ? (
                    <McpManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'skills' ? (
                    <SkillManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'roles' ? (
                    <RolesPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'models' ? (
                    <ModelsPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'logs' ? (
                    <LogsManagerPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView === 'market' ? (
                    <MarketHubPage onBack={backFromApp} />
                  ) : null}
                  {activeAppView && activeAppView.includes(':') ? (
                    <PluginViewContainer viewKey={activeAppView} onBack={backFromApp} />
                  ) : null}
                </div>
              </Suspense>
            </div>
          ) : (
            <div className="os-pref-content" ref={content}>
              <div className="os-pref-column">
                <h2>{title}</h2>
                <p>{t(`systemConfig.${activeTab}Intro`)}</p>
                {activeTab === 'general' && <GeneralTab level={generalLevel} onChange={setGeneralLevel} />}
                {activeTab === 'theme' && <ThemeSettingsPanel />}
                {activeTab === 'about' && <AboutTab />}
                {activeTab === 'workspace' && <WorkspaceManager />}
                {serverPage && !config && loading && appFallback}
                {serverPage && config && (
                  <fieldset className="min-w-0" disabled={saving}>
                    {activeTab === 'ports' ? (
                      <PortsTab ports={config.ports || {}} hosts={config.hosts || {}}
                        onChange={(ports, hosts) => patch({ ports, hosts })} />
                    ) : (
                      <AdvancedTab config={config} onChange={patch} newDir={newDir}
                        setNewDir={path => { sequence.current++; setLoading(false); setNewDir(path); setSaved(false); }} />
                    )}
                  </fieldset>
                )}
              </div>
            </div>
          )}
          {(dirty || serverPage || (!showingApp && ['general', 'theme'].includes(activeTab))) && (
            <footer className="os-pref-footer">
              <div>
                <span role="status">
                  {saved && serverPage && !dirty && <Check size={15} />}
                  {dirtyConfig && invalidPort ? t('systemConfig.invalidPort') : prompt}
                </span>
                {serverPage && (
                  <button type="button" disabled={saving || loading} aria-label={t('systemConfig.reload')} title={t('systemConfig.reload')}
                    onClick={() => { if (!dirtyConfig || window.confirm(t('systemConfig.discard'))) void load(true); }}>
                    <RefreshCw size={15} className={loading ? 'animate-spin' : ''} />
                  </button>
                )}
                {dirty && (
                  <button type="button" onClick={close} disabled={saving}>{t('common.cancel')}</button>
                )}
                <button type="button" data-testid="settings-apply" onClick={handleSave}
                  disabled={saving || (dirtyConfig && (invalidPort || !config)) || (serverPage && !dirty)}>
                  {saving ? <OpenSquadLoader size={16} /> : dirtyConfig || serverPage ? <Save size={15} /> : null}
                  {dirtyConfig || serverPage ? t('common.save') : t('themeSettings.done')}
                </button>
              </div>
            </footer>
          )}
        </div>
      </div>
    </SoftOverlay>
  );
};
