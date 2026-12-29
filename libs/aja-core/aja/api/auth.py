"""
Authentication & origin-validation helpers for the AJA API bridge / PWA.

Provides:
- Non-ASCII-safe constant-time string comparison (``constant_time_eq``).
- HMAC-SHA256 signed HttpOnly session cookies derived from ``AJA_API_TOKEN``
  (zero extra DB tables; instant invalidation on token rotation).
- Optional Cloudflare Access RS256 JWT verifier with TTL JWKS caching,
  single force-refresh on unknown ``kid``, and strict fail-closed semantics.
- Exact ``Origin`` / same-origin checking for CSWSH protection on
  cookie-authenticated WebSocket upgrades.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "aja_session"
SESSION_DEFAULT_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_VALID_AUTH_MODES = frozenset({"token", "cf_only", "both"})


def constant_time_eq(a: str | None, b: str | None) -> bool:
    """Compare two strings in constant time without crashing on non-ASCII text."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _sign_payload(payload: str, secret: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def create_session_token(
    api_token: str,
    *,
    ttl_seconds: int = SESSION_DEFAULT_TTL_SECONDS,
    now: Optional[float] = None,
) -> str:
    """Create an HMAC-SHA256 signed session cookie token bound to ``api_token``."""
    if not api_token:
        raise ValueError("Cannot mint session token without an active API token.")
    current = time.time() if now is None else now
    expires_at = int(current + max(1, int(ttl_seconds)))
    payload = f"v1.{expires_at}"
    sig = _sign_payload(payload, api_token)
    return f"{payload}.{sig}"


def verify_session_token(
    cookie_value: Optional[str],
    api_token: str,
    *,
    now: Optional[float] = None,
) -> bool:
    """Validate an HMAC-SHA256 signed session cookie token (fail-closed)."""
    if not api_token or not isinstance(cookie_value, str) or not cookie_value:
        return False
    parts = cookie_value.split(".")
    if len(parts) != 3:
        return False
    version, exp_str, sig = parts
    if version != "v1" or not exp_str.isdigit() or not sig:
        return False
    current = time.time() if now is None else now
    if int(exp_str) <= current:
        return False
    payload = f"{version}.{exp_str}"
    expected_sig = _sign_payload(payload, api_token)
    return constant_time_eq(sig, expected_sig)


def build_session_cookie_kwargs(
    secure: bool,
    *,
    max_age: int = SESSION_DEFAULT_TTL_SECONDS,
) -> Dict[str, Any]:
    """Return cookie attributes for the PWA HttpOnly session cookie."""
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": bool(secure),
        "path": "/",
        "max_age": int(max_age),
    }


def _normalize_origin(raw: str) -> Optional[tuple[str, str]]:
    """Parse an origin into ``(scheme, netloc)`` or return ``None`` if invalid."""
    text = (raw or "").strip().rstrip("/")
    if not text or text == "null":
        return None
    parsed = urllib.parse.urlsplit(text)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return parsed.scheme.lower(), parsed.netloc.lower()


def _normalize_scheme(raw: Optional[str]) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    scheme = raw.split(",")[0].strip().lower()
    if scheme == "wss":
        return "https"
    if scheme == "ws":
        return "http"
    if scheme in ("http", "https"):
        return scheme
    return None


def is_origin_allowed(
    origin: Optional[str],
    allowed_origins: Sequence[str],
    request_host: Optional[str] = None,
    request_scheme: Optional[str] = None,
) -> bool:
    """Check whether an ``Origin`` header matches the allowlist or request host.

    Missing or malformed origins are rejected so cookie-authenticated WebSocket
    upgrades fail closed against CSWSH attacks. When ``request_scheme`` is
    provided, the same-origin fallback requires an exact scheme + host match.
    """
    if not isinstance(origin, str):
        return False
    parsed = _normalize_origin(origin)
    if parsed is None:
        return False
    for entry in allowed_origins:
        allowed = _normalize_origin(entry)
        if allowed is not None and parsed == allowed:
            return True
    if request_host and isinstance(request_host, str):
        req_host = request_host.strip().lower()
        norm_scheme = _normalize_scheme(request_scheme)
        if req_host and parsed[1] == req_host:
            return norm_scheme is None or parsed[0] == norm_scheme
    return False


def resolve_auth_mode(raw_mode: Optional[str], cf_enabled: bool) -> str:
    """Resolve effective auth mode (``token``, ``cf_only``, or ``both``)."""
    mode = (raw_mode or "").strip().lower()
    if mode in _VALID_AUTH_MODES:
        return mode
    if mode:
        logger.warning(
            "Unknown AJA_AUTH_MODE=%r; failing safe to %r.",
            mode,
            "both" if cf_enabled else "token",
        )
    return "both" if cf_enabled else "token"


def _header_get_ci(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    val = headers.get(name)
    if isinstance(val, str) and val.strip():
        return val.strip()
    lower = name.lower()
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == lower and isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def extract_bearer_token(headers: Mapping[str, str] | None) -> str:
    """Extract bearer token from Authorization header if present."""
    auth_header = _header_get_ci(headers, "authorization")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


def extract_cf_access_jwt(
    headers: Mapping[str, str] | None,
    cookies: Mapping[str, str] | None = None,
) -> str:
    """Extract Cloudflare Access JWT from assertion header or cookie."""
    header_jwt = _header_get_ci(headers, "cf-access-jwt-assertion")
    if header_jwt:
        return header_jwt
    if cookies:
        cookie_jwt = cookies.get("CF_Authorization") or ""
        if isinstance(cookie_jwt, str) and cookie_jwt.strip():
            return cookie_jwt.strip()
    return ""


class CloudflareAccessVerifier:
    """Verify Cloudflare Access RS256 JWTs against team JWKS (fail-closed)."""

    def __init__(
        self,
        team_domain: str = "",
        audience: str = "",
        *,
        jwks_ttl_seconds: float = 3600.0,
        min_refresh_interval_seconds: float = 30.0,
        http_timeout: float = 5.0,
        jwks_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> None:
        domain = (team_domain or "").strip()
        if domain.startswith("https://"):
            domain = domain[len("https://") :]
        elif domain.startswith("http://"):
            domain = domain[len("http://") :]
        self.team_domain = domain.strip("/")
        self.audience = (audience or "").strip()
        self.jwks_ttl_seconds = float(jwks_ttl_seconds)
        self.min_refresh_interval_seconds = float(min_refresh_interval_seconds)
        self.http_timeout = float(http_timeout)
        self._jwks_fetcher = jwks_fetcher
        self._lock = threading.Lock()
        self._keys_by_kid: Dict[str, Dict[str, Any]] = {}
        self._fetched_at: Optional[float] = None
        self._last_force_refresh_at: Optional[float] = None

    @property
    def enabled(self) -> bool:
        return bool(self.team_domain and self.audience)

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"

    @property
    def certs_url(self) -> str:
        return f"{self.issuer}/cdn-cgi/access/certs"

    def _default_fetch(self, url: str) -> Dict[str, Any]:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _get_keys(self, *, force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._fetched_at is not None
                and (now - self._fetched_at) < self.jwks_ttl_seconds
            ):
                return dict(self._keys_by_kid)
            if (
                force_refresh
                and self._last_force_refresh_at is not None
                and (now - self._last_force_refresh_at) < self.min_refresh_interval_seconds
            ):
                return dict(self._keys_by_kid)
            if force_refresh:
                self._last_force_refresh_at = now

        fetcher = self._jwks_fetcher or self._default_fetch
        payload = fetcher(self.certs_url)
        raw_keys = payload.get("keys") if isinstance(payload, dict) else None
        keys_by_kid: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_keys, list):
            for entry in raw_keys:
                if isinstance(entry, dict):
                    kid = entry.get("kid")
                    if isinstance(kid, str) and kid.strip():
                        keys_by_kid[kid.strip()] = entry

        with self._lock:
            self._keys_by_kid = keys_by_kid
            self._fetched_at = time.monotonic()
            return dict(self._keys_by_kid)

    def verify_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """Validate a Cloudflare Access JWT and return its claims, or ``None``."""
        if not self.enabled or not isinstance(token, str) or not token.strip():
            return None
        try:
            import jwt
            from jwt.algorithms import RSAAlgorithm
        except ImportError:
            logger.error(
                "PyJWT[cryptography] is required to verify Cloudflare Access JWTs "
                "(install aja[pwa] or aja[vps]). Failing closed."
            )
            return None

        clean_token = token.strip()
        try:
            header = jwt.get_unverified_header(clean_token)
        except Exception as exc:
            logger.debug("Invalid CF Access JWT header: %s", exc)
            return None

        if header.get("alg") != "RS256":
            logger.debug("Rejected CF Access JWT with unexpected alg=%r", header.get("alg"))
            return None
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            logger.debug("Rejected CF Access JWT missing kid")
            return None
        kid = kid.strip()

        try:
            keys = self._get_keys(force_refresh=False)
            jwk = keys.get(kid)
            if jwk is None:
                # Single force-refresh to handle Cloudflare ~6-week key rotation.
                keys = self._get_keys(force_refresh=True)
                jwk = keys.get(kid)
            if jwk is None:
                logger.debug("CF Access JWT kid=%r not found in JWKS", kid)
                return None

            public_key = RSAAlgorithm.from_jwk(json.dumps(jwk))
            claims = jwt.decode(
                clean_token,
                key=public_key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "aud", "iss"]},
            )
            return claims if isinstance(claims, dict) else None
        except Exception as exc:
            logger.debug("CF Access JWT verification failed: %s", exc)
            return None

    def verify(self, token: Optional[str]) -> bool:
        return self.verify_token(token) is not None
