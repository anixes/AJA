import type {
  AgentMode,
  ApprovalSource,
  ApprovalsResponse,
  MetaPayload,
  NotificationItem,
  NotificationsResponse,
  PushSubscriptionPayload,
  PushSubscriptionResult,
  PushTestResponse,
  ResolveApprovalResponse,
  RunDetail,
  RunItem,
  RunsResponse,
  ScheduleItem,
  ScheduleResponse,
  SessionDetail,
  SessionSummary,
  UploadedAttachment,
  VapidKeyStatus,
  VaultHealth,
  VaultListResponse,
  VaultNoteDetail,
  VaultSearchResponse,
} from './types';

export class AuthRequiredError extends Error {
  constructor(message = 'Authentication required') {
    super(message);
    this.name = 'AuthRequiredError';
  }
}

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

let onAuthLost: (() => void) | null = null;

export function setAuthLostHandler(handler: (() => void) | null): void {
  onAuthLost = handler;
}

async function parseErrorDetail(res: Response): Promise<string> {
  const fallback = `Request failed (${res.status})`;
  try {
    const contentType = res.headers.get('content-type') || '';
    if (contentType.includes('application/json')) {
      const body = (await res.json()) as { detail?: string; error?: string; message?: string };
      return body.detail || body.error || body.message || fallback;
    }
    const text = (await res.text()).trim();
    return text ? text.slice(0, 200) : fallback;
  } catch {
    return fallback;
  }
}

export async function apiFetch<T>(
  path: string,
  init: RequestInit = {},
  options: { skipAuthRedirect?: boolean } = {},
): Promise<T> {
  const res = await fetch(path, {
    ...init,
    credentials: 'include',
  });

  if (res.redirected && res.url.includes('/cdn-cgi/access/')) {
    if (!options.skipAuthRedirect) onAuthLost?.();
    throw new AuthRequiredError('Cloudflare Access session expired.');
  }
  if (res.status === 401) {
    if (!options.skipAuthRedirect) onAuthLost?.();
    throw new AuthRequiredError('Unauthorized.');
  }
  if (!res.ok) {
    throw new ApiError(res.status, await parseErrorDetail(res));
  }
  return (await res.json()) as T;
}

/**
 * Probe /api/v1/auth-ping. Returns true if authenticated, false if 401 or
 * redirected by Cloudflare Access (signals caller to halt WS reconnect loops).
 */
export async function probeAuth(): Promise<'ok' | 'unauth' | 'network_error'> {
  try {
    const res = await fetch('/api/v1/auth-ping', {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
    });
    if (res.redirected || res.status === 401 || res.status === 403) {
      return 'unauth';
    }
    if (res.ok) {
      return 'ok';
    }
    return 'network_error';
  } catch {
    return 'network_error';
  }
}

/** Exchange an operator API token for an HttpOnly session cookie. Zero ?token= in URLs. */
export async function signInWithToken(token: string): Promise<{ ok: boolean; auth_mode: string }> {
  const clean = token.trim();
  if (!clean) {
    throw new ApiError(400, 'Enter your AJA API token.');
  }
  const res = await fetch('/api/v1/auth/session', {
    method: 'POST',
    credentials: 'include',
    headers: {
      Authorization: `Bearer ${clean}`,
    },
  });
  if (res.redirected) {
    throw new AuthRequiredError('Redirected by access proxy. Please sign in first.');
  }
  if (res.status === 401) {
    throw new ApiError(401, 'Invalid token.');
  }
  if (!res.ok) {
    throw new ApiError(res.status, await parseErrorDetail(res));
  }
  return (await res.json()) as { ok: boolean; auth_mode: string };
}

export async function signOut(): Promise<void> {
  await fetch('/api/v1/auth/logout', {
    method: 'POST',
    credentials: 'include',
  }).catch(() => undefined);
}

export async function fetchMeta(): Promise<MetaPayload> {
  return apiFetch<MetaPayload>('/api/v1/meta');
}

export async function updateContext(patch: {
  model?: string;
  agent?: string;
  mode?: AgentMode;
  workspace?: string;
  session_id?: string;
  persist?: boolean;
}): Promise<{
  ok: boolean;
  active_model: string;
  active_agent: string;
  active_mode: AgentMode;
  active_workspace: string;
  vision_supported?: boolean;
}> {
  return apiFetch('/api/v1/context', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function listSessions(): Promise<{
  sessions: SessionSummary[];
  active_session_id: string | null;
}> {
  return apiFetch('/api/v1/sessions');
}

export async function createSession(payload: {
  title?: string;
  model?: string;
  active_agent?: string;
  workspace?: string;
} = {}): Promise<SessionSummary> {
  return apiFetch<SessionSummary>('/api/v1/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function fetchSession(sessionId: string): Promise<SessionDetail> {
  return apiFetch<SessionDetail>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`);
}

export async function renameSession(sessionId: string, title: string): Promise<SessionSummary> {
  return apiFetch<SessionSummary>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  });
}

export async function deleteSession(sessionId: string): Promise<{ ok: boolean }> {
  return apiFetch(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  });
}

export async function clearSession(sessionId: string): Promise<{ ok: boolean }> {
  return apiFetch(`/api/v1/sessions/${encodeURIComponent(sessionId)}/clear`, {
    method: 'POST',
  });
}

export async function uploadAttachment(file: File): Promise<UploadedAttachment> {
  const form = new FormData();
  form.append('file', file, file.name);
  return apiFetch<UploadedAttachment>('/api/v1/media/upload', {
    method: 'POST',
    body: form,
  });
}

export async function transcribeAudioBlob(
  blob: Blob,
  filename = 'voice.webm',
): Promise<{ ok: boolean; text: string }> {
  const form = new FormData();
  form.append('file', blob, filename);
  return apiFetch('/api/v1/media/transcribe', {
    method: 'POST',
    body: form,
  });
}

// ---------------------------------------------------------------------------
// Phase 2: Approvals & Runs
// ---------------------------------------------------------------------------

export async function fetchApprovals(status = 'pending'): Promise<ApprovalsResponse> {
  return apiFetch<ApprovalsResponse>(
    `/api/v1/approvals?status=${encodeURIComponent(status)}`,
  );
}

export async function resolveApproval(
  approvalId: string,
  payload: { action: 'approve' | 'deny'; source?: ApprovalSource; note?: string },
): Promise<ResolveApprovalResponse> {
  return apiFetch<ResolveApprovalResponse>(
    `/api/v1/approvals/${encodeURIComponent(approvalId)}/resolve`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
}

export async function fetchRuns(status?: string): Promise<RunsResponse> {
  const qs = status && status !== 'ALL' ? `?status=${encodeURIComponent(status)}` : '';
  return apiFetch<RunsResponse>(`/api/v1/runs${qs}`);
}

export async function fetchRunDetail(runId: string): Promise<RunDetail> {
  return apiFetch<RunDetail>(`/api/v1/runs/${encodeURIComponent(runId)}`);
}

export async function cancelRun(runId: string): Promise<{ ok: boolean; live_task_cancelled: boolean; run: RunItem }> {
  return apiFetch(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
    method: 'POST',
  });
}

export async function retryRun(runId: string): Promise<{ ok: boolean; run: RunItem }> {
  return apiFetch(`/api/v1/runs/${encodeURIComponent(runId)}/retry`, {
    method: 'POST',
  });
}

// ---------------------------------------------------------------------------
// Phase 2: Vault
// ---------------------------------------------------------------------------

export async function fetchVaultNotes(params: {
  category?: string;
  limit?: number;
} = {}): Promise<VaultListResponse> {
  const sp = new URLSearchParams();
  if (params.category && params.category !== 'all') sp.set('category', params.category);
  if (params.limit) sp.set('limit', String(params.limit));
  const qs = sp.toString();
  return apiFetch<VaultListResponse>(`/api/v1/vault/notes${qs ? `?${qs}` : ''}`);
}

export async function searchVaultNotes(params: {
  q: string;
  category?: string;
  tags?: string;
  limit?: number;
  semantic?: boolean;
}): Promise<VaultSearchResponse> {
  const sp = new URLSearchParams({ q: params.q });
  if (params.category && params.category !== 'all') sp.set('category', params.category);
  if (params.tags) sp.set('tags', params.tags);
  if (params.limit) sp.set('limit', String(params.limit));
  if (params.semantic) sp.set('semantic', 'true');
  return apiFetch<VaultSearchResponse>(`/api/v1/vault/search?${sp.toString()}`);
}

export async function fetchVaultNote(noteId: string): Promise<VaultNoteDetail> {
  return apiFetch<VaultNoteDetail>(`/api/v1/vault/notes/${encodeURIComponent(noteId)}`);
}

export async function createVaultNote(payload: {
  content: string;
  title?: string;
  category?: string;
  tags?: string[];
  note_id?: string;
  metadata?: Record<string, unknown>;
}): Promise<VaultNoteDetail> {
  return apiFetch<VaultNoteDetail>('/api/v1/vault/notes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function updateVaultNote(
  noteId: string,
  payload: {
    content?: string;
    title?: string;
    tags?: string[];
    metadata?: Record<string, unknown>;
    expected_etag?: string;
  },
): Promise<VaultNoteDetail> {
  return apiFetch<VaultNoteDetail>(`/api/v1/vault/notes/${encodeURIComponent(noteId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function deleteVaultNote(noteId: string): Promise<{ ok: boolean; deleted: string }> {
  return apiFetch(`/api/v1/vault/notes/${encodeURIComponent(noteId)}`, {
    method: 'DELETE',
  });
}

export async function fetchVaultHealth(): Promise<VaultHealth> {
  return apiFetch<VaultHealth>('/api/v1/vault/health');
}

// ---------------------------------------------------------------------------
// Phase 2: Schedule
// ---------------------------------------------------------------------------

export async function fetchSchedule(): Promise<ScheduleResponse> {
  return apiFetch<ScheduleResponse>('/api/v1/schedule');
}

export async function createScheduleItem(payload: {
  goal: string;
  kind: 'reminder' | 'cron' | 'interval';
  when?: string;
  schedule_expr?: string;
  research?: boolean;
}): Promise<ScheduleItem> {
  return apiFetch<ScheduleItem>('/api/v1/schedule', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function updateScheduleItem(
  itemId: string,
  payload: {
    goal?: string;
    when?: string;
    schedule_expr?: string;
    paused?: boolean;
    research?: boolean;
  },
): Promise<ScheduleItem> {
  return apiFetch<ScheduleItem>(`/api/v1/schedule/${encodeURIComponent(itemId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function deleteScheduleItem(itemId: string): Promise<{ ok: boolean; deleted: string }> {
  return apiFetch(`/api/v1/schedule/${encodeURIComponent(itemId)}`, {
    method: 'DELETE',
  });
}

export async function pauseScheduleItem(itemId: string): Promise<{ ok: boolean; item: ScheduleItem }> {
  return apiFetch(`/api/v1/schedule/${encodeURIComponent(itemId)}/pause`, { method: 'POST' });
}

export async function resumeScheduleItem(itemId: string): Promise<{ ok: boolean; item: ScheduleItem }> {
  return apiFetch(`/api/v1/schedule/${encodeURIComponent(itemId)}/resume`, { method: 'POST' });
}

export async function snoozeScheduleItem(
  itemId: string,
  payload: { minutes?: number; until?: string; reason?: string },
): Promise<{ ok: boolean; kind: string; item?: ScheduleItem }> {
  return apiFetch(`/api/v1/schedule/${encodeURIComponent(itemId)}/snooze`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function runScheduleItemNow(itemId: string): Promise<{
  ok: boolean;
  status: string;
  job_id: string;
  run_id?: string;
  message: string;
}> {
  return apiFetch(`/api/v1/schedule/${encodeURIComponent(itemId)}/run`, {
    method: 'POST',
  });
}

// ---------------------------------------------------------------------------
// Phase 3: Web Push & Notification Inbox
// ---------------------------------------------------------------------------

export async function fetchVapidKey(): Promise<VapidKeyStatus> {
  return apiFetch<VapidKeyStatus>('/api/v1/push/vapid-key');
}

export async function registerPushSubscription(
  payload: PushSubscriptionPayload,
): Promise<PushSubscriptionResult> {
  return apiFetch<PushSubscriptionResult>('/api/v1/push/subscriptions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function deletePushSubscription(
  endpoint: string,
): Promise<{ ok: boolean; deleted: boolean; subscription_count: number }> {
  return apiFetch('/api/v1/push/subscriptions', {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ endpoint }),
  });
}

export async function sendTestPush(payload: {
  title?: string;
  body?: string;
  url?: string;
} = {}): Promise<PushTestResponse> {
  return apiFetch<PushTestResponse>('/api/v1/push/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function fetchNotifications(params: {
  limit?: number;
  unreadOnly?: boolean;
} = {}): Promise<NotificationsResponse> {
  const sp = new URLSearchParams();
  if (params.limit) sp.set('limit', String(params.limit));
  if (params.unreadOnly) sp.set('unread_only', 'true');
  const qs = sp.toString();
  return apiFetch<NotificationsResponse>(`/api/v1/notifications${qs ? `?${qs}` : ''}`);
}

export async function markNotificationRead(
  notificationId: string,
): Promise<{ ok: boolean; notification: NotificationItem; unread_count: number }> {
  return apiFetch(`/api/v1/notifications/${encodeURIComponent(notificationId)}/read`, {
    method: 'POST',
  });
}

export async function markAllNotificationsRead(): Promise<{
  ok: boolean;
  updated_count: number;
  unread_count: number;
}> {
  return apiFetch('/api/v1/notifications/read-all', {
    method: 'POST',
  });
}
