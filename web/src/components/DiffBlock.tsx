import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { FileCode2, WrapText } from 'lucide-react';
import { CopyButton } from './CopyButton';

interface DiffBlockProps {
  diff: string;
  filePath?: string | null;
  flush?: boolean;
}

interface ParsedDiffLine {
  kind: 'meta' | 'hunk' | 'add' | 'del' | 'ctx';
  marker: string;
  content: string;
}

function parseDiff(raw: string): { lines: ParsedDiffLine[]; added: number; removed: number } {
  const normalized = raw.replace(/\r\n/g, '\n');
  const rawLines = normalized.split('\n');
  if (rawLines.length > 1 && rawLines[rawLines.length - 1] === '') {
    rawLines.pop();
  }
  let added = 0;
  let removed = 0;
  const lines: ParsedDiffLine[] = rawLines.map((line) => {
    if (
      line.startsWith('+++') ||
      line.startsWith('---') ||
      line.startsWith('diff ') ||
      line.startsWith('index ')
    ) {
      return { kind: 'meta', marker: ' ', content: line };
    }
    if (line.startsWith('@@')) {
      return { kind: 'hunk', marker: ' ', content: line };
    }
    if (line.startsWith('+')) {
      added += 1;
      return { kind: 'add', marker: '+', content: line.slice(1) };
    }
    if (line.startsWith('-')) {
      removed += 1;
      return { kind: 'del', marker: '-', content: line.slice(1) };
    }
    if (line.startsWith(' ')) {
      return { kind: 'ctx', marker: ' ', content: line.slice(1) };
    }
    return { kind: 'ctx', marker: ' ', content: line };
  });
  return { lines, added, removed };
}

export function DiffBlock({ diff, filePath, flush = false }: DiffBlockProps) {
  const [wrap, setWrap] = useState(false);
  const [showRightFade, setShowRightFade] = useState(false);
  const scrollerRef = useRef<HTMLDivElement | null>(null);

  const parsed = useMemo(() => parseDiff(diff), [diff]);

  const updateFade = useCallback(() => {
    const el = scrollerRef.current;
    if (!el || wrap) {
      setShowRightFade(false);
      return;
    }
    const overflow = el.scrollWidth - el.clientWidth - el.scrollLeft;
    setShowRightFade(overflow > 4);
  }, [wrap]);

  useEffect(() => {
    updateFade();
    window.addEventListener('resize', updateFade);
    const el = scrollerRef.current;
    const ro =
      typeof ResizeObserver !== 'undefined' && el
        ? new ResizeObserver(() => updateFade())
        : null;
    if (ro && el) ro.observe(el);
    return () => {
      window.removeEventListener('resize', updateFade);
      ro?.disconnect();
    };
  }, [updateFade, diff]);

  return (
    <div
      className={
        flush
          ? 'overflow-hidden border-t'
          : 'overflow-hidden rounded-lg border'
      }
      style={{
        backgroundColor: 'var(--code-bg)',
        borderColor: 'var(--border)',
      }}
    >
      <div
        className="flex min-h-[44px] items-center justify-between gap-2 border-b px-2.5 text-[11px] md:min-h-[34px]"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
          color: 'var(--text-secondary)',
        }}
      >
        <div className="flex min-w-0 items-center gap-1.5">
          <FileCode2 className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
          <span className="font-mono-tabular truncate">{filePath || 'diff'}</span>
          {(parsed.added > 0 || parsed.removed > 0) && (
            <span className="font-mono-tabular ml-1 inline-flex shrink-0 items-center gap-1 text-[10.5px] font-medium">
              <span style={{ color: 'var(--diff-add-text)' }}>+{parsed.added}</span>
              <span style={{ color: 'var(--diff-del-text)' }}>-{parsed.removed}</span>
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={() => setWrap((prev) => !prev)}
            className="aja-hover-btn inline-flex min-h-[44px] min-w-[44px] cursor-pointer items-center justify-center gap-1 rounded-md px-2 text-[11px] font-medium md:min-h-[28px] md:min-w-[28px] md:px-1.5"
            style={{
              backgroundColor: wrap ? 'var(--bg-raised)' : 'transparent',
              color: wrap ? 'var(--text-primary)' : 'var(--text-muted)',
            }}
            aria-label={wrap ? 'Disable line wrapping' : 'Wrap diff lines'}
            aria-pressed={wrap}
            title={wrap ? 'Disable wrap' : 'Wrap lines'}
          >
            <WrapText className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Wrap</span>
          </button>
          <CopyButton text={diff} label="Copy diff" />
        </div>
      </div>

      <div className="relative">
        <div
          ref={scrollerRef}
          onScroll={updateFade}
          className="aja-scroll overflow-x-auto py-1.5"
        >
          <pre className="font-mono-tabular m-0 text-[11.5px] leading-[1.5]">
            {parsed.lines.map((line, idx) => {
              let bg = 'transparent';
              let color = 'var(--text-secondary)';
              let markerColor = 'var(--text-muted)';

              if (line.kind === 'meta') {
                color = 'var(--text-muted)';
              } else if (line.kind === 'hunk') {
                color = 'var(--diff-hunk-text)';
              } else if (line.kind === 'add') {
                bg = 'var(--diff-add-bg)';
                color = 'var(--diff-add-text)';
                markerColor = 'var(--diff-add-text)';
              } else if (line.kind === 'del') {
                bg = 'var(--diff-del-bg)';
                color = 'var(--diff-del-text)';
                markerColor = 'var(--diff-del-text)';
              }

              return (
                <div
                  key={idx}
                  className={`flex items-start px-2 ${wrap ? 'w-full' : 'min-w-full w-max'}`}
                  style={{ backgroundColor: bg, color }}
                >
                  <span
                    aria-hidden="true"
                    className="mr-2 inline-block w-3.5 shrink-0 select-none text-center font-semibold opacity-85"
                    style={{ color: markerColor }}
                  >
                    {line.marker}
                  </span>
                  <span className={wrap ? 'min-w-0 flex-1 whitespace-pre-wrap break-words' : 'whitespace-pre pr-3'}>
                    {line.content || ' '}
                  </span>
                </div>
              );
            })}
          </pre>
        </div>

        {showRightFade && !wrap && (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-y-0 right-0 w-7"
            style={{
              background: 'linear-gradient(to left, var(--code-bg), transparent)',
            }}
          />
        )}
      </div>
    </div>
  );
}
