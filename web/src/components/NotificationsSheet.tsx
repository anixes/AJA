import { useRef, useState } from 'react';
import {
  AlertTriangle,
  Bell,
  CalendarClock,
  CheckCheck,
  Loader2,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  X,
} from 'lucide-react';
import { useDialogA11y } from '../hooks/useDialogA11y';
import type { NotificationItem } from '../types';
import { relativeTime } from '../utils/format';

interface NotificationsSheetProps {
  open: boolean;
  onClose: () => void;
  items: NotificationItem[];
  unreadCount: number;
  loading: boolean;
  onRefresh: () => void;
  onMarkRead: (item: NotificationItem) => void;
  onMarkAllRead: () => void;
}

function kindMeta(kind: string): { icon: typeof Bell; color: string; label: string } {
  switch (kind) {
    case 'approval':
      return { icon: ShieldAlert, color: 'var(--warn)', label: 'Approval' };
    case 'reminder':
    case 'briefing':
      return { icon: CalendarClock, color: 'var(--accent-text)', label: kind === 'briefing' ? 'Briefing' : 'Reminder' };
    case 'error':
      return { icon: AlertTriangle, color: 'var(--err)', label: 'Failure' };
    case 'test':
      return { icon: Sparkles, color: 'var(--ok)', label: 'Test' };
    default:
      return { icon: Bell, color: 'var(--text-secondary)', label: 'Info' };
  }
}

export function NotificationsSheet({
  open,
  onClose,
  items,
  unreadCount,
  loading,
  onRefresh,
  onMarkRead,
  onMarkAllRead,
}: NotificationsSheetProps) {
  const [filter, setFilter] = useState<'all' | 'unread'>('all');
  const sheetRef = useRef<HTMLDivElement | null>(null);
  useDialogA11y(open, onClose, sheetRef);

  if (!open) return null;

  const visible = filter === 'unread' ? items.filter((item) => !item.read) : items;

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center md:items-start md:justify-end md:p-4 md:pt-14"
      role="dialog"
      aria-modal="true"
      aria-label="Notification inbox"
    >
      <button
        type="button"
        className="fixed inset-0 cursor-default bg-black/60 md:bg-black/35"
        onClick={onClose}
        aria-label="Close notifications"
      />

      <div
        ref={sheetRef}
        tabIndex={-1}
        className="safe-bottom relative z-10 flex max-h-[82dvh] w-full max-w-[440px] flex-col overflow-hidden rounded-t-2xl border outline-none md:max-h-[calc(100dvh-5rem)] md:rounded-xl"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
        <div
          className="flex min-h-13 shrink-0 items-center justify-between border-b px-3 md:h-12"
          style={{ borderColor: 'var(--border)' }}
        >
          <div className="flex items-center gap-2">
            <Bell className="h-4 w-4" style={{ color: 'var(--text-secondary)' }} />
            <span className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
              Inbox
            </span>
            {unreadCount > 0 && (
              <span
                className="font-mono-tabular rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
                style={{
                  backgroundColor: 'var(--accent-text)',
                  color: 'var(--accent-text-fg)',
                }}
              >
                {unreadCount}
              </span>
            )}
          </div>

          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={onRefresh}
              disabled={loading}
              className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg disabled:opacity-50 md:h-9 md:w-9"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Refresh notifications"
              title="Refresh"
            >
              {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            </button>
            <button
              type="button"
              onClick={onMarkAllRead}
              disabled={unreadCount === 0}
              className="aja-hover-btn flex h-11 min-w-[44px] cursor-pointer items-center justify-center gap-1 rounded-lg px-2 text-xs font-medium disabled:opacity-40 md:h-9 md:min-w-0 md:px-2.5"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Mark all read"
              title="Mark all read"
            >
              <CheckCheck className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">Read all</span>
            </button>
            <button
              type="button"
              onClick={onClose}
              className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg md:h-9 md:w-9"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Close"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div
          className="flex shrink-0 items-center gap-1.5 border-b px-3 py-1.5"
          style={{ borderColor: 'var(--border)' }}
        >
          {(['all', 'unread'] as const).map((tab) => {
            const active = filter === tab;
            return (
              <button
                key={tab}
                type="button"
                onClick={() => setFilter(tab)}
                className="aja-hover-btn min-h-[44px] cursor-pointer rounded-md px-3.5 text-xs font-medium capitalize md:min-h-[32px] md:px-2.5"
                style={{
                  backgroundColor: active ? 'var(--bg-raised)' : 'transparent',
                  color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                  border: active ? '1px solid var(--border-strong)' : '1px solid transparent',
                }}
              >
                {tab === 'unread' ? `Unread (${unreadCount})` : `All (${items.length})`}
              </button>
            );
          })}
        </div>

        <div className="aja-scroll min-h-0 flex-1 overflow-y-auto">
          {visible.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-6 py-12 text-center">
              <Bell className="mb-2 h-5 w-5" style={{ color: 'var(--text-muted)' }} />
              <div className="text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                {filter === 'unread' ? 'No unread notifications' : 'Inbox is empty'}
              </div>
              <div className="mt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                Approvals, reminders, briefings, and test pushes appear here.
              </div>
            </div>
          ) : (
            <ul className="divide-y" style={{ borderColor: 'var(--border)' }}>
              {visible.map((item) => {
                const info = kindMeta(item.kind);
                const Icon = info.icon;
                const hasCustomRoute = Boolean(item.url && item.url !== '/');
                return (
                  <li key={item.id} style={{ borderColor: 'var(--border)' }}>
                    <button
                      type="button"
                      onClick={() => onMarkRead(item)}
                      className="aja-hover-row flex min-h-[48px] w-full cursor-pointer items-start gap-3 px-3.5 py-3 text-left"
                      style={{
                        backgroundColor: item.read ? undefined : 'var(--bg-canvas)',
                      }}
                    >
                      <div
                        className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-md border"
                        style={{
                          backgroundColor: 'var(--bg-raised)',
                          borderColor: 'var(--border)',
                          color: info.color,
                        }}
                      >
                        <Icon className="h-3.5 w-3.5" />
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span
                            className="truncate text-xs font-medium"
                            style={{ color: 'var(--text-primary)' }}
                          >
                            {item.title}
                          </span>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <span
                              className="font-mono-tabular text-[10px]"
                              style={{ color: 'var(--text-muted)' }}
                            >
                              {relativeTime(item.created_at)}
                            </span>
                            {!item.read && (
                              <span
                                className="h-2 w-2 rounded-full"
                                style={{ backgroundColor: 'var(--accent-text)' }}
                                aria-label="Unread"
                              />
                            )}
                          </div>
                        </div>
                        {item.body && (
                          <p
                            className="mt-0.5 line-clamp-2 text-[11.5px] leading-relaxed"
                            style={{ color: 'var(--text-secondary)' }}
                          >
                            {item.body}
                          </p>
                        )}
                        <div className="font-mono-tabular mt-1 flex items-center gap-2 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          <span>{info.label}</span>
                          {hasCustomRoute && (
                            <>
                              <span>→</span>
                              <span>{item.url}</span>
                            </>
                          )}
                        </div>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>
    </div>
  );
}
