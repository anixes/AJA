import { FileCode2 } from 'lucide-react';

interface DiffBlockProps {
  diff: string;
  filePath?: string | null;
}

export function DiffBlock({ diff, filePath }: DiffBlockProps) {
  const lines = diff.replace(/\r\n/g, '\n').split('\n');

  return (
    <div
      className="mt-2 overflow-hidden rounded-md border"
      style={{
        backgroundColor: 'var(--code-bg)',
        borderColor: 'var(--border)',
      }}
    >
      {filePath && (
        <div
          className="flex items-center gap-1.5 border-b px-2.5 py-1.5 text-[11px]"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderColor: 'var(--border)',
            color: 'var(--text-secondary)',
          }}
        >
          <FileCode2 className="h-3.5 w-3.5 shrink-0" />
          <span className="font-mono-tabular truncate">{filePath}</span>
        </div>
      )}
      <div className="aja-scroll overflow-x-auto py-1.5">
        <pre className="font-mono-tabular m-0 text-[11.5px] leading-[1.48]">
          {lines.map((line, idx) => {
            let bg = 'transparent';
            let color = 'var(--text-secondary)';

            if (line.startsWith('+++') || line.startsWith('---')) {
              color = 'var(--text-muted)';
            } else if (line.startsWith('@@')) {
              color = 'var(--diff-hunk-text)';
            } else if (line.startsWith('+')) {
              bg = 'var(--diff-add-bg)';
              color = 'var(--diff-add-text)';
            } else if (line.startsWith('-')) {
              bg = 'var(--diff-del-bg)';
              color = 'var(--diff-del-text)';
            }

            return (
              <div
                key={idx}
                className="min-w-fit whitespace-pre px-2.5"
                style={{ backgroundColor: bg, color }}
              >
                {line || ' '}
              </div>
            );
          })}
        </pre>
      </div>
    </div>
  );
}
