import { useCallback, useEffect, useMemo, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertTriangle,
  ArrowLeft,
  ChevronDown,
  ChevronRight,
  Edit3,
  FileText,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Search,
  Tag,
  Trash2,
  X,
} from 'lucide-react';
import {
  ApiError,
  AuthRequiredError,
  createVaultNote,
  deleteVaultNote,
  fetchVaultHealth,
  fetchVaultNote,
  fetchVaultNotes,
  searchVaultNotes,
  updateVaultNote,
} from '../api';
import type { VaultHealth, VaultNoteDetail, VaultNoteSummary } from '../types';

interface VaultViewProps {
  openCreateSignal?: number;
}

const DEFAULT_CATEGORIES = ['facts', 'episodes', 'skills', 'missions', 'reflections'];

function formatDate(ts: string): string {
  if (!ts) return '—';
  const parsed = Date.parse(ts);
  if (Number.isNaN(parsed)) return ts.slice(0, 10);
  return new Date(parsed).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' });
}

export function VaultView({ openCreateSignal = 0 }: VaultViewProps) {
  const [notes, setNotes] = useState<VaultNoteSummary[]>([]);
  const [categories, setCategories] = useState<Record<string, number>>({});
  const [activeCategory, setActiveCategory] = useState<string>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [searchMode, setSearchMode] = useState<'lexical' | 'hybrid' | null>(null);
  const [health, setHealth] = useState<VaultHealth | null>(null);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [activeNote, setActiveNote] = useState<VaultNoteDetail | null>(null);
  const [noteLoading, setNoteLoading] = useState(false);

  const [editing, setEditing] = useState(false);
  const [draftTitle, setDraftTitle] = useState('');
  const [draftTags, setDraftTags] = useState('');
  const [draftContent, setDraftContent] = useState('');
  const [saving, setSaving] = useState(false);
  const [conflictError, setConflictError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [showFrontmatter, setShowFrontmatter] = useState(false);

  const [createOpen, setCreateOpen] = useState(false);
  const [newTitle, setNewTitle] = useState('');
  const [newCategory, setNewCategory] = useState('facts');
  const [newTags, setNewTags] = useState('');
  const [newContent, setNewContent] = useState('');
  const [creating, setCreating] = useState(false);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null);

  useEffect(() => {
    if (openCreateSignal > 0) {
      setCreateOpen(true);
    }
  }, [openCreateSignal]);

  const loadList = useCallback(async (category: string, query: string) => {
    setLoading(true);
    setError(null);
    try {
      const trimmed = query.trim();
      if (trimmed) {
        const res = await searchVaultNotes({
          q: trimmed,
          category: category === 'all' ? undefined : category,
          limit: 100,
        });
        setNotes(res.results);
        setSearchMode(res.mode);
      } else {
        const res = await fetchVaultNotes({
          category: category === 'all' ? undefined : category,
          limit: 150,
        });
        setNotes(res.notes);
        setCategories(res.categories);
        setSearchMode(null);
      }
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setError(err instanceof Error ? err.message : 'Failed to load vault notes.');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadHealth = useCallback(async () => {
    try {
      const h = await fetchVaultHealth();
      setHealth(h);
    } catch {
      // health strip is secondary
    }
  }, []);

  useEffect(() => {
    void loadHealth();
  }, [loadHealth]);

  // Debounced search & category fetch
  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadList(activeCategory, searchQuery);
    }, searchQuery.trim() ? 220 : 0);
    return () => window.clearTimeout(timer);
  }, [activeCategory, loadList, searchQuery]);

  const openNote = useCallback(async (noteId: string) => {
    setSelectedId(noteId);
    setEditing(false);
    setConfirmDelete(false);
    setConflictError(null);
    setNoteLoading(true);
    setError(null);
    try {
      const detail = await fetchVaultNote(noteId);
      setActiveNote(detail);
      setDraftTitle(detail.title);
      setDraftTags(detail.tags.join(', '));
      setDraftContent(detail.content);
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setError(err instanceof Error ? err.message : 'Failed to read note.');
      setActiveNote(null);
    } finally {
      setNoteLoading(false);
    }
  }, []);

  const categoryChips = useMemo(() => {
    const keys = new Set<string>([...DEFAULT_CATEGORIES, ...Object.keys(categories)]);
    return ['all', ...Array.from(keys).sort()];
  }, [categories]);

  const handleSave = async () => {
    if (!activeNote) return;
    setSaving(true);
    setConflictError(null);
    setFeedback(null);
    const parsedTags = draftTags
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean);
    const titleChanged = draftTitle.trim() !== activeNote.title.trim();
    const tagsChanged =
      parsedTags.length !== activeNote.tags.length ||
      parsedTags.some((t, i) => t !== activeNote.tags[i]);
    const patch: {
      title?: string;
      tags?: string[];
      content: string;
      expected_etag: string;
    } = {
      content: draftContent,
      expected_etag: activeNote.etag,
    };
    if (activeNote.has_frontmatter || titleChanged) patch.title = draftTitle.trim();
    if (activeNote.has_frontmatter || tagsChanged) patch.tags = parsedTags;
    try {
      const updated = await updateVaultNote(activeNote.id, patch);
      setActiveNote(updated);
      setDraftTitle(updated.title);
      setDraftTags(updated.tags.join(', '));
      setDraftContent(updated.content);
      setEditing(false);
      setFeedback({ tone: 'ok', text: `Saved ${updated.id}` });
      void loadList(activeCategory, searchQuery);
      void loadHealth();
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      if (err instanceof ApiError && err.status === 409) {
        setConflictError(err.message);
      } else {
        setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Failed to save note.' });
      }
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!activeNote) return;
    setSaving(true);
    setFeedback(null);
    try {
      await deleteVaultNote(activeNote.id);
      const removedId = activeNote.id;
      setActiveNote(null);
      setSelectedId(null);
      setEditing(false);
      setConfirmDelete(false);
      setFeedback({ tone: 'ok', text: `Deleted ${removedId}` });
      void loadList(activeCategory, searchQuery);
      void loadHealth();
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Failed to delete note.' });
    } finally {
      setSaving(false);
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newContent.trim()) return;
    setCreating(true);
    setFeedback(null);
    const parsedTags = newTags
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean);
    try {
      const created = await createVaultNote({
        title: newTitle.trim() || undefined,
        category: newCategory,
        tags: parsedTags,
        content: newContent,
      });
      setCreateOpen(false);
      setNewTitle('');
      setNewTags('');
      setNewContent('');
      setSelectedId(created.id);
      setActiveNote(created);
      setDraftTitle(created.title);
      setDraftTags(created.tags.join(', '));
      setDraftContent(created.content);
      setEditing(false);
      setFeedback({ tone: 'ok', text: `Created ${created.id}` });
      void loadList(activeCategory, searchQuery);
      void loadHealth();
    } catch (err) {
      if (err instanceof AuthRequiredError) return;
      setFeedback({ tone: 'err', text: err instanceof Error ? err.message : 'Failed to create note.' });
    } finally {
      setCreating(false);
    }
  };

  const healthColor =
    health?.status === 'healthy'
      ? 'var(--ok)'
      : health?.status === 'degraded'
        ? 'var(--warn)'
        : 'var(--err)';

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden" style={{ backgroundColor: 'var(--bg-canvas)' }}>
      {/* Top toolbar */}
      <div
        className={`shrink-0 flex-wrap items-center gap-2 border-b px-3 py-2 md:px-4 ${
          selectedId ? 'hidden md:flex' : 'flex'
        }`}
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
      >
        <div
          className="flex min-h-[44px] min-w-0 flex-1 items-center gap-2 rounded-lg border px-2.5 md:min-h-[36px]"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)' }}
        >
          <Search className="h-4 w-4 shrink-0" style={{ color: 'var(--text-muted)' }} />
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search vault notes..."
            className="w-full min-w-0 bg-transparent text-xs outline-none"
            style={{ color: 'var(--text-primary)' }}
          />
          {searchMode && (
            <span
              className="font-mono-tabular hidden shrink-0 rounded px-1.5 py-0.5 text-[10px] sm:inline"
              style={{ backgroundColor: 'var(--bg-raised)', color: 'var(--text-muted)' }}
            >
              {searchMode}
            </span>
          )}
          {searchQuery && (
            <button
              type="button"
              onClick={() => setSearchQuery('')}
              className="flex h-7 w-7 cursor-pointer items-center justify-center rounded"
              style={{ color: 'var(--text-muted)' }}
              aria-label="Clear search"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        <button
          type="button"
          onClick={() => {
            void loadList(activeCategory, searchQuery);
            void loadHealth();
          }}
          className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border md:min-h-[36px] md:min-w-[36px]"
          style={{
            backgroundColor: 'var(--bg-raised)',
            borderColor: 'var(--border)',
            color: 'var(--text-secondary)',
          }}
          aria-label="Refresh vault"
        >
          <RefreshCw className="h-3.5 w-3.5" />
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
          <Plus className="h-3.5 w-3.5" />
          <span>New Note</span>
        </button>
      </div>

      {/* Category chips + subtle health strip */}
      <div
        className={`shrink-0 items-center justify-between gap-2 border-b px-3 py-1.5 md:px-4 ${
          selectedId ? 'hidden md:flex' : 'flex'
        }`}
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
      >
        <div className="aja-scroll flex min-w-0 items-center gap-1.5 overflow-x-auto">
          {categoryChips.map((cat) => {
            const active = activeCategory === cat;
            const count = cat === 'all' ? Object.values(categories).reduce((a, b) => a + b, 0) : categories[cat] ?? 0;
            return (
              <button
                key={cat}
                type="button"
                onClick={() => setActiveCategory(cat)}
                className="font-mono-tabular flex min-h-[34px] shrink-0 cursor-pointer items-center gap-1 rounded-md border px-2.5 text-[11px] transition-colors"
                style={{
                  backgroundColor: active ? 'var(--bg-raised)' : 'transparent',
                  borderColor: active ? 'var(--border-strong)' : 'var(--border)',
                  color: active ? 'var(--text-primary)' : 'var(--text-muted)',
                }}
              >
                <span>{cat}</span>
                {count > 0 && <span className="opacity-70">{count}</span>}
              </button>
            );
          })}
        </div>

        {health && (
          <div
            className="font-mono-tabular hidden shrink-0 items-center gap-1.5 text-[10.5px] sm:flex"
            style={{ color: 'var(--text-muted)' }}
            title={health.issues.join('\n') || `Vault ${health.status}`}
          >
            <span className="h-1.5 w-1.5 rounded-full" style={{ backgroundColor: healthColor }} />
            <span>{health.valid_notes}/{health.total_notes} notes</span>
            {health.stale_lock_files > 0 && (
              <span style={{ color: 'var(--warn)' }}>· {health.stale_lock_files} locks</span>
            )}
          </div>
        )}
      </div>

      {/* Feedback strip */}
      {feedback && (
        <div
          className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-1.5 text-xs md:px-4"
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

      {/* Split pane on desktop, master-detail on mobile */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Note list */}
        <aside
          className={`aja-scroll min-h-0 w-full shrink-0 overflow-y-auto border-r md:block md:w-[320px] lg:w-[360px] ${
            selectedId ? 'hidden md:block' : 'block'
          }`}
          style={{ borderColor: 'var(--border)', backgroundColor: 'var(--bg-canvas)' }}
        >
          {error && (
            <div className="m-3 rounded-lg border px-3 py-2 text-xs" style={{ backgroundColor: 'var(--err-bg)', borderColor: 'rgba(248, 113, 113, 0.3)', color: 'var(--err)' }}>
              {error}
            </div>
          )}

          {loading ? (
            <div className="flex items-center justify-center py-12 text-xs" style={{ color: 'var(--text-muted)' }}>
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              Loading notes...
            </div>
          ) : notes.length === 0 ? (
            <div className="px-6 py-12 text-center">
              <FileText className="mx-auto mb-2.5 h-6 w-6" style={{ color: 'var(--text-muted)' }} strokeWidth={1.6} />
              <p className="text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                {searchQuery.trim() ? 'No matching notes' : 'No notes yet'}
              </p>
              <p className="mt-1 text-xs" style={{ color: 'var(--text-muted)' }}>
                {searchQuery.trim()
                  ? 'Try a shorter query or clear the category filter.'
                  : 'Create a quick note to save into your Obsidian vault.'}
              </p>
            </div>
          ) : (
            <div className="divide-y" style={{ borderColor: 'var(--border)' }}>
              {notes.map((n) => {
                const selected = selectedId === n.id;
                return (
                  <button
                    key={`${n.relative_path}-${n.id}`}
                    type="button"
                    onClick={() => void openNote(n.id)}
                    className="flex min-h-[44px] w-full cursor-pointer flex-col gap-1 px-3 py-3 text-left transition-colors"
                    style={{
                      backgroundColor: selected ? 'var(--bg-surface)' : 'transparent',
                      borderLeft: selected ? '2px solid var(--accent)' : '2px solid transparent',
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium" style={{ color: 'var(--text-primary)' }}>
                        {n.title}
                      </span>
                      <span className="font-mono-tabular shrink-0 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {formatDate(n.updated_at)}
                      </span>
                    </div>
                    <p className="line-clamp-2 text-xs leading-snug" style={{ color: 'var(--text-secondary)' }}>
                      {n.preview || '(empty note)'}
                    </p>
                    <div className="mt-0.5 flex flex-wrap items-center gap-1">
                      <span
                        className="font-mono-tabular rounded px-1.5 py-0.5 text-[9.5px]"
                        style={{ backgroundColor: 'var(--bg-raised)', color: 'var(--text-muted)' }}
                      >
                        {n.category}
                      </span>
                      {n.tags.slice(0, 3).map((tag) => (
                        <span
                          key={tag}
                          className="font-mono-tabular rounded px-1.5 py-0.5 text-[9.5px]"
                          style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-text)' }}
                        >
                          #{tag}
                        </span>
                      ))}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </aside>

        {/* Reader / Editor pane */}
        <section
          className={`flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden ${
            selectedId ? 'flex' : 'hidden md:flex'
          }`}
          style={{ backgroundColor: 'var(--bg-canvas)' }}
        >
          {noteLoading ? (
            <div className="flex flex-1 items-center justify-center text-xs" style={{ color: 'var(--text-muted)' }}>
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              Loading note...
            </div>
          ) : !activeNote ? (
            <div className="flex flex-1 flex-col items-center justify-center px-6 text-center">
              <FileText className="mb-3 h-7 w-7" style={{ color: 'var(--text-muted)' }} strokeWidth={1.5} />
              <p className="text-sm font-medium" style={{ color: 'var(--text-secondary)' }}>
                Select a note to read or edit
              </p>
              <p className="mt-1 text-xs" style={{ color: 'var(--text-muted)' }}>
                Dot-directories (.obsidian, .trash, .git) are excluded automatically.
              </p>
            </div>
          ) : (
            <>
              {/* Note header */}
              <div
                className="flex shrink-0 items-center justify-between gap-2 border-b px-2.5 py-2 md:px-5"
                style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}
              >
                <div className="flex min-w-0 items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedId(null);
                      setEditing(false);
                    }}
                    className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg md:hidden"
                    style={{ color: 'var(--text-secondary)' }}
                    aria-label="Back to notes list"
                  >
                    <ArrowLeft className="h-4 w-4" />
                  </button>
                  <div className="min-w-0">
                    <h2 className="truncate text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                      {activeNote.title}
                    </h2>
                    <p className="font-mono-tabular truncate text-[10.5px]" style={{ color: 'var(--text-muted)' }}>
                      {activeNote.relative_path} · etag:{activeNote.etag.slice(0, 8)}
                    </p>
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-1.5">
                  {editing ? (
                    <>
                      <button
                        type="button"
                        disabled={saving}
                        onClick={() => void handleSave()}
                        className="flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-lg border px-3 text-xs font-medium md:min-h-[36px]"
                        style={{
                          backgroundColor: 'var(--ok-bg)',
                          borderColor: 'rgba(74, 222, 128, 0.35)',
                          color: 'var(--ok)',
                        }}
                      >
                        {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                        <span>Save</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setEditing(false);
                          setConflictError(null);
                          setDraftTitle(activeNote.title);
                          setDraftTags(activeNote.tags.join(', '));
                          setDraftContent(activeNote.content);
                        }}
                        className="min-h-[44px] cursor-pointer rounded-lg border px-3 text-xs md:min-h-[36px]"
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
                        onClick={() => setEditing(true)}
                        className="flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-lg border px-3 text-xs font-medium md:min-h-[36px]"
                        style={{
                          backgroundColor: 'var(--bg-raised)',
                          borderColor: 'var(--border-strong)',
                          color: 'var(--text-primary)',
                        }}
                      >
                        <Edit3 className="h-3.5 w-3.5" />
                        <span>Edit</span>
                      </button>
                      {confirmDelete ? (
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            disabled={saving}
                            onClick={() => void handleDelete()}
                            className="min-h-[44px] cursor-pointer rounded-lg border px-2.5 text-xs font-medium md:min-h-[36px]"
                            style={{
                              backgroundColor: 'var(--err-bg)',
                              borderColor: 'rgba(248, 113, 113, 0.4)',
                              color: 'var(--err)',
                            }}
                          >
                            Confirm Delete
                          </button>
                          <button
                            type="button"
                            onClick={() => setConfirmDelete(false)}
                            className="min-h-[44px] cursor-pointer rounded-lg border px-2 text-xs md:min-h-[36px]"
                            style={{ borderColor: 'var(--border)', color: 'var(--text-muted)' }}
                          >
                            Cancel
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          onClick={() => setConfirmDelete(true)}
                          className="flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center rounded-lg border md:min-h-[36px] md:min-w-[36px]"
                          style={{
                            backgroundColor: 'var(--bg-raised)',
                            borderColor: 'var(--border)',
                            color: 'var(--err)',
                          }}
                          aria-label="Delete note"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </>
                  )}
                </div>
              </div>

              {conflictError && (
                <div
                  className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b px-4 py-2 text-xs"
                  style={{
                    backgroundColor: 'var(--warn-bg)',
                    borderColor: 'rgba(251, 191, 36, 0.35)',
                    color: 'var(--warn)',
                  }}
                >
                  <span className="inline-flex items-center gap-1.5">
                    <AlertTriangle className="h-3.5 w-3.5" />
                    {conflictError}
                  </span>
                  <button
                    type="button"
                    onClick={() => void openNote(activeNote.id)}
                    className="min-h-[34px] cursor-pointer rounded border px-2.5 font-medium"
                    style={{ borderColor: 'rgba(251, 191, 36, 0.45)' }}
                  >
                    Reload latest
                  </button>
                </div>
              )}

              {/* Content pane */}
              <div className="aja-scroll min-h-0 flex-1 overflow-y-auto px-4 py-4 md:px-6">
                <div className="mx-auto max-w-[780px] space-y-4">
                  {/* Frontmatter inspector */}
                  <div className="rounded-lg border" style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border)' }}>
                    <button
                      type="button"
                      onClick={() => setShowFrontmatter((prev) => !prev)}
                      className="flex min-h-[40px] w-full cursor-pointer items-center justify-between px-3 text-[11px] font-medium"
                      style={{ color: 'var(--text-secondary)' }}
                    >
                      <span className="inline-flex items-center gap-1.5">
                        <Tag className="h-3 w-3" />
                        Frontmatter & Metadata ({activeNote.tags.length} tags)
                      </span>
                      {showFrontmatter ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                    </button>
                    {showFrontmatter && (
                      <div
                        className="font-mono-tabular space-y-1 border-t px-3 py-2.5 text-[11px]"
                        style={{ borderColor: 'var(--border)', color: 'var(--text-secondary)' }}
                      >
                        <div><span style={{ color: 'var(--text-muted)' }}>id:</span> {activeNote.id}</div>
                        <div><span style={{ color: 'var(--text-muted)' }}>category:</span> {activeNote.category}</div>
                        <div><span style={{ color: 'var(--text-muted)' }}>etag:</span> {activeNote.etag}</div>
                        <div><span style={{ color: 'var(--text-muted)' }}>updated:</span> {activeNote.updated_at}</div>
                        <div><span style={{ color: 'var(--text-muted)' }}>tags:</span> {activeNote.tags.join(', ') || '—'}</div>
                        {Object.entries(activeNote.metadata || {}).map(([k, v]) => (
                          <div key={k}>
                            <span style={{ color: 'var(--text-muted)' }}>{k}:</span> {typeof v === 'string' ? v : JSON.stringify(v)}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  {editing ? (
                    <div className="space-y-3">
                      <div>
                        <label className="mb-1 block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                          Title
                        </label>
                        <input
                          type="text"
                          value={draftTitle}
                          onChange={(e) => setDraftTitle(e.target.value)}
                          className="min-h-[44px] w-full rounded-lg border px-3 text-sm outline-none"
                          style={{
                            backgroundColor: 'var(--bg-surface)',
                            borderColor: 'var(--border)',
                            color: 'var(--text-primary)',
                          }}
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                          Tags (comma-separated)
                        </label>
                        <input
                          type="text"
                          value={draftTags}
                          onChange={(e) => setDraftTags(e.target.value)}
                          placeholder="architecture, ops, decision"
                          className="font-mono-tabular min-h-[44px] w-full rounded-lg border px-3 text-xs outline-none"
                          style={{
                            backgroundColor: 'var(--bg-surface)',
                            borderColor: 'var(--border)',
                            color: 'var(--text-primary)',
                          }}
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                          Markdown
                        </label>
                        <textarea
                          value={draftContent}
                          onChange={(e) => setDraftContent(e.target.value)}
                          rows={16}
                          className="font-mono-tabular w-full resize-y rounded-lg border p-3 text-xs leading-relaxed outline-none"
                          style={{
                            backgroundColor: 'var(--code-bg)',
                            borderColor: 'var(--border)',
                            color: 'var(--text-primary)',
                          }}
                        />
                      </div>
                    </div>
                  ) : (
                    <div className="aja-prose pb-6">
                      <ReactMarkdown remarkPlugins={[remarkGfm]}>
                        {activeNote.content || '*Empty note*'}
                      </ReactMarkdown>
                    </div>
                  )}
                </div>
              </div>
            </>
          )}
        </section>
      </div>

      {/* Quick-capture New Note modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center md:items-center md:p-6"
          role="dialog"
          aria-modal="true"
          aria-label="New vault note"
        >
          <button
            type="button"
            className="fixed inset-0 cursor-default bg-black/65"
            onClick={() => setCreateOpen(false)}
            aria-label="Close new note modal"
          />
          <form
            onSubmit={(e) => void handleCreate(e)}
            className="safe-bottom relative z-10 flex w-full max-w-[560px] flex-col gap-3 rounded-t-2xl border p-4 md:rounded-xl"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-strong)' }}
          >
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                Quick Capture Note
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

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <input
                type="text"
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                placeholder="Note title (optional)"
                className="min-h-[44px] rounded-lg border px-3 text-xs outline-none"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
              />
              <select
                value={newCategory}
                onChange={(e) => setNewCategory(e.target.value)}
                className="font-mono-tabular min-h-[44px] rounded-lg border px-3 text-xs outline-none"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
              >
                {DEFAULT_CATEGORIES.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
                <option value="Inbox/pwa">Inbox/pwa</option>
              </select>
            </div>

            <input
              type="text"
              value={newTags}
              onChange={(e) => setNewTags(e.target.value)}
              placeholder="Tags (comma-separated, e.g. ops, idea)"
              className="font-mono-tabular min-h-[44px] rounded-lg border px-3 text-xs outline-none"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            />

            <textarea
              required
              autoFocus
              rows={7}
              value={newContent}
              onChange={(e) => setNewContent(e.target.value)}
              placeholder="Write markdown... (secrets are automatically redacted)"
              className="font-mono-tabular w-full rounded-lg border p-3 text-xs leading-relaxed outline-none"
              style={{ backgroundColor: 'var(--code-bg)', borderColor: 'var(--border)', color: 'var(--text-primary)' }}
            />

            <div className="flex items-center justify-end gap-2">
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
                disabled={creating || !newContent.trim()}
                className="flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-lg border px-4 text-xs font-medium"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  borderColor: 'rgba(99, 102, 241, 0.4)',
                  color: 'var(--accent-text)',
                  opacity: creating || !newContent.trim() ? 0.5 : 1,
                }}
              >
                {creating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                <span>Save Note</span>
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
