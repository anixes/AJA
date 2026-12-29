import { Bell, BellOff, Loader2, LogOut, Moon, Send, Sun, X } from 'lucide-react';
import type { AgentMode, MetaPayload, ThemeMode, VapidKeyStatus } from '../types';
import type { WebPushState } from '../hooks/useWebPush';

interface ContextSheetProps {
  open: boolean;
  onClose: () => void;
  meta: MetaPayload | null;
  theme: ThemeMode;
  onToggleTheme: () => void;
  onUpdateContext: (patch: {
    model?: string;
    agent?: string;
    mode?: AgentMode;
    workspace?: string;
  }) => Promise<void>;
  onSignOut: () => void;
  pushState: WebPushState;
  pushServerStatus: VapidKeyStatus | null;
  pushBusy: boolean;
  pushFeedback: string | null;
  pushError: string | null;
  onEnablePush: () => void;
  onDisablePush: () => void;
  onSendTestPush: () => void;
}

function pushStatusLabel(state: WebPushState): { text: string; color: string } {
  switch (state) {
    case 'subscribed':
      return { text: 'subscribed', color: 'var(--ok)' };
    case 'ready':
      return { text: 'enabled (off)', color: 'var(--text-secondary)' };
    case 'blocked':
      return { text: 'blocked', color: 'var(--err)' };
    case 'unsupported':
      return { text: 'unsupported', color: 'var(--text-muted)' };
    case 'unavailable':
      return { text: 'unavailable', color: 'var(--warn)' };
    default:
      return { text: 'checking…', color: 'var(--text-muted)' };
  }
}

export function ContextSheet({
  open,
  onClose,
  meta,
  theme,
  onToggleTheme,
  onUpdateContext,
  onSignOut,
  pushState,
  pushServerStatus,
  pushBusy,
  pushFeedback,
  pushError,
  onEnablePush,
  onDisablePush,
  onSendTestPush,
}: ContextSheetProps) {
  if (!open) return null;

  const activeMode = meta?.active_mode ?? 'BUILD';
  const activeModel = meta?.active_model ?? '';
  const activeAgent = meta?.active_agent ?? 'generalist';
  const activeWorkspace = meta?.active_workspace ?? '';
  const pushBadge = pushStatusLabel(pushState);

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center md:items-center md:p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Context and settings"
    >
      <button
        type="button"
        className="fixed inset-0 cursor-default bg-black/60"
        onClick={onClose}
        aria-label="Close context sheet"
      />

      <div
        className="safe-bottom relative z-10 w-full max-w-[460px] overflow-hidden rounded-t-2xl border md:rounded-xl"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
        <div
          className="flex h-12 items-center justify-between border-b px-4"
          style={{ borderColor: 'var(--border)' }}
        >
          <span className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
            Session Context
          </span>
          <button
            type="button"
            onClick={onClose}
            className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg md:h-9 md:w-9"
            style={{ color: 'var(--text-secondary)' }}
            aria-label="Close"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="aja-scroll max-h-[78dvh] space-y-3 overflow-y-auto p-3.5">
          {/* Mode */}
          <div>
            <div className="mb-1.5 text-[11px] font-medium uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
              Mode
            </div>
            <div
              className="grid grid-cols-2 gap-1 rounded-lg border p-1"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border)',
              }}
            >
              {(['BUILD', 'PLAN'] as AgentMode[]).map((mode) => {
                const selected = activeMode === mode;
                return (
                  <button
                    key={mode}
                    type="button"
                    onClick={() => void onUpdateContext({ mode })}
                    className="font-mono-tabular min-h-[44px] cursor-pointer rounded-md text-xs font-medium transition-colors md:min-h-[40px]"
                    style={{
                      backgroundColor: selected ? 'var(--bg-raised)' : 'transparent',
                      color: selected ? 'var(--text-primary)' : 'var(--text-muted)',
                      border: selected ? '1px solid var(--border-strong)' : '1px solid transparent',
                    }}
                  >
                    {mode}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Model */}
          <label className="block">
            <span className="mb-1.5 block text-[11px] font-medium uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
              Model
            </span>
            <select
              value={activeModel}
              onChange={(e) => void onUpdateContext({ model: e.target.value })}
              className="font-mono-tabular h-11 w-full rounded-lg border px-3 text-xs outline-none"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border-strong)',
                color: 'var(--text-primary)',
              }}
            >
              {!meta && <option value="">Loading...</option>}
              {meta?.models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.id} {m.configured ? '' : '(unconfigured)'}
                </option>
              ))}
            </select>
          </label>

          {/* Agent */}
          <label className="block">
            <span className="mb-1.5 block text-[11px] font-medium uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
              Agent Role
            </span>
            <select
              value={activeAgent}
              onChange={(e) => void onUpdateContext({ agent: e.target.value })}
              className="h-11 w-full rounded-lg border px-3 text-xs outline-none"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border-strong)',
                color: 'var(--text-primary)',
              }}
            >
              {!meta && <option value="generalist">generalist</option>}
              {meta?.agents.map((a) => (
                <option key={a.role || a.name} value={a.role || a.name}>
                  {a.role || a.name} — {a.description}
                </option>
              ))}
            </select>
          </label>

          {/* Workspace */}
          <label className="block">
            <span className="mb-1.5 block text-[11px] font-medium uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
              Workspace
            </span>
            <select
              value={activeWorkspace}
              onChange={(e) => void onUpdateContext({ workspace: e.target.value })}
              className="font-mono-tabular h-11 w-full rounded-lg border px-3 text-xs outline-none"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border-strong)',
                color: 'var(--text-primary)',
              }}
            >
              {!meta && <option value="">Loading...</option>}
              {meta?.workspaces.map((ws) => (
                <option key={ws} value={ws}>
                  {ws}
                </option>
              ))}
            </select>
          </label>

          {/* Web Push notifications */}
          <div
            className="space-y-2.5 rounded-lg border p-3"
            style={{
              backgroundColor: 'var(--bg-canvas)',
              borderColor: 'var(--border)',
            }}
          >
            <div className="flex items-center justify-between gap-2">
              <span
                className="text-[11px] font-medium uppercase tracking-wider"
                style={{ color: 'var(--text-muted)' }}
              >
                Notifications
              </span>
              <span
                className="font-mono-tabular text-[11px] font-medium"
                style={{ color: pushBadge.color }}
              >
                {pushBadge.text}
                {pushServerStatus ? ` · ${pushServerStatus.subscription_count} dev` : ''}
              </span>
            </div>

            <div className="flex items-center gap-2">
              {pushState === 'subscribed' ? (
                <button
                  type="button"
                  disabled={pushBusy}
                  onClick={onDisablePush}
                  className="flex h-11 flex-1 cursor-pointer items-center justify-center gap-2 rounded-lg border text-xs font-medium disabled:opacity-50"
                  style={{
                    backgroundColor: 'var(--bg-raised)',
                    borderColor: 'var(--border-strong)',
                    color: 'var(--text-primary)',
                  }}
                >
                  {pushBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <BellOff className="h-3.5 w-3.5" />}
                  <span>Disable push</span>
                </button>
              ) : (
                <button
                  type="button"
                  disabled={pushBusy || pushState !== 'ready'}
                  onClick={onEnablePush}
                  className="flex h-11 flex-1 cursor-pointer items-center justify-center gap-2 rounded-lg border text-xs font-medium disabled:cursor-not-allowed disabled:opacity-50"
                  style={{
                    backgroundColor: 'var(--bg-raised)',
                    borderColor: 'var(--border-strong)',
                    color: 'var(--text-primary)',
                  }}
                >
                  {pushBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Bell className="h-3.5 w-3.5" />}
                  <span>Enable push</span>
                </button>
              )}

              <button
                type="button"
                disabled={pushBusy}
                onClick={onSendTestPush}
                className="flex h-11 cursor-pointer items-center justify-center gap-1.5 rounded-lg border px-3 text-xs font-medium disabled:opacity-50"
                style={{
                  backgroundColor: 'transparent',
                  borderColor: 'var(--border-strong)',
                  color: 'var(--text-secondary)',
                }}
              >
                <Send className="h-3.5 w-3.5" />
                <span>Send test</span>
              </button>
            </div>

            {pushFeedback && (
              <div className="text-[11px]" style={{ color: 'var(--ok)' }}>
                {pushFeedback}
              </div>
            )}
            {pushError && (
              <div className="text-[11px]" style={{ color: 'var(--err)' }}>
                {pushError}
              </div>
            )}
            {!pushFeedback && !pushError && pushState === 'unavailable' && (
              <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                {pushServerStatus?.error
                  ? pushServerStatus.error
                  : 'Push transport is not active on the server yet (install pywebpush>=2.5.0).'}
              </div>
            )}
            {!pushFeedback && !pushError && pushState === 'blocked' && (
              <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                Allow notifications in Chrome site settings to receive background alerts.
              </div>
            )}
          </div>

          {/* Server capabilities (honest) */}
          {meta && (
            <div
              className="rounded-lg border px-3 py-2.5 text-[11px]"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: 'var(--border)',
                color: 'var(--text-secondary)',
              }}
            >
              <div className="font-mono-tabular flex flex-wrap gap-x-4 gap-y-1">
                <span>auth: {meta.server_status.auth_mode}</span>
                <span>stt: {meta.server_status.stt_configured ? 'ready' : 'unset'}</span>
                <span>vision: {meta.server_status.vision_supported ? 'ready' : 'not wired'}</span>
                <span>push: {meta.server_status.push_supported ? 'ready' : 'unavailable'}</span>
              </div>
            </div>
          )}

          {/* Theme + Sign out */}
          <div className="flex items-center gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
            <button
              type="button"
              onClick={onToggleTheme}
              className="flex h-11 flex-1 cursor-pointer items-center justify-center gap-2 rounded-lg border text-xs font-medium"
              style={{
                backgroundColor: 'var(--bg-raised)',
                borderColor: 'var(--border-strong)',
                color: 'var(--text-primary)',
              }}
            >
              {theme === 'dark' ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
              <span>{theme === 'dark' ? 'Light theme' : 'Dark theme'}</span>
            </button>
            <button
              type="button"
              onClick={onSignOut}
              className="flex h-11 cursor-pointer items-center justify-center gap-2 rounded-lg border px-4 text-xs font-medium"
              style={{
                backgroundColor: 'transparent',
                borderColor: 'var(--border-strong)',
                color: 'var(--err)',
              }}
            >
              <LogOut className="h-3.5 w-3.5" />
              <span>Sign out</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
