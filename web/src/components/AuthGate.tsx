import { useState, type FormEvent } from 'react';
import { ArrowRight, KeyRound, Loader2, Terminal } from 'lucide-react';
import { signInWithToken } from '../api';

interface AuthGateProps {
  onAuthenticated: () => void;
  reason?: string | null;
}

export function AuthGate({ onAuthenticated, reason }: AuthGateProps) {
  const [token, setToken] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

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
      className="app-height safe-top safe-bottom safe-x flex items-center justify-center p-4"
      style={{ backgroundColor: 'var(--bg-canvas)' }}
    >
      <div
        className="w-full max-w-[360px] rounded-xl border p-6"
        style={{
          backgroundColor: 'var(--bg-surface)',
          borderColor: 'var(--border)',
        }}
      >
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
              borderColor: 'var(--border)',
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
            <input
              type="password"
              autoComplete="current-password"
              autoFocus
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="Paste AJA_API_TOKEN"
              className="font-mono-tabular h-11 w-full rounded-lg border px-3 text-sm outline-none transition-colors"
              style={{
                backgroundColor: 'var(--bg-canvas)',
                borderColor: error ? 'var(--err)' : 'var(--border-strong)',
                color: 'var(--text-primary)',
              }}
            />
          </label>

          {error && (
            <p className="text-xs" style={{ color: 'var(--err)' }} role="alert">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={!token.trim() || submitting}
            className="flex h-11 w-full cursor-pointer items-center justify-center gap-2 rounded-lg text-sm font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-60"
            style={{ backgroundColor: 'var(--accent)' }}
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
