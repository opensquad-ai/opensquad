/**
 * API 服务 - 后端接口调用
 */
import { Message, MessageType, Attachment, User } from '../types';
import config from '../config.example.json';
import { resolveGatewayEndpoints } from './gatewayEndpoints';

const env = (import.meta as any).env;
const endpoints = resolveGatewayEndpoints({
  page: typeof window === 'undefined' ? undefined : window.location,
  host: env?.VITE_BACKEND_HOST || config.backend?.host || 'localhost',
  port: Number(env?.VITE_BACKEND_PORT) || config.backend?.port || 9555,
  dev: Boolean(env?.DEV),
  wsDirect: env?.VITE_WS_DIRECT,
});

export const GATEWAY_ENDPOINT = endpoints.gateway;
export const SERVER_BASE_URL = endpoints.http;
export const WS_BASE_URL = endpoints.ws;
const API_BASE_URL = '/api';

// 安全地访问 localStorage
const safeGetStorage = (key: string): string | null => {
  try {
    if (typeof localStorage !== 'undefined') {
      return localStorage.getItem(key);
    }
  } catch (error) {
    console.error('localStorage access failed:', error);
  }
  return null;
};

const safeSetStorage = (key: string, value: string): boolean => {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(key, value);
      return true;
    }
  } catch (error) {
    console.error('localStorage access failed:', error);
  }
  return false;
};

const safeRemoveStorage = (key: string): boolean => {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.removeItem(key);
      return true;
    }
  } catch (error) {
    console.error('localStorage access failed:', error);
  }
  return false;
};

// 存储 token
let authToken: string | null = safeGetStorage('chat_token');

export const setAuthToken = (token: string | null) => {
  authToken = token;
  if (token) {
    safeSetStorage('chat_token', token);
  } else {
    safeRemoveStorage('chat_token');
  }
};

export const getAuthToken = () => authToken;

// When a request hits 401 (token expired/invalid), clear the stale token and
// bounce to the login screen once, instead of letting every concurrent poll /
// WebSocket reconnect keep hammering the gateway with the same dead token.
let _redirectingToLogin = false;
function _handle401() {
  setAuthToken(null);
  if (_redirectingToLogin) return;
  _redirectingToLogin = true;
  if (typeof window !== 'undefined') {
    // Desktop app: never hard-reload the chat window on auth expiry.
    if ((window as any).electronEnv) {
      _redirectingToLogin = false;
      window.dispatchEvent(new CustomEvent('opensquad:auth-expired'));
      return;
    }
    try {
      const last = Number(sessionStorage.getItem('auth_reload_at') || '0');
      if (Date.now() - last < 5000) {
        _redirectingToLogin = false;
        return;
      }
      sessionStorage.setItem('auth_reload_at', String(Date.now()));
    } catch {
      /* ignore storage errors */
    }
    setTimeout(() => {
      try {
        window.location.reload();
      } catch {
        /* ignore */
      }
    }, 50);
  }
}

// In-flight GET deduplication: concurrent callers of the same endpoint share a
// single fetch instead of hammering the gateway N times (at boot getAgents is
// fired by App.tsx, AIChatPage and AgentManagerPage; hydrateCurrentSession is
// fired by mount + WS connected). Only GET requests are deduped and only while
// the request is in flight — the entry is removed on settle, so later calls
// always re-fetch fresh data (no stale caching).
const _inflightGet = new Map<string, Promise<any>>();

async function apiRequest<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const method = (options.method || 'GET').toUpperCase();
  const isGet = method === 'GET' && !options.body;
  if (isGet) {
    const pending = _inflightGet.get(endpoint);
    if (pending) return pending as Promise<T>;
  }
  const run = _doApiRequest<T>(endpoint, options);
  if (isGet) {
    _inflightGet.set(endpoint, run);
    // Always clear on settle so a later call re-fetches fresh data. Compare
    // identity so an older request can't evict a newer one for the same URL.
    void run.finally(() => {
      if (_inflightGet.get(endpoint) === run) _inflightGet.delete(endpoint);
    });
  }
  return run;
}

async function _doApiRequest<T>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const url = `${API_BASE_URL}${endpoint}`;
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...((options.headers as Record<string, string>) || {}),
  };

  if (authToken) {
    headers['Authorization'] = `Bearer ${authToken}`;
  }

  const response = await fetch(url, {
    ...options,
    headers,
  }).catch((err: any) => {
    // fetch() throws TypeError: Failed to fetch when the backend is
    // unreachable (process crashed, port not listening, network down).
    // Wrap it in a descriptive error so the UI can show something useful
    // instead of a raw "Failed to fetch" message.
    const message = err?.message || 'Network error';
    if (message.includes('Failed to fetch') || message.includes('NetworkError') || message.includes('network')) {
      throw new Error('无法连接到后端服务，请稍后重试或重启应用');
    }
    throw new Error(message);
  });

  if (!response.ok) {
    const status = response.status;
    // Auto-handle expired/invalid tokens so the UI returns to the login
    // screen instead of spamming the backend with a dead token.
    if (status === 401 && !endpoint.startsWith('/auth/')) {
      _handle401();
    }
    const fallbackText = await response.text().catch(() => '');
    let error: any = null;
    try {
      error = fallbackText ? JSON.parse(fallbackText) : null;
    } catch {
      error = { detail: fallbackText || 'Unknown error' };
    }
    // Handle FastAPI validation errors (array format) or single error object
    let errorMessage: string;
    if (!error) {
      errorMessage = fallbackText || `HTTP ${response.status}`;
    } else if (Array.isArray(error)) {
      errorMessage = error.map((e: any) => e.msg || String(e)).join(', ');
    } else if (typeof error.detail === 'string') {
      errorMessage = error.detail;
    } else if (typeof error.detail === 'object') {
      errorMessage = JSON.stringify(error.detail);
    } else {
      errorMessage = String(error.detail || error.message || `HTTP ${response.status}`);
    }
    if (!errorMessage || errorMessage === 'Unknown error') {
      errorMessage = `HTTP ${response.status}${fallbackText ? `: ${fallbackText}` : ''}`;
    }
    const err = new Error(errorMessage);
    (err as any).status = status;
    throw err;
  }

  return response.json();
}

// ========== 认证相关 ==========

export const authAPI = {
  register: async (name: string, email: string, password: string, language?: string) => {
    const response = await apiRequest<{
      access_token: string;
      user: User;
    }>('/auth/register', {
      method: 'POST',
      body: JSON.stringify({ name, email, password, language }),
    });
    setAuthToken(response.access_token);
    return response;
  },

  login: async (email: string, password: string, language?: string) => {
    const response = await apiRequest<{
      access_token: string;
      user: User;
    }>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ email, password, language }),
    });
    setAuthToken(response.access_token);
    return response;
  },

  getMe: async () => {
    return apiRequest<User>(`/auth/me?token=${authToken}`);
  },

  /**
   * First-launch wizard: ask the backend whether web registration is still
   * open. Public endpoint, no auth required.
   * Returns `{ registration_required: boolean, language: 'zh'|'en' }`.
   */
  getRegistrationStatus: async () => {
    return apiRequest<{ registration_required: boolean; language: 'zh' | 'en' }>(
      '/auth/registration-status'
    );
  },

  logout: () => {
    setAuthToken(null);
  },
};

// ========== 用户相关 ==========

export const userAPI = {
  getUser: async (userId: string) => {
    return apiRequest<User>(`/users/${userId}?token=${authToken}`);
  },

  updateUser: async (data: Partial<User>) => {
    return apiRequest<User>(`/users/me?token=${authToken}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  },

  searchUsers: async (query: string) => {
    return apiRequest<User[]>(`/users/search?query=${encodeURIComponent(query)}&token=${authToken}`);
  },
};

// ========== 群组相关 ==========

/**
 * GroupListItem — 后端 GET /groups 接口实际返回的 snake_case 结构。
 * 不继承前端 camelCase 的 Group，避免类型检查形同虚设。
 */
export interface GroupListItem {
  id: string;
  name: string;
  avatar: string | null;
  description: string | null;
  unread_count: number;
  has_unread_mention: boolean;
  is_private: boolean;
  created_at: string | null;
  notification_sound_enabled: boolean;
  /** 群折叠（per-user）：true = 只在「折叠的群聊」里出现。 */
  folded: boolean;
  pinned_message_id: string | null;
  last_message?: {
    id: string;
    content: string;
    timestamp: string;
    sender_id: string;
  };
}

/**
 * GroupResponse — 后端 POST/GET/PUT /groups/{id} 接口实际返回的 snake_case 结构。
 * 对应后端 schemas.GroupResponse。
 */
export interface GroupResponse {
  id: string;
  name: string;
  description: string | null;
  avatar: string | null;
  is_private: boolean;
  members: Array<{ id: string; name: string; avatar: string | null; status: string; is_agent?: boolean; agent_id?: string; is_remote?: boolean; remote_label?: string | null }>;
  pinned_message_id: string | null;
  unread_count: number;
  has_unread_mention: boolean;
  notification_sound_enabled: boolean;
  folded: boolean;
  created_at: string;
  created_by: string;
}

export const groupAPI = {
  getGroups: async () => {
    return apiRequest<GroupListItem[]>(`/groups?token=${authToken}`);
  },

  getGroup: async (groupId: string) => {
    return apiRequest<GroupResponse>(`/groups/${groupId}?token=${authToken}`);
  },

  createGroup: async (name: string, memberIds: string[] = [], isPrivate = false) => {
    return apiRequest<GroupResponse>(`/groups?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({ name, member_ids: memberIds, is_private: isPrivate }),
    });
  },

  updateGroup: async (groupId: string, data: Partial<{
    name: string;
    description: string;
    avatar: string;
    notification_sound_enabled: boolean;
    folded: boolean;
  }>) => {
    return apiRequest<GroupResponse>(`/groups/${groupId}?token=${authToken}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  },

  joinGroup: async (groupId: string) => {
    return apiRequest<{ message: string }>(`/groups/${groupId}/join?token=${authToken}`, {
      method: 'POST',
    });
  },

  leaveGroup: async (groupId: string) => {
    return apiRequest<{ message: string }>(`/groups/${groupId}/leave?token=${authToken}`, {
      method: 'POST',
    });
  },

  addMember: async (groupId: string, userId: string) => {
    return apiRequest<{ message: string }>(`/groups/${groupId}/members/${userId}?token=${authToken}`, {
      method: 'POST',
    });
  },

  getAvailableAgents: async (groupId: string) => {
    return apiRequest<{ agents: Array<{ id: string; name: string; avatar: string; dir_name: string }> }>(`/groups/${groupId}/available-agents?token=${authToken}`);
  },

  addAgentToGroup: async (groupId: string, agentId: string) => {
    return apiRequest<{ message: string }>(`/groups/${groupId}/add-agent?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({ agent_id: agentId }),
    });
  },

  markAsRead: async (groupId: string, messageId?: string) => {
    return apiRequest<{ message: string }>(`/groups/${groupId}/read?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({ message_id: messageId }),
    });
  },
};

// ========== 消息相关 ==========

/** Wire-format message from the REST API (snake_case). */
export interface MessageResponse {
  id: string;
  group_id: string;
  sender_id: string;
  sender_name?: string;
  content: string;
  timestamp: string | number;
  timestamp_us?: number;
  type: string;
  attachments?: Array<{
    id: string;
    name: string;
    size: string;
    url: string;
    type: string;
    duration?: number;
  }>;
  reply_to_id?: string;
  is_pinned?: boolean;
  is_edited?: boolean;
  is_deleted?: boolean;
  can_undo?: boolean;
  deleted_at?: string;
  mentions?: string[];
}

/**
 * Normalize a cursor that callers pass in three different shapes into the one
 * the gateway expects.
 *
 * `before` on /messages is a message id (page back from the oldest row the
 * client holds). `timestamp` on /messages-around is ISO-8601. Callers routinely
 * hold `Message.timestamp` (epoch ms) instead, which used to be sent raw and
 * either 400'd the request or made the backend drop the cursor entirely.
 */
function _cursorParam(value: string | number): string {
  if (typeof value === 'number') {
    return new Date(value).toISOString();
  }
  const raw = String(value || '').trim();
  if (!raw) return '';
  if (/^\d+$/.test(raw)) return new Date(Number(raw)).toISOString();
  return raw;
}

export const messageAPI = {
  getMessages: async (groupId: string, before?: string | number, limit = 20, after?: string) => {
    let url = `/groups/${groupId}/messages?token=${authToken}&limit=${limit}`;
    if (after) url += '&after=' + encodeURIComponent(after);
    if (before != null) {
      // A number is an epoch-ms cursor, which the gateway reads as a timestamp;
      // send it as ISO so the value cannot be mistaken for a message id.
      url += `&before=${encodeURIComponent(typeof before === 'number' ? _cursorParam(before) : String(before).trim())}`;
    }
    return apiRequest<MessageResponse[]>(url);
  },

  sendMessage: async (
    groupId: string,
    content: string,
    type: MessageType = MessageType.TEXT,
    attachments?: Attachment[],
    replyToId?: string,
    mentions?: string[]
  ) => {
    return apiRequest<MessageResponse>(`/groups/${groupId}/messages?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({
        group_id: groupId,
        content,
        type,
        attachments,
        reply_to_id: replyToId,
        mentions,
      }),
    });
  },

  editMessage: async (messageId: string, content: string) => {
    return apiRequest<MessageResponse>(`/messages/${messageId}?token=${authToken}`, {
      method: 'PUT',
      body: JSON.stringify({ content }),
    });
  },

  deleteMessage: async (messageId: string) => {
    return apiRequest<{ message: string; can_undo: boolean; deleted_at: string }>(`/messages/${messageId}?token=${authToken}`, {
      method: 'DELETE',
    });
  },

  undoRecall: async (messageId: string) => {
    return apiRequest<{ message: string }>(`/messages/${messageId}/undo-recall?token=${authToken}`, {
      method: 'POST',
    });
  },

  /** Accept/decline a collaboration-task card ([[COLLAB_TASK]]) in group chat. */
  respondCollabTask: async (
    groupId: string,
    collabId: string,
    action: 'accept' | 'decline',
    opts?: { messageId?: string; participantId?: string }
  ) => {
    return apiRequest<{ ok: boolean; collab_id: string; participant: string; state: string; message_id: string }>(
      `/groups/${groupId}/collab-tasks/${collabId}/respond`,
      {
        method: 'POST',
        body: JSON.stringify({
          action,
          message_id: opts?.messageId,
          participant_id: opts?.participantId,
        }),
      }
    );
  },

  /** Resolve a collaboration step approval card posted in group chat (确定/拒绝). */
  resolveCollabApproval: async (
    groupId: string,
    approvalId: string,
    action: 'approve' | 'reject',
    opts?: { messageId?: string; note?: string }
  ) => {
    return apiRequest<{
      ok: boolean;
      approval_id: string;
      status: string;
      collab_id?: string;
      step?: string;
      agent_notified?: boolean;
    }>(`/groups/${groupId}/collab-approvals/${approvalId}/resolve?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({
        action,
        message_id: opts?.messageId,
        note: opts?.note || '',
      }),
    });
  },

  /** Resolve an N-way propose-options card posted in group chat (choose / custom / ignore). */
  resolveProposeOptions: async (
    groupId: string,
    proposalId: string,
    action: 'choose' | 'custom' | 'ignore',
    value: string,
    opts?: { messageId?: string; note?: string }
  ) => {
    return apiRequest<{
      ok: boolean;
      proposal_id: string;
      status: string;
      agent_notified?: boolean;
    }>(`/groups/${groupId}/propose-options/${proposalId}/resolve?token=${authToken}`, {
      method: 'POST',
      body: JSON.stringify({
        action,
        value,
        message_id: opts?.messageId,
        note: opts?.note || '',
      }),
    });
  },

  permanentDeleteMessage: async (messageId: string) => {
    return apiRequest<{ message: string }>(`/messages/${messageId}/permanent?token=${authToken}`, {
      method: 'DELETE',
    });
  },

  pinMessage: async (messageId: string) => {
    return apiRequest<{ message: string }>(`/messages/${messageId}/pin?token=${authToken}`, {
      method: 'POST',
    });
  },

  // 以时间戳为中心加载消息（双向懒加载）
  getMessagesAround: async (
    groupId: string,
    timestamp: string | number,
    beforeLimit: number = 10,
    afterLimit: number = 10,
    messageId?: string,
  ) => {
    const center = _cursorParam(timestamp);
    let url = `/groups/${groupId}/messages-around?token=${authToken}&timestamp=${encodeURIComponent(center)}&before_limit=${beforeLimit}&after_limit=${afterLimit}`;
    if (messageId) url += "&message_id=" + encodeURIComponent(messageId);
    return apiRequest<MessageResponse[]>(url);
  },

  // 获取置顶消息列表（独立API，不依赖消息加载）
  getPinnedMessages: async (groupId: string) => {
    return apiRequest<Array<{
      id: string;
      content: string;
      sender_id: string;
      sender_name: string;
      sender_avatar: string | null;
      timestamp: string;
      type: string;
      attachments: any[];
      is_pinned: boolean;
      is_edited: boolean;
      mentions: string[];
    }>>(`/groups/${groupId}/pinned-messages?token=${authToken}`);
  },

  // 搜索消息（搜索整个数据库，不限于已加载的消息）
  searchMessages: async (
    groupId: string,
    query: string,
    options?: {
      senderId?: string;
      dateFrom?: string;
      dateTo?: string;
      limit?: number;
    }
  ) => {
    let url = `/groups/${groupId}/search?token=${authToken}&q=${encodeURIComponent(query)}`;

    if (options?.senderId) {
      url += `&sender_id=${options.senderId}`;
    }
    if (options?.dateFrom) {
      url += `&date_from=${encodeURIComponent(options.dateFrom)}`;
    }
    if (options?.dateTo) {
      url += `&date_to=${encodeURIComponent(options.dateTo)}`;
    }
    if (options?.limit) {
      url += `&limit=${options.limit}`;
    }

    return apiRequest<MessageResponse[]>(url);
  },
};

// ========== 文件上传 ==========

/**
 * Upload a single file or a folder-zip via XMLHttpRequest so we can
 * report real upload progress. fetch() cannot observe request-body
 * upload progress in any browser, which is why uploads previously
 * showed only a spinner with no indication of how far along they
 * were — for a 92MB folder upload that meant a minute+ of "is it
 * stuck?" with zero feedback.
 *
 * Returns a Promise that resolves with the parsed JSON response, and
 * reports progress via the optional onProgress callback (0..1).
 */
function uploadViaXHR(
  url: string,
  formData: FormData,
  onProgress?: (ratio: number) => void,
): Promise<any> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url, true);

    xhr.upload.onprogress = (event: ProgressEvent) => {
      if (event.lengthComputable && onProgress) {
        onProgress(event.loaded / event.total);
      }
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          resolve(JSON.parse(xhr.responseText));
        } catch (e) {
          reject(new Error(`Upload response parse failed: ${e}`));
        }
      } else {
        reject(new Error(`Upload failed: ${xhr.status} ${xhr.responseText || ''}`));
      }
    };

    xhr.onerror = () => reject(new Error('Upload network error'));
    xhr.ontimeout = () => reject(new Error('Upload timed out'));

    xhr.send(formData);
  });
}

export const uploadAPI = {
  /**
   * Upload a single file. Optional onProgress reports 0..1 as bytes
   * are sent. Falls back silently (no progress callbacks) if XHR
   * progress events aren't supported.
   */
  uploadFile: async (file: File, folderPath?: string, onProgress?: (ratio: number) => void) => {
    const formData = new FormData();
    formData.append('file', file);

    let url = `${API_BASE_URL}/upload?token=${authToken}`;
    if (folderPath) {
      url += `&folder_path=${encodeURIComponent(folderPath)}`;
    }

    return uploadViaXHR(url, formData, onProgress);
  },

  // 上传文件夹 - 打包成 ZIP
  /**
   * Upload a folder (multiple files) which the backend zips server-side.
   * Optional onProgress reports 0..1 across the whole multipart body.
   */
  uploadFolder: async (
    files: FileList | { file: File; path: string }[],
    onProgress?: (ratio: number) => void,
  ) => {
    const formData = new FormData();

    if (files instanceof FileList) {
      for (const file of Array.from(files)) {
        formData.append('files', file, file.webkitRelativePath || file.name);
      }
    } else {
      for (const item of files) {
        // 使用手动传入的 path 作为文件名，保持文件夹结构
        formData.append('files', item.file, item.path);
      }
    }

    const url = `${API_BASE_URL}/upload-folder?token=${authToken}`;
    return uploadViaXHR(url, formData, onProgress) as Promise<{
      url: string;
      name: string;
      original_name: string;
      size: string;
      type: string;
      file_count: number;
      files: { name: string; size: string }[];
    }>;
  },
};

// ========== 搜索 ==========

export const searchAPI = {
  searchMessages: async (params: {
    text?: string;
    userId?: string;
    dateFrom?: string;
    dateTo?: string;
    groupId?: string;
  }) => {
    return apiRequest<MessageResponse[]>('/search', {
      method: 'POST',
      body: JSON.stringify({
        text: params.text,
        user_id: params.userId,
        date_from: params.dateFrom,
        date_to: params.dateTo,
        group_id: params.groupId,
      }),
    });
  },
};

// ========== 私信 (Direct Messages) ==========

/** 一条私信（后端 /direct-messages 的响应元素，时间戳为 epoch ms）。 */
export interface DirectMessageItem {
  id: string;
  title: string;
  content: string;
  sender: string;
  sender_avatar: string | null;
  recipient: string;
  timestamp: number;
  is_read: boolean;
  read_at: number | null;
  is_sender: boolean;
  other_party: string;
  attachments: Array<{ url: string; type: string; name: string; size: string }>;
}

export const directMessageAPI = {
  // 发送私信
  sendDirectMessage: async (recipientName: string, title: string, content: string, attachments?: Array<{url: string, type: string, name: string, size: string}>) => {
    return apiRequest<{
      id: string;
      sender_id: string;
      recipient_id: string;
      title: string | null;
      content: string;
      timestamp: string;
      is_read: boolean;
      message: string;
    }>('/direct-messages', {
      method: 'POST',
      body: JSON.stringify({
        recipient_name: recipientName,
        title: title,
        content: content,
        attachments: attachments ? JSON.stringify(attachments) : null,
      }),
    });
  },

  // 获取私信列表（可选：只取与某联系人的线程 / 关键词 / 分页）
  listThread: async (contactName: string, q?: string, page?: { limit?: number; offset?: number }) => {
    const params = new URLSearchParams({ contact_name: contactName });
    if (q && q.trim()) params.set('q', q.trim());
    if (page?.limit) {
      params.set('limit', String(page.limit));
      params.set('offset', String(page.offset ?? 0));
    }
    return apiRequest<DirectMessageItem[]>(`/direct-messages?${params.toString()}`);
  },

  // 获取私信列表
  getDirectMessages: async (filterType: 'all' | 'sent' | 'received' = 'all') => {
    return apiRequest<Array<{
      id: string;
      title: string;
      content: string;
      sender: string;
      sender_avatar: string | null;
      recipient: string;
      timestamp: string;
      is_read: boolean;
      read_at: string | null;
      is_sender: boolean;
      other_party: string;
      attachments: Array<{url: string, type: string, name: string, size: string}>;
    }>>(`/direct-messages?filter_type=${filterType}`);
  },

  // 标记私信为已读
  markAsRead: async (messageId: string) => {
    return apiRequest<{ message: string }>(`/direct-messages/${messageId}/read`, {
      method: 'PUT',
    });
  },

  // 删除私信
  deleteDirectMessage: async (messageId: string) => {
    return apiRequest<{ message: string }>(`/direct-messages/${messageId}`, {
      method: 'DELETE',
    });
  },
};

// ========== Admin 管理接口 ==========

export interface TokenStats {
  used: number;
  max: number;
  breakdown: { user: number; thought: number; tool: number; tool_defs?: number; response: number; overhead?: number; system?: number };
  cumulative: {
    total_input_tokens: number;
    total_output_tokens: number;
    total_tokens: number;
    total_requests: number;
    cache_read_tokens?: number;
    cache_creation_tokens?: number;
  } | null;
  /** Optional session-scoped stats (which session the numbers belong to). */
  session?: { id: string; title?: string };
}

export interface ChatProfile {
  /** Canonical UI fields */
  chat_user_name?: string;
  chat_user_avatar?: string | null;
  chat_user_id?: string;
  /** Legacy profile.json fields (name/avatar) — still returned by launcher */
  name?: string;
  avatar?: string | null;
}

 export interface AdminAgent {
  dir_name: string;
  agent_id: string;
  agent_name: string;
  agent_type: string;
  description: string;
  // Localized descriptions. Backend falls back to ``description`` when a
  // specific language is missing, so the frontend can always pick one.
  description_zh?: string;
  description_en?: string;
  process_status: string;  // running | stopped | crashed | external
  pid: number | null;
  started_at: string | null;
  restart_count: number;
  registry_online: boolean;
  registry_status: string;
  ready: boolean;          // true when process is running AND registered to gateway
  load_percent: number;
  today_chats: number;
  token_stats: TokenStats | null;
  chat_profile: ChatProfile | null;
  role_card?: string | null;
  model_card?: string | null;
  /** Synced with Agent Manager 「设为默认启动」 / CLI autostart */
  auto_start_on_boot?: boolean;
  node_id?: string;
  node_label?: string;
}

export const adminAPI = {
  /** 获取所有 Agent 列表（合并进程状态 + 在线状态）*/
  getAgents: async () => {
    return apiRequest<{ agents: AdminAgent[] }>('/ai-web/admin/agents');
  },

  /** 获取 Agent 的 config.json */
  getConfig: async (name: string) => {
    return apiRequest<{ config: Record<string, any> }>(`/ai-web/admin/agents/${name}/config`);
  },

  /** 更新 Agent 的 config.json */
  updateConfig: async (name: string, config: Record<string, any>) => {
    return apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${name}/config`, {
      method: 'PUT',
      body: JSON.stringify({ config }),
    });
  },

  /** 获取 Agent 当前的工作目录（session_cwd + workspace_root）
   *  经 Gateway admin 代理到 Launcher（桌面端无 Vite /api/launcher 代理） */
  getWorkingDirectory: async (name: string) => {
    return apiRequest<{
      agent: string;
      session_cwd: string;
      workspace_root: string;
      active_cwd: string;
    }>(`/ai-web/admin/agents/${name}/working-directory`);
  },

  /** 设置 Agent 的 session 工作目录（实时生效，无需重启）
   *  经 Gateway admin 代理到 Launcher
   *
   *  `sessionId` 省略 → 写 agent 级 `.session_cwd`（历史行为）：所有没有自己
   *  取值的会话都会回退到它。传入 → 只写该会话的 `.session_cwd.<key>`，
   *  其它 pane 的相对路径根不受影响（多 pane 隔离）。
   *  后端按「会话级优先、agent 级兜底」解析。 */
  setWorkingDirectory: async (name: string, path: string, sessionId?: string) => {
    const sid = (sessionId || '').trim();
    return apiRequest<{ status: string; path: string }>(`/ai-web/admin/agents/${name}/working-directory`, {
      method: 'PUT',
      body: JSON.stringify(sid ? { path, session_id: sid } : { path }),
    });
  },

  /** Agent Web 工作区 chrome + 会话↔项目绑定（跨浏览器 origin / 局域网共享） */
  getWebUiState: async (name: string) => {
    return apiRequest<{
      agent: string;
      savedAt: number;
      workspaces: any | null;
      session_project_meta: Record<string, any>;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/web-ui-state`);
  },

  putWebUiState: async (
    name: string,
    body: {
      savedAt: number;
      workspaces?: any | null;
      session_project_meta?: Record<string, any>;
    },
  ) => {
    return apiRequest<{
      status: string;
      savedAt: number;
      workspaces?: any | null;
      session_project_meta?: Record<string, any>;
      message?: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/web-ui-state`, {
      method: 'PUT',
      body: JSON.stringify(body),
    });
  },

  /** 在 Launcher 本机弹出原生目录选择对话框，返回绝对路径（浏览器 Open Folder 用） */
  pickDirectory: async (initialDir?: string | null) => {
    return apiRequest<{ path: string | null; cancelled?: boolean; error?: string }>(
      `/ai-web/admin/system/pick-directory`,
      {
        method: 'POST',
        body: JSON.stringify({ initial_dir: initialDir || undefined }),
      },
    );
  },

  /** 列出项目目录下一层（可传 root 覆盖会话 cwd，用于按会话项目路径浏览） */
  listProjectDir: async (name: string, path: string = '', root?: string) => {
    const q = encodeURIComponent(path || '');
    const r = root ? `&root=${encodeURIComponent(root)}` : '';
    return apiRequest<{
      agent: string;
      cwd: string;
      path: string;
      absolute: string;
      entries: Array<{ name: string; type: 'file' | 'dir'; size?: number | null }>;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/list?path=${q}${r}`);
  },

  /** 一次性加载完整项目文件树（仅元数据，上限 10000）。depth>0 时只返回该深度内的条目（UI 按需展开），has_more 标记还有更深内容 */
  listProjectTree: async (name: string, root?: string, maxEntries: number = 10000, depth?: number) => {
    const params = new URLSearchParams();
    if (root) params.set('root', root);
    params.set('max', String(maxEntries || 10000));
    if (depth) params.set('depth', String(depth));
    const q = params.toString();
    return apiRequest<{
      agent: string;
      cwd: string;
      path: string;
      absolute: string;
      entries: Array<{
        path: string;
        name: string;
        type: 'file' | 'dir';
        size?: number | null;
        skipped?: boolean;
      }>;
      count: number;
      truncated: boolean;
      max_entries: number;
      max_depth?: number | null;
      has_more?: boolean;
      skipped?: string[];
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/tree?${q}`);
  },

  /** 读取项目内文本 / 图片预览 */
  readProjectFile: async (name: string, path: string, root?: string) => {
    const q = encodeURIComponent(path || '');
    const r = root ? `&root=${encodeURIComponent(root)}` : '';
    return apiRequest<{
      agent: string;
      cwd: string;
      path: string;
      absolute: string;
      kind?: 'text' | 'image';
      mime?: string;
      content: string;
      content_base64?: string;
      size: number;
      truncated: boolean;
      language: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/read?path=${q}${r}`);
  },

  /** git 变动文件列表 */
  listProjectChanged: async (name: string, root?: string) => {
    const r = root ? `?root=${encodeURIComponent(root)}` : '';
    return apiRequest<{
      agent: string;
      cwd: string;
      git: boolean;
      entries: Array<{ name: string; path: string; type: 'file' | 'dir'; status?: string }>;
      error?: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/changed${r}`);
  },

  /** 会话级变动摘要（自上次 Commit 起） */
  listSessionChanges: async (name: string, root?: string) => {
    const r = root ? `?root=${encodeURIComponent(root)}` : '';
    return apiRequest<{
      agent: string;
      cwd: string;
      additions: number;
      deletions: number;
      count: number;
      files: Array<{
        path: string;
        name: string;
        type: 'file' | 'dir';
        status: string;
        additions: number;
        deletions: number;
        oversized?: boolean;
        mtime?: number;
        size?: number;
        created?: boolean;
      }>;
      entries: Array<{
        path: string;
        name: string;
        type: 'file' | 'dir';
        status: string;
        additions: number;
        deletions: number;
        oversized?: boolean;
        mtime?: number;
        size?: number;
        created?: boolean;
      }>;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes${r}`);
  },

  /** 单文件 baseline vs 磁盘 unified diff；collapse=false 返回完整 context（所有文件预览） */
  getSessionDiff: async (
    name: string,
    path: string,
    root?: string,
    opts?: { collapse?: boolean },
  ) => {
    const q = encodeURIComponent(path || '');
    const r = root ? `&root=${encodeURIComponent(root)}` : '';
    const c = opts?.collapse === false ? '&collapse=0' : '';
    return apiRequest<{
      agent: string;
      path: string;
      status: string;
      additions: number;
      deletions: number;
      oversized?: boolean;
      lines: Array<{
        type: 'context' | 'insert' | 'delete' | 'collapse';
        old_lineno?: number | null;
        new_lineno?: number | null;
        text: string;
        count?: number;
        hidden?: Array<{
          type?: 'context';
          old_lineno?: number | null;
          new_lineno?: number | null;
          text: string;
        }>;
      }>;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-diff?path=${q}${r}${c}`);
  },

  /** 批量预取 session diffs（变动列表后台预热） */
  getSessionDiffsBatch: async (
    name: string,
    paths?: string[],
    root?: string,
    opts?: { collapse?: boolean },
  ) => {
    return apiRequest<{
      agent: string;
      count: number;
      files: Record<
        string,
        {
          path: string;
          status: string;
          additions: number;
          deletions: number;
          oversized?: boolean;
          lines: Array<{
            type: 'context' | 'insert' | 'delete' | 'collapse';
            old_lineno?: number | null;
            new_lineno?: number | null;
            text: string;
            count?: number;
            hidden?: Array<{
              type?: 'context';
              old_lineno?: number | null;
              new_lineno?: number | null;
              text: string;
            }>;
          }>;
        }
      >;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-diffs`, {
      method: 'POST',
      body: JSON.stringify({
        paths: paths || null,
        root,
        collapse: opts?.collapse !== false,
      }),
    });
  },

  commitSessionChanges: async (name: string, root?: string) => {
    return apiRequest<{ ok: boolean; additions: number; deletions: number; files: unknown[] }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/commit`,
      { method: 'POST', body: JSON.stringify({ root }) },
    );
  },

  /** 保留单文件当前磁盘改动：从 Changes 去掉统计，消息撤回仍可回滚 */
  keepSessionFile: async (name: string, path: string, root?: string) => {
    return apiRequest<{
      ok: boolean;
      path?: string;
      kept?: boolean;
      additions?: number;
      deletions?: number;
      count?: number;
      files?: unknown[];
      error?: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/keep`, {
      method: 'POST',
      body: JSON.stringify({ path, root }),
    });
  },

  /** 保留全部变动（等同逐个 √）；baseline 保留，撤回仍可用 */
  keepAllSessionFiles: async (name: string, root?: string) => {
    return apiRequest<{
      ok: boolean;
      kept?: boolean;
      kept_count?: number;
      additions?: number;
      deletions?: number;
      count?: number;
      files?: unknown[];
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/keep-all`, {
      method: 'POST',
      body: JSON.stringify({ root }),
    });
  },

  checkpointSessionChanges: async (name: string, messageId: string, root?: string) => {
    return apiRequest<{ ok: boolean; message_id: string; files: number }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/checkpoint`,
      { method: 'POST', body: JSON.stringify({ message_id: messageId, root }) },
    );
  },

  revertSessionChanges: async (name: string, messageId?: string, root?: string) => {
    return apiRequest<{
      ok: boolean;
      message_id?: string;
      restored?: string[];
      skipped?: string[];
      additions?: number;
      deletions?: number;
      files?: unknown[];
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/revert`, {
      method: 'POST',
      body: JSON.stringify({ message_id: messageId || '', root }),
    });
  },

  /** 撤回单个会话变动文件到 baseline */
  revertSessionFile: async (name: string, path: string, root?: string) => {
    return apiRequest<{
      ok: boolean;
      path?: string;
      additions?: number;
      deletions?: number;
      count?: number;
      files?: unknown[];
      error?: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/fs/session-changes/revert`, {
      method: 'POST',
      body: JSON.stringify({ path, root }),
    });
  },

  writeProjectFile: async (name: string, path: string, content: string = '', root?: string) => {
    return apiRequest<{ ok: boolean; path: string; absolute?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/write`,
      { method: 'POST', body: JSON.stringify({ path, content, root }) },
    );
  },

  mkdirProject: async (name: string, path: string, root?: string) => {
    return apiRequest<{ ok: boolean; path: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/mkdir`,
      { method: 'POST', body: JSON.stringify({ path, root }) },
    );
  },

  deleteProjectPath: async (name: string, path: string, root?: string) => {
    return apiRequest<{ ok: boolean; path: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/delete`,
      { method: 'POST', body: JSON.stringify({ path, root }) },
    );
  },

  renameProjectPath: async (name: string, from: string, to: string, root?: string) => {
    return apiRequest<{ ok: boolean; from: string; to: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/rename`,
      { method: 'POST', body: JSON.stringify({ from, to, root }) },
    );
  },

  revealProjectPath: async (name: string, path: string = '', root?: string) => {
    return apiRequest<{ ok: boolean }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/reveal`,
      { method: 'POST', body: JSON.stringify({ path, root }) },
    );
  },

  openProjectTerminal: async (name: string, path: string = '', root?: string) => {
    return apiRequest<{ ok: boolean }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/fs/open-terminal`,
      { method: 'POST', body: JSON.stringify({ path, root }) },
    );
  },

  /** 获取 Agent 的 role.md */
  getRole: async (name: string) => {
    return apiRequest<{ content: string }>(`/ai-web/admin/agents/${name}/role`);
  },

  /** 更新 Agent 的 role.md */
  updateRole: async (name: string, content: string) => {
    return apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${name}/role`, {
      method: 'PUT',
      body: JSON.stringify({ content }),
    });
  },

  /** 启动 Agent */
  startAgent: async (name: string) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/agents/${name}/start`, {
      method: 'POST',
    });
  },

  /** 停止 Agent */
  stopAgent: async (name: string) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/agents/${name}/stop`, {
      method: 'POST',
    });
  },

  /** 重启 Agent */
  restartAgent: async (name: string) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/agents/${name}/restart`, {
      method: 'POST',
    });
  },

  /** 获取 Agent 日志 */
  getLogs: async (name: string, lines: number = 200) => {
    return apiRequest<{ logs: string[] }>(`/ai-web/admin/agents/${name}/logs?lines=${lines}`);
  },

  /** 创建新 Agent（绑定已有账号）*/
  createAgent: async (
    data: { name: string; agent_type: string; description: string; chat_email: string; chat_password: string }
  ) => {
    return apiRequest<{ ok: boolean; message: string }>('/ai-web/admin/agents/create', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  /** Delete Agent */
  deleteAgent: async (name: string) => {
    return apiRequest<{ message: string }>(`/ai-web/admin/agents/${name}`, {
      method: 'DELETE',
    });
  },

  /**
   * Upload a custom avatar for an Agent.
   *
   * Base64 in a JSON body rather than multipart: apiRequest() always sets
   * Content-Type: application/json, and a browser cannot add the multipart
   * boundary under that header. The server derives the stored extension from
   * the image magic bytes, so `filename` is informational only.
   */
  uploadAgentAvatar: async (name: string, filename: string, base64: string) => {
    return apiRequest<{ ok: boolean; avatar: string; profile?: ChatProfile; chat_user_id: string | null; groups_notified: number }>(
      `/ai-web/admin/agents/${name}/avatar`,
      {
        method: 'POST',
        body: JSON.stringify({ filename, content: base64 }),
      }
    );
  },

  /** Drop the custom avatar and fall back to the generated default. */
  resetAgentAvatar: async (name: string) => {
    return apiRequest<{ ok: boolean; avatar: string; profile?: ChatProfile; chat_user_id: string | null; groups_notified: number }>(
      `/ai-web/admin/agents/${name}/avatar`,
      { method: 'DELETE' }
    );
  },
};

// ============================================================
// System Logs API
// ============================================================

export interface LogFileInfo {
  key: string;
  filename: string;
  exists: boolean;
  size: number;
}

export const logsAPI = {
  /** List available backend log files */
  listLogFiles: () =>
    apiRequest<{ files: LogFileInfo[] }>('/ai-web/admin/system/log-files'),

  /** Read system (gateway backend) log lines */
  getSystemLogs: (file: string = 'backend', lines: number = 500) =>
    apiRequest<{ file: string; logs: string[]; total: number }>(
      `/ai-web/admin/system/logs?file=${encodeURIComponent(file)}&lines=${lines}`
    ),

  /** Read agent log lines (reuses existing admin API) */
  getAgentLogs: (agentName: string, lines: number = 500, node?: string | null) => {
    const base = `/ai-web/admin/agents/${agentName}/logs?lines=${lines}`;
    return apiRequest<{ agent: string; logs: string[]; total: number }>(
      node ? `${base}&node=${encodeURIComponent(node)}` : base
    );
  },
};

// ============================================================
// Plugin Management API
// ============================================================

export interface PluginTool {
  name: string;
  module?: string;
  level?: string;
  auto_register?: boolean;
  description?: string;
}

export interface PluginInfo {
  name: string;
  dir_name: string;
  display_name: string;
  version: string;
  type: 'platform' | 'tool' | 'hook';
  enabled: boolean;
  description: string;
  author: string;
  tags?: string[];
  category?: string;
  tools: PluginTool[];
  hooks: string[];
  config: Record<string, any>;
  config_schema?: Record<string, PluginConfigField>;
  /** The plugin ships a guided-setup recipe (external connection): show the wizard entry. */
  has_setup?: boolean;
  contributes?: {
    views?: Array<{
      name: string;
      title: string;
      icon: string;
      data_endpoint: string;
    }>;
    navigation?: {
      icon: string;
      label: string;
      view: string;
      enabled?: boolean;        // 默认是否启用（默认 false）
      iconType?: 'lucide' | 'image' | 'initial';  // 图标类型：lucide图标名/图片/首字符自动生成
      iconUrl?: string;         // 如果 iconType='image'，这里是图片 URL
    };
  };
  dependencies: Record<string, any>;
  /** 插件内嵌 HTTP 服务配置（来自 plugin.json service 字段） */
  service?: PluginServiceConfig;
  /** 仅服务模式：插件不提供 Agent 工具，enable/disable 按钮锁定 */
  service_only?: boolean;
  /** 服务开关：需要全局启用/禁用开关的插件（带服务、平台、hook 等） */
  service_toggle?: boolean;
  /** 内置插件标记：内置插件随 OpenSquad 分发，不可卸载 */
  builtin?: boolean;
  /** 随包种子（src/plugins 或安装目录），不是工作区 overlay，不可卸载 */
  bundled?: boolean;
}

/** plugin.json service 字段结构 */
export interface PluginServiceConfig {
  entry: string;
  port_key?: string;
  default_port?: number;
  health_check?: string;
  startup_timeout?: number;
  auto_start?: boolean;
  env?: Record<string, string>;
}

/** launcher 返回的插件服务运行时状态 */
export interface PluginServiceStatus {
  plugin_id: string;
  alive: boolean;
  pid: number | null;
  port: number;
  should_run: boolean;
  restart_count: number;
  started_at: string | null;
  service_cfg: PluginServiceConfig;
}

export interface PluginConfigField {
  type: string;
  default?: any;
  description?: string;
  enum?: any[];
  secret?: boolean;
  /** For type === 'bot_list': schema of each bot item's fields */
  item_schema?: Record<string, PluginConfigField>;
  /** Guided-setup metadata (see setup_check / @register config_setup): the wizard shows
   *  the field's short name, where the value comes from, a link to that page, an example,
   *  whether it is required, and the shape it must have before a connection is tested. */
  label?: string;
  hint?: string;
  help_url?: string;
  placeholder?: string;
  required?: boolean;
  pattern?: string;
}

/** One step of a plugin's guided setup. `fields` are top-level schema keys,
 *  `bot_fields` are sub-fields of the `bots` list, `checklist` is console work with no input. */
export interface PluginSetupStep {
  id: string;
  title: string;
  description?: string;
  help_url?: string;
  fields?: string[];
  bot_fields?: string[];
  checklist?: string[];
}

/** A plugin's guided-setup recipe: the steps, plus the real connection test to run last. */
export interface PluginSetupRecipe {
  title?: string;
  intro?: string;
  steps: PluginSetupStep[];
  verify?: { action?: string; label?: string; hint?: string };
  finish?: { label?: string; note?: string };
}

export interface PluginConfigResponse {
  name: string;
  config_schema: Record<string, PluginConfigField>;
  config: Record<string, any>;
  /** Present when the plugin ships a guided-setup recipe. */
  setup?: PluginSetupRecipe;
}

export const pluginAPI = {
  /** Get all plugins */
  getPlugins: async () => {
    return apiRequest<{ plugins: PluginInfo[] }>('/ai-web/admin/plugins');
  },

  /** Enable a plugin on the local node */
  enablePlugin: async (name: string) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/plugins/${name}/enable`, {
      method: 'PUT',
    });
  },

  /** Disable a plugin on the local node */
  disablePlugin: async (name: string) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/plugins/${name}/disable`, {
      method: 'PUT',
    });
  },

  /** Get plugin config (values + schema) */
  getPluginConfig: async (name: string) => {
    return apiRequest<PluginConfigResponse>(`/ai-web/admin/plugins/${name}/config`);
  },

  /** Save plugin config values */
  savePluginConfig: async (name: string, config: Record<string, any>) => {
    return apiRequest<{ ok: boolean; message: string }>(`/ai-web/admin/plugins/${name}/config`, {
      method: 'PUT',
      body: JSON.stringify({ config }),
    });
  },

  /** Upload plugin folder */
  uploadPlugin: async (files: FileList | { file: File; path: string }[]) => {
    const formData = new FormData();

    if (files instanceof FileList) {
      for (const file of Array.from(files)) {
        formData.append('files', file, file.webkitRelativePath || file.name);
      }
    } else {
      for (const item of files) {
        formData.append('files', item.file, item.path);
      }
    }

    // Note: This endpoint is handled by gateway proxying to launcher
    const response = await fetch(`${API_BASE_URL}/ai-web/admin/plugins/upload?token=${authToken}`, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Upload failed: ${response.status} ${errorText}`);
    }

    return response.json();
  },

  /** Uninstall a plugin (removes its directory permanently) */
    uninstall: async (name: string) => {
    return apiRequest<{ ok: boolean; plugin_id: string; message: string }>(
      `/ai-web/admin/plugins/${encodeURIComponent(name)}`,
      { method: 'DELETE' }
    );
  },

  /** Get plugin contributed view data (e.g. token_analytics dashboard) */
  getPluginData: async (name: string, params?: Record<string, string>) => {
    const qs = params ? '?' + new URLSearchParams(params).toString() : '';
    return apiRequest<any>(`/ai-web/admin/plugins/${name}/data${qs}`);
  },

  /** Execute a plugin action (e.g. add/update/delete note) */
  pluginAction: async (name: string, action: string, data?: Record<string, any>) => {
    return apiRequest<any>(`/ai-web/admin/plugins/${name}/action`, {
      method: 'POST',
      body: JSON.stringify({ action, data: data || {} }),
    });
  },

  /** Report a plugin view runtime error so the agent can read and fix it */
  reportPluginViewError: async (
    pluginName: string,
    viewKey: string,
    errorMessage: string,
    componentStack: string
  ) => {
    return apiRequest<{ ok: boolean }>('/ai-web/admin/plugins/report-view-error', {
      method: 'POST',
      body: JSON.stringify({ plugin_name: pluginName, view_key: viewKey, error: errorMessage, stack: componentStack }),
    });
  },
};

// ============================================================
// Agent Token Statistics API (单 Agent Token 消耗统计)
// ============================================================

export interface AgentTokenTimelinePoint {
  bucket: string;
  /** Input tokens served from prompt cache. */
  input_hit: number;
  /** Input tokens not served from cache (input − cache read). */
  input_miss: number;
  output: number;
}

export interface AgentTokenModelRow {
  model: string;
  input: number;
  output: number;
  cache_read: number;
  cache_miss: number;
  total: number;
  requests: number;
}

export interface AgentTokenStats {
  summary: {
    input: number;
    output: number;
    cache_read: number;
    cache_miss: number;
    total: number;
    requests: number;
  };
  timeline: AgentTokenTimelinePoint[];
  by_model: AgentTokenModelRow[];
  models: string[];
  meta: Record<string, unknown>;
}

export const tokenStatsAPI = {
  /** Per-agent token usage split into cache-hit input / cache-miss input / output. */
  getAgentTokens: (params: { agentId: string; range: string; model?: string }) => {
    const q = new URLSearchParams({
      view: 'agent_tokens',
      agent_id: params.agentId,
      range: params.range,
      // Minutes east of UTC, so the chart's day / hour buckets line up with the
      // viewer's local time instead of UTC (the DB stores UTC timestamps).
      tz_offset: String(-new Date().getTimezoneOffset()),
    });
    if (params.model) q.set('model', params.model);
    return apiRequest<AgentTokenStats>(`/ai-web/admin/plugins/token_analytics/data?${q.toString()}`);
  },
};

// ============================================================
// Plugin Service API (插件内嵌 HTTP 服务管理)
// ============================================================

export const pluginServiceAPI = {
  /** 获取所有插件服务的运行时状态列表 */
  list: async () => {
    return apiRequest<{ plugin_services: PluginServiceStatus[] }>('/ai-web/admin/plugin-services');
  },

  /** 启动指定插件服务 */
  start: async (name: string) => {
    return apiRequest<{ message: string; pid?: number; port?: number }>(
      `/ai-web/admin/plugin-services/${name}/start`,
      { method: 'POST', body: JSON.stringify({}) }
    );
  },

  /** 停止指定插件服务 */
  stop: async (name: string) => {
    return apiRequest<{ message: string }>(
      `/ai-web/admin/plugin-services/${name}/stop`,
      { method: 'POST', body: JSON.stringify({}) }
    );
  },

  /** 重启指定插件服务 */
  restart: async (name: string) => {
    return apiRequest<{ message: string; pid?: number; port?: number }>(
      `/ai-web/admin/plugin-services/${name}/restart`,
      { method: 'POST', body: JSON.stringify({}) }
    );
  },

  /** 获取插件服务日志 */
  getLogs: async (name: string, lines = 200) => {
    return apiRequest<{ plugin_id: string; logs: string[]; total: number }>(
      `/ai-web/admin/plugin-services/${name}/logs?lines=${lines}`
    );
  },
};

// ============================================================
// Mods API (Claude Code 模组：静态兼容性裁定与管理)
// ============================================================

/** One reason a mod cannot fully run: the reference it made, and why we lack it. */
export interface ModGap {
  kind: 'event' | 'dollar' | 'module';
  name: string;
  why: string;
}

export type ModVerdict = 'runnable' | 'partial' | 'blocked' | 'unknown';

export interface ModInfo {
  name: string;
  dir_name: string;
  version: string;
  description: string;
  author: string;
  dir: string;
  has_manifest: boolean;
  has_hooks: boolean;
  modules: string[];
  verdict: ModVerdict;
  used_events: string[];
  used_dollar: string[];
  blocked_by: ModGap[];
  degraded_by: ModGap[];
  has_catch: boolean;
  notes: string[];
  state: { enabled: boolean };
  /** Gated capabilities this mod currently holds (default-deny; granted here). */
  permissions: { granted: string[]; domains: string[] };
  /** Per-contribution loading: what would actually load, what stays inert, and
   *  what — if anything — the user would actually notice. */
  plan: {
    loadable: boolean;
    modules: string[];
    inert: ModGap[];
    effect: {
      kind: 'not_loadable' | 'no_effect' | 'invisible' | 'works';
      events: string[];
      dollar: string[];
      draws: boolean;
    };
    reason: string;
  };
}

export interface ModsMatrix {
  source: string;
  upstream: string;
  events: Record<'served' | 'degraded' | 'refused', string[]>;
  dollar: Record<'served' | 'degraded' | 'refused', string[]>;
  elements_open: string[];
  elements_refused: string[];
  slots_open: string[];
  slots_never: string;
}

/** Compatibility is not availability: the mod host does not exist yet. */
export interface ModsHostStatus {
  available: boolean;
  reason: string;
  /** What the host actually wires today, derived from the runtime's own list. */
  scope: string;
  wired: { events: string[]; dollar: string[] };
  node_runtime: string;
  /** Last *reported* state of the per-agent hosts (not a live probe). */
  observed: { running: number; degraded: number; stale: number };
  last_failure: string;
  observed_at_ts: number;
}

export interface ModsListResponse {
  ok: boolean;
  root: string;
  mods: ModInfo[];
  counts: Record<string, number>;
  matrix: ModsMatrix;
  host: ModsHostStatus;
}

export interface ModsPermissionsResponse {
  ok: boolean;
  capabilities: Array<{ id: string; blurb: string }>;
  mods: Record<string, { granted: string[]; domains: string[] }>;
}

export const modsAPI = {
  /** The four gated capabilities (id + what each means) and who holds them. */
  permissions: async () => {
    return apiRequest<ModsPermissionsResponse>('/ai-web/mods/permissions');
  },

  /** Grant/revoke the gated capabilities for one mod. */
  setPermissions: async (name: string, granted: string[], domains: string[] = []) => {
    return apiRequest<{ ok: boolean; name: string; permissions: { granted: string[]; domains: string[] } }>(
      `/ai-web/mods/${encodeURIComponent(name)}/permissions`,
      { method: 'PUT', body: JSON.stringify({ granted, domains }) }
    );
  },

  /** Installed mods + their static verdicts + this host's capability table */
  list: async () => {
    return apiRequest<ModsListResponse>('/ai-web/mods');
  },

  /** Record the intent to run (or not run) a mod. The host reads this state, but
   *  only `tool.call` is wired today — the API says exactly what is wired in `host`. */
  setEnabled: async (name: string, enabled: boolean) => {
    return apiRequest<{ ok: boolean; name: string; state: { enabled: boolean }; host: ModsHostStatus }>(
      `/ai-web/mods/${encodeURIComponent(name)}/${enabled ? 'enable' : 'disable'}`,
      { method: 'PUT' }
    );
  },

  /** Copy a mod directory from disk into the workspace mods root */
  importMod: async (path: string, overwrite = false) => {
    return apiRequest<{ ok: boolean; name: string; mod: ModInfo }>('/ai-web/mods/import', {
      method: 'POST',
      body: JSON.stringify({ path, overwrite }),
    });
  },
};

// ============================================================
// Service Manager API (独立服务管理页面)
// ============================================================

/** 服务管理页面的富数据接口 */
export interface ServiceStatus {
  plugin_id: string;
  display_name: string;
  plugin_type: string;
  alive: boolean;
  /** Coarse lifecycle state for UI display. Adds transitional `starting`
   *  and terminal `error` states that `alive` (binary process.poll() check)
   *  cannot represent. Falls back to derived value if backend omits it. */
  state?: 'stopped' | 'starting' | 'running' | 'error';
  pid: number | null;
  port: number;
  host: string;
  auto_start: boolean;
  should_run: boolean;
  restart_count: number;
  max_restarts: number;
  started_at: string | null;
  uptime_seconds: number | null;
  health_endpoint: string;
  health_ok: boolean | null;
  service_cfg: PluginServiceConfig;
  plugin_status?: Record<string, any>;
  /** True for ``builtin_plugins.json`` entries (websearch, vision, ...). They
   *  ship with OpenSquad and the uninstall endpoint rejects them, so the
   *  Service Manager hides/disables its uninstall action for these. */
  builtin?: boolean;
}

export const servicesAPI = {
  /** 获取所有已发现的服务（含插件元数据 + 运行时状态） */
  list: async () => {
    return apiRequest<{ services: ServiceStatus[] }>('/ai-web/admin/services');
  },

  /** 设置服务开机自启 */
  setAutoStart: async (name: string, enabled: boolean) => {
    return apiRequest<{ ok: boolean; plugin_id: string; auto_start: boolean }>(
      `/ai-web/admin/plugin-services/${name}/auto-start`,
      { method: 'PUT', body: JSON.stringify({ enabled }) }
    );
  },
};

// ============================================================
// MCP Management API
// ============================================================

export interface McpServerConfig {
  enabled: boolean;
  command: string;
  args: string[];
  timeout?: number;
  env?: Record<string, string>;
  autoApprove?: string[];
}

export interface McpGlobalConfig {
  /** key = server name, value = global enabled state */
  servers: Record<string, { enabled: boolean }>;
}

export const mcpAPI = {
  /** 获取所有 MCP server 的全局开关状态 */
  getGlobalConfig: async () => {
    return apiRequest<McpGlobalConfig>('/ai-web/admin/mcp/global');
  },

  /** 全局启用/禁用某个具体的 MCP server（影响所有 agent 启动时是否连接该 server） */
  setServerGlobalEnabled: async (serverName: string, enabled: boolean) => {
    const action = enabled ? 'enable' : 'disable';
    return apiRequest<{ ok: boolean; server: string; enabled: boolean }>(
      `/ai-web/admin/mcp/global/servers/${encodeURIComponent(serverName)}/${action}`,
      { method: 'PUT', body: JSON.stringify({}) }
    );
  },

  /** 获取统一的中心 MCP 服务器列表（所有 agent 共享） */
  getCentralConfig: async () => {
    return apiRequest<{ mcpServers: Record<string, McpServerConfig> }>(
      '/ai-web/admin/mcp/config'
    );
  },

  /** 保存统一的中心 MCP 配置（自动同步到所有 agent） */
  saveCentralConfig: async (mcpServers: Record<string, McpServerConfig>) => {
    return apiRequest<{ ok: boolean; message: string; synced_agents: string[] }>(
      '/ai-web/admin/mcp/config',
      {
        method: 'PUT',
        body: JSON.stringify({ mcpServers }),
      }
    );
  },

  /** 获取指定 agent 的 MCP 服务器列表（legacy） */
  getMcpServers: async (agentDirName: string) => {
    return apiRequest<{ agent: string; mcpServers: Record<string, McpServerConfig> }>(
      `/ai-web/admin/agents/${agentDirName}/mcp`
    );
  },

  /** 保存指定 agent 的完整 MCP 配置（legacy） */
  saveMcpServers: async (agentDirName: string, mcpServers: Record<string, McpServerConfig>) => {
    return apiRequest<{ ok: boolean; message: string }>(
      `/ai-web/admin/agents/${agentDirName}/mcp`,
      {
        method: 'PUT',
        body: JSON.stringify({ mcpServers }),
      }
    );
  },
};

// ============================================================
// Skills API
// ============================================================

export interface SkillRequires {
  bins?: string[];
  env?: string[];
}

export interface SkillInstallStep {
  id: string;
  kind: string;
  packages?: string[];
}

export interface SkillInfo {
  name: string;
  display_name: string;
  version: string;
  description: string;
  author: string;
  license: string;
  keywords: string[];
  requires: SkillRequires;
  install: SkillInstallStep[];
  entry: Record<string, string>;
  has_skill_json: boolean;
  dir: string;
  /** 随包技能（src/skills 或安装目录），不是工作区 overlay，不可卸载 */
  bundled?: boolean;
}


export interface SkillFileInfo {
  name: string;
  size: number;
}

export interface SkillSourceResponse {
  name: string;
  files: SkillFileInfo[];
  skill_md: string;
  skill_json: Record<string, any> | null;
  py_sources: Record<string, string>;
  other_sources: Record<string, string>;
}

export const skillAPI = {
  /** 获取所有 skill 列表 */
  getSkills: async () => {
    return apiRequest<{ skills: SkillInfo[] }>('/ai-web/admin/skills');
  },
  /** 获取 skill 源文件内容 */
  getSkillSource: async (skillName: string) => {
    return apiRequest<SkillSourceResponse>(`/ai-web/admin/skills/${encodeURIComponent(skillName)}/source`);
  },

  /** 上传 skill 文件夹 */
  uploadSkill: async (files: FileList | { file: File; path: string }[]) => {
    const formData = new FormData();

    if (files instanceof FileList) {
      for (const file of Array.from(files)) {
        formData.append('files', file, file.webkitRelativePath || file.name);
      }
    } else {
      for (const item of files) {
        formData.append('files', item.file, item.path);
      }
    }

    const response = await fetch(`${API_BASE_URL}/ai-web/admin/skills/upload?token=${authToken}`, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Upload failed: ${response.status} ${errorText}`);
    }

    return response.json();
  },
  /** 删除 skill */
  deleteSkill: async (skillName: string) => {
    const response = await fetch(`${API_BASE_URL}/ai-web/admin/skills/${encodeURIComponent(skillName)}?token=${authToken}`, {
      method: 'DELETE',
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Delete failed: ${response.status} ${errorText}`);
    }

    return response.json();
  },
};

// ============================================================
// Scheduled Tasks API (delegated timed tasks)
// ============================================================

export interface ScheduledTask {
  id: string;
  name: string;
  prompt: string;
  workspace: string;
  delegate_agent: string;
  model_card: string;
  skills: string[];
  schedule: {
    type: 'once' | 'daily' | 'weekly' | 'interval';
    time?: string;
    weekdays?: string;
    run_at_ts?: number;
    total_seconds?: number;
  };
  enabled: boolean;
  created_at: number;
  updated_at: number;
  last_run_ts: number | null;
  last_status: string | null;
  next_run_ts: number | null;
  run_count: number;
}

export interface ScheduledExecution {
  id: string;
  task_id: string;
  task_name: string;
  started_at: number;
  ended_at: number | null;
  status: 'running' | 'success' | 'failed' | 'missed' | 'stopped' | 'deleted';
  manual?: boolean;
  session_id: string | null;
  error: string | null;
  delegate_agent?: string | null;
}

export interface NoteItem {
  id: string;
  content: string;
  scope: string;
  tags: string[];
  /** Web-relative /uploads/<file> URLs, max 8 (a screenshot-only note is valid). */
  images?: string[];
  done: boolean;
  created_at: string;
  updated_at: string;
}

export interface NotesResult {
  success: boolean;
  total?: number;
  notes?: NoteItem[];
  note?: NoteItem;
  error?: string;
}

/**
 * Operator notes, keyed by scope ("user" | "agent:<id>" | "group:<id>").
 * Backed by the same store the agent's `notes` tool reads, so a note typed in
 * the rail is visible to the agent and vice versa.
 */
export const notesAPI = {
  list: async (scope: string, q = '', limit = 50): Promise<NotesResult> => {
    const params = new URLSearchParams({ scope, limit: String(limit) });
    if (q) params.set('q', q);
    return apiRequest<NotesResult>(`/ai-web/notes?${params.toString()}`);
  },
  create: async (
    scope: string,
    content: string,
    tags: string[] = [],
    images: string[] = [],
  ): Promise<NotesResult> =>
    apiRequest<NotesResult>('/ai-web/notes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope, content, tags, images }),
    }),
  update: async (
    id: string,
    patch: { content?: string; done?: boolean; tags?: string[]; images?: string[] },
  ): Promise<NotesResult> =>
    apiRequest<NotesResult>(`/ai-web/notes/${encodeURIComponent(id)}/update`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  remove: async (id: string): Promise<NotesResult> =>
    apiRequest<NotesResult>(`/ai-web/notes/${encodeURIComponent(id)}`, { method: 'DELETE' }),
};

export const scheduledTaskAPI = {
  list: async (agentName: string) => {
    return apiRequest<{ tasks: ScheduledTask[] }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks`);
  },
  create: async (agentName: string, task: Partial<ScheduledTask>) => {
    return apiRequest<{ task: ScheduledTask }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks`, {
      method: 'POST',
      body: JSON.stringify(task),
    });
  },
  update: async (agentName: string, taskId: string, task: Partial<ScheduledTask>) => {
    return apiRequest<{ task: ScheduledTask }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/${encodeURIComponent(taskId)}`, {
      method: 'PUT',
      body: JSON.stringify(task),
    });
  },
  remove: async (agentName: string, taskId: string) => {
    return apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/${encodeURIComponent(taskId)}`, {
      method: 'DELETE',
    });
  },
  runNow: async (agentName: string, taskId: string) => {
    return apiRequest<{ task: ScheduledTask }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/${encodeURIComponent(taskId)}/run`, {
      method: 'POST',
    });
  },
  setEnabled: async (agentName: string, taskId: string, enabled: boolean) => {
    return apiRequest<{ task: ScheduledTask }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/${encodeURIComponent(taskId)}/enabled`, {
      method: 'PUT',
      body: JSON.stringify({ enabled }),
    });
  },
  executions: async (agentName: string, taskId?: string) => {
    const q = taskId ? `?task_id=${encodeURIComponent(taskId)}` : '';
    return apiRequest<{ executions: ScheduledExecution[] }>(`/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/executions${q}`);
  },
  sendFollowup: async (agentName: string, execId: string, content: string, modelCard?: string) => {
    return apiRequest<{ ok: boolean; session_id: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/executions/${encodeURIComponent(execId)}/send`,
      {
        method: 'POST',
        body: JSON.stringify({ content, model_card: modelCard || '' }),
      },
    );
  },
  stopExecution: async (agentName: string, execId: string) => {
    return apiRequest<{ execution: ScheduledExecution }>(
      `/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/executions/${encodeURIComponent(execId)}/stop`,
      { method: 'POST' },
    );
  },
  removeExecution: async (agentName: string, execId: string) => {
    return apiRequest<{ ok: boolean }>(
      `/ai-web/admin/agents/${encodeURIComponent(agentName)}/scheduled-tasks/executions/${encodeURIComponent(execId)}`,
      { method: 'DELETE' },
    );
  },
};

// ============================================================
// Parallel Task Scheduler API (M2)
// ============================================================

export interface TaskMilestone {
  id: string;
  title: string;
  prompt: string;
  verify: string;
  status: 'pending' | 'running' | 'done' | 'blocked';
  attempts: number;
  result: string;
  error: string;
  started_at: number | null;
  finished_at: number | null;
}

export interface TaskBudget {
  max_tokens: number;
  max_seconds: number;
  max_attempts: number;
}

/** M3 checkpoint, fully populated. Only a `kind === 'goal'` ever produces one. */
export interface TaskPlan {
  goal: string;
  status: string;
  spent_tokens: number;
  started_at: number | null;
  finished_at: number | null;
  blocked_reason: string;
  plan_done: number;
  plan_total: number;
  budget: TaskBudget;
  milestones: TaskMilestone[];
}

/**
 * `plan` as it actually arrives on the wire — every field optional.
 *
 * `Task.to_dict()` serialises a `plan` for *every* task, and a plain task ships
 * the empty object as its placeholder, not `null`. Declaring the field as a
 * complete `TaskPlan` let `task.plan || null` hand that `{}` straight to the
 * detail panel, where one absent key blanked the app. The gateway and the agent
 * are separate processes that may run different builds, so no field may be
 * assumed present. Decode with `utils/taskPlan.normalizeTaskPlan` before use.
 */
export type TaskPlanWire = Partial<TaskPlan> | null;

export interface ParallelTask {
  task_id: string;
  session_id: string;
  agent_id: string;
  title: string;
  worktree_path: string;
  base_dir: string;
  // 'blocked' = a goal parked on its budget / an unverified milestone. It is
  // resumable, unlike 'failed'.
  status: 'queued' | 'running' | 'waiting_approval' | 'blocked' | 'done' | 'failed' | 'aborted' | 'interrupted';
  origin: string;
  prompt: string;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  plan_done: number;
  plan_total: number;
  cost: { tokens: number; elapsed_ms: number };
  error: string;
  result_summary: string;
  kind?: 'task' | 'goal';
  /** Decode with `normalizeTaskPlan` — a plain task ships `{}`, not `null`. */
  plan?: TaskPlanWire;
}

export interface WorktreeReportFile {
  status: string;
  path: string;
}

export interface WorktreeReport {
  status: string;
  task_id?: string;
  base_ref?: string;
  base_sha?: string;
  branch?: string;
  worktree_path?: string;
  stat?: string;
  files?: WorktreeReportFile[];
  commits?: string[];
  insertions?: number;
  deletions?: number;
  message?: string;
}

export const taskAPI = {
  list: async (agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string; tasks: ParallelTask[] }>(`/tasks${q}`);
  },
  submit: async (body: {
    title: string;
    prompt: string;
    agent_id?: string;
    base_dir?: string;
    use_worktree?: boolean;
    // M3 goals: kind='goal' + milestones[] (strings or {title,verify}) + budget.
    kind?: 'task' | 'goal';
    goal?: string;
    milestones?: Array<string | { title?: string; prompt?: string; verify?: string }>;
    budget?: { max_tokens?: number; max_seconds?: number; max_attempts?: number };
  }) => {
    return apiRequest<{ status: string; task: ParallelTask }>(`/tasks`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },
  get: async (taskId: string, agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string; task: ParallelTask }>(`/tasks/${encodeURIComponent(taskId)}${q}`);
  },
  abort: async (taskId: string, agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string; task?: ParallelTask }>(`/tasks/${encodeURIComponent(taskId)}/abort${q}`, {
      method: 'POST',
    });
  },
  approve: async (taskId: string, approved: boolean, agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string; task?: ParallelTask }>(`/tasks/${encodeURIComponent(taskId)}/approve${q}`, {
      method: 'POST',
      body: JSON.stringify({ approved }),
    });
  },
  /** M3 — continue a parked goal from its checkpoint. */
  resume: async (taskId: string, agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string; task?: ParallelTask }>(`/tasks/${encodeURIComponent(taskId)}/resume${q}`, {
      method: 'POST',
    });
  },
  remove: async (taskId: string, agentId?: string) => {
    const q = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : '';
    return apiRequest<{ status: string }>(`/tasks/${encodeURIComponent(taskId)}${q}`, {
      method: 'DELETE',
    });
  },
  // M1 worktree change-report / merge-decision surface
  worktreeList: async (repo: string) => {
    return apiRequest<{ status: string; repo: string; worktrees: any[] }>(
      `/tasks/worktree?repo=${encodeURIComponent(repo)}`,
    );
  },
  worktreeReport: async (taskId: string, repo: string) => {
    return apiRequest<WorktreeReport>(
      `/tasks/worktree/${encodeURIComponent(taskId)}/report?repo=${encodeURIComponent(repo)}`,
    );
  },
  worktreeMerge: async (taskId: string, repo: string, strategy: string = 'squash') => {
    return apiRequest<any>(
      `/tasks/worktree/${encodeURIComponent(taskId)}/merge?repo=${encodeURIComponent(repo)}`,
      { method: 'POST', body: JSON.stringify({ strategy }) },
    );
  },
  worktreeDiscard: async (taskId: string, repo: string) => {
    return apiRequest<any>(
      `/tasks/worktree/${encodeURIComponent(taskId)}/discard?repo=${encodeURIComponent(repo)}`,
      { method: 'POST' },
    );
  },
};

// ============================================================
// Role Cards API
// ============================================================

export interface CardInfo {
  name: string;
  title: string;
  description: string;
  tags: string[];
  char_count: number;
}

export const roleCardAPI = {
  getCards: () => apiRequest<{ cards: CardInfo[] }>('/ai-web/admin/role-cards'),
  getCard: (name: string) => apiRequest<{ name: string; content: string }>(`/ai-web/admin/role-cards/${name}`),
  saveCard: (name: string, content: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/role-cards/${name}`, {
      method: 'PUT',
      body: JSON.stringify({ content }),
    }),
  deleteCard: (name: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/role-cards/${name}`, { method: 'DELETE' }),
  assignToAgent: (agentName: string, cardName: string, content: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${agentName}/role-prompt`, {
      method: 'PUT',
      body: JSON.stringify({ content, card_name: cardName }),
    }),
  unassignFromAgent: (agentName: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${agentName}/role-prompt`, { method: 'DELETE' }),
};

// ============================================================
// Collab Cards API
// ============================================================

export const collabCardAPI = {
  getCards: () => apiRequest<{ cards: CardInfo[] }>('/ai-web/admin/collab-cards'),
  getCard: (name: string) => apiRequest<{ name: string; content: string }>(`/ai-web/admin/collab-cards/${name}`),
  saveCard: (name: string, content: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/collab-cards/${name}`, {
      method: 'PUT',
      body: JSON.stringify({ content }),
    }),
  deleteCard: (name: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/collab-cards/${name}`, { method: 'DELETE' }),
};

export interface CollabBoardStep {
  title: string;
  detail?: string;
  status?: 'pending' | 'doing' | 'done' | 'blocked';
}

export interface CollabBoardItem {
  id: string;
  collab_id: string;
  task_id?: string;
  task_name?: string;
  agent_id: string;
  item_type: string;
  item_key?: string;
  title: string;
  content: string;
  status: string;
  progress: number;
  visibility: 'public' | 'private';
  latest_tool_name?: string | null;
  latest_tool_summary?: string | null;
  extra?: {
    steps?: CollabBoardStep[];
    [key: string]: any;
  };
  created_at?: string;
  updated_at?: string;
}

export interface CollabBoardTask {
  task_id: string;
  task_name: string;
  created_by?: string;
  status?: 'active' | 'done' | 'archived';
  progress?: number;
  created_at?: string;
  started_at?: string;
  ended_at?: string | null;
  updated_at?: string;
  closed_at?: string | null;
  duration_seconds?: number;
  member_count?: number;
  item_count?: number;
}

export interface CollabTaskParticipant {
  agent_id: string;
  name: string;
  state: 'invited' | 'accepted' | 'declined';
  invited_at?: string | null;
  responded_at?: string | null;
}

/** Payload of a [[COLLAB_TASK]] card message (group chat or DM). */
export interface CollabTaskCardPayload {
  v?: number;
  id: string;
  kind: 'invite' | 'assign' | 'progress' | 'discussion' | 'done';
  collab_id: string;
  title: string;
  summary?: string;
  card?: string;
  card_id?: string;
  group_id?: string;
  status?: string;
  participants?: CollabTaskParticipant[];
  agent_id?: string;
  agent_name?: string;
}

/** A file or image attached to a collaboration task (stored on the board). */
export interface CollabBoardAttachment {
  id: string;
  url: string;
  name: string;
  size: string;
  kind: 'image' | 'file' | 'video' | 'folder' | 'voice';
  uploader?: string;
  note?: string;
  created_at?: string;
}

/** Everything the single-task window renders (board_summary on the backend). */
export interface CollabBoardSummary {
  collab_id: string;
  task: CollabBoardTask & { extra?: Record<string, any> };
  title: string;
  status: string;
  progress: number;
  board_rev: number;
  card: string;
  /** The project's working directory, filled in by the PM — where the task's files live. */
  project_dir?: string;
  skills: string[];
  files: string[];
  attachments: CollabBoardAttachment[];
  participants: CollabTaskParticipant[];
  items: Record<string, CollabBoardItem[]>;
}

/** One shell the machine has, as the terminal picker shows it. */
export interface TerminalShellProfile {
  id: string;
  label: string;
  path: string;
  kind?: string;
}

/** The right panel's terminal: a shell on this machine, hosted by the launcher (not the
 *  agent), so it works with the agent stopped. Output is polled — `read` returns everything
 *  since the offset the caller last saw. */
export const terminalAPI = {
  /** Which shells this machine can run — the panel's picker offers exactly these. */
  shells: (name: string) =>
    apiRequest<{ ok: boolean; shells: TerminalShellProfile[]; default: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/shells`,
      { method: 'POST', body: JSON.stringify({}) },
    ),
  open: (name: string, terminalId: string, root?: string, cwd?: string, shell?: string) =>
    apiRequest<{ ok: boolean; terminal_id: string; cwd: string; shell: string; shell_id?: string; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/open`,
      { method: 'POST', body: JSON.stringify({ terminal_id: terminalId, root, cwd, shell }) },
    ),
  write: (name: string, terminalId: string, text: string) =>
    apiRequest<{ ok: boolean; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/write`,
      { method: 'POST', body: JSON.stringify({ terminal_id: terminalId, text }) },
    ),
  interrupt: (name: string, terminalId: string) =>
    apiRequest<{ ok: boolean; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/interrupt`,
      { method: 'POST', body: JSON.stringify({ terminal_id: terminalId }) },
    ),
  close: (name: string, terminalId: string) =>
    apiRequest<{ ok: boolean }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/close`,
      { method: 'POST', body: JSON.stringify({ terminal_id: terminalId }) },
    ),
  read: (name: string, terminalId: string, since: number) =>
    apiRequest<{ ok: boolean; chunk: string; offset: number; running: boolean; return_code?: number | null }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/terminal/read`,
      { method: 'POST', body: JSON.stringify({ terminal_id: terminalId, since }) },
    ),
};

export interface SharedBrowserFrame {
  ok: boolean;
  error?: string;
  code?: string;
  session_id?: string;
  png?: string;
  jpeg?: string;
  frame_id?: string;
  document_id?: string;
  unchanged?: boolean;
  refresh?: boolean;
  url?: string;
  title?: string;
  captured_at?: number;
  headed?: boolean;
  window_note?: string;
  control?: { paused: boolean; mine: boolean; available: boolean };
  viewport?: { width: number; height: number };
  active_tab?: string;
  tabs?: Array<{ id: string; url: string; active: boolean }>;
  last_action?: { kind?: string; at?: number; point?: { x: number; y: number } };
}

export type BrowserInput =
  | { kind: 'click'; x: number; y: number; double?: boolean }
  | { kind: 'move'; x: number; y: number }
  | { kind: 'drag'; x: number; y: number; endX: number; endY: number }
  | { kind: 'wheel'; x: number; y: number; dx: number; dy: number }
  | { kind: 'text'; text: string }
  | { kind: 'key'; key: string }
  | { kind: 'navigate'; url: string }
  | { kind: 'resize'; width: number; height: number }
  | { kind: 'back' | 'forward' | 'reload' }
  | { kind: 'tab' | 'close_tab'; tab: string };

/** The built-in browser: one Playwright session in the launcher, shared with the agent's
 *  browser_* tools — the panel shows its frames, so both look at the same page. */
export const browserAPI = {
  /** Start (or reuse) the session. Ids are chosen by the caller; `agent-<id>` is the agent's.
   *  `headless` unset means "prefer a real window on the launcher's machine" (and report
   *  `headed` + `window_note` either way). */
  open: (name: string, sessionId: string, headless?: boolean) =>
    apiRequest<{
      ok: boolean;
      session_id: string;
      reused?: boolean;
      headed?: boolean;
      headless?: boolean;
      window_note?: string;
      error?: string;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/browser/open`, {
      method: 'POST',
      body: JSON.stringify(headless === undefined ? { session_id: sessionId } : { session_id: sessionId, headless }),
    }),
  navigate: (name: string, sessionId: string, url: string) =>
    apiRequest<{ ok: boolean; url: string; title: string; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/navigate`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId, url }) },
    ),
  back: (name: string, sessionId: string) =>
    apiRequest<{ ok: boolean; url: string; title: string; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/back`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId }) },
    ),
  click: (name: string, sessionId: string, x: number, y: number) =>
    apiRequest<{ ok: boolean; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/click`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId, x, y }) },
    ),
  type: (name: string, sessionId: string, text: string, submit = false) =>
    apiRequest<{ ok: boolean; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/type`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId, text, submit }) },
    ),
  press: (name: string, sessionId: string, key: string) =>
    apiRequest<{ ok: boolean; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/press`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId, key }) },
    ),
  frame: (name: string, sessionId: string, frameId?: string, owner?: string) =>
    apiRequest<SharedBrowserFrame>(`/ai-web/admin/agents/${encodeURIComponent(name)}/browser/frame`, {
      method: 'POST',
      body: JSON.stringify({ session_id: sessionId, frame_id: frameId, owner }),
    }),
  control: (name: string, sessionId: string, owner: string, op: 'take' | 'release' | 'detach') =>
    apiRequest<SharedBrowserFrame>(`/ai-web/admin/agents/${encodeURIComponent(name)}/browser/control`, {
      method: 'POST',
      keepalive: op === 'detach',
      body: JSON.stringify({ session_id: sessionId, owner, op }),
    }),
  input: (name: string, sessionId: string, owner: string, sequence: number, documentId: string,
          frameId: string | undefined, events: BrowserInput[]) =>
    apiRequest<SharedBrowserFrame>(`/ai-web/admin/agents/${encodeURIComponent(name)}/browser/input`, {
      method: 'POST',
      body: JSON.stringify({ session_id: sessionId, owner, sequence, document_id: documentId, frame_id: frameId, events }),
    }),
  screenshot: (name: string, sessionId: string, fullPage = false) =>
    apiRequest<{ ok: boolean; png?: string; url?: string; title?: string; error?: string }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/screenshot`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId, full_page: fullPage }) },
    ),
  /**
   * Load a cookie export into the agent's browser (the same Playwright profile the
   * `browser_*` tools and the Playwright MCP drive). Electron sends the file `path` it just
   * picked; the web build sends the file's `text`. The reply echoes the parsed cookies so the
   * panel can mirror them into its own webview, which is a different Chromium.
   */
  importCookies: (name: string, sessionId: string, source: { path?: string; text?: string }) =>
    apiRequest<{
      ok: boolean;
      error?: string;
      session_id?: string;
      added?: number;
      total?: number;
      failed?: string[];
      parsed?: number;
      skipped?: string[];
      skipped_total?: number;
      source?: string;
      cookies?: Array<Record<string, unknown>>;
    }>(`/ai-web/admin/agents/${encodeURIComponent(name)}/browser/cookies/import`, {
      method: 'POST',
      body: JSON.stringify({ session_id: sessionId, ...source }),
    }),
  close: (name: string, sessionId: string) =>
    apiRequest<{ ok: boolean }>(
      `/ai-web/admin/agents/${encodeURIComponent(name)}/browser/close`,
      { method: 'POST', body: JSON.stringify({ session_id: sessionId }) },
    ),
};

export const nodesAPI = {
  /** This machine's own LAN addresses (the invite panel names one of them). */
  localAddresses: () =>
    apiRequest<{ ok: boolean; addresses: string[]; hostname?: string }>('/ai-web/node/local-addresses'),
  /** Show a short-lived pairing code for another machine to submit. */
  startPairing: () => apiRequest<{ code: string; expires_in: number }>('/node/pair/code', { method: 'POST' }),

  /** Machines waiting to be let in. */
  listPairingRequests: () =>
    apiRequest<{ requests: { id: string; name: string; requested_at: number }[] }>('/node/pair/requests'),

  /** Approve mints the peer's scoped token; reject closes the ask. */
  decidePairing: (requestId: string, action: 'approve' | 'reject') =>
    apiRequest<{ ok: boolean; status: string; peer_id?: string; token?: string; scopes?: string[] }>(
      `/node/pair/${encodeURIComponent(requestId)}/decide`,
      { method: 'POST', body: JSON.stringify({ action }) },
    ),

  /** Machines already paired with this deployment. */
  listPeers: () =>
    apiRequest<{
      peers: {
        id: string;
        name: string;
        scopes: string[];
        created_at: number;
        /** Null until this peer's token authenticates once — the fact that tells a live pairing
         *  from a dead one, and the one whose absence made an accidental unpair unfindable. */
        last_seen_at: number | null;
        revoked: boolean;
      }[];
    }>('/node/peers'),

  /** Cut a machine off; its token stops working immediately. */
  revokePeer: (peerId: string) =>
    apiRequest<{ ok: boolean; peer_id: string }>(`/node/peers/${encodeURIComponent(peerId)}`, { method: 'DELETE' }),
};

export const groupsAPI = {
  /** Pending asks to join a private group (members only). */
  listJoinRequests: (groupId: string) =>
    apiRequest<{
      count: number;
      requests: { id: string; user_id: string; message: string; created_at: string }[];
    }>(`/groups/${encodeURIComponent(groupId)}/join-requests`),

  /** Owner decides: approving writes the membership on the backend. */
  decideJoinRequest: (groupId: string, requestId: string, action: 'approve' | 'reject') =>
    apiRequest<{ ok: boolean; request_id: string; status: string; user_id: string }>(
      `/groups/${encodeURIComponent(groupId)}/join-requests/${encodeURIComponent(requestId)}`,
      { method: 'POST', body: JSON.stringify({ action }) },
    ),

  /** Ask to join a private group (public ones need no approval). */
  requestJoin: (groupId: string, message = '') =>
    apiRequest<{ ok: boolean; request_id: string; status: string; existing?: boolean }>(
      `/groups/${encodeURIComponent(groupId)}/join-request`,
      { method: 'POST', body: JSON.stringify({ message }) },
    ),
};

export const windowCardAPI = {
  /** Answer an agent-sent window card (form submit, confirm, decline). */
  respond: (
    cardId: string,
    payload: { messageId: string; actionId?: string; values?: Record<string, any> }
  ) =>
    apiRequest<{
      ok: boolean;
      card_id: string;
      action_id: string;
      values: Record<string, any>;
      state: string;
      scope: 'group' | 'dm';
      message_id: string;
      agent_notified: boolean;
    }>(`/window-cards/${encodeURIComponent(cardId)}/respond`, {
      method: 'POST',
      body: JSON.stringify({
        message_id: payload.messageId,
        action_id: payload.actionId || 'submit',
        values: payload.values || {},
      }),
    }),
};

export const collabBoardAPI = {
  /** Post into a task's own thread (the task window) — never into a group. */
  postTaskMessage: (
    taskId: string,
    content: string,
    attachments?: { url: string; name?: string; size?: string; type?: string }[],
  ) =>
    apiRequest<{ ok: boolean; collab_id: string; item_id?: string; notified: string[] }>(
      `/ai-web/collab-board/tasks/${encodeURIComponent(taskId)}/messages`,
      { method: 'POST', body: JSON.stringify({ content, attachments: attachments || [] }) },
    ),

  listTasks: () => {
    return apiRequest<{ tasks: CollabBoardTask[]; count: number }>(`/ai-web/collab-board/tasks`);
  },
  taskSummary: (taskId: string) =>
    apiRequest<CollabBoardSummary>(`/ai-web/collab-board/tasks/${encodeURIComponent(taskId)}/summary`),
  createTask: (payload: { task_name: string; created_by?: string }) =>
    apiRequest<{ ok: boolean; task: CollabBoardTask }>('/ai-web/collab-board/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateTask: (taskId: string, payload: { task_name?: string; progress?: number; status?: 'active' | 'done' | 'archived' }) =>
    apiRequest<{ ok: boolean; task: CollabBoardTask }>(`/ai-web/collab-board/tasks/${encodeURIComponent(taskId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  listItems: (collabId: string, agentId = '', scope: 'public' | 'all' = 'public') => {
    const qs = new URLSearchParams();
    qs.set('collab_id', collabId);
    if (agentId) qs.set('agent_id', agentId);
    qs.set('scope', scope);
    return apiRequest<{ items: CollabBoardItem[]; count: number }>(`/ai-web/collab-board/items?${qs.toString()}`);
  },
  upsertItem: (item: {
    collab_id: string;
    task_name?: string;
    agent_id: string;
    item_type?: string;
    item_key?: string;
    title?: string;
    content?: string;
    status?: string;
    progress?: number;
    visibility?: 'public' | 'private';
    latest_tool_name?: string;
    latest_tool_summary?: string;
    extra?: {
      steps?: CollabBoardStep[];
      [key: string]: any;
    };
  }) => apiRequest<{ ok: boolean; item: CollabBoardItem }>('/ai-web/collab-board/items', {
    method: 'POST',
    body: JSON.stringify(item),
  }),
  postDiscussion: (payload: {
    collab_id: string;
    task_name?: string;
    agent_id: string;
    title: string;
    content: string;
  }) => apiRequest<{ ok: boolean; item: CollabBoardItem }>('/ai-web/collab-board/discussions', {
    method: 'POST',
    body: JSON.stringify(payload),
  }),
  deleteItem: (itemId: string) =>
    apiRequest<{ ok: boolean; deleted: boolean }>(`/ai-web/collab-board/items/${encodeURIComponent(itemId)}`, {
      method: 'DELETE',
    }),
  deleteTask: (taskId: string) =>
    apiRequest<{ ok: boolean; deleted: boolean; task_id: string; items_removed: number }>(`/ai-web/collab-board/tasks/${encodeURIComponent(taskId)}`, {
      method: 'DELETE',
    }),
  savePlanSnapshot: (payload: {
    collab_id: string;
    content: string;
    title?: string;
    agent_id: string;
  }) => apiRequest<{ ok: boolean; snapshot: PlanSnapshot }>('/ai-web/collab-board/plan-snapshots', {
    method: 'POST',
    body: JSON.stringify(payload),
  }),
  listPlanSnapshots: (collabId: string) =>
    apiRequest<{ ok: boolean; snapshots: PlanSnapshot[]; count: number }>(`/ai-web/collab-board/plan-snapshots/${encodeURIComponent(collabId)}`),
};

export interface PlanSnapshot {
  filename: string;
  saved_at: string;
  title: string;
  content: string;
  size: number;
  collab_id: string;
}

// ============================================================
// Model Cards API
// ============================================================

export interface ModelCardInfo {
  name: string;
  title: string;
  // api_protocol: API 协议类型 (openai | openai_responses | openai_compat | anthropic | google)
  api_protocol: string;
  // provider: 模型供应商（厂商）名称，用于 UI 展示/分组
  provider?: string;
  model_name: string;
  base_url: string;
  token_max: number;
  tool_output_max_chars?: number; // Per-tool-call output char limit (0=no limit, default 50000)
  temperature: number;
  frequency_penalty?: number;
  presence_penalty?: number;
  top_k?: number;
  is_think?: boolean;
  is_image: boolean;
  is_audio: boolean;
  is_video: boolean;
  is_audio_output: boolean;
  is_image_output: boolean;
  audio_output_voice?: string;
  /** ASR wire protocol: stepfun_sse (default) | openai_transcriptions */
  asr_protocol?: string;
  /** System-seeded card (e.g. builtin Whisper); shown in voice picker. */
  is_builtin?: boolean;
  /** When set (e.g. "whisper"), runtime rewrites base_url to the live plugin service. */
  builtin_service?: string;
  /** When true on an ASR card, Agent Web Auto STT / Runner fallback may use this card. */
  auto_asr?: boolean;
  /** When true, this ASR card is used for group-chat speech-to-text. */
  group_asr?: boolean;
  tool_call_mode?: 'auto' | 'native' | 'xml';
  render_mode?: 'full' | 'strict'; // full=显示全部, strict=仅显示<to_user>
  enable_repetition_check?: boolean;
  /** When false, the model is hidden from the Agent Web model switcher. */
  enabled?: boolean;
  /**
   * Workspace default model card. Exactly one card carries this flag; it is the
   * fallback for an agent that has no model card of its own (chat & parallel tasks).
   */
  is_default?: boolean;
}

export interface ModelCardDetail extends ModelCardInfo {
  api_key: string;
}

export const modelCardAPI = {
  getCards: () => apiRequest<{ cards: ModelCardInfo[] }>('/ai-web/admin/model-cards'),
  getCard: (name: string) => apiRequest<{ name: string; card: ModelCardDetail }>(`/ai-web/admin/model-cards/${name}`),
  saveCard: (name: string, card: Partial<ModelCardDetail>) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/model-cards/${name}`, {
      method: 'PUT',
      body: JSON.stringify(card),
    }),
  deleteCard: (name: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/model-cards/${name}`, { method: 'DELETE' }),
  assignToAgent: (agentName: string, cardName: string, card: ModelCardDetail) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${agentName}/model-card`, {
      method: 'PUT',
      body: JSON.stringify({ ...card, card_name: cardName }),
    }),
  unassignFromAgent: (agentName: string) =>
    apiRequest<{ ok: boolean }>(`/ai-web/admin/agents/${agentName}/model-card`, { method: 'DELETE' }),
};

// ---------------------------------------------------------------------------
// Git — the user's own click path (the agent has separate `git.*` tools)
// ---------------------------------------------------------------------------

export interface GitFileEntry {
  path: string;
  /** Index or worktree column from porcelain v2: M/A/D/R/U/?… */
  status: string;
  orig_path?: string | null;
}

export interface GitCounts {
  staged: number;
  unstaged: number;
  untracked: number;
  conflicts: number;
  /** Every path that differs from HEAD, counted once. */
  total: number;
}

export interface GitStatus {
  is_repo: boolean;
  cwd?: string;
  repo_root?: string | null;
  name?: string;
  branch?: string | null;
  detached?: boolean;
  /** The branch has no commits yet (`branch.oid (initial)`). */
  initial?: boolean;
  head_sha?: string;
  upstream?: string | null;
  ahead?: number;
  behind?: number;
  staged?: GitFileEntry[];
  unstaged?: GitFileEntry[];
  untracked?: GitFileEntry[];
  conflicts?: GitFileEntry[];
  counts?: GitCounts;
  stash_count?: number;
  in_progress?: { merge: boolean; rebase: boolean; cherry_pick: boolean; revert: boolean };
  remotes?: Array<{ name: string; url: string }>;
  error?: string;
}

export interface GitBranch {
  name: string;
  sha: string;
  /** Committer date in seconds — the picker localizes the relative time. */
  ts: number;
  author?: string;
  subject?: string;
  upstream?: string | null;
  ahead?: number;
  behind?: number;
  /** The upstream is gone (deleted on the remote). */
  gone?: boolean;
  current?: boolean;
  remote?: string;
}

export interface GitBranchList {
  ok?: boolean;
  code?: string;
  error?: string;
  repo_root?: string;
  current: string | null;
  default_branch: string | null;
  local: GitBranch[];
  remote: GitBranch[];
}

export interface GitDiffLine {
  type: 'context' | 'insert' | 'delete' | 'collapse';
  old_lineno?: number | null;
  new_lineno?: number | null;
  text: string;
  count?: number;
  hidden?: unknown[];
}

export interface GitDiff {
  path: string;
  status: string;
  additions: number;
  deletions: number;
  oversized?: boolean;
  lines: GitDiffLine[];
  error?: string;
}

/**
 * Result of a git command. A refusal is not an HTTP error: `code` is what the UI
 * branches on (`dirty_worktree` → offer to stash, `non_fast_forward` → offer a
 * pull, `locked` → retry), and `hint` names the suggested next step.
 */
export interface GitResult {
  ok: boolean;
  code?: string;
  error?: string;
  hint?: string;
  stashed?: boolean;
  unstashed?: boolean;
  branch?: string;
  sha?: string;
  conflicts?: string[];
  via?: 'merge' | 'autostash';
  paths?: string[];
  removed?: string[];
  restored?: string[];
  counts?: GitCounts;
}

export interface GitSyncTask {
  ok: boolean;
  task_id: string;
  op: 'fetch' | 'pull' | 'push';
  status: 'pending' | 'running' | 'completed' | 'failed';
  code?: string;
  error?: string;
  hint?: string;
  mode?: 'fast_forward' | 'merge' | 'up_to_date';
  conflicts?: string[];
  via?: 'merge' | 'autostash';
  ahead?: number;
  behind?: number;
  /** True when this answers a second click while the same op was still running. */
  reused?: boolean;
}

const _rootQuery = (root?: string) => (root ? `?root=${encodeURIComponent(root)}` : '');

/** Answer of the mode-switch worktree prepare (one stable worktree per root). */
export interface GitWorktreePrepared extends GitResult {
  id?: string;
  created?: boolean;
  worktree_path?: string;
  base_ref?: string;
}

export const gitAPI = {
  /** Branch, upstream, ahead/behind and uncommitted counts for the status bar. */
  status: (name: string, root?: string) =>
    apiRequest<GitStatus>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/status${_rootQuery(root)}`),

  /** Local + remote branches with their last commit, for the branch picker. */
  branches: (name: string, root?: string) =>
    apiRequest<GitBranchList>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/branches${_rootQuery(root)}`),

  /** One file's diff; same `lines[]` shape as `fs/session-diff` (same viewer). */
  diff: (name: string, path: string, root?: string, opts?: { mode?: 'worktree' | 'staged'; collapse?: boolean }) => {
    const q = encodeURIComponent(path || '');
    const r = root ? `&root=${encodeURIComponent(root)}` : '';
    const m = `&mode=${encodeURIComponent(opts?.mode || 'worktree')}`;
    const c = opts?.collapse === false ? '&collapse=0' : '';
    return apiRequest<GitDiff>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/diff?path=${q}${r}${m}${c}`);
  },

  /** Initialise a repository where the workspace has none. */
  init: (name: string, root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/init`, {
      method: 'POST',
      body: JSON.stringify({ root }),
    }),

  /** Prepare (create or reuse) the Local/Worktree mode-switch worktree for a root. */
  prepareWorktree: (name: string, root: string) =>
    apiRequest<GitWorktreePrepared>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/worktree`, {
      method: 'POST',
      body: JSON.stringify({ root }),
    }),

  /** Switch branch; `stash_dirty` is the user's answer to a `dirty_worktree` refusal. */
  checkout: (
    name: string,
    body: { branch: string; root?: string; create?: boolean; base?: string; stash_dirty?: boolean },
  ) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/checkout`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  deleteBranch: (name: string, branch: string, root?: string, force?: boolean) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/branch/delete`, {
      method: 'POST',
      body: JSON.stringify({ branch, root, force }),
    }),

  stage: (name: string, paths: string[], root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/stage`, {
      method: 'POST',
      body: JSON.stringify({ paths, root }),
    }),

  unstage: (name: string, paths: string[], root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/unstage`, {
      method: 'POST',
      body: JSON.stringify({ paths, root }),
    }),

  /** Throw away local changes; `confirm_untracked` is required to delete new files. */
  discard: (name: string, paths: string[], root?: string, confirmUntracked?: boolean) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/discard`, {
      method: 'POST',
      body: JSON.stringify({ paths, root, confirm_untracked: confirmUntracked }),
    }),

  commit: (name: string, title: string, description: string, root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/commit`, {
      method: 'POST',
      body: JSON.stringify({ title, description, root }),
    }),

  /** Undo the last commit when it has not reached a remote. */
  undoCommit: (name: string, root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/undo-commit`, {
      method: 'POST',
      body: JSON.stringify({ root }),
    }),

  /** `git merge --abort` — the way out of a conflicted pull. */
  mergeAbort: (name: string, root?: string) =>
    apiRequest<GitResult>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/merge/abort`, {
      method: 'POST',
      body: JSON.stringify({ root }),
    }),

  // The three network ops answer immediately with a task; poll `syncStatus`.
  fetch: (name: string, body: { root?: string; remote?: string } = {}) =>
    apiRequest<GitSyncTask>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/fetch`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  pull: (name: string, body: { root?: string; remote?: string; branch?: string; autostash?: boolean } = {}) =>
    apiRequest<GitSyncTask>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/pull`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  push: (
    name: string,
    body: { root?: string; remote?: string; branch?: string; set_upstream?: boolean; force_with_lease?: boolean } = {},
  ) =>
    apiRequest<GitSyncTask>(`/ai-web/admin/agents/${encodeURIComponent(name)}/git/push`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  syncStatus: (taskId: string) =>
    apiRequest<GitSyncTask>(`/ai-web/admin/git/sync/status?task_id=${encodeURIComponent(taskId)}`),
};

export interface AgentSession {
  id: string;
  title: string;
  preview: string;
  current: boolean;
  /** External-ingress primary session (Telegram/Feishu/group, etc.). */
  primary?: boolean;
  /** Session start time (ISO). */
  created_at?: string | null;
  /** Last activity time (ISO). */
  last_updated?: string | null;
  /** Hidden from interactive sidebar when ``scheduled_task``. */
  origin?: string | null;
}

export interface AgentSessionData {
  id: string;
  /** Pane-scoped model card override; falls back to agent default when absent. */
  model_card?: string | null;
  messages: Array<{
    role: string;
    content: string;
    type?: string;
    timestamp?: string;
    message_id?: string;
    images?: string[];
    attachments?: Array<{ name: string; size: string; url?: string; type: string }>;
  }>;
  events: Array<{
    type: string;
    data: any;
    timestamp?: string;
  }>;
  /**
   * Messages removed from the LLM context by context compression but kept
   * on disk for UI display inside a collapsible "已归档" section. Same
   * shape as `messages`.
   */
  archived_messages?: Array<{
    role: string;
    content: string;
    type?: string;
    timestamp?: string;
    message_id?: string;
    images?: string[];
    attachments?: Array<{ name: string; size: string; url?: string; type: string }>;
  }>;
  /**
   * Events removed alongside archived_messages (thought / tool_call /
   * tool_result / etc.). Rendered as workflow blocks when the user
   * expands the archived section.
   */
  archived_events?: Array<{
    type: string;
    data: any;
    timestamp?: string;
  }>;
  last_updated?: string;
  created_at?: string;
}

export const agentSessionAPI = {
  /** Get session list for an agent */
  getSessionList: async (agentId: string, offset: number = 0, limit: number = 100) => {
    return apiRequest<{
      agent_id: string;
      current_session_id: string;
      sessions: AgentSession[];
      has_more: boolean;
    }>(`/ai-web/agent-sessions/${agentId}/list?offset=${offset}&limit=${limit}`);
  },

  /**
   * Get the agent's current session ID + first page of messages in one request.
   * Replaces the previous getSessionList → getSessionHistoryPaged two-step flow.
   */
  getCurrentSession: async (agentId: string, offset: number = 0, limit: number = 50) => {
    return apiRequest<{
      agent_id: string;
      current_session_id: string | null;
      session: (AgentSessionData & {
        total_messages: number;
        total_events: number;
        has_more: boolean;
      }) | null;
    }>(`/ai-web/agent-sessions/${agentId}/current?offset=${offset}&limit=${limit}`);
  },

  /** Get full session history */
  getSessionHistory: async (agentId: string, sessionId: string) => {
    return apiRequest<{
      agent_id: string;
      session: AgentSessionData;
    }>(`/ai-web/agent-sessions/${agentId}/${sessionId}`);
  },

  /**
   * Get paginated session history (newest first, offset=0 = most recent).
   *
   * `beforeId` anchors the page to a message identity (the oldest message the
   * caller already holds) and returns the `limit` messages strictly older than
   * it. Preferred over `offset` for scroll-up: `offset` counts from the tail,
   * so it silently re-aims backwards whenever the live turn appends messages,
   * which makes consecutive pages overlap and render the same bubble twice.
   */
  getSessionHistoryPaged: async (
    agentId: string,
    sessionId: string,
    offset: number = 0,
    limit: number = 50,
    beforeId?: string,
  ) => {
    const anchor = (beforeId || '').trim();
    return apiRequest<{
      agent_id: string;
      session: AgentSessionData & {
        total_messages: number;
        total_events: number;
        has_more: boolean;
      };
    }>(
      `/ai-web/agent-sessions/${agentId}/${sessionId}/paged?offset=${offset}&limit=${limit}`
      + (anchor ? `&before_id=${encodeURIComponent(anchor)}` : '')
    );
  },

  /** Delete a history session */
  deleteSession: async (agentId: string, sessionId: string) => {
    return apiRequest<{ message: string; session_id: string }>(
      `/ai-web/agent-sessions/${agentId}/${sessionId}/delete`,
      { method: 'POST' }
    );
  },

  /** Persist a user-chosen session title (sticky / title_locked on disk). */
  renameSession: async (agentId: string, sessionId: string, title: string) => {
    return apiRequest<{ ok: boolean; session_id: string; title: string }>(
      `/ai-web/agent-sessions/${agentId}/${sessionId}/rename`,
      {
        method: 'POST',
        body: JSON.stringify({ title }),
      }
    );
  },

  /**
   * Fuzzy search across the agent's session messages — matches user input
   * and agent non-tool-flow text. Returns one entry per session with up
   * to 3 short context snippets.
   */
  searchSessions: async (agentId: string, query: string, limit: number = 50) => {
    const params = new URLSearchParams({ q: query, limit: String(limit) });
    return apiRequest<{
      agent_id: string;
      query: string;
      results: Array<{
        id: string;
        title: string;
        matches: Array<{ role: 'user' | 'assistant'; snippet: string; timestamp?: string }>;
        last_updated?: string | null;
        created_at?: string | null;
      }>;
    }>(`/ai-web/agent-sessions/${agentId}/search?${params.toString()}`);
  },

  /** Upload an image for chat */
  uploadImage: async (agentId: string, file: File) => {
    const formData = new FormData();
    formData.append('file', file);

    const url = `${API_BASE_URL}/ai-web/agent-sessions/${agentId}/upload-image?token=${authToken}`;
    const response = await fetch(url, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Upload failed: ${response.status} ${errorText}`);
    }

    return response.json() as Promise<{
      path: string;
      filename: string;
      url: string;
    }>;
  },

  /** Text-to-speech via agent's voice.tts_card */
  synthesize: async (agentId: string, text: string) => {
    return apiRequest<{
      url: string;
      path?: string;
      mime?: string;
      filename?: string;
    }>(`/ai-web/agent-sessions/${agentId}/synthesize`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    });
  },

  /** Speech-to-text via agent's voice.asr_card. */
  transcribe: async (agentId: string, file: Blob | File, opts?: { language?: string; filename?: string }) => {
    const formData = new FormData();
    const name =
      opts?.filename ||
      (file instanceof File && file.name) ||
      `voice_${Date.now()}.webm`;
    formData.append('file', file, name);
    if (opts?.language) formData.append('language', opts.language);

    const url = `${API_BASE_URL}/ai-web/agent-sessions/${agentId}/transcribe?token=${authToken}`;
    const response = await fetch(url, {
      method: 'POST',
      headers: authToken ? { Authorization: `Bearer ${authToken}` } : undefined,
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Transcribe failed: ${response.status} ${errorText}`);
    }

    return response.json() as Promise<{ text: string; language?: string }>;
  },

  /** Group-chat speech-to-text via the model card with group_asr=true. */
  groupTranscribe: async (file: Blob | File, opts?: { language?: string; filename?: string }) => {
    const formData = new FormData();
    const name =
      opts?.filename ||
      (file instanceof File && file.name) ||
      `voice_${Date.now()}.webm`;
    formData.append('file', file, name);
    if (opts?.language) formData.append('language', opts.language);

    const url = `${API_BASE_URL}/ai-web/group-transcribe?token=${authToken}`;
    const response = await fetch(url, {
      method: 'POST',
      headers: authToken ? { Authorization: `Bearer ${authToken}` } : undefined,
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Group transcribe failed: ${response.status} ${errorText}`);
    }

    return response.json() as Promise<{ text: string; language?: string; card?: string }>;
  },

  /** Upload any file (image, document, etc.) for chat */
  uploadFile: async (agentId: string, file: File) => {
    const formData = new FormData();
    formData.append('file', file);

    const url = `${API_BASE_URL}/ai-web/agent-sessions/${agentId}/upload-file?token=${authToken}`;
    const response = await fetch(url, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Upload failed: ${response.status} ${errorText}`);
    }

    return response.json() as Promise<{
      path: string;
      filename: string;
      original_name: string;
      url: string;
      size: number;
      content_type: string;
      is_image: boolean;
      is_audio: boolean;
      is_video: boolean;
    }>;
  },

  /** Upload multiple files at once (drag-and-drop) */
  uploadFiles: async (agentId: string, files: File[]) => {
    const formData = new FormData();
    for (const file of files) {
      formData.append('files', file);
    }

    const url = `${API_BASE_URL}/ai-web/agent-sessions/${agentId}/upload-files?token=${authToken}`;
    const response = await fetch(url, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      const errorText = await response.text().catch(() => 'Unknown error');
      throw new Error(`Upload failed: ${response.status} ${errorText}`);
    }

    return response.json() as Promise<{
      files: Array<{
        path: string;
        filename: string;
        original_name: string;
        url: string;
        size: number;
        content_type: string;
        is_image: boolean;
        is_audio: boolean;
        is_video: boolean;
      }>;
    }>;
  },
};

// ========== Agent Push API (agent -> chat / group) ==========

export const agentPushAPI = {
  /** Agent pushes files/message to AI chat dialog */
  pushToChat: async (agentId: string, message?: string, files?: Array<{
    path: string;
    original_name: string;
    url: string;
    size: number;
    content_type: string;
    is_image: boolean;
  }>, userId?: string) => {
    return apiRequest<{ ok: boolean; sent_to: number; message: string }>('/ai-web/agent-push/chat', {
      method: 'POST',
      body: JSON.stringify({
        agent_id: agentId,
        user_id: userId,
        message,
        files,
      }),
    });
  },

  /** Agent pushes a message to a group chat */
  pushToGroup: async (agentId: string, groupId: string, content: string, attachments?: Array<{
    url: string;
    type: string;
    name: string;
    size: string;
  }>) => {
    return apiRequest<{
      ok: boolean;
      message_id: string;
      group_id: string;
      sender_id: string;
      content: string;
      timestamp: string;
    }>('/ai-web/agent-push/group', {
      method: 'POST',
      body: JSON.stringify({
        agent_id: agentId,
        group_id: groupId,
        content,
        attachments,
      }),
    });
  },
};

// ============================================================
// Plugin Market API
// ============================================================

export interface MarketPlugin {
  id: string;
  name: string;
  version: string;
  author: string;
  description: string;
  tags: string[];
  type: 'tool' | 'platform' | 'hook';
  category?: string;
  created_at: string;
  likes: number;
  icon_url: string | null;
  git_url: string;
  homepage: string;
  download_url: string;
  is_featured?: boolean;
}

export interface PluginListResponse {
  total: number;
  page: number;
  size: number;
  pages: number;
  plugins: MarketPlugin[];
}

export interface InstalledPluginInfo {
  version: string;
  enabled: boolean;
}

export const pluginMarketAPI = {
  getInstalled: (): Promise<{ installed: Record<string, InstalledPluginInfo> }> =>
    apiRequest<{ installed: Record<string, InstalledPluginInfo> }>('/ai-web/market/installed'),

  listPlugins: (params: {
    page?: number;
    size?: number;
    search?: string;
    type?: string;
    category?: string;
    sort?: string;
    order?: string;
  }): Promise<PluginListResponse> => {
    const qs = new URLSearchParams();
    if (params.page !== undefined) qs.set('page', String(params.page));
    if (params.size !== undefined) qs.set('size', String(params.size));
    if (params.search) qs.set('search', params.search);
    if (params.type) qs.set('type', params.type);
    if (params.category) qs.set('category', params.category);
    if (params.sort) qs.set('sort', params.sort);
    if (params.order) qs.set('order', params.order);
    return apiRequest<PluginListResponse>(`/ai-web/market/plugins?${qs.toString()}`);
  },

  getPlugin: (id: string): Promise<MarketPlugin> =>
    apiRequest<MarketPlugin>(`/ai-web/market/plugins/${id}`),

  likePlugin: (id: string): Promise<{ id: string; likes: number; already_liked: boolean }> =>
    apiRequest<{ id: string; likes: number; already_liked: boolean }>(`/ai-web/market/plugins/${id}/like`, {
      method: 'POST',
    }),

  installPlugin: (id: string, mode = 'smart'): Promise<{ ok: boolean; job_id?: string; plugin_id?: string; status?: string; message: string; action?: string; node_results?: Array<{ node_id: string; node_label: string; ok: boolean; action: string; message: string }> }> =>
    apiRequest<{ ok: boolean; job_id?: string; plugin_id?: string; status?: string; message: string; action?: string; node_results?: Array<{ node_id: string; node_label: string; ok: boolean; action: string; message: string }> }>(
      `/ai-web/market/plugins/${id}/install?mode=${mode}`,
      { method: 'POST' }
    ),

  uploadPlugin: (data: {
    name: string;
    version: string;
    author: string;
    description: string;
    tags: string[];
    type: string;
    homepage?: string;
    git_url?: string;
  }): Promise<MarketPlugin> =>
    apiRequest<MarketPlugin>('/ai-web/market/plugins/upload', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  uninstallPlugin: (id: string): Promise<{ ok: boolean; plugin_id: string; message: string }> =>
    apiRequest<{ ok: boolean; plugin_id: string; message: string }>(
      `/ai-web/market/plugins/${id}/uninstall`,
      { method: 'DELETE' }
    ),

  checkBuildEnv: (): Promise<{ node: boolean; npm: boolean; node_version?: string; npm_version?: string }> =>
    apiRequest<{ node: boolean; npm: boolean; node_version?: string; npm_version?: string }>('/ai-web/market/build/env'),

  triggerBuild: (id: string): Promise<{ status: string; log_path: string }> =>
    apiRequest<{ status: string; log_path: string }>(`/ai-web/market/plugins/${id}/build`, { method: 'POST' }),

  installPluginFromGit: (url: string, pluginId?: string, mode = 'smart'): Promise<{ ok: boolean; job_id: string; plugin_id: string; status: string; message: string; node_results?: Array<{ node_id: string; node_label: string; ok: boolean; action: string; message: string }> }> =>
    apiRequest<{ ok: boolean; job_id: string; plugin_id: string; status: string; message: string; node_results?: Array<{ node_id: string; node_label: string; ok: boolean; action: string; message: string }> }>(
      '/ai-web/market/plugins/install-from-git',
      {
        method: 'POST',
        body: JSON.stringify({ git_url: url, plugin_id: pluginId, mode }),
      }
    ),

  getGitInstallJob: (jobId: string): Promise<{ job_id: string; plugin_id: string; status: string; error?: string; has_ui?: boolean; dist_found?: boolean; build_log_path?: string; finished_at?: number; step?: string; message?: string; plugin_dir?: string; dist_path?: string }> =>
    apiRequest(`/ai-web/market/plugins/jobs/${jobId}`),

  getBuildLog: (id: string): Promise<{ status: string; log: string }> =>
    apiRequest<{ status: string; log: string }>(`/ai-web/market/plugins/${id}/build/log`),

  /** Fetch all registry plugins at once (max 200) for global update-count computation. */
  listAllPlugins: (): Promise<PluginListResponse> => {
    const qs = new URLSearchParams({ page: '1', size: '200' });
    return apiRequest<PluginListResponse>(`/ai-web/market/plugins?${qs.toString()}`);
  },
};

// ── Generic Market Item (shared by Skills / Roles / Collabs) ──────────────

export interface MarketItem {
  id: string;
  name: string;
  version?: string;
  author?: string;
  description: string;
  tags: string[];
  category?: string;
  created_at?: string;
  likes: number;
  icon_url?: string | null;
  download_url?: string;
  homepage?: string;
}

export interface MarketItemListResponse {
  total: number;
  page: number;
  size: number;
  pages: number;
  items: MarketItem[];
}

function _buildMarketAPI(kind: 'skills' | 'roles' | 'collabs') {
  return {
    list: (params: {
      page?: number;
      size?: number;
      search?: string;
      category?: string;
      sort?: string;
      order?: string;
    }): Promise<MarketItemListResponse> => {
      const qs = new URLSearchParams();
      if (params.page !== undefined) qs.set('page', String(params.page));
      if (params.size !== undefined) qs.set('size', String(params.size));
      if (params.search) qs.set('search', params.search);
      if (params.category) qs.set('category', params.category);
      if (params.sort) qs.set('sort', params.sort);
      if (params.order) qs.set('order', params.order);
      return apiRequest<MarketItemListResponse>(`/ai-web/market/${kind}?${qs.toString()}`);
    },

    like: (id: string): Promise<{ likes: number; already_liked: boolean }> =>
      apiRequest<{ likes: number; already_liked: boolean }>(
        `/ai-web/market/${kind}/${id}/like`,
        { method: 'POST' }
      ),

    install: (id: string): Promise<{ ok: boolean; message: string }> =>
      apiRequest<{ ok: boolean; message: string }>(
        `/ai-web/market/${kind}/${id}/install`,
        { method: 'POST' }
      ),
  };
}

export const skillMarketAPI  = _buildMarketAPI('skills');
export const roleMarketAPI   = _buildMarketAPI('roles');
export const collabMarketAPI = _buildMarketAPI('collabs');

export const systemConfigAPI = {
  get: (): Promise<Record<string, any>> =>
    apiRequest<Record<string, any>>('/ai-web/admin/system/config'),

  update: (data: Record<string, any>): Promise<{ ok: boolean }> =>
    apiRequest<{ ok: boolean }>('/ai-web/admin/system/config', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  getLogLevel: (): Promise<{ loggers: Record<string, { level: string; handlers: { name: string; level: string }[] }> }> =>
    apiRequest('/ai-web/admin/system/log-level'),

  setLogLevel: (level: string, logger?: string): Promise<{ ok: boolean; level: string; changed_loggers: string[] }> =>
    apiRequest('/ai-web/admin/system/log-level', {
      method: 'PUT',
      body: JSON.stringify(logger ? { level, logger } : { level }),
    }),
};

export interface VersionCheckResult {
  current: string;
  channel: 'stable' | 'dev' | 'pre-release' | 'local' | 'unknown';
  latest: string | null;
  url: string | null;
  update_available: boolean;
  /** True when the server skipped the GitHub lookup (non-stable channels). */
  check_skipped: boolean;
  /** Human-readable explanation when ``check_skipped`` is true. */
  skip_reason: string | null;
  /**
   * True when the GitHub lookup itself failed (network blocked, rate-limited,
   * non-200, malformed payload). ``update_available`` is then meaningless and
   * must not be rendered as "already up to date".
   */
  check_failed?: boolean;
  /** Short reason for ``check_failed``; safe to log, not always user-facing. */
  check_error?: string | null;
  download_url?: string | null;
  download_name?: string | null;
  download_size?: number | null;
}

export const versionAPI = {
  check: (platform?: string, arch?: string): Promise<VersionCheckResult> => {
    const params = new URLSearchParams();
    if (platform) params.set('platform', platform);
    if (arch) params.set('arch', arch);
    const query = params.toString();
    return apiRequest(`/ai-web/version${query ? `?${query}` : ''}`);
  },
};
