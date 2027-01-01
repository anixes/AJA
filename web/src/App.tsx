import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import {
  AuthRequiredError,
  clearSession,
  createSession,
  deleteSession,
  fetchApprovals,
  fetchMeta,
  fetchNotifications,
  fetchSession,
  listSessions,
  markAllNotificationsRead,
  markNotificationRead,
  probeAuth,
  renameSession,
  setAuthLostHandler,
  signOut,
  updateContext,
} from './api';
import { AppShell } from './components/AppShell';
import { ApprovalsRunsView } from './components/ApprovalsRunsView';
import { AuthGate } from './components/AuthGate';
import { ChatView } from './components/ChatView';
import { CommandPalette } from './components/CommandPalette';
import { ContextSheet } from './components/ContextSheet';
import { NotificationsSheet } from './components/NotificationsSheet';
import { ScheduleView } from './components/ScheduleView';
import { SessionDrawer } from './components/SessionDrawer';
import { VaultView } from './components/VaultView';
import { useChatSocket } from './hooks/useChatSocket';
import { useTheme } from './hooks/useTheme';
import { useWebPush } from './hooks/useWebPush';
import type {
  AgentMode,
  ChatMessage,
  MetaPayload,
  NotificationItem,
  RouteTab,
  ServerWsEvent,
  SessionHistoryEntry,
  SessionSummary,
  UploadedAttachment,
} from './types';

function tabFromPath(pathname: string): RouteTab {
  if (pathname.startsWith('/approvals')) return 'approvals';
  if (pathname.startsWith('/vault')) return 'vault';
  if (pathname.startsWith('/schedule')) return 'schedule';
  return 'chat';
}

function pathForTab(tab: RouteTab): string {
  return tab === 'chat' ? '/chat' : `/${tab}`;
}

function stripPlanPrefix(content: string): { text: string; mode?: AgentMode } {
  if (content.startsWith('[MODE: PLAN') && content.includes('\n\n')) {
    const [, rest] = content.split('\n\n', 2);
    return { text: rest.trim(), mode: 'PLAN' };
  }
  return { text: content };
}

function historyToMessages(history: SessionHistoryEntry[]): ChatMessage[] {
  const out: ChatMessage[] = [];
  for (let i = 0; i < history.length; i += 1) {
    const entry = history[i];
    if (entry.role === 'user') {
      const stripped = stripPlanPrefix(entry.content || '');
      out.push({
        id: `hist-u-${i}`,
        role: 'user',
        text: stripped.text,
        mode: stripped.mode,
        timestamp: entry.timestamp || '',
      });
    } else if (entry.role === 'assistant') {
      out.push({
        id: `hist-a-${i}`,
        role: 'assistant',
        text: entry.content || '',
        thinking: entry.thinking,
        timestamp: entry.timestamp || '',
      });
    }
  }
  return out;
}

export function App() {
  const { theme, toggleTheme } = useTheme();

  const [authState, setAuthState] = useState<'checking' | 'authed' | 'unauthed'>('checking');
  const [authReason, setAuthReason] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<RouteTab>(() => tabFromPath(window.location.pathname));

  const [meta, setMeta] = useState<MetaPayload | null>(null);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isStreaming, setIsStreaming] = useState(false);

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [contextOpen, setContextOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [unreadNotificationsCount, setUnreadNotificationsCount] = useState(0);
  const [notificationsLoading, setNotificationsLoading] = useState(false);
  const [pendingApprovalsCount, setPendingApprovalsCount] = useState(0);
  const [approvalsRefreshKey, setApprovalsRefreshKey] = useState(0);
  const [vaultCreateSignal, setVaultCreateSignal] = useState(0);
  const [scheduleCreateSignal, setScheduleCreateSignal] = useState(0);

  const webPush = useWebPush(authState === 'authed');

  const activeTurnIdRef = useRef<string | null>(null);
  const activeAssistantIdRef = useRef<string | null>(null);
  const activeSessionIdRef = useRef<string | null>(null);
  activeSessionIdRef.current = activeSessionId;

  const handleAuthLost = useCallback((reason?: string) => {
    setAuthState('unauthed');
    setAuthReason(reason || 'Session expired. Please sign in again.');
    setIsStreaming(false);
    activeTurnIdRef.current = null;
    activeAssistantIdRef.current = null;
  }, []);

  useEffect(() => {
    setAuthLostHandler(() => handleAuthLost());
    return () => setAuthLostHandler(null);
  }, [handleAuthLost]);

  // Browser history sync
  useEffect(() => {
    const onPop = () => setActiveTab(tabFromPath(window.location.pathname));
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const navigate = useCallback((tab: RouteTab) => {
    setActiveTab(tab);
    const target = pathForTab(tab);
    if (window.location.pathname !== target) {
      window.history.pushState({}, '', target);
    }
  }, []);

  // Desktop Ctrl+K / Cmd+K command palette shortcut
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  // Initial auth probe (zero ?token= in URLs)
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const result = await probeAuth();
      if (cancelled) return;
      if (result === 'ok') {
        setAuthState('authed');
        setAuthReason(null);
      } else {
        setAuthState('unauthed');
        setAuthReason(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const refreshSessions = useCallback(async () => {
    const data = await listSessions();
    setSessions(data.sessions);
    return data;
  }, []);

  const loadSessionMessages = useCallback(async (sessionId: string) => {
    try {
      const detail = await fetchSession(sessionId);
      if (activeSessionIdRef.current && activeSessionIdRef.current !== sessionId) {
        return;
      }
      setMessages(historyToMessages(detail.history));
      setActiveSessionId(detail.id);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      if (activeSessionIdRef.current && activeSessionIdRef.current !== sessionId) {
        return;
      }
      setMessages([]);
    }
  }, []);

  const refreshApprovalsCount = useCallback(async () => {
    try {
      const res = await fetchApprovals('pending');
      setPendingApprovalsCount(res.pending_count);
    } catch {
      // ignore transient errors; auth loss is handled globally
    }
  }, []);

  const refreshNotifications = useCallback(async (showSpinner = false) => {
    if (showSpinner) setNotificationsLoading(true);
    try {
      const res = await fetchNotifications({ limit: 50 });
      setNotifications(res.notifications);
      setUnreadNotificationsCount(res.unread_count);
    } catch {
      // ignore transient errors; auth loss is handled globally
    } finally {
      if (showSpinner) setNotificationsLoading(false);
    }
  }, []);

  // Poll pending approvals & unread notifications gently while authenticated
  useEffect(() => {
    if (authState !== 'authed') {
      setPendingApprovalsCount(0);
      setNotifications([]);
      setUnreadNotificationsCount(0);
      return;
    }
    void refreshApprovalsCount();
    void refreshNotifications();
    const timer = window.setInterval(() => {
      void refreshApprovalsCount();
      void refreshNotifications();
    }, 30000);
    return () => window.clearInterval(timer);
  }, [authState, refreshApprovalsCount, refreshNotifications]);

  // Load meta + initial session after auth
  useEffect(() => {
    if (authState !== 'authed') return;
    let cancelled = false;
    void (async () => {
      try {
        const [metaRes, sessRes] = await Promise.all([fetchMeta(), listSessions()]);
        if (cancelled) return;
        setMeta(metaRes);
        setSessions(sessRes.sessions);

        const initialId =
          sessRes.active_session_id &&
          sessRes.sessions.some((s) => s.id === sessRes.active_session_id)
            ? sessRes.active_session_id
            : sessRes.sessions[0]?.id || null;

        if (initialId) {
          const detail = await fetchSession(initialId);
          if (cancelled) return;
          setActiveSessionId(detail.id);
          setMessages(historyToMessages(detail.history));
        } else {
          const created = await createSession({
            model: metaRes.active_model,
            active_agent: metaRes.active_agent,
            workspace: metaRes.active_workspace,
          });
          if (cancelled) return;
          setSessions([created]);
          setActiveSessionId(created.id);
          setMessages([]);
        }
      } catch (err) {
        if (err instanceof AuthRequiredError) return;
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [authState]);

  const handleWsEvent = useCallback(
    (event: ServerWsEvent) => {
      if (event.type === 'ready') {
        if (event.session_id && !activeSessionIdRef.current) {
          setActiveSessionId(event.session_id);
        }
        return;
      }

      if (event.type === 'session_switched') {
        return;
      }

      // Drop stale events belonging to a previously active session.
      if (
        event.type !== 'error' &&
        event.session_id &&
        activeSessionIdRef.current &&
        event.session_id !== activeSessionIdRef.current
      ) {
        return;
      }

      if (event.type === 'turn_started') {
        const turnId = event.turn_id || `turn-${Date.now()}`;
        activeTurnIdRef.current = turnId;
        const asstId = `asst-${turnId}`;
        activeAssistantIdRef.current = asstId;
        setIsStreaming(true);
        setMessages((prev) => {
          if (prev.some((m) => m.id === asstId)) return prev;
          return [
            ...prev,
            {
              id: asstId,
              role: 'assistant',
              text: '',
              tools: [],
              approvals: [],
              errors: [],
              streaming: true,
              timestamp: new Date().toISOString(),
            },
          ];
        });
        return;
      }

      // Ignore stale frames from a cancelled/superseded turn.
      if (
        event.type !== 'error' &&
        event.turn_id &&
        activeTurnIdRef.current &&
        event.turn_id !== activeTurnIdRef.current
      ) {
        return;
      }

      const targetId = activeAssistantIdRef.current;
      const updateAssistant = (updater: (msg: ChatMessage) => ChatMessage) => {
        if (!targetId) return;
        setMessages((prev) => prev.map((m) => (m.id === targetId ? updater(m) : m)));
      };

      switch (event.type) {
        case 'ThinkingDelta':
          updateAssistant((m) => ({
            ...m,
            thinking: (m.thinking || '') + (event.text || ''),
            thinkingTitle: event.title || m.thinkingTitle || null,
          }));
          break;

        case 'Delta':
          updateAssistant((m) => ({
            ...m,
            text: (m.text || '') + (event.text || ''),
          }));
          break;

        case 'ToolStarted':
          updateAssistant((m) => {
            const tools = [...(m.tools || [])];
            const id = event.call_id || `tool-${tools.length}-${event.name || 'op'}`;
            tools.push({
              id,
              name: event.name || 'tool',
              argsSummary: event.args_summary || '',
              status: 'running',
            });
            return { ...m, tools };
          });
          break;

        case 'ToolFinished':
          updateAssistant((m) => {
            const tools = [...(m.tools || [])];
            let matchIdx = -1;
            if (event.call_id) {
              matchIdx = tools.findIndex((t) => t.id === event.call_id);
            } else {
              for (let i = tools.length - 1; i >= 0; i -= 1) {
                if (tools[i].name === (event.name || 'tool') && tools[i].status === 'running') {
                  matchIdx = i;
                  break;
                }
              }
            }
            const updatedTool = {
              id: event.call_id || `tool-done-${tools.length}`,
              name: event.name || 'tool',
              argsSummary: matchIdx >= 0 ? tools[matchIdx].argsSummary : '',
              status: (event.success ? 'success' : 'error') as 'success' | 'error',
              durationMs: event.duration_ms,
              diffOutput: event.diff_output,
              outputPath: event.output_path,
              output: event.output,
            };
            if (matchIdx >= 0) {
              tools[matchIdx] = updatedTool;
            } else {
              tools.push(updatedTool);
            }
            return { ...m, tools };
          });
          break;

        case 'ApprovalRequested':
          updateAssistant((m) => ({
            ...m,
            approvals: [
              ...(m.approvals || []),
              {
                approvalId: event.approval_id || `appr-${Date.now()}`,
                reason: event.reason || 'Operator approval required.',
              },
            ],
          }));
          void refreshApprovalsCount();
          void refreshNotifications();
          break;

        case 'Error':
          updateAssistant((m) => ({
            ...m,
            errors: [
              ...(m.errors || []),
              {
                code: event.code || 'ERROR',
                message: event.message || 'Unknown error',
                recoverable: Boolean(event.recoverable ?? true),
              },
            ],
          }));
          break;

        case 'Final':
          updateAssistant((m) => ({
            ...m,
            text: event.text !== undefined && event.text !== '' ? event.text : m.text,
            streaming: false,
          }));
          setIsStreaming(false);
          activeTurnIdRef.current = null;
          activeAssistantIdRef.current = null;
          void refreshSessions().catch(() => undefined);
          break;

        case 'turn_cancelled':
          updateAssistant((m) => ({
            ...m,
            streaming: false,
            cancelled: true,
          }));
          setIsStreaming(false);
          activeTurnIdRef.current = null;
          activeAssistantIdRef.current = null;
          break;

        case 'error':
          setIsStreaming(false);
          activeTurnIdRef.current = null;
          activeAssistantIdRef.current = null;
          setMessages((prev) => [
            ...prev,
            {
              id: `sys-err-${Date.now()}`,
              role: 'assistant',
              text: '',
              errors: [
                {
                  code: event.code || 'SOCKET_ERROR',
                  message: event.message || 'Socket error.',
                  recoverable: true,
                },
              ],
              timestamp: new Date().toISOString(),
            },
          ]);
          break;

        default:
          break;
      }
    },
    [refreshApprovalsCount, refreshNotifications, refreshSessions],
  );

  const socket = useChatSocket({
    enabled: authState === 'authed',
    sessionId: activeSessionId,
    onEvent: handleWsEvent,
    onAuthRequired: () => handleAuthLost('Authentication expired. Please sign in again.'),
  });

  const handleSend = useCallback(
    (text: string, attachments: UploadedAttachment[]): boolean => {
      if (!activeSessionId) return false;
      const mode: AgentMode = meta?.active_mode ?? 'BUILD';
      const sent = socket.sendMessage({
        text,
        sessionId: activeSessionId,
        mode,
        attachments,
      });
      if (!sent) return false;

      setMessages((prev) => [
        ...prev,
        {
          id: `user-${Date.now()}`,
          role: 'user',
          text,
          mode,
          attachments,
          timestamp: new Date().toISOString(),
        },
      ]);
      setIsStreaming(true);
      return true;
    },
    [activeSessionId, meta?.active_mode, socket],
  );

  const handleNewSession = useCallback(async () => {
    try {
      const created = await createSession({
        model: meta?.active_model,
        active_agent: meta?.active_agent,
        workspace: meta?.active_workspace,
      });
      setSessions((prev) => [created, ...prev.filter((s) => s.id !== created.id)]);
      activeSessionIdRef.current = created.id;
      setActiveSessionId(created.id);
      setMessages([]);
      setIsStreaming(false);
      activeTurnIdRef.current = null;
      activeAssistantIdRef.current = null;
      socket.sendSwitchSession(created.id);
      navigate('chat');
    } catch {
      // handled by auth handler if 401
    }
  }, [meta?.active_agent, meta?.active_model, meta?.active_workspace, navigate, socket]);

  const handleSelectSession = useCallback(
    (sessionId: string) => {
      activeSessionIdRef.current = sessionId;
      setActiveSessionId(sessionId);
      socket.sendSwitchSession(sessionId);
      setIsStreaming(false);
      activeTurnIdRef.current = null;
      activeAssistantIdRef.current = null;
      void loadSessionMessages(sessionId);
      navigate('chat');
    },
    [loadSessionMessages, navigate, socket],
  );

  const handleRenameSession = useCallback(
    async (sessionId: string, title: string) => {
      const updated = await renameSession(sessionId, title);
      setSessions((prev) => prev.map((s) => (s.id === sessionId ? updated : s)));
    },
    [],
  );

  const handleClearSession = useCallback(
    async (sessionId: string) => {
      await clearSession(sessionId);
      if (sessionId === activeSessionId) {
        setMessages([]);
      }
      await refreshSessions();
    },
    [activeSessionId, refreshSessions],
  );

  const handleDeleteSession = useCallback(
    async (sessionId: string) => {
      await deleteSession(sessionId);
      const nextList = sessions.filter((s) => s.id !== sessionId);
      setSessions(nextList);
      if (sessionId === activeSessionId) {
        if (nextList.length > 0) {
          handleSelectSession(nextList[0].id);
        } else {
          await handleNewSession();
        }
      }
    },
    [activeSessionId, handleNewSession, handleSelectSession, sessions],
  );

  const handleUpdateContext = useCallback(
    async (patch: {
      model?: string;
      agent?: string;
      mode?: AgentMode;
      workspace?: string;
    }) => {
      const res = await updateContext({
        ...patch,
        session_id: activeSessionId || undefined,
      });
      setMeta((prev) =>
        prev
          ? {
              ...prev,
              active_model: res.active_model,
              active_agent: res.active_agent,
              active_mode: res.active_mode,
              active_workspace: res.active_workspace,
              models: prev.models.map((m) => ({
                ...m,
                active: m.id === res.active_model,
              })),
              server_status:
                typeof res.vision_supported === 'boolean'
                  ? { ...prev.server_status, vision_supported: res.vision_supported }
                  : prev.server_status,
            }
          : prev,
      );
    },
    [activeSessionId],
  );

  const handleMarkNotificationRead = useCallback(
    async (item: NotificationItem) => {
      if (!item.read) {
        try {
          const res = await markNotificationRead(item.id);
          setNotifications((prev) =>
            prev.map((n) => (n.id === item.id ? { ...n, read: true } : n)),
          );
          setUnreadNotificationsCount(res.unread_count);
        } catch {
          // ignore transient error
        }
      }
      setNotificationsOpen(false);
      if (item.url) {
        navigate(tabFromPath(item.url));
      }
    },
    [navigate],
  );

  const handleMarkAllNotificationsRead = useCallback(async () => {
    try {
      const res = await markAllNotificationsRead();
      setNotifications((prev) => prev.map((n) => ({ ...n, read: true })));
      setUnreadNotificationsCount(res.unread_count);
    } catch {
      // ignore transient error
    }
  }, []);

  const sendTestPushAction = webPush.sendTest;
  const refreshWebPush = webPush.refresh;

  const handleSendTestPush = useCallback(async () => {
    await sendTestPushAction();
    void refreshNotifications();
  }, [refreshNotifications, sendTestPushAction]);

  const handleSignOut = useCallback(async () => {
    await signOut();
    setMeta(null);
    setSessions([]);
    setActiveSessionId(null);
    setMessages([]);
    setNotifications([]);
    setUnreadNotificationsCount(0);
    setNotificationsOpen(false);
    setContextOpen(false);
    setPaletteOpen(false);
    setAuthState('unauthed');
    setAuthReason(null);
  }, []);

  const activeSessionTitle = useMemo(() => {
    const found = sessions.find((s) => s.id === activeSessionId);
    return found?.title || 'New session';
  }, [activeSessionId, sessions]);

  if (authState === 'checking') {
    return (
      <div
        className="app-height flex items-center justify-center"
        style={{ backgroundColor: 'var(--bg-canvas)', color: 'var(--text-muted)' }}
      >
        <Loader2 className="h-5 w-5 animate-spin" />
      </div>
    );
  }

  if (authState === 'unauthed') {
    return (
      <AuthGate
        reason={authReason}
        onAuthenticated={() => {
          setAuthReason(null);
          setAuthState('authed');
        }}
      />
    );
  }

  return (
    <>
      <AppShell
        activeTab={activeTab}
        onNavigate={navigate}
        sessionTitle={activeSessionTitle}
        socketStatus={socket.status}
        theme={theme}
        onToggleTheme={toggleTheme}
        pendingApprovalsCount={pendingApprovalsCount}
        unreadNotificationsCount={unreadNotificationsCount}
        onOpenSessions={() => setDrawerOpen(true)}
        onNewSession={() => void handleNewSession()}
        onOpenNotifications={() => {
          setNotificationsOpen(true);
          void refreshNotifications(true);
        }}
        onOpenPalette={() => setPaletteOpen(true)}
        onOpenContext={() => {
          setContextOpen(true);
          void refreshWebPush();
        }}
        onReconnect={() => socket.reconnectNow()}
      >
        {activeTab === 'chat' ? (
          <ChatView
            messages={messages}
            isStreaming={isStreaming}
            meta={meta}
            onSend={handleSend}
            onCancel={() => socket.sendCancel()}
            onOpenContext={() => setContextOpen(true)}
            onOpenApprovals={() => navigate('approvals')}
          />
        ) : activeTab === 'approvals' ? (
          <ApprovalsRunsView
            refreshKey={approvalsRefreshKey}
            onPendingCountChange={setPendingApprovalsCount}
          />
        ) : activeTab === 'vault' ? (
          <VaultView openCreateSignal={vaultCreateSignal} />
        ) : (
          <ScheduleView openCreateSignal={scheduleCreateSignal} />
        )}
      </AppShell>

      <SessionDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        sessions={sessions}
        activeSessionId={activeSessionId}
        onSelect={handleSelectSession}
        onCreate={() => void handleNewSession()}
        onRename={handleRenameSession}
        onClear={handleClearSession}
        onDelete={handleDeleteSession}
      />

      <ContextSheet
        open={contextOpen}
        onClose={() => setContextOpen(false)}
        meta={meta}
        theme={theme}
        onToggleTheme={toggleTheme}
        onUpdateContext={handleUpdateContext}
        onSignOut={() => void handleSignOut()}
        pushState={webPush.state}
        pushServerStatus={webPush.serverStatus}
        pushBusy={webPush.busy}
        pushFeedback={webPush.feedback}
        pushError={webPush.error}
        onEnablePush={() => void webPush.subscribe()}
        onDisablePush={() => void webPush.unsubscribe()}
        onSendTestPush={() => void handleSendTestPush()}
      />

      <NotificationsSheet
        open={notificationsOpen}
        onClose={() => setNotificationsOpen(false)}
        items={notifications}
        unreadCount={unreadNotificationsCount}
        loading={notificationsLoading}
        onRefresh={() => void refreshNotifications(true)}
        onMarkRead={(item) => void handleMarkNotificationRead(item)}
        onMarkAllRead={() => void handleMarkAllNotificationsRead()}
      />

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        sessions={sessions}
        mode={meta?.active_mode ?? 'BUILD'}
        theme={theme}
        onNavigate={navigate}
        onSelectSession={handleSelectSession}
        onNewSession={() => void handleNewSession()}
        onNewNote={() => {
          navigate('vault');
          setVaultCreateSignal((n) => n + 1);
        }}
        onNewReminder={() => {
          navigate('schedule');
          setScheduleCreateSignal((n) => n + 1);
        }}
        onRefreshApprovals={() => {
          navigate('approvals');
          setApprovalsRefreshKey((n) => n + 1);
          void refreshApprovalsCount();
        }}
        onSetMode={(nextMode) => void handleUpdateContext({ mode: nextMode })}
        onToggleTheme={toggleTheme}
        onOpenContext={() => setContextOpen(true)}
        onSignOut={() => void handleSignOut()}
      />
    </>
  );
}

export default App;
