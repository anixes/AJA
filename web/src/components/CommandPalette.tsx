import { useEffect, useMemo, useRef, useState } from 'react';
import {
  CalendarClock,
  FolderKanban,
  LogOut,
  MessageSquare,
  Moon,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Sun,
} from 'lucide-react';
import { useDialogA11y } from '../hooks/useDialogA11y';
import type { AgentMode, RouteTab, SessionSummary, ThemeMode } from '../types';

interface PaletteAction {
  id: string;
  label: string;
  hint?: string;
  group: string;
  icon: typeof MessageSquare;
  run: () => void;
}

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  sessions: SessionSummary[];
  mode: AgentMode;
  theme: ThemeMode;
  onNavigate: (tab: RouteTab) => void;
  onSelectSession: (id: string) => void;
  onNewSession: () => void;
  onNewNote: () => void;
  onNewReminder: () => void;
  onRefreshApprovals: () => void;
  onSetMode: (mode: AgentMode) => void;
  onToggleTheme: () => void;
  onOpenContext: () => void;
  onSignOut: () => void;
}

export function CommandPalette({
  open,
  onClose,
  sessions,
  mode,
  theme,
  onNavigate,
  onSelectSession,
  onNewSession,
  onNewNote,
  onNewReminder,
  onRefreshApprovals,
  onSetMode,
  onToggleTheme,
  onOpenContext,
  onSignOut,
}: CommandPaletteProps) {
  const [query, setQuery] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);

  useDialogA11y(open, onClose, dialogRef);

  useEffect(() => {
    if (open) {
      setQuery('');
      setSelectedIndex(0);
      window.requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [open]);

  const actions = useMemo<PaletteAction[]>(() => {
    const base: PaletteAction[] = [
      {
        id: 'new-chat',
        label: 'New chat session',
        group: 'Actions',
        icon: Plus,
        run: onNewSession,
      },
      {
        id: 'new-reminder',
        label: 'New reminder',
        hint: 'schedule',
        group: 'Actions',
        icon: CalendarClock,
        run: onNewReminder,
      },
      {
        id: 'quick-note',
        label: 'Quick note',
        hint: 'vault',
        group: 'Actions',
        icon: FolderKanban,
        run: onNewNote,
      },
      {
        id: 'refresh-approvals',
        label: 'Refresh approvals',
        group: 'Actions',
        icon: RefreshCw,
        run: onRefreshApprovals,
      },
      {
        id: 'toggle-mode',
        label: `Switch mode to ${mode === 'BUILD' ? 'PLAN' : 'BUILD'}`,
        hint: mode === 'BUILD' ? 'read-only' : 'edit',
        group: 'Actions',
        icon: SlidersHorizontal,
        run: () => onSetMode(mode === 'BUILD' ? 'PLAN' : 'BUILD'),
      },
      {
        id: 'open-context',
        label: 'Open model / agent / workspace settings',
        group: 'Actions',
        icon: SlidersHorizontal,
        run: onOpenContext,
      },
      {
        id: 'toggle-theme',
        label: `Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`,
        group: 'Actions',
        icon: theme === 'dark' ? Sun : Moon,
        run: onToggleTheme,
      },
      { id: 'nav-chat', label: 'Go to Chat', group: 'Navigate', icon: MessageSquare, run: () => onNavigate('chat') },
      { id: 'nav-approvals', label: 'Go to Approvals', group: 'Navigate', icon: ShieldCheck, run: () => onNavigate('approvals') },
      { id: 'nav-vault', label: 'Go to Vault', group: 'Navigate', icon: FolderKanban, run: () => onNavigate('vault') },
      { id: 'nav-schedule', label: 'Go to Schedule', group: 'Navigate', icon: CalendarClock, run: () => onNavigate('schedule') },
      { id: 'sign-out', label: 'Sign out', group: 'Account', icon: LogOut, run: onSignOut },
    ];

    const sessionItems: PaletteAction[] = sessions.slice(0, 12).map((s) => ({
      id: `sess-${s.id}`,
      label: s.title || s.id,
      hint: `${s.message_count} msgs`,
      group: 'Sessions',
      icon: MessageSquare,
      run: () => {
        onNavigate('chat');
        onSelectSession(s.id);
      },
    }));

    return [...base, ...sessionItems];
  }, [
    mode,
    onNavigate,
    onNewNote,
    onNewReminder,
    onNewSession,
    onOpenContext,
    onRefreshApprovals,
    onSelectSession,
    onSetMode,
    onSignOut,
    onToggleTheme,
    sessions,
    theme,
  ]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return actions;
    return actions.filter(
      (a) =>
        a.label.toLowerCase().includes(q) ||
        a.group.toLowerCase().includes(q) ||
        (a.hint || '').toLowerCase().includes(q),
    );
  }, [actions, query]);

  const safeIndex = Math.min(selectedIndex, Math.max(0, filtered.length - 1));

  useEffect(() => {
    if (!open) return;
    itemRefs.current[safeIndex]?.scrollIntoView({ block: 'nearest' });
  }, [open, safeIndex, filtered.length]);

  if (!open) return null;

  const execute = (action?: PaletteAction) => {
    if (!action) return;
    onClose();
    action.run();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center px-4 pt-[12vh]"
      role="dialog"
      aria-modal="true"
      aria-label="Command palette"
    >
      <button
        type="button"
        className="fixed inset-0 cursor-default bg-black/60"
        onClick={onClose}
        aria-label="Close command palette"
      />

      <div
        ref={dialogRef}
        tabIndex={-1}
        className="relative z-10 w-full max-w-[520px] overflow-hidden rounded-xl border outline-none"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border-strong)',
        }}
      >
        <div
          className="aja-focus-within-underline flex h-12 items-center gap-2.5 border-b px-3.5"
        >
          <Search className="h-4 w-4 shrink-0" style={{ color: 'var(--text-muted)' }} />
          <input
            ref={inputRef}
            data-autofocus
            type="text"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelectedIndex(0);
            }}
            onKeyDown={(e) => {
              if (e.key === 'ArrowDown') {
                e.preventDefault();
                setSelectedIndex((prev) => Math.min(filtered.length - 1, prev + 1));
              } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                setSelectedIndex((prev) => Math.max(0, prev - 1));
              } else if (e.key === 'Enter') {
                e.preventDefault();
                execute(filtered[safeIndex]);
              }
            }}
            placeholder="Type a command or session..."
            className="aja-raw-input w-full bg-transparent text-base sm:text-sm"
            style={{ color: 'var(--text-primary)' }}
          />
          <kbd
            className="font-mono-tabular hidden rounded border px-1.5 py-0.5 text-[10px] md:inline-block"
            style={{
              borderColor: 'var(--border-strong)',
              color: 'var(--text-muted)',
            }}
          >
            ESC
          </kbd>
        </div>

        <div className="aja-scroll max-h-[55vh] overflow-y-auto p-1.5">
          {filtered.length === 0 ? (
            <div className="py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              No matching commands.
            </div>
          ) : (
            filtered.map((action, idx) => {
              const Icon = action.icon;
              const active = idx === safeIndex;
              return (
                <button
                  key={action.id}
                  ref={(el) => {
                    itemRefs.current[idx] = el;
                  }}
                  type="button"
                  onMouseEnter={() => setSelectedIndex(idx)}
                  onClick={() => execute(action)}
                  className="aja-hover-row flex min-h-[44px] w-full cursor-pointer items-center gap-2.5 rounded-lg px-3 py-1.5 text-left text-xs md:min-h-[40px]"
                  style={{
                    backgroundColor: active ? 'var(--bg-hover)' : 'transparent',
                    color: 'var(--text-primary)',
                  }}
                >
                  <Icon className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
                  <span className="min-w-0 flex-1 truncate">{action.label}</span>
                  {action.hint && (
                    <span
                      className="font-mono-tabular shrink-0 text-[10.5px]"
                      style={{ color: 'var(--text-muted)' }}
                    >
                      {action.hint}
                    </span>
                  )}
                  <span
                    className="shrink-0 text-[10px] uppercase tracking-wider"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    {action.group}
                  </span>
                </button>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
