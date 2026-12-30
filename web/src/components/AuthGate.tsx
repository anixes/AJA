import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ArrowRight, Eye, EyeOff, KeyRound, Loader2, Terminal } from 'lucide-react';
import { signInWithToken } from '../api';
import { isFinePointer } from '../hooks/useDialogA11y';

interface AuthGateProps {
  onAuthenticated: () => void;
  reason?: string | null;
}

export function AuthGate({ onAuthenticated, reason }: AuthGateProps) {
  const [token, setToken] = useState('');
  const [showToken, setShowToken] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    // Avoid auto-popping the Android/iOS soft keyboard on touch viewports.
    if (isFinePointer()) {
      inputRef.current?.focus();
    }
  }, []);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!token.trim() || submitting) return;
    setError(null);
    setSubmitting(true);
    try {
      await signInWithToken(token);
      setToken('');
      onAuthenticated();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Sign-in failed.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="app-height safe-top safe-bottom safe-x aja-scroll flex flex-col overflow-y-auto p-4"
      style={{ backgroundColor: 'var(--bg-canvas)' }}
    >
      <div className="aja-card my-auto mx-auto w-full max-w-[360px] rounded-xl border p-6">
        <div className="mb-6 flex items-center gap-3">
          <div
            className="flex h-9 w-9 items-center justify-center rounded-lg border"
            style={{
              backgroundColor: 'var(--bg-raised)',
              borderColor: 'var(--border-strong)',
              color: 'var(--text-primary)',
            }}
          >
            <Terminal className="h-4 w-4" strokeWidth={2} />
          </div>
          <div>
            <h1
              className="text-sm font-semibold tracking-tight"
              style={{ color: 'var(--text-primary)' }}
            >
              AJA Console
            </h1>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              Remote operator sign-in
            </p>
          </div>
        </div>

        {reason && (
          <div
            className="mb-4 rounded-lg border px-3 py-2 text-xs"
            style={{
              backgroundColor: 'var(--warn-bg)',
              borderColor: 'var(--warn-border)',
              color: 'var(--warn)',
            }}
          >
            {reason}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <label className="block">
            <span
              className="mb-1.5 flex items-center gap-1.5 text-xs font-medium"
              style={{ color: 'var(--text-secondary)' }}
            >
              <KeyRound className="h-3.5 w-3.5" />
              API Token
            </span>
            <div className="relative flex items-center">
              <input
                ref={inputRef}
                type={showToken ? 'text' : 'password'}
                autoComplete="current-password"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder="Paste AJA_API_TOKEN"
                className={`aja-field font-mono-tabular h-11 w-full rounded-lg border pl-3 pr-12 text-base sm:text-sm ${
                  error ? 'aja-field-error' : ''
                }`}
              />
              <button
                type="button"
                onClick={() => setShowToken((prev) => !prev)}
                className="aja-hover-btn absolute right-0 flex h-11 w-11 cursor-pointer items-center justify-center rounded-r-lg"
                style={{ color: 'var(--text-muted)' }}
                aria-label={showToken ? 'Hide token' : 'Show token'}
                aria-pressed={showToken}
              >
                {showToken ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </label>

          {error && (
            <p className="text-xs" style={{ color: 'var(--err)' }} role="alert">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={!token.trim() || submitting}
            className="aja-btn-primary flex h-11 w-full cursor-pointer items-center justify-center gap-2 rounded-lg text-sm font-medium"
          >
            {submitting ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <>
                <span>Continue</span>
                <ArrowRight className="h-4 w-4" />
              </>
            )}
          </button>
        </form>

        <p className="mt-4 text-[11px] leading-relaxed" style={{ color: 'var(--text-muted)' }}>
          Exchanges the token once for an <span className="font-mono-tabular">HttpOnly</span>{' '}
          session cookie. No token is stored in the URL or browser storage.
        </p>
      </div>
    </div>
  );
}
