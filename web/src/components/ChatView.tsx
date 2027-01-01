import { useEffect, useRef, useState, type ChangeEvent, type KeyboardEvent } from 'react';
import {
  ArrowDown,
  ArrowUp,
  FileText,
  Image as ImageIcon,
  Loader2,
  Mic,
  MicOff,
  Paperclip,
  SlidersHorizontal,
  Square,
  X,
} from 'lucide-react';
import { uploadAttachment } from '../api';
import { useVoiceRecorder } from '../hooks/useVoiceRecorder';
import type {
  AgentMode,
  ChatMessage,
  MetaPayload,
  UploadedAttachment,
} from '../types';
import { MessageItem } from './MessageItem';

interface ChatViewProps {
  messages: ChatMessage[];
  isStreaming: boolean;
  meta: MetaPayload | null;
  onSend: (text: string, attachments: UploadedAttachment[]) => boolean;
  onCancel: () => void;
  onOpenContext: () => void;
  onOpenApprovals: () => void;
}

function shortModelName(model: string): string {
  if (!model) return 'model';
  const parts = model.split(':');
  return parts.length > 1 ? parts.slice(1).join(':') : model;
}

function shortWorkspace(ws: string): string {
  if (!ws) return '';
  const segs = ws.replace(/\\/g, '/').split('/').filter(Boolean);
  return segs[segs.length - 1] || ws;
}

export function ChatView({
  messages,
  isStreaming,
  meta,
  onSend,
  onCancel,
  onOpenContext,
  onOpenApprovals,
}: ChatViewProps) {
  const [input, setInput] = useState('');
  const [attachments, setAttachments] = useState<UploadedAttachment[]>([]);
  const [uploading, setUploading] = useState(false);
  const [composerError, setComposerError] = useState<string | null>(null);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const stickToBottomRef = useRef(true);

  const voice = useVoiceRecorder((transcript) => {
    setInput((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
    window.requestAnimationFrame(() => textareaRef.current?.focus());
  });

  // Auto-grow composer textarea.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 168)}px`;
  }, [input]);

  // Keep view pinned to bottom when user hasn't scrolled up.
  useEffect(() => {
    if (stickToBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: isStreaming ? 'auto' : 'smooth' });
    }
  }, [messages, isStreaming]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    const pinned = distance < 96;
    stickToBottomRef.current = pinned;
    setShowScrollBottom(distance > 160);
  };

  const scrollToBottom = () => {
    stickToBottomRef.current = true;
    setShowScrollBottom(false);
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  };

  const handleSubmit = () => {
    const trimmed = input.trim();
    if ((!trimmed && attachments.length === 0) || isStreaming) return;
    setComposerError(null);
    const ok = onSend(trimmed, attachments);
    if (!ok) {
      setComposerError('Disconnected. Waiting for socket reconnect...');
      return;
    }
    setInput('');
    setAttachments([]);
    stickToBottomRef.current = true;
    setShowScrollBottom(false);
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSubmit();
    }
  };

  const handleFileChange = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setComposerError(null);
    setUploading(true);
    try {
      const uploaded = await uploadAttachment(file);
      setAttachments((prev) => [...prev, uploaded]);
      if (uploaded.kind === 'image' && !uploaded.supported_by_chat) {
        setComposerError(
          uploaded.note || 'Image uploaded, but vision routing is unavailable for the active model.',
        );
      }
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : 'Upload failed.');
    } finally {
      setUploading(false);
    }
  };

  const mode: AgentMode = meta?.active_mode ?? 'BUILD';
  const modelLabel = shortModelName(meta?.active_model ?? '');
  const wsLabel = shortWorkspace(meta?.active_workspace ?? '');
  const canSend = (Boolean(input.trim()) || attachments.length > 0) && !uploading;
  const activeError = composerError || voice.error;

  return (
    <div className="relative flex h-full min-h-0 flex-col">
      {/* Message stream */}
      <div className="relative min-h-0 flex-1">
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="aja-scroll h-full overflow-y-auto py-3"
        >
          {messages.length === 0 ? (
            <div className="flex h-full items-center justify-center px-6">
              <div className="max-w-[360px] text-center">
                <div
                  className="font-mono-tabular mb-1.5 text-xs uppercase tracking-wider"
                  style={{ color: 'var(--text-muted)' }}
                >
                  {mode} · {modelLabel}
                  {wsLabel ? ` · ${wsLabel}` : ''}
                </div>
                <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
                  Ready for command.
                </p>
              </div>
            </div>
          ) : (
            <div className="space-y-1">
              {messages.map((msg) => (
                <MessageItem
                  key={msg.id}
                  message={msg}
                  onOpenApprovals={onOpenApprovals}
                />
              ))}
            </div>
          )}
          <div ref={bottomRef} className="h-2" />
        </div>

        {showScrollBottom && (
          <div className="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center">
            <button
              type="button"
              onClick={scrollToBottom}
              className="aja-surface-btn pointer-events-auto inline-flex min-h-[44px] cursor-pointer items-center gap-1.5 rounded-full border px-3.5 text-xs font-medium md:min-h-[34px] md:px-3"
              style={{ boxShadow: '0 4px 12px rgba(0, 0, 0, 0.2)' }}
              aria-label="Scroll to bottom"
            >
              <ArrowDown className="h-3.5 w-3.5" />
              <span>{isStreaming ? 'Jump to latest' : 'Scroll to bottom'}</span>
            </button>
          </div>
        )}
      </div>

      {/* Bottom composer */}
      <div
        className="shrink-0 border-t px-3 pb-2.5 pt-2 md:px-4"
        style={{
          backgroundColor: 'var(--bg-canvas)',
          borderColor: 'var(--border)',
        }}
      >
        <div className="mx-auto w-full max-w-[760px]">
          {activeError && (
            <div
              className="mb-2 flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1 text-xs"
              style={{
                backgroundColor: 'var(--warn-bg)',
                borderColor: 'var(--warn-border)',
                color: 'var(--warn)',
              }}
            >
              <span className="min-w-0 truncate">{activeError}</span>
              <button
                type="button"
                onClick={() => {
                  setComposerError(null);
                  voice.clearError();
                }}
                className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-md md:h-7 md:w-7"
                aria-label="Dismiss notice"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          )}

          {attachments.length > 0 && (
            <div className="mb-2 flex flex-wrap gap-1.5">
              {attachments.map((att) => (
                <div
                  key={att.id}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-md border pl-2 pr-0.5 text-[11px]"
                  style={{
                    backgroundColor: 'var(--bg-surface)',
                    borderColor: att.supported_by_chat ? 'var(--border-strong)' : 'var(--warn-border)',
                    color: 'var(--text-secondary)',
                  }}
                >
                  {att.kind === 'image' ? (
                    <ImageIcon className="h-3 w-3 shrink-0" />
                  ) : (
                    <FileText className="h-3 w-3 shrink-0" />
                  )}
                  <span className="max-w-[160px] truncate">{att.name}</span>
                  {!att.supported_by_chat && (
                    <span className="font-mono-tabular text-[10px]" style={{ color: 'var(--warn)' }}>
                      no vision
                    </span>
                  )}
                  <button
                    type="button"
                    onClick={() =>
                      setAttachments((prev) => prev.filter((item) => item.id !== att.id))
                    }
                    className="aja-hover-btn flex h-11 w-11 cursor-pointer items-center justify-center rounded md:h-7 md:w-7"
                    aria-label={`Remove ${att.name}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          <div className="aja-card aja-focus-within rounded-xl border">
            <textarea
              ref={textareaRef}
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={mode === 'PLAN' ? 'Ask for a read-only plan...' : 'Message AJA...'}
              className="aja-raw-input aja-scroll block max-h-[168px] min-h-[44px] w-full resize-none bg-transparent px-3.5 pb-1.5 pt-2.5 text-base leading-snug sm:text-[15px]"
              style={{ color: 'var(--text-primary)' }}
            />

            <div className="flex items-center justify-between gap-1 px-1.5 pb-1.5">
              <div className="flex min-w-0 items-center gap-0.5">
                <input
                  ref={fileInputRef}
                  type="file"
                  className="hidden"
                  onChange={(e) => void handleFileChange(e)}
                />
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={uploading}
                  className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg disabled:opacity-50"
                  style={{ color: 'var(--text-secondary)' }}
                  aria-label="Attach file"
                  title="Attach file or image"
                >
                  {uploading ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <Paperclip className="h-4 w-4" />
                  )}
                </button>

                <button
                  type="button"
                  onClick={() => {
                    if (voice.recording) voice.stop();
                    else void voice.start();
                  }}
                  disabled={voice.transcribing}
                  className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg disabled:opacity-50"
                  style={{
                    color: voice.recording ? 'var(--err)' : 'var(--text-secondary)',
                    backgroundColor: voice.recording ? 'var(--err-bg)' : undefined,
                  }}
                  aria-label={voice.recording ? 'Stop recording' : 'Voice input'}
                  title={voice.recording ? 'Stop recording' : 'Record voice'}
                >
                  {voice.transcribing ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : voice.recording ? (
                    <MicOff className="h-4 w-4" />
                  ) : (
                    <Mic className="h-4 w-4" />
                  )}
                </button>

                <button
                  type="button"
                  onClick={onOpenContext}
                  className="aja-surface-btn font-mono-tabular flex min-h-[44px] min-w-0 cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 text-[11px]"
                  title="Switch mode, model, agent, or workspace"
                  aria-label={`Context settings: ${mode}, ${modelLabel}${wsLabel ? `, ${wsLabel}` : ''}`}
                >
                  <span
                    className="shrink-0 font-semibold"
                    style={{
                      color: mode === 'PLAN' ? 'var(--accent-text)' : 'var(--text-primary)',
                    }}
                  >
                    {mode}
                  </span>
                  <span className="opacity-40">·</span>
                  <span className="max-w-[140px] truncate">{modelLabel}</span>
                  {wsLabel && (
                    <span className="hidden truncate opacity-75 sm:inline">
                      · {wsLabel}
                    </span>
                  )}
                  <SlidersHorizontal className="h-3 w-3 shrink-0 opacity-70" />
                </button>
              </div>

              <div className="flex shrink-0 items-center gap-2">
                <span
                  className="font-mono-tabular hidden text-[10.5px] md:inline"
                  style={{ color: 'var(--text-muted)' }}
                >
                  Enter to send · Shift+Enter newline
                </span>

                {isStreaming ? (
                  <button
                    type="button"
                    onClick={onCancel}
                    className="aja-hover-btn flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg border"
                    style={{
                      backgroundColor: 'var(--err-bg)',
                      borderColor: 'var(--err-border)',
                      color: 'var(--err)',
                    }}
                    aria-label="Stop generation"
                    title="Stop"
                  >
                    <Square className="h-3.5 w-3.5 fill-current" />
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleSubmit}
                    disabled={!canSend}
                    className="aja-btn-primary flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg"
                    aria-label="Send message"
                    title="Send"
                  >
                    <ArrowUp className="h-4 w-4" strokeWidth={2.2} />
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
