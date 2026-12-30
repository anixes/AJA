import type { ReactNode } from 'react';
import {
  Bell,
  CalendarClock,
  FolderKanban,
  Menu,
  MessageSquare,
  Moon,
  Plus,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Sun,
  Terminal,
} from 'lucide-react';
import type { RouteTab, SocketStatus, ThemeMode } from '../types';

interface AppShellProps {
  activeTab: RouteTab;
  onNavigate: (tab: RouteTab) => void;
  sessionTitle: string;
  socketStatus: SocketStatus;
  theme: ThemeMode;
  onToggleTheme: () => void;
  pendingApprovalsCount?: number;
  unreadNotificationsCount?: number;
  onOpenSessions: () => void;
  onNewSession: () => void;
  onOpenNotifications: () => void;
  onOpenPalette: () => void;
  onOpenContext: () => void;
  onReconnect: () => void;
  children: ReactNode;
}

const NAV_ITEMS: Array<{ id: RouteTab; label: string; icon: typeof MessageSquare }> = [
  { id: 'chat', label: 'Chat', icon: MessageSquare },
  { id: 'approvals', label: 'Approvals', icon: ShieldCheck },
  { id: 'vault', label: 'Vault', icon: FolderKanban },
  { id: 'schedule', label: 'Schedule', icon: CalendarClock },
];

function statusDotColor(status: SocketStatus): string {
  if (status === 'connected') return 'var(--ok)';
  if (status === 'connecting' || status === 'reconnecting') return 'var(--warn)';
  return 'var(--err)';
}

function navAriaLabel(itemId: RouteTab, label: string, pendingApprovalsCount: number): string {
  if (itemId === 'approvals' && pendingApprovalsCount > 0) {
    return `${label} (${pendingApprovalsCount} pending)`;
  }
  return label;
}

export function AppShell({
  activeTab,
  onNavigate,
  sessionTitle,
  socketStatus,
  theme,
  onToggleTheme,
  pendingApprovalsCount = 0,
  unreadNotificationsCount = 0,
  onOpenSessions,
  onNewSession,
  onOpenNotifications,
  onOpenPalette,
  onOpenContext,
  onReconnect,
  children,
}: AppShellProps) {
  const showDisconnectBanner =
    socketStatus === 'reconnecting' || socketStatus === 'disconnected';

  return (
    <div
      className="app-height flex w-full overflow-hidden"
      style={{ backgroundColor: 'var(--bg-canvas)', color: 'var(--text-primary)' }}
    >
      {/* Desktop slim left rail */}
      <nav
        aria-label="Primary navigation"
        className="hidden w-14 shrink-0 flex-col items-center justify-between border-r pb-3 md:flex"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
        <div className="flex w-full flex-col items-center">
          {/* Aligned exactly with the h-13 top header bar */}
          <div
            className="mb-2 flex h-13 w-full items-center justify-center border-b"
            style={{ borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            title="AJA Console"
          >
            <Terminal className="h-[18px] w-[18px]" strokeWidth={2.1} />
          </div>

          <div className="flex flex-col items-center gap-1.5">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon;
              const active = activeTab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => onNavigate(item.id)}
                  className="aja-nav-item relative flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg border"
                  style={{
                    backgroundColor: active ? 'var(--bg-raised)' : 'transparent',
                    borderColor: active ? 'var(--border-strong)' : 'transparent',
                    color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                  }}
                  aria-label={navAriaLabel(item.id, item.label, pendingApprovalsCount)}
                  aria-current={active ? 'page' : undefined}
                  title={navAriaLabel(item.id, item.label, pendingApprovalsCount)}
                >
                  <Icon className="h-[18px] w-[18px]" strokeWidth={1.85} />
                  {item.id === 'approvals' && pendingApprovalsCount > 0 && (
                    <span
                      aria-hidden="true"
                      className="font-mono-tabular absolute -top-1 -right-1 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-[9.5px] font-semibold"
                      style={{
                        backgroundColor: 'var(--warn)',
                        color: 'var(--warn-fg)',
                      }}
                    >
                      {pendingApprovalsCount > 99 ? '99+' : pendingApprovalsCount}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>

        <div className="flex flex-col items-center gap-1.5">
          <button
            type="button"
            onClick={onToggleTheme}
            className="aja-nav-item flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg"
            style={{ color: 'var(--text-muted)' }}
            aria-label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            title={theme === 'dark' ? 'Light theme' : 'Dark theme'}
          >
            {theme === 'dark' ? (
              <Sun className="h-[18px] w-[18px]" />
            ) : (
              <Moon className="h-[18px] w-[18px]" />
            )}
          </button>
          <button
            type="button"
            onClick={onOpenContext}
            className="aja-nav-item flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg"
            style={{ color: 'var(--text-muted)' }}
            aria-label="Context and settings"
            title="Context & settings"
          >
            <SlidersHorizontal className="h-[18px] w-[18px]" />
          </button>
        </div>
      </nav>

      {/* Main column */}
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Top bar */}
        <header
          className="safe-top safe-x flex h-13 shrink-0 items-center justify-between gap-2 border-b px-2 md:px-3"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderColor: 'var(--border)',
          }}
        >
          <div className="flex min-w-0 items-center gap-1">
            {activeTab === 'chat' && (
              <button
                type="button"
                onClick={onOpenSessions}
                className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg"
                style={{ color: 'var(--text-secondary)' }}
                aria-label="Open sessions"
                title="Sessions"
              >
                <Menu className="h-4 w-4" />
              </button>
            )}

            <div className="flex min-w-0 items-center gap-2 px-1">
              <span
                className="h-2 w-2 shrink-0 rounded-full"
                style={{ backgroundColor: statusDotColor(socketStatus) }}
                title={`Stream: ${socketStatus}`}
                aria-label={`Connection status: ${socketStatus}`}
              />
              <h1
                className="truncate text-sm font-medium tracking-tight"
                style={{ color: 'var(--text-primary)' }}
              >
                {activeTab === 'chat'
                  ? sessionTitle || 'New session'
                  : NAV_ITEMS.find((i) => i.id === activeTab)?.label}
              </h1>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              onClick={onOpenPalette}
              className="aja-surface-btn hidden h-8 cursor-pointer items-center gap-2 rounded-lg border px-2.5 text-xs md:flex"
              aria-label="Open command palette"
            >
              <Search className="h-3.5 w-3.5" />
              <span>Command</span>
              <kbd className="font-mono-tabular text-[10px] opacity-80">Ctrl+K</kbd>
            </button>

            {activeTab === 'chat' && (
              <button
                type="button"
                onClick={onNewSession}
                className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg"
                style={{ color: 'var(--text-secondary)' }}
                aria-label="New session"
                title="New session"
              >
                <Plus className="h-4 w-4" />
              </button>
            )}

            <button
              type="button"
              onClick={onOpenNotifications}
              className="aja-hover-btn relative flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg"
              style={{ color: 'var(--text-secondary)' }}
              aria-label={
                unreadNotificationsCount > 0
                  ? `Notifications (${unreadNotificationsCount} unread)`
                  : 'Notifications'
              }
              title="Notifications"
            >
              <Bell className="h-4 w-4" />
              {unreadNotificationsCount > 0 && (
                <span
                  aria-hidden="true"
                  className="font-mono-tabular absolute top-1.5 right-1.5 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-[9.5px] font-semibold"
                  style={{
                    backgroundColor: 'var(--accent-text)',
                    color: 'var(--accent-text-fg)',
                  }}
                >
                  {unreadNotificationsCount > 99 ? '99+' : unreadNotificationsCount}
                </span>
              )}
            </button>

            {/* Chat already exposes context settings in the composer pill */}
            {activeTab !== 'chat' && (
              <button
                type="button"
                onClick={onOpenContext}
                className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg md:hidden"
                style={{ color: 'var(--text-secondary)' }}
                aria-label="Context and settings"
              >
                <SlidersHorizontal className="h-4 w-4" />
              </button>
            )}
          </div>
        </header>

        {/* Global reconnect / offline banner across all tabs */}
        {showDisconnectBanner && (
          <div
            role="status"
            aria-live="polite"
            className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-1.5 text-xs md:px-4"
            style={{
              backgroundColor: 'var(--warn-bg)',
              borderColor: 'var(--warn-border)',
              color: 'var(--warn)',
            }}
          >
            <span>
              {socketStatus === 'reconnecting'
                ? 'Reconnecting live stream...'
                : 'Offline — live stream disconnected.'}
            </span>
            <button
              type="button"
              onClick={onReconnect}
              className="aja-hover-btn min-h-[44px] cursor-pointer rounded-md border px-3 text-xs font-medium md:min-h-[30px] md:px-2.5 md:text-[11px]"
              style={{ borderColor: 'var(--warn-border)', color: 'var(--warn)' }}
            >
              Retry
            </button>
          </div>
        )}

        {/* Active screen */}
        <main className="min-h-0 flex-1 overflow-hidden">{children}</main>

        {/* Mobile thumb-friendly bottom nav (4 tabs, >=44px tap targets) */}
        <nav
          aria-label="Mobile navigation"
          className="safe-bottom safe-x grid shrink-0 grid-cols-4 border-t md:hidden"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderColor: 'var(--border)',
          }}
        >
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onNavigate(item.id)}
                className="aja-hover-btn relative flex min-h-[54px] cursor-pointer flex-col items-center justify-center gap-1 text-[10.5px] font-medium"
                style={{
                  color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                }}
                aria-label={navAriaLabel(item.id, item.label, pendingApprovalsCount)}
                aria-current={active ? 'page' : undefined}
              >
                <span className="relative flex items-center justify-center">
                  <Icon
                    className="h-[19px] w-[19px]"
                    strokeWidth={active ? 2.1 : 1.7}
                    style={{ color: active ? 'var(--accent-text)' : 'var(--text-muted)' }}
                  />
                  {item.id === 'approvals' && pendingApprovalsCount > 0 && (
                    <span
                      aria-hidden="true"
                      className="font-mono-tabular absolute -top-1.5 -right-2.5 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-[9px] font-semibold"
                      style={{
                        backgroundColor: 'var(--warn)',
                        color: 'var(--warn-fg)',
                      }}
                    >
                      {pendingApprovalsCount > 99 ? '99+' : pendingApprovalsCount}
                    </span>
                  )}
                </span>
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>
      </div>
    </div>
  );
}
