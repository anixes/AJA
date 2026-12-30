import { useEffect, useMemo, useRef, useState } from 'react';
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
import { isFinePointer, useDialogA11y } from '../hooks/useDialogA11y';
import type { SessionSummary } from '../types';
import { relativeTime } from '../utils/format';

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
  const [confirmAction, setConfirmAction] = useState<{
    id: string;
    kind: 'clear' | 'delete';
  } | null>(null);

  const drawerRef = useRef<HTMLElement | null>(null);
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  useDialogA11y(open, onClose, drawerRef);

  useEffect(() => {
    if (!open) {
      setConfirmAction(null);
      setEditingId(null);
    }
  }, [open]);

  useEffect(() => {
    if (editingId && isFinePointer()) {
      window.requestAnimationFrame(() => renameInputRef.current?.focus());
    }
  }, [editingId]);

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
        ref={drawerRef}
        tabIndex={-1}
        className="safe-top safe-bottom relative z-10 flex h-full w-[min(340px,88vw)] flex-col border-r outline-none"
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
              className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg"
              style={{ color: 'var(--text-primary)' }}
              aria-label="New session"
              title="New session"
            >
              <Plus className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={onClose}
              className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="Close drawer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="border-b p-2.5" style={{ borderColor: 'var(--border)' }}>
          <div
            className="aja-focus-within flex min-h-[44px] items-center gap-2 rounded-lg border px-2.5 md:min-h-[38px]"
            style={{ backgroundColor: 'var(--bg-canvas)' }}
          >
            <Search className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter sessions..."
              className="aja-raw-input min-h-[44px] w-full bg-transparent text-base sm:text-sm md:min-h-[36px] md:text-xs"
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
                const isConfirming = confirmAction?.id === session.id;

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
                          ref={renameInputRef}
                          type="text"
                          value={draftTitle}
                          onChange={(e) => setDraftTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') void commitRename(session.id);
                            if (e.key === 'Escape') {
                              e.preventDefault();
                              e.stopPropagation();
                              setEditingId(null);
                            }
                          }}
                          className="aja-field h-11 min-w-0 flex-1 rounded border px-2.5 text-base sm:text-sm md:h-9 md:text-xs"
                        />
                        <button
                          type="button"
                          onClick={() => void commitRename(session.id)}
                          className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded md:h-9 md:w-9"
                          style={{ color: 'var(--ok)' }}
                          aria-label="Save name"
                        >
                          <Check className="h-4 w-4" />
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingId(null)}
                          className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded md:h-9 md:w-9"
                          style={{ color: 'var(--text-muted)' }}
                          aria-label="Cancel rename"
                        >
                          <X className="h-4 w-4" />
                        </button>
                      </div>
                    ) : isConfirming ? (
                      <div className="flex items-center justify-between gap-2 px-2.5 py-2">
                        <span
                          className="min-w-0 truncate text-xs font-medium"
                          style={{ color: confirmAction.kind === 'delete' ? 'var(--err)' : 'var(--warn)' }}
                        >
                          {confirmAction.kind === 'delete' ? 'Delete session?' : 'Clear history?'}
                        </span>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => {
                              const kind = confirmAction.kind;
                              setConfirmAction(null);
                              if (kind === 'delete') void onDelete(session.id);
                              else void onClear(session.id);
                            }}
                            className="aja-hover-btn min-h-[44px] cursor-pointer rounded-md border px-3 text-xs font-medium md:min-h-[32px] md:px-2.5"
                            style={{
                              backgroundColor: confirmAction.kind === 'delete' ? 'var(--err-bg)' : 'var(--warn-bg)',
                              borderColor: confirmAction.kind === 'delete' ? 'var(--err-border)' : 'var(--warn-border)',
                              color: confirmAction.kind === 'delete' ? 'var(--err)' : 'var(--warn)',
                            }}
                          >
                            {confirmAction.kind === 'delete' ? 'Delete' : 'Clear'}
                          </button>
                          <button
                            type="button"
                            onClick={() => setConfirmAction(null)}
                            className="aja-surface-btn min-h-[44px] cursor-pointer rounded-md border px-3 text-xs md:min-h-[32px] md:px-2.5"
                          >
                            Cancel
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="flex items-center">
                        <button
                          type="button"
                          onClick={() => {
                            onSelect(session.id);
                            onClose();
                          }}
                          className="aja-hover-row flex min-h-[48px] min-w-0 flex-1 cursor-pointer items-center gap-2.5 rounded-l-lg px-2.5 py-2 text-left"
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

                        <div className="flex shrink-0 items-center pr-0.5">
                          <button
                            type="button"
                            onClick={() => {
                              setConfirmAction(null);
                              setEditingId(session.id);
                              setDraftTitle(session.title);
                            }}
                            className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded md:h-9 md:w-9"
                            style={{ color: 'var(--text-muted)' }}
                            aria-label="Rename session"
                            title="Rename"
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setEditingId(null);
                              setConfirmAction({ id: session.id, kind: 'clear' });
                            }}
                            className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded md:h-9 md:w-9"
                            style={{ color: 'var(--text-muted)' }}
                            aria-label="Clear session"
                            title="Clear history"
                          >
                            <Eraser className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setEditingId(null);
                              setConfirmAction({ id: session.id, kind: 'delete' });
                            }}
                            className="aja-icon-danger flex h-11 w-11 cursor-pointer items-center justify-center rounded md:h-9 md:w-9"
                            style={{ backgroundColor: 'transparent', borderColor: 'transparent' }}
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
