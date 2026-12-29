import { useMemo, useState } from 'react';
import {
  Check,
  Eraser,
  MessageSquare,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import type { SessionSummary } from '../types';

interface SessionDrawerProps {
  open: boolean;
  onClose: () => void;
  sessions: SessionSummary[];
  activeSessionId: string | null;
  onSelect: (sessionId: string) => void;
  onCreate: () => void;
  onRename: (sessionId: string, title: string) => Promise<void>;
  onClear: (sessionId: string) => Promise<void>;
  onDelete: (sessionId: string) => Promise<void>;
}

function relativeTime(iso: string): string {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return 'now';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h`;
  return `${Math.floor(diffHr / 24)}d`;
}

export function SessionDrawer({
  open,
  onClose,
  sessions,
  activeSessionId,
  onSelect,
  onCreate,
  onRename,
  onClear,
  onDelete,
}: SessionDrawerProps) {
  const [query, setQuery] = useState('');
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState('');

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return sessions;
    return sessions.filter(
      (s) =>
        s.title.toLowerCase().includes(q) ||
        s.id.toLowerCase().includes(q) ||
        (s.model || '').toLowerCase().includes(q),
    );
  }, [query, sessions]);

  if (!open) return null;

  const commitRename = async (sessionId: string) => {
    const next = draftTitle.trim();
    setEditingId(null);
    if (!next) return;
    await onRename(sessionId, next);
  };

  return (
    <div className="fixed inset-0 z-40 flex" role="dialog" aria-modal="true" aria-label="Sessions">
      <button
        type="button"
        className="fixed inset-0 cursor-default bg-black/55"
        onClick={onClose}
        aria-label="Close sessions drawer"
      />
      <aside
        className="safe-top safe-bottom relative z-10 flex h-full w-[min(320px,86vw)] flex-col border-r"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
        <div
          className="flex h-13 shrink-0 items-center justify-between border-b px-3"
          style={{ borderColor: 'var(--border)' }}
        >
          <span className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
            Sessions
          </span>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => {
                onCreate();
                onClose();
              }}
              className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg transition-colors"
              style={{ color: 'var(--text-primary)' }}
              aria-label="New session"
              title="New session"
            >
              <Plus className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={onClose}
              className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg transition-colors"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Close drawer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="border-b p-2.5" style={{ borderColor: 'var(--border)' }}>
          <div
            className="flex h-10 items-center gap-2 rounded-lg border px-2.5"
            style={{
              backgroundColor: 'var(--bg-canvas)',
              borderColor: 'var(--border)',
            }}
          >
            <Search className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter sessions..."
              className="w-full bg-transparent text-xs outline-none"
              style={{ color: 'var(--text-primary)' }}
            />
          </div>
        </div>

        <div className="aja-scroll flex-1 overflow-y-auto p-2">
          {filtered.length === 0 ? (
            <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {sessions.length === 0 ? 'No saved sessions yet.' : 'No matching sessions.'}
            </div>
          ) : (
            <div className="space-y-1">
              {filtered.map((session) => {
                const isActive = session.id === activeSessionId;
                const isEditing = editingId === session.id;

                return (
                  <div
                    key={session.id}
                    className="group rounded-lg border transition-colors"
                    style={{
                      backgroundColor: isActive ? 'var(--bg-raised)' : 'transparent',
                      borderColor: isActive ? 'var(--border-strong)' : 'transparent',
                    }}
                  >
                    {isEditing ? (
                      <div className="flex items-center gap-1 p-1.5">
                        <input
                          type="text"
                          autoFocus
                          value={draftTitle}
                          onChange={(e) => setDraftTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') void commitRename(session.id);
                            if (e.key === 'Escape') setEditingId(null);
                          }}
                          className="h-9 min-w-0 flex-1 rounded border px-2 text-xs outline-none"
                          style={{
                            backgroundColor: 'var(--bg-canvas)',
                            borderColor: 'var(--border-strong)',
                            color: 'var(--text-primary)',
                          }}
                        />
                        <button
                          type="button"
                          onClick={() => void commitRename(session.id)}
                          className="flex h-9 w-9 cursor-pointer items-center justify-center rounded"
                          style={{ color: 'var(--ok)' }}
                          aria-label="Save name"
                        >
                          <Check className="h-4 w-4" />
                        </button>
                      </div>
                    ) : (
                      <div className="flex items-center">
                        <button
                          type="button"
                          onClick={() => {
                            onSelect(session.id);
                            onClose();
                          }}
                          className="flex min-h-[44px] min-w-0 flex-1 cursor-pointer items-center gap-2.5 px-2.5 py-2 text-left"
                        >
                          <MessageSquare
                            className="h-3.5 w-3.5 shrink-0"
                            style={{
                              color: isActive ? 'var(--accent-text)' : 'var(--text-muted)',
                            }}
                          />
                          <div className="min-w-0 flex-1">
                            <div
                              className="truncate text-xs font-medium"
                              style={{ color: 'var(--text-primary)' }}
                            >
                              {session.title || 'New session'}
                            </div>
                            <div
                              className="font-mono-tabular flex items-center gap-1.5 text-[10.5px]"
                              style={{ color: 'var(--text-muted)' }}
                            >
                              <span>{session.message_count} msgs</span>
                              {session.updated_at && (
                                <>
                                  <span>·</span>
                                  <span>{relativeTime(session.updated_at)}</span>
                                </>
                              )}
                            </div>
                          </div>
                        </button>

                        <div className="flex shrink-0 items-center pr-1">
                          <button
                            type="button"
                            onClick={() => {
                              setEditingId(session.id);
                              setDraftTitle(session.title);
                            }}
                            className="flex h-9 w-9 cursor-pointer items-center justify-center rounded"
                            style={{ color: 'var(--text-muted)' }}
                            aria-label="Rename session"
                            title="Rename"
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => void onClear(session.id)}
                            className="flex h-9 w-9 cursor-pointer items-center justify-center rounded"
                            style={{ color: 'var(--text-muted)' }}
                            aria-label="Clear session"
                            title="Clear history"
                          >
                            <Eraser className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => void onDelete(session.id)}
                            className="flex h-9 w-9 cursor-pointer items-center justify-center rounded"
                            style={{ color: 'var(--text-muted)' }}
                            aria-label="Delete session"
                            title="Delete"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
