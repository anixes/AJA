import { useEffect, useRef, useState, type ChangeEvent, type KeyboardEvent } from 'react';
import {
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
  SocketStatus,
  UploadedAttachment,
} from '../types';
import { MessageItem } from './MessageItem';

interface ChatViewProps {
  messages: ChatMessage[];
  isStreaming: boolean;
  socketStatus: SocketStatus;
  meta: MetaPayload | null;
  onSend: (text: string, attachments: UploadedAttachment[]) => boolean;
  onCancel: () => void;
  onOpenContext: () => void;
  onOpenApprovals: () => void;
  onReconnect: () => void;
}

function shortModelName(model: string): string {
  if (!model) return 'model';
  const parts = model.split(':');
  return parts.length > 1 ? parts[1] : model;
}

function shortWorkspace(ws: string): string {
  if (!ws) return '';
  const segs = ws.replace(/\\/g, '/').split('/').filter(Boolean);
  return segs[segs.length - 1] || ws;
}

export function ChatView({
  messages,
  isStreaming,
  socketStatus,
  meta,
  onSend,
  onCancel,
  onOpenContext,
  onOpenApprovals,
  onReconnect,
}: ChatViewProps) {
  const [input, setInput] = useState('');
  const [attachments, setAttachments] = useState<UploadedAttachment[]>([]);
  const [uploading, setUploading] = useState(false);
  const [composerError, setComposerError] = useState<string | null>(null);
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
    stickToBottomRef.current = distance < 96;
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
          uploaded.note || 'Image uploaded, but vision routing is not wired in chat yet.',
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
    <div className="flex h-full min-h-0 flex-col">
      {socketStatus === 'reconnecting' || socketStatus === 'disconnected' ? (
        <div
          className="flex shrink-0 items-center justify-between gap-2 border-b px-4 py-1.5 text-xs"
          style={{
            backgroundColor: 'var(--warn-bg)',
            borderColor: 'var(--border)',
            color: 'var(--warn)',
          }}
        >
          <span>
            {socketStatus === 'reconnecting'
              ? 'Reconnecting stream...'
              : 'Stream disconnected.'}
          </span>
          <button
            type="button"
            onClick={onReconnect}
            className="min-h-[30px] cursor-pointer rounded border px-2 text-[11px] font-medium"
            style={{ borderColor: 'var(--warn)', color: 'var(--warn)' }}
          >
            Retry
          </button>
        </div>
      ) : null}

      {/* Message stream */}
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="aja-scroll min-h-0 flex-1 overflow-y-auto py-3"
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
              className="mb-2 flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs"
              style={{
                backgroundColor: 'var(--warn-bg)',
                borderColor: 'var(--border)',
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
                className="flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded"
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
                  className="inline-flex max-w-full items-center gap-1.5 rounded-md border px-2 py-1 text-[11px]"
                  style={{
                    backgroundColor: 'var(--bg-surface)',
                    borderColor: att.supported_by_chat ? 'var(--border-strong)' : 'var(--warn)',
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
                    className="ml-0.5 flex h-5 w-5 cursor-pointer items-center justify-center rounded"
                    aria-label={`Remove ${att.name}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          <div
            className="rounded-xl border transition-colors"
            style={{
              backgroundColor: 'var(--bg-surface)',
              borderColor: 'var(--border-strong)',
            }}
          >
            <textarea
              ref={textareaRef}
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={mode === 'PLAN' ? 'Ask for a read-only plan...' : 'Message AJA...'}
              className="aja-scroll block max-h-[168px] min-h-[44px] w-full resize-none bg-transparent px-3.5 pb-1.5 pt-2.5 text-[15px] leading-snug outline-none"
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
                  className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg transition-colors disabled:opacity-50"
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
                  className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg transition-colors disabled:opacity-50"
                  style={{
                    color: voice.recording ? 'var(--err)' : 'var(--text-secondary)',
                    backgroundColor: voice.recording ? 'var(--err-bg)' : 'transparent',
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
                  className="font-mono-tabular flex min-h-[44px] min-w-0 cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 text-[11px] transition-colors"
                  style={{
                    backgroundColor: 'var(--bg-raised)',
                    borderColor: 'var(--border)',
                    color: 'var(--text-secondary)',
                  }}
                  title="Switch mode, model, agent, or workspace"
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
                  <span className="max-w-[120px] truncate">{modelLabel}</span>
                  {wsLabel && (
                    <span className="hidden truncate opacity-75 sm:inline">
                      · {wsLabel}
                    </span>
                  )}
                  <SlidersHorizontal className="h-3 w-3 shrink-0 opacity-70" />
                </button>
              </div>

              {isStreaming ? (
                <button
                  type="button"
                  onClick={onCancel}
                  className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg border transition-colors"
                  style={{
                    backgroundColor: 'var(--err-bg)',
                    borderColor: 'var(--err)',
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
                  className="flex h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-lg text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-45"
                  style={{ backgroundColor: 'var(--accent)' }}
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
  );
}
