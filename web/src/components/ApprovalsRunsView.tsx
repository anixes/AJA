import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  FolderGit2,
  Loader2,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Square,
  Terminal,
  X,
} from 'lucide-react';
import {
  ApiError,
  AuthRequiredError,
  cancelRun,
  fetchApprovals,
  fetchRunDetail,
  fetchRuns,
  resolveApproval,
  retryRun,
} from '../api';
import type { ApprovalItem, RunDetail, RunItem, RuntimeEventItem } from '../types';
import { DiffBlock } from './DiffBlock';

interface ApprovalsRunsViewProps {
  refreshKey?: number;
  onPendingCountChange?: (count: number) => void;
}

const RUN_STATUS_FILTERS = ['ALL', 'ACTIVE', 'PENDING', 'AWAITING_APPROVAL', 'DONE', 'FAILED', 'CANCELLED'] as const;

function formatRelativeCountdown(expiresAt: string | null, nowMs: number): { label: string; expired: boolean; urgent: boolean } {
  if (!expiresAt) return { label: 'No expiry', expired: false, urgent: false };
  const target = Date.parse(expiresAt);
  if (Number.isNaN(target)) return { label: 'Invalid expiry', expired: true, urgent: true };
  const diffSec = Math.floor((target - nowMs) / 1000);
  if (diffSec <= 0) return { label: 'Expired', expired: true, urgent: true };
  if (diffSec < 60) return { label: `${diffSec}s left`, expired: false, urgent: true };
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  if (mins < 60) return { label: `${mins}m ${String(secs).padStart(2, '0')}s`, expired: false, urgent: mins < 2 };
  const hrs = Math.floor(mins / 60);
  return { label: `${hrs}h ${mins % 60}m`, expired: false, urgent: false };
}

function formatShortTime(ts: string): string {
  if (!ts) return '—';
  const parsed = Date.parse(ts);
  if (Number.isNaN(parsed)) return ts.slice(0, 19);
  const d = new Date(parsed);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function formatShortDateTime(ts: string): string {
  if (!ts) return '—';
  const parsed = Date.parse(ts);
  if (Number.isNaN(parsed)) return ts.slice(0, 19);
  const d = new Date(parsed);
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

function riskColors(risk: string): { text: string; bg: string; border: string } {
  const r = risk.toLowerCase();
  if (r === 'critical' || r === 'high') {
    return { text: 'var(--err)', bg: 'var(--err-bg)', border: 'rgba(248, 113, 113, 0.3)' };
  }
  if (r === 'medium') {
    return { text: 'var(--warn)', bg: 'var(--warn-bg)', border: 'rgba(251, 191, 36, 0.3)' };
  }
  return { text: 'var(--ok)', bg: 'var(--ok-bg)', border: 'rgba(74, 222, 128, 0.28)' };
}

function statusColors(status: string): { text: string; bg: string } {
  const s = status.toUpperCase();
  if (s === 'DONE' || s === 'SUCCESS' || s === 'APPROVED' || s === 'RESOLVED') {
    return { text: 'var(--ok)', bg: 'var(--ok-bg)' };
  }
  if (s === 'FAILED' || s === 'ERROR' || s === 'REJECTED' || s === 'DENY' || s === 'DENIED' || s === 'BLOCKED') {
    return { text: 'var(--err)', bg: 'var(--err-bg)' };
  }
  if (s === 'AWAITING_APPROVAL' || s === 'PENDING' || s === 'EXPIRED' || s === 'CANCELLED') {
    return { text: 'var(--warn)', bg: 'var(--warn-bg)' };
  }
  if (s === 'ACTIVE' || s === 'RUNNING') {
    return { text: 'var(--accent-text)', bg: 'var(--accent-soft)' };
  }
  return { text: 'var(--text-secondary)', bg: 'var(--bg-raised)' };
}

export function ApprovalsRunsView({ refreshKey = 0, onPendingCountChange }: ApprovalsRunsViewProps) {
  const [segment, setSegment] = useState<'approvals' | 'runs'>('approvals');
  const [approvals, setApprovals] = useState<ApprovalItem[]>([]);
  const [pendingCount, setPendingCount] = useState(0);
  const [runs, setRuns] = useState<RunItem[]>([]);
  const [events, setEvents] = useState<RuntimeEventItem[]>([]);
  const [runFilter, setRunFilter] = useState<string>('ALL');

  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null);

  const [busyId, setBusyId] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set());
  const [confirmApproveId, setConfirmApproveId] = useState<string | null>(null);
  const [denyTargetId, setDenyTargetId] = useState<string | null>(null);
  const [denyNote, setDenyNote] = useState('');
  const [showEvents, setShowEvents] = useState(false);

  const [selectedRun, setSelectedRun] = useState<RunDetail | null>(null);
  const [runDetailLoading, setRunDetailLoading] = useState(false);
  const [runDetailError, setRunDetailError] = useState<string | null>(null);

  const [nowMs, setNowMs] = useState(() => Date.now());

  // Tick every second for live expiry countdowns
  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const loadData = useCallback(
    async (opts: { silent?: boolean; statusFilter?: string } = {}) => {
      if (opts.silent) {
        setRefreshing(true);
      } else {
        setLoading(true);
      }
      setError(null);
      try {
        const [apprRes, runsRes] = await Promise.all([
          fetchApprovals('pending'),
          fetchRuns(opts.statusFilter ?? runFilter),
        ]);
        setApprovals(apprRes.approvals);
        setPendingCount(apprRes.pending_count);
        onPendingCountChange?.(apprRes.pending_count);
        setRuns(runsRes.runs);
        setEvents(runsRes.events);
      } catch (err) {
        if (err instanceof AuthRequiredError) return;
        setError(err instanceof Error ? err.message : 'Failed to load approvals and runs.');
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [onPendingCountChange, runFilter],
  );

  useEffect(() => {
    void loadData();
  }, [loadData, refreshKey]);

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleResolve = async (item: ApprovalItem, action: 'approve' | 'deny', note?: string) => {
    const uiKey = `${item.source}:${item.id}`;
    setBusyId(uiKey);
    setFeedback(null);
    try {
      const res = await resolveApproval(item.id, {
        action,
        source: item.source,
        note: note?.trim() || undefined,
      });
      setConfirmApproveId(null);
      setDenyTargetId(null);
      setDenyNote('');
      setFeedback({
        tone: res.ok ? 'ok' : 'err',
        text: res.message || (action === 'approve' ? 'Approved.' : 'Denied.'),
      });
      await loadData({ silent: true });
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      const msg = err instanceof ApiError ? err.message : 'Failed to resolve approval.';
      setFeedback({ tone: 'err', text: msg });
      await loadData({ silent: true });
    } finally {
      setBusyId(null);
    }
  };

  const openRunDetail = async (runId: string) => {
    setRunDetailLoading(true);
    setRunDetailError(null);
    try {
      const detail = await fetchRunDetail(runId);
      setSelectedRun(detail);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setRunDetailError(err instanceof Error ? err.message : 'Failed to load run details.');
    } finally {
      setRunDetailLoading(false);
    }
  };

  const handleCancelRun = async (runId: string) => {
    setBusyId(runId);
    setFeedback(null);
    try {
      await cancelRun(runId);
      setFeedback({ tone: 'ok', text: `Cancelled run ${runId}.` });
      await loadData({ silent: true });
      if (selectedRun?.id === runId) {
        void openRunDetail(runId);
      }
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Cancel failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleRetryRun = async (runId: string) => {
    setBusyId(runId);
    setFeedback(null);
    try {
      await retryRun(runId);
      setFeedback({ tone: 'ok', text: `Re-queued run ${runId} as PENDING.` });
      await loadData({ silent: true });
      if (selectedRun?.id === runId) {
        void openRunDetail(runId);
      }
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Retry failed.' });
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden" style={{ backgroundColor: 'var(--bg-canvas)' }}>
      {/* Top segmented switcher + refresh */}
      <div
        className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2 md:px-4"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
      >
        <div
          className="inline-flex rounded-lg border p-0.5"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)' }}
          role="tablist"
          aria-label="Approvals and Runs sections"
        >
          <button
            type="button"
            role="tab"
            aria-selected={segment === 'approvals'}
            onClick={() => setSegment('approvals')}
            className="flex min-h-[36px] cursor-pointer items-center gap-2 rounded-md px-3 text-xs font-medium transition-colors"
            style={{
              backgroundColor: segment === 'approvals' ? 'var(--bg-raised)' : 'transparent',
              color: segment === 'approvals' ? 'var(--text-primary)' : 'var(--text-muted)',
            }}
          >
            <ShieldCheck className="h-3.5 w-3.5" />
            <span>Approvals</span>
            <span
              className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px]"
              style={{
                backgroundColor: pendingCount > 0 ? 'var(--warn-bg)' : 'var(--bg-surface)',
                color: pendingCount > 0 ? 'var(--warn)' : 'var(--text-muted)',
              }}
            >
              {pendingCount}
            </span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={segment === 'runs'}
            onClick={() => setSegment('runs')}
            className="flex min-h-[36px] cursor-pointer items-center gap-2 rounded-md px-3 text-xs font-medium transition-colors"
            style={{
              backgroundColor: segment === 'runs' ? 'var(--bg-raised)' : 'transparent',
              color: segment === 'runs' ? 'var(--text-primary)' : 'var(--text-muted)',
            }}
          >
            <Play className="h-3.5 w-3.5" />
            <span>Runs</span>
            <span
              className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px]"
              style={{ backgroundColor: 'var(--bg-surface)', color: 'var(--text-muted)' }}
            >
              {runs.length}
            </span>
          </button>
        </div>

        <button
          type="button"
          onClick={() => void loadData({ silent: true })}
          disabled={refreshing}
          className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border transition-colors md:min-h-[36px] md:w-auto md:gap-1.5 md:px-2.5 md:text-xs"
          style={{
            backgroundColor: 'var(--bg-raised)',
            borderColor: 'var(--border)',
            color: 'var(--text-secondary)',
          }}
          aria-label="Refresh approvals and runs"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
          <span className="hidden md:inline">Refresh</span>
        </button>
      </div>

      {/* Feedback banner */}
      {feedback && (
        <div
          className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2 text-xs md:px-4"
          style={{
            backgroundColor: feedback.tone === 'ok' ? 'var(--ok-bg)' : 'var(--err-bg)',
            borderColor: 'var(--border)',
            color: feedback.tone === 'ok' ? 'var(--ok)' : 'var(--err)',
          }}
        >
          <span className="font-mono-tabular min-w-0 truncate whitespace-pre-wrap">{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded"
            aria-label="Dismiss feedback"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Body */}
      <div className="aja-scroll min-h-0 flex-1 overflow-y-auto px-3 py-3 md:px-4">
        <div className="mx-auto w-full max-w-[960px] space-y-3">
          {error && (
            <div
              className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2.5 text-xs"
              style={{
                backgroundColor: 'var(--err-bg)',
                borderColor: 'rgba(248, 113, 113, 0.35)',
                color: 'var(--err)',
              }}
            >
              <span>{error}</span>
              <button
                type="button"
                onClick={() => void loadData()}
                className="min-h-[36px] cursor-pointer rounded border px-2.5 font-medium"
                style={{ borderColor: 'rgba(248, 113, 113, 0.4)' }}
              >
                Retry
              </button>
            </div>
          )}

          {loading ? (
            <div className="flex items-center justify-center py-16 text-xs" style={{ color: 'var(--text-muted)' }}>
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              Loading operator queue...
            </div>
          ) : segment === 'approvals' ? (
            approvals.length === 0 ? (
              <div
                className="flex flex-col items-center justify-center rounded-xl border px-6 py-14 text-center"
                style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
              >
                <ShieldCheck className="mb-3 h-7 w-7" style={{ color: 'var(--text-muted)' }} strokeWidth={1.6} />
                <p className="text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                  Queue clear
                </p>
                <p className="mt-1 max-w-[320px] text-xs" style={{ color: 'var(--text-muted)' }}>
                  No shell commands or mission plans are waiting for approval.
                </p>
              </div>
            ) : (
              approvals.map((item) => {
                const risk = riskColors(item.risk_level);
                const countdown = formatRelativeCountdown(item.expires_at, nowMs);
                const isExpired = item.expired || countdown.expired;
                const uiKey = `${item.source}:${item.id}`;
                const isExpanded = expandedIds.has(uiKey);
                const isBusy = busyId === uiKey;
                const needsConfirm = item.risk_level === 'high' || item.risk_level === 'critical';
                const confirming = confirmApproveId === uiKey;
                const denying = denyTargetId === uiKey;

                return (
                  <article
                    key={`${item.source}-${item.id}`}
                    className="overflow-hidden rounded-xl border"
                    style={{
                      backgroundColor: 'var(--bg-surface)',
                      borderColor: isExpired ? 'rgba(251, 191, 36, 0.35)' : 'var(--border)',
                    }}
                  >
                    {/* Header row */}
                    <div
                      className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2"
                      style={{ borderColor: 'var(--border)' }}
                    >
                      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                        <span
                          className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wider"
                          style={{
                            backgroundColor: 'var(--bg-raised)',
                            borderColor: 'var(--border-strong)',
                            color: 'var(--text-secondary)',
                          }}
                        >
                          {item.source === 'shell' ? <Terminal className="h-3 w-3" /> : <ShieldAlert className="h-3 w-3" />}
                          {item.source}
                        </span>
                        <span
                          className="rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider"
                          style={{
                            color: risk.text,
                            backgroundColor: risk.bg,
                            borderColor: risk.border,
                          }}
                        >
                          {item.risk_level} risk
                        </span>
                        <span className="font-mono-tabular truncate text-[11px]" style={{ color: 'var(--text-muted)' }}>
                          {item.id}
                        </span>
                      </div>

                      <span
                        className="font-mono-tabular inline-flex items-center gap-1 text-[11px]"
                        style={{ color: isExpired ? 'var(--err)' : countdown.urgent ? 'var(--warn)' : 'var(--text-muted)' }}
                      >
                        <Clock className="h-3 w-3" />
                        {countdown.label}
                      </span>
                    </div>

                    {/* Body */}
                    <div className="space-y-2.5 px-3 py-3">
                      <pre
                        className="font-mono-tabular aja-scroll m-0 overflow-x-auto rounded-lg border px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap break-all"
                        style={{
                          backgroundColor: 'var(--code-bg)',
                          borderColor: 'var(--border)',
                          color: 'var(--text-primary)',
                        }}
                      >
                        {item.command || item.target || item.title}
                      </pre>

                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]" style={{ color: 'var(--text-secondary)' }}>
                        <span className="inline-flex min-w-0 items-center gap-1">
                          <FolderGit2 className="h-3 w-3 shrink-0" style={{ color: 'var(--text-muted)' }} />
                          <span className="font-mono-tabular truncate">{item.workspace}</span>
                        </span>
                        <span style={{ color: 'var(--text-muted)' }}>via {item.requester_source}</span>
                      </div>

                      {item.operator_reason && (
                        <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                          {item.operator_reason}
                        </p>
                      )}

                      {/* Expandable details */}
                      {(item.reasons.length > 0 || item.dry_run_summary || item.rollback_path) && (
                        <button
                          type="button"
                          onClick={() => toggleExpand(uiKey)}
                          className="flex min-h-[36px] cursor-pointer items-center gap-1 text-[11px] font-medium"
                          style={{ color: 'var(--text-muted)' }}
                        >
                          {isExpanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                          <span>Review details & rollback</span>
                        </button>
                      )}

                      {isExpanded && (
                        <div
                          className="space-y-1.5 rounded-lg border px-3 py-2 text-[11px]"
                          style={{
                            backgroundColor: 'var(--bg-canvas)',
                            borderColor: 'var(--border)',
                            color: 'var(--text-secondary)',
                          }}
                        >
                          {item.reasons.length > 0 && (
                            <div>
                              <span className="font-semibold" style={{ color: 'var(--text-primary)' }}>Reasons: </span>
                              {item.reasons.join(' · ')}
                            </div>
                          )}
                          {item.dry_run_summary && (
                            <div>
                              <span className="font-semibold" style={{ color: 'var(--text-primary)' }}>Expected: </span>
                              {item.dry_run_summary}
                            </div>
                          )}
                          {item.rollback_path && (
                            <div className="font-mono-tabular">
                              <span className="font-sans font-semibold" style={{ color: 'var(--text-primary)' }}>Rollback: </span>
                              {item.rollback_path}
                            </div>
                          )}
                        </div>
                      )}

                      {/* Inline deny note form */}
                      {denying && (
                        <div
                          className="space-y-2 rounded-lg border p-2.5"
                          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-strong)' }}
                        >
                          <input
                            type="text"
                            value={denyNote}
                            onChange={(e) => setDenyNote(e.target.value)}
                            placeholder="Optional denial reason..."
                            className="min-h-[40px] w-full rounded-md border px-2.5 text-xs outline-none"
                            style={{
                              backgroundColor: 'var(--bg-surface)',
                              borderColor: 'var(--border)',
                              color: 'var(--text-primary)',
                            }}
                          />
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void handleResolve(item, 'deny', denyNote)}
                              className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border px-3 text-xs font-medium"
                              style={{
                                backgroundColor: 'var(--err-bg)',
                                borderColor: 'rgba(248, 113, 113, 0.4)',
                                color: 'var(--err)',
                              }}
                            >
                              {isBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <X className="h-3.5 w-3.5" />}
                              <span>Confirm Deny</span>
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setDenyTargetId(null);
                                setDenyNote('');
                              }}
                              className="min-h-[44px] cursor-pointer rounded-lg border px-3 text-xs"
                              style={{
                                backgroundColor: 'var(--bg-surface)',
                                borderColor: 'var(--border)',
                                color: 'var(--text-secondary)',
                              }}
                            >
                              Cancel
                            </button>
                          </div>
                        </div>
                      )}

                      {/* Action buttons (>=44px touch targets) */}
                      {!denying && (
                        <div className="flex flex-wrap items-center gap-2 pt-1">
                          {confirming ? (
                            <>
                              <button
                                type="button"
                                disabled={isBusy || isExpired}
                                onClick={() => void handleResolve(item, 'approve')}
                                className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border px-3 text-xs font-semibold"
                                style={{
                                  backgroundColor: 'var(--warn-bg)',
                                  borderColor: 'rgba(251, 191, 36, 0.45)',
                                  color: 'var(--warn)',
                                  opacity: isExpired ? 0.5 : 1,
                                }}
                              >
                                {isBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <AlertTriangle className="h-3.5 w-3.5" />}
                                <span>Confirm Execute ({item.risk_level})</span>
                              </button>
                              <button
                                type="button"
                                onClick={() => setConfirmApproveId(null)}
                                className="min-h-[44px] cursor-pointer rounded-lg border px-3 text-xs"
                                style={{
                                  backgroundColor: 'var(--bg-raised)',
                                  borderColor: 'var(--border)',
                                  color: 'var(--text-secondary)',
                                }}
                              >
                                Cancel
                              </button>
                            </>
                          ) : (
                            <>
                              <button
                                type="button"
                                disabled={isBusy || isExpired}
                                onClick={() => {
                                  if (needsConfirm) setConfirmApproveId(uiKey);
                                  else void handleResolve(item, 'approve');
                                }}
                                className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors"
                                style={{
                                  backgroundColor: 'var(--ok-bg)',
                                  borderColor: 'rgba(74, 222, 128, 0.35)',
                                  color: 'var(--ok)',
                                  opacity: isExpired || isBusy ? 0.45 : 1,
                                }}
                              >
                                {isBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                                <span>Approve</span>
                              </button>
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => setDenyTargetId(uiKey)}
                                className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors"
                                style={{
                                  backgroundColor: 'var(--err-bg)',
                                  borderColor: 'rgba(248, 113, 113, 0.3)',
                                  color: 'var(--err)',
                                  opacity: isBusy ? 0.5 : 1,
                                }}
                              >
                                <X className="h-3.5 w-3.5" />
                                <span>Deny</span>
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  </article>
                );
              })
            )
          ) : (
            /* Runs segment */
            <div className="space-y-3">
              {/* Status filter chips */}
              <div className="aja-scroll flex items-center gap-1.5 overflow-x-auto pb-1">
                {RUN_STATUS_FILTERS.map((st) => {
                  const active = runFilter === st;
                  return (
                    <button
                      key={st}
                      type="button"
                      onClick={() => {
                        setRunFilter(st);
                        void loadData({ silent: true, statusFilter: st });
                      }}
                      className="font-mono-tabular min-h-[36px] shrink-0 cursor-pointer rounded-md border px-2.5 text-[11px] font-medium transition-colors"
                      style={{
                        backgroundColor: active ? 'var(--bg-raised)' : 'var(--bg-surface)',
                        borderColor: active ? 'var(--border-strong)' : 'var(--border)',
                        color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                      }}
                    >
                      {st}
                    </button>
                  );
                })}
              </div>

              {runs.length === 0 ? (
                <div
                  className="rounded-xl border px-6 py-12 text-center"
                  style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
                >
                  <p className="text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                    No runs found
                  </p>
                  <p className="mt-1 text-xs" style={{ color: 'var(--text-muted)' }}>
                    {runFilter === 'ALL'
                      ? 'Missions dispatched through AJA will appear here.'
                      : `No runs match status ${runFilter}.`}
                  </p>
                </div>
              ) : (
                <div className="space-y-2">
                  {runs.map((run) => {
                    const sc = statusColors(run.status);
                    const isBusy = busyId === run.id;
                    return (
                      <div
                        key={run.id}
                        className="rounded-xl border p-3 transition-colors"
                        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
                      >
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => void openRunDetail(run.id)}
                            className="min-w-0 flex-1 cursor-pointer text-left"
                          >
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span
                                className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase"
                                style={{ color: sc.text, backgroundColor: sc.bg }}
                              >
                                {run.status}
                              </span>
                              <span className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                {run.id}
                              </span>
                              {run.assigned_worker && (
                                <span className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                  · {run.assigned_worker}
                                </span>
                              )}
                            </div>
                            <p className="mt-1 truncate text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                              {run.title}
                            </p>
                            {run.result_summary && (
                              <p className="mt-0.5 line-clamp-2 text-xs" style={{ color: 'var(--text-secondary)' }}>
                                {run.result_summary}
                              </p>
                            )}
                            <p className="font-mono-tabular mt-1 text-[10.5px]" style={{ color: 'var(--text-muted)' }}>
                              Updated {formatShortDateTime(run.updated_at || run.created_at)}
                            </p>
                          </button>

                          <div className="flex shrink-0 items-center gap-1.5">
                            {run.cancellable && (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void handleCancelRun(run.id)}
                                className="flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border px-2.5 text-xs md:min-h-[36px]"
                                style={{
                                  backgroundColor: 'var(--err-bg)',
                                  borderColor: 'rgba(248, 113, 113, 0.3)',
                                  color: 'var(--err)',
                                }}
                              >
                                <Square className="h-3 w-3" />
                                <span>Cancel</span>
                              </button>
                            )}
                            {run.retryable && (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void handleRetryRun(run.id)}
                                className="flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border px-2.5 text-xs md:min-h-[36px]"
                                style={{
                                  backgroundColor: 'var(--bg-raised)',
                                  borderColor: 'var(--border-strong)',
                                  color: 'var(--text-primary)',
                                }}
                              >
                                <RotateCcw className="h-3 w-3" />
                                <span>Retry</span>
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={() => void openRunDetail(run.id)}
                              className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border md:min-h-[36px] md:min-w-[36px]"
                              style={{
                                backgroundColor: 'var(--bg-raised)',
                                borderColor: 'var(--border)',
                                color: 'var(--text-secondary)',
                              }}
                              aria-label={`Open run ${run.id}`}
                            >
                              <ChevronRight className="h-4 w-4" />
                            </button>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Recent runtime events */}
              <div className="rounded-xl border" style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}>
                <button
                  type="button"
                  onClick={() => setShowEvents((prev) => !prev)}
                  className="flex min-h-[44px] w-full cursor-pointer items-center justify-between px-3 text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  <span>Runtime Event Tail ({events.length})</span>
                  {showEvents ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                </button>
                {showEvents && (
                  <div className="divide-y border-t" style={{ borderColor: 'var(--border)' }}>
                    {events.length === 0 ? (
                      <p className="px-3 py-4 text-xs" style={{ color: 'var(--text-muted)' }}>
                        No runtime events recorded.
                      </p>
                    ) : (
                      events.slice(0, 30).map((ev, idx) => {
                        const sc = statusColors(ev.status);
                        return (
                          <div
                            key={`${ev.event_id || idx}-${ev.timestamp}`}
                            className="flex flex-col gap-0.5 px-3 py-2 text-[11px]"
                            style={{ borderColor: 'var(--border)' }}
                          >
                            <div className="flex items-center justify-between gap-2">
                              <div className="flex min-w-0 items-center gap-1.5">
                                <span
                                  className="font-mono-tabular rounded px-1 py-0.5 text-[9.5px] font-semibold"
                                  style={{ color: sc.text, backgroundColor: sc.bg }}
                                >
                                  {ev.kind || ev.status || 'EVENT'}
                                </span>
                                {ev.target && (
                                  <span className="font-mono-tabular truncate" style={{ color: 'var(--text-muted)' }}>
                                    {ev.target}
                                  </span>
                                )}
                              </div>
                              <span className="font-mono-tabular shrink-0 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                                {formatShortTime(ev.timestamp)}
                              </span>
                            </div>
                            <p className="font-mono-tabular break-words text-[11px]" style={{ color: 'var(--text-secondary)' }}>
                              {ev.message || ev.command || '—'}
                            </p>
                          </div>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Run Detail Sheet */}
      {(selectedRun || runDetailLoading || runDetailError) && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center md:items-center md:p-6"
          role="dialog"
          aria-modal="true"
          aria-label="Run details"
        >
          <button
            type="button"
            className="fixed inset-0 cursor-default bg-black/65"
            onClick={() => {
              setSelectedRun(null);
              setRunDetailError(null);
            }}
            aria-label="Close run details"
          />
          <div
            className="safe-bottom relative z-10 flex max-h-[88dvh] w-full max-w-[760px] flex-col overflow-hidden rounded-t-2xl border md:rounded-xl"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-strong)' }}
          >
            <div
              className="flex shrink-0 items-center justify-between gap-2 border-b px-4 py-3"
              style={{ borderColor: 'var(--border)' }}
            >
              <div className="min-w-0">
                <p className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {selectedRun?.id || 'Run detail'}
                </p>
                <h2 className="truncate text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  {selectedRun?.title || 'Loading...'}
                </h2>
              </div>
              <button
                type="button"
                onClick={() => {
                  setSelectedRun(null);
                  setRunDetailError(null);
                }}
                className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg"
                style={{ color: 'var(--text-secondary)' }}
                aria-label="Close"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="aja-scroll min-h-0 flex-1 space-y-4 overflow-y-auto p-4">
              {runDetailLoading ? (
                <div className="flex items-center justify-center py-10 text-xs" style={{ color: 'var(--text-muted)' }}>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  Loading run logs...
                </div>
              ) : runDetailError ? (
                <p className="text-xs" style={{ color: 'var(--err)' }}>{runDetailError}</p>
              ) : selectedRun ? (
                <>
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <span
                      className="font-mono-tabular rounded px-2 py-0.5 text-[11px] font-semibold uppercase"
                      style={{
                        color: statusColors(selectedRun.status).text,
                        backgroundColor: statusColors(selectedRun.status).bg,
                      }}
                    >
                      {selectedRun.status}
                    </span>
                    <span className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
                      {selectedRun.workspace}
                    </span>
                  </div>

                  {selectedRun.diff && (
                    <div>
                      <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                        Diff
                      </h3>
                      <DiffBlock diff={selectedRun.diff} filePath={selectedRun.id} />
                    </div>
                  )}

                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                      Stdout Tail
                    </h3>
                    <pre
                      className="font-mono-tabular aja-scroll m-0 max-h-48 overflow-auto rounded-lg border p-3 text-[11.5px] leading-relaxed whitespace-pre-wrap"
                      style={{
                        backgroundColor: 'var(--code-bg)',
                        borderColor: 'var(--border)',
                        color: selectedRun.stdout_tail ? 'var(--text-primary)' : 'var(--text-muted)',
                      }}
                    >
                      {selectedRun.stdout_tail || '(no stdout recorded)'}
                    </pre>
                  </div>

                  {selectedRun.stderr_tail && (
                    <div>
                      <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--err)' }}>
                        Stderr Tail
                      </h3>
                      <pre
                        className="font-mono-tabular aja-scroll m-0 max-h-40 overflow-auto rounded-lg border p-3 text-[11.5px] leading-relaxed whitespace-pre-wrap"
                        style={{
                          backgroundColor: 'var(--err-bg)',
                          borderColor: 'rgba(248, 113, 113, 0.3)',
                          color: 'var(--err)',
                        }}
                      >
                        {selectedRun.stderr_tail}
                      </pre>
                    </div>
                  )}

                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                      Timeline ({selectedRun.timeline.length})
                    </h3>
                    {selectedRun.timeline.length === 0 ? (
                      <p className="text-xs" style={{ color: 'var(--text-muted)' }}>No timeline events yet.</p>
                    ) : (
                      <div className="divide-y rounded-lg border" style={{ borderColor: 'var(--border)' }}>
                        {selectedRun.timeline.map((ev, i) => (
                          <div key={`${ev.event_id}-${i}`} className="flex flex-col gap-0.5 px-3 py-2 text-[11px]">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-mono-tabular font-medium" style={{ color: 'var(--text-primary)' }}>
                                {ev.kind || ev.status}
                              </span>
                              <span className="font-mono-tabular text-[10px]" style={{ color: 'var(--text-muted)' }}>
                                {formatShortDateTime(ev.timestamp)}
                              </span>
                            </div>
                            <p className="font-mono-tabular break-words" style={{ color: 'var(--text-secondary)' }}>
                              {ev.message}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  {(selectedRun.cancellable || selectedRun.retryable) && (
                    <div className="flex items-center gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
                      {selectedRun.cancellable && (
                        <button
                          type="button"
                          disabled={busyId === selectedRun.id}
                          onClick={() => void handleCancelRun(selectedRun.id)}
                          className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border text-xs font-medium"
                          style={{
                            backgroundColor: 'var(--err-bg)',
                            borderColor: 'rgba(248, 113, 113, 0.3)',
                            color: 'var(--err)',
                          }}
                        >
                          <Square className="h-3.5 w-3.5" />
                          Cancel Run
                        </button>
                      )}
                      {selectedRun.retryable && (
                        <button
                          type="button"
                          disabled={busyId === selectedRun.id}
                          onClick={() => void handleRetryRun(selectedRun.id)}
                          className="flex min-h-[44px] flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border text-xs font-medium"
                          style={{
                            backgroundColor: 'var(--bg-raised)',
                            borderColor: 'var(--border-strong)',
                            color: 'var(--text-primary)',
                          }}
                        >
                          <RotateCcw className="h-3.5 w-3.5" />
                          Retry Run
                        </button>
                      )}
                    </div>
                  )}
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
