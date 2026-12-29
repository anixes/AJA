import { useCallback, useEffect, useState } from 'react';
import {
  Bell,
  CalendarClock,
  Clock,
  Loader2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-react';
import {
  AuthRequiredError,
  createScheduleItem,
  deleteScheduleItem,
  fetchSchedule,
  pauseScheduleItem,
  resumeScheduleItem,
  runScheduleItemNow,
  snoozeScheduleItem,
} from '../api';
import type { ScheduleItem, ScheduleResponse } from '../types';

interface ScheduleViewProps {
  openCreateSignal?: number;
}

const QUICK_REMINDER_TIMES = [
  { label: 'in 15m', value: 'in 15m' },
  { label: 'in 1h', value: 'in 1h' },
  { label: 'tonight', value: 'tonight' },
  { label: 'tomorrow 9am', value: 'tomorrow 9am' },
];

const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

function formatTimestamp(ts: string | number | null): string {
  if (!ts) return '—';
  const date = typeof ts === 'number' ? new Date(ts * 1000) : new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts).slice(0, 19);
  return `${date.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

function formatClock(hour?: number, minute?: number): string {
  if (hour === undefined) return '—';
  return `${String(hour).padStart(2, '0')}:${String(minute ?? 0).padStart(2, '0')}`;
}

export function ScheduleView({ openCreateSignal = 0 }: ScheduleViewProps) {
  const [data, setData] = useState<ScheduleResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null);

  const [busyId, setBusyId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [snoozeTargetId, setSnoozeTargetId] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [kind, setKind] = useState<'reminder' | 'cron' | 'interval'>('reminder');
  const [goal, setGoal] = useState('');
  const [when, setWhen] = useState('in 1h');
  const [expr, setExpr] = useState('0 9 * * *');
  const [research, setResearch] = useState(false);
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    if (openCreateSignal > 0) {
      setCreateOpen(true);
    }
  }, [openCreateSignal]);

  const loadSchedule = useCallback(async (silent = false) => {
    if (silent) setRefreshing(true);
    else setLoading(true);
    setError(null);
    try {
      const res = await fetchSchedule();
      setData(res);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setError(err instanceof Error ? err.message : 'Failed to load schedule.');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadSchedule();
  }, [loadSchedule]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!goal.trim()) return;
    setCreating(true);
    setFeedback(null);
    try {
      await createScheduleItem({
        goal: goal.trim(),
        kind,
        when: kind === 'reminder' ? when.trim() : undefined,
        schedule_expr: kind === 'reminder' ? undefined : expr.trim(),
        research: kind === 'reminder' ? false : research,
      });
      setGoal('');
      setCreateOpen(false);
      setFeedback({ tone: 'ok', text: `Created ${kind}.` });
      await loadSchedule(true);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Failed to create item.' });
    } finally {
      setCreating(false);
    }
  };

  const handlePauseResume = async (item: ScheduleItem) => {
    setBusyId(item.id);
    setFeedback(null);
    try {
      if (item.paused) {
        await resumeScheduleItem(item.id);
        setFeedback({ tone: 'ok', text: `Resumed ${item.id}.` });
      } else {
        await pauseScheduleItem(item.id);
        setFeedback({ tone: 'ok', text: `Paused ${item.id}.` });
      }
      await loadSchedule(true);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Update failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleSnooze = async (itemId: string, opts: { minutes?: number; until?: string; label: string }) => {
    setBusyId(itemId);
    setFeedback(null);
    try {
      await snoozeScheduleItem(itemId, { minutes: opts.minutes, until: opts.until });
      setSnoozeTargetId(null);
      setFeedback({ tone: 'ok', text: `Snoozed ${itemId} (${opts.label}).` });
      await loadSchedule(true);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Snooze failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleRunNow = async (item: ScheduleItem) => {
    setBusyId(item.id);
    setFeedback(null);
    try {
      const res = await runScheduleItemNow(item.id);
      setFeedback({ tone: 'ok', text: res.message });
      await loadSchedule(true);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Run failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (itemId: string) => {
    setBusyId(itemId);
    setFeedback(null);
    try {
      await deleteScheduleItem(itemId);
      setConfirmDeleteId(null);
      setFeedback({ tone: 'ok', text: `Deleted ${itemId}.` });
      await loadSchedule(true);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Delete failed.' });
    } finally {
      setBusyId(null);
    }
  };

  const renderItemCard = (item: ScheduleItem) => {
    const isBusy = busyId === item.id;
    const isSnoozing = snoozeTargetId === item.id;
    const isConfirmingDelete = confirmDeleteId === item.id;

    return (
      <article
        key={item.id}
        className="rounded-xl border p-3"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase"
                style={{
                  backgroundColor:
                    item.kind === 'reminder'
                      ? 'var(--accent-soft)'
                      : item.kind === 'briefing'
                        ? 'var(--ok-bg)'
                        : 'var(--bg-raised)',
                  color:
                    item.kind === 'reminder'
                      ? 'var(--accent-text)'
                      : item.kind === 'briefing'
                        ? 'var(--ok)'
                        : 'var(--text-secondary)',
                }}
              >
                {item.kind}
              </span>
              {item.paused && (
                <span
                  className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase"
                  style={{ backgroundColor: 'var(--warn-bg)', color: 'var(--warn)' }}
                >
                  paused
                </span>
              )}
              {item.running && (
                <span
                  className="font-mono-tabular rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase"
                  style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-text)' }}
                >
                  running
                </span>
              )}
              <span className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
                {item.id}
              </span>
            </div>

            <p className="mt-1.5 text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
              {item.goal}
            </p>

            <div className="font-mono-tabular mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px]" style={{ color: 'var(--text-secondary)' }}>
              <span className="inline-flex items-center gap-1">
                <Clock className="h-3 w-3" style={{ color: 'var(--text-muted)' }} />
                {item.run_at ? formatTimestamp(item.run_at) : item.schedule_expr || '—'}
              </span>
              {item.last_run && (
                <span style={{ color: 'var(--text-muted)' }}>
                  Last: {formatTimestamp(item.last_run)}
                </span>
              )}
            </div>
          </div>

          {/* Actions */}
          <div className="flex flex-wrap items-center gap-1.5">
            {item.one_shot && item.runnable && (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => setSnoozeTargetId(isSnoozing ? null : item.id)}
                className="flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border px-2.5 text-xs md:min-h-[36px]"
                style={{
                  backgroundColor: isSnoozing ? 'var(--bg-hover)' : 'var(--bg-raised)',
                  borderColor: 'var(--border)',
                  color: 'var(--text-secondary)',
                }}
              >
                <Clock className="h-3.5 w-3.5" />
                <span>Snooze</span>
              </button>
            )}

            <button
              type="button"
              disabled={isBusy}
              onClick={() => void handlePauseResume(item)}
              className="flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border px-2.5 text-xs md:min-h-[36px]"
              style={{
                backgroundColor: 'var(--bg-raised)',
                borderColor: 'var(--border)',
                color: 'var(--text-secondary)',
              }}
              aria-label={item.paused ? 'Resume' : 'Pause'}
            >
              {item.paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
              <span>{item.paused ? 'Resume' : 'Pause'}</span>
            </button>

            <button
              type="button"
              disabled={isBusy || !item.runnable}
              onClick={() => void handleRunNow(item)}
              className="flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border px-2.5 text-xs md:min-h-[36px]"
              style={{
                backgroundColor: 'var(--bg-raised)',
                borderColor: 'var(--border-strong)',
                color: 'var(--text-primary)',
                opacity: item.runnable ? 1 : 0.45,
              }}
            >
              {isBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
              <span>Run</span>
            </button>

            {isConfirmingDelete ? (
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => void handleDelete(item.id)}
                  className="min-h-[44px] cursor-pointer rounded-lg border px-2.5 text-xs font-medium md:min-h-[36px]"
                  style={{
                    backgroundColor: 'var(--err-bg)',
                    borderColor: 'rgba(248, 113, 113, 0.4)',
                    color: 'var(--err)',
                  }}
                >
                  Confirm
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmDeleteId(null)}
                  className="min-h-[44px] cursor-pointer rounded-lg border px-2 text-xs md:min-h-[36px]"
                  style={{ borderColor: 'var(--border)', color: 'var(--text-muted)' }}
                >
                  No
                </button>
              </div>
            ) : (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => setConfirmDeleteId(item.id)}
                className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border md:min-h-[36px] md:min-w-[36px]"
                style={{
                  backgroundColor: 'var(--bg-raised)',
                  borderColor: 'var(--border)',
                  color: 'var(--err)',
                }}
                aria-label={`Delete ${item.id}`}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Snooze quick options */}
        {isSnoozing && (
          <div
            className="mt-2.5 flex flex-wrap items-center gap-1.5 border-t pt-2.5"
            style={{ borderColor: 'var(--border)' }}
          >
            <span className="mr-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>Snooze for:</span>
            <button
              type="button"
              onClick={() => void handleSnooze(item.id, { minutes: 15, label: '15m' })}
              className="font-mono-tabular min-h-[38px] cursor-pointer rounded-md border px-2.5 text-xs"
              style={{ backgroundColor: 'var(--bg-raised)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            >
              15m
            </button>
            <button
              type="button"
              onClick={() => void handleSnooze(item.id, { minutes: 60, label: '1h' })}
              className="font-mono-tabular min-h-[38px] cursor-pointer rounded-md border px-2.5 text-xs"
              style={{ backgroundColor: 'var(--bg-raised)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            >
              1h
            </button>
            <button
              type="button"
              onClick={() => void handleSnooze(item.id, { until: 'tomorrow 9am', label: 'tomorrow 9am' })}
              className="font-mono-tabular min-h-[38px] cursor-pointer rounded-md border px-2.5 text-xs"
              style={{ backgroundColor: 'var(--bg-raised)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            >
              tomorrow 9am
            </button>
          </div>
        )}
      </article>
    );
  };

  const cfg = data?.briefings.config;

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden" style={{ backgroundColor: 'var(--bg-canvas)' }}>
      {/* Header strip */}
      <div
        className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2 md:px-4"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--text-secondary)' }}>
          <CalendarClock className="h-4 w-4" style={{ color: 'var(--text-muted)' }} />
          <span className="font-mono-tabular whitespace-nowrap">
            {data
              ? `${data.reminders.length} ${data.reminders.length === 1 ? 'reminder' : 'reminders'} · ${data.jobs.length} ${data.jobs.length === 1 ? 'job' : 'jobs'}`
              : 'Scheduler'}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => void loadSchedule(true)}
            disabled={refreshing}
            className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border md:min-h-[36px] md:min-w-[36px]"
            style={{
              backgroundColor: 'var(--bg-raised)',
              borderColor: 'var(--border)',
              color: 'var(--text-secondary)',
            }}
            aria-label="Refresh schedule"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
          </button>
          <button
            type="button"
            onClick={() => setCreateOpen(true)}
            className="flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-lg border px-3 text-xs font-medium md:min-h-[36px]"
            style={{
              backgroundColor: 'var(--accent-soft)',
              borderColor: 'rgba(99, 102, 241, 0.35)',
              color: 'var(--accent-text)',
            }}
          >
            <Plus className="h-3.5 w-3.5 shrink-0" />
            <span className="whitespace-nowrap">
              New<span className="hidden sm:inline"> Reminder / Job</span>
            </span>
          </button>
        </div>
      </div>

      {feedback && (
        <div
          className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2 text-xs md:px-4"
          style={{
            backgroundColor: feedback.tone === 'ok' ? 'var(--ok-bg)' : 'var(--err-bg)',
            borderColor: 'var(--border)',
            color: feedback.tone === 'ok' ? 'var(--ok)' : 'var(--err)',
          }}
        >
          <span>{feedback.text}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="flex h-7 w-7 cursor-pointer items-center justify-center rounded"
            aria-label="Dismiss"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Body */}
      <div className="aja-scroll min-h-0 flex-1 overflow-y-auto px-3 py-3 md:px-4">
        <div className="mx-auto w-full max-w-[960px] space-y-5 pb-6">
          {error && (
            <div
              className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2.5 text-xs"
              style={{ backgroundColor: 'var(--err-bg)', borderColor: 'rgba(248, 113, 113, 0.35)', color: 'var(--err)' }}
            >
              <span>{error}</span>
              <button
                type="button"
                onClick={() => void loadSchedule()}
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
              Loading schedule...
            </div>
          ) : data ? (
            <>
              {/* Reminders */}
              <section className="space-y-2">
                <h2 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                  <Bell className="h-3.5 w-3.5" />
                  Reminders ({data.reminders.length})
                </h2>
                {data.reminders.length === 0 ? (
                  <div
                    className="rounded-xl border px-4 py-6 text-center text-xs"
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}
                  >
                    No active reminders. Tap “New Reminder / Job” to create one with natural language time.
                  </div>
                ) : (
                  <div className="space-y-2">{data.reminders.map(renderItemCard)}</div>
                )}
              </section>

              {/* Recurring Cron / Interval / Workflow Jobs */}
              <section className="space-y-2">
                <h2 className="text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                  Scheduled Jobs ({data.jobs.length})
                </h2>
                {data.jobs.length === 0 ? (
                  <div
                    className="rounded-xl border px-4 py-6 text-center text-xs"
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}
                  >
                    No recurring cron or interval jobs registered.
                  </div>
                ) : (
                  <div className="space-y-2">{data.jobs.map(renderItemCard)}</div>
                )}
              </section>

              {/* Briefings */}
              <section className="space-y-2">
                <h2 className="text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                  Executive Briefings
                </h2>
                <div
                  className="grid grid-cols-1 gap-2 rounded-xl border p-3 sm:grid-cols-3"
                  style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
                >
                  <div>
                    <p className="text-[10.5px] uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>Morning</p>
                    <p className="font-mono-tabular mt-0.5 text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                      {formatClock(cfg?.morning_hour, cfg?.morning_minute)}
                    </p>
                  </div>
                  <div>
                    <p className="text-[10.5px] uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>Night</p>
                    <p className="font-mono-tabular mt-0.5 text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                      {formatClock(cfg?.night_hour, cfg?.night_minute)}
                    </p>
                  </div>
                  <div>
                    <p className="text-[10.5px] uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>Weekly</p>
                    <p className="font-mono-tabular mt-0.5 text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                      {WEEKDAYS[cfg?.weekly_day ?? 6]} {formatClock(cfg?.weekly_hour, cfg?.weekly_minute)}
                    </p>
                  </div>
                  <div className="font-mono-tabular flex flex-wrap items-center gap-2 border-t pt-2 text-[11px] sm:col-span-3" style={{ borderColor: 'var(--border)', color: 'var(--text-secondary)' }}>
                    <span>TZ: {cfg?.timezone || 'UTC'}</span>
                    <span>· {cfg?.enabled === false ? 'disabled' : 'enabled'}</span>
                    {data.briefings.due_kinds.length > 0 && (
                      <span style={{ color: 'var(--warn)' }}>
                        · Due: {data.briefings.due_kinds.join(', ')}
                      </span>
                    )}
                  </div>
                </div>
                {data.briefings.jobs.length > 0 && (
                  <div className="space-y-2">{data.briefings.jobs.map(renderItemCard)}</div>
                )}
              </section>

              {/* Snoozed Tasks */}
              {data.snoozed_tasks.length > 0 && (
                <section className="space-y-2">
                  <h2 className="text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                    Snoozed Tasks ({data.snoozed_tasks.length})
                  </h2>
                  <div
                    className="divide-y rounded-xl border"
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
                  >
                    {data.snoozed_tasks.map((task) => (
                      <div key={task.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs">
                        <div className="min-w-0 flex-1">
                          <span className="font-mono-tabular mr-2 text-[10.5px]" style={{ color: 'var(--text-muted)' }}>
                            {task.id}
                          </span>
                          <span className="font-medium" style={{ color: 'var(--text-primary)' }}>
                            {task.title}
                          </span>
                        </div>
                        <span className="font-mono-tabular text-[11px]" style={{ color: 'var(--warn)' }}>
                          Until {formatTimestamp(task.due_date)}
                        </span>
                      </div>
                    ))}
                  </div>
                </section>
              )}

              {/* Delivery Log */}
              <section className="space-y-2">
                <h2 className="text-[11px] font-semibold uppercase tracking-wider" style={{ color: 'var(--text-muted)' }}>
                  Recent Delivery Log ({data.delivery_events.length})
                </h2>
                <div
                  className="divide-y rounded-xl border"
                  style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
                >
                  {data.delivery_events.length === 0 ? (
                    <p className="px-3 py-5 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                      No recent scheduler delivery events.
                    </p>
                  ) : (
                    data.delivery_events.map((ev, i) => (
                      <div key={`${ev.event_id}-${i}`} className="flex flex-col gap-0.5 px-3 py-2.5 text-xs">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-mono-tabular text-[11px] font-medium" style={{ color: 'var(--text-primary)' }}>
                            {ev.kind || 'SCHEDULER_EVENT'}
                          </span>
                          <span className="font-mono-tabular text-[10.5px]" style={{ color: 'var(--text-muted)' }}>
                            {formatTimestamp(ev.timestamp)}
                          </span>
                        </div>
                        <p className="font-mono-tabular break-words text-[11px]" style={{ color: 'var(--text-secondary)' }}>
                          {ev.message}
                        </p>
                      </div>
                    ))
                  )}
                </div>
              </section>
            </>
          ) : null}
        </div>
      </div>

      {/* Create Reminder / Job modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center md:items-center md:p-6"
          role="dialog"
          aria-modal="true"
          aria-label="Create reminder or scheduled job"
        >
          <button
            type="button"
            className="fixed inset-0 cursor-default bg-black/65"
            onClick={() => setCreateOpen(false)}
            aria-label="Close modal"
          />
          <form
            onSubmit={(e) => void handleCreate(e)}
            className="safe-bottom relative z-10 flex w-full max-w-[480px] flex-col gap-3 rounded-t-2xl border p-4 md:rounded-xl"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-strong)' }}
          >
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                New Schedule Item
              </h2>
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="flex h-10 w-10 cursor-pointer items-center justify-center rounded-lg"
                style={{ color: 'var(--text-secondary)' }}
                aria-label="Close"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-3 gap-1.5 rounded-lg border p-1" style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)' }}>
              {(['reminder', 'interval', 'cron'] as const).map((k) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => {
                    setKind(k);
                    if (k === 'interval' && !expr.startsWith('every ')) setExpr('every 2h');
                    if (k === 'cron' && expr.startsWith('every ')) setExpr('0 9 * * *');
                  }}
                  className="min-h-[38px] cursor-pointer rounded-md text-xs font-medium capitalize transition-colors"
                  style={{
                    backgroundColor: kind === k ? 'var(--bg-raised)' : 'transparent',
                    color: kind === k ? 'var(--text-primary)' : 'var(--text-muted)',
                  }}
                >
                  {k}
                </button>
              ))}
            </div>

            <div>
              <label className="mb-1 block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                {kind === 'reminder' ? 'Reminder text' : 'Job goal'}
              </label>
              <input
                type="text"
                required
                autoFocus
                value={goal}
                onChange={(e) => setGoal(e.target.value)}
                placeholder={kind === 'reminder' ? 'Check deployment logs' : 'Summarize overnight alerts'}
                className="min-h-[44px] w-full rounded-lg border px-3 text-sm outline-none"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
              />
            </div>

            {kind === 'reminder' ? (
              <div className="space-y-2">
                <label className="block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                  When (natural language or ISO datetime)
                </label>
                <input
                  type="text"
                  required
                  value={when}
                  onChange={(e) => setWhen(e.target.value)}
                  placeholder="in 30m, tomorrow 9am, 2026-12-30T09:00:00"
                  className="font-mono-tabular min-h-[44px] w-full rounded-lg border px-3 text-xs outline-none"
                  style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
                />
                <div className="flex flex-wrap gap-1.5">
                  {QUICK_REMINDER_TIMES.map((q) => (
                    <button
                      key={q.value}
                      type="button"
                      onClick={() => setWhen(q.value)}
                      className="font-mono-tabular min-h-[34px] cursor-pointer rounded-md border px-2.5 text-[11px]"
                      style={{
                        backgroundColor: when === q.value ? 'var(--bg-raised)' : 'transparent',
                        borderColor: when === q.value ? 'var(--border-strong)' : 'var(--border)',
                        color: when === q.value ? 'var(--text-primary)' : 'var(--text-muted)',
                      }}
                    >
                      {q.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <div className="space-y-2">
                <label className="block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                  {kind === 'interval' ? "Interval (e.g. 'every 30m', 'every 2h')" : "5-field cron (e.g. '0 9 * * *')"}
                </label>
                <input
                  type="text"
                  required
                  value={expr}
                  onChange={(e) => setExpr(e.target.value)}
                  placeholder={kind === 'interval' ? 'every 2h' : '0 9 * * *'}
                  className="font-mono-tabular min-h-[44px] w-full rounded-lg border px-3 text-xs outline-none"
                  style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
                />
                <label className="flex min-h-[40px] cursor-pointer items-center gap-2 text-xs" style={{ color: 'var(--text-secondary)' }}>
                  <input
                    type="checkbox"
                    checked={research}
                    onChange={(e) => setResearch(e.target.checked)}
                    className="h-4 w-4 accent-indigo-500"
                  />
                  <span>Run as structured research mission</span>
                </label>
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="min-h-[44px] cursor-pointer rounded-lg border px-4 text-xs"
                style={{ backgroundColor: 'var(--bg-raised)', borderColor: 'var(--border)', color: 'var(--text-secondary)' }}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={creating || !goal.trim()}
                className="flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-lg border px-4 text-xs font-medium"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  borderColor: 'rgba(99, 102, 241, 0.4)',
                  color: 'var(--accent-text)',
                  opacity: creating || !goal.trim() ? 0.5 : 1,
                }}
              >
                {creating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                <span>Create</span>
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
