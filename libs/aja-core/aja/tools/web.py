"""
Web research tools for AJA missions.

Provides ``search_web`` (pluggable providers) and ``fetch_url`` (clean
markdown extraction). Designed to be registered in the NativeToolRegistry so
the WebResearcher specialist's advertised tools actually exist.

Providers (checked in order; first configured wins):
- Serper.dev  — SERPER_API_KEY
- Brave       — BRAVE_API_KEY
- Bing        — BING_API_KEY
- DuckDuckGo HTML — zero-config fallback
"""

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AJA/1.0"
_FETCH_TIMEOUT_S = 20.0
_MAX_FETCH_CHARS = 50_000

# Tags whose entire content is stripped before text extraction.
_STRIP_TAGS = [
    "script", "style", "noscript", "template", "svg", "iframe", "form",
    "nav", "footer", "header", "aside",
]


def _build_ssl_context():
    """Return a verifying SSLContext, loading certifi's CA bundle when available.

    Never disables TLS verification. On Windows Python installs where OpenSSL's
    default verify paths lack root/intermediate certificates, loading certifi
    prevents CERTIFICATE_VERIFY_FAILED errors while preserving OS/env trust roots.
    """
    import ssl

    ctx = ssl.create_default_context()
    try:
        import certifi

        cafile = certifi.where()
        if cafile:
            ctx.load_verify_locations(cafile=cafile)
    except ImportError:
        pass
    except Exception as e:
        logger.debug("Could not load certifi CA bundle (%s); using default SSL context.", e)
    return ctx


def _http_get(url: str, timeout: float = _FETCH_TIMEOUT_S) -> str:
    """Minimal GET returning decoded text; raises on HTTP errors."""
    import urllib.request
    import urllib.error

    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context()) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


# ---------------------------------------------------------------------------
# search_web
# ---------------------------------------------------------------------------


def search_web(query: str, max_results: int = 5) -> List[Dict[str, Any]]:
    """Web search via the first configured provider. Returns [{title, url, snippet}]."""
    import os

    max_results = max(1, min(int(max_results), 10))
    if os.getenv("SERPER_API_KEY"):
        try:
            return _search_serper(query, max_results)
        except Exception as e:
            logger.warning("Serper search failed (%s); falling back.", e)
    if os.getenv("BRAVE_API_KEY"):
        try:
            return _search_brave(query, max_results)
        except Exception as e:
            logger.warning("Brave search failed (%s); falling back.", e)
    if os.getenv("BING_API_KEY"):
        try:
            return _search_bing(query, max_results)
        except Exception as e:
            logger.warning("Bing search failed (%s); falling back.", e)

    return _search_duckduckgo(query, max_results)


def _search_serper(query: str, max_results: int) -> List[Dict[str, Any]]:
    import json
    import os
    import urllib.request

    req = urllib.request.Request(
        "https://google.serper.dev/search",
        data=json.dumps({"q": query, "num": max_results}).encode("utf-8"),
        headers={
            "X-API-KEY": os.environ["SERPER_API_KEY"],
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S, context=_build_ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [
        {"title": r.get("title", ""), "url": r.get("link", ""), "snippet": r.get("snippet", "")}
        for r in data.get("organic", [])[:max_results]
    ]


def _search_brave(query: str, max_results: int) -> List[Dict[str, Any]]:
    import json
    import os
    import urllib.parse
    import urllib.request

    req = urllib.request.Request(
        f"https://api.search.brave.com/res/v1/web/search?q={urllib.parse.quote(query)}&count={max_results}",
        headers={
            "X-Subscription-Token": os.environ["BRAVE_API_KEY"],
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S, context=_build_ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")}
        for r in data.get("web", {}).get("results", [])[:max_results]
    ]


def _search_bing(query: str, max_results: int) -> List[Dict[str, Any]]:
    import json
    import os
    import urllib.request
    import urllib.parse

    req = urllib.request.Request(
        f"https://api.bing.microsoft.com/v7.0/search?q={urllib.parse.quote(query)}&count={max_results}",
        headers={"Ocp-Apim-Subscription-Key": os.environ["BING_API_KEY"]},
    )
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S, context=_build_ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [
        {"title": r.get("name", ""), "url": r.get("url", ""), "snippet": r.get("snippet", "")}
        for r in data.get("webPages", {}).get("value", [])[:max_results]
    ]


def _search_duckduckgo(query: str, max_results: int) -> List[Dict[str, Any]]:
    """
    Zero-config DuckDuckGo HTML scrape (html.duckduckgo.com/html/?q=...).
    Best-effort: layout changes degrade to empty results rather than raising.
    """
    import urllib.parse
    import urllib.request

    results: List[Dict[str, Any]] = []
    try:
        # POST form (a plain GET trips DDG's bot-anomaly page).
        data = urllib.parse.urlencode({"q": query, "b": ""}).encode()
        req = urllib.request.Request(
            "https://html.duckduckgo.com/html/",
            data=data,
            headers={"User-Agent": _USER_AGENT},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S, context=_build_ssl_context()) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            html = resp.read().decode(charset, errors="replace")
        # Result anchors look like: <a rel="nofollow" class="result__a" href="...">
        for m in re.finditer(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S
        ):
            url = _unwrap_ddg_redirect(m.group(1))
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if url and title:
                results.append({"title": title, "url": url, "snippet": ""})
            if len(results) >= max_results:
                break

        # Snippets live in sibling anchors; best-effort attach by order.
        snippets = [
            re.sub(r"<[^>]+>", "", s.group(1)).strip()
            for s in re.finditer(r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', html, re.S)
        ]
        for i, snip in enumerate(snippets[: len(results)]):
            results[i]["snippet"] = snip
    except Exception as e:
        logger.warning("DuckDuckGo scrape failed: %s", e)
    return results


def _unwrap_ddg_redirect(href: str) -> str:
    """DDG wraps outbound links in /l/?uddg=<encoded>; unwrap when present."""
    if "//duckduckgo.com/l/" in href or href.startswith("/l/"):
        parsed = urlparse(href if href.startswith("http") else "https://duckduckgo.com" + href)
        qs = parse_qs(parsed.query)
        if "uddg" in qs:
            return qs["uddg"][0]
    return href


# ---------------------------------------------------------------------------
# fetch_url
# ---------------------------------------------------------------------------

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_MAX_FETCH_BYTES = 2 * 1024 * 1024  # 2 MiB hard response size cap


def _validate_public_http_url(url: str) -> List[str]:
    """Reject non-http(s) URLs and hosts resolving to non-global/private/loopback/CGNAT/metadata IPs.

    Returns the list of validated IP strings so callers can pin connections and
    eliminate DNS rebinding TOCTOU between validation and connect().
    """
    import ipaddress
    import socket

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise RuntimeError(
            f"Blocked scheme '{parsed.scheme}:' — only http/https allowed. "
            f"URL: {url[:120]}"
        )
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise RuntimeError(f"Blocked URL with empty host: {url[:120]}")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise RuntimeError(f"Blocked loopback host '{host}' (SSRF protection).")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    cgnat_network = ipaddress.ip_network("100.64.0.0/10")
    nat64_network = ipaddress.ip_network("64:ff9b::/96")

    def _check_ip(ip_str: str) -> str:
        addr = ipaddress.ip_address(ip_str)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or addr in cgnat_network
            or addr in nat64_network
        ):
            raise RuntimeError(
                f"Blocked non-public destination IP '{addr}' for host '{host}' (SSRF protection)."
            )
        return str(addr)

    # Literal IP check first
    try:
        return [_check_ip(host)]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise RuntimeError(f"Failed to resolve host '{host}': {e}") from e

    if not infos:
        raise RuntimeError(f"Host '{host}' resolved to no addresses.")

    validated_ips: List[str] = []
    for info in infos:
        ip_str = _check_ip(info[4][0])
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)
    return validated_ips


def fetch_url(url: str, max_chars: int = 8000) -> Dict[str, Any]:
    """
    Fetches a web page and returns clean markdown-ish content.

    Returns {"url", "title", "content"}. Content is main-text heuristics:
    scripts/styles/nav/chrome stripped, tags removed, entities decoded,
    whitespace collapsed. Non-HTML content types return a short descriptor.

    Security: only http/https schemes targeting public (non-loopback,
    non-private, non-link-local, non-CGNAT) IPs are allowed, connections are
    pinned to validated IPs to prevent DNS rebinding TOCTOU, redirects are
    re-validated and re-pinned, and response bodies are capped at
    _MAX_FETCH_BYTES.
    """
    import http.client
    import socket
    import urllib.error
    import urllib.request

    pinned_ips: Dict[str, List[str]] = {}

    def _pin_url(target_url: str) -> None:
        ips = _validate_public_http_url(target_url)
        host = (urlparse(target_url).hostname or "").strip().strip("[]").lower()
        if host and ips:
            pinned_ips[host] = list(ips)

    _pin_url(url)

    def _pinned_create_connection(
        address,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
    ):
        host, port = address
        host_key = str(host).strip("[]").lower()
        ips = pinned_ips.get(host_key)
        if ips:
            last_err: Optional[OSError] = None
            for ip in ips:
                try:
                    return socket.create_connection((ip, port), timeout, source_address)
                except OSError as err:
                    last_err = err
            if last_err is not None:
                raise last_err
        return socket.create_connection(address, timeout, source_address)

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        _create_connection = staticmethod(_pinned_create_connection)

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        _create_connection = staticmethod(_pinned_create_connection)

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_PinnedHTTPSConnection, req, context=self._context)

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _pin_url(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    ssl_context = _build_ssl_context()
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(context=ssl_context),
    )
    max_chars = max(200, min(int(max_chars), _MAX_FETCH_CHARS))
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with opener.open(req, timeout=_FETCH_TIMEOUT_S) as resp:
            content_type = resp.headers.get_content_type()
            charset = resp.headers.get_content_charset() or "utf-8"
            final_url = resp.geturl()
            raw = resp.read(_MAX_FETCH_BYTES + 1)
            if len(raw) > _MAX_FETCH_BYTES:
                raise RuntimeError(
                    f"Response exceeded maximum allowed size ({_MAX_FETCH_BYTES} bytes) for {url[:120]}"
                )
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} fetching {url}") from e

    if content_type == "application/pdf":
        return {"url": final_url, "title": "", "content": f"[PDF document ({len(raw)} bytes)]"}
    if not content_type.startswith("text/") and content_type != "application/xhtml+xml":
        return {"url": final_url, "title": "", "content": f"[Non-HTML content: {content_type}, {len(raw)} bytes]"}

    html = raw.decode(charset, errors="replace")
    title_m = _TITLE_RE.search(html)
    title = re.sub(r"<[^>]+>", "", title_m.group(1)).strip() if title_m else ""
    content = _html_to_text(html)

    truncated = False
    if len(content) > max_chars:
        content = content[:max_chars]
        truncated = True

    return {
        "url": final_url,
        "title": title,
        "content": content + ("\n\n[...truncated...]" if truncated else ""),
    }


def _html_to_text(html: str) -> str:
    """Strips non-content chrome and tags; collapses whitespace."""
    text = html
    for tag in _STRIP_TAGS:
        text = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}>", " ", text, flags=re.S | re.I)
    # Drop comments and the head block entirely.
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<head\b[^>]*>.*?</head>", " ", text, flags=re.S | re.I)
    # Keep link targets visible in markdown-ish form.
    text = re.sub(
        r'<a\s[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"{re.sub(r'<[^>]+>', '', m.group(2)).strip()} ([{m.group(1)}])",
        text,
        flags=re.S | re.I,
    )
    # Headings become markdown headings.
    for level in range(1, 4):
        text = re.sub(
            rf"<h{level}\b[^>]*>(.*?)</h{level}>",
            lambda m, lvl=level: "\n" + "#" * lvl + " " + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "\n",
            text,
            flags=re.S | re.I,
        )
    # Block-level breaks become newlines.
    text = re.sub(r"</?(?:p|div|br|li|tr|table|ul|ol|section|article)\b[^>]*>", "\n", text, flags=re.I)
    # Remove every remaining tag.
    text = re.sub(r"<[^>]+>", " ", text)
    # Decode common entities.
    for ent, ch in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'),
                    ("&#39;", "'"), ("&nbsp;", " "), ("&#160;", " "), ("&mdash;", "-")):
        text = text.replace(ent, ch)

    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    out: List[str] = []
    blank = 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        elif out and blank == 0:
            out.append("")
            blank += 1
    return "\n".join(out).strip()
