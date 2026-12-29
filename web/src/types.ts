export type RouteTab = 'chat' | 'approvals' | 'vault' | 'schedule';
export type AgentMode = 'BUILD' | 'PLAN';
export type ThemeMode = 'dark' | 'light';

export interface SessionSummary {
  id: string;
  title: string;
  model: string;
  active_agent: string;
  workspace: string;
  created_at: string;
  updated_at: string;
  message_count: number;
}

export interface SessionHistoryEntry {
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string;
  timestamp?: string;
  thinking?: string;
  name?: string;
}

export interface SessionDetail extends SessionSummary {
  history: SessionHistoryEntry[];
}

export interface ModelInfo {
  id: string;
  provider: string;
  label: string;
  context_window: number | null;
  configured: boolean;
  active: boolean;
  local: boolean;
}

export interface AgentInfo {
  role: string;
  name: string;
  description: string;
  active?: boolean;
}

export interface ServerStatus {
  ok: boolean;
  auth_mode: string;
  vision_supported: boolean;
  stt_configured: boolean;
  push_supported: boolean;
  ws_keepalive_seconds: number;
}

export interface MetaPayload {
  active_model: string;
  active_agent: string;
  active_mode: AgentMode;
  active_workspace: string;
  modes: AgentMode[];
  models: ModelInfo[];
  agents: AgentInfo[];
  workspaces: string[];
  server_status: ServerStatus;
}

export interface UploadedAttachment {
  id: string;
  name: string;
  stored_name?: string;
  kind: 'image' | 'file';
  mime: string;
  size: number;
  url: string;
  supported_by_chat: boolean;
  note?: string;
}

export interface ToolCallItem {
  id: string;
  name: string;
  argsSummary: string;
  status: 'running' | 'success' | 'error';
  durationMs?: number;
  diffOutput?: string | null;
  outputPath?: string | null;
  output?: string | null;
}

export interface ApprovalEventItem {
  approvalId: string;
  reason: string;
}

export interface ChatErrorItem {
  code: string;
  message: string;
  recoverable: boolean;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'system';
  text: string;
  mode?: AgentMode;
  thinking?: string;
  thinkingTitle?: string | null;
  tools?: ToolCallItem[];
  approvals?: ApprovalEventItem[];
  errors?: ChatErrorItem[];
  attachments?: UploadedAttachment[];
  streaming?: boolean;
  cancelled?: boolean;
  timestamp: string;
}

export type SocketStatus =
  | 'idle'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'auth_required'
  | 'disconnected';

export interface ServerWsEvent {
  type: string;
  turn_id?: string;
  session_id?: string;
  text?: string;
  title?: string | null;
  name?: string;
  args_summary?: string;
  call_id?: string | null;
  success?: boolean;
  duration_ms?: number;
  diff_output?: string | null;
  output_path?: string | null;
  output?: string | null;
  approval_id?: string;
  reason?: string;
  code?: string;
  message?: string;
  recoverable?: boolean;
  artifacts?: Record<string, unknown>;
  active_model?: string;
  active_agent?: string;
  mode?: AgentMode;
  user_text?: string;
  ts?: number;
}

// ---------------------------------------------------------------------------
// Phase 2: Approvals & Runs
// ---------------------------------------------------------------------------

export type ApprovalSource = 'shell' | 'mission';

export interface ApprovalItem {
  id: string;
  source: ApprovalSource;
  kind: string;
  status: string;
  command: string;
  target: string;
  title: string;
  workspace: string;
  risk_level: string;
  level: string;
  reasons: string[];
  operator_reason: string;
  dry_run_summary: string;
  rollback_path: string;
  requester_source: string;
  expires_at: string | null;
  expired: boolean;
  created_at: string;
  updated_at: string;
  resolution_note: string;
}

export interface ApprovalsResponse {
  approvals: ApprovalItem[];
  pending_count: number;
  counts: {
    shell: number;
    mission: number;
    total: number;
  };
}

export interface ResolveApprovalResponse {
  ok: boolean;
  source: ApprovalSource;
  action: 'approve' | 'deny';
  message: string;
  approval: ApprovalItem | null;
}

export interface RuntimeEventItem {
  event_id: string;
  kind: string;
  target: string;
  status: string;
  message: string;
  command: string;
  metadata: Record<string, unknown>;
  timestamp: string;
}

export interface RunItem {
  id: string;
  kind: 'mission' | 'event';
  title: string;
  goal: string;
  status: string;
  priority: number;
  assigned_worker: string;
  workspace: string;
  result_summary: string;
  active_run_id: string | null;
  created_at: string;
  updated_at: string;
  cancellable: boolean;
  retryable: boolean;
  metadata: Record<string, unknown>;
}

export interface RunDetail extends RunItem {
  timeline: RuntimeEventItem[];
  stdout_tail: string;
  stderr_tail: string;
  diff: string | null;
}

export interface RunsResponse {
  runs: RunItem[];
  events: RuntimeEventItem[];
  total: number;
}

// ---------------------------------------------------------------------------
// Phase 2: Vault (Obsidian)
// ---------------------------------------------------------------------------

export interface VaultNoteSummary {
  id: string;
  file_stem: string;
  title: string;
  category: string;
  relative_path: string;
  tags: string[];
  preview: string;
  metadata: Record<string, unknown>;
  has_frontmatter: boolean;
  etag: string;
  mtime: string;
  size_bytes: number;
  created_at: string;
  updated_at: string;
}

export interface VaultNoteDetail extends VaultNoteSummary {
  content: string;
}

export interface VaultListResponse {
  notes: VaultNoteSummary[];
  total: number;
  categories: Record<string, number>;
  vault_path: string;
}

export interface VaultSearchResponse {
  query: string;
  mode: 'lexical' | 'hybrid';
  results: VaultNoteSummary[];
  total: number;
}

export interface VaultHealth {
  status: 'healthy' | 'degraded' | 'unhealthy';
  vault_path: string;
  exists: boolean;
  total_notes: number;
  valid_notes: number;
  corrupted_notes: number;
  stale_lock_files: number;
  total_size_bytes: number;
  categories?: Record<string, number>;
  issues: string[];
}

// ---------------------------------------------------------------------------
// Phase 2: Schedule
// ---------------------------------------------------------------------------

export type ScheduleItemKind = 'reminder' | 'briefing' | 'workflow' | 'cron';

export interface ScheduleItem {
  id: string;
  goal: string;
  title: string;
  kind: ScheduleItemKind;
  schedule_expr: string;
  run_at: string | null;
  last_run: number | null;
  last_report: string | null;
  one_shot: boolean;
  paused: boolean;
  running: boolean;
  status: string;
  research: boolean;
  runnable: boolean;
  created_at: string;
  updated_at: string;
  metadata: Record<string, unknown>;
}

export interface BriefingConfig {
  enabled?: boolean;
  timezone?: string;
  morning_hour?: number;
  morning_minute?: number;
  night_hour?: number;
  night_minute?: number;
  weekly_day?: number;
  weekly_hour?: number;
  weekly_minute?: number;
  last_delivered?: Record<string, string>;
}

export interface ScheduleResponse {
  items: ScheduleItem[];
  reminders: ScheduleItem[];
  jobs: ScheduleItem[];
  briefings: {
    config: BriefingConfig;
    due_kinds: string[];
    jobs: ScheduleItem[];
  };
  snoozed_tasks: Array<{
    id: string;
    title: string;
    due_date: string;
    status: string;
  }>;
  delivery_events: RuntimeEventItem[];
}

// ---------------------------------------------------------------------------
// Phase 3: Web Push & Notification Inbox
// ---------------------------------------------------------------------------

export interface VapidKeyStatus {
  enabled: boolean;
  push_available: boolean;
  public_key: string | null;
  subject: string;
  subscription_count: number;
  reason?: string;
  error?: string;
}

export interface PushSubscriptionPayload {
  endpoint: string;
  expirationTime?: number | null;
  keys: {
    p256dh: string;
    auth: string;
  };
  device_label?: string;
}

export interface PushSubscriptionResult {
  ok: boolean;
  id: string;
  created: boolean;
  endpoint_host: string;
  subscription_count: number;
}

export interface NotificationItem {
  id: string;
  title: string;
  body: string;
  kind: string;
  url: string;
  created_at: string;
  read: boolean;
  tag: string;
}

export interface NotificationsResponse {
  notifications: NotificationItem[];
  unread_count: number;
  total: number;
}

export interface PushTestResponse {
  ok: boolean;
  notification: NotificationItem | null;
  delivery: {
    push_available: boolean;
    attempted: number;
    sent: number;
    failed: number;
    pruned: number;
    skipped_reason?: string;
  };
}
