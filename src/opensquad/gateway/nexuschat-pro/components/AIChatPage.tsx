/**
 * AIChatPage - Native AI Chat Component
 *
 * Replaces the legacy iframe-based approach with a native React component
 * that connects directly to Gateway's WebSocket at port 9555.
 *
 * Features:
 *   - Real-time streaming via Gateway WebSocket
 *   - Markdown rendering with code highlighting
 *   - Thought blocks, tool calls, plan display
 *   - Workflow containers (collapsible)
 *   - Token progress bar
 *   - Session management sidebar
 *   - Image upload
 *   - Status indicators
 *   - Unified timeline: messages and workflow events interleaved
 */
import React, {
  useState,
  useEffect,
  useLayoutEffect,
  useRef,
  useCallback,
  useMemo,
  useSyncExternalStore,
  Suspense,
} from 'react';
import {
  Send, Square,
  PanelLeftOpen, PanelLeftClose, PanelRightOpen, PanelRightClose, X, FileIcon, FileText, Upload,
  Moon, Zap, Bell,
  RefreshCw,
  Clock,
  Reply, Pencil, Trash2,
  Bot,
} from 'lucide-react';

import { sessionDisplayName } from '../utils/sessionDisplay';
import { useTranslation } from 'react-i18next';
import { nextPending, usePendingQueue, type PendingDelivery } from './ai-chat/usePendingQueue';
import { getAiWsService, AIWebSocketStatus } from '../services/aiWebSocket';
import { agentSessionAPI, authAPI, adminAPI, gitAPI, AdminAgent, modelCardAPI, ModelCardInfo, skillAPI, SkillInfo } from '../services/api';
import type { AgentSession } from '../services/api';
import { getLocalAvatarFallback, resolveChatAvatar, toAbsoluteMediaUrl } from '../utils/image';
import { OpenSquadLoader } from './OpenSquadLoader';
import {
  appendUserSteerToTimeline,
  appendWorkflowEvent,
  composeAssistantDisplayContent,
  buildTimelineFromSession,
  demoteIntermediateAssistantMessages,
  dropEntriesAlreadyPresent,
  formatUserSkillDisplayContent,
  genTimelineUID,
  isEmptySessionDraft,
  isLifecycleInfoText,
  mergeAdjacentWorkflowEntries,
  previousRenderedEntryKind,
  sessionMessageIdentity,
  timelineHasVisibleChatContent,
  sealIncompleteWorkflows,
  sealPendingCompression,
  sealWorkflowAndAppendAssistantMessage,
  serializeUserQuote,
  timelineRichness,
  toWebMediaUrl,
  type TimelineEntry,
  type WorkflowBlock,
  type WorkflowEvent,
  timelineHasOpenTurn,
} from '../utils/aiChatTimeline';
import { pushCwdRecent } from '../utils/cwdRecents';
import {
  armCommandReceipt,
  cancelCommandReceipt,
  clearCommandReceipts,
  frameSessionId,
  setCommandReceiptFailureHandler,
} from '../utils/commandReceipt';
import { isSessionRowBusy } from '../utils/sessionBusy';
import { exportSessionToMarkdown, type SessionExportResult } from '../utils/sessionExport';
import {
  clearComposerDraft,
  getComposerDraft,
  setComposerDraft,
} from '../utils/composerDraftStore';
import {
  putCachedSessionTimeline,
  getCachedSessionTimeline,
  getCachedSessionTimelineMeta,
  SESSION_HISTORY_PAGE_SIZE,
} from '../utils/sessionTimelineCache';
import {
  parseMachineUserMessage,
  machineNoticeLabelKey,
  machineNoticeSummary,
} from '../utils/machineUserMessage';
import { pickSessionLiveTimeline } from '../utils/sessionLiveTimeline';
import {
  mergeSessionTokenStats,
} from '../utils/sessionTokenStats';
import { useSessionPaging } from '../hooks/useSessionPaging';
import { useWorkflowGroups } from '../hooks/useWorkflowGroups';
import { useTextSelectionFreeze } from '../hooks/useTextSelectionFreeze';
import { useIsCompactAgentWeb, useIsMobileViewport } from '../hooks/useMatchMedia';
import { useAgentWebVoice } from '../hooks/useAgentWebVoice';
import { useAgentWebSocket } from '../hooks/useAgentWebSocket';
import type { SessionHydrationReplay } from '../utils/sessionHydrationReplay';
import {
  flattenArchivedSections,
  logMediaDebug,
  type UploadedFile,
} from '../utils/agentWebChatHelpers';
import { loadLastModelPick, saveLastModelPick } from '../utils/agentWebModelPick';
import { setBusySessionCount } from '../utils/agentActivity';
import {
  setSessionProjectPath,
  setSessionWorkspaceId,
  getSessionMeta,
  requestSessionListRefresh,
} from '../utils/sessionProjectMeta';
import {
  bindAgentWebUiSyncPush,
  probeProjectRoot,
  pullAgentWebUiState,
  schedulePushAgentWebUiState,
  setAgentWebUiSyncTarget,
} from '../utils/agentWebUiSync';
import {
  loadWorkspaceStore,
  loadWorkspaceStoreResolved,
  setWorkspaceStoreAliases,
  pruneGoneSessionTabs,
  migrateProjectPathsToWorkspaces,
  ensureWorkspace,
  ensureActiveWorkspaceFromRoot,
  resolveSessionWorkspaceId,
  openWorkspaceTab,
  closeWorkspaceTab,
  openContentTab,
  closeContentTab,
  setActiveContentTab,
  reorderContentTabs,
  contentTabKey,
  workspaceDisplayName,
  pathsEqual,
  WORKSPACES_CHANGED_EVENT,
  splitPane,
  applySplitToLayout,
  commitWorkspaceLayout,
  closePane,
  closeAllTabsInPane,
  setFocusedPane,
  resizeSplit,
  collectLeaves,
  findLeaf,
  getFocusedPaneTabs,
  getRestorableSessionId,
  parseContentTabKey,
  type WorkspaceStoreSnapshot,
  type ContentTab,
  type Workspace,
  type SplitNode,
  type SplitDirection,
} from '../utils/workspaceStore';
// Cross-surface event names — shared with the panels that ask for a tab.
import { OPEN_SESSION_TAB_EVENT, openFilesRail } from '../utils/uiEvents';
import {
  OPEN_TOOL_TARGET_EVENT,
  type OpenToolTargetDetail,
} from '../utils/toolActionCard';
import { OPEN_NOTES_TAB_EVENT, type OpenNotesTabDetail } from '../utils/notesTab';
import { paneViewForKey, type PaneViewId } from '../utils/paneViews';

// AI Chat sub-components
import { MessageBubble, ChatMessage, FileAttachment } from './ai-chat/MessageBubble';
import { StreamingMessage } from './ai-chat/StreamingMessage';
import { SoloActivityRow } from './ai-chat/SoloActivityRow';
import {
  indexHtmlEmbedsByAssistantMessage,
  HtmlEmbedBlock,
  type HtmlEmbedPayload,
} from './ai-chat/HtmlEmbedBlock';
import { ProjectFilesPanel, type ProjectFileOpenRequest } from './ai-chat/ProjectFilesPanel';
import { TurnChangedFilesCard, collectTurnChangedFilesBefore } from './ai-chat/TurnChangedFilesCard';
import { SessionChangesBar, COMMIT_PUSH_MESSAGE, type SessionChangesSummary } from './ai-chat/SessionChangesBar';
import { GitRepoBar } from './ai-chat/GitRepoBar';
import { RestoreCheckpointModal } from './ai-chat/RestoreCheckpointModal';
import { WorkspaceTabBar } from './ai-chat/WorkspaceTabBar';
import { MobileTopBar } from './ai-chat/MobileTopBar';
import { MobileTabBar, type MobileTabId } from './ai-chat/MobileTabBar';
import { CloseWorkspaceModal } from './ai-chat/CloseWorkspaceModal';
import { CreateWorkspaceModal } from './ai-chat/CreateWorkspaceModal';
import { confirmDiscardFileDirty, prefetchWorkspaceFile, getWorkspaceFileCache } from './ai-chat/WorkspaceFileEditor';
import { PaneSplitLayout } from './ai-chat/PaneSplitLayout';
import type { PaneShellHandlers } from './ai-chat/WorkspacePaneShell';
import { SessionChatPane } from './ai-chat/SessionChatPane';
import { SelectionQuoteMenu } from './ai-chat/SelectionQuoteMenu';
import {
  AgentWebComposer,
  type AgentWebComposerHandle,
  type ComposerQuote,
  type ComposerSendPayload,
} from './ai-chat/AgentWebComposer';
import { ShellTerminalsBar } from './ai-chat/ShellTerminalsBar';
import { useWorkflowExpandLevel } from '../utils/workflowExpandPref';
import { CHAT_DOCUMENT_COLUMN_CLASS } from '../utils/chatLayout';
import {
  SoloUserNavRail,
  buildUserNavNodesFromTimeline,
  jumpToNavNode,
} from './ai-chat/SoloUserNavRail';
import { TaskFoldBlock } from './ai-chat/TaskFoldBlock';
import { TimelineRow } from './ai-chat/TimelineRow';
import { ChatTimeline } from './ai-chat/ChatTimeline';
import { ModSlotHost } from './ai-chat/ModSlotHost';
import {
  PANE_SCOPE,
  getModSlotVersion,
  listModPanes,
  subscribe as subscribeModSlots,
} from './ai-chat/modSlotStore';
import { ChatScrollComposerHint, ChatScrollHud } from './ai-chat/ChatScrollHud';
import { SoloModelPicker } from './ai-chat/SoloModelPicker';
import { EffortPicker, type ReasoningEffort } from './ai-chat/EffortPicker';
import { ModePicker, type AgentMode } from './ai-chat/ModePicker';
import { ModeSwitchApprovalCard, type ModeSwitchApproval } from './ai-chat/ModeSwitchApprovalCard';
import { FollowupSuggestions, type FollowupSuggestion } from './ai-chat/FollowupSuggestions';
import { OptionsApprovalCard, type OptionsProposal } from './ai-chat/OptionsApprovalCard';
import { SoloAttachMenu } from './ai-chat/SoloAttachMenu';
import { SlashMenu } from './ai-chat/SlashMenu';
import {
  filterGoalSubcommands,
  filterSkillsForSlash,
  filterSlashCommands,
  parseGoalSendQuery,
  parseSlashInput,
  slashCommandTriggerText,
  type GoalSubcommandDef,
  type SlashCommandDef,
} from './ai-chat/slashCommands';
import { SoloContextFooter } from './ai-chat/SoloContextFooter';
import { PlanBlock, PlanStep, parsePlanContent } from './ai-chat/PlanBlock';
import { StatusBadge, AgentStatus } from './ai-chat/StatusBadge';
import { SessionSidebar } from './ai-chat/SessionSidebar';
import { type UiMode } from './ai-chat/UiModeSwitch';
import { agentStatusOf } from '../utils/agentStatus';
import { AgentSwitcherDialog } from './ai-chat/AgentSwitcherDialog';
import { SessionSearchModal } from './ai-chat/SessionSearchModal';
import { ContextViewer, ContextEntry } from './ai-chat/ContextViewer';

const SkillManagerPage = React.lazy(() =>
  import('./SkillManagerPage').then((m) => ({ default: m.SkillManagerPage })),
);
const PluginManagerPage = React.lazy(() =>
  import('./PluginManagerPage').then((m) => ({ default: m.PluginManagerPage })),
);
const RolesPage = React.lazy(() => import('./RolesPage'));
const AgentTokenStatsPage = React.lazy(() => import('./ai-chat/AgentTokenStatsPage'));
import {
  rebuildShellStreamsFromTimeline,
  collectRunningShellJobs,
  type ShellStreamState,
} from '../utils/shellJobGrouping';

const genUID = (): string => genTimelineUID();

interface AIChatPageProps {
  agentId: string;
  onBack: () => void;
  /** The currently logged-in user (for avatar/name in user bubbles). */
  currentUser?: { id: string; name: string; avatar?: string | null } | null;
  onOpenProfile?: () => void;
  onOpenSettings?: () => void;
}

export const AIChatPage: React.FC<AIChatPageProps> = ({ agentId, onBack, currentUser, onOpenProfile, onOpenSettings }) => {
  const { t } = useTranslation();
  // ---- State ----
  const [timeline, setTimelineState] = useState<TimelineEntry[]>([]);
  /** Per-session live timelines for split-pane parallel turns (sid → entries). */
  const [liveTimelinesBySession, setLiveTimelinesBySession] = useState<Record<string, TimelineEntry[]>>({});
  const liveTimelinesBySessionRef = useRef<Record<string, TimelineEntry[]>>({});
  const timelineRef = useRef<TimelineEntry[]>([]);
  /** Sid of the WS event currently being handled (routes setTimeline into the right bucket). */
  const eventSidRef = useRef<string>('');
  /** Whether the Agent Web page is currently in the foreground (visible + window focused). */
  const pageActiveRef = useRef<boolean>(
    typeof document !== 'undefined' && document.visibilityState === 'visible' && document.hasFocus(),
  );
  // 实时跟踪页面是否处于前台：切走/最小化/失焦 → false，回来 → true。
  // 供结束提示音判断"后台才响铃"使用。
  useEffect(() => {
    const update = () => {
      pageActiveRef.current =
        document.visibilityState === 'visible' && document.hasFocus();
    };
    document.addEventListener('visibilitychange', update);
    window.addEventListener('focus', update);
    window.addEventListener('blur', update);
    return () => {
      document.removeEventListener('visibilitychange', update);
      window.removeEventListener('focus', update);
      window.removeEventListener('blur', update);
    };
  }, []);
  const [streamingText, setStreamingText] = useState('');
  const [isStreaming, setIsStreaming] = useState(false);
  /** Per-session streaming preview (split panes must not share one global buffer). */
  const streamingTextBySessionRef = useRef<Record<string, string>>({});
  const [streamingTextBySession, setStreamingTextBySession] = useState<Record<string, string>>({});
  const isStreamingBySessionRef = useRef<Record<string, boolean>>({});
  const [isStreamingBySession, setIsStreamingBySession] = useState<Record<string, boolean>>({});
  /**
   * 流式 chunk 节流：WS 的 stream 事件每秒可达几十~上百个（多会话并行时更甚）。
   * 每次 chunk 直接 setState 会让整个 AIChatPage（含所有 pane/tab/workflow 行）
   * 每 chunk 全量重渲染。这里把 chunk 先累积进 ref，再以 ~66ms 窗口批量刷新
   * 一次 UI，把渲染频率从"事件频率"降为"~15fps 上限"。
   */
  const streamUiFlushTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const flushStreamingUi = useCallback(() => {
    setStreamingTextBySession({ ...streamingTextBySessionRef.current });
    setIsStreamingBySession({ ...isStreamingBySessionRef.current });
    setStreamingText(streamingTextRef.current);
    setIsStreaming(true);
    setAgentStatus('thinking');
    feedAutoTtsFromStreamRef.current?.(streamingTextRef.current);
  }, []);
  const scheduleStreamFlush = useCallback(() => {
    if (streamUiFlushTimerRef.current) return;
    streamUiFlushTimerRef.current = setTimeout(() => {
      streamUiFlushTimerRef.current = null;
      flushStreamingUi();
    }, 66);
  }, [flushStreamingUi]);
  const cancelStreamFlush = useCallback(() => {
    if (streamUiFlushTimerRef.current) {
      clearTimeout(streamUiFlushTimerRef.current);
      streamUiFlushTimerRef.current = null;
    }
  }, []);
  const summaryStreamCacheRef = useRef<Record<string, string>>({});
  const SUMMARY_STREAM_DEBUG = true;
  const [wsStatus, setWsStatus] = useState<AIWebSocketStatus>('disconnected');
  const [agentStatus, setAgentStatus] = useState<AgentStatus>('disconnected');
  /** Ready-stage from agent: '' (unknown) -> 'loading' (extensions done, MCP loading) -> 'ready'. */
  const [toolsStage, setToolsStage] = useState<'loading' | 'ready' | ''>('');
  const [inputText, setInputText] = useState('');
  /** Skill selected from the + menu or /skill; shown as /name chip until send/clear. */
  const [pendingSkill, setPendingSkill] = useState<{ dir: string; name: string } | null>(null);
  /** Active /goal from server (sticky across turns). */
  const [activeGoal, setActiveGoal] = useState<{
    objective: string;
    status: string;
    last_progress?: string;
    blocked_reason?: string;
  } | null>(null);
  const [availableSkills, setAvailableSkills] = useState<SkillInfo[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(false);
  const skillsLoadedRef = useRef(false);
  /** Keyboard highlight index for the `/` command or arg picker. */
  const [slashHighlight, setSlashHighlight] = useState(0);
  const [images, setImages] = useState<string[]>([]);
  const [attachments, setAttachments] = useState<UploadedFile[]>([]);
  const [isDragOver, setIsDragOver] = useState(false);
  const [isUploading, setIsUploading] = useState(false);

  const wsServiceRef = useRef<ReturnType<typeof getAiWsService> | null>(null);
  const [agentProfile, setAgentProfile] = useState<AdminAgent | null>(null);
  const {
    autoSpeechEnabled,
    autoSpeechEnabledRef,
    toggleAutoSpeech,
    stopAutoTts,
    feedAutoTtsFromStreamRef,
    speakFinalReplyRef,
    lastAutoSpokenRef,
    voicePanelOpen,
    setVoicePanelOpen,
    voiceRealtimeStatus,
    setVoiceRealtimeStatus,
    voiceTranscript,
    setVoiceTranscript,
    voiceRealtimeError,
    setVoiceRealtimeError,
    voiceBindings,
    setVoiceBindings,
    voiceCaptionRef,
    voiceResumeProbeRef,
    voicePageHideRef,
    voiceRealtimeStatusRef,
    clearVoiceConnectTimer,
    armVoiceConnectTimeout,
    handleVoiceBindingsChange,
    handleVoiceRealtimeStart,
    handleVoiceRealtimeStop,
    handleVoiceAudioChunk,
    handleMouthpieceUtterance,
    handleForceAskAgentChange,
    unlockAutoTtsAudio,
  } = useAgentWebVoice({
    agentId,
    agentDirName: agentProfile?.dir_name,
    wsServiceRef,
  });
  // Session id first — token % is keyed per session for parallel panes.
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(null);

  // Token stats — per session (parallel panes must not share one global %).
  type TokenStatsState = {
    used: number; max: number;
    breakdown?: { user: number; thought: number; tool: number; tool_defs?: number; response: number };
    session?: any;
    cumulative?: any;
  };
  const [tokenStatsBySession, setTokenStatsBySession] = useState<Record<string, TokenStatsState>>({});
  const tokenStatsBySessionRef = useRef(tokenStatsBySession);
  useEffect(() => { tokenStatsBySessionRef.current = tokenStatsBySession; }, [tokenStatsBySession]);
  /** Last agent-level window stats (fallback when per-session key is missing). */
  const [agentTokenStats, setAgentTokenStats] = useState<TokenStatsState | null>(null);
  const agentTokenStatsRef = useRef<TokenStatsState | null>(null);
  useEffect(() => { agentTokenStatsRef.current = agentTokenStats; }, [agentTokenStats]);
  /** Focused session stats only — never fall back to another session's %. */
  const tokenStats = currentSessionId
    ? (tokenStatsBySession[currentSessionId] ?? null)
    : agentTokenStats;
  const tokenStatsRef = useRef(tokenStats);
  useEffect(() => { tokenStatsRef.current = tokenStats; }, [tokenStats]);

  const applyTokenStats = useCallback((sid: string | null | undefined, next: TokenStatsState | null) => {
    const key = (sid || '').trim();
    const agentSid = (agentCurrentSessionIdRef.current || '').trim();
    if (next) {
      // Agent-level fallback tracks the agent-current session only — never
      // overwrite it with another pane / history session's stats.
      if (!key || !agentSid || key === agentSid) {
        setAgentTokenStats(next);
        agentTokenStatsRef.current = next;
      }
    }
    if (!key) return;
    setTokenStatsBySession((prev) => {
      if (next === null) {
        if (!(key in prev)) return prev;
        const copy = { ...prev };
        delete copy[key];
        return copy;
      }
      return { ...prev, [key]: next };
    });
  }, []);

  /** Ask the agent to rebroadcast context % for a session (safe no-op if WS down). */
  const requestSessionTokenStats = useCallback((sessionId?: string | null) => {
    const sid = (sessionId || '').trim();
    if (!sid) return;
    try {
      (wsServiceRef.current || getAiWsService(agentId)).requestTokenStats(sid);
    } catch {
      /* ignore */
    }
  }, [agentId]);

  // Focused session changed → always rebroadcast *that* session's context %.
  // Do not copy agentTokenStats onto arbitrary sids (that reused the previous
  // session's numbers). Only reuse agent fallback when focus is agent-current.
  useEffect(() => {
    if (!currentSessionId) return;
    const agentSid = (agentCurrentSessionIdRef.current || '').trim();
    if (
      agentSid
      && currentSessionId === agentSid
      && !tokenStatsBySessionRef.current[currentSessionId]
      && agentTokenStatsRef.current
      && agentTokenStatsRef.current.max > 0
    ) {
      applyTokenStats(currentSessionId, agentTokenStatsRef.current);
    }
    requestSessionTokenStats(currentSessionId);
  }, [currentSessionId, applyTokenStats, requestSessionTokenStats]);

  // Session management
  useEffect(() => {
    currentSessionIdRef.current = currentSessionId;
    // Sync the active session filter on the WebSocket service so that
    // session-scoped streaming events from a different session are dropped
    // before reaching any handler (fixes cross-session bleed bug).
    wsServiceRef.current?.setActiveSession(currentSessionId);
  }, [currentSessionId]);
  const [viewingHistorySession, setViewingHistorySession] = useState(false); // true when viewing a non-current session
  const viewingHistorySessionRef = useRef(false);
  useEffect(() => {
    viewingHistorySessionRef.current = viewingHistorySession;
  }, [viewingHistorySession]);
  const [sessionTitleUpdate, setSessionTitleUpdate] = useState<{ id: string; title: string } | null>(null);
  /** Narrow viewports: side rails overlay so the chat column never collapses. */
  const isCompactLayout = useIsCompactAgentWeb();
  const isMobileViewport = useIsMobileViewport();
  const [sessionSidebarOpen, setSessionSidebarOpen] = useState(!isCompactLayout);
  /** Session search modal. */
  const [sessionSearchOpen, setSessionSearchOpen] = useState(false);
  /** Mirrored from SessionSidebar — used by the search modal for title lookup. */
  const [sidebarSessions, setSidebarSessions] = useState<AgentSession[]>([]);
  const openSessionSearch = useCallback(() => {
    if (!agentId) return;
    setSessionSearchOpen(true);
    // Refresh the title mirror in the background so the modal can show
    // human-friendly titles without an extra round-trip on the search call.
    void (async () => {
      try {
        const resp = await agentSessionAPI.getSessionList(agentId, 0, 100);
        const list = (resp.sessions || []).filter((s) => s.origin !== 'scheduled_task');
        setSidebarSessions((prev) => {
          if (prev.length === list.length) {
            let same = true;
            for (let i = 0; i < prev.length; i++) {
              if (prev[i].id !== list[i].id || prev[i].title !== list[i].title) {
                same = false;
                break;
              }
            }
            if (same) return prev;
          }
          return list;
        });
      } catch {
        /* non-fatal — search will still work, only display titles may be stale */
      }
    })();
  }, [agentId]);
  const closeSessionSearch = useCallback(() => setSessionSearchOpen(false), []);
  /** 左侧菜单「智能体」：切换对话对象 / 管理其运行状态。 */
  const [agentSwitcherOpen, setAgentSwitcherOpen] = useState(false);
  const closeAgentSwitcher = useCallback(() => setAgentSwitcherOpen(false), []);
  /** In-chat Skill 库 / 插件 / 角色 / 统计：keep SessionSidebar, replace center + files. */
  const [libraryView, setLibraryView] = useState<null | 'skills' | 'plugins' | 'roles' | 'stats'>(null);
  const [initialDesktopFilesOpen] = useState(() => {
    try {
      const raw = localStorage.getItem('opensquad.filesPanel.open');
      return raw === null || raw === 'true';
    } catch {
      return true;
    }
  });
  const [filesPanelOpen, setFilesPanelOpen] = useState(!isCompactLayout && initialDesktopFilesOpen);
  const [filesPanelWidth, setFilesPanelWidth] = useState(() => {
    try {
      const raw = localStorage.getItem('opensquad.filesPanel.width');
      const n = raw ? parseInt(raw, 10) : 280;
      return Number.isFinite(n) ? Math.min(720, Math.max(220, n)) : 280;
    } catch {
      return 280;
    }
  });
  const [fileOpenRequest, setFileOpenRequest] = useState<ProjectFileOpenRequest | null>(null);
  const [wsSnap, setWsSnap] = useState<WorkspaceStoreSnapshot>(() =>
    loadWorkspaceStoreResolved(typeof agentId === 'string' ? agentId : ''),
  );
  const [closeWorkspaceTarget, setCloseWorkspaceTarget] = useState<Workspace | null>(null);
  const [createWorkspaceOpen, setCreateWorkspaceOpen] = useState(false);
  /**
   * Why a project folder was refused or did not take effect. Both used to fail
   * silently: a workspace could be registered for a path the launcher cannot
   * see, and the rejected cwd write left the agent running in its previous
   * directory with nothing on screen to say so.
   */
  const [workspaceWarning, setWorkspaceWarning] = useState('');
  /**
   * A user command that never produced its confirming frame. The agent is
   * allowed to answer with "nothing to do" (empty-draft reuse, a switch to the
   * session you are on), and from here that is indistinguishable from a lost
   * command — so the receipt turns silence into this notice instead of leaving
   * the button looking dead. See utils/commandReceipt.
   */
  const [commandFailure, setCommandFailure] = useState<{
    kind?: 'agent-error';
    label: string;
    hint: string;
    waitedMs: number;
  } | null>(null);
  const commandFailureTimerRef = useRef<number | null>(null);

  // The WS layer calls this when a receipt times out; register once.
  useEffect(() => {
    setCommandReceiptFailureHandler((f) => {
      setCommandFailure({ kind: f.kind, label: f.label, hint: f.hint, waitedMs: f.waitedMs });
    });
    return () => {
      setCommandReceiptFailureHandler(null);
      clearCommandReceipts();
    };
  }, []);

  useEffect(() => {
    if (!commandFailure) return;
    if (commandFailureTimerRef.current) window.clearTimeout(commandFailureTimerRef.current);
    commandFailureTimerRef.current = window.setTimeout(() => setCommandFailure(null), 15000);
    return () => {
      if (commandFailureTimerRef.current) window.clearTimeout(commandFailureTimerRef.current);
      commandFailureTimerRef.current = null;
    };
  }, [commandFailure]);

  // A receipt armed against the old agent means nothing after a switch.
  useEffect(() => () => clearCommandReceipts(), [agentId]);
  const [fileDirtyMap, setFileDirtyMap] = useState<Record<string, boolean>>({});
  const [tabSessionTitles, setTabSessionTitles] = useState<Record<string, string>>({});
  const pendingOpenSessionTabRef = useRef(false);
  /** Explicit pane that should receive the next new-session tab (avoids focus race after split). */
  const pendingTargetPaneIdRef = useRef<string | null>(null);
  const wsMigratedRef = useRef(false);
  const [sessionChanges, setSessionChanges] = useState<SessionChangesSummary | null>(null);
  const [focusChangedNonce, setFocusChangedNonce] = useState(0);
  const [changesBusy, setChangesBusy] = useState(false);
  const [restoreConfirm, setRestoreConfirm] = useState<{
    entryUid: string;
    message: ChatMessage;
    sessionId?: string;
  } | null>(null);
  const [filesLiveChanges, setFilesLiveChanges] = useState<{
    nonce: number;
    additions: number;
    deletions: number;
    count: number;
    files: Array<{
      name: string;
      path: string;
      type: 'file' | 'dir';
      status?: string;
      additions?: number;
      deletions?: number;
      oversized?: boolean;
      mtime?: number;
      size?: number;
      created?: boolean;
    }>;
  } | null>(null);
  const onSessionChangesStable = useCallback((summary: SessionChangesSummary) => {
    setSessionChanges(summary);
  }, []);
  /** Reveal the files panel on the Changes view. Shared by the session-changes
   *  bar and the repo status bar so both land on the same tab. */
  const revealChangesPanel = useCallback(() => {
    setFilesPanelOpen(true);
    if (isCompactLayout) setSessionSidebarOpen(false);
    try {
      if (!isCompactLayout) localStorage.setItem('opensquad.filesPanel.open', 'true');
    } catch {
      /* ignore */
    }
    setFocusChangedNonce(Date.now());
  }, [isCompactLayout]);
  const openProjectFile = useCallback((path: string) => {
    const p = (path || '').trim().replace(/\\/g, '/');
    if (!p) return;
    const mobile =
      typeof window !== 'undefined' && window.matchMedia('(max-width: 767px)').matches;
    if (mobile) {
      // Open in center tab; keep chat column visible (drawer closed).
      setFilesPanelOpen(false);
      setSessionSidebarOpen(false);
    } else {
      setFilesPanelOpen(true);
    }
    try {
      if (!mobile) localStorage.setItem('opensquad.filesPanel.open', 'true');
    } catch {
      /* ignore */
    }
    const snap = loadWorkspaceStore(agentId);
    const wsId = snap.chrome.activeWorkspaceId;
    const ws = wsId ? snap.workspaces.find((w) => w.id === wsId) : null;
    if (wsId && ws) {
      // Workspace exists → show the file ONCE, as a workspace content tab.
      // (Opening the files-panel preview here too would render the same file twice.)
      void (async () => {
        // Prefer agentId here — agentProfile is declared later in this component
        // (TDZ). Cache keys also accept agentId; dir_name is used when opening
        // from the files panel (handleOpenFileInTab) after profile is loaded.
        if (!getWorkspaceFileCache(agentId, ws.rootPath, p)) {
          await prefetchWorkspaceFile(agentId, ws.rootPath, p);
        }
        openContentTab(agentId, wsId, { kind: 'file', id: p });
        setWsSnap(loadWorkspaceStore(agentId));
      })();
    } else {
      // No active workspace → fall back to the files panel preview.
      setFileOpenRequest({ path: p, nonce: Date.now() });
    }
  }, [agentId]);

  // Plan
  const [planSteps, setPlanSteps] = useState<PlanStep[]>([]);

  // Backend start timestamp for the current workflow turn (epoch ms from turn_start)
  const [turnStartedMs, setTurnStartedMs] = useState<number | undefined>(undefined);
  const turnStartedMsRef = useRef<number | undefined>(undefined);
  useEffect(() => {
    turnStartedMsRef.current = turnStartedMs;
  }, [turnStartedMs]);

  // Refs
  const chatEndRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const streamingTextRef = useRef('');   // mirror of streamingText for WS callbacks
  const finalizingBySidRef = useRef<Record<string, boolean>>({});
  /**
   * Did this turn put a reply on screen? A long turn emits one `message` per LLM
   * round that speaks (each is a `to_user_final`), so the frame itself cannot say
   * whether the turn is over — `turn_elapsed` can, and that is where the chime
   * rings. This flag keeps it to turns that actually had something to say.
   */
  const repliedBySidRef = useRef<Record<string, boolean>>({});
  /** After user hits Stop on a pane, ignore late stream/tool/thought for THAT sid. */
  const userStoppedBySidRef = useRef<Record<string, boolean>>({});
  const eventSidKey = (explicit?: string | null) =>
    String(explicit || eventSidRef.current || '').trim();
  const isSidStopped = (sid?: string | null) => {
    const key = eventSidKey(sid);
    return !!(key && userStoppedBySidRef.current[key]);
  };
  const isSidFinalizing = (sid?: string | null) => {
    const key = eventSidKey(sid);
    return !!(key && finalizingBySidRef.current[key]);
  };
  const diskSessionLoadedRef = useRef(false); // true after we loaded disk session (skip bare WS history)
  const dragCounterRef = useRef(0);      // counter for nested drag enter/leave events
  /** Live AgentWebComposer handles — keyed by pane id and by session id. */
  const composerApiByPaneRef = useRef(new Map<string, AgentWebComposerHandle>());
  const composerApiBySessionRef = useRef(new Map<string, AgentWebComposerHandle>());
  const focusedPaneIdRef = useRef<string | null>(null);
  const resolveComposerApi = useCallback((sessionId?: string | null) => {
    const sid = (sessionId || '').trim();
    if (sid) {
      const bySession = composerApiBySessionRef.current.get(sid);
      if (bySession) return bySession;
    }
    const pid = focusedPaneIdRef.current;
    if (pid) {
      const byPane = composerApiByPaneRef.current.get(pid);
      if (byPane) return byPane;
    }
    const first = composerApiByPaneRef.current.values().next();
    return first.done ? null : first.value;
  }, []);
  const messagesContainerRef = useRef<HTMLDivElement>(null); // messages scroll container
  const pendingFilePushesRef = useRef<ChatMessage[]>([]);
  const pendingHydrationMediaRef = useRef<ChatMessage[]>([]); // media history received while hydrating
  /** Per-session ordered replay log: a snapshot must not overwrite concurrent live frames. */
  const pendingHydrationReplayRef = useRef<SessionHydrationReplay>(new Map());
  /** When true, next hydrate merges archive into the live timeline instead of full replace. */
  const compressionHydrationPendingRef = useRef(false);
  const filePushDedupRef = useRef<Map<string, number>>(new Map());
  const isHydratingSessionRef = useRef(false); // true while restoring current session after refresh
  const currentSessionIdRef = useRef<string | null>(null);
  /** Agent's focused/current session id (from WS/HTTP), independent of UI tab focus. */
  const agentCurrentSessionIdRef = useRef<string | null>(null);

  // Keep timelineRef in sync for per-sid routing reads.
  useEffect(() => {
    timelineRef.current = timeline;
  }, [timeline]);
  useEffect(() => {
    liveTimelinesBySessionRef.current = liveTimelinesBySession;
  }, [liveTimelinesBySession]);

  /**
   * Route timeline mutations into the correct per-session bucket.
   * WS handlers set eventSidRef before mutating; local UI ops leave it empty
   * (falls back to currentSessionId) so solo mode keeps working.
   */
  const setTimeline = useCallback((update: React.SetStateAction<TimelineEntry[]>) => {
    const updater =
      typeof update === 'function'
        ? (update as (prev: TimelineEntry[]) => TimelineEntry[])
        : ((_prev: TimelineEntry[]) => update as TimelineEntry[]);
    const sid = (eventSidRef.current || currentSessionIdRef.current || '').trim();
    if (sid) {
      setLiveTimelinesBySession((prev) => {
        // Never seed a missing bucket from timelineRef — after a parallel /
        // scheduled-task current_session flip, timelineRef still holds the
        // previous focused session and would contaminate the new sid.
        const cur = prev[sid] ?? [];
        const next = updater(Array.isArray(cur) ? cur : []);
        const out = { ...prev, [sid]: next };
        liveTimelinesBySessionRef.current = out;
        return out;
      });
    }
    // Mirror into the focused solo timeline when this mutation is for the
    // focused session (or has no explicit event sid — local UI ops).
    // 主聊天区（chatSlot）始终渲染 solo timeline state，即使分屏时 focused
    // 会话的 pane 也在用它——因此这里不能按 splitModeRef 跳过镜像。
    if (!eventSidRef.current || eventSidRef.current === (currentSessionIdRef.current || '')) {
      setTimelineState(updater);
    }
  }, []);

  // Freeze rendered chat while selecting text. Keep freeze after mouseup until
  // the user clears the selection (click elsewhere) — otherwise live WS / scroll
  // remounts DOM nodes and kills copy-paste.
  const flatTimelineLive = useMemo(() => flattenArchivedSections(timeline), [timeline]);
  const liveSelectView = useMemo(
    () => ({ entries: flatTimelineLive, streaming: streamingText }),
    [flatTimelineLive, streamingText],
  );
  const {
    displayValue: selectFrozenView,
    isFrozenRef: textSelectFrozenRef,
  } = useTextSelectionFreeze(messagesContainerRef, liveSelectView);
  const displayTimeline = selectFrozenView.entries;
  // `streaming` only changes when the stream advances, but this component
  // re-renders for hovers, tab switches and every timeline commit — and the
  // cleanup pipeline runs ~15 regex passes over the full text. Memoize on the
  // text itself; dependencies must stay primitive or this defeats the purpose.
  const displayStreamingText = useMemo(
    () => composeAssistantDisplayContent(selectFrozenView.streaming || '').trim(),
    [selectFrozenView.streaming],
  );

  const { lastIncompleteWorkflowIdx, getMergedWorkflow } = useWorkflowGroups(displayTimeline);

  const sessionBootstrapDoneRef = useRef(false); // true after first canonical timeline set on connect
  const sessionReloadSeqRef = useRef(0);
  /** Separate from sessionReloadSeqRef so connected/hydrate cannot invalidate New Session timers. */
  const newSessionFallbackSeqRef = useRef(0);
  const sessionReloadTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  /**
   * Latest hydrateCurrentSession closure (the function is recreated per effect
   * run; handleViewSession lives outside that scope and must go through the ref).
   */
  const hydrateCurrentSessionRef = useRef<((opts?: { showLoading?: boolean; wasNewSession?: boolean }) => void) | null>(null);

   // Auth expiry
  const [sessionExpired, setSessionExpired] = useState(false);

  // Agent chat profile (avatar + name) — agentProfile state is declared with voice hook
  const [modelName, setModelName] = useState<string | null>(null);
  const [agentApiProtocol, setAgentApiProtocol] = useState<string | null>(null);
  const [agentProvider, setAgentProvider] = useState<string | null>(null);
  // Runtime model-switch dropdown: available cards + in-flight switch flag.
  const [modelCards, setModelCards] = useState<ModelCardInfo[]>([]);
  const [switchingModel, setSwitchingModel] = useState(false);
  // The currently-active card name (last UI pick / config.json model._card).
  // Used to pinpoint the selected <option> even when two cards from different
  // vendors share the same model_name (model_name alone is not a unique identity).
  const [currentCardName, setCurrentCardName] = useState<string | null>(() =>
    loadLastModelPick(agentId).card,
  );
  const [reasoningEffort, setReasoningEffort] = useState<ReasoningEffort>(
    () => loadLastModelPick(agentId).effort || 'high',
  );
  const [agentMode, setAgentMode] = useState<AgentMode>('build');
  /** Per-session overrides so split panes do not share Plan/Build or model. */
  const [agentModeBySession, setAgentModeBySession] = useState<Record<string, AgentMode>>({});
  const [cardNameBySession, setCardNameBySession] = useState<Record<string, string>>({});
  const [modelNameBySession, setModelNameBySession] = useState<Record<string, string>>({});
  const [reasoningBySession, setReasoningBySession] = useState<Record<string, ReasoningEffort>>({});
  const [switchingModelBySession, setSwitchingModelBySession] = useState<Record<string, boolean>>({});
  /** Always-fresh card maps for deliverMessage (avoid stale useCallback closures). */
  const cardNameBySessionRef = useRef<Record<string, string>>({});
  const currentCardNameRef = useRef<string | null>(null);
  cardNameBySessionRef.current = cardNameBySession;
  currentCardNameRef.current = currentCardName;
  /** Optimistic model-switch revert targets when agent reports failure. */
  const modelSwitchRevertRef = useRef<Record<string, { card: string | null; model: string }>>({});
  const [modeApprovals, setModeApprovals] = useState<ModeSwitchApproval[]>([]);
  const [optionsProposals, setOptionsProposals] = useState<OptionsProposal[]>([]);
  /** Agent-offered follow-up chips (suggest_followups tool) — cleared on the next user turn. */
  const [followupSuggestions, setFollowupSuggestions] = useState<FollowupSuggestion[]>([]);
  const [agentCwd, setAgentCwd] = useState<string | null>(null);
  /** Default workspace root from agent (used when user never picks a folder). */
  const [defaultCwd, setDefaultCwd] = useState<string | null>(null);
  /** Path chosen for the in-progress new session before sid is known. */
  const pendingProjectPathRef = useRef<string | null>(null);
  /** cwd to restore when a draft leaves Worktree mode (mode is per-draft only). */
  const [preWorktreeCwd, setPreWorktreeCwd] = useState<string | null>(null);
  /** Provisional title from first user message, applied once sid is known. */
  const pendingSessionTitleRef = useRef<string | null>(null);
  /** Count of user messages in the current timeline (for first-message title). */
  const userMsgCountRef = useRef(0);
  useEffect(() => {
    userMsgCountRef.current = timeline.filter(
      (e) => e.kind === 'message' && (e.data as ChatMessage).role === 'user',
    ).length;
  }, [timeline]);
  const [showContextViewer, setShowContextViewer] = useState(false);
  // 上下文详情面板跟随「发起查看的那条会话」。tab 模式下切换会话标签只更新
  // pane/tab 状态、刻意不回写 currentSessionId（见 handleContentTabSelect——
  // 回写会重挂载 chatSlot / 触发全局加载），重启后 currentSessionId 停在启动
  // 会话上，于是无论看哪个标签，详情都显示同一次会话。null = 跟随焦点会话。
  const [contextViewerSessionId, setContextViewerSessionId] = useState<string | null>(null);
  const [isCompressingContext, setIsCompressingContext] = useState(false);

  const { pagingBySid, pagingBySidRef, setPaging, pagingCursorRef, setPagingCursor } = useSessionPaging();
  /** Paging state of the session the live chat slot is showing. */
  const livePaging = currentSessionId ? pagingBySid[currentSessionId] : undefined;
  const loadingSessionIdRef = useRef<string | null>(null); // session being lazily loaded

  // Session loading state (加载/创建会话中)
  const [isLoadingSession, setIsLoadingSession] = useState(false);
  const [sessionLoadingLabel, setSessionLoadingLabel] = useState('');
  /** False until first hydrate (or intentional New Chat) — blocks fake New Chat landing on refresh. */
  const [sessionBootstrapped, setSessionBootstrapped] = useState(false);
  const newSessionPendingRef = useRef(false); // true after handleNewSession fires, cleared on next connected
  /** One "new session is not ready yet" bubble per rotation attempt (see deliverMessage). */
  const newSessionHoldWarnedRef = useRef(false);
  /** After New Chat succeeds, ignore hydrates that would snap back to an older sid. */
  const newSessionGuardRef = useRef<{ sid: string; until: number } | null>(null);
  /**
   * Sticky centered landing until the user actually sends on that sid.
   * Timeline noise (empty workflow shells, sleep hints) must not dock the composer.
   */
  const composerLandingSessionsRef = useRef<Set<string>>(new Set());
  const [, bumpComposerLandingEpoch] = useState(0);
  const pinComposerLanding = useCallback((sid: string | null | undefined) => {
    const id = String(sid || '').trim();
    if (!id || composerLandingSessionsRef.current.has(id)) return;
    composerLandingSessionsRef.current.add(id);
    setSessionBootstrapped(true);
    setIsLoadingSession(false);
    bumpComposerLandingEpoch((n) => n + 1);
  }, []);
  const unpinComposerLanding = useCallback((sid: string | null | undefined) => {
    const id = String(sid || '').trim();
    if (!id || !composerLandingSessionsRef.current.has(id)) return;
    composerLandingSessionsRef.current.delete(id);
    bumpComposerLandingEpoch((n) => n + 1);
  }, []);

  const userScrolledRef = useRef(false); // true when user manually scrolled away from bottom

  // ---- Pending message queue (per-session only; other sessions run in parallel) ----
  // When a *specific* session is busy, further sends to that same session park here.
  // Different sessions send immediately (backend parallel turns).
  interface PendingMessage extends PendingDelivery {
    text: string;
    images: string[];
    attachments: UploadedFile[];
    fileAtts: FileAttachment[];
    skillDir?: string;
    skillName?: string;
    /** Selections (chat / workspace file) carried by this parked message. */
    quotes?: ComposerQuote[];
    paneId?: string;
  }
  const { pendingMessages, setPendingMessages, pendingMessagesRef, onChatReceipt } =
    usePendingQueue<PendingMessage>(currentUser?.id, agentId, setWorkspaceWarning);
  const [queueReady, setQueueReady] = useState(false);
  useEffect(() => { setQueueReady(false); }, [agentId, currentUser?.id]);
  const [pendingCollapsed, setPendingCollapsed] = useState(false);
  const isFlushingPendingRef = useRef(false);
  /** Blocks rapid double-send per session until the backend acknowledges the turn. */
  const outboundPendingBySessionRef = useRef<Record<string, boolean>>({});
  const outboundPendingTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  /** Session ids currently running a parallel turn (from busy_sessions events). */
  const [busySessions, setBusySessions] = useState<string[]>([]);
  const busySessionsRef = useRef<string[]>([]);
  /** Sessions that finished a turn while not selected — grey-dot until user opens them. */
  const [unseenCompleteSessionIds, setUnseenCompleteSessionIds] = useState<string[]>([]);
  const viewedSessionIdRef = useRef<string | null>(null);
  const [primarySessionId, setPrimarySessionId] = useState<string | null>(null);
  const [pendingPrimarySessionId, setPendingPrimarySessionId] = useState<string | null>(null);
  const pendingPrimarySessionIdRef = useRef<string | null>(null);
  useEffect(() => {
    pendingPrimarySessionIdRef.current = pendingPrimarySessionId;
  }, [pendingPrimarySessionId]);
  useEffect(() => { busySessionsRef.current = busySessions; }, [busySessions]);
  // Publish the in-flight turn count so the desktop-update flow can warn before
  // quitting to install (warn-only; see utils/agentActivity).
  useEffect(() => { setBusySessionCount(busySessions.length); }, [busySessions]);

  /** Optimistically release one session's busy/streaming state after stop/new-chat. */
  const clearSessionRunState = useCallback((sid?: string | null) => {
    const key = String(sid || '').trim();
    const remaining = key
      ? busySessionsRef.current.filter((id) => id !== key)
      : [];
    busySessionsRef.current = remaining;
    setBusySessions(remaining);
    if (key) {
      if (streamingTextBySessionRef.current[key]) {
        const st = { ...streamingTextBySessionRef.current };
        delete st[key];
        streamingTextBySessionRef.current = st;
        setStreamingTextBySession(st);
      }
      if (isStreamingBySessionRef.current[key]) {
        const ib = { ...isStreamingBySessionRef.current };
        delete ib[key];
        isStreamingBySessionRef.current = ib;
        setIsStreamingBySession(ib);
      }
    }
    if (
      !key
      || key === currentSessionIdRef.current
      || key === agentCurrentSessionIdRef.current
    ) {
      streamingTextRef.current = '';
      setStreamingText('');
      setIsStreaming(false);
      setAgentStatus(remaining.length > 0 ? 'working' : 'connected');
      if (key) delete finalizingBySidRef.current[key];
    }
  }, []);

  // When a session leaves busy_sessions and isn't currently selected → grey unread-complete dot.
  const prevBusySessionsRef = useRef<string[]>([]);
  useEffect(() => {
    const prev = prevBusySessionsRef.current;
    const next = busySessions;
    prevBusySessionsRef.current = next;
    if (prev.length === 0) return;
    const finished = prev.filter((id) => !next.includes(id));
    if (finished.length === 0) return;
    // 引导消息随回合结束兜底清理：后端要么已注入、要么把残留插话开成了新
    // 回合；消费回执（steer_consumed）丢失时避免条目滞留在引导队列里。
    setPendingMessages((prevQ) => {
      const nextQ = prevQ.filter(
        (m) => !(m.steered && m.sessionId && finished.includes(m.sessionId)),
      );
      return nextQ.length === prevQ.length ? prevQ : nextQ;
    });
    const viewed = viewedSessionIdRef.current;
    const newlyUnseen = finished.filter((id) => id && id !== viewed);
    if (newlyUnseen.length === 0) return;
    setUnseenCompleteSessionIds((cur) => {
      const merged = new Set(cur);
      for (const id of newlyUnseen) merged.add(id);
      const arr = Array.from(merged);
      if (arr.length === cur.length && arr.every((id) => cur.includes(id))) return cur;
      return arr;
    });
  }, [busySessions]);

  const clearOutboundTurnPending = useCallback((sid?: string) => {
    if (sid) {
      delete outboundPendingBySessionRef.current[sid];
      const t = outboundPendingTimersRef.current[sid];
      if (t) {
        clearTimeout(t);
        delete outboundPendingTimersRef.current[sid];
      }
      return;
    }
    for (const key of Object.keys(outboundPendingTimersRef.current)) {
      clearTimeout(outboundPendingTimersRef.current[key]);
    }
    outboundPendingTimersRef.current = {};
    outboundPendingBySessionRef.current = {};
  }, []);

  const armOutboundTurnPending = useCallback((sid: string) => {
    const key = sid || '__default__';
    outboundPendingBySessionRef.current[key] = true;
    if (outboundPendingTimersRef.current[key]) {
      clearTimeout(outboundPendingTimersRef.current[key]);
    }
    // Safety valve: never leave the send gate latched if status events were missed.
    outboundPendingTimersRef.current[key] = setTimeout(() => {
      delete outboundPendingBySessionRef.current[key];
      delete outboundPendingTimersRef.current[key];
    }, 8000);
  }, []);

  const isOutboundPending = useCallback((sid: string) => {
    return !!outboundPendingBySessionRef.current[sid || '__default__'];
  }, []);

  // Workflow fold auto-expand level (Settings → General); does not override manual toggles.
  const [workflowExpandLevel] = useWorkflowExpandLevel();
  /** Live stdout for system.start_job / run_session_job (keyed by tool call_id) */
  const [shellStreams, setShellStreams] = useState<Record<string, ShellStreamState>>({});
  /** Background terminals still running across the visible timeline (composer-top bar). */
  const runningShellJobs = useMemo(
    () => collectRunningShellJobs(displayTimeline, shellStreams),
    [displayTimeline, shellStreams],
  );

  // 版面：Work(classic) | Code(solo)。「聊天」不在这里 —— 它换掉整个 Web 版面
  // （通讯录外壳，见 App），所以它只切换视图，不改变本页的任何渲染分支。
  type AiChatUiMode = UiMode;
  const [uiMode, setUiMode] = useState<AiChatUiMode>(() => {
    try {
      const stored = localStorage.getItem('ai_chat_ui_mode');
      return stored === 'solo' ? 'solo' : 'classic';
    } catch {
      return 'classic';
    }
  });
  const isSolo = uiMode === 'solo';
  // Both render modes put visualization iframes below the reply — solo used to
  // skip the index entirely, which silently dropped every HTML embed there.
  const htmlEmbedsByAssistantIndex = useMemo(
    () => indexHtmlEmbedsByAssistantMessage(displayTimeline),
    [displayTimeline],
  );
  const setUiModePersisted = useCallback((mode: AiChatUiMode) => {
    setUiMode(mode);
    try { localStorage.setItem('ai_chat_ui_mode', mode); } catch {}
    // App 镜像版面（也用来决定 Agent 管理页的形态）。
    window.dispatchEvent(new CustomEvent('opensquad-ui-mode-changed', { detail: { uiMode: mode } }));
    void import('../utils/hostUiPrefs').then((m) => m.schedulePushHostUiPrefs()).catch(() => undefined);
  }, []);

  // 群聊外壳的 rail 与本页共用同一个「Work/Code」开关，但它不是状态所有者 ——
  // 只发请求事件，由这里落到 localStorage + host prefs。
  useEffect(() => {
    const onRequest = (e: any) => {
      const mode = e?.detail?.uiMode;
      if (mode === 'classic' || mode === 'solo') setUiModePersisted(mode);
    };
    window.addEventListener('opensquad-chat-ui-request', onRequest as EventListener);
    return () => window.removeEventListener('opensquad-chat-ui-request', onRequest as EventListener);
  }, [setUiModePersisted]);

  // 「聊天」开关：离开 agent-web，进 App 的通讯录外壳（左栏通讯录，右栏群窗口 /
  // agent 私信窗口）。这里不留任何版面分支 —— 只有一个入口。
  const goToMessenger = useCallback((on: boolean) => {
    if (!on) return;
    try { localStorage.removeItem('ai_chat_ui'); } catch { /* ignore */ }
    window.dispatchEvent(new CustomEvent('switchView', { detail: 'chat' }));
  }, []);

  // Document column for both classic + solo (classic: user bubble + agent doc stream)
  const soloColumnClass = CHAT_DOCUMENT_COLUMN_CLASS;

  // Right-edge user-turn nav — available in classic + solo (not solo-only).
  const soloUserNavNodes = useMemo(
    () => buildUserNavNodesFromTimeline(timeline),
    [timeline],
  );

  const jumpToSoloUserMessage = useCallback((id: string) => {
    jumpToNavNode(messagesContainerRef.current, id);
  }, []);

  const latestPlanStepsFromTimeline = useMemo<PlanStep[]>(() => {
    for (let i = timeline.length - 1; i >= 0; i--) {
      const entry = timeline[i];
      if (entry.kind !== 'workflow') continue;
      const events = entry.data?.events || [];
      for (let j = events.length - 1; j >= 0; j--) {
        const evt = events[j] as any;
        if (evt?.type !== 'plan') continue;
        const c = evt.content;
        if (Array.isArray(c) && c.length > 0) {
          if (typeof c[0] === 'object') return c as PlanStep[];
          if (typeof c[0] === 'string') return parsePlanContent((c as string[]).join('\n'));
        }
        if (typeof c === 'string') {
          const parsed = parsePlanContent(c);
          if (parsed.length > 0) return parsed;
        }
      }
    }
    return [];
  }, [timeline]);

  const effectivePlanSteps = planSteps.length > 0 ? planSteps : latestPlanStepsFromTimeline;

  // ---- contextEntries: flatten timeline → ContextEntry[] for ContextViewer ----
  // 抽成独立函数：详情面板可能查看「非焦点会话」（tab 模式），solo timeline
  // 与 per-session bucket 必须走同一条映射路径，避免两份实现漂移。
  const flattenTimelineToContextEntries = useCallback(
    (source: TimelineEntry[], sid: string | null): ContextEntry[] => {
      const result: ContextEntry[] = [];
      let msgIdx = 0, evtIdx = 0, promptIdx = 0;
      for (const entry of source) {
        if (entry.kind === 'message') {
          result.push({
            id: `${sid || 'local'}-msg-${msgIdx++}`,
            kind: entry.data.role as 'user' | 'assistant',
            content: entry.data.content,
            timestamp: entry.data.timestamp,
            elapsed_ms: (entry.data as any).elapsed_ms,
          });
        } else if (entry.kind === 'workflow') {
          for (const evt of entry.data.events) {
            result.push({
              id: `${sid || 'local'}-evt-${evtIdx++}`,
              kind: evt.type as ContextEntry['kind'],
              content: evt.content,
              timestamp: typeof evt.timestamp === 'number'
                ? new Date(evt.timestamp).toISOString()
                : (evt.timestamp ? String(evt.timestamp) : undefined),
              result: evt.result,
              resultStatus: evt.resultStatus,
            });
          }
        } else if (entry.kind === 'prompt') {
          result.push({
            id: `${sid || 'local'}-prompt-${promptIdx++}`,
            kind: 'prompt',
            content: entry.data.system_prompt,
            dynamicPrefix: entry.data.dynamic_prefix || undefined,
            promptChanged: entry.data.changed,
            timestamp: entry.data.timestamp,
            diff: entry.data.diff,
          });
        } else if (entry.kind === 'status_hint') {
          const hint = entry.data;
          const hintKind: ContextEntry['kind'] =
            hint.hintType === 'sleep' ? 'sleep' :
            hint.hintType === 'wake'  ? 'wake'  : 'state_change';
          const label =
            hint.hintType === 'sleep' ? t('aiChat.sleepMode', { seconds: hint.content }) :
            hint.hintType === 'wake'  ? t('aiChat.wakeMode', { content: hint.content }) :
            t('aiChat.stateChanged', { content: hint.content });
          result.push({
            id: `${sid || 'local'}-hint-${evtIdx++}`,
            kind: hintKind,
            content: label,
            timestamp: new Date(hint.timestamp).toISOString(),
          });
        }
      }
      return result;
    },
    [t],
  );

  const contextEntries = useMemo(
    () => showContextViewer && (!contextViewerSessionId || contextViewerSessionId === currentSessionId)
      ? flattenTimelineToContextEntries(timeline, currentSessionId)
      : [],
    [showContextViewer, contextViewerSessionId, flattenTimelineToContextEntries, timeline, currentSessionId],
  );

  // 详情面板的数据源跟随 contextViewerSessionId，而不是焦点会话：非焦点会话
  // 按 tokenStats 同一套优先级解析（live bucket → 磁盘缓存），保证面板里的
  // 「上下文构成」与「原始消息」永远来自同一条会话。
  const contextViewerEntries = useMemo((): ContextEntry[] => {
    if (!showContextViewer) return [];
    const sid = contextViewerSessionId;
    if (!sid || sid === currentSessionId) return contextEntries;
    const live = pickSessionLiveTimeline(liveTimelinesBySession, sid);
    const source = (live && live.length > 0 ? live : null)
      ?? getCachedSessionTimeline(agentId, sid)
      ?? [];
    return flattenTimelineToContextEntries(source, sid);
  }, [
    showContextViewer,
    contextViewerSessionId,
    currentSessionId,
    contextEntries,
    liveTimelinesBySession,
    agentId,
    flattenTimelineToContextEntries,
  ]);

  // ---- Fetch agent profile (avatar + name) + model name ----
  const autoStartTriedRef = useRef<Record<string, number>>({});
  useEffect(() => {
    if (!agentId) return;
    adminAPI.getAgents()
      .then(res => {
        const found = res.agents.find(a => a.agent_id === agentId || a.dir_name === agentId);
        if (!found) return;
        setAgentProfile(found);
        const dirName = (found.dir_name || '').trim();
        const offline = !found.ready
          && (found.process_status === 'stopped' || found.process_status === 'crashed');
        if (dirName && offline) {
          const now = Date.now();
          const last = autoStartTriedRef.current[dirName] || 0;
          if (now - last > 30000) {
            autoStartTriedRef.current[dirName] = now;
            adminAPI.startAgent(dirName)
              .then(() => console.log('[AIChatPage] auto-started offline agent:', dirName))
              .catch((e: any) => console.warn('[AIChatPage] auto-start failed:', dirName, e?.message || e));
          }
        }
        // Seed agent-level fallback only. Per-session % is filled by
        // requestTokenStats(sid) when focus / current_session is known —
        // do not attach agent-wide file stats to a history tab sid.
        if (found.token_stats && Number(found.token_stats.max) > 0) {
          const stats = {
            used: found.token_stats!.used,
            max: found.token_stats!.max,
            breakdown: found.token_stats!.breakdown,
            session: found.token_stats!.session,
            cumulative: found.token_stats!.cumulative,
          };
          setAgentTokenStats((prev) => prev ?? stats);
          agentTokenStatsRef.current = agentTokenStatsRef.current ?? stats;
          const agentSid = (agentCurrentSessionIdRef.current || '').trim();
          if (agentSid) {
            setTokenStatsBySession((prev) => (prev[agentSid] ? prev : { ...prev, [agentSid]: stats }));
          }
        }
        // 拉取 config 获取 model_name / api_protocol / provider / runtime cwd。
        // 与 getWorkingDirectory 并行（原来 getConfig → getWorkingDirectory 串行两个 RTT）
        const wdP: Promise<any> = dirName
          ? adminAPI.getWorkingDirectory(dirName)
          : Promise.resolve(null);
        return Promise.all([adminAPI.getConfig(found.dir_name), wdP]).then(([cfg, wdRes]) => {
          const mn: string | undefined = cfg?.config?.model?.model_name;
          const ap: string | undefined = cfg?.config?.model?.api_protocol;
          const pv: string | undefined = cfg?.config?.model?.provider;
          const card: string | undefined = cfg?.config?.model?._card;
          const effortRaw: string | undefined = cfg?.config?.model?.reasoning_effort;
          const runtimeWd: string | undefined = (cfg as any)?.runtime_working_directory;
          if (mn) setModelName(mn);
          if (ap) setAgentApiProtocol(ap);
          if (pv) setAgentProvider(pv);
          // config.json is the authoritative persisted model state (updated by
          // both Web and TUI switches via switch_to_card). Seed from it first;
          // localStorage is only a same-browser fallback for the pre-config
          // window, never allowed to shadow a cross-client (e.g. TUI) switch.
          const lastPick = loadLastModelPick(agentId);
          if (card) {
            setCurrentCardName(card);
          } else if (lastPick.card) {
            setCurrentCardName(lastPick.card);
          }
          if (lastPick.effort) {
            setReasoningEffort(lastPick.effort);
          } else if (effortRaw === 'low' || effortRaw === 'medium' || effortRaw === 'high') {
            setReasoningEffort(effortRaw);
          }
          const modeRaw: string | undefined = cfg?.config?.agent_mode;
          if (modeRaw === 'plan' || modeRaw === 'build') {
            setAgentMode(modeRaw);
          }
          if (runtimeWd) {
            setDefaultCwd(runtimeWd);
            setAgentCwd((prev) => prev || runtimeWd);
          }
          const voice = cfg?.config?.voice || {};
          setVoiceBindings({
            asr_card: String(voice.asr_card || ''),
            tts_card: String(voice.tts_card || ''),
            realtime_card: String(voice.realtime_card || ''),
            realtime_voice: String(voice.realtime_voice || ''),
          });

          // 会话工作目录（原独立 effect 合并至此，与 config 并行获取）。
          // 覆盖永久 workspace root，使 ContextViewer 显示用户选择的 cwd。
          if (wdRes) {
            const active = wdRes.active_cwd || wdRes.session_cwd || wdRes.workspace_root || null;
            if (wdRes.workspace_root) setDefaultCwd(wdRes.workspace_root);
            else if (active) setDefaultCwd(active);
            const sid = currentSessionIdRef.current;
            const meta = sid ? getSessionMeta(agentId, sid) : null;
            if (meta?.projectPath?.trim()) {
              setAgentCwd(meta.projectPath.trim());
            } else if (wdRes.session_cwd) {
              setAgentCwd(wdRes.session_cwd);
            } else if (active) {
              setAgentCwd((prev) => prev || active);
            }
          }
        });
      })
      .catch(err => console.warn("[AIChatPage] Failed to load agent profile:", err.message));
  }, [agentId]);

  // When the active/viewed session changes, point the files panel at that
  // session's locked project folder (localStorage meta). Do not fall back to
  // defaultCwd here — that would clobber a freshly picked folder on new session.
  useEffect(() => {
    if (!agentId || !currentSessionId) return;
    const meta = getSessionMeta(agentId, currentSessionId);
    if (meta?.projectPath?.trim()) {
      setAgentCwd(meta.projectPath.trim());
    } else if (pendingProjectPathRef.current?.trim()) {
      setAgentCwd(pendingProjectPathRef.current.trim());
    }
  }, [agentId, currentSessionId]);

  const fsAgentName = agentProfile?.dir_name || agentId;
  const projectRoot = (agentCwd || defaultCwd || '').trim();

  const refreshSessionChanges = useCallback(async () => {
    if (!fsAgentName || !projectRoot) {
      setSessionChanges(null);
      return;
    }
    try {
      const resp = await adminAPI.listSessionChanges(fsAgentName, projectRoot);
      const files = (resp.files || resp.entries || []).map((e) => ({
        name: e.name,
        path: (e.path || '').replace(/\\/g, '/'),
        type: e.type,
        status: e.status,
        additions: e.additions,
        deletions: e.deletions,
        oversized: e.oversized,
        mtime: e.mtime,
        size: e.size,
        created: e.created,
        missing: !!(e as { missing?: boolean }).missing || e.status === 'D',
      }));
      const summary = {
        additions: resp.additions || 0,
        deletions: resp.deletions || 0,
        count: resp.count ?? files.length,
      };
      setSessionChanges(summary);
      // Push snapshot into files panel — in-place update, no loading flash
      setFilesLiveChanges({
        nonce: Date.now(),
        ...summary,
        files,
      });
    } catch {
      /* ignore — Launcher may be restarting */
    }
  }, [fsAgentName, projectRoot]);

  const refreshSessionChangesRef = useRef(refreshSessionChanges);
  useEffect(() => {
    refreshSessionChangesRef.current = refreshSessionChanges;
  }, [refreshSessionChanges]);

  const refreshSessionChangesDebouncedRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const scheduleRefreshSessionChanges = useCallback(() => {
    if (refreshSessionChangesDebouncedRef.current) {
      clearTimeout(refreshSessionChangesDebouncedRef.current);
    }
    refreshSessionChangesDebouncedRef.current = setTimeout(() => {
      refreshSessionChangesDebouncedRef.current = null;
      void refreshSessionChangesRef.current?.();
    }, 280);
  }, []);

  useEffect(() => {
    void refreshSessionChanges();
  }, [refreshSessionChanges]);

  useEffect(() => {
    return () => {
      if (refreshSessionChangesDebouncedRef.current) {
        clearTimeout(refreshSessionChangesDebouncedRef.current);
      }
    };
  }, []);

  // Load available model cards; refresh when window regains focus (desktop
  // may have created/edited cards while Agent Web stayed mounted).
  const refreshModelCards = useCallback(() => {
    modelCardAPI.getCards()
      .then(res => {
        if (Array.isArray(res.cards)) setModelCards(res.cards);
      })
      .catch(err => console.warn("[AIChatPage] Failed to load model cards:", err.message));
  }, []);

  useEffect(() => {
    refreshModelCards();
    const onVis = () => {
      if (document.visibilityState === 'visible') refreshModelCards();
    };
    const onFocus = () => refreshModelCards();
    document.addEventListener('visibilitychange', onVis);
    window.addEventListener('focus', onFocus);
    return () => {
      document.removeEventListener('visibilitychange', onVis);
      window.removeEventListener('focus', onFocus);
    };
  }, [refreshModelCards]);

  // ---- Auto-scroll ----
  const markUnpinnedFromBottom = useCallback((away: boolean) => {
    userScrolledRef.current = away;
  }, []);

  // Load earlier messages (prepend to timeline).
  // `sidOverride` comes from a pane paging its own session (see SessionChatPane
  // `onLoadEarlier`); without it the window is the one the refs describe.
  const loadMoreHistory = useCallback(async (sidOverride?: string) => {
    const sid = String(sidOverride || loadingSessionIdRef.current || '').trim();
    if (!sid) return;
    const paging = pagingBySidRef.current[sid];
    if (!paging?.hasMore || paging.loading) return;
    const requestedCursor = pagingCursorRef.current[sid];
    const cursor = requestedCursor || { offset: 0, anchor: null };

    setPaging(sid, { loading: true });
    // A mirrored panel has its own scroll element. Never move another pane.
    const el = loadingSessionIdRef.current === sid ? messagesContainerRef.current : null;
    let previousHeight: number | undefined;
    let olderEntries: TimelineEntry[] = [];
    /** Merge this page into whichever timeline owns `sid`. */
    const mergeInto = (prev: TimelineEntry[]) =>
      mergeAdjacentWorkflowEntries(
        demoteIntermediateAssistantMessages([
          ...dropEntriesAlreadyPresent(olderEntries, prev),
          ...prev,
        ]),
      );

    try {
      const resp = await agentSessionAPI.getSessionHistoryPaged(
        agentId, sid, cursor.offset, SESSION_HISTORY_PAGE_SIZE,
        cursor.anchor || undefined,
      );
      // A newer hydrate may have replaced this session while the page was in flight.
      if (pagingCursorRef.current[sid] !== requestedCursor) return;
      const session = resp.session;
      if (session && (session.messages?.length > 0 || session.events?.length > 0)) {
        olderEntries = buildTimelineFromSession(
          session.messages || [],
          session.events || [],
        );
        // The anchor of the NEXT page is this page's oldest message — it is
        // what "strictly older than" must mean, regardless of how much the
        // live turn has appended in the meantime.
        const nextAnchor =
          sessionMessageIdentity((session.messages || [])[0]) || cursor.anchor;
        const loadedThroughPage = cursor.offset + (session.messages?.length || 0);
        setPagingCursor(sid, { offset: loadedThroughPage, anchor: nextAnchor });
        if (olderEntries.length > 0) {
          const cacheWrite = (next: TimelineEntry[]) =>
            putCachedSessionTimeline(agentId, sid, next, {
              complete: !(session.has_more ?? false),
              messageCount: loadedThroughPage,
              totalMessages: session.total_messages,
              oldestMessageId: nextAnchor || undefined,
            });
          if (loadingSessionIdRef.current === sid) {
            previousHeight = el?.scrollHeight;
            // The live slot's timeline is the top-level one.
            //
            // Cross-seam renormalization: each page is rebuilt independently,
            // so a turn split across the page boundary ends up as "tool folds
            // stacked above, text bubbles below" (page-local demote cannot see
            // the workflows of the other page). `mergeInto` re-runs demote +
            // merge over the combined array so the seam stitches back into one
            // interleaved turn.
            setTimeline(prev => {
              const next = mergeInto(prev);
              cacheWrite(next);
              return next;
            });
          } else {
            // A mirrored pane shows its own bucket (see liveTimelinesBySession):
            // the page must land there, not in the focused session's timeline.
            setLiveTimelinesBySession(prev => {
              const out = { ...prev, [sid]: mergeInto(prev[sid] || []) };
              liveTimelinesBySessionRef.current = out;
              cacheWrite(out[sid]);
              return out;
            });
          }
        }
        setPaging(sid, { hasMore: session.has_more ?? false });
      } else {
        setPaging(sid, { hasMore: false });
      }
    } catch (err: any) {
      console.warn('[AIChatPage] Failed to load more history:', err.message);
    } finally {
      setPaging(sid, { loading: false });
      if (el && previousHeight !== undefined) {
        const height = previousHeight;
        requestAnimationFrame(() => {
          if (messagesContainerRef.current === el && loadingSessionIdRef.current === sid) {
            el.scrollTop += el.scrollHeight - height;
          }
        });
      }
    }
  }, [agentId, setPaging, setPagingCursor]);

  // Stick-to-bottom is owned by ChatTimeline (unpinRef + overflow-anchor: none).

  // Timeline helpers live in utils/aiChatTimeline.ts


  /**
   * Mark the last workflow block as completed, then append the
   * assistant's final message.
   */
  function finalizeWorkflowAndAddMessage(
    prev: TimelineEntry[],
    msg: ChatMessage,
  ): TimelineEntry[] {
    return sealWorkflowAndAppendAssistantMessage(prev, msg);
  }

  // Aliases the boot restore resolves the workspace store under (agent_id vs
  // dir_name). Assigned every render so the hook's mount-time ctx snapshot
  // still reads the profile once it lands.
  const bootRestoreAliasRef = useRef<Array<string | null | undefined>>([]);
  bootRestoreAliasRef.current = [agentProfile?.dir_name, agentProfile?.agent_id];

  /**
   * The backend is gone: the socket dropped and did not come back inside the
   * hook's grace window. Nothing can still be running on this side, so freeze
   * every live fold and drop the per-session busy markers.
   *
   * Every session, not just the ones the client believes are busy: the
   * `busy_sessions` snapshot can be empty or stale (a turn that began after the
   * last broadcast), and an unfinished fold counts as *live by definition* in
   * the activity row (`stillLive = … || !block.completed`), so its elapsed kept
   * counting `Date.now() - started_ms` — the day-long "执行中 · 23h 48m 48s"
   * left behind by a service that was killed mid-turn.
   *
   * A partial stream is deliberately left on screen: the backend can no longer
   * finish it, and throwing away what the user was reading is worse than a
   * bubble that simply stopped moving.
   */
  const handleBackendLost = useCallback(() => {
    const sealOpts = {
      cancelOpenTools: 'Cancelled: agent disconnected',
      fallbackStartedMs: turnStartedMsRef.current,
    };
    const hasOpenFold = (entries: TimelineEntry[]) =>
      entries.some((e) => e.kind === 'workflow' && !e.data.completed);

    const buckets = liveTimelinesBySessionRef.current;
    const next: Record<string, TimelineEntry[]> = {};
    for (const [sid, entries] of Object.entries(buckets)) {
      // Keep the old identity when there is nothing to seal — a new array for
      // every session would re-render every pane for no reason.
      next[sid] = hasOpenFold(entries) ? sealIncompleteWorkflows(entries, sealOpts) : entries;
    }
    liveTimelinesBySessionRef.current = next;
    setLiveTimelinesBySession(next);
    setTimelineState((prev) => (hasOpenFold(prev) ? sealIncompleteWorkflows(prev, sealOpts) : prev));

    // No turn is in flight any more, on any pane.
    busySessionsRef.current = [];
    setBusySessions([]);
    isStreamingBySessionRef.current = {};
    setIsStreamingBySession({});
    setIsStreaming(false);
    turnStartedMsRef.current = undefined;
    setTurnStartedMs(undefined);
  }, []);

  useAgentWebSocket(agentId, {
    SUMMARY_STREAM_DEBUG,
    agentCurrentSessionIdRef,
    agentStatus,
    applyTokenStats,
    busySessionsRef,
    cancelStreamFlush,
    clearOutboundTurnPending,
    clearSessionRunState,
    compressionHydrationPendingRef,
    currentCardName,
    currentSessionId,
    currentSessionIdRef,
    diskSessionLoadedRef,
    eventSidKey,
    eventSidRef,
    filePushDedupRef,
    finalizeWorkflowAndAddMessage,
    finalizingBySidRef,
    // Refresh restores the session tab the focused pane was on; the backend's
    // current_session.json is only the fallback (see the resolver). Aliases are
    // read at call time — the profile that carries them loads after this ctx
    // snapshot was captured.
    getBootRestoreSessionId: () =>
      getRestorableSessionId(agentId, bootRestoreAliasRef.current),
    setPaging,
    setPagingCursor,
    hydrateCurrentSessionRef,
    isHydratingSessionRef,
    isSidFinalizing,
    isSidStopped,
    isStreamingBySessionRef,
    loadMoreHistory,
    loadingSessionIdRef,
    modelSwitchRevertRef,
    newSessionGuardRef,
    newSessionPendingRef,
    onBackendLost: handleBackendLost,
    pageActiveRef,
    pendingFilePushesRef,
    pendingHydrationMediaRef,
    pendingHydrationReplayRef,
    pendingPrimarySessionIdRef,
    pendingSessionTitleRef,
    pinComposerLanding,
    reasoningEffort,
    refreshSessionChangesRef,
    repliedBySidRef,
    scheduleRefreshSessionChanges,
    scheduleStreamFlush,
    sessionBootstrapDoneRef,
    sessionBootstrapped,
    sessionReloadSeqRef,
    sessionReloadTimerRef,
    setActiveGoal,
    setAgentMode,
    setAgentModeBySession,
    setAgentStatus,
    setBusySessions,
    setQueueReady,
    onChatReceipt,
    setCardNameBySession,
    setCurrentCardName,
    setCurrentSessionId,
    setFollowupSuggestions,
    setIsCompressingContext,
    setIsLoadingSession,
    setIsStreaming,
    setIsStreamingBySession,
    setModeApprovals,
    setModelName,
    setModelNameBySession,
    setOptionsProposals,
    setPendingPrimarySessionId,
    setPlanSteps,
    setPrimarySessionId,
    setReasoningBySession,
    setReasoningEffort,
    setSessionBootstrapped,
    setSessionExpired,
    setSessionLoadingLabel,
    setSessionTitleUpdate,
    setShellStreams,
    setStreamingText,
    setStreamingTextBySession,
    setSwitchingModel,
    setSwitchingModelBySession,
    setTimeline,
    setToolsStage,
    setTurnStartedMs,
    setViewingHistorySession,
    setWsStatus,
    streamUiFlushTimerRef,
    streamingTextBySessionRef,
    streamingTextRef,
    summaryStreamCacheRef,
    turnStartedMs,
    turnStartedMsRef,
    userStoppedBySidRef,
    viewingHistorySessionRef,
    wsServiceRef,
    voicePageHideRef,
    voiceResumeProbeRef,
    voiceCaptionRef,
    speakFinalReplyRef,
    lastAutoSpokenRef,
    clearVoiceConnectTimer,
    armVoiceConnectTimeout,
    setVoiceBindings,
    setVoicePanelOpen,
    setVoiceRealtimeStatus,
    setVoiceRealtimeError,
    setVoiceTranscript,
    stopAutoTts,
    t,
  });

  // ---- Actions ----

  /** Sessions with live stream evidence in this client — per session, so the
   *  sidebar row can light up before the backend's busy_sessions snapshot names
   *  them without falling back to "whoever the user selected". */
  const streamingSessionIds = useMemo(
    () => Object.keys(isStreamingBySession).filter((sid) => isStreamingBySession[sid]),
    [isStreamingBySession],
  );

  /**
   * A session this device is NOT looking at that is producing output right now —
   * in practice the other device (desktop ↔ phone) just switched to or created
   * a session and started a turn. The gateway already forwards those frames to
   * every device of the pair; this client just drops them because they belong
   * to another session, so without this hint the pane looks frozen.
   * Phone only: on desktop the session list / other panes already show it.
   */
  const remoteStreamingSessionId = useMemo(() => {
    if (!isCompactLayout) return null;
    const cur = currentSessionId || '';
    const others = streamingSessionIds.filter((sid) => sid && sid !== cur);
    return others.length ? others[others.length - 1] : null;
  }, [isCompactLayout, streamingSessionIds, currentSessionId]);

  const remoteStreamingTitle = useMemo(() => {
    if (!remoteStreamingSessionId) return '';
    const fromTabs = tabSessionTitles[remoteStreamingSessionId];
    const fromList = sidebarSessions.find((s) => s.id === remoteStreamingSessionId)?.title;
    return (fromTabs || fromList || '').trim() || remoteStreamingSessionId.slice(-6);
  }, [remoteStreamingSessionId, tabSessionTitles, sidebarSessions]);

  // Whether the focused session is busy (other sessions may still accept parallel sends).
  const isAgentBusy = useMemo(
    () =>
      isStreaming ||
      agentStatus === 'working' ||
      agentStatus === 'thinking' ||
      (!!currentSessionId && busySessions.includes(currentSessionId)),
    [isStreaming, agentStatus, busySessions, currentSessionId],
  );

  const isSessionBusy = useCallback(
    (sid: string) => {
      if (!sid) return isAgentBusy;
      if (busySessionsRef.current.includes(sid)) return true;
      if (isStreamingBySessionRef.current[sid]) return true;
      if (
        sid === currentSessionIdRef.current
        && busySessionsRef.current.length === 0
      ) {
        // Do not treat sleeping as busy — otherwise pending queue never drains
        // and the agent never receives a wake/chat to leave sleep.
        return (
          isStreaming ||
          agentStatus === 'working' ||
          agentStatus === 'thinking'
        );
      }
      return false;
    },
    [isAgentBusy, isStreaming, agentStatus, isStreamingBySession],
  );

  /**
   * Is the *target* session busy? An empty sid means we cannot tell — the
   * new-session window clears `currentSessionId` optimistically, and the
   * agent-wide busy flag belongs to whatever session the backend is running,
   * which is not this message's target. Treating it as busy parks the send and
   * (auto-drain skips busy sessions) strands it in the queue forever: "发送没反应".
   */
  const isTargetSessionBusy = useCallback(
    (sid?: string | null) => {
      const key = (sid || '').trim();
      return !!key && isSessionBusy(key);
    },
    [isSessionBusy],
  );

  /**
   * Build the WS payload + display message from raw input state, then deliver
   * it through the WebSocket and append the user bubble to the timeline.
   *
   * `clearInputState` controls whether the composer (input text/images/attachments)
   * is cleared afterwards — it should be false when delivering a queued pending
   * message (which has its own snapshot of the data) and true for a live send.
   *
   * `salvageStream` controls whether unfinalized streaming text is salvaged into
   * the timeline before the new turn — only desired for a live send, not for
   * flushing the pending queue.
   */
  const loadSkillsIfNeeded = useCallback(async () => {
    if (skillsLoadedRef.current || skillsLoading) return;
    setSkillsLoading(true);
    try {
      const resp = await skillAPI.getSkills();
      const list = Array.isArray(resp?.skills) ? resp.skills : [];
      setAvailableSkills(
        [...list].sort((a, b) =>
          String(a.display_name || a.name || a.dir).localeCompare(
            String(b.display_name || b.name || b.dir),
            undefined,
            { sensitivity: 'base' },
          ),
        ),
      );
      skillsLoadedRef.current = true;
    } catch (err) {
      console.error('[AIChatPage] Failed to load skills:', err);
    } finally {
      setSkillsLoading(false);
    }
  }, [skillsLoading]);

  const slashMode = useMemo(() => parseSlashInput(inputText), [inputText]);
  const slashResetKey = slashMode ? `${slashMode.kind}:${slashMode.query}` : null;
  const slashCommandOptions = useMemo(
    () => (slashMode?.kind === 'commands' ? filterSlashCommands(slashMode.query) : []),
    [slashMode],
  );
  const slashGoalOptions = useMemo(
    () => (slashMode?.kind === 'goal' ? filterGoalSubcommands(slashMode.query) : []),
    [slashMode],
  );
  const slashSkillOptions = useMemo(
    () => (slashMode?.kind === 'skill' ? filterSkillsForSlash(availableSkills, slashMode.query) : []),
    [slashMode, availableSkills],
  );
  const slashOptionCount =
    slashMode?.kind === 'skill'
      ? slashSkillOptions.length
      : slashMode?.kind === 'goal'
        ? slashGoalOptions.length
        : slashMode?.kind === 'plan'
          ? 1
          : slashCommandOptions.length;

  useEffect(() => {
    if (slashMode?.kind !== 'skill') return;
    void loadSkillsIfNeeded();
  }, [slashMode?.kind, loadSkillsIfNeeded]);

  useEffect(() => {
    setSlashHighlight(0);
  }, [slashResetKey]);

  useEffect(() => {
    if (slashResetKey === null) return;
    if (slashHighlight >= slashOptionCount) {
      setSlashHighlight(Math.max(0, slashOptionCount - 1));
    }
  }, [slashResetKey, slashHighlight, slashOptionCount]);

  const applyPendingSkill = useCallback((skill: SkillInfo) => {
    const dir = (skill.dir || skill.name || '').trim();
    if (!dir) return;
    setPendingSkill({
      dir,
      name: skill.display_name || skill.name || dir,
    });
    requestAnimationFrame(() => inputRef.current?.focus());
  }, []);

  const selectSlashCommand = useCallback((cmd: SlashCommandDef) => {
    setInputText(slashCommandTriggerText(cmd));
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (!el) return;
      el.focus();
      const len = el.value.length;
      el.setSelectionRange(len, len);
    });
  }, []);

  const runGoalAction = useCallback(
    (action: 'set' | 'pause' | 'resume' | 'clear' | 'status', objective?: string) => {
      wsServiceRef.current?.setGoal({ action, objective, nudge: action === 'resume' });
      if (action === 'set' && objective) {
        setActiveGoal({ objective, status: 'pursuing' });
      } else if (action === 'pause') {
        setActiveGoal((prev) => (prev ? { ...prev, status: 'paused' } : prev));
      } else if (action === 'resume') {
        setActiveGoal((prev) => (prev ? { ...prev, status: 'pursuing' } : prev));
      } else if (action === 'clear') {
        setActiveGoal(null);
      }
    },
    [],
  );

  const selectGoalSubcommand = useCallback(
    (cmd: GoalSubcommandDef) => {
      runGoalAction(cmd.id);
      setInputText('');
      requestAnimationFrame(() => inputRef.current?.focus());
    },
    [runGoalAction],
  );

  const selectSkillFromSlash = useCallback(
    (skill: SkillInfo) => {
      applyPendingSkill(skill);
      setInputText('');
      requestAnimationFrame(() => {
        if (inputRef.current) {
          inputRef.current.style.height = 'auto';
        }
      });
    },
    [applyPendingSkill],
  );

  const composerTextFromUserMessage = useCallback((message: ChatMessage): string => {
    let text = formatUserSkillDisplayContent(
      typeof message.content === 'string' ? message.content : '',
    );
    text = text
      .replace(/<image>[\s\S]*?<\/image>/gi, '')
      .replace(/\[File:[^\]]*\](?:\([^)]*\))?/g, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
    return text;
  }, []);

  const requestWithdrawUserMessage = useCallback(
    (entryUid: string, message: ChatMessage, sessionId?: string) => {
      if (!entryUid || message.role !== 'user' || changesBusy) return;
      setRestoreConfirm({ entryUid, message, sessionId });
    },
    [changesBusy],
  );

  const handleWithdrawUserMessage = useCallback(
    async () => {
      if (!restoreConfirm) return;
      const { entryUid, message, sessionId: withdrawSid } = restoreConfirm;
      if (!entryUid || message.role !== 'user') {
        setRestoreConfirm(null);
        return;
      }
      if (isStreaming || agentStatus === 'working' || agentStatus === 'thinking') {
        // Still allow withdraw — stop only this session (preserve parallel panes).
        const stopSid = String(
          restoreConfirm.sessionId || currentSessionIdRef.current || '',
        ).trim();
        if (stopSid) {
          wsServiceRef.current?.stopTask({ session_id: stopSid });
        } else {
          wsServiceRef.current?.stopTask({ all: true });
        }
      }
      const root = (agentCwd || defaultCwd || '').trim();
      const dirName = agentProfile?.dir_name || agentId;
      // Prefer stable ids: checkpoint was created with timeline _uid (= message_id when set)
      const checkpointId = String(message.message_id || entryUid).trim();
      // Align with server utc_now_iso (second precision, no ms)
      const cutTs = String(message.timestamp || '')
        .trim()
        .replace(/\.\d{3}Z$/, 'Z');
      const refillText = composerTextFromUserMessage(message);
      const targetSid = String(
        withdrawSid || currentSessionIdRef.current || '',
      ).trim();
      setChangesBusy(true);
      // Route setTimeline into the session being withdrawn (pane / parallel).
      eventSidRef.current = targetSid;
      try {
        // Avoid hydration merge resurrecting withdrawn turns from WS buffers.
        pendingHydrationMediaRef.current = [];
        pendingHydrationReplayRef.current.delete(targetSid);

        if (dirName && root && checkpointId) {
          await adminAPI.revertSessionChanges(dirName, checkpointId, root);
        }
        wsServiceRef.current?.withdrawTurn({
          message_id: checkpointId,
          timestamp: cutTs,
          // Scope the backend abort to this pane: a sibling pane's in-flight
          // shell must survive another pane's withdraw.
          session_id: targetSid || undefined,
        });
        const truncate = (prev: TimelineEntry[]) => {
          const idx = prev.findIndex((e) => e._uid === entryUid);
          if (idx < 0) return prev;
          return prev.slice(0, idx);
        };
        // Seed live bucket from cache when withdrawing a history-only tab.
        if (targetSid) {
          setLiveTimelinesBySession((prev) => {
            const cur =
              prev[targetSid]
              ?? getCachedSessionTimeline(agentId, targetSid)
              ?? [];
            const next = truncate(Array.isArray(cur) ? cur : []);
            putCachedSessionTimeline(agentId, targetSid, next, { complete: true });
            const out = { ...prev, [targetSid]: next };
            liveTimelinesBySessionRef.current = out;
            return out;
          });
        }
        setTimeline(truncate);
        setStreamingText('');
        streamingTextRef.current = '';
        setIsStreaming(false);
        setAgentStatus('idle');
        setTurnStartedMs(undefined);
        clearOutboundTurnPending(targetSid || "__default__");
        const composer = resolveComposerApi(targetSid);
        if (composer) {
          composer.setText(refillText);
        } else {
          // Legacy fallback (no mounted AgentWebComposer yet)
          setInputText(refillText);
          requestAnimationFrame(() => {
            const el = inputRef.current;
            if (!el) return;
            el.focus();
            el.style.height = 'auto';
            el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
          });
        }
        setRestoreConfirm(null);
        await refreshSessionChanges();
        setFocusChangedNonce(Date.now());
      } catch (err) {
        console.warn('[withdraw] failed', err);
        window.alert(t('aiChat.restoreCheckpoint.failed'));
      } finally {
        eventSidRef.current = '';
        setChangesBusy(false);
      }
    },
    [
      restoreConfirm,
      isStreaming,
      agentStatus,
      agentCwd,
      defaultCwd,
      agentProfile?.dir_name,
      agentId,
      refreshSessionChanges,
      clearOutboundTurnPending,
      composerTextFromUserMessage,
      resolveComposerApi,
      setTimeline,
      t,
    ],
  );

  /**
   * A new user turn consumes the agent's follow-up offer (`suggest_followups`).
   *
   * Fired from both send entry points (`handleSend`, `handlePaneComposerSend`)
   * the moment the user commits a message, instead of waiting for the server's
   * `turn_start` echo — that echo is a whole round-trip away (the chips visibly
   * outlived the Enter keypress) and never arrives at all for a message parked
   * in the pending queue. Once consumed the offer is gone for good; only a
   * fresh `suggest_followups` from the next answer may bring chips back.
   *
   * The `turn_start` clear in `useAgentWebSocket` stays as the backstop for
   * turns this UI does not originate (scheduled tasks, self-continuation).
   */
  const consumeFollowupOffer = useCallback(() => setFollowupSuggestions([]), []);

  const deliverMessage = useCallback((
    payload: {
      text: string;
      images: string[];
      attachments: UploadedFile[];
      skillDir?: string;
      skillName?: string;
      /** Selections (chat / workspace file) attached to this message. */
      quotes?: ComposerQuote[];
      /** Target session for parallel multi-session sends */
      sessionId?: string;
      /** steer 消费回执对账 id（= PendingMessage.id），普通发送不用 */
      clientId?: string;
    },
    opts?: { clearInputState?: boolean; salvageStream?: boolean; steer?: boolean },
  ) => {
    const { text, images: imgState, attachments: attState, skillDir, skillName, quotes } = payload;
    const targetSessionId = (payload.sessionId || currentSessionIdRef.current || '').trim();
    const clearInputState = opts?.clearInputState ?? true;
    const salvageStream = opts?.salvageStream ?? true;
    const skillId = (skillDir || '').trim();

    if (!text && imgState.length === 0 && attState.length === 0 && !skillId) return;

    // 「新会话」 dropped the target sid and the agent has not confirmed the new
    // one yet. A chat frame with no session_id is addressed to whichever session
    // the agent still considers current — the one the user just left — so the
    // message silently continued the old conversation instead of starting a new
    // one. Refuse, and leave the text in the composer for a retry.
    if (!targetSessionId && newSessionPendingRef.current) {
      if (!newSessionHoldWarnedRef.current) {
        newSessionHoldWarnedRef.current = true;
        // The caller armed the gate for the (empty) sid under its default key;
        // leaving it armed would park the retry as 待发送 instead of sending it.
        clearOutboundTurnPending('__default__');
        setTimeline((prev) => [
          ...prev,
          {
            kind: 'message',
            data: {
              role: 'assistant',
              content: t('aiChat.newSessionNotReady', {
                defaultValue: '新会话还没创建完成，这条消息没有发送。请稍等片刻后再发送一次。',
              }),
              timestamp: new Date().toISOString(),
            },
            _uid: genUID(),
          },
        ]);
      }
      return;
    }

    // Build attachment description to include in WS message text (for Agent)
    const nonImageAttachments = attState.filter(a => !a.is_image);

    // Collect all image paths (from images state + image attachments)
    const allImages = [
      ...imgState,
      ...attState.filter(a => a.is_image).map(a => a.path),
    ];

    // Quoted selections (chat 添加到会话 / file 添加到上下文) sit in front of the
    // user's own words: the tag is the context, the text is the ask. Sent as a tag
    // rather than pasted text so the bubble can render it as a quote.
    const quoteBlock = (quotes || [])
      .map((q) => serializeUserQuote(q.text, q.label))
      .filter(Boolean)
      .join('\n\n');

    let wsText = text;
    if (quoteBlock) {
      wsText = wsText ? `${quoteBlock}\n\n${wsText}` : quoteBlock;
    }
    if (skillId) {
      const tag = `<user_send_skill>${skillId}</user_send_skill>`;
      wsText = wsText ? `${tag}\n\n${wsText}` : tag;
    }
    if (nonImageAttachments.length > 0) {
      const fileList = nonImageAttachments
        .map(a => {
          const media = a.is_video
            ? 'video'
            : (a.is_audio || a.type === 'voice' || a.type === 'audio')
              ? (a.type === 'voice' ? 'voice' : 'audio')
              : 'file';
          const webUrl = toWebMediaUrl(a.url || a.path || '');
          // Prefer /uploads/... link for refresh; keep disk path for agent tools.
          const base = `[File: ${a.original_name} (${_formatFileSize(a.size)}) path=${a.path} type=${media}]`;
          return webUrl ? `${base}(${webUrl})` : base;
        })
        .join('\n');
      if (fileList) {
        wsText = wsText ? `${wsText}\n\n${fileList}` : fileList;
      }
    }

    // IMPORTANT: agent-side disk sessions (used by /agent-sessions/current) are text-centric.
    // Embed image markers into wsText so image messages can be reconstructed after refresh.
    if (allImages.length > 0) {
      const imageMarkers = allImages
        .map((u) => toWebMediaUrl(u))
        .filter((u) => !!u)
        .map((u) => `<image>${u}</image>`)
        .join('\n');
      if (imageMarkers) {
        wsText = wsText ? `${wsText}\n\n${imageMarkers}` : imageMarkers;
      }
    }

    // ---- Steer（引导注入）分支 ----
    // 会话忙时的插话：照常构建 wsText（skill 标签 / 文件 / 图片标记），立即经
    // WS 发往后端注入队列。runner 会在当前工具轮结束后的下一轮把它塞进模型
    // 上下文，不打断连续工具流；消费后回发 steer_consumed，这里不入时间线、
    // 不抢焦点、不做 checkpoint（撤回由 cancel_steer 命令负责）。
    if (opts?.steer) {
      const steerUid = payload.clientId || genUID();
      const steerCard =
        (targetSessionId && cardNameBySessionRef.current[targetSessionId]) ||
        currentCardNameRef.current ||
        undefined;
      const sent = wsServiceRef.current?.sendMessage(
        wsText,
        allImages.length > 0 ? allImages : undefined,
        nonImageAttachments,
        {
          client_id: steerUid,
          session_id: targetSessionId || undefined,
          model_card: steerCard,
        },
      );
      console.info('[AIChatPage] deliverMessage → WS steer', {
        targetSessionId,
        clientId: steerUid,
      });
      return sent;
    }

    // Build structured file attachments for display
    const fileAtts: FileAttachment[] = nonImageAttachments.map(a => {
      const isVoice = a.type === 'voice' || a.type === 'audio' || !!a.is_audio;
      return {
        name: a.original_name,
        size: _formatFileSize(a.size),
        path: a.path,
        url: a.url,
        type: a.is_video && !isVoice ? 'video' : isVoice ? (a.type === 'voice' ? 'voice' : 'audio') : 'file',
        duration: typeof a.duration === 'number' ? a.duration : undefined,
      };
    });

    // Display: show /skill or /goal chip text (not XML tags). A quoted
    // selection is part of what the agent reads, so the bubble shows it too —
    // `formatUserSkillDisplayContent` turns the tag into a blockquote.
    const displayText = skillId
      ? (text ? `/${skillId} ${text}` : `/${skillId}`)
      : formatUserSkillDisplayContent(quoteBlock ? `${quoteBlock}\n\n${text}` : text);

    // Add user message to timeline (display text without [File: ...],
    // attachments stored separately for card rendering)
    const userUid = payload.clientId || genUID();
    // Second-precision UTC to match server utc_now_iso(); store message_id for checkpoint/withdraw
    const userTs = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
    const userMsg: ChatMessage = {
      role: 'user',
      content: displayText,
      timestamp: userTs,
      message_id: userUid,
      images: allImages.length > 0 ? allImages : undefined,
      attachments: fileAtts.length > 0 ? fileAtts : undefined,
    };
    // Checkpoint dirty files at send time (for per-message withdraw).
    {
      const root = targetSessionId && targetSessionId !== currentSessionIdRef.current
        ? getSessionMeta(agentId, targetSessionId)?.projectPath?.trim()
        : (agentCwd || defaultCwd || '').trim();
      const dirName = agentProfile?.dir_name || agentId;
      if (root && dirName) {
        void adminAPI.checkpointSessionChanges(dirName, userUid, root).catch(() => {});
      }
    }

    // Lock project path for this session on first user message (Solo archive grouping).
    {
      // A parked turn already has a project. Never rebind it to the visible pane.
      const pathToLock = payload.clientId ? '' : (
        (targetSessionId && getSessionMeta(agentId, targetSessionId)?.projectPath)
        || agentCwd || defaultCwd || ''
      ).trim();
      if (pathToLock) {
        const sid = targetSessionId || currentSessionIdRef.current;
        // 会话级 cwd 一并钉住：本地会话不得在别的草稿切到 Worktree 模式（改了
        // agent 级 cwd）后被牵连改道，反之亦然。此后该会话的 cwd 不再跟随
        // agent 级兜底值。
        const lockDirName = agentProfile?.dir_name || agentId;
        if (sid) {
          setSessionProjectPath(agentId, sid, pathToLock);
          void adminAPI.setWorkingDirectory(lockDirName, pathToLock, sid).catch(() => {});
          pendingProjectPathRef.current = null;
        } else {
          pendingProjectPathRef.current = pathToLock;
        }
      }
    }

    logMediaDebug('handleSend-payload', {
      textLength: wsText.length,
      nonImageAttachmentCount: nonImageAttachments.length,
      viewingHistorySession: viewingHistorySessionRef.current,
      currentSessionId: currentSessionIdRef.current,
      targetSessionId,
    });

    // Always route by explicit targetSessionId via sendMessage.
    // Do NOT branch on viewingHistorySession React state: prepareSessionForSend
    // clears the ref synchronously but setState is async, so a stale `true`
    // would call switchAndReply(oldCurrentSessionId) and crosstalk to session A.
    const paneCard =
      (targetSessionId && cardNameBySessionRef.current[targetSessionId]) ||
      (!payload.clientId || targetSessionId === currentSessionIdRef.current ? currentCardNameRef.current : '') ||
      undefined;
    console.info('[AIChatPage] deliverMessage → WS', {
      targetSessionId,
      viewingHistorySession: viewingHistorySessionRef.current,
      currentSessionId: currentSessionIdRef.current,
      wsStatus: wsServiceRef.current?.getStatus?.() ?? 'n/a',
      model_card: paneCard || null,
    });
    const sent = wsServiceRef.current?.sendMessage(
      wsText,
      allImages.length > 0 ? allImages : undefined,
      nonImageAttachments,
      {
        client_id: userUid,
        session_id: targetSessionId || undefined,
        model_card: paneCard,
      },
    );
    if (!sent) {
      setWorkspaceWarning(t('aiChat.sendUnavailable'));
      clearOutboundTurnPending(targetSessionId || '__default__');
      return false;
    }
    // Mid-turn insert: seal previous Working → Worked above the new user bubble.
    // Do NOT cancel open tools (unlike Stop) — the runner will continue / interrupt
    // via the new message; UI just closes the old fold's live timer.
    //
    // IMPORTANT: write the live bucket synchronously. setTimeline's React updater
    // is async — reading liveTimelinesBySessionRef right after used to see a
    // freshly-seeded [] (ensureSessionWatched on new sid) and wipe the optimistic
    // user bubble via setTimelineState([]).
    {
      const sid = (targetSessionId || currentSessionIdRef.current || '').trim();
      const prevBucket = sid
        ? (liveTimelinesBySessionRef.current[sid] ?? [])
        : (timelineRef.current ?? []);
      const next: TimelineEntry[] = [
        ...sealIncompleteWorkflows(prevBucket.filter(entry =>
          entry._uid !== userUid && !(entry.kind === 'message' && entry.data.message_id === userUid)
        ), {
          fallbackStartedMs: turnStartedMsRef.current,
        }),
        {
          kind: 'message',
          data: userMsg,
          _uid: userUid,
        },
      ];
      if (sid) {
        const out = { ...liveTimelinesBySessionRef.current, [sid]: next };
        liveTimelinesBySessionRef.current = out;
        setLiveTimelinesBySession(out);
      }
      if (!sid || sid === (currentSessionIdRef.current || '')) {
        setTimelineState(next);
      }
    }
    if (!payload.clientId) setTurnStartedMs(undefined);

    // Provisional session title from the first user message (agent <title>/<task_start> may overwrite later).
    if (!payload.clientId && userMsgCountRef.current === 0) {
      const provisional = (text || '')
        .trim()
        .replace(/\s+/g, ' ')
        .slice(0, 80)
        || (allImages.length > 0 ? '[image]' : '')
        || (fileAtts.length > 0 ? '[file]' : '');
      if (provisional) {
        const sid = targetSessionId || currentSessionIdRef.current;
        if (sid) {
          setSessionTitleUpdate({ id: sid, title: provisional });
          pendingSessionTitleRef.current = null;
        } else {
          pendingSessionTitleRef.current = provisional;
        }
      }
    }

    if (viewingHistorySessionRef.current && !payload.clientId) {
      viewingHistorySessionRef.current = false;
      setViewingHistorySession(false);
    }

    if (clearInputState) {
      // Clear input
      setInputText('');
      setPendingSkill(null);
      setImages([]);
      setAttachments([]);

      // Reset textarea height to auto-shrink after send
      if (inputRef.current) {
        inputRef.current.style.height = 'auto';
      }
    }

    // Reset streaming state for the new turn.
    // IMPORTANT: If the previous turn produced naked streaming text (content outside
    // any tag) that was never finalized by a 'message'/'response' event, we must
    // save it to the timeline BEFORE clearing — otherwise it disappears the moment
    // the user hits Send. The turn_start salvage logic can't help here because
    // handleSend clears streamingTextRef before turn_start arrives.
    if (targetSessionId) delete userStoppedBySidRef.current[targetSessionId];
    const salvageSrc = targetSessionId
      ? (streamingTextBySessionRef.current[targetSessionId]
        || (targetSessionId === (currentSessionIdRef.current || '') ? streamingTextRef.current : ''))
      : streamingTextRef.current;
    if (salvageStream && salvageSrc && !isSidFinalizing(targetSessionId)) {
      const salvaged = salvageSrc;
      if (salvaged.trim().length > 0) {
        const salvagedMsg: ChatMessage = {
          role: 'assistant',
          content: salvaged,
          timestamp: new Date().toISOString(),
        };
        setTimeline(prev => finalizeWorkflowAndAddMessage(prev, salvagedMsg));
      }
    }
    // NOTE: Do NOT clear this sid's finalizing flag here. If the previous turn's
    // handleFinal is still within its 300ms guard window, clearing it would let
    // late-arriving debounced stream chunks from turn N bleed into turn N+1.
    if (salvageStream) {
      streamingTextRef.current = '';
      setStreamingText('');
      setIsStreaming(false);
    }
    return true;
  }, [agentCwd, defaultCwd, agentId, agentProfile?.dir_name]);

  // When session id arrives after first send, persist pending project path / provisional title.
  useEffect(() => {
    if (!currentSessionId) return;
    if (pendingProjectPathRef.current) {
      const path = pendingProjectPathRef.current;
      setSessionProjectPath(agentId, currentSessionId, path);
      try {
        const ws = ensureWorkspace(agentId, path);
        setSessionWorkspaceId(agentId, currentSessionId, ws.id, path);
        // Registering is not opening. The user is provably working in this
        // folder right now, so its workspace must be open — otherwise it only
        // ever appears in the `+` menu while the tab strip and the sidebar keep
        // showing some other project. (No refresh call here: `openWorkspaceTab`
        // saves through the store, which emits WORKSPACES_CHANGED_EVENT and the
        // listener below refreshes the snapshot.)
        openWorkspaceTab(agentId, ws.id);
      } catch {
        /* ignore */
      }
      pendingProjectPathRef.current = null;
    }
    if (pendingSessionTitleRef.current) {
      setSessionTitleUpdate({ id: currentSessionId, title: pendingSessionTitleRef.current });
      pendingSessionTitleRef.current = null;
    }
  }, [currentSessionId, agentId]);

  // 插话（steer）注入 —— 只有队列里点「插话」那一下才走这里：立即经 WS 发往后端，
  // 由 runner 在**下一次工具返回**的边界塞进模型上下文（不打断连续工具流，模型
  // 下一轮就能看见）。本地条目仅作展示（steered=true），消费回执（steer_consumed）
  // 到达后挪进时间线。
  //
  // 普通发送**不**走这里：忙时只是入队（park），等本轮任务流结束后由 auto-drain 用
  // flushPendingMessage 自动发出 —— 立即插入才是插话，排队两轮过去就不叫了。
  //
  // 只有这一轮**真的在跑**才谈得上插话：runner 是在当前工具的边界把消息塞进上下
  // 文的，任务已经结束时它只会把这批残留兜底重排成一个新回合，而前端那时等的是
  // steer_consumed —— 用户气泡不会出现，消息在界面上等于消失。所以这里必须过
  // isTargetSessionBusy 这道闸（调用方负责把没在跑的情况退回普通发送）。判忙用的
  // 会话号必须和调用方一致（空 sid 回落当前会话），否则两边结论可能相反：调用方
  // 判定"在跑"、这里却因空 sid 判成不忙而静默丢下这条消息。
  const steerPendingSnapshot = useCallback((snapshot: PendingMessage) => {
    const sid = (snapshot.sessionId || '').trim() || (currentSessionIdRef.current || '').trim();
    if (!isTargetSessionBusy(sid)) return;
    const sent = deliverMessage(
      {
        text: snapshot.text,
        images: snapshot.images,
        attachments: snapshot.attachments,
        skillDir: snapshot.skillDir,
        skillName: snapshot.skillName,
        quotes: snapshot.quotes,
        sessionId: snapshot.sessionId,
        clientId: snapshot.id,
      },
      { clearInputState: false, salvageStream: false, steer: true },
    );
    if (sent) setPendingMessages((prev) => prev.map((m) => (m.id === snapshot.id ? { ...m, steered: true } : m)));
    else setWorkspaceWarning(t('aiChat.interjectionFailed'));
  }, [deliverMessage, isTargetSessionBusy, setPendingMessages, t]);

  const handleSend = () => {
    // A user send consumes the agent's follow-up offer (see
    // `consumeFollowupOffer`), whether the message goes out now or is parked.
    consumeFollowupOffer();
    // /goal composer path (before normal send)
    const slash = parseSlashInput(inputText);
    if (slash?.kind === 'plan') {
      const topic = slash.query.trim() || 'Plan the next change';
      const tag = `<user_plan>${topic}</user_plan>`;
      // Optimistic Plan mode — user explicitly started /plan (scoped to current session)
      {
        const sid = currentSessionIdRef.current || '';
        if (sid) {
          setAgentModeBySession((prev) => ({ ...prev, [sid]: 'plan' }));
          wsServiceRef.current?.setAgentMode('plan', undefined, sid);
        } else {
          setAgentMode('plan');
          wsServiceRef.current?.setAgentMode('plan');
        }
      }
      if (autoSpeechEnabledRef.current) {
        unlockAutoTtsAudio();
      }
      const sid = currentSessionIdRef.current || '';
      const shouldQueue =
        isTargetSessionBusy(sid) ||
        isOutboundPending(sid) ||
        pendingMessagesRef.current.some((m) => (m.sessionId || '') === sid);
      if (shouldQueue) {
        const snapshot: PendingMessage = {
          id: genUID(),
          text: tag,
          images: [...images],
          attachments: attachments.map((a) => ({ ...a })),
          fileAtts: attachments
            .filter((a) => !a.is_image)
            .map((a) => {
              const isVoice = a.type === 'voice' || a.type === 'audio' || !!a.is_audio;
              return {
                name: a.original_name,
                size: _formatFileSize(a.size),
                path: a.path,
                url: a.url,
                type: a.is_video && !isVoice ? 'video' : isVoice ? (a.type === 'voice' ? 'voice' : 'audio') : 'file',
                duration: typeof a.duration === 'number' ? a.duration : undefined,
              };
            }),
          sessionId: sid || undefined,
        };
        if (!setPendingMessages(prev => [...prev, snapshot])) return;
        setInputText('');
        setImages([]);
        setAttachments([]);
        if (inputRef.current) inputRef.current.style.height = 'auto';
        return;
      }
      armOutboundTurnPending(currentSessionIdRef.current || "");
      deliverMessage(
        { text: tag, images: [...images], attachments: [...attachments] },
        { clearInputState: true, salvageStream: true },
      );
      return;
    }
    if (slash?.kind === 'goal') {
      const parsed = parseGoalSendQuery(slash.query);
      if (parsed.action === 'status') {
        runGoalAction('status');
        setInputText('');
        return;
      }
      if (parsed.action === 'pause' || parsed.action === 'resume' || parsed.action === 'clear') {
        runGoalAction(parsed.action);
        setInputText('');
        return;
      }
      const objective = (parsed.objective || '').trim();
      if (!objective) {
        runGoalAction('status');
        setInputText('');
        return;
      }
      runGoalAction('set', objective);
      const tag = `<user_goal>${objective}</user_goal>`;
      if (autoSpeechEnabledRef.current) {
        unlockAutoTtsAudio();
      }
      const sid = currentSessionIdRef.current || '';
      const shouldQueue =
        isTargetSessionBusy(sid) ||
        isOutboundPending(sid) ||
        pendingMessagesRef.current.some((m) => (m.sessionId || '') === sid);
      if (shouldQueue) {
        const snapshot: PendingMessage = {
          id: genUID(),
          text: tag,
          images: [...images],
          attachments: attachments.map((a) => ({ ...a })),
          fileAtts: attachments
            .filter((a) => !a.is_image)
            .map((a) => {
              const isVoice = a.type === 'voice' || a.type === 'audio' || !!a.is_audio;
              return {
                name: a.original_name,
                size: _formatFileSize(a.size),
                path: a.path,
                url: a.url,
                type: a.is_video && !isVoice ? 'video' : isVoice ? (a.type === 'voice' ? 'voice' : 'audio') : 'file',
                duration: typeof a.duration === 'number' ? a.duration : undefined,
              };
            }),
          sessionId: sid || undefined,
        };
        if (!setPendingMessages(prev => [...prev, snapshot])) return;
        setInputText('');
        setImages([]);
        setAttachments([]);
        if (inputRef.current) inputRef.current.style.height = 'auto';
        return;
      }
      armOutboundTurnPending(currentSessionIdRef.current || "");
      deliverMessage(
        { text: tag, images: [...images], attachments: [...attachments] },
        { clearInputState: true, salvageStream: true },
      );
      return;
    }

    const text = inputText.trim();
    const skillDir = pendingSkill?.dir || '';
    if (!text && images.length === 0 && attachments.length === 0 && !skillDir) return;

    // If Auto speech was restored from localStorage (no toggle click this session),
    // unlock autoplay on this send click so the final reply can play.
    if (autoSpeechEnabledRef.current) {
      unlockAutoTtsAudio();
    }

    // Park only when THIS session is busy / already has a parked queue.
    // Other sessions run in parallel and must not force a global queue.
    const sid = currentSessionIdRef.current || '';
    const shouldQueue =
      isTargetSessionBusy(sid) ||
      isOutboundPending(sid) ||
      pendingMessagesRef.current.some((m) => (m.sessionId || '') === sid);

    if (shouldQueue) {
      const snapshot: PendingMessage = {
        id: genUID(),
        text,
        images: [...images],
        attachments: attachments.map(a => ({ ...a })),
        fileAtts: attachments
          .filter(a => !a.is_image)
          .map(a => {
            const isVoice = a.type === 'voice' || a.type === 'audio' || !!a.is_audio;
            return {
              name: a.original_name,
              size: _formatFileSize(a.size),
              path: a.path,
              url: a.url,
              type: a.is_video && !isVoice ? 'video' : isVoice ? (a.type === 'voice' ? 'voice' : 'audio') : 'file',
              duration: typeof a.duration === 'number' ? a.duration : undefined,
            };
          }),
        skillDir: pendingSkill?.dir,
        skillName: pendingSkill?.name,
        sessionId: sid || undefined,
      };
      if (!setPendingMessages(prev => [...prev, snapshot])) return;
      // Clear the composer only — do not touch streaming state (agent is busy).
      setInputText('');
      setPendingSkill(null);
      setImages([]);
      setAttachments([]);
      if (inputRef.current) {
        inputRef.current.style.height = 'auto';
      }
      return;
    }

    armOutboundTurnPending(currentSessionIdRef.current || "");
    deliverMessage(
      {
        text,
        images,
        attachments,
        skillDir: pendingSkill?.dir,
        skillName: pendingSkill?.name,
      },
      { clearInputState: true, salvageStream: true },
    );
  };

  // Dispatch directly to the original session without stealing focus or changing its project.
  const flushPendingMessage = useCallback(async (target: PendingMessage) => {
    const flushSid = target.sessionId?.trim();
    if (!flushSid || !wsServiceRef.current?.isConnected) return false;
    armOutboundTurnPending(flushSid);
    return deliverMessage(
      {
        text: target.text,
        images: target.images,
        attachments: target.attachments,
        skillDir: target.skillDir,
        skillName: target.skillName,
        quotes: target.quotes,
        sessionId: flushSid,
        clientId: target.id,
      },
      { clearInputState: false, salvageStream: false },
    );
  }, [armOutboundTurnPending, deliverMessage]);

  // Mark uncertainty durably before crossing the network. Only a receipt removes the item.
  const releasePending = useCallback((target: PendingMessage) => {
    if (isFlushingPendingRef.current) return;
    if (target.delivery === 'sending' || target.steered) return;
    if (!setPendingMessages(prev => prev.map(m => m.id === target.id ? { ...m, delivery: 'sending' } : m))) return;
    isFlushingPendingRef.current = true;
    void (async () => {
      try {
        if (!await flushPendingMessage(target)) {
          onChatReceipt({ client_id: target.id, session_id: target.sessionId!, accepted: false });
        }
      } catch {
        onChatReceipt({ client_id: target.id, session_id: target.sessionId!, accepted: false });
      } finally {
        isFlushingPendingRef.current = false;
      }
    })();
  }, [flushPendingMessage, onChatReceipt, setPendingMessages]);

  // 引导消息撤回：从注入队列撤回到输入框重新编辑（后端尚未消费时同步移除；
  // 已被模型消费的条目此前已随 steer_consumed 移出队列，不存在该入口）。
  const handleEditPending = useCallback((id: string) => {
    const target = pendingMessagesRef.current.find((m) => m.id === id);
    if (!target) return;
    setPendingMessages((prev) => prev.filter((m) => m.id !== id));
    wsServiceRef.current?.cancelSteer((target.sessionId || '').trim() || undefined, target.id);
    // 回填输入框：文本追加/还原，媒体与技能一并恢复，便于重新编辑后再发送。
    setInputText((prev) => {
      const t = (target.text || '').trim();
      return prev.trim() ? (t ? `${prev}\n${t}` : prev) : t;
    });
    if (target.skillDir) {
      setPendingSkill({ dir: target.skillDir, name: target.skillName || target.skillDir });
    }
    if (target.images.length > 0) setImages((prev) => [...prev, ...target.images]);
    if (target.attachments.length > 0) {
      setAttachments((prev) => [...prev, ...target.attachments.map((a) => ({ ...a }))]);
    }
    if (inputRef.current) inputRef.current.style.height = 'auto';
    inputRef.current?.focus();
  }, []);

  // 引导消息删除：直接丢弃（后端同步从注入队列移除）。
  const handleDeletePending = useCallback((id: string) => {
    const target = pendingMessagesRef.current.find((m) => m.id === id);
    if (!target) return;
    setPendingMessages((prev) => prev.filter((m) => m.id !== id));
    wsServiceRef.current?.cancelSteer((target.sessionId || '').trim() || undefined, target.id);
  }, []);

  // 「立即发这条」：忙时走插话注入（runner 在下一次工具返回后塞进模型上下文）；
  // 这一轮没在跑就没有插话可言（后端只会把残留兜底重排成新回合，前端等不到
  // steer_consumed，气泡会消失），此时按普通消息立即发出。
  // 忙态必须按**本条目**的会话判：park 时可能还没有会话号，空 sid 会让忙态判定
  // 落到 agent 级，把消息插进正在跑的回合里逐条封口切开。
  const handleSteerPending = useCallback((pm: PendingMessage) => {
    if (pm.steered || pm.delivery === 'sending') return;
    if (pm.delivery === 'unknown') {
      if (window.confirm(t('aiChat.confirmRetry'))) releasePending(pm);
      return;
    }
    const sid = (pm.sessionId || '').trim() || (currentSessionIdRef.current || '').trim();
    // 会话未知时不谈插话：注入会落进后端当前聚焦的那个回合，而这条消息的目标未必
    // 是它。正常发出即可（后端按自己的聚焦会话路由）。
    if (isTargetSessionBusy(sid)) {
      steerPendingSnapshot(pm);
      return;
    }
    releasePending(pm);
  }, [isTargetSessionBusy, releasePending, steerPendingSnapshot, t]);

  // Header "Send now": the head of the queue, through the same single-send path.
  // 已引导注入的条目不重发（后端注入队列里已在排队）。它**不再**直接
  // flushPendingMessage：那条老路径会绕过在飞闸、并且在忙时把消息硬插进正在跑的
  // 回合（逐条封口 → 气泡散成一堆）。
  const handleSendNextPending = useCallback((sid: string) => {
    if (isFlushingPendingRef.current) return;
    const next = pendingMessagesRef.current.find((m) => m.sessionId === sid && !m.steered);
    if (!next) return;
    handleSteerPending(next);
  }, [handleSteerPending]);

  // Clear the entire queue without sending anything. 已引导条目需同步撤销后端注入。
  const handleCancelAllPending = useCallback((sid: string) => {
    for (const m of pendingMessagesRef.current) {
      if (m.sessionId === sid && m.steered) {
        wsServiceRef.current?.cancelSteer((m.sessionId || '').trim() || undefined, m.id);
      }
    }
    setPendingMessages(prev => prev.filter(m => m.sessionId !== sid || m.delivery === 'sending'));
  }, [setPendingMessages]);

  // 引导消息被模型消费（随本轮工具结果进入上下文）：把它作为一行插话嵌进当前
  // 正在跑的工具流（不封口、不切段），并从引导队列移除对应条目（按 client_id
  // 对账）。没有在跑的流时退回普通用户气泡（见 appendUserSteerToTimeline）。
  useEffect(() => {
    const svc = wsServiceRef.current;
    if (!svc) return;
    return svc.on('steer_consumed', (raw: any) => {
      const inner = raw?.content ?? raw?.data ?? {};
      const payload = typeof inner === 'object' && inner !== null ? inner : {};
      const messageId = String(payload.message_id || '').trim();
      const text = String(payload.content ?? '').trim();
      // Someone else's message that arrived mid-turn travels with its origin, so
      // the row reads 私聊消息/群消息 · sender · text instead of 插话.
      const source = String(payload.source || '');
      const senderName = String(payload.sender_name || '');
      const sid = String(raw?.sid || payload.session_id || '').trim();
      if (messageId) {
        setPendingMessages((prev) => prev.filter((m) => !(m.steered && m.id === messageId)));
      }
      if (!text) return;
      const uid = genUID();
      const userMsg: ChatMessage = {
        role: 'user',
        content: formatUserSkillDisplayContent(text),
        timestamp: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
        message_id: messageId || uid,
      };
      const prevBucket = sid
        ? (liveTimelinesBySessionRef.current[sid] ?? [])
        : (timelineRef.current ?? []);
      // 插话嵌进正在跑的工具流里，不 seal、不插独立气泡 —— 否则工具流会被切成
      // 两段。只有在没有可挂载的流时（回合已收尾）才退回「封口 + 气泡」。
      // 带 message_id 传入：同一帧可能被重投（广播 + 重连补发），去重后只落一行。
      const steered = appendUserSteerToTimeline(prevBucket, {
        text,
        source,
        sender_name: senderName,
        message_id: messageId,
      });
      const nextEntries: TimelineEntry[] = steered ?? [
        ...sealIncompleteWorkflows(prevBucket, { fallbackStartedMs: turnStartedMsRef.current }),
        { kind: 'message', data: userMsg, _uid: uid },
      ];
      if (sid) {
        const out = { ...liveTimelinesBySessionRef.current, [sid]: nextEntries };
        liveTimelinesBySessionRef.current = out;
        setLiveTimelinesBySession(out);
      }
      if (!sid || sid === (currentSessionIdRef.current || '')) {
        setTimelineState(nextEntries);
      }
    });
  }, [agentId]);

  /** Interactive-form bridge: forward an embedded page's `os_form_submit`
   *  payload to the agent as a user message — same queue/steer path as a
   *  manual send, so it lands safely whether the session is busy or idle. */
  const submitEmbedForm = useCallback(
    (payloadData: unknown, embedTitle: string) => {
      let body: string;
      try {
        body =
          typeof payloadData === 'string'
            ? payloadData
            : JSON.stringify(payloadData, null, 2);
      } catch {
        body = String(payloadData);
      }
      if (!body.trim()) body = '(empty submission)';
      const text = `[${t('aiChat.formSubmission')}] ${embedTitle}\n\n\`\`\`json\n${body}\n\`\`\``;
      const sid = (currentSessionIdRef.current || '').trim();
      // A long turn repaints the embed card, and the page can post the same payload
      // again. One identical submission already waiting its turn IS that same
      // action — queueing it twice shows two "已提交" rows for one click.
      const alreadyQueued = pendingMessagesRef.current.some(
        (m) => m.text === text && (m.sessionId || '') === sid,
      );
      const shouldQueue =
        !alreadyQueued &&
        (isTargetSessionBusy(sid) ||
          isOutboundPending(sid) ||
          pendingMessagesRef.current.some((m) => (m.sessionId || '') === sid));
      if (shouldQueue) {
        const snapshot: PendingMessage = {
          id: genUID(),
          text,
          images: [],
          attachments: [],
          fileAtts: [],
          sessionId: sid || undefined,
        };
        if (!setPendingMessages(prev => [...prev, snapshot])) return;
        return;
      }
      armOutboundTurnPending(sid);
      deliverMessage(
        { text, images: [], attachments: [] },
        { clearInputState: false, salvageStream: true },
      );
    },
    [t],
  );

  // Auto-drain only after the gateway has supplied the busy-session snapshot.
  useEffect(() => {
    if (!queueReady || wsStatus !== 'connected' || isFlushingPendingRef.current) return;
    const next = nextPending(pendingMessagesRef.current, sid =>
      isTargetSessionBusy(sid) || isOutboundPending(sid));
    if (!next) return;
    releasePending(next);
  }, [queueReady, wsStatus, busySessions, pendingMessages, releasePending, isTargetSessionBusy, isOutboundPending]);

  useEffect(() => {
    const awaiting = pendingMessages.filter(m => m.delivery === 'sending');
    if (!awaiting.length) return;
    const timeout = setTimeout(() => {
      for (const m of awaiting) {
        onChatReceipt({ client_id: m.id, session_id: m.sessionId!, accepted: false });
      }
    }, 15000);
    return () => clearTimeout(timeout);
  }, [pendingMessages, onChatReceipt]);

  useEffect(() => () => {
    for (const key of Object.keys(outboundPendingTimersRef.current)) {
      clearTimeout(outboundPendingTimersRef.current[key]);
    }
    outboundPendingTimersRef.current = {};
  }, []);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (slashMode) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (slashOptionCount === 0) return;
        setSlashHighlight((i) => (i + 1) % slashOptionCount);
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (slashOptionCount === 0) return;
        setSlashHighlight((i) => (i - 1 + slashOptionCount) % slashOptionCount);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        setInputText('');
        return;
      }
      // Goal: Enter submits objective / lifecycle text; Tab picks highlighted subcommand.
      if (slashMode.kind === 'goal') {
        if (e.key === 'Tab') {
          e.preventDefault();
          const cmd = slashGoalOptions[slashHighlight];
          if (cmd) selectGoalSubcommand(cmd);
          return;
        }
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          handleSend();
          return;
        }
      } else if (slashMode.kind === 'plan') {
        if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') {
          e.preventDefault();
          handleSend();
          return;
        }
      } else if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') {
        e.preventDefault();
        if (slashMode.kind === 'commands') {
          const cmd = slashCommandOptions[slashHighlight];
          if (cmd) selectSlashCommand(cmd);
        } else {
          const skill = slashSkillOptions[slashHighlight];
          if (skill) selectSkillFromSlash(skill);
        }
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleStop = (sessionId?: string | null) => {
    const sid = (typeof sessionId === 'string' ? sessionId : currentSessionIdRef.current || '').trim();
    if (sid) {
      userStoppedBySidRef.current[sid] = true;
    } else {
      for (const b of busySessionsRef.current) {
        if (b) userStoppedBySidRef.current[b] = true;
      }
      const focused = String(currentSessionIdRef.current || '').trim();
      if (focused) userStoppedBySidRef.current[focused] = true;
    }
    // Prefer per-session stop so a parallel pane's Stop does not cancel the other turn.
    if (sid) {
      wsServiceRef.current?.stopTask({ session_id: sid });
    } else {
      wsServiceRef.current?.stopTask({ all: true });
    }
    eventSidRef.current = sid;
    const currentText = sid
      ? (streamingTextBySessionRef.current[sid] || (sid === (currentSessionIdRef.current || '') ? streamingTextRef.current : ''))
      : streamingTextRef.current;
    // Stamp elapsed so the stopped message shows the 消耗 badge (duration
    // only — billed tokens are unknown at abort; a real turn_usage would
    // overwrite if the backend ever sends one).
    const stopStartedMs = turnStartedMsRef.current || 0;
    const stopElapsedMs = stopStartedMs > 0 ? Math.max(0, Date.now() - stopStartedMs) : 0;
    const stoppedMsg: ChatMessage = {
      role: 'assistant',
      // No "[Stopped]" text in the body — MessageBubble renders the styled
      // 任务已取消 badge from the `stopped` flag instead of raw marker text.
      content: currentText.replace(/\s+$/, ''),
      stopped: true,
      timestamp: new Date().toISOString(),
      ...(stopElapsedMs > 0
        ? {
            usage: {
              input_tokens: 0,
              output_tokens: 0,
              total_tokens: 0,
              elapsed_ms: stopElapsedMs,
            },
          }
        : {}),
    };
    // Seal every incomplete workflow on this sid (not just the last block).
    setTimeline((prev) => {
      const sealed = sealIncompleteWorkflows(prev, {
        cancelOpenTools: 'Cancelled: still running when the turn stopped',
        fallbackStartedMs: turnStartedMsRef.current,
      });
      return finalizeWorkflowAndAddMessage(sealed, stoppedMsg);
    });
    setTurnStartedMs(undefined);
    clearSessionRunState(sid);
    eventSidRef.current = '';
  };

  const handleCompressContext = (paneSessionId?: string) => {
    if (isCompressingContext || isLoadingSession) return;
    setIsCompressingContext(true);
    // Compress the pane the user is looking at — same rule as onViewReport:
    // tab 模式下 composer 所属会话往往不是焦点会话，切 tab 不回写焦点。
    const compressSid = (paneSessionId || currentSessionIdRef.current || '').trim();
    // Optimistic feedback must land in the clicked pane's timeline. setTimeline
    // routes by eventSidRef — empty means "focused pane", which would silently
    // dump the compress indicator into a different session (看起来毫无反应).
    const prevSid = eventSidRef.current;
    eventSidRef.current = compressSid;
    try {
      setTimeline(prev => appendWorkflowEvent(prev, {
        type: 'summary_stream',
        content: { id: 'compress_pending', text: 'Generating context summary...', done: false, pending: true },
        timestamp: Date.now(),
      }, 'Summarizing...'));
    } finally {
      eventSidRef.current = prevSid;
    }
    wsServiceRef.current?.compressContext(compressSid || undefined);
    // Hard fallback: the backend always emits a terminal frame (done / skipped),
    // so this only fires when the request never reached the agent (agent died,
    // socket dropped). Seal the optimistic block — leaving it pending is what
    // makes the button look stuck on "进度中" forever.
    window.setTimeout(() => {
      setIsCompressingContext(false);
      const prevSidTo = eventSidRef.current;
      eventSidRef.current = compressSid;
      try {
        setTimeline(prev => sealPendingCompression(prev, t('aiChat.compressNoResponse', { defaultValue: '压缩没有响应，请重试' })));
      } finally {
        eventSidRef.current = prevSidTo;
      }
    }, 120000);
  };

  /**
   * Export the context panel's session as Markdown.
   *
   * Follows the same "pane owns the session" rule as onViewReport /
   * handleCompressContext: in tab mode the composer's session is often not the
   * focused one, so the sid is passed in rather than read from the focus ref.
   */
  const handleExportContext = async (
    paneSessionId?: string,
  ): Promise<SessionExportResult> => {
    const sid = (paneSessionId || currentSessionIdRef.current || '').trim();
    if (!agentId || !sid) return { ok: false, reason: 'empty' };
    // The session API carries no title, so the filename comes from the tab
    // label map (same source the tab strip shows). Absent → falls back to the sid.
    return exportSessionToMarkdown(agentId, sid, tabSessionTitles[sid]);
  };

  const handleNewSession = (projectPath?: string) => {
    // Compare against the agent's current sid — UI tab focus may point at another
    // history session while the empty "new" chat is still agent-current.
    const previousSid =
      agentCurrentSessionIdRef.current || currentSessionIdRef.current;
    const boundPath = typeof projectPath === 'string' ? projectPath.trim() : '';

    // Reuse empty draft: jump back to the cached New Session shell without
    // minting another sid (backend also no-ops, but skip the round-trip).
    // The emptiness test must consult every evidence source — an empty live
    // bucket is a "cleared view", not proof the transcript is empty, and
    // trusting it reused a real conversation's sid as the send target.
    const draftSid = String(previousSid || '').trim();
    let draftEmpty = false;
    if (draftSid) {
      const draftEntries =
        liveTimelinesBySessionRef.current[draftSid]
        ?? (draftSid === (currentSessionIdRef.current || '') ? timelineRef.current : null);
      const draftCacheMeta = getCachedSessionTimelineMeta(agentId, draftSid);
      draftEmpty = isEmptySessionDraft({
        liveEntries: draftEntries,
        cachedEntries: getCachedSessionTimeline(agentId, draftSid),
        cachedMessageCount: draftCacheMeta?.messageCount,
        cachedTotalMessages: draftCacheMeta?.totalMessages,
      });
    }
    /**
     * An empty draft is the one case the agent will NOT rotate away from:
     * `SessionManager.start_new_session` reuses it and returns the same sid, so
     * 「新建」 from an empty chat repainted nothing at all — reported as
     * "移动端点新建会话没反应". `abandon_current_draft` always mints a fresh sid
     * AND drops the never-sent shell, which is exactly "new chat" from where the
     * operator stands. Never abandon a session that is mid-turn: `isSessionBusy`
     * keeps a running turn (which can still look empty) out of this path.
     */
    const rotateByAbandon = draftEmpty && !(!!draftSid && isSessionBusy(draftSid));

    pendingOpenSessionTabRef.current = true;
    // Starting a session here must not stop a turn somewhere else. This used to stop "the previous
    // session" whenever it was busy — which is how starting a session in one workspace killed the
    // turn running in another: the id came from the focused pane, not from this one. Nothing needs
    // stopping anyway: the parallel turn scheduler defers a busy session and runs it when a slot
    // frees. The other switch paths already go without stop_task for the same reason.
    if (previousSid && !isSessionBusy(previousSid)) {
      delete finalizingBySidRef.current[previousSid];
      clearSessionRunState(previousSid);
    }
    newSessionPendingRef.current = true;
    newSessionHoldWarnedRef.current = false;
    setIsLoadingSession(false);
    setSessionBootstrapped(true);
    // Optimistic clear so we never treat the pre-rotation empty sid as "new".
    currentSessionIdRef.current = null;
    setCurrentSessionId(null);
    // Receipt: the rotation has to come back as a current_session naming a NEW
    // sid. Without one the click is indistinguishable from a dead button — that
    // is exactly how the empty-draft reuse kept hiding.
    armCommandReceipt({
      key: 'rotate-session',
      label: '新建会话',
      types: ['current_session'],
      accept: (_type, msg) => {
        const next = frameSessionId(msg);
        return !!next && next !== (previousSid || '');
      },
      timeoutMs: 12000,
      hint: 'Agent 可能离线，或仍在处理上一回合。',
    });
    if (rotateByAbandon) {
      wsServiceRef.current?.abandonCurrent();
    } else {
      wsServiceRef.current?.newSession();
    }
    requestSessionListRefresh(agentId, null);
    setTimeline([]);
    setShellStreams({});
    setOptionsProposals([]);
    setFollowupSuggestions([]);
    setModeApprovals([]);
    setActiveGoal(null);
    setPendingSkill(null);
    setSessionChanges(null);
    setFocusChangedNonce(Date.now());
    streamingTextRef.current = '';
    setStreamingText('');
    diskSessionLoadedRef.current = false;
    pendingFilePushesRef.current = [];
    pendingHydrationMediaRef.current = [];
    // Other panes keep their replay logs if a hydration is still in flight.
    if (previousSid) pendingHydrationReplayRef.current.delete(previousSid);
    compressionHydrationPendingRef.current = false;
    sessionBootstrapDoneRef.current = false;
    viewingHistorySessionRef.current = false;
    setViewingHistorySession(false);
    setPlanSteps([]);
    // New session starts at 0%; keyed when sid arrives via current_session / token_stats
    setTokenStatsBySession((prev) => {
      if (!previousSid) return prev;
      const copy = { ...prev };
      delete copy[previousSid];
      return copy;
    });
    setImages([]);
    setAttachments([]);
    // Pending messages and busy guards belong to their original session.
    pendingSessionTitleRef.current = null;
    // Folder-scoped new session: bind cwd to that project path immediately.
    if (boundPath) {
      pendingProjectPathRef.current = boundPath;
      setAgentCwd(boundPath);
      const dirName = agentProfile?.dir_name || agentId;
      void adminAPI.setWorkingDirectory(dirName, boundPath, currentSessionId || undefined)
        .catch((err: any) => {
          console.error('[AIChatPage] Failed to set working directory for folder session:', err);
          setWorkspaceWarning(`工作目录未生效：${boundPath}（${err?.message || err}）`);
        });
      try {
        pushCwdRecent(boundPath);
      } catch { /* ignore */ }
    } else {
      pendingProjectPathRef.current = null;
      // New session: unlock path picker; keep last cwd as default selection (or system default).
      if (defaultCwd && !agentCwd) setAgentCwd(defaultCwd);
    }
    // New session: drop the "who owns the live timeline" marker. The paging
    // state needs no reset — it is keyed by session, so the previous session's
    // entry still (correctly) describes the previous session.
    loadingSessionIdRef.current = null;

    // Fallback: if Runner/Gateway WS ack (current_session) is delayed or lost,
    // confirm via HTTP — but only adopt when the agent actually rotated sessions.
    // Finishing early on the OLD sid left currentSessionId=null and no new tab.
    const fallbackSeq = ++newSessionFallbackSeqRef.current;
    const finishNewSession = () => {
      if (fallbackSeq !== newSessionFallbackSeqRef.current) return;
      if (!newSessionPendingRef.current) return;
      // The HTTP fallback resolves the rotation without a `current_session`
      // frame (or gives up and says so in the timeline) — either way the receipt
      // has done its job and must not fire a duplicate "没有生效" banner.
      cancelCommandReceipt('rotate-session');
      newSessionPendingRef.current = false;
      setIsLoadingSession(false);
      sessionBootstrapDoneRef.current = true;
    };
    const adoptSession = (currentSid: string | null | undefined, session: any) => {
      if (!currentSid) return false;
      const msgCount = session?.messages?.length || 0;
      const entries = buildTimelineFromSession(session?.messages || [], session?.events || []);
      setTimeline((prev) => {
        const liveWfs = prev.filter(
          (e) => e.kind === 'workflow' && !(e as { data: WorkflowBlock }).data.completed,
        );
        if (liveWfs.length === 0) return entries;
        const diskHasLive = entries.some(
          (e) => e.kind === 'workflow' && !(e as { data: WorkflowBlock }).data.completed,
        );
        if (diskHasLive) return entries;

        // A steer (插话 / a chat message that arrived mid-turn) is recorded on disk as soon as it is
        // injected, so the rebuilt rows already carry it while the live fold still holds its own
        // copy. Concatenating the two rendered the same 群消息 twice — and once more on every adopt,
        // which is why the conversation grew until a refresh. Keep the disk row (it is the record)
        // and drop the live duplicate.
        type LooseEvent = { type?: string; content?: { message_id?: string } };
        const seenSteers = new Set<string>();
        const collect = (rows: any[]) => {
          for (const row of rows) {
            for (const evt of (row?.data?.events || []) as LooseEvent[]) {
              const id = String(evt?.content?.message_id || '');
              if (evt?.type === 'user_steer' && id) seenSteers.add(id);
            }
          }
        };
        collect(entries);

        const dedupedLive = liveWfs.map((row: any) => {
          const events = (row?.data?.events || []) as LooseEvent[];
          if (!events.length) return row;
          const kept = events.filter((evt) => {
            const id = String(evt?.content?.message_id || '');
            return !(evt?.type === 'user_steer' && id && seenSteers.has(id));
          });
          if (kept.length === events.length) return row;
          return { ...row, data: { ...row.data, events: kept } };
        });

        return [...entries, ...dedupedLive];
      });
      setShellStreams(rebuildShellStreamsFromTimeline(entries));
      agentCurrentSessionIdRef.current = currentSid;
      currentSessionIdRef.current = currentSid;
      wsServiceRef.current?.setActiveSession(currentSid);
      setCurrentSessionId(currentSid);
      requestSessionListRefresh(agentId, currentSid);
      diskSessionLoadedRef.current = msgCount > 0;
      setPagingCursor(currentSid, {
        offset: msgCount,
        anchor: sessionMessageIdentity(session?.messages?.[0]) || null,
      });
      setPaging(currentSid, { hasMore: session?.has_more ?? false });
      if (msgCount === 0 && !timelineHasVisibleChatContent(entries)) {
        pinComposerLanding(currentSid);
      }
      return true;
    };
    const hardTimeout = window.setTimeout(async () => {
      if (fallbackSeq !== newSessionFallbackSeqRef.current || !newSessionPendingRef.current) return;
      try {
        const resp = await agentSessionAPI.getCurrentSession(agentId, 0, 50);
        if (fallbackSeq !== newSessionFallbackSeqRef.current || !newSessionPendingRef.current) return;
        const currentSid = resp.current_session_id;
        const session = resp.session;
        const sidChanged = !!currentSid && currentSid !== previousSid;
        // Only adopt a *rotated* sid. Empty same-sid is NOT a successful new session
        // (that path reused the previous empty chat and never archived it into the list).
        if (sidChanged) {
          adoptSession(currentSid, session);
          if (currentSid) {
            newSessionGuardRef.current = { sid: currentSid, until: Date.now() + 20000 };
          }
        } else {
          console.warn(
            '[AIChatPage] new-session hard-timeout: disk still on old sid=%s (previous=%s)',
            currentSid,
            previousSid,
          );
          setTimeline((prev) => [
            ...prev,
            {
              kind: 'message',
              data: {
                role: 'assistant',
                content:
                  '新建会话未得到 Agent 确认（磁盘仍是旧会话）。请检查 Agent 是否在线后重试；若持续失败，请只保留一套 Gateway/Agent 进程并重启 Agent305。',
                timestamp: new Date().toISOString(),
              },
              _uid: genUID(),
            },
          ]);
        }
      } catch (err: any) {
        console.warn('[AIChatPage] new session hard-timeout HTTP failed:', err?.message || err);
      } finally {
        finishNewSession();
      }
    }, 8000);

    window.setTimeout(async () => {
      if (fallbackSeq !== newSessionFallbackSeqRef.current || !newSessionPendingRef.current) return;
      if (viewingHistorySessionRef.current) return;
      try {
        const resp = await agentSessionAPI.getCurrentSession(agentId, 0, 50);
        if (fallbackSeq !== newSessionFallbackSeqRef.current || !newSessionPendingRef.current) return;
        const currentSid = resp.current_session_id;
        const session = resp.session;
        const sidChanged = !!currentSid && currentSid !== previousSid;
        // Only finish when the agent rotated to a new sid.
        if (sidChanged) {
          adoptSession(currentSid, session);
          window.clearTimeout(hardTimeout);
          finishNewSession();
        }
      } catch (err: any) {
        console.warn('[AIChatPage] new session HTTP fallback failed:', err?.message || err);
        // Keep waiting for WS / hardTimeout — do not clear pending on transient errors.
      }
    }, 600);
  };

  /**
   * Park a page in that session's OWN live bucket.
   *
   * A payload for a session that is not the focused one must never reach
   * `setTimeline`: that is the focused pane's timeline, so the other session's
   * messages / 过程输出 / workflow folds show up in the session the user is
   * looking at — the reported "福州天气的输出跑到当前会话的过程输出". The pane that
   * actually shows this session reads the bucket (see `renderSessionChat`).
   * A richer WS-streamed bucket is kept: disk lags the live turn by design.
   */
  const parkSessionTimeline = useCallback((sessionId: string, entries: TimelineEntry[]) => {
    setLiveTimelinesBySession((prev) => {
      const existing = prev[sessionId];
      if (
        Array.isArray(existing)
        && existing.length > 0
        && timelineRichness(existing) >= timelineRichness(entries)
      ) {
        return prev;
      }
      const out = { ...prev, [sessionId]: entries };
      liveTimelinesBySessionRef.current = out;
      return out;
    });
  }, []);

  /** Apply a paged/full session payload into timeline + cache (no network). */
  const applySessionPayload = useCallback(
    (
      sessionId: string,
      session: {
        messages?: any[];
        events?: any[];
        archived_messages?: any[];
        archived_events?: any[];
        has_more?: boolean;
        total_messages?: number;
      },
      opts?: { background?: boolean },
    ) => {
      const messages = session.messages || [];
      const entries = buildTimelineFromSession(
        messages,
        session.events || [],
        session.archived_messages,
        session.archived_events,
      );
      const hasMore = !!session.has_more;
      // This page replaces the timeline, so it also re-anchors scroll-up: the
      // oldest message of the page is the boundary everything older must come
      // strictly before.
      const oldest = sessionMessageIdentity(messages[0]) || null;
      putCachedSessionTimeline(agentId, sessionId, entries, {
        complete: !hasMore,
        messageCount: messages.length,
        totalMessages: session.total_messages,
        oldestMessageId: oldest || undefined,
      });
      setPagingCursor(sessionId, { offset: messages.length, anchor: oldest });
      setPaging(sessionId, { hasMore });
      if (opts?.background || currentSessionIdRef.current !== sessionId) {
        parkSessionTimeline(sessionId, entries);
        return;
      }
      eventSidRef.current = sessionId;
      setTimeline(entries);
      eventSidRef.current = '';
      setShellStreams(rebuildShellStreamsFromTimeline(entries));
      loadingSessionIdRef.current = sessionId;
      // Session history is on screen — ask agent for matching context %.
      requestSessionTokenStats(sessionId);
    },
    [agentId, parkSessionTimeline, requestSessionTokenStats, setPaging, setPagingCursor],
  );

  /**
   * Load session timeline: cache-first paint, paged first page on miss,
   * optional background soft-refresh when cache is stale/incomplete.
   */
  const loadSessionTimelineFast = useCallback(
    async (
      sessionId: string,
      opts?: { forceFetch?: boolean; softRefresh?: boolean; allowNonCurrent?: boolean },
    ): Promise<boolean> => {
      const stillTarget = () =>
        opts?.allowNonCurrent || currentSessionIdRef.current === sessionId;
      const meta = getCachedSessionTimelineMeta(agentId, sessionId);
      const cached = meta?.entries;
      if (cached && cached.length > 0 && !opts?.forceFetch) {
        if (!opts?.allowNonCurrent) {
          eventSidRef.current = sessionId;
          setTimeline(cached);
          eventSidRef.current = '';
          setShellStreams(rebuildShellStreamsFromTimeline(cached));
          loadingSessionIdRef.current = sessionId;
          // Restore the paged cursor so scroll-up resumes from the exact message
          // the cached window ended on instead of the tail-relative offset
          // (which drifts once the live turn appends messages).
          setPagingCursor(sessionId, {
            offset: meta.messageCount || cached.filter((e) => e.kind === 'message').length,
            anchor: meta.oldestMessageId || null,
          });
          setPaging(sessionId, { hasMore: !meta.complete });
          requestSessionTokenStats(sessionId);
        } else {
          // Another session's cache: its own bucket, never the focused timeline.
          parkSessionTimeline(sessionId, cached);
        }
        // Complete cache: skip network. Incomplete: soft-refresh in background.
        if (meta.complete && !opts?.softRefresh) return true;
        void (async () => {
          try {
            const resp = await agentSessionAPI.getSessionHistoryPaged(
              agentId,
              sessionId,
              0,
              SESSION_HISTORY_PAGE_SIZE,
            );
            if (!stillTarget()) return;
            const session = resp.session;
            if (!session) return;
            const total = session.total_messages ?? 0;
            const prevTotal = meta.totalMessages;
            // Skip replace when totals match and we already showed a page.
            if (
              meta.complete &&
              prevTotal != null &&
              prevTotal === total &&
              meta.messageCount >= Math.min(SESSION_HISTORY_PAGE_SIZE, total)
            ) {
              return;
            }
            // Soft-refresh must not clobber a richer live bucket (e.g. WS already
            // has the assistant reply / tool stream that disk has not flushed yet).
            const live = liveTimelinesBySessionRef.current[sessionId];
            if (Array.isArray(live) && live.length > 0) {
              const liveScore = live.reduce((n, e) => {
                if (e.kind === 'workflow') {
                  return n + 10 + (e.data.events?.length || 0) * 3 + (e.data.completed ? 0 : 2);
                }
                if (e.kind === 'message') {
                  const c = String((e.data as ChatMessage).content || '').trim();
                  return n + 2 + Math.min(40, Math.floor(c.length / 40));
                }
                return n;
              }, 0);
              const diskEntries = buildTimelineFromSession(
                session.messages || [],
                session.events || [],
                session.archived_messages,
                session.archived_events,
              );
              const diskScore = diskEntries.reduce((n, e) => {
                if (e.kind === 'workflow') {
                  return n + 10 + (e.data.events?.length || 0) * 3 + (e.data.completed ? 0 : 2);
                }
                if (e.kind === 'message') {
                  const c = String((e.data as ChatMessage).content || '').trim();
                  return n + 2 + Math.min(40, Math.floor(c.length / 40));
                }
                return n;
              }, 0);
              if (liveScore >= diskScore) return;
            }
            applySessionPayload(sessionId, session);
          } catch {
            /* keep cached paint */
          }
        })();
        return true;
      }

      try {
        const resp = await agentSessionAPI.getSessionHistoryPaged(
          agentId,
          sessionId,
          0,
          SESSION_HISTORY_PAGE_SIZE,
        );
        if (!stillTarget()) return false;
        const session = resp.session;
        if (session) {
          applySessionPayload(sessionId, session);
          return true;
        }
      } catch (err: any) {
        console.error('[AIChatPage] Failed to load session:', err);
      }
      return false;
    },
    [agentId, applySessionPayload, requestSessionTokenStats],
  );

  const handleViewSession = async (sessionId: string) => {
    // If the user clicks the CURRENT session (e.g. switching back from a
    // history view), re-hydrate from the Gateway cache rather than treating
    // it as a read-only history view. This preserves the latest to_user
    // replies that may not yet be flushed to disk.
    if (sessionId === currentSessionIdRef.current) {
      viewingHistorySessionRef.current = false;
      setViewingHistorySession(false);
      // hydrateCurrentSession lives inside the WS-subscription effect; expose
      // it via ref so this top-level handler can reuse the same logic.
      hydrateCurrentSessionRef.current?.({ showLoading: false });
      return;
    }
    // Silent switch: paint cache immediately, never show the global overlay.
    pendingFilePushesRef.current = [];
    currentSessionIdRef.current = sessionId;
    setCurrentSessionId(sessionId);
    viewingHistorySessionRef.current = true;
    setViewingHistorySession(true);
    // `streamingTextRef` is the FOCUSED pane's buffer, not this session's — it
    // is only appended to while sid === currentSessionIdRef. Switching without
    // clearing it left the previous session's half-written answer in place, so
    // the next chunk of the newly focused session was prefixed with it (and a
    // pending 66ms flush timer painted it into the new pane outright). The
    // per-session buckets in `streamingTextBySessionRef` are keyed by sid and
    // are deliberately left alone — that session is still streaming.
    cancelStreamFlush();
    streamingTextRef.current = '';
    setStreamingText('');
    setIsStreaming(false);
    const meta = getCachedSessionTimelineMeta(agentId, sessionId);
    if (!meta?.entries?.length) {
      setTimeline([]);
      setShellStreams({});
    }
    const projectMeta = getSessionMeta(agentId, sessionId);
    if (projectMeta?.projectPath) setAgentCwd(projectMeta.projectPath);
    else if (pendingProjectPathRef.current?.trim()) setAgentCwd(pendingProjectPathRef.current.trim());
    else if (defaultCwd) setAgentCwd(defaultCwd);

    await loadSessionTimelineFast(sessionId);
  };

  /** Delete a session; if it is the agent-current, rotate via abandon_current_draft first so it becomes a history file (or is dropped for an empty draft). */
  const handleDeleteSession = async (sessionId: string) => {
    const isAgentCurrent = sessionId === agentCurrentSessionIdRef.current;

    const waitForRotation = (prev: string) =>
      new Promise<void>((resolve, reject) => {
        const started = Date.now();
        const seq = ++newSessionFallbackSeqRef.current;
        newSessionPendingRef.current = true;
        // Use abandonCurrent rather than newSession: newSession reuses an empty
        // draft (sid never changes), so waitForRotation would time out for the
        // exact case the user reported ("无法放弃当前会话，删除失败"). abandonCurrent
        // always mints a fresh sid for both empty and non-empty current.
        wsServiceRef.current?.abandonCurrent();
        const tick = window.setInterval(async () => {
          if (seq !== newSessionFallbackSeqRef.current) {
            window.clearInterval(tick);
            reject(new Error('新建会话已取消'));
            return;
          }
          const cur = agentCurrentSessionIdRef.current;
          if (cur && cur !== prev) {
            window.clearInterval(tick);
            newSessionPendingRef.current = false;
            resolve();
            return;
          }
          if (Date.now() - started > 6000) {
            window.clearInterval(tick);
            try {
              const resp = await agentSessionAPI.getCurrentSession(agentId, 0, 10);
              if (resp.current_session_id && resp.current_session_id !== prev) {
                agentCurrentSessionIdRef.current = resp.current_session_id;
                currentSessionIdRef.current = resp.current_session_id;
                setCurrentSessionId(resp.current_session_id);
                newSessionPendingRef.current = false;
                resolve();
                return;
              }
            } catch { /* ignore */ }
            newSessionPendingRef.current = false;
            reject(new Error('无法放弃当前会话，删除失败'));
          }
        }, 200);
      });

    if (isAgentCurrent) {
      // Avoid stealing UI focus from another open session tab during rotation.
      const preserveUi =
        !!currentSessionIdRef.current && currentSessionIdRef.current !== sessionId;
      const prevViewing = viewingHistorySessionRef.current;
      if (preserveUi) viewingHistorySessionRef.current = true;
      try {
        await waitForRotation(sessionId);
      } finally {
        if (preserveUi) viewingHistorySessionRef.current = prevViewing;
      }
    }

    try {
      await agentSessionAPI.deleteSession(agentId, sessionId);
    } catch (err: any) {
      // Race: agent current flag was stale — rotate and retry once.
      if (!isAgentCurrent) {
        try {
          const resp = await agentSessionAPI.getCurrentSession(agentId, 0, 10);
          if (resp.current_session_id === sessionId) {
            agentCurrentSessionIdRef.current = sessionId;
            await waitForRotation(sessionId);
            await agentSessionAPI.deleteSession(agentId, sessionId);
          } else {
            throw err;
          }
        } catch (err2) {
          throw err2;
        }
      } else {
        throw err;
      }
    }

    if (currentSessionIdRef.current === sessionId) {
      const next = agentCurrentSessionIdRef.current;
      if (next && next !== sessionId) {
        currentSessionIdRef.current = next;
        setCurrentSessionId(next);
        setTimeline([]);
        setShellStreams({});
      } else {
        currentSessionIdRef.current = null;
        setCurrentSessionId(null);
        setTimeline([]);
        setShellStreams({});
      }
    }
    // 删除会话时清理其 composer 草稿
    clearComposerDraft(sessionId);
    requestSessionListRefresh(agentId, agentCurrentSessionIdRef.current);
  };

  const handleSwitchAndReply = async (
    sessionId: string,
    opts?: { stopCurrent?: boolean; content?: string },
  ) => {
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    const stopCurrent = opts?.stopCurrent !== false;
    const content = opts?.content ?? '';
    // Receipt: a switch must come back as a current_session for this sid. A
    // history file that was deleted behind our back answers with silence, and
    // the pane would sit there looking like the click never registered.
    armCommandReceipt({
      key: 'switch-session',
      label: '切换会话',
      types: ['current_session'],
      accept: (_type, msg) => frameSessionId(msg) === sessionId,
      timeoutMs: 12000,
      hint: '该会话可能已不存在（被删除或归档）。',
    });
    wsServiceRef.current?.switchAndReply(sessionId, content, { stopCurrent });
    pendingFilePushesRef.current = [];
    currentSessionIdRef.current = sessionId;
    viewingHistorySessionRef.current = false;
    setCurrentSessionId(sessionId);
    setViewingHistorySession(false);
    // When content was sent with the switch, timeline will update via WS events.
    // Still reload history for empty switches so the pane shows prior messages.
    if (content) return;
    try {
      await loadSessionTimelineFast(sessionId, { softRefresh: true });
      const meta = getSessionMeta(agentId, sessionId);
      if (meta?.projectPath?.trim()) setAgentCwd(meta.projectPath.trim());
      else if (defaultCwd) setAgentCwd(defaultCwd);
    } catch (err: any) {
      console.error('[AIChatPage] Failed to reload session after switch:', err);
    }
  };

  /** Prepare UI/WS for sending into a session without aborting another pane's turn. */
  const prepareSessionForSend = async (
    sessionId: string,
    opts?: { stay?: boolean },
  ) => {
    viewingHistorySessionRef.current = false;
    setViewingHistorySession(false);

    if (sessionId === currentSessionIdRef.current) {
      // Still ensure the focused solo timeline matches this sid's live bucket
      // (tab switch may have left timeline state on another session's entries).
      const liveSame = liveTimelinesBySessionRef.current[sessionId];
      if (Array.isArray(liveSame) && liveSame.length > 0) {
        setTimelineState(liveSame);
        setShellStreams(rebuildShellStreamsFromTimeline(liveSame));
      }
      wsServiceRef.current?.setActiveSession(sessionId);
      return;
    }

    const liveBucket = liveTimelinesBySessionRef.current[sessionId];
    const hasLiveContent = Array.isArray(liveBucket) && liveBucket.length > 0;

    // stay=true (scheduled-task exec / parallel pane follow-up): route by
    // session_id only. Do NOT steal the focused Agent Web session, and do NOT
    // reload-from-disk when a live bucket already exists — disk/cache lag behind
    // the WS-finalized assistant reply and would erase it before append.
    if (opts?.stay) {
      if (!hasLiveContent) {
        try {
          eventSidRef.current = sessionId;
          await loadSessionTimelineFast(sessionId, { allowNonCurrent: true });
          eventSidRef.current = '';
        } catch (err: any) {
          eventSidRef.current = '';
          console.error('[AIChatPage] Failed to prepare stay-session for send:', err);
        }
      }
      return;
    }

    // Focus locally for outbound routing metadata, but do NOT wipe other
    // panes' live timeline buckets when this sid already has live content.
    pendingFilePushesRef.current = [];
    currentSessionIdRef.current = sessionId;
    setCurrentSessionId(sessionId);
    wsServiceRef.current?.setActiveSession(sessionId);

    const meta = getSessionMeta(agentId, sessionId);
    if (meta?.projectPath?.trim()) setAgentCwd(meta.projectPath.trim());
    else if (defaultCwd) setAgentCwd(defaultCwd);

    if (hasLiveContent) {
      // Critical: adopt this session's live bucket into the focused solo
      // timeline. Without this, deliverMessage's setTimeline mirror appends
      // onto the previous session's entries → message appears in session A.
      setTimelineState(liveBucket);
      setShellStreams(rebuildShellStreamsFromTimeline(liveBucket));
      return;
    }

    try {
      eventSidRef.current = sessionId;
      await loadSessionTimelineFast(sessionId);
      eventSidRef.current = '';
    } catch (err: any) {
      eventSidRef.current = '';
      console.error('[AIChatPage] Failed to prepare session for send:', err);
    }
  };

  // ---- Workspace chrome (L1 / L2) ----
  // Restore only previously open L2 tabs from localStorage — never seed from
  // the full session list (that made every session reappear on each start).
  const refreshWsSnap = useCallback(() => {
    setWsSnap(loadWorkspaceStoreResolved(agentId, [agentProfile?.dir_name]));
  }, [agentId, agentProfile?.dir_name]);

  useEffect(() => {
    setWorkspaceStoreAliases(agentId, [
      agentProfile?.dir_name,
      agentProfile?.agent_id,
    ]);
    setWsSnap(loadWorkspaceStoreResolved(agentId, [agentProfile?.dir_name]));
    wsMigratedRef.current = false;
  }, [agentId, agentProfile?.dir_name, agentProfile?.agent_id]);

  // Persist workspace chrome + session↔project bindings on the agent host so
  // LAN / different origins (localhost vs 192.168.x.x) share the same state.
  useEffect(() => {
    if (!agentId) return;
    const serverName = (agentProfile?.dir_name || agentId).trim();
    setAgentWebUiSyncTarget(agentId, serverName, [
      agentProfile?.dir_name,
      agentProfile?.agent_id,
    ]);
    const unbind = bindAgentWebUiSyncPush();
    let cancelled = false;
    void (async () => {
      const applied = await pullAgentWebUiState();
      if (cancelled) return;
      if (applied) {
        refreshWsSnap();
        requestSessionListRefresh(agentId);
      } else {
        // Seed server from this browser if it already has local chrome.
        schedulePushAgentWebUiState(200);
      }
    })();
    return () => {
      cancelled = true;
      unbind();
    };
  }, [agentId, agentProfile?.dir_name, agentProfile?.agent_id, refreshWsSnap]);

  useEffect(() => {
    const onCh = (e: Event) => {
      const detail = (e as CustomEvent).detail;
      if (detail?.agentId && detail.agentId !== agentId) return;
      refreshWsSnap();
    };
    window.addEventListener(WORKSPACES_CHANGED_EVENT, onCh);
    return () => window.removeEventListener(WORKSPACES_CHANGED_EVENT, onCh);
  }, [agentId, refreshWsSnap]);

  useEffect(() => {
    if (!agentId) return;
    const def = (defaultCwd || agentCwd || '').trim();
    migrateProjectPathsToWorkspaces(agentId, def || null);
    if (def) ensureActiveWorkspaceFromRoot(agentId, def);
    wsMigratedRef.current = true;
    refreshWsSnap();
  }, [agentId, defaultCwd, agentCwd, refreshWsSnap]);

  const activeWorkspace = useMemo(() => {
    const id = wsSnap.chrome.activeWorkspaceId;
    if (!id) return null;
    return wsSnap.workspaces.find((w) => w.id === id) || null;
  }, [wsSnap]);

  // ── 本地 / Worktree 模式切换（仅草稿会话可切）────────────────────────────
  // 页面拥有 agentCwd：切模式 = 准备 worktree（每个目录稳定复用同一个）+ 把
  // 工作目录绑过去。首条消息发送时 send 流程用 agentCwd 锁定会话 cwd，此后
  // 模式随会话固定，chip 转只读。
  const handleGitModeChange = useCallback(
    async (next: 'local' | 'worktree'): Promise<{ ok: boolean; error?: string }> => {
      const dirName = agentProfile?.dir_name;
      if (!dirName) return { ok: false, error: 'agent is not ready' };
      if (next === 'worktree') {
        const root = (agentCwd || defaultCwd || '').trim();
        if (!root) return { ok: false, error: 'no working directory' };
        try {
          const res = await gitAPI.prepareWorktree(dirName, root);
          if (!res?.ok || !res.worktree_path) {
            return { ok: false, error: res?.error || res?.code || 'worktree prepare failed' };
          }
          setPreWorktreeCwd(root);
          setAgentCwd(res.worktree_path);
          void adminAPI.setWorkingDirectory(dirName, res.worktree_path, currentSessionId || undefined).catch((err: any) => {
            console.error('[AIChatPage] Failed to rebind cwd to worktree:', err);
          });
          return { ok: true };
        } catch (err: any) {
          return { ok: false, error: (err as Error)?.message || 'worktree prepare failed' };
        }
      }
      const restore = (preWorktreeCwd || activeWorkspace?.rootPath || defaultCwd || '').trim();
      if (!restore) return { ok: false, error: 'no root to restore' };
      setPreWorktreeCwd(null);
      setAgentCwd(restore);
      void adminAPI.setWorkingDirectory(dirName, restore, currentSessionId || undefined).catch((err: any) => {
        console.error('[AIChatPage] Failed to restore cwd from worktree:', err);
      });
      return { ok: true };
    },
    [agentProfile?.dir_name, agentCwd, defaultCwd, preWorktreeCwd, activeWorkspace?.rootPath],
  );

  const workspaceLayout: SplitNode | null = useMemo(() => {
    if (!activeWorkspace) return null;
    return wsSnap.chrome.layoutByWorkspace?.[activeWorkspace.id] || null;
  }, [wsSnap, activeWorkspace]);

  // 防御性兜底：切换聚焦会话 / 布局变化时，把对应 bucket 同步为 solo
  // timeline 的数据源（主聊天区始终渲染 timeline state）。正常路径下
  // setTimeline 的 mirror 已保持同步，这里只处理极端的跨路径切换。
  useEffect(() => {
    if (activeWorkspace && workspaceLayout) return; // 分屏中 pane 各自消费 bucket
    const sid = currentSessionIdRef.current || '';
    const bucket = sid ? liveTimelinesBySessionRef.current[sid] : timelineRef.current;
    if (Array.isArray(bucket)) {
      setTimelineState(bucket);
      setShellStreams(rebuildShellStreamsFromTimeline(bucket));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceLayout, activeWorkspace, currentSessionId]);

  const focusedPaneId = wsSnap.chrome.focusedPaneId;
  focusedPaneIdRef.current = focusedPaneId;

  /** Which bottom-nav tab is lit: the focused pane's content-tab kind. */
  const mobileActiveTab: MobileTabId = useMemo(() => {
    if (activeWorkspace && agentId) {
      const tab = parseContentTabKey(getFocusedPaneTabs(agentId, activeWorkspace.id).activeKey);
      if (tab?.kind === 'tasks') return 'tasks';
      if (tab?.kind === 'scheduled-tasks') return 'scheduled';
    }
    return 'chat';
  }, [wsSnap, activeWorkspace, agentId]);

  /** Sidebar highlight: focused pane's active session tab (not backend session.current). */
  const sidebarSelectedSessionId = useMemo(() => {
    if (activeWorkspace && agentId) {
      const tabs = getFocusedPaneTabs(agentId, activeWorkspace.id);
      const tab = parseContentTabKey(tabs.activeKey);
      if (tab?.kind === 'session') return tab.id;
    }
    return currentSessionId;
  }, [wsSnap, activeWorkspace, agentId, currentSessionId]);

  useEffect(() => {
    viewedSessionIdRef.current = sidebarSelectedSessionId;
    if (!sidebarSelectedSessionId) return;
    setUnseenCompleteSessionIds((cur) =>
      cur.includes(sidebarSelectedSessionId)
        ? cur.filter((id) => id !== sidebarSelectedSessionId)
        : cur,
    );
  }, [sidebarSelectedSessionId]);

  /**
   * Phone: the session in the one visible tab IS the current session.
   *
   * After a desktop created a new chat (or the agent rotated its own
   * `current_session`), the phone restored its tab from the workspace store
   * while the page pointer still named the agent's last session. Every live
   * signal is keyed to that pointer — `isFocusedTurn` in the WS hook gates the
   * turn timer, the "thinking" status and the streaming reset on it — so a
   * 7-minute turn ran with no ticking tool-flow time and no red Stop button,
   * and the phone even showed it as *another* session's stream. Desktop is
   * untouched: it has real panes and its pointer is deliberately pinned to the
   * focused one.
   */
  useEffect(() => {
    if (!isCompactLayout) return;
    const sid = (sidebarSelectedSessionId || '').trim();
    if (!sid || sid === (currentSessionIdRef.current || '')) return;
    // A new chat clears the pointer before its tab exists; adopting the tab we
    // are leaving would drag the pointer back and strand the new session.
    if (newSessionPendingRef.current) return;
    currentSessionIdRef.current = sid;
    viewingHistorySessionRef.current = false;
    setViewingHistorySession(false);
    wsServiceRef.current?.setActiveSession(sid);
    setCurrentSessionId(sid);
  }, [isCompactLayout, sidebarSelectedSessionId]);

  // Ensure project files panel is open when a workspace is active (desktop only).
  // On compact/mobile, both rails overlay — auto-opening would hide the chat.
  useEffect(() => {
    if (!activeWorkspace || isCompactLayout) return;
    try {
      const raw = localStorage.getItem('opensquad.filesPanel.open');
      if (raw === null) {
        setFilesPanelOpen(true);
      }
    } catch {
      setFilesPanelOpen(true);
    }
  }, [activeWorkspace?.id, isCompactLayout]);

  // Narrow drawers are temporary. Start with desktop defaults even on a phone-first load.
  const desktopRails = useRef<{ sessions: boolean; files: boolean } | null>(
    isCompactLayout ? { sessions: true, files: initialDesktopFilesOpen } : null,
  );
  useEffect(() => {
    if (isCompactLayout) {
      if (!desktopRails.current) {
        desktopRails.current = { sessions: sessionSidebarOpen, files: filesPanelOpen };
      }
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    } else if (desktopRails.current) {
      setSessionSidebarOpen(desktopRails.current.sessions);
      setFilesPanelOpen(desktopRails.current.files);
      desktopRails.current = null;
    }
  }, [isCompactLayout]);

  useEffect(() => {
    if (!activeWorkspace || !agentId) return;
    const path = activeWorkspace.rootPath;
    setAgentCwd((prev) => (pathsEqual(prev || '', path) ? prev : path));
    // Wait for profile — agentId alone may not match the on-disk agent directory.
    const dirName = agentProfile?.dir_name;
    if (!dirName || !path) return;
    // Scope the value to the session that is asking. Without the id the write lands in the shared
    // agent-level file, which every pane reads — so switching a workspace re-rooted the others, and
    // a question asked in one project was answered against another's directory. Both ends already
    // accept a session id; this call was the half that did not send one.
    void adminAPI.setWorkingDirectory(dirName, path, currentSessionId || undefined)
      .then(() => {
        setWorkspaceWarning((prev) => (prev.startsWith('工作目录未生效') ? '' : prev));
      })
      .catch((err: any) => {
        // Do not swallow this: the launcher rejects a directory it cannot see, so
        // the agent keeps its previous cwd and answers about the wrong project.
        console.error('[AIChatPage] Failed to set cwd for workspace:', err);
        setWorkspaceWarning(`工作目录未生效：${path}（${err?.message || err}）`);
      });
  }, [activeWorkspace?.id, activeWorkspace?.rootPath, agentId, agentProfile?.dir_name, currentSessionId]);

  useEffect(() => {
    if (!currentSessionId || !activeWorkspace) return;
    if (!pendingOpenSessionTabRef.current) return;
    pendingOpenSessionTabRef.current = false;
    // A session belongs to exactly one workspace, and its tab has to live in
    // that workspace's layout. Filing it under whichever tab happens to be
    // active leaves the workspace it actually works in unopened — visible in
    // the `+` menu, absent from the tab strip (and its sessions filtered out of
    // the sidebar). Bring the owner forward first.
    const ownerId =
      resolveSessionWorkspaceId(
        wsSnap.workspaces,
        getSessionMeta(agentId, currentSessionId),
      ) || activeWorkspace.id;
    const sameWorkspace = ownerId === activeWorkspace.id;
    if (!sameWorkspace) openWorkspaceTab(agentId, ownerId);
    // A pane id from the workspace we are leaving does not resolve in the new
    // layout — let openContentTab pick that workspace's own focused pane.
    const targetPane = sameWorkspace
      ? (pendingTargetPaneIdRef.current || focusedPaneId || null)
      : null;
    pendingTargetPaneIdRef.current = null;
    openContentTab(
      agentId,
      ownerId,
      { kind: 'session', id: currentSessionId },
      targetPane,
    );
    pinComposerLanding(currentSessionId);
    if (targetPane) setFocusedPane(agentId, targetPane);
    refreshWsSnap();
  }, [
    currentSessionId,
    activeWorkspace?.id,
    agentId,
    wsSnap.workspaces,
    refreshWsSnap,
    focusedPaneId,
    pinComposerLanding,
  ]);

  useEffect(() => {
    if (!sessionTitleUpdate) return;
    setTabSessionTitles((prev) => ({
      ...prev,
      [sessionTitleUpdate.id]: sessionTitleUpdate.title,
    }));
  }, [sessionTitleUpdate]);

  /** Keep L2 tab labels in sync with sidebar session titles (not truncated session ids). */
  const handleSessionsChange = useCallback((
    sessions: Array<{ id: string; title?: string }>,
    complete: boolean = true,
  ) => {
    setTabSessionTitles((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const s of sessions) {
        const title = (s.title || '').trim();
        if (!title || title === s.id) continue;
        if (next[s.id] !== title) {
          next[s.id] = title;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    // Prune L2 tabs for deleted sessions — never open the whole list as tabs.
    // Protect agent-current / focused sid: new sessions often appear as L2 tabs
    // before the HTTP list includes them; pruning flipped the active tab away
    // and docked the empty composer while the user was still typing.
    const ids = sessions.map((s) => s.id).filter(Boolean);
    if (complete !== false && agentId && ids.length > 0) {
      const protect = new Set(ids);
      const cur = currentSessionIdRef.current;
      const agentCur = agentCurrentSessionIdRef.current;
      if (cur) protect.add(cur);
      if (agentCur) protect.add(agentCur);
      const pruned = pruneGoneSessionTabs(agentId, protect);
      setWsSnap(pruned);
    }
    // Prefetch recent session first pages into timeline cache (idle).
    if (!agentId || !sessions.length) return;
    const current = currentSessionIdRef.current;
    const toPrefetch = sessions
      .map((s) => s.id)
      .filter((id) => id && id !== current && !getCachedSessionTimelineMeta(agentId, id))
      .slice(0, 3);
    if (toPrefetch.length === 0) return;
    const run = () => {
      for (const sid of toPrefetch) {
        void (async () => {
          try {
            if (getCachedSessionTimelineMeta(agentId, sid)) return;
            const resp = await agentSessionAPI.getSessionHistoryPaged(
              agentId,
              sid,
              0,
              SESSION_HISTORY_PAGE_SIZE,
            );
            const session = resp.session;
            if (!session) return;
            const messages = session.messages || [];
            const entries = buildTimelineFromSession(
              messages,
              session.events || [],
              session.archived_messages,
              session.archived_events,
            );
            putCachedSessionTimeline(agentId, sid, entries, {
              complete: !(session.has_more ?? false),
              messageCount: messages.length,
              totalMessages: session.total_messages,
            });
          } catch {
            /* ignore prefetch errors */
          }
        })();
      }
    };
    if (typeof window !== 'undefined' && 'requestIdleCallback' in window) {
      (window as Window & { requestIdleCallback: (cb: () => void) => number }).requestIdleCallback(run);
    } else {
      // `window` is narrowed to undefined in this branch — use the global timer.
      setTimeout(run, 400);
    }
  }, [agentId]);

  // Also refresh titles when workspace/agent changes (sidebar may be closed).
  useEffect(() => {
    if (!agentId) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await agentSessionAPI.getSessionList(agentId);
        if (cancelled) return;
        handleSessionsChange(resp.sessions || [], !resp.has_more);
      } catch {
        /* ignore */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [agentId, activeWorkspace?.id, handleSessionsChange]);

  const handleSelectWorkspace = (id: string) => {
    openWorkspaceTab(agentId, id);
    refreshWsSnap();
    const snap = loadWorkspaceStore(agentId);
    const ws = snap.workspaces.find((w) => w.id === id);
    if (ws) {
      setAgentCwd(ws.rootPath);
      pendingProjectPathRef.current = ws.rootPath;
    }
    // Session tabs load via SessionChatPane; do not call handleViewSession
    // (avoids global「加载会话中」and remounting the live chatSlot).
  };

  const handleOpenExistingWorkspace = async (rootPath: string) => {
    const path = (rootPath || '').trim();
    if (!path) return;
    // Register only a folder the launcher can actually see. Registering one it
    // cannot used to succeed here and fail later and quieter: the tab opened,
    // the panel answered "Root not found", and the cwd write was rejected, so
    // the agent kept running in its previous project. Only an explicit "gone"
    // answer refuses — an inconclusive probe (launcher briefly unreachable)
    // must not block the user.
    if ((await probeProjectRoot(fsAgentName, path)) === false) {
      setWorkspaceWarning(`目录不存在，无法作为工作区打开：${path}`);
      return;
    }
    setWorkspaceWarning('');
    const ws = ensureWorkspace(agentId, path);
    openWorkspaceTab(agentId, ws.id);
    refreshWsSnap();
    setAgentCwd(ws.rootPath);
    pendingProjectPathRef.current = ws.rootPath;
  };

  const handleCreateWorkspace = async (name: string, rootPath: string) => {
    const path = (rootPath || '').trim();
    if (!path) return;
    if ((await probeProjectRoot(fsAgentName, path)) === false) {
      setWorkspaceWarning(`目录不存在，无法创建工作区：${path}`);
      return;
    }
    setWorkspaceWarning('');
    const ws = ensureWorkspace(agentId, path, name);
    openWorkspaceTab(agentId, ws.id);
    refreshWsSnap();
    setAgentCwd(ws.rootPath);
    pendingProjectPathRef.current = ws.rootPath;
    setCreateWorkspaceOpen(false);
  };

  const handleConfirmCloseWorkspace = () => {
    if (!closeWorkspaceTarget) return;
    closeWorkspaceTab(agentId, closeWorkspaceTarget.id);
    refreshWsSnap();
    setCloseWorkspaceTarget(null);
  };

  const handleOpenFileInTab = (relPath: string) => {
    if (!activeWorkspace) return;
    const p = (relPath || '').replace(/\\/g, '/');
    if (!p) return;
    const agentDir = agentProfile?.dir_name || agentId;
    const root = activeWorkspace.rootPath;
    const wsId = activeWorkspace.id;
    // Always open into the anchored (focused) pane — never touch other panes
    const pane = focusedPaneId;
    const openNow = () => {
      openContentTab(agentId, wsId, { kind: 'file', id: p }, pane);
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
      // Mobile: close the files drawer so the center editor is visible.
      if (isCompactLayout) {
        setFilesPanelOpen(false);
        setSessionSidebarOpen(false);
      }
    };
    // Cache hit → open instantly. Miss → await prefetch so the keep-alive
    // editor mounts with content (no spinner flash on first paint).
    if (getWorkspaceFileCache(agentDir, root, p)) {
      openNow();
      return;
    }
    void (async () => {
      await prefetchWorkspaceFile(agentDir, root, p);
      openNow();
    })();
  };

  const handleContentTabSelect = (tab: ContentTab, paneId?: string) => {
    if (!activeWorkspace) return;
    const pid = paneId || focusedPaneId;
    setActiveContentTab(agentId, activeWorkspace.id, tab, pid);
    if (pid) setFocusedPane(agentId, pid);
    refreshWsSnap();
    // Session tabs: SessionChatPane loads history in-pane. Calling
    // handleViewSession here forced global isLoadingSession + dual fetch.
  };

  const handleContentTabClose = (tab: ContentTab, paneId?: string) => {
    if (!activeWorkspace) return;
    if (tab.kind === 'file' && fileDirtyMap[tab.id]) {
      if (!confirmDiscardFileDirty(true)) return;
    }
    closeContentTab(agentId, activeWorkspace.id, tab, paneId || focusedPaneId);
    refreshWsSnap();
    if (tab.kind === 'file') {
      setFileDirtyMap((prev) => {
        const next = { ...prev };
        delete next[tab.id];
        return next;
      });
    }
  };

  const handleContentTabReorder = (from: ContentTab, to: ContentTab, paneId?: string) => {
    if (!activeWorkspace) return;
    reorderContentTabs(
      agentId,
      activeWorkspace.id,
      contentTabKey(from),
      contentTabKey(to),
      paneId || focusedPaneId,
    );
    refreshWsSnap();
  };

  /** Open / continue a session in the currently anchored pane only. */
  const handleSidebarViewSession = (sessionId: string) => {
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    // The session's own workspace owns the tab (see resolveSessionWorkspaceId):
    // a sidebar click must reveal the project the session works in, not file it
    // under whichever workspace happens to be active.
    const ownerId = resolveSessionWorkspaceId(
      wsSnap.workspaces,
      getSessionMeta(agentId, sessionId),
    );
    const wsId = ownerId || activeWorkspace?.id || null;
    if (wsId) {
      const sameWorkspace = wsId === activeWorkspace?.id;
      if (!sameWorkspace) openWorkspaceTab(agentId, wsId);
      // A pane id from the workspace we are leaving does not resolve in the new
      // layout — let openContentTab pick that workspace's own focused pane.
      const pane = sameWorkspace ? focusedPaneId : null;
      openContentTab(
        agentId,
        wsId,
        { kind: 'session', id: sessionId },
        pane,
      );
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
      // History loads in SessionChatPane; send path uses prepareSessionForSend.
      return;
    }
    // No workspace chrome — fall back to legacy full-pane session load.
    void handleViewSession(sessionId);
  };

  const handleNewSessionInWorkspace = (projectPath?: string) => {
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    // Anchor the new session to the workspace the operator is looking at — the same value the
    // composer shows beneath them, since agentCwd follows the workspace — and only fall back to the
    // chrome's active workspace. Those two can differ: a session started while viewing raven came
    // up running in the agent's own directory, because the chrome's active workspace was another
    // one and the empty path was taken to mean "the agent's default".
    const path = (projectPath || agentCwd || defaultCwd || activeWorkspace?.rootPath || '').trim();
    // Sidebar / global new-session → anchored pane
    if (!pendingTargetPaneIdRef.current && focusedPaneId) {
      pendingTargetPaneIdRef.current = focusedPaneId;
    }
    pendingOpenSessionTabRef.current = true;
    handleNewSession(path || undefined);
  };

  const handleSplitPane = (paneId: string, direction: SplitDirection) => {
    if (!activeWorkspace) {
      console.warn('[AIChatPage] split ignored: no active workspace');
      return;
    }
    const layout = workspaceLayout;
    const applied = layout
      ? applySplitToLayout(layout, paneId, direction, focusedPaneId)
      : null;
    let newLeafId: string | null = null;
    if (applied) {
      commitWorkspaceLayout(
        agentId,
        activeWorkspace.id,
        applied.tree,
        applied.newLeafId,
      );
      newLeafId = applied.newLeafId;
    } else {
      const result = splitPane(agentId, activeWorkspace.id, paneId, direction);
      if (!result) {
        console.warn('[AIChatPage] split failed', {
          paneId,
          direction,
          ws: activeWorkspace.id,
          leafIds: layout ? collectLeaves(layout).map((l) => l.id) : [],
          focusedPaneId,
        });
        return;
      }
      newLeafId = result.newLeafId;
    }
    refreshWsSnap();
    // New leaf is anchored and gets a fresh session (other panes untouched)
    pendingTargetPaneIdRef.current = newLeafId;
    pendingOpenSessionTabRef.current = true;
    handleNewSession(activeWorkspace.rootPath || undefined);
  };

  const handleCloseAllInPane = (paneId: string) => {
    if (!activeWorkspace) return;
    if (!window.confirm('关闭该窗格内全部标签？本地会话与文件不会删除。')) return;
    closeAllTabsInPane(agentId, activeWorkspace.id, paneId);
    setFocusedPane(agentId, paneId);
    refreshWsSnap();
    pendingTargetPaneIdRef.current = paneId;
    pendingOpenSessionTabRef.current = true;
    handleNewSession(activeWorkspace.rootPath || undefined);
  };

  const handleClosePane = (paneId: string) => {
    if (!activeWorkspace) return;
    closePane(agentId, activeWorkspace.id, paneId);
    refreshWsSnap();
  };

  const handleResizeSplit = (splitId: string, ratio: number) => {
    if (!activeWorkspace) return;
    resizeSplit(agentId, activeWorkspace.id, splitId, ratio);
    refreshWsSnap();
  };

  const handlePaneComposerSend = async (
    paneId: string,
    sessionId: string,
    payload: ComposerSendPayload,
    opts?: { stay?: boolean },
  ) => {
    if (!activeWorkspace) return;
    // A user send consumes the agent's follow-up offer (see
    // `consumeFollowupOffer`), whether the message goes out now or is parked.
    consumeFollowupOffer();
    // First real send leaves the centered new-session landing and promotes
    // the draft into the sidebar session list.
    unpinComposerLanding(sessionId);
    requestSessionListRefresh(agentId, sessionId);
    setFocusedPane(agentId, paneId);
    if (!opts?.stay) {
      // Same owner rule as every other session-tab site: a send in a session
      // whose workspace is not the active one must not file the tab under the
      // active workspace (see resolveSessionWorkspaceId).
      const ownerId =
        resolveSessionWorkspaceId(wsSnap.workspaces, getSessionMeta(agentId, sessionId))
        || activeWorkspace.id;
      const sameWorkspace = ownerId === activeWorkspace.id;
      if (!sameWorkspace) openWorkspaceTab(agentId, ownerId);
      openContentTab(
        agentId,
        ownerId,
        { kind: 'session', id: sessionId },
        sameWorkspace ? paneId : null,
      );
      refreshWsSnap();
    }

    if (autoSpeechEnabledRef.current) {
      unlockAutoTtsAudio();
    }

    const shouldQueue =
      isSessionBusy(sessionId) ||
      isOutboundPending(sessionId) ||
      pendingMessagesRef.current.some((m) => m.sessionId === sessionId);

    if (shouldQueue) {
      // Always park visually when this session is busy / already queued.
      // Do not mid-turn deliverMessage — that puts the bubble in the timeline
      // and makes continuous sends look "already sent" instead of 待发送.
      const snapshot: PendingMessage = {
        id: genUID(),
        text: payload.text,
        images: [...payload.images],
        attachments: payload.attachments.map((a) => ({ ...a })) as UploadedFile[],
        fileAtts: payload.attachments
          .filter((a) => !a.is_image)
          .map((a) => {
            const isVoice = a.type === 'voice' || a.type === 'audio' || !!a.is_audio;
            return {
              name: a.original_name,
              size: _formatFileSize(a.size),
              path: a.path,
              url: a.url,
              type: a.is_video && !isVoice ? 'video' : isVoice ? (a.type === 'voice' ? 'voice' : 'audio') : 'file',
              duration: typeof a.duration === 'number' ? a.duration : undefined,
            };
          }) as FileAttachment[],
        skillDir: payload.skillDir,
        skillName: payload.skillName,
        quotes: payload.quotes,
        sessionId,
        paneId,
      };
      if (!setPendingMessages(prev => [...prev, snapshot])) return false;
      return;
    }

    // Other sessions may be busy — still send immediately (true parallel).
    await prepareSessionForSend(sessionId, { stay: opts?.stay });
    armOutboundTurnPending(sessionId);
    // stay / cross-session: do not salvage focused-pane stream text into the
    // target sid (and vice versa) — follow-up must only APPEND on that sid.
    const sameFocused = sessionId === (currentSessionIdRef.current || '');
    const sent = deliverMessage(
      {
        text: payload.text,
        images: payload.images,
        attachments: payload.attachments as UploadedFile[],
        skillDir: payload.skillDir,
        skillName: payload.skillName,
        quotes: payload.quotes,
        sessionId,
      },
      { clearInputState: false, salvageStream: sameFocused && !opts?.stay },
    );
    if (!sent) return false;
  };

  const resolveTokenStatsForSession = (sessionId: string | null | undefined) => {
    const sid = (sessionId || '').trim();
    const ws = (sid && tokenStatsBySession[sid]) || agentTokenStats;
    const live = sid ? pickSessionLiveTimeline(liveTimelinesBySession, sid) : null;
    const fromLive = live != null && live.length > 0 ? live : null;
    const cached = sid && !fromLive ? getCachedSessionTimeline(agentId, sid) : null;
    const raw = fromLive
      || cached
      || (sid && sid === currentSessionId ? timeline : []);
    return mergeSessionTokenStats(ws, flattenArchivedSections(raw || []));
  };

  const makePaneHandlers = (paneId: string): PaneShellHandlers => {
    /** Centered landing until this session has real chat (not draft typing / lifecycle noise). */
    const isSessionComposerLanding = (sessionId: string): boolean => {
      if (!sessionId) return false;
      // New Chat: keep centered until first send, regardless of timeline noise.
      if (composerLandingSessionsRef.current.has(sessionId)) return true;
      // Refresh / reconnect: empty timeline before hydrate must NOT look like New Chat.
      if (!sessionBootstrapped || isLoadingSession) return false;
      if (isStreamingBySession[sessionId]) return false;
      if (sessionId === currentSessionId && isStreaming) return false;
      const hasBucket = Object.prototype.hasOwnProperty.call(liveTimelinesBySession, sessionId);
      const cached = !hasBucket && sessionId !== currentSessionId
        ? getCachedSessionTimeline(agentId, sessionId)
        : null;
      const entries = hasBucket
        ? (liveTimelinesBySession[sessionId] || [])
        : sessionId === currentSessionId
          ? timeline
          : (cached || []);
      // No local knowledge yet → loading / unknown, not landing.
      if (!hasBucket && sessionId !== currentSessionId && !cached) return false;
      return !timelineHasVisibleChatContent(flattenArchivedSections(entries));
    };
    const isSessionPaneLoading = (sessionId: string): boolean => {
      if (!sessionId) return false;
      if (composerLandingSessionsRef.current.has(sessionId)) return false;
      // Only the very first agent bootstrap may show a full-pane overlay.
      // Session tab switches must stay cache-first (SessionChatPane) — never
      // block on isLoadingSession flaps / soft reconnect hydrates.
      if (!sessionBootstrapped && (!currentSessionId || sessionId === currentSessionId)) {
        return true;
      }
      return false;
    };
    const renderPendingFor = (sessionId: string): React.ReactNode => {
      const queue = pendingMessages.filter((m) => m.sessionId === sessionId);
      if (queue.length === 0) return null;
      // 排队与已注入是两种状态，提示必须跟着真实状态走 —— 恒说"已引导注入"会让
      // 只排队（本轮结束才发）的条目看起来已经进了模型上下文。
      const steeredCount = queue.filter((m) => m.steered).length;
      const queuedCount = queue.length - steeredCount;
      return (
        <div className="rounded-lg border border-border/50 bg-transparent overflow-hidden">
          <div className="flex items-center gap-2 px-2.5 py-1.5 border-b border-border/40 bg-transparent">
            <Clock size={11} className="text-primary flex-shrink-0" />
            <span className="text-[11px] text-textMain font-semibold">
              {t('aiChat.pendingCount', { count: queue.length })}
            </span>
            <span className="text-[10px] text-textMuted">
              {queuedCount > 0
                ? `· ${t('aiChat.pendingQueueHint', { count: queuedCount })}`
                : `· ↗ ${t('aiChat.pendingSteerHint')}`}
            </span>
            <div className="flex-1" />
            <button
              type="button"
              onClick={() => handleSendNextPending(sessionId)}
              className="flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium text-primary hover:bg-primary/10 transition-colors"
              title={t('aiChat.sendNext')}
            >
              <Zap size={10} />
              {t('aiChat.sendNext')}
            </button>
            <button
              type="button"
              onClick={() => handleCancelAllPending(sessionId)}
              className="flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium text-textMuted hover:bg-primary/10 transition-colors"
              title={t('aiChat.pendingClearAll')}
            >
              <X size={10} />
              {t('aiChat.pendingClearAll')}
            </button>
            <button
              type="button"
              onClick={() => setPendingCollapsed((c) => !c)}
              className="flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-medium text-textMuted hover:bg-primary/10 transition-colors"
              title={pendingCollapsed ? t('aiChat.pendingExpand') : t('aiChat.pendingCollapse')}
            >
              {pendingCollapsed ? '▴' : '▾'}
            </button>
          </div>
          {!pendingCollapsed && (
            <div className="max-h-[200px] overflow-y-auto">
              {queue.map((pm, idx) => {
                const imgCount = pm.images.length;
                const fileCount = pm.fileAtts.length;
                // A queued machine message (form submission / reminder / group)
                // reads as its notice label, not as raw marker + JSON.
                const pmNotice = parseMachineUserMessage(pm.text).notice;
                const preview = pmNotice
                  ? [t(`aiChat.machineNotice.${machineNoticeLabelKey(pmNotice)}`, {
                    defaultValue: machineNoticeLabelKey(pmNotice),
                  }), machineNoticeSummary(pmNotice)].filter(Boolean).join(' · ')
                  : (pm.text || '').replace(/\s+/g, ' ').trim();
                return (
                  <div
                    key={pm.id}
                    className="group flex items-center gap-2 px-2.5 py-1.5 border-b border-border/30 last:border-b-0 hover:bg-primary/10 transition-colors"
                  >
                    <span className="flex-shrink-0 text-[10px] font-mono text-textMuted min-w-[28px]">
                      {t('aiChat.pendingQueuePosition', { index: idx + 1 })}
                    </span>
                    <div className="flex-1 min-w-0 flex items-center gap-2">
                      {pm.delivery && <span role="status" className="shrink-0 text-xs text-primary">
                        {pm.delivery === 'sending' ? t('aiChat.receiptWaiting') : t('aiChat.deliveryUnknown')}
                      </span>}
                      {preview ? (
                        <span className="truncate text-[12px] text-textMain">{preview}</span>
                      ) : (
                        <span className="text-[12px] italic text-textMuted">
                          {imgCount > 0 || fileCount > 0
                            ? t('aiChat.pendingAttachments', { images: imgCount, files: fileCount })
                            : t('aiChat.pendingLabel')}
                        </span>
                      )}
                      {(imgCount > 0 || fileCount > 0) && preview && (
                        <span className="flex-shrink-0 text-[10px] text-textMuted whitespace-nowrap">
                          {t('aiChat.pendingAttachments', { images: imgCount, files: fileCount })}
                        </span>
                      )}
                    </div>
                    <div className="flex-shrink-0 flex items-center gap-0.5 opacity-60 group-hover:opacity-100 transition-opacity">
                      {/* 已注入的条目没有"再插话"可言 —— 按钮会是一个点了没反应的摆设 */}
                      {!pm.steered && pm.delivery !== 'sending' && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleSteerPending(pm);
                          }}
                          className="p-1 rounded text-primary hover:bg-primary/10 transition-colors"
                          title={t('aiChat.steerHint')}
                        >
                          <Reply size={12} />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => handleEditPending(pm.id)}
                        className="p-1 rounded text-textMuted hover:bg-primary/10 hover:text-textMain transition-colors"
                        title={t('aiChat.editPending')}
                      >
                        <Pencil size={12} />
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDeletePending(pm.id)}
                        className="p-1 rounded text-textMuted hover:bg-primary/10 hover:text-textMain transition-colors"
                        title={t('aiChat.deletePending')}
                      >
                        <Trash2 size={12} />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      );
    };

    return {
    onSelectTab: (tab) => handleContentTabSelect(tab, paneId),
    onCloseTab: (tab) => handleContentTabClose(tab, paneId),
    onReorderTabs: (from, to) => handleContentTabReorder(from, to, paneId),
    onNewSession: () => {
      // New session only in this pane — other panes keep their tabs
      setFocusedPane(agentId, paneId);
      pendingTargetPaneIdRef.current = paneId;
      pendingOpenSessionTabRef.current = true;
      refreshWsSnap();
      handleNewSession(activeWorkspace?.rootPath || undefined);
    },
    onSplitRow: () => handleSplitPane(paneId, 'row'),
    onSplitCol: () => handleSplitPane(paneId, 'col'),
    onCloseAll: () => handleCloseAllInPane(paneId),
    onClosePane: () => handleClosePane(paneId),
    // The pane's welcome rows (and the shortcuts above): terminal and browser open a tab in
    // THIS pane; 更改 / 文件 open the right-hand rail on the matching tab.
    onOpenChanges: () => openPaneView('changes'),
    onOpenFiles: () => openPaneView('files'),
    onOpenTerminal: () => openPaneView('terminal'),
    onOpenBrowser: () => openPaneView('browser'),
    onFocus: () => {
      // Click = only change the anchor (focusedPaneId). Do NOT switch the global
      // live session — that remounted chatSlot/history and made sibling panes'
      // conversation content jump (see split-pane focus bug).
      if (focusedPaneId !== paneId) {
        setFocusedPane(agentId, paneId);
        refreshWsSnap();
      }
    },
    getSessionLiveTimeline: (sessionId: string) => {
      // Only this sid's live bucket — never borrow currentSessionId / global
      // timeline (that still holds another chat after a parallel spawn).
      // Missing bucket → null so ExecWorkflowView hydrates that sid from disk.
      const live = pickSessionLiveTimeline(liveTimelinesBySession, sessionId);
      return live != null ? flattenArchivedSections(live) : null;
    },
    getSessionTokenStats: (sessionId: string) =>
      resolveTokenStatsForSession(sessionId),
    isSessionBusy: (sessionId: string) => isSessionBusy(sessionId),
    sendToSessionStay: async (sessionId, payload) => {
      await handlePaneComposerSend(paneId, sessionId, payload, { stay: true });
    },
    stopSession: (sessionId: string) => handleStop(sessionId),
    renderSessionPendingPanel: renderPendingFor,
    ensureSessionWatched: (sessionId: string) => {
      const sid = (sessionId || '').trim();
      if (!sid) return;
      try {
        const ws = wsServiceRef.current || getAiWsService(agentId);
        ws.watchSession?.(sid);
        // Open / focus a session tab → load that session's token % immediately.
        ws.requestTokenStats?.(sid);
      } catch {
        /* ignore */
      }
      // If scheduled-task exec view attaches before any WS event created a live
      // bucket, seed once so the pane is not empty until refresh.
      const hasBucket = Object.prototype.hasOwnProperty.call(
        liveTimelinesBySessionRef.current,
        sid,
      );
      if (hasBucket) {
        const existing = liveTimelinesBySessionRef.current[sid];
        if (Array.isArray(existing) && existing.length > 0) return;
      }
      // Instant paint from timeline cache (no network) — avoids「加载中」on
      // every session tab switch when the session was viewed recently.
      const cachedMeta = getCachedSessionTimelineMeta(agentId, sid);
      const cached = cachedMeta?.entries;
      if (cached && cached.length > 0) {
        // Seed the cursor too: a pane showing this (not necessarily current)
        // session mirrors this bucket, so its "load earlier" runs through
        // `loadMoreHistory(sid)` — which needs this session's own window.
        setPagingCursor(sid, {
          offset: cachedMeta.messageCount || cached.filter((e) => e.kind === 'message').length,
          anchor: cachedMeta.oldestMessageId || null,
        });
        setPaging(sid, { hasMore: !cachedMeta.complete });
        setLiveTimelinesBySession((prev) => {
          if (
            Object.prototype.hasOwnProperty.call(prev, sid)
            && (prev[sid]?.length || 0) > 0
          ) {
            return prev;
          }
          const out = { ...prev, [sid]: cached };
          liveTimelinesBySessionRef.current = out;
          return out;
        });
        return;
      }
      if (hasBucket) return;
      void (async () => {
        try {
          const resp = await agentSessionAPI.getSessionHistoryPaged(
            agentId,
            sid,
            0,
            SESSION_HISTORY_PAGE_SIZE,
          );
          if (
            Object.prototype.hasOwnProperty.call(liveTimelinesBySessionRef.current, sid)
            && (liveTimelinesBySessionRef.current[sid]?.length || 0) > 0
          ) {
            // Live WS / SessionChatPane already created a richer bucket — do not clobber.
            return;
          }
          const session = resp.session;
          const entries = buildTimelineFromSession(
            session?.messages || [],
            session?.events || [],
          );
          // Never seed an empty live bucket — [] still "has" a key and blocks
          // later fetch, and deliverMessage used to adopt that [] over the
          // optimistic user bubble on brand-new sessions.
          if (entries.length === 0) return;
          setLiveTimelinesBySession((prev) => {
            if (Object.prototype.hasOwnProperty.call(prev, sid) && (prev[sid]?.length || 0) > 0) {
              return prev;
            }
            const out = { ...prev, [sid]: entries };
            liveTimelinesBySessionRef.current = out;
            return out;
          });
          putCachedSessionTimeline(agentId, sid, entries, {
            complete: !(session?.has_more ?? false),
            messageCount: session?.messages?.length || 0,
            totalMessages: session?.total_messages,
            oldestMessageId: sessionMessageIdentity(session?.messages?.[0]) || undefined,
          });
          setPagingCursor(sid, {
            offset: session?.messages?.length || 0,
            anchor: sessionMessageIdentity(session?.messages?.[0]) || null,
          });
          setPaging(sid, { hasMore: session?.has_more ?? false });
        } catch (err: any) {
          console.warn('[AIChatPage] ensureSessionWatched hydrate failed:', err?.message || err);
        }
      })();
    },
    renderSessionChat: (sessionId: string) => {
      const hasLiveBucket = Object.prototype.hasOwnProperty.call(liveTimelinesBySession, sessionId);
      const live = hasLiveBucket ? liveTimelinesBySession[sessionId] : null;
      return (
        <SessionChatPane
          key={`session-chat-${paneId}-${sessionId}`}
          agentId={agentId}
          sessionId={sessionId}
          liveTimeline={live != null && live.length > 0 ? flattenArchivedSections(live) : null}
          expandLevel={workflowExpandLevel}
          columnClass={soloColumnClass}
          userName={currentUser?.name || undefined}
          agentName={agentProfile?.agent_name || undefined}
          canWithdraw={!changesBusy}
          onLoadEarlier={() => loadMoreHistory(sessionId)}
          loadEarlierEnabled={
            !!pagingBySid[sessionId]?.hasMore
            && !pagingBySid[sessionId]?.loading
          }
          onWithdrawUserMessage={(entryUid, message) =>
            requestWithdrawUserMessage(entryUid, message, sessionId)
          }
          onFocus={() => {
            if (focusedPaneId !== paneId) {
              setFocusedPane(agentId, paneId);
              refreshWsSnap();
            }
          }}
        />
      );
    },
    renderComposer: (sessionId: string) => (
      <AgentWebComposer
        key={`composer-${paneId}-${sessionId}`}
        sid={sessionId}
        ref={(api) => {
          if (api) {
            composerApiByPaneRef.current.set(paneId, api);
            if (sessionId) composerApiBySessionRef.current.set(sessionId, api);
          } else {
            composerApiByPaneRef.current.delete(paneId);
            if (sessionId) composerApiBySessionRef.current.delete(sessionId);
          }
        }}
        agentId={agentId}
        columnClass={soloColumnClass}
        draftText={getComposerDraft(sessionId)}
        onDraftChange={(t) => {
          setComposerDraft(sessionId, t);
        }}
        landing={isSessionComposerLanding(sessionId)}
        disabled={isLoadingSession || (!sessionBootstrapped && !composerLandingSessionsRef.current.has(sessionId)) || agentStarting}
        // Stop vs Send must follow THIS session, never the agent. `isSessionBusy('')`
        // falls back to the agent-wide flag — right for "should this send queue?",
        // wrong for the button: a brand-new chat showed a red Stop while another
        // session was running (and pressing it would have stopped *everything*).
        busy={
          isSessionRowBusy({
            sessionId,
            busySessionIds: busySessions,
            streamingSessionIds,
          })
          // A turn can be running in this session without ever appearing in
          // `busy_sessions` — started from a group message, the other device,
          // or a scheduled job. The rendered timeline is per-session evidence
          // that exists on every surface, so the Stop button no longer depends
          // on the agent's ~5s snapshot alone (reported 2026-10-31: a tool card
          // saying "STATUS Running…" with a Send arrow and no way to stop it).
          || (agentStatus !== 'disconnected'
            && timelineHasOpenTurn(
              flattenArchivedSections(liveTimelinesBySession[sessionId] || []),
            ))
        }
        terminalsPanel={
          runningShellJobs.length > 0 ? (
            <ShellTerminalsBar
              jobs={runningShellJobs}
              onStopJob={(job) => {
                if (job.jobId) {
                  wsServiceRef.current?.stopSessionJob(job.jobId, job.sessionId || sessionId);
                } else if (job.sessionId) {
                  // Sync/persistent shell call — no job_id; kill its shell session.
                  wsServiceRef.current?.stopSessionJob(undefined, sessionId, job.sessionId);
                }
              }}
            />
          ) : null
        }
        agentMode={agentModeBySession[sessionId] ?? agentMode}
        onModeChange={(mode) => {
          setAgentModeBySession((prev) => ({ ...prev, [sessionId]: mode }));
          wsServiceRef.current?.setAgentMode(mode, undefined, sessionId);
        }}
        approvalPanel={(() => {
          // 聊天模式不弹工程师审批卡（模式切换 / 选项）：那是 Work/Code 的交互。
          if (focusedPaneId !== paneId) return null;
          const pendingModes = modeApprovals.filter((a) => a.status === 'pending');
          const pendingOptions = optionsProposals.filter((p) => p.status === 'pending');
          if (pendingModes.length === 0 && pendingOptions.length === 0) {
            return null;
          }
          return (
            <>
              {pendingModes.map((req) => (
                <ModeSwitchApprovalCard
                  key={req.id}
                  request={req}
                  onApprove={(reqId, mode) => {
                    setModeApprovals((prev) =>
                      prev.map((a) => (a.id === reqId ? { ...a, status: 'approved' } : a)),
                    );
                    setAgentModeBySession((prev) => ({ ...prev, [sessionId]: mode }));
                    setAgentMode(mode);
                    wsServiceRef.current?.setAgentMode(mode, reqId, sessionId);
                  }}
                  onDeny={(reqId) => {
                    setModeApprovals((prev) =>
                      prev.map((a) => (a.id === reqId ? { ...a, status: 'denied' } : a)),
                    );
                    wsServiceRef.current?.denyModeSwitch(reqId);
                  }}
                />
              ))}
              {pendingOptions.map((proposal) => (
                <OptionsApprovalCard
                  key={proposal.id}
                  proposal={proposal}
                  onSubmit={(reqId, optionIds) => {
                    setOptionsProposals((prev) =>
                      prev.map((p) =>
                        p.id === reqId
                          ? {
                              ...p,
                              status: 'chosen',
                              chosen_option_id: optionIds[0],
                              chosen_option_ids: optionIds,
                            }
                          : p,
                      ),
                    );
                    wsServiceRef.current?.resolveProposedOptions(reqId, optionIds);
                  }}
                  onCustom={(reqId, answer) => {
                    setOptionsProposals((prev) =>
                      prev.map((p) =>
                        p.id === reqId ? { ...p, status: 'custom', custom_answer: answer } : p,
                      ),
                    );
                    wsServiceRef.current?.resolveProposedOptionsCustom(reqId, answer);
                  }}
                  onIgnore={(reqId) => {
                    setOptionsProposals((prev) =>
                      prev.map((p) => (p.id === reqId ? { ...p, status: 'ignored' } : p)),
                    );
                    wsServiceRef.current?.ignoreProposedOptions(reqId);
                  }}
                />
              ))}
            </>
          );
        })()}
        modelCards={modelCards}
        currentCardName={cardNameBySession[sessionId] ?? currentCardName}
        modelName={modelNameBySession[sessionId] ?? modelName ?? ''}
        fallbackLabel={agentProfile?.agent_name || agentId}
        switchingModel={!!switchingModelBySession[sessionId]}
        onRefreshModelCards={refreshModelCards}
        onSelectModel={(cardName) => {
          const prevCard = cardNameBySession[sessionId] ?? currentCardName;
          const prevModel = modelNameBySession[sessionId] ?? modelName ?? '';
          const cardMeta = modelCards.find((c) => c.name === cardName);
          const nextModel =
            (cardMeta && (cardMeta.title || cardMeta.model_name || cardMeta.name)) || cardName;
          modelSwitchRevertRef.current[sessionId] = {
            card: prevCard || null,
            model: String(prevModel || ''),
          };
          // Optimistic: update label immediately — never park on "Switching…".
          // Promote to agent-wide last pick so new/old chats share the same default.
          setCurrentCardName(cardName);
          setModelName(String(nextModel));
          setCardNameBySession((prev) => {
            const next: Record<string, string> = {};
            for (const k of Object.keys(prev)) next[k] = cardName;
            next[sessionId] = cardName;
            return next;
          });
          setModelNameBySession((prev) => {
            const next: Record<string, string> = {};
            for (const k of Object.keys(prev)) next[k] = String(nextModel);
            next[sessionId] = String(nextModel);
            return next;
          });
          setSwitchingModelBySession((prev) => ({ ...prev, [sessionId]: false }));
          saveLastModelPick(agentId, { card: cardName });
          console.info('[AIChatPage] switch_model', { sessionId, cardName });
          wsServiceRef.current?.switchModel(cardName, sessionId);
        }}
        reasoningEffort={reasoningBySession[sessionId] ?? reasoningEffort}
        onEffortChange={(effort) => {
          setReasoningEffort(effort);
          setReasoningBySession((prev) => {
            const next: Record<string, ReasoningEffort> = {};
            for (const k of Object.keys(prev)) next[k] = effort;
            next[sessionId] = effort;
            return next;
          });
          saveLastModelPick(agentId, { effort });
          wsServiceRef.current?.setReasoningEffort(effort, sessionId);
        }}
        cwd={agentCwd || defaultCwd}
        tokenStats={resolveTokenStatsForSession(sessionId)}
        onViewReport={() => {
          // 详情面板跟随「这个 composer 所属的会话」——tab 模式下它往往不是
          // currentSessionId（切 tab 不回写焦点会话），重启后更是停在启动会话。
          setContextViewerSessionId(sessionId);
          setShowContextViewer(true);
          // 非焦点会话可能还没有 per-session 统计；不请求的话
          // resolveTokenStatsForSession 会回退到 agentTokenStats——
          // 那是上一次活跃会话的数字，恰好复刻本 bug 的另一半。
          if (sessionId && sessionId !== currentSessionIdRef.current) {
            requestSessionTokenStats(sessionId);
          }
        }}
        onCompressContext={() => handleCompressContext(sessionId)}
        onExportContext={() => handleExportContext(sessionId)}
        compressing={isCompressingContext}
        compressDisabled={isLoadingSession || isCompressingContext}
        sessionChanges={
          isSolo && focusedPaneId === paneId && currentSessionId === sessionId
            ? sessionChanges
            : null
        }
        repoStatusBar={
          isSolo && focusedPaneId === paneId && currentSessionId === sessionId ? (
            <GitRepoBar
              agentId={agentId}
              cwd={agentCwd || defaultCwd || undefined}
              modeEditable={!isLoadingSession && !isStreaming && timeline.length === 0}
              onModeChange={handleGitModeChange}
            />
          ) : null
        }
        changesBusy={changesBusy}
        onOpenChanges={revealChangesPanel}
        onCommitPush={async () => {
          const root = projectRoot;
          const dirName = fsAgentName;
          setChangesBusy(true);
          try {
            if (dirName && root) {
              await adminAPI.commitSessionChanges(dirName, root).catch(() => {});
            }
            setSessionChanges({ additions: 0, deletions: 0, count: 0 });
            setFilesLiveChanges({
              nonce: Date.now(),
              additions: 0,
              deletions: 0,
              count: 0,
              files: [],
            });
            setFocusChangedNonce(Date.now());
            await handlePaneComposerSend(paneId, sessionId, {
              text: COMMIT_PUSH_MESSAGE,
              images: [],
              attachments: [],
            }, { stay: true });
          } catch (err) {
            console.warn('[SessionChanges] Commit & Push failed', err);
          } finally {
            setChangesBusy(false);
          }
        }}
        availableSkills={availableSkills}
        skillsLoading={skillsLoading}
        onOpenSkills={loadSkillsIfNeeded}
        onGoalAction={runGoalAction}
        autoSpeechEnabled={autoSpeechEnabled}
        onToggleAutoSpeech={toggleAutoSpeech}
        onActivate={() => {
          // Focus this pane only — do not switch global live session (avoids content jump).
          if (focusedPaneId !== paneId) {
            setFocusedPane(agentId, paneId);
            refreshWsSnap();
          }
        }}
        onSend={(payload) =>
          handlePaneComposerSend(paneId, sessionId, payload, { stay: true })
        }
        onStop={() => handleStop(sessionId)}
        voicePanelOpen={voicePanelOpen && focusedPaneId === paneId}
        voiceHost={focusedPaneId === paneId}
        onVoicePanelOpenChange={(open) => {
          if (focusedPaneId !== paneId) {
            setFocusedPane(agentId, paneId);
            refreshWsSnap();
          }
          setVoicePanelOpen(open);
        }}
        voiceRealtimeStatus={voiceRealtimeStatus}
        voiceRealtimeError={voiceRealtimeError}
        voiceTranscript={voiceTranscript}
        voiceBindings={voiceBindings}
        onVoiceBindingsChange={handleVoiceBindingsChange}
        onRealtimeStart={handleVoiceRealtimeStart}
        onRealtimeStop={handleVoiceRealtimeStop}
        onAudioChunk={handleVoiceAudioChunk}
        onMouthpieceUtterance={handleMouthpieceUtterance}
        onForceAskAgentChange={handleForceAskAgentChange}
        planPanel={
          sessionId === currentSessionId && effectivePlanSteps.length > 0 ? (
            <PlanBlock
              steps={effectivePlanSteps}
              defaultOpen={false}
              className="mb-0 border border-border/50 rounded-2xl overflow-hidden bg-bgLight"
            />
          ) : null
        }
        pendingPanel={renderPendingFor(sessionId)}
        statusHint={null}
      />
    ),
    isComposerLanding: isSessionComposerLanding,
    isSessionLoading: isSessionPaneLoading,
    sessionLoadingLabel: sessionLoadingLabel || t('aiChat.loadingSession'),
    onFileDirty: (relPath, dirty) => {
      setFileDirtyMap((prev) => {
        if (!!prev[relPath] === dirty) return prev;
        return { ...prev, [relPath]: dirty };
      });
    },
  };
  };

  const handleOpenSkills = () => {
    setLibraryView((cur) => {
      const next = cur === 'skills' ? null : 'skills';
      if (next) {
        setSessionSidebarOpen(true);
        if (isCompactLayout) setFilesPanelOpen(false);
      }
      return next;
    });
  };

  const handleOpenPlugins = () => {
    setLibraryView((cur) => {
      const next = cur === 'plugins' ? null : 'plugins';
      if (next) {
        setSessionSidebarOpen(true);
        if (isCompactLayout) setFilesPanelOpen(false);
      }
      return next;
    });
  };

  const handleOpenRoles = () => {
    setLibraryView((cur) => {
      const next = cur === 'roles' ? null : 'roles';
      if (next) {
        setSessionSidebarOpen(true);
        if (isCompactLayout) setFilesPanelOpen(false);
      }
      return next;
    });
  };

  const handleOpenStats = () => {
    setLibraryView((cur) => {
      const next = cur === 'stats' ? null : 'stats';
      if (next) {
        setSessionSidebarOpen(true);
        if (isCompactLayout) setFilesPanelOpen(false);
      }
      return next;
    });
  };

  const handleOpenScheduledTasks = () => {
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    if (!activeWorkspace) return;
    const pane = focusedPaneId;
    openContentTab(agentId, activeWorkspace.id, { kind: 'scheduled-tasks', id: 'scheduled-tasks' }, pane);
    if (pane) setFocusedPane(agentId, pane);
    refreshWsSnap();
  };

  const handleOpenAgents = () => {
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    setAgentSwitcherOpen(true);
  };

  const handleOpenTasks = () => {
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    if (!activeWorkspace) return;
    const pane = focusedPaneId;
    openContentTab(agentId, activeWorkspace.id, { kind: 'tasks', id: 'tasks' }, pane);
    if (pane) setFocusedPane(agentId, pane);
    refreshWsSnap();
  };

  /**
   * Open one of the pane's views — the welcome rows and the shortcuts both land here.
   *
   * Terminal and browser are content tabs (their own process / their own page). 更改 and 文件
   * are the right-hand files rail, which owns its own two tabs: open it and name the tab.
   */
  const openPaneView = (view: PaneViewId) => {
    if (view === 'changes' || view === 'files') {
      setFilesPanelOpen(true);
      try {
        if (!isCompactLayout) localStorage.setItem('opensquad.filesPanel.open', 'true');
      } catch {
        /* storage unavailable: the rail still opens for this session */
      }
      openFilesRail(view === 'changes' ? 'changed' : 'all');
      return;
    }
    if (!activeWorkspace) return;
    setLibraryView(null);
    if (isCompactLayout) {
      setSessionSidebarOpen(false);
      setFilesPanelOpen(false);
    }
    const pane = focusedPaneId;
    openContentTab(agentId, activeWorkspace.id, { kind: view, id: view }, pane);
    if (pane) setFocusedPane(agentId, pane);
    refreshWsSnap();
  };

  const handleOpenTerminal = () => openPaneView('terminal');
  const handleOpenBrowser = () => openPaneView('browser');

  // A mod pane is not in the pane menu — its id comes from the mod's own
  // `$.ui.open` — so the arriving Pane frame is what opens its tab. Without this
  // the tree would render into a tab nobody can reach.
  const modPaneVersion = useSyncExternalStore(subscribeModSlots, getModSlotVersion, getModSlotVersion);
  useEffect(() => {
    if (!activeWorkspace) return;
    // No session requirement: a mod pane belongs to the workspace, and its
    // content is keyed by the pane id alone (see PANE_SCOPE).
    const openKeys = new Set(
      getFocusedPaneTabs(agentId, activeWorkspace.id).open.map((t) => `${t.kind}:${t.id}`),
    );
    for (const paneId of listModPanes(PANE_SCOPE)) {
      if (openKeys.has(`mod:${paneId}`)) continue;
      const pane = focusedPaneId;
      openContentTab(agentId, activeWorkspace.id, { kind: 'mod', id: paneId }, pane);
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
    }
    // `modPaneVersion` is the trigger; the rest is the context it needs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [modPaneVersion, agentId, activeWorkspace?.id, currentSessionId, focusedPaneId]);

  // The shortcuts the welcome rows print. Bound once here so a row can never advertise a key
  // that does nothing; typing in a field is never intercepted.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.tagName === 'SELECT' ||
          target.isContentEditable)
      ) {
        return;
      }
      const view = paneViewForKey(event);
      if (!view) return;
      event.preventDefault();
      openPaneView(view);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  const toggleSessionSidebar = useCallback(() => {
    setSessionSidebarOpen((open) => {
      const next = !open;
      if (next && isCompactLayout) setFilesPanelOpen(false);
      return next;
    });
  }, [isCompactLayout]);

  const toggleFilesPanel = useCallback(() => {
    setFilesPanelOpen((open) => {
      const next = !open;
      if (next && isCompactLayout) setSessionSidebarOpen(false);
      try {
        if (!isCompactLayout) localStorage.setItem('opensquad.filesPanel.open', String(next));
      } catch {
        /* ignore */
      }
      return next;
    });
  }, [isCompactLayout]);

  const closeCompactOverlays = useCallback(() => {
    setSessionSidebarOpen(false);
    setFilesPanelOpen(false);
  }, []);

  // Open a session content tab (e.g. from the parallel-task / scheduled-task
  // "执行过程" button). The panels cannot open tabs themselves, so they ask
  // through `utils/uiEvents.openSessionTab`.
  useEffect(() => {
    const handler = (e: any) => {
      const sessionId: string | undefined = e?.detail?.sessionId;
      if (!sessionId) return;
      // Same rule as a sidebar click: the tab belongs to the session's own
      // workspace (a scheduled/parallel run may well live in another one).
      const ownerId = resolveSessionWorkspaceId(
        wsSnap.workspaces,
        getSessionMeta(agentId, sessionId),
      );
      const wsId = ownerId || activeWorkspace?.id || null;
      if (!wsId) return;
      setLibraryView(null);
      const sameWorkspace = wsId === activeWorkspace?.id;
      if (!sameWorkspace) openWorkspaceTab(agentId, wsId);
      const pane = sameWorkspace ? focusedPaneId : null;
      openContentTab(agentId, wsId, { kind: 'session', id: sessionId }, pane);
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
    };
    window.addEventListener(OPEN_SESSION_TAB_EVENT, handler as EventListener);
    return () => window.removeEventListener(OPEN_SESSION_TAB_EVENT, handler as EventListener);
  }, [activeWorkspace, wsSnap.workspaces, focusedPaneId, agentId, refreshWsSnap]);

  // Open in-chat Skill 库 / 插件 / 角色 from nested views.
  useEffect(() => {
    const openSkills = () => {
      setLibraryView('skills');
      setSessionSidebarOpen(true);
    };
    const openPlugins = () => {
      setLibraryView('plugins');
      setSessionSidebarOpen(true);
    };
    const openRoles = () => {
      setLibraryView('roles');
      setSessionSidebarOpen(true);
    };
    window.addEventListener('opensquad-open-skills', openSkills as EventListener);
    window.addEventListener('opensquad-open-plugins', openPlugins as EventListener);
    window.addEventListener('opensquad-open-roles', openRoles as EventListener);
    return () => {
      window.removeEventListener('opensquad-open-skills', openSkills as EventListener);
      window.removeEventListener('opensquad-open-plugins', openPlugins as EventListener);
      window.removeEventListener('opensquad-open-roles', openRoles as EventListener);
    };
  }, []);

  // Tool-action cards in the workflow stream open the page behind the tool:
  // a scheduled execution's conversation, the tasks page, or an edited file.
  // Dependencies are explicit — a [] effect would capture a stale workspace.
  useEffect(() => {
    const onOpenToolTarget = (ev: Event) => {
      const d = (ev as CustomEvent<OpenToolTargetDetail>).detail || ({} as OpenToolTargetDetail);
      if (!activeWorkspace) return;
      let tab: ContentTab | null = null;
      if (d.target === 'session' && d.sessionId) {
        tab = { kind: 'session', id: d.sessionId };
      } else if (d.target === 'scheduled-tasks') {
        tab = { kind: 'scheduled-tasks', id: 'scheduled-tasks' };
      } else if (d.target === 'tasks') {
        tab = { kind: 'tasks', id: 'tasks' };
      } else if (d.target === 'file' && d.filePath) {
        tab = { kind: 'file', id: d.filePath };
      }
      if (!tab) return;
      setLibraryView(null);
      if (isCompactLayout) {
        setSessionSidebarOpen(false);
        setFilesPanelOpen(false);
      }
      const pane = focusedPaneId;
      openContentTab(agentId, activeWorkspace.id, tab, pane);
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
    };
    window.addEventListener(OPEN_TOOL_TARGET_EVENT, onOpenToolTarget as EventListener);
    return () => window.removeEventListener(OPEN_TOOL_TARGET_EVENT, onOpenToolTarget as EventListener);
  }, [agentId, activeWorkspace, focusedPaneId, isCompactLayout, refreshWsSnap]);

  // Notes pads are tabs, like 定时任务 — the rail row and the sidebar row only
  // say WHICH scope; this is the only place that knows the pane and workspace.
  useEffect(() => {
    const onOpenNotes = (ev: Event) => {
      const d = (ev as CustomEvent<OpenNotesTabDetail>).detail || ({ scope: 'user' } as OpenNotesTabDetail);
      if (!activeWorkspace) return;
      const scope = d.scope || 'user';
      setLibraryView(null);
      if (isCompactLayout) {
        setSessionSidebarOpen(false);
        setFilesPanelOpen(false);
      }
      const pane = focusedPaneId;
      openContentTab(agentId, activeWorkspace.id, { kind: 'notes', id: `notes:${scope}` }, pane);
      if (pane) setFocusedPane(agentId, pane);
      refreshWsSnap();
    };
    window.addEventListener(OPEN_NOTES_TAB_EVENT, onOpenNotes as EventListener);
    return () => window.removeEventListener(OPEN_NOTES_TAB_EVENT, onOpenNotes as EventListener);
  }, [agentId, activeWorkspace, focusedPaneId, isCompactLayout, refreshWsSnap]);

  // ---- Image upload ----

  const handleImageUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (!files) return;

    for (const file of Array.from(files) as File[]) {
      try {
        const resp = await agentSessionAPI.uploadImage(agentId, file);
        // Store the web-relative URL (/uploads/filename) instead of the
        // absolute filesystem path so MessageBubble can use it directly as
        // an <img src> without platform-dependent path splitting.
        setImages(prev => [...prev, resp.url]);
      } catch (err: any) {
        console.error('[AIChatPage] Image upload failed:', err);
      }
    }

    // Reset file input
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  const removeImage = (index: number) => {
    setImages(prev => prev.filter((_, i) => i !== index));
  };

  const removeAttachment = (index: number) => {
    setAttachments(prev => prev.filter((_, i) => i !== index));
  };

  // ---- Drag & Drop upload ----

  const isFileUploadDrag = useCallback((e: React.DragEvent) => {
    const types = Array.from(e.dataTransfer?.types || []);
    // Tab reorder uses a custom MIME; never treat it as a file drop.
    if (types.includes('application/x-opensquad-tab')) return false;
    // OS / browser file drags expose "Files"
    return types.includes('Files');
  }, []);

  const handleDragEnter = useCallback((e: React.DragEvent) => {
    if (!isFileUploadDrag(e)) return;
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current++;
    if (dragCounterRef.current === 1) {
      setIsDragOver(true);
    }
  }, [isFileUploadDrag]);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    if (!isFileUploadDrag(e) && dragCounterRef.current === 0) return;
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current = Math.max(0, dragCounterRef.current - 1);
    if (dragCounterRef.current === 0) {
      setIsDragOver(false);
    }
  }, [isFileUploadDrag]);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    if (!isFileUploadDrag(e)) return;
    e.preventDefault();
    e.stopPropagation();
  }, [isFileUploadDrag]);

  const handleDrop = useCallback(async (e: React.DragEvent) => {
    // Always reset overlay counter; ignore non-file drops (e.g. tab reorder).
    const isFile = isFileUploadDrag(e);
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current = 0;
    setIsDragOver(false);
    if (!isFile) return;

    const droppedFiles = e.dataTransfer.files;
    if (!droppedFiles || droppedFiles.length === 0) return;

    const fileArray = Array.from(droppedFiles) as File[];
    const focusedPid = focusedPaneIdRef.current;
    const composer =
      (focusedPid && composerApiByPaneRef.current.get(focusedPid)) ||
      resolveComposerApi(currentSessionIdRef.current);
    if (composer) {
      await composer.uploadFiles(fileArray);
      return;
    }

    // Legacy fallback if no composer is mounted yet
    setIsUploading(true);
    try {
      if (fileArray.length === 1) {
        const file = fileArray[0];
        const resp = await agentSessionAPI.uploadFile(agentId, file);
        if (resp.is_image) {
          setImages((prev) => [...prev, resp.url]);
        } else {
          setAttachments((prev) => [...prev, resp]);
        }
      } else {
        const resp = await agentSessionAPI.uploadFiles(agentId, fileArray);
        for (const f of resp.files) {
          if (f.is_image) {
            setImages((prev) => [...prev, f.url]);
          } else {
            setAttachments((prev) => [...prev, f]);
          }
        }
      }
    } catch (err: any) {
      console.error('[AIChatPage] Drop upload failed:', err);
    } finally {
      setIsUploading(false);
    }
  }, [agentId, isFileUploadDrag, resolveComposerApi]);

  const handlePaste = useCallback(async (e: React.ClipboardEvent) => {
    const files = Array.from(e.clipboardData.items)
      .filter(item => item.kind === 'file')
      .map(item => item.getAsFile())
      .filter((f): f is File => f !== null);
    if (files.length === 0) return;
    e.preventDefault();

    setIsUploading(true);
    try {
      if (files.length === 1) {
        const resp = await agentSessionAPI.uploadFile(agentId, files[0]);
        if (resp.is_image) {
          setImages(prev => [...prev, resp.url]);
        } else {
          setAttachments(prev => [...prev, resp]);
        }
      } else {
        const resp = await agentSessionAPI.uploadFiles(agentId, files);
        for (const f of resp.files) {
          if (f.is_image) {
            setImages(prev => [...prev, f.url]);
          } else {
            setAttachments(prev => [...prev, f]);
          }
        }
      }
    } catch (err: any) {
      console.error('[AIChatPage] Paste upload failed:', err);
    } finally {
      setIsUploading(false);
    }
  }, [agentId]);

  // ---- File size formatting helper ----

  function _formatFileSize(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }

  // ---- Auth expiry handler ----
  const handleReLogin = useCallback(() => {
    authAPI.logout();   // clears stored token
    onBack();           // return to main view (triggers login screen)
  }, [onBack]);

  /**
   * The full-screen "agent starting" overlay is honest but it also blocks the
   * whole page (it sits above the phone chrome AND the composer, with no close
   * affordance). It is driven by `agent-starting`, which the WS enters on code
   * 1013 and leaves only when a handshake succeeds — there is no timeout. A
   * backend that keeps answering 1013 therefore leaves the page untouchable
   * indefinitely, which is what "手机上点哪儿都没反应" looked like.
   *
   * Past the threshold the overlay degrades to a status strip: the composer is
   * still disabled (the agent really cannot take a message yet, and letting a
   * send queue silently would be worse than a visible "not ready"), but the
   * rest of the page stays usable and the reason is stated on screen.
   */
  const [agentStartDegraded, setAgentStartDegraded] = useState(false);
  useEffect(() => {
    if (agentStatus !== 'agent-starting' && wsStatus !== 'agent-starting') {
      setAgentStartDegraded(false);
      return;
    }
    const timer = setTimeout(() => setAgentStartDegraded(true), 25_000);
    return () => clearTimeout(timer);
  }, [agentStatus, wsStatus]);
  const agentStarting = agentStatus === 'agent-starting' || wsStatus === 'agent-starting';

  // ---- Guard ----
  if (!agentId) {
    onBack();
    return null;
  }

  // ---- Render helpers ----

  // ---- Render ----
  return (
    <div
      className="flex-1 flex flex-col h-full w-full bg-stage overflow-hidden relative"
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
    >
      {/* Drag overlay */}
      {isDragOver && (
        <div className="absolute inset-0 z-50 flex items-center justify-center bg-primary/10 border-2 border-dashed border-primary rounded-lg pointer-events-none">
          <div className="flex flex-col items-center gap-2 text-primary">
            <Upload size={48} className="opacity-70" />
            <p className="text-lg font-medium">Drop files here to upload</p>
            <p className="text-sm opacity-70">Images, documents, and other files</p>
          </div>
        </div>
      )}

      {/* Agent starting overlay — full-screen only while it is still plausible
          that this finishes soon. Past 25s it degrades to a strip so the page
          (phone chrome included) stays usable; the composer stays disabled and
          says why. */}
      {agentStarting && !agentStartDegraded && (
        <div className="absolute inset-0 z-40 flex items-center justify-center bg-stage/80 backdrop-blur-sm">
          <div className="flex flex-col items-center gap-3 p-6 bg-panel border border-border rounded-2xl shadow-xl">
            <OpenSquadLoader size={56} />
            <p className="text-base font-medium text-textMain">{t('chat.agentStarting')}</p>
            <p className="text-xs text-textMuted">{t('chat.agentStartingHint')}</p>
          </div>
        </div>
      )}

      {agentStarting && agentStartDegraded && (
        <div
          data-testid="agent-starting-strip"
          className="flex items-center justify-center gap-2 px-3 py-1.5 text-xs text-yellow-600 bg-yellow-500/10 border-b border-yellow-500/20"
        >
          <OpenSquadLoader size={14} />
          <span>{t('chat.agentStartingStillWaiting')}</span>
        </div>
      )}

      {/* Tools still warming up after chat-ready: agent is usable, MCP/plugins loading */}
      {toolsStage === 'loading' && (
        <div className="flex items-center justify-center gap-2 px-3 py-1.5 text-xs text-yellow-600 bg-yellow-500/10 border-b border-yellow-500/20">
          <OpenSquadLoader size={14} />
          <span>工具加载中，可先开始对话（部分扩展工具就绪后自动启用）</span>
        </div>
      )}

      {/* Three columns from top: session | center chrome+content | files
          Compact/mobile: side rails overlay so the chat column stays full-width. */}
      <div className="relative flex-1 flex min-h-0 overflow-hidden p-1.5 sm:p-2 bg-stage max-md:pb-[max(0.375rem,env(safe-area-inset-bottom))]">
      {isCompactLayout && (sessionSidebarOpen || filesPanelOpen) ? (
        <button
          type="button"
          aria-label="关闭侧栏"
          className="absolute inset-0 z-40 bg-black/35 border-0 cursor-pointer"
          onClick={closeCompactOverlays}
        />
      ) : null}

      {/* Session Sidebar — desktop: in-flow rail; mobile: overlay drawer */}
      <div
        className={
          isCompactLayout
            ? `absolute inset-y-1.5 left-1.5 z-50 max-w-[min(100%-0.75rem,20rem)] ${
                sessionSidebarOpen ? '' : 'pointer-events-none'
              }`
            : 'relative z-0 h-full flex-shrink-0'
        }
      >
      <SessionSidebar
        agentId={agentId}
        currentSessionId={sidebarSelectedSessionId}
        workspaceRootPath={activeWorkspace?.rootPath || defaultCwd || agentCwd || null}
        workspaceId={activeWorkspace?.id || null}
        onViewSession={handleSidebarViewSession}
        onNewSession={handleNewSessionInWorkspace}
        onSwitchAndReply={handleSwitchAndReply}
        onDeleteSession={handleDeleteSession}
        onOpenSkills={handleOpenSkills}
        onOpenPlugins={handleOpenPlugins}
        onOpenRoles={handleOpenRoles}
        onOpenScheduledTasks={handleOpenScheduledTasks}
        onOpenTasks={handleOpenTasks}
        onOpenStats={handleOpenStats}
        onOpenAgents={handleOpenAgents}
        onOpenSearch={openSessionSearch}
        skillsActive={libraryView === 'skills'}
        pluginsActive={libraryView === 'plugins'}
        rolesActive={libraryView === 'roles'}
        statsActive={libraryView === 'stats'}
        agentsActive={agentSwitcherOpen}
        isOpen={sessionSidebarOpen}
        sessionTitleUpdate={sessionTitleUpdate}
        tabTitles={tabSessionTitles}
        busySessionIds={busySessions}
        streamingSessionIds={streamingSessionIds}
        unseenCompleteSessionIds={unseenCompleteSessionIds}
        primarySessionId={primarySessionId}
        pendingPrimarySessionId={pendingPrimarySessionId}
        onSetPrimarySession={(sid) => {
          setPendingPrimarySessionId(sid);
          pendingPrimarySessionIdRef.current = sid;
          wsServiceRef.current?.setPrimarySession(sid);
        }}
        onSessionsChange={handleSessionsChange}
        uiMode={uiMode}
        onUiModeChange={setUiModePersisted}
        chatUi={false}
        onChatUiChange={goToMessenger}
        currentUser={currentUser}
        onOpenProfile={onOpenProfile}
        onOpenSettings={onOpenSettings}
      />
      </div>

      <SessionSearchModal
        open={sessionSearchOpen}
        agentId={agentId}
        sessions={sidebarSessions}
        workspaceRootPath={activeWorkspace?.rootPath || defaultCwd || agentCwd || null}
        onCancel={closeSessionSearch}
        onPick={(sid) => {
          closeSessionSearch();
          handleSidebarViewSession(sid);
        }}
        onNewSession={() => {
          const path = (activeWorkspace?.rootPath || defaultCwd || agentCwd || '').trim();
          if (path) handleNewSessionInWorkspace(path);
        }}
      />

      <AgentSwitcherDialog
        open={agentSwitcherOpen}
        onClose={closeAgentSwitcher}
        currentAgentId={agentId}
      />

      {showContextViewer && (
        <ContextViewer
          agentId={agentId}
          agentName={agentProfile?.agent_name || agentId}
          sessionId={contextViewerSessionId ?? currentSessionId}
          provider={agentProvider}
          apiProtocol={agentApiProtocol}
          model={modelName}
          cwd={agentCwd}
          tokenStats={resolveTokenStatsForSession(contextViewerSessionId ?? currentSessionId)}
          entries={contextViewerEntries}
          onClose={() => {
            setShowContextViewer(false);
            setContextViewerSessionId(null);
          }}
        />
      )}

      {libraryView === 'skills' || libraryView === 'plugins' || libraryView === 'roles' || libraryView === 'stats' ? (
        <div className="flex-1 min-w-0 min-h-0 overflow-hidden flex flex-col os-depth-panel relative z-0">
          <Suspense
            fallback={
              <div className="flex-1 flex items-center justify-center text-[12px] text-textMuted">
                <OpenSquadLoader size={32} />
              </div>
            }
          >
            {libraryView === 'skills' ? (
              <SkillManagerPage
                embedded
                initialAgentId={agentProfile?.dir_name || agentId}
                onBack={() => setLibraryView(null)}
              />
            ) : libraryView === 'plugins' ? (
              <PluginManagerPage
                embedded
                initialAgentId={agentProfile?.dir_name || agentId}
                onBack={() => setLibraryView(null)}
              />
            ) : libraryView === 'roles' ? (
              <RolesPage
                embedded
                onBack={() => setLibraryView(null)}
              />
            ) : (
              <AgentTokenStatsPage
                agentId={agentId}
                onBack={() => setLibraryView(null)}
              />
            )}
          </Suspense>
        </div>
      ) : (
      <>
      <div className="flex-1 min-w-0 min-h-0 overflow-hidden flex flex-col os-depth-panel relative z-0">
        {/* L1 nest chrome — active workspace tab is panel and joins L2 with no seam */}
        <div className="flex-shrink-0 bg-nest">
          {/* Phone chrome: one line instead of the L1 tab strip + four icon
              groups. Hamburger opens the session drawer; the second line is
              「工作区 · 会话」; the files panel is the only panel control left —
              everything else lives in the strip's ⋯. */}
          <div className="md:hidden shrink-0">
          <MobileTopBar
            title={sidebarSelectedSessionId
                ? sessionDisplayName(sidebarSelectedSessionId, tabSessionTitles[sidebarSelectedSessionId], t('aiChat.draftTitle'), t('aiChat.systemThread'))
                : agentProfile?.agent_name || agentId}
            subtitle={activeWorkspace ? workspaceDisplayName(activeWorkspace) : undefined}
            sidebarOpen={sessionSidebarOpen}
            onToggleSidebar={toggleSessionSidebar}
            onNewSession={handleNewSessionInWorkspace}
            onOpenScheduled={handleOpenScheduledTasks}
            onOpenTasks={handleOpenTasks}
            onOpenFiles={toggleFilesPanel}
            onOpenStats={handleOpenStats}
            onOpenSettings={onOpenSettings}
            uiMode={uiMode}
            onToggleUiMode={() => setUiMode(uiMode === 'solo' ? 'classic' : 'solo')}
          />
          {/* Workspace switching stays reachable on the phone, but only pays
              its row when there is something to switch between. */}
          {wsSnap.chrome.openWorkspaceIds.length > 1 ? (
            <div className="px-1.5 pb-1">
              <WorkspaceTabBar
                compact
                workspaces={wsSnap.workspaces}
                openIds={wsSnap.chrome.openWorkspaceIds}
                activeId={wsSnap.chrome.activeWorkspaceId}
                onSelect={handleSelectWorkspace}
                onRequestClose={(id) => {
                  const ws = wsSnap.workspaces.find((w) => w.id === id);
                  if (ws) setCloseWorkspaceTarget(ws);
                }}
                onOpenExisting={handleOpenExistingWorkspace}
                onCreateNew={() => setCreateWorkspaceOpen(true)}
              />
            </div>
          ) : null}
        </div>

          <div className="hidden md:flex h-11 px-2 sm:px-2.5 box-border items-end gap-1.5 sm:gap-2 min-w-0 pb-0">
            <div className="flex h-8 items-center gap-1 sm:gap-1.5 min-w-0 shrink-0">
              <button
                type="button"
                onClick={toggleSessionSidebar}
                className="p-1 sm:p-1.5 hover:bg-primary/10 rounded-lg transition-colors flex-shrink-0"
                title={sessionSidebarOpen ? 'Close sessions' : 'Open sessions'}
              >
                {sessionSidebarOpen ? (
                  <PanelLeftClose size={16} className="text-textMuted" />
                ) : (
                  <PanelLeftOpen size={16} className="text-textMuted" />
                )}
              </button>
              <div className="flex min-w-0 max-w-[120px] sm:max-w-[180px] items-center gap-1.5">
                <StatusBadge status={agentStatus} />
                <h2 className="min-w-0 truncate text-sm font-bold leading-none text-textMain">
                  {agentProfile?.agent_name || modelName || agentId}
                  {switchingModel ? (
                    <span className="ml-1 text-[10px] font-normal text-textMuted animate-pulse">
                      switching…
                    </span>
                  ) : null}
                </h2>
              </div>
            </div>

            <div className="flex-1 min-w-0 overflow-visible self-stretch flex items-end">
              <WorkspaceTabBar
                workspaces={wsSnap.workspaces}
                openIds={wsSnap.chrome.openWorkspaceIds}
                activeId={wsSnap.chrome.activeWorkspaceId}
                onSelect={handleSelectWorkspace}
                onRequestClose={(id) => {
                  const ws = wsSnap.workspaces.find((w) => w.id === id);
                  if (ws) setCloseWorkspaceTarget(ws);
                }}
                onOpenExisting={handleOpenExistingWorkspace}
                onCreateNew={() => setCreateWorkspaceOpen(true)}
              />
            </div>

            <div className="flex h-8 items-center gap-0.5 sm:gap-1 shrink-0">
              <button
                type="button"
                onClick={toggleFilesPanel}
                className={`p-1 sm:p-1.5 rounded-lg transition-colors flex-shrink-0 ${
                  filesPanelOpen ? 'bg-primary/15 hover:bg-primary/20' : 'hover:bg-primary/10'
                }`}
                title={filesPanelOpen ? 'Hide project files' : 'Show project files'}
              >
                {filesPanelOpen ? (
                  <PanelRightClose size={16} className="text-primary" />
                ) : (
                  <PanelRightOpen size={16} className="text-textMuted" />
                )}
              </button>
            </div>
          </div>
        </div>

      <div className="os-depth-body flex-1 min-h-0 flex flex-col">
      {/* Project-folder problem: a workspace whose directory is gone, or a cwd
          the launcher refused. Out here rather than inside the workspace body —
          the point is that it also shows when no workspace could be activated. */}
      {workspaceWarning ? (
        <div className="px-4 py-2 bg-rose-500/15 border-b border-rose-500/30 flex items-center justify-between gap-3 flex-shrink-0">
          <span className="text-sm text-rose-200 break-all">{workspaceWarning}</span>
          <button
            onClick={() => setWorkspaceWarning('')}
            className="px-3 py-1 text-xs font-medium bg-rose-500/20 hover:bg-rose-500/30 text-rose-200 rounded transition-colors whitespace-nowrap"
          >
            知道了
          </button>
        </div>
      ) : null}
      {/* A user command that never produced its confirming frame (or that the
          agent answered with an error). Without this the click just looks dead —
          see utils/commandReceipt. */}
      {commandFailure ? (
        <div
          data-testid="command-failure-banner"
          className="px-4 py-2 bg-amber-500/15 border-b border-amber-500/30 flex items-center justify-between gap-3 flex-shrink-0"
        >
          <span className="text-sm text-amber-800 dark:text-amber-200 break-all">
            {commandFailure.kind === 'agent-error'
              ? t('aiChat.commandReceipt.agentError')
              : commandFailure.waitedMs > 0
                ? t('aiChat.commandReceipt.failed', {
                    label: commandFailure.label,
                    seconds: commandFailure.waitedMs,
                  })
                : t('aiChat.commandReceipt.failedNow', { label: commandFailure.label })}
            {commandFailure.hint ? (
              <span className="ml-2 text-[12px] opacity-80">{commandFailure.hint}</span>
            ) : null}
          </span>
          <button
            onClick={() => setCommandFailure(null)}
            className="px-3 py-1 text-xs font-medium bg-amber-500/20 hover:bg-amber-500/30 text-amber-800 dark:text-amber-200 rounded transition-colors whitespace-nowrap"
          >
            {t('aiChat.commandReceipt.dismiss')}
          </button>
        </div>
      ) : null}
      {activeWorkspace && workspaceLayout ? (
        <>
        {/* Auth expired banner */}
        {sessionExpired && (
          <div className="px-4 py-3 bg-yellow-500/15 border-b border-yellow-500/30 flex items-center justify-between gap-3 flex-shrink-0">
            <span className="text-sm text-yellow-200">
              Session expired. Please re-login to continue chatting.
            </span>
            <button
              onClick={handleReLogin}
              className="px-3 py-1 text-xs font-medium bg-yellow-500/20 hover:bg-yellow-500/30 text-yellow-200 rounded transition-colors whitespace-nowrap"
            >
              Re-login
            </button>
          </div>
        )}

        <PaneSplitLayout
          layout={workspaceLayout}
          focusedPaneId={focusedPaneId}
          liveSessionId={currentSessionId}
          agentId={agentProfile?.dir_name || agentId}
          sessionAgentId={agentId}
          rootPath={activeWorkspace.rootPath}
          tabTitles={tabSessionTitles}
          fileDirtyMap={fileDirtyMap}
          onResizeSplit={handleResizeSplit}
          handlers={{ makePaneHandlers }}
          renderChatSlot={(slotPaneId) => (
      /* Main Chat Area — live messages only (agent chrome is above the split) */
      <div className="flex-1 flex flex-col h-full min-w-0">
        {/* Messages Area */}
        <div className="flex-1 relative min-h-0" style={{ minHeight: 0 }}>
        {/* Session loading overlay — panel-level (outside the scroll container)
            so it never overlaps/overlays timeline messages while loading a
            legacy full-pane history. z-40 > jump rail (z-30) and messages. */}
        {isLoadingSession && (
          <div className="absolute inset-0 z-40 flex flex-col items-center justify-center bg-panel/95 backdrop-blur-[1px] text-textMuted pointer-events-none">
            <OpenSquadLoader size={44} className="mb-3" />
            <p className="text-sm">{sessionLoadingLabel}</p>
          </div>
        )}
        {/* User-turn jump rail on panel far-right (outside padded scroll / max-w column) */}
        {soloUserNavNodes.length > 0 && (
          <div className="pointer-events-none absolute inset-y-0 right-0 z-30 flex items-center justify-end pr-1 overflow-visible">
            <div className="pointer-events-auto overflow-visible">
              <SoloUserNavRail
                nodes={soloUserNavNodes}
                activeId={soloUserNavNodes[soloUserNavNodes.length - 1]?.id}
                onJump={jumpToSoloUserMessage}
              />
            </div>
          </div>
        )}
        <ChatScrollHud
          scrollRef={messagesContainerRef}
          onNearTop={() => void loadMoreHistory(currentSessionId || undefined)}
          nearTopEnabled={!!livePaging?.hasMore && !livePaging?.loading}
          onUnpin={markUnpinnedFromBottom}
        />
        {remoteStreamingSessionId ? (
          <button
            type="button"
            data-testid="remote-session-banner"
            onClick={() => handleSidebarViewSession(remoteStreamingSessionId)}
            className="absolute left-1/2 top-2 z-30 flex max-w-[calc(100%-1rem)] -translate-x-1/2 items-center gap-1.5 rounded-full border border-border bg-panel/95 px-3 py-1.5 text-[12px] text-textMain shadow-lg backdrop-blur active:scale-[0.98] transition-transform"
            title={t('aiChat.remoteSession.openHint')}
          >
            <OpenSquadLoader size={12} />
            <span className="min-w-0 truncate">
              {t('aiChat.remoteSession.streaming', { title: remoteStreamingTitle })}
            </span>
            <span className="shrink-0 font-medium text-primary">
              {t('aiChat.remoteSession.view')}
            </span>
          </button>
        ) : null}
        <ChatTimeline
          scrollRef={messagesContainerRef}
          entries={displayTimeline}
          revealKey={currentSessionId}
          className="h-full overflow-y-auto px-2 sm:px-4 py-3 sm:py-4 relative"
          style={{ minHeight: 0 }}
          columnClass={soloColumnClass}
          unpinRef={userScrolledRef}
          freezeRef={textSelectFrozenRef}
          header={livePaging?.loading ? (
            <div className="flex items-center justify-center py-3">
              <OpenSquadLoader size={18} className="mr-2" />
              <span className="text-xs text-textMuted">Loading earlier messages...</span>
            </div>
          ) : (
            !!livePaging?.hasMore
          ) ? (
            /* A first page that fits the viewport never scrolls, so the HUD's
               near-top trigger is unreachable — expose the same page load. */
            <div className="flex justify-center py-2">
              <button
                type="button"
                data-load-earlier="1"
                onClick={() => void loadMoreHistory(currentSessionId || undefined)}
                className="px-3 py-1 rounded-full border border-border/70 bg-panel text-[11px] text-textMuted hover:text-primary hover:bg-primary/10 transition-colors cursor-pointer"
              >
                {t('aiChat.loadEarlierMessages')}
              </button>
            </div>
          ) : null}
          footer={(
            <>
          {(displayStreamingText) && (
            <StreamingMessage
              content={displayStreamingText}
              isComplete={!isStreaming}
              avatarSrc={resolveChatAvatar(agentProfile?.chat_profile) ?? undefined}
              variant="classic"
              // 流式文本前若是工作流组，名字已在工作流上方显示，避免重复。
              // 中间渲染为 null 的 `prompt` 条目要跨过（见 previousRenderedEntryKind）。
              senderName={
                previousRenderedEntryKind(displayTimeline, displayTimeline.length) === 'workflow'
                  ? undefined
                  : agentProfile?.agent_name
              }
              // 只传 undefined 不够 —— 组件会退化成兜底文案「Agent」。
              hideSenderLabel={
                previousRenderedEntryKind(displayTimeline, displayTimeline.length) === 'workflow'
              }
            />
          )}
          {/* 对话后续预期：贴在「最终输出」末尾，而不是输入框上方。
              仅在回合结束后出现（流式/进行中一律不渲染），因此新的工具流或
              新的消息输出一旦开始，它就先被隐藏、随后由 hook 清空。 */}
          {followupSuggestions.length > 0
            && currentSessionId
            && !displayStreamingText
            && !isSessionBusy(currentSessionId) && (
            <div className="mt-2" data-testid="followup-suggestions-tail">
              <FollowupSuggestions
                suggestions={followupSuggestions}
                onPick={(text) => {
                  // Tapping is just another send: `handlePaneComposerSend`
                  // consumes the offer on every send path (single owner — see
                  // `consumeFollowupOffer`), so there is no local clear here.
                  void handlePaneComposerSend(
                    slotPaneId,
                    currentSessionId,
                    { text, images: [], attachments: [] },
                    { stay: true },
                  );
                }}
              />
            </div>
          )}
          <div ref={chatEndRef} />
            </>
          )}
          renderEntry={(entry, i, entryKey, revealStyle) => {
            const lockLayout =
              i >= displayTimeline.length - 8
              || (entry.kind === 'workflow' && !entry.data.completed);
            if (entry.kind === 'message') {
              const msgProps = {
                message: entry.data,
                senderName:
                  entry.data.role === 'user'
                    ? (currentUser?.name || undefined)
                    : (agentProfile?.agent_name || undefined),
                // 助手回复紧跟工作流组时，名字已在工作流上方显示 —— 整行隐藏。
                // 只把 senderName 传 undefined 是不够的：MessageBubble 会退化成
                // 兜底文案「Agent」，于是统计行和正文之间夹出一行幽灵签名。
                // 中间的 `prompt` 条目渲染为 null，判定要跨过它们，否则刷新后
                // [workflow][prompt][message] 会在同一条回复上方出现第二个名字。
                hideSenderLabel:
                  entry.data.role === 'assistant'
                  && previousRenderedEntryKind(displayTimeline, i) === 'workflow',
                senderAvatar:
                  entry.data.role === 'user'
                    ? (currentUser?.avatar || null)
                    : (resolveChatAvatar(agentProfile?.chat_profile) || null),
                agentId,
                canWithdraw:
                  entry.data.role === 'user' &&
                  !changesBusy,
                onWithdraw:
                  entry.data.role === 'user'
                    ? () => requestWithdrawUserMessage(entryKey, entry.data, currentSessionId || undefined)
                    : undefined,
              };
              // Files created/modified by the workflow that produced this reply
              // (shown below the reply once the turn completes).
              const turnChangedFiles =
                entry.data.role === 'assistant'
                  ? collectTurnChangedFilesBefore(displayTimeline, i)
                  : [];
              // Visualization iframes sit below the reply (the tool stream keeps
              // the normal tool_call row only) — in classic *and* solo.
              const replyEmbeds: HtmlEmbedPayload[] =
                entry.data.role === 'assistant'
                  ? (htmlEmbedsByAssistantIndex?.get(i) ?? [])
                  : [];
              const turnFilesCard =
                turnChangedFiles.length > 0 ? (
                  <TurnChangedFilesCard
                    files={turnChangedFiles}
                    uiMode={uiMode}
                    onOpenFile={openProjectFile}
                    onViewAll={() => {
                      setFilesPanelOpen(true);
                      if (isCompactLayout) setSessionSidebarOpen(false);
                      try {
                        localStorage.setItem('opensquad.filesPanel.open', 'true');
                      } catch {
                        /* ignore */
                      }
                      setFocusChangedNonce(Date.now());
                    }}
                    viewAllLabel={t('aiChat.turnFiles.viewAll')}
                  />
                ) : null;
              if (replyEmbeds.length === 0 && !turnFilesCard) {
                return (
                  <TimelineRow key={entryKey} index={i} lockLayout={lockLayout} style={revealStyle}>
                    <MessageBubble {...msgProps} anchorId={entryKey} />
                    <ModSlotHost sid={currentSessionId || ''} slot="AssistantMessage" className="mt-1 flex flex-col gap-1" />
                  </TimelineRow>
                );
              }
              return (
                <TimelineRow key={entryKey} index={i} lockLayout={lockLayout} style={revealStyle}>
                  <MessageBubble {...msgProps} anchorId={entryKey} />
                  <ModSlotHost sid={currentSessionId || ''} slot="AssistantMessage" className="mt-1 flex flex-col gap-1" />
                  {(replyEmbeds.length > 0 || turnFilesCard) && (
                    <div className="w-full mt-1 mb-4" data-html-embeds-below-reply={replyEmbeds.length > 0 ? '1' : undefined}>
                      {replyEmbeds.map((payload, ei) => (
                        <HtmlEmbedBlock
                          key={payload.id || payload.filename || `viz-${ei}`}
                          payload={payload}
                          variant="seamless"
                          className="my-0"
                          onFormSubmit={submitEmbedForm}
                        />
                      ))}
                      {turnFilesCard}
                    </div>
                  )}
                </TimelineRow>
              );
            }
            if (entry.kind === 'workflow') {
              // Classic + Solo: document-style activity rows (thinking / tools)
              const curBlock = (entry as { kind: 'workflow'; data: WorkflowBlock }).data;
              // 'prompt' entries render as null — they must not split the
              // workflow group into separate fold rows.
              if (previousRenderedEntryKind(displayTimeline, i) === 'workflow') {
                return null;
              }
              const blocks: WorkflowBlock[] = [curBlock];
              let j = i + 1;
              while (j < displayTimeline.length && (displayTimeline[j].kind === 'workflow' || displayTimeline[j].kind === 'prompt')) {
                if (displayTimeline[j].kind === 'workflow') {
                  blocks.push((displayTimeline[j] as { kind: 'workflow'; data: WorkflowBlock }).data);
                }
                j += 1;
              }
              const merged = getMergedWorkflow(blocks);
              const groupHasIncomplete = !merged.completed;
              // 任务已交付判定：该工作流组之后紧跟 assistant 最终回复 →
              // 即使块未密封/有未闭合工具，也停止"执行中"动画与流光。
              const nextAfterGroup = displayTimeline[j];
              const turnDelivered =
                !!nextAfterGroup
                && nextAfterGroup.kind === 'message'
                && (nextAfterGroup.data as ChatMessage).role === 'assistant'
                && typeof (nextAfterGroup.data as ChatMessage).content === 'string'
                && !!(nextAfterGroup.data as ChatMessage).content.trim();
              const turnMs = groupHasIncomplete
                ? turnStartedMs
                : (i === lastIncompleteWorkflowIdx ? turnStartedMs : undefined);
              return (
                <TimelineRow
                  key={entryKey}
                  index={i}
                  lockLayout={lockLayout || (groupHasIncomplete && !turnDelivered)}
                  style={revealStyle}
                >
                  <div className="w-full min-w-0">
                    {/* 尾部"幽灵签名"守卫：组里只剩无正文 info 事件（如回合结束后的
                        suggest_followups 回执）时 SoloActivityRow 什么都不画，caption
                        也必须跟着消失，否则推荐追问上方会悬一行孤立的 agent 名。 */}
                    {agentProfile?.agent_name
                      && merged.events.some((e) => {
                        if (e.type !== 'info') return true;
                        const c = e.content as any;
                        const s = (typeof e.content === 'string' ? e.content : c?.text || c?.message || '').trim();
                        return !!s && !isLifecycleInfoText(s);
                      }) && (
                        <div className="text-[11px] font-medium text-textMuted/70 mb-2">
                          {agentProfile.agent_name}
                        </div>
                      )}
                    <SoloActivityRow
                      block={merged}
                      turnDelivered={turnDelivered}
                      expandLevel={workflowExpandLevel}
                      turnStartedMs={turnMs}
                      shellStreams={shellStreams}
                      onOpenFile={openProjectFile}
                      embedVisualizations={false}
                      uiMode="classic"
                    />
                  </div>
                </TimelineRow>
              );
            }
            if (entry.kind === 'status_hint') {
              const hint = entry.data;
              let icon: React.ReactNode;
              let label: string;
              if (hint.hintType === 'sleep') {
                icon = <Moon size={11} className="text-indigo-400/60 shrink-0" />;
                label = t('aiChat.sleepMode', { seconds: hint.content });
              } else if (hint.hintType === 'wake') {
                icon = <Bell size={11} className="text-emerald-400/60 shrink-0" />;
                label = t('aiChat.wakeMode', { content: hint.content });
              } else {
                icon = <Zap size={11} className="text-amber-400/60 shrink-0" />;
                label = t('aiChat.stateLabel', { content: hint.content });
              }
              return (
                <div key={entryKey} className="flex items-center gap-1.5 py-0.5 my-0.5 mx-0">
                  <div className="flex-1 h-px bg-border/25" />
                  {icon}
                  <span className="text-[10px] text-textMuted/45 font-mono shrink-0">{label}</span>
                  <div className="flex-1 h-px bg-border/25" />
                </div>
              );
            }
            if (entry.kind === 'model_switch') {
              // 模型切换提示（无工作流时的独立轻量条目，不属于工作流统计）。
              const sw = entry.data;
              const label = sw.model
                ? t('aiChat.modelSwitched', { model: sw.model })
                : sw.text;
              return (
                <TimelineRow key={entryKey} index={i} style={revealStyle}>
                  <div className="flex items-center gap-1.5 py-0.5 my-0.5 mx-0">
                    <div className="flex-1 h-px bg-border/25" />
                    <RefreshCw size={11} className="text-textMuted/50 shrink-0" />
                    <span className="text-[10px] text-textMuted/45 font-mono shrink-0">{label}</span>
                    <div className="flex-1 h-px bg-border/25" />
                  </div>
                </TimelineRow>
              );
            }
            if (entry.kind === 'task_fold') {
              const fold = entry.data;
              const foldEmbedIndex = indexHtmlEmbedsByAssistantMessage(fold.entries);
              return (
                <TimelineRow key={entryKey} index={i} lockLayout={lockLayout} style={revealStyle}>
                <TaskFoldBlock
                  title={fold.title}
                  messageCount={fold.messageCount}
                  eventCount={fold.eventCount}
                  defaultCollapsed={fold.collapsed !== false}
                  isSolo={false}
                >
                  {fold.entries.map((nested, ni) => {
                    const nestedKey = nested._uid || `${entryKey}-n${ni}`;
                    if (nested.kind === 'message') {
                      const msgProps = {
                        message: nested.data,
                        senderName:
                          nested.data.role === 'user'
                            ? (currentUser?.name || undefined)
                            : (agentProfile?.agent_name || undefined),
                        senderAvatar:
                          nested.data.role === 'user'
                            ? (currentUser?.avatar || null)
                            : (resolveChatAvatar(agentProfile?.chat_profile) || null),
                        agentId,
                        canWithdraw:
                          nested.data.role === 'user' &&
                          !changesBusy,
                        onWithdraw:
                          nested.data.role === 'user'
                            ? () => requestWithdrawUserMessage(nestedKey, nested.data, currentSessionId || undefined)
                            : undefined,
                      };
                      const replyEmbeds: HtmlEmbedPayload[] =
                        nested.data.role === 'assistant'
                          ? (foldEmbedIndex?.get(ni) ?? [])
                          : [];
                      const bubble = <MessageBubble key={nestedKey} {...msgProps} anchorId={nestedKey} />;
                      if (replyEmbeds.length === 0) return bubble;
                      return (
                        <React.Fragment key={nestedKey}>
                          <MessageBubble {...msgProps} anchorId={nestedKey} />
                          <div className="w-full mt-1 mb-4" data-html-embeds-below-reply="1">
                            {replyEmbeds.map((payload, ei) => (
                              <HtmlEmbedBlock
                                key={payload.id || payload.filename || `viz-${ei}`}
                                payload={payload}
                                variant="seamless"
                                className="my-0"
                                onFormSubmit={submitEmbedForm}
                              />
                            ))}
                          </div>
                        </React.Fragment>
                      );
                    }
                    if (nested.kind === 'workflow') {
                      return (
                        <SoloActivityRow
                          key={nestedKey}
                          block={nested.data}
                          turnDelivered
                          expandLevel={workflowExpandLevel}
                          turnStartedMs={undefined}
                          shellStreams={shellStreams}
                          onOpenFile={openProjectFile}
                          embedVisualizations={false}
                          uiMode="classic"
                        />
                      );
                    }
                    if (nested.kind === 'status_hint') {
                      const hint = nested.data;
                      let icon: React.ReactNode;
                      let label: string;
                      if (hint.hintType === 'sleep') {
                        icon = <Moon size={11} className="text-indigo-400/60 shrink-0" />;
                        label = t('aiChat.sleepMode', { seconds: hint.content });
                      } else if (hint.hintType === 'wake') {
                        icon = <Bell size={11} className="text-emerald-400/60 shrink-0" />;
                        label = t('aiChat.wakeMode', { content: hint.content });
                      } else {
                        icon = <Zap size={11} className="text-amber-400/60 shrink-0" />;
                        label = t('aiChat.stateLabel', { content: hint.content });
                      }
                      return (
                        <div key={nestedKey} className="flex items-center gap-1.5 py-0.5 my-0.5">
                          <div className="flex-1 h-px bg-border/25" />
                          {icon}
                          <span className="text-[10px] text-textMuted/45 font-mono shrink-0">{label}</span>
                          <div className="flex-1 h-px bg-border/25" />
                        </div>
                      );
                    }
                    return null;
                  })}
                </TaskFoldBlock>
                </TimelineRow>
              );
            }
            if (entry.kind === 'archived_section') {
              // Flattened by displayTimeline — should never reach here.
              return null;
            }
            return null;
          }}
        />
        </div>

        {/* Image & attachment preview */}
        {(images.length > 0 || attachments.length > 0 || isUploading) && (
          <div className="px-2 sm:px-4 py-2 flex gap-2 flex-wrap items-center flex-shrink-0 border-t border-border bg-panel">
            <div className={`${soloColumnClass} flex gap-2 flex-wrap items-center`}>
            {/* Images */}
            {images.map((img, i) => (
              <div key={`img-${i}`} className="relative group">
                <img
                  src={img.startsWith('http') ? img : img.startsWith('/') ? img : `/uploads/${img.split(/[/\\]/).pop()}`}
                  alt=""
                  className="w-16 h-16 rounded-lg object-cover border border-border"
                  loading="lazy"
                />
                <button
                  onClick={() => removeImage(i)}
                  className="absolute -top-1 -right-1 w-4 h-4 bg-red-500 rounded-full flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity"
                >
                  <X size={10} className="text-white" />
                </button>
              </div>
            ))}
            {/* File attachments */}
             {attachments.map((att, i) => {
               if (att.is_video && att.url) {
                 const videoSrc = att.url.startsWith('http') ? att.url : att.url;
                 return (
                   <div key={`att-${i}`} className="relative group">
                     <video
                       src={videoSrc}
                       className="w-16 h-16 rounded-lg object-cover border border-border"
                       preload="metadata"
                     />
                     <div className="absolute bottom-0 left-0 right-0 bg-black/50 rounded-b-lg px-1 py-0.5">
                       <p className="text-[9px] text-white truncate">VIDEO</p>
                     </div>
                     <button
                       onClick={() => removeAttachment(i)}
                       className="absolute -top-1 -right-1 w-4 h-4 bg-red-500 rounded-full flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity"
                     >
                       <X size={10} className="text-white" />
                     </button>
                   </div>
                 );
               }
               return (
                 <div key={`att-${i}`} className="relative group flex items-center gap-2 px-3 py-2 rounded-lg border border-border bg-bgLight max-w-[200px]">
                   <FileIcon size={16} className="text-textMuted flex-shrink-0" />
                   <div className="min-w-0 flex-1">
                     <p className="text-xs text-textMain truncate">{att.original_name}</p>
                     <p className="text-[10px] text-textMuted">
                       {att.type === 'voice' || att.is_audio ? 'VOICE' : 'FILE'} • {_formatFileSize(att.size)}
                       {typeof att.duration === 'number' && att.duration > 0 ? ` · ${att.duration}s` : ''}
                     </p>
                   </div>
                   <button
                     onClick={() => removeAttachment(i)}
                     className="w-4 h-4 bg-red-500 rounded-full flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity flex-shrink-0"
                   >
                     <X size={10} className="text-white" />
                   </button>
                 </div>
               );
             })}
            {/* Upload progress indicator */}
            {isUploading && (
              <div className="flex items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-bgLight">
                <OpenSquadLoader size={16} />
                <span className="text-xs text-textMuted">Uploading...</span>
              </div>
            )}
            </div>
          </div>
        )}

        <ChatScrollComposerHint
          scrollRef={messagesContainerRef}
          columnClass={soloColumnClass}
          onUnpin={markUnpinnedFromBottom}
        />

      </div>
          )}
        />
        </>
      ) : (
        <div className="flex-1 min-w-0 flex items-center justify-center text-[12px] text-textMuted px-4 text-center">
          打开或创建一个工作区以开始
        </div>
      )}
      </div>
      </div>

      <div
        className={
          isCompactLayout
            ? `absolute inset-y-1.5 right-1.5 z-50 max-w-[min(100%-0.75rem,22rem)] ${
                filesPanelOpen ? '' : 'pointer-events-none'
              }`
            : 'relative z-0 flex-shrink-0 h-full flex'
        }
      >
      <ProjectFilesPanel
        isOpen={filesPanelOpen}
        onClose={() => {
          setFilesPanelOpen(false);
          try {
            localStorage.setItem('opensquad.filesPanel.open', 'false');
          } catch {
            /* ignore */
          }
        }}
        agentId={agentProfile?.dir_name || agentId}
        rootPath={(activeWorkspace?.rootPath || agentCwd || defaultCwd || '').trim()}
        openRequest={fileOpenRequest}
        width={isCompactLayout ? Math.min(filesPanelWidth, isMobileViewport ? 300 : 340) : filesPanelWidth}
        onWidthChange={(w) => {
          if (isCompactLayout) return;
          setFilesPanelWidth(w);
          try {
            localStorage.setItem('opensquad.filesPanel.width', String(w));
          } catch {
            /* ignore */
          }
        }}
        focusChangedNonce={focusChangedNonce}
        liveChanges={filesLiveChanges}
        onSessionChanges={onSessionChangesStable}
        treeOnly
        viewTabs
        onOpenFile={handleOpenFileInTab}
        uiMode={uiMode === 'solo' ? 'solo' : 'classic'}
      />
      </div>
      </>
      )}
      </div>

      {/* Phone bottom navigation (reference redesign): the four places a
          phone user goes. Desktop keeps its rails — this is md-and-down only. */}
      {isCompactLayout && activeWorkspace ? (
        <MobileTabBar
          active={mobileActiveTab}
          onChat={() => {
            setSessionSidebarOpen(false);
            setFilesPanelOpen(false);
          }}
          onTasks={handleOpenTasks}
          onScheduled={handleOpenScheduledTasks}
          onMe={() => onOpenSettings?.()}
        />
      ) : null}

      <RestoreCheckpointModal
        open={!!restoreConfirm}
        busy={changesBusy}
        onCancel={() => {
          if (!changesBusy) setRestoreConfirm(null);
        }}
        onConfirm={handleWithdrawUserMessage}
      />

      <CloseWorkspaceModal
        open={!!closeWorkspaceTarget}
        workspaceName={
          closeWorkspaceTarget ? workspaceDisplayName(closeWorkspaceTarget) : ''
        }
        onCancel={() => setCloseWorkspaceTarget(null)}
        onConfirm={handleConfirmCloseWorkspace}
      />

      <CreateWorkspaceModal
        open={createWorkspaceOpen}
        onCancel={() => setCreateWorkspaceOpen(false)}
        onCreate={handleCreateWorkspace}
      />

      {/* Left-button selection → 复制文本 / 添加到会话, in the chat timeline and in
          a workspace file tab (添加到上下文). See the component. */}
      <SelectionQuoteMenu
        onAddQuote={(paneId, text, label) => {
          // The pane the selection was made in owns the composer when it has one.
          // A file tab's pane has none (its tab is a file, not a session), so fall
          // back to the composer of the session being chatted in — that is the
          // context the reader means.
          const target =
            (paneId ? composerApiByPaneRef.current.get(paneId) : undefined) ||
            resolveComposerApi(currentSessionIdRef.current);
          target?.addQuote(text, label);
        }}
      />
    </div>
  );
};
