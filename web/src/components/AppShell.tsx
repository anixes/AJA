import type { ReactNode } from 'react';
import {
  Bell,
  CalendarClock,
  FolderKanban,
  Menu,
  MessageSquare,
  Plus,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Terminal,
} from 'lucide-react';
import type { RouteTab, SocketStatus } from '../types';

interface AppShellProps {
  activeTab: RouteTab;
  onNavigate: (tab: RouteTab) => void;
  sessionTitle: string;
  socketStatus: SocketStatus;
  pendingApprovalsCount?: number;
  unreadNotificationsCount?: number;
  onOpenSessions: () => void;
  onNewSession: () => void;
  onOpenNotifications: () => void;
  onOpenPalette: () => void;
  onOpenContext: () => void;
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

export function AppShell({
  activeTab,
  onNavigate,
  sessionTitle,
  socketStatus,
  pendingApprovalsCount = 0,
  unreadNotificationsCount = 0,
  onOpenSessions,
  onNewSession,
  onOpenNotifications,
  onOpenPalette,
  onOpenContext,
  children,
}: AppShellProps) {
  return (
    <div
      className="app-height flex w-full overflow-hidden"
      style={{ backgroundColor: 'var(--bg-canvas)', color: 'var(--text-primary)' }}
    >
      {/* Desktop slim left rail */}
      <nav
        aria-label="Primary navigation"
        className="hidden w-14 shrink-0 flex-col items-center justify-between border-r py-3 md:flex"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
        <div className="flex flex-col items-center gap-2">
          <div
            className="mb-2 flex h-9 w-9 items-center justify-center rounded-lg border"
            style={{
              backgroundColor: 'var(--bg-raised)',
              borderColor: 'var(--border-strong)',
              color: 'var(--text-primary)',
            }}
            title="AJA Console"
          >
            <Terminal className="h-4 w-4" />
          </div>

          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            return (
                <button
                key={item.id}
                type="button"
                onClick={() => onNavigate(item.id)}
                className="relative flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg border transition-colors"
                style={{
                  backgroundColor: active ? 'var(--bg-raised)' : 'transparent',
                  borderColor: active ? 'var(--border-strong)' : 'transparent',
                  color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                }}
                aria-label={item.label}
                aria-current={active ? 'page' : undefined}
                title={item.label}
              >
                <Icon className="h-[18px] w-[18px]" strokeWidth={1.85} />
                {item.id === 'approvals' && pendingApprovalsCount > 0 && (
                  <span
                    className="font-mono-tabular absolute -top-1 -right-1 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-[9.5px] font-semibold"
                    style={{
                      backgroundColor: 'var(--warn)',
                      color: 'var(--warn-fg)',
                    }}
                    aria-label={`${pendingApprovalsCount} pending approvals`}
                  >
                    {pendingApprovalsCount > 99 ? '99+' : pendingApprovalsCount}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <div className="flex flex-col items-center gap-1.5">
          <button
            type="button"
            onClick={onOpenPalette}
            className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg transition-colors"
            style={{ color: 'var(--text-muted)' }}
            aria-label="Command palette"
            title="Command palette (Ctrl+K)"
          >
            <Search className="h-[18px] w-[18px]" />
          </button>
          <button
            type="button"
            onClick={onOpenContext}
            className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg transition-colors"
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
                className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg transition-colors"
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
              className="hidden h-8 cursor-pointer items-center gap-2 rounded-lg border px-2.5 text-xs md:flex"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border)',
                color: 'var(--text-muted)',
              }}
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
                className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg transition-colors"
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
              className="relative flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg transition-colors"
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
                  className="font-mono-tabular absolute top-1.5 right-1.5 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-[9.5px] font-semibold"
                  style={{
                    backgroundColor: 'var(--accent-text)',
                    color: 'var(--accent-fg)',
                  }}
                >
                  {unreadNotificationsCount > 99 ? '99+' : unreadNotificationsCount}
                </span>
              )}
            </button>

            <button
              type="button"
              onClick={onOpenContext}
              className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg transition-colors md:hidden"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Context and settings"
            >
              <SlidersHorizontal className="h-4 w-4" />
            </button>
          </div>
        </header>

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
                className="relative flex min-h-[54px] cursor-pointer flex-col items-center justify-center gap-1 text-[10.5px] font-medium transition-colors"
                style={{
                  color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                }}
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
