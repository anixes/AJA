import { isValidElement, useEffect, useRef, useState, type ReactNode } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertCircle,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileText,
  Image as ImageIcon,
  Loader2,
  ShieldAlert,
  Wrench,
  XCircle,
} from 'lucide-react';
import type { ChatMessage, ToolCallItem } from '../types';
import { CopyButton } from './CopyButton';
import { DiffBlock } from './DiffBlock';

interface MessageItemProps {
  message: ChatMessage;
  onOpenApprovals?: () => void;
}

function formatDuration(ms?: number): string {
  if (ms === undefined || ms === null || Number.isNaN(ms)) return '';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function extractCodeInfo(children: ReactNode): { text: string; lang: string } {
  let lang = '';
  let text = '';

  const readNode = (node: ReactNode): string => {
    if (typeof node === 'string') return node;
    if (typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(readNode).join('');
    if (isValidElement<{ className?: string; children?: ReactNode }>(node)) {
      const cls = node.props?.className;
      if (!lang && typeof cls === 'string') {
        const match = cls.match(/language-([\w+-]+)/);
        if (match) lang = match[1];
      }
      return readNode(node.props?.children);
    }
    return '';
  };

  text = readNode(children).replace(/\n$/, '');
  return { text, lang };
}

function ToolCallRow({ tool }: { tool: ToolCallItem }) {
  const [open, setOpen] = useState(Boolean(tool.diffOutput));
  const userToggledRef = useRef(false);
  const hasDetails = Boolean(tool.argsSummary || tool.output || tool.diffOutput || tool.outputPath);

  useEffect(() => {
    if (tool.diffOutput && !userToggledRef.current) {
      setOpen(true);
    }
  }, [tool.diffOutput]);

  // Omit redundant ARGS box when diffOutput is present and argsSummary is just the file path.
  const hideArgsBox =
    Boolean(tool.diffOutput) &&
    Boolean(tool.argsSummary) &&
    tool.argsSummary.trim() === (tool.outputPath || '').trim();

  const headerContent = (
    <>
      {tool.status === 'running' ? (
        <Loader2
          className="h-3.5 w-3.5 shrink-0 animate-spin"
          style={{ color: 'var(--accent-text)' }}
        />
      ) : tool.status === 'success' ? (
        <CheckCircle2 className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--ok)' }} />
      ) : (
        <XCircle className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--err)' }} />
      )}
      <Wrench className="h-3 w-3 shrink-0" style={{ color: 'var(--text-muted)' }} />
      <span className="font-mono-tabular shrink-0 font-medium">{tool.name}</span>
      {tool.argsSummary && (
        <span
          className="font-mono-tabular min-w-0 flex-1 truncate text-[11px]"
          style={{ color: 'var(--text-muted)' }}
        >
          {tool.argsSummary}
        </span>
      )}
      {tool.durationMs !== undefined && tool.status !== 'running' && (
        <span
          className="font-mono-tabular ml-auto shrink-0 text-[11px]"
          style={{ color: 'var(--text-muted)' }}
        >
          {formatDuration(tool.durationMs)}
        </span>
      )}
      {hasDetails && (
        <span style={{ color: 'var(--text-muted)' }}>
          {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        </span>
      )}
    </>
  );

  const showArgsOrOutput = (!hideArgsBox && Boolean(tool.argsSummary)) || Boolean(tool.output);

  return (
    <div className="aja-card overflow-hidden rounded-lg border">
      {hasDetails ? (
        <button
          type="button"
          onClick={() => {
            userToggledRef.current = true;
            setOpen((prev) => !prev);
          }}
          className="aja-hover-row flex min-h-[44px] w-full cursor-pointer items-center gap-2 px-2.5 py-1.5 text-left text-xs"
          style={{ color: 'var(--text-primary)' }}
          aria-expanded={open}
        >
          {headerContent}
        </button>
      ) : (
        <div
          className="flex min-h-[44px] w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs"
          style={{ color: 'var(--text-primary)' }}
        >
          {headerContent}
        </div>
      )}

      {open && hasDetails && (
        <div style={{ backgroundColor: 'var(--bg-canvas)' }}>
          {showArgsOrOutput && (
            <div
              className="space-y-1.5 border-t px-2.5 py-2 text-xs"
              style={{ borderColor: 'var(--border)' }}
            >
              {!hideArgsBox && tool.argsSummary && (
                <div>
                  <div
                    className="mb-0.5 text-[10px] font-medium uppercase tracking-wider"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    Args
                  </div>
                  <pre
                    className="font-mono-tabular aja-scroll m-0 overflow-x-auto whitespace-pre-wrap break-all rounded border px-2 py-1.5 text-[11px]"
                    style={{
                      backgroundColor: 'var(--code-bg)',
                      borderColor: 'var(--border)',
                      color: 'var(--text-secondary)',
                    }}
                  >
                    {tool.argsSummary}
                  </pre>
                </div>
              )}

              {tool.output && (
                <div>
                  <div
                    className="mb-0.5 text-[10px] font-medium uppercase tracking-wider"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    Output
                  </div>
                  <pre
                    className="font-mono-tabular aja-scroll m-0 max-h-56 overflow-auto whitespace-pre-wrap break-words rounded border px-2 py-1.5 text-[11px]"
                    style={{
                      backgroundColor: 'var(--code-bg)',
                      borderColor: 'var(--border)',
                      color: 'var(--text-secondary)',
                    }}
                  >
                    {tool.output}
                  </pre>
                </div>
              )}
            </div>
          )}

          {tool.diffOutput && (
            <DiffBlock diff={tool.diffOutput} filePath={tool.outputPath} flush />
          )}
        </div>
      )}
    </div>
  );
}

export function MessageItem({ message, onOpenApprovals }: MessageItemProps) {
  const [thinkingOpen, setThinkingOpen] = useState(false);

  if (message.role === 'user') {
    return (
      <div className="px-4 py-1.5">
        <div className="mx-auto flex w-full max-w-[760px] justify-end">
          <div
            className="max-w-[88%] rounded-xl border px-3.5 py-2.5 text-[14.5px] leading-relaxed md:max-w-[74%]"
            style={{
              backgroundColor: 'var(--bg-surface)',
              borderColor: 'var(--border-strong)',
              color: 'var(--text-primary)',
              boxShadow: 'var(--surface-shadow)',
            }}
          >
            {message.mode === 'PLAN' && (
              <span
                className="font-mono-tabular mb-1.5 inline-block rounded px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wider"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  color: 'var(--accent-text)',
                }}
              >
                PLAN
              </span>
            )}
            {message.attachments && message.attachments.length > 0 && (
              <div className="mb-2 flex flex-wrap gap-1.5">
                {message.attachments.map((att) => (
                  <span
                    key={att.id}
                    className="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px]"
                    style={{
                      backgroundColor: 'var(--bg-raised)',
                      borderColor: 'var(--border)',
                      color: 'var(--text-secondary)',
                    }}
                  >
                    {att.kind === 'image' ? (
                      <ImageIcon className="h-3 w-3" />
                    ) : (
                      <FileText className="h-3 w-3" />
                    )}
                    <span className="max-w-[160px] truncate">{att.name}</span>
                  </span>
                ))}
              </div>
            )}
            <div className="whitespace-pre-wrap break-words">{message.text}</div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="px-4 py-2.5">
      <div className="mx-auto w-full max-w-[760px] space-y-2">
        {message.thinking && (
          <div className="aja-card overflow-hidden rounded-lg border">
            <button
              type="button"
              onClick={() => setThinkingOpen((prev) => !prev)}
              className="aja-hover-row flex min-h-[44px] w-full cursor-pointer items-center gap-2 px-2.5 py-1.5 text-left text-xs"
              style={{ color: 'var(--text-secondary)' }}
              aria-expanded={thinkingOpen}
            >
              <Brain className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
              <span className="truncate font-medium">
                {message.thinkingTitle || 'Thinking'}
              </span>
              {message.streaming && !message.text && (
                <Loader2 className="h-3 w-3 shrink-0 animate-spin" style={{ color: 'var(--text-muted)' }} />
              )}
              <span className="ml-auto" style={{ color: 'var(--text-muted)' }}>
                {thinkingOpen ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
              </span>
            </button>
            {thinkingOpen && (
              <div
                className="font-mono-tabular aja-scroll max-h-60 overflow-auto whitespace-pre-wrap border-t px-3 py-2 text-[11.5px] leading-relaxed"
                style={{
                  borderColor: 'var(--border)',
                  backgroundColor: 'var(--bg-canvas)',
                  color: 'var(--text-muted)',
                }}
              >
                {message.thinking}
              </div>
            )}
          </div>
        )}

        {message.tools && message.tools.length > 0 && (
          <div className="space-y-1.5">
            {message.tools.map((tool) => (
              <ToolCallRow key={tool.id} tool={tool} />
            ))}
          </div>
        )}

        {message.approvals &&
          message.approvals.map((appr) => (
            <div
              key={appr.approvalId}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
              style={{
                backgroundColor: 'var(--warn-bg)',
                borderColor: 'var(--warn-border)',
                color: 'var(--warn)',
              }}
            >
              <div className="flex min-w-0 items-center gap-2">
                <ShieldAlert className="h-4 w-4 shrink-0" />
                <div className="min-w-0">
                  <div className="font-medium">Approval requested</div>
                  <div className="truncate opacity-90">{appr.reason}</div>
                </div>
              </div>
              {onOpenApprovals && (
                <button
                  type="button"
                  onClick={onOpenApprovals}
                  className="aja-hover-btn min-h-[44px] cursor-pointer rounded-md border px-3 text-xs font-medium"
                  style={{
                    borderColor: 'var(--warn-border)',
                    color: 'var(--warn)',
                    backgroundColor: 'transparent',
                  }}
                >
                  Open queue
                </button>
              )}
            </div>
          ))}

        {message.errors &&
          message.errors.map((err, idx) => (
            <div
              key={`${err.code}-${idx}`}
              className="flex items-start gap-2 rounded-lg border px-3 py-2 text-xs"
              style={{
                backgroundColor: 'var(--err-bg)',
                borderColor: 'var(--err-border)',
                color: 'var(--err)',
              }}
            >
              <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <div className="min-w-0">
                <span className="font-mono-tabular font-semibold">{err.code}</span>
                <span className="mx-1.5 opacity-60">·</span>
                <span className="break-words">{err.message}</span>
              </div>
            </div>
          ))}

        {message.text ? (
          <div>
            <div className="aja-prose">
              <ReactMarkdown
                remarkPlugins={[remarkGfm]}
                components={{
                  a: ({ children, href, ...props }) => (
                    <a
                      {...props}
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {children}
                    </a>
                  ),
                  pre: ({ children }) => {
                    const { text, lang } = extractCodeInfo(children);
                    return (
                      <div
                        className="aja-code-card my-2.5 overflow-hidden rounded-lg border"
                        style={{
                          backgroundColor: 'var(--code-bg)',
                          borderColor: 'var(--border)',
                        }}
                      >
                        <div
                          className="flex min-h-[44px] items-center justify-between gap-2 border-b px-3 text-[11px] md:min-h-[32px]"
                          style={{
                            backgroundColor: 'var(--bg-surface)',
                            borderColor: 'var(--border)',
                            color: 'var(--text-muted)',
                          }}
                        >
                          <span className="font-mono-tabular lowercase">
                            {lang || 'code'}
                          </span>
                          <CopyButton text={text} label="Copy code" />
                        </div>
                        <pre className="aja-scroll">{children}</pre>
                      </div>
                    );
                  },
                }}
              >
                {message.text}
              </ReactMarkdown>
              {message.streaming && (
                <span
                  className="ml-0.5 inline-block h-4 w-[2px] translate-y-[2px] animate-pulse align-baseline"
                  style={{ backgroundColor: 'var(--accent)' }}
                  aria-hidden="true"
                />
              )}
            </div>

            {!message.streaming && (
              <div className="mt-1 flex items-center justify-start">
                <CopyButton
                  text={message.text}
                  label="Copy message"
                  title="Copy response"
                />
              </div>
            )}
          </div>
        ) : message.streaming ? (
          <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            <span>Working...</span>
          </div>
        ) : null}

        {message.cancelled && (
          <div className="font-mono-tabular text-[11px]" style={{ color: 'var(--text-muted)' }}>
            Stopped by operator
          </div>
        )}
      </div>
    </div>
  );
}
