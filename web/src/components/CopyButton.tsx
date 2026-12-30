import { useEffect, useRef, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { copyToClipboard } from '../utils/format';

interface CopyButtonProps {
  text: string;
  label?: string;
  showLabel?: boolean;
  className?: string;
  title?: string;
}

export function CopyButton({
  text,
  label = 'Copy',
  showLabel = false,
  className = '',
  title,
}: CopyButtonProps) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const handleCopy = async () => {
    const ok = await copyToClipboard(text);
    if (!ok) return;
    setCopied(true);
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(() => setCopied(false), 1500);
  };

  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        void handleCopy();
      }}
      className={`aja-hover-btn inline-flex min-h-[44px] min-w-[44px] shrink-0 cursor-pointer items-center justify-center gap-1 rounded-md px-2 text-[11px] font-medium transition-colors md:min-h-[28px] md:min-w-[28px] md:px-1.5 ${className}`}
      style={{
        color: copied ? 'var(--ok)' : 'var(--text-muted)',
      }}
      aria-label={copied ? 'Copied' : label}
      title={copied ? 'Copied' : (title ?? label)}
    >
      {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
      {showLabel && <span>{copied ? 'Copied' : label}</span>}
    </button>
  );
}
