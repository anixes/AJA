"""
Unit tests for web research tools (search_web / fetch_url).
All network access is mocked; live smokes are tagged and skipped by default.
"""

import json
import socket
from unittest.mock import MagicMock, patch

import pytest

from aja.tools import web


_FAKE_PUBLIC_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


class TestSearchWeb:
    def _mock_urlopen(self, html: str, charset="utf-8"):
        import email.message

        headers = email.message.Message()
        headers["Content-Type"] = f"text/html; charset={charset}"
        ctx = type("R", (), {})()
        ctx.headers = headers
        ctx.get_content_charset = lambda: charset
        ctx.read = lambda: html.encode()
        cm = type("CM", (), {"__enter__": lambda s: ctx, "__exit__": lambda s, *a: False})()
        return cm

    def test_ddg_scrape_parses_results(self):
        html = """
        <div class="result">
        <a rel="nofollow" class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">Result <b>One</b></a>
        <a class="result__snippet">First snippet</a>
        <a rel="nofollow" class="result__a" href="https://example.com/b">Result Two</a>
        <a class="result__snippet">Second snippet</a>
        </div>"""
        with patch("urllib.request.urlopen", return_value=self._mock_urlopen(html)):
            results = web.search_web("test query", max_results=5)
        assert len(results) == 2
        assert results[0]["url"] == "https://example.com/a"
        assert results[0]["title"] == "Result One"
        assert results[0]["snippet"] == "First snippet"
        assert results[1]["url"] == "https://example.com/b"

    def test_serper_key_routes_to_serper(self, monkeypatch):
        monkeypatch.setenv("SERPER_API_KEY", "k")
        payload = {"organic": [{"title": "T", "link": "https://x", "snippet": "S"}]}
        with patch("urllib.request.urlopen") as ur:
            ur.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            ur.return_value.__enter__.return_value.status = 200
            results = web.search_web("q")
        assert results == [{"title": "T", "url": "https://x", "snippet": "S"}]

    def test_provider_failure_falls_back_to_ddg(self, monkeypatch):
        monkeypatch.setenv("SERPER_API_KEY", "k")
        with patch("aja.tools.web._search_serper", side_effect=RuntimeError("boom")):
            with patch("urllib.request.urlopen", return_value=self._mock_urlopen("")):
                results = web.search_web("q")
        assert results == []

    def test_max_results_clamped(self):
        with patch.object(web, "_search_duckduckgo") as ddg:
            web.search_web("q", max_results=99)
            assert ddg.call_args[0][1] == 10


class TestFetchUrl:
    def _serve(self, body, content_type="text/html"):
        import email.message

        headers = email.message.Message()
        headers["Content-Type"] = content_type
        raw = body if isinstance(body, bytes) else body.encode()
        ctx = type("R", (), {})()
        ctx.headers = headers
        ctx.get_content_charset = lambda: "utf-8"
        ctx.geturl = lambda: url
        ctx.read = lambda n=-1: raw if n is None or n < 0 else raw[:n]
        cm = type("CM", (), {"__enter__": lambda s: ctx, "__exit__": lambda s, *a: False})()
        return cm

    def _mock_opener(self, cm):
        opener = MagicMock()
        opener.open.return_value = cm
        return opener

    def test_fetch_extracts_markdownish_content(self):
        global url
        url = "https://example.com/article"
        html = """<html><head><title>My Article</title><style>x{}</style></head>
        <body><nav>menu junk</nav><h1>Hello</h1><p>World <a href="https://lnk">link text</a></p>
        <script>alert(1)</script></body></html>"""
        with (
            patch("socket.getaddrinfo", return_value=_FAKE_PUBLIC_DNS),
            patch("urllib.request.build_opener", return_value=self._mock_opener(self._serve(html))),
        ):
            data = web.fetch_url(url)
        assert data["title"] == "My Article"
        assert "# Hello" in data["content"]
        assert "World" in data["content"]
        assert "alert(1)" not in data["content"]
        assert "menu junk" not in data["content"]

    def test_non_html_returns_descriptor(self):
        global url
        url = "https://example.com/file.zip"
        with (
            patch("socket.getaddrinfo", return_value=_FAKE_PUBLIC_DNS),
            patch("urllib.request.build_opener", return_value=self._mock_opener(self._serve(b"MZ", "application/zip"))),
        ):
            data = web.fetch_url(url)
        assert "Non-HTML" in data["content"]

    def test_truncation_marker(self):
        global url
        url = "https://example.com/big"
        big = "<html><head></head><body>" + ("word " * 5000) + "</body></html>"
        with (
            patch("socket.getaddrinfo", return_value=_FAKE_PUBLIC_DNS),
            patch("urllib.request.build_opener", return_value=self._mock_opener(self._serve(big))),
        ):
            data = web.fetch_url(url, max_chars=1000)
        assert len(data["content"]) < 1200
        assert "truncated" in data["content"]

    def test_blocks_cgnat_100_64_range(self):
        with pytest.raises(RuntimeError, match="SSRF"):
            web._validate_public_http_url("http://100.64.0.1/internal")

        rebind_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.127.255.254", 80))]
        with (
            patch("socket.getaddrinfo", return_value=rebind_dns),
            pytest.raises(RuntimeError, match="SSRF"),
        ):
            web._validate_public_http_url("http://cgnat.example/internal")

        with pytest.raises(RuntimeError, match="SSRF"):
            web._validate_public_http_url("http://[64:ff9b::127.0.0.1]/internal")

    def test_fetch_url_pins_validated_ip_preventing_dns_rebinding(self):
        """Even if DNS changes after validation, fetch_url connects to the validated IP."""
        dns_calls = {"n": 0}
        connected_addresses = []

        def fake_getaddrinfo(host, port, type=0):
            dns_calls["n"] += 1
            ip = "93.184.216.34" if dns_calls["n"] == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        class _FakeConn:
            def __init__(self, host, port=None, **kw):
                self.host = host
                self.port = port or 80
                self.timeout = kw.get("timeout")
                self.source_address = kw.get("source_address")

            def trigger(self):
                return self._create_connection((self.host, self.port), self.timeout, self.source_address)

        def fake_create_connection(address, timeout=None, source_address=None):
            connected_addresses.append(address)
            return MagicMock()

        def fake_build_opener(*handlers):
            http_handler = next(h for h in handlers if h.__class__.__name__ == "_PinnedHTTPHandler")

            def fake_open(req, timeout=None):
                captured_cls = {}

                def capture_do_open(conn_cls, _req, **kw):
                    captured_cls["cls"] = conn_cls

                http_handler.do_open = capture_do_open
                http_handler.http_open(req)
                conn_cls = captured_cls["cls"]
                conn_cls._create_connection(("rebind.example", 80), timeout, None)
                return self._serve("<html><title>Pinned</title><body>ok</body></html>")

            opener = MagicMock()
            opener.open.side_effect = fake_open
            return opener

        global url
        url = "http://rebind.example/page"
        with (
            patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
            patch("socket.create_connection", side_effect=fake_create_connection),
            patch("urllib.request.build_opener", side_effect=fake_build_opener),
        ):
            data = web.fetch_url(url)

        assert data["title"] == "Pinned"
        assert dns_calls["n"] == 1
        assert connected_addresses == [("93.184.216.34", 80)]

    def test_build_ssl_context_loads_certifi_and_verifies(self):
        import ssl

        fake_ctx = MagicMock(spec=ssl.SSLContext)
        fake_ctx.verify_mode = ssl.CERT_REQUIRED
        fake_ctx.check_hostname = True
        fake_certifi = MagicMock()
        fake_certifi.where.return_value = "/fake/cacert.pem"

        with (
            patch("ssl.create_default_context", return_value=fake_ctx),
            patch.dict("sys.modules", {"certifi": fake_certifi}),
        ):
            ctx = web._build_ssl_context()

        assert ctx is fake_ctx
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True
        fake_ctx.load_verify_locations.assert_called_once_with(cafile="/fake/cacert.pem")

    def test_build_ssl_context_falls_back_without_certifi(self):
        import builtins
        import ssl

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "certifi":
                raise ImportError("no certifi")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=fake_import):
            ctx = web._build_ssl_context()

        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True

    def test_fetch_url_passes_verifying_ssl_context_to_https_handler(self):
        import ssl

        captured_ctx = {}

        def fake_build_opener(*handlers):
            https_handler = next(h for h in handlers if h.__class__.__name__ == "_PinnedHTTPSHandler")
            captured_ctx["ctx"] = https_handler._context
            return self._mock_opener(self._serve("<html><title>TLS</title><body>ok</body></html>"))

        target_url = "https://example.com/"
        with (
            patch("socket.getaddrinfo", return_value=_FAKE_PUBLIC_DNS),
            patch("urllib.request.build_opener", side_effect=fake_build_opener),
        ):
            data = web.fetch_url(target_url)

        assert data["title"] == "TLS"
        assert isinstance(captured_ctx["ctx"], ssl.SSLContext)
        assert captured_ctx["ctx"].verify_mode == ssl.CERT_REQUIRED
        assert captured_ctx["ctx"].check_hostname is True

    def test_fetch_url_redirect_re_pins_and_keeps_verifying_ssl_context(self):
        import io
        import ssl
        import urllib.request

        captured = {}

        def fake_build_opener(*handlers):
            redirect_handler = next(h for h in handlers if h.__class__.__name__ == "_SafeRedirectHandler")
            https_handler = next(h for h in handlers if h.__class__.__name__ == "_PinnedHTTPSHandler")
            captured["ctx"] = https_handler._context

            class _FakeOpener:
                def open(self_inner, req, timeout=None):
                    # Simulate an http:// -> https:// cross-host redirect.
                    redirected = redirect_handler.redirect_request(
                        req,
                        io.BytesIO(),
                        302,
                        "Found",
                        {"Location": "https://redirect.example.org/page"},
                        "https://redirect.example.org/page",
                    )
                    captured["redirected_url"] = redirected.full_url
                    return _FakeResp()

            class _FakeResp:
                headers = MagicMock(
                    get_content_type=lambda: "text/html",
                    get_content_charset=lambda: "utf-8",
                )

                def __enter__(self_r):
                    return self_r

                def __exit__(self_r, *a):
                    return False

                def geturl(self_r):
                    return "https://redirect.example.org/page"

                def read(self_r, n=-1):
                    return b"<html><title>Redirected</title><body>ok</body></html>"

            return _FakeOpener()

        dns_hosts = []

        def fake_getaddrinfo(host, *args, **kwargs):
            dns_hosts.append(host)
            return _FAKE_PUBLIC_DNS

        with (
            patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
            patch("urllib.request.build_opener", side_effect=fake_build_opener),
        ):
            data = web.fetch_url("http://example.com/")

        assert data["title"] == "Redirected"
        assert data["url"] == "https://redirect.example.org/page"
        assert captured["redirected_url"] == "https://redirect.example.org/page"
        assert dns_hosts == ["example.com", "redirect.example.org"]
        assert isinstance(captured["ctx"], ssl.SSLContext)
        assert captured["ctx"].verify_mode == ssl.CERT_REQUIRED
        assert captured["ctx"].check_hostname is True

    def test_search_brave_imports_urllib_parse_and_uses_verifying_ssl_context(self, monkeypatch):
        import json
        import ssl

        monkeypatch.setenv("BRAVE_API_KEY", "test-key")
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"web": {"results": [{"title": "R", "url": "https://r.example", "description": "d"}]}}
                ).encode("utf-8")

        def fake_urlopen(req, timeout=None, context=None):
            captured["url"] = req.full_url
            captured["context"] = context
            return _Resp()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            results = web._search_brave("hello world", 3)

        assert results == [{"title": "R", "url": "https://r.example", "snippet": "d"}]
        assert "q=hello%20world" in captured["url"]
        assert isinstance(captured["context"], ssl.SSLContext)
        assert captured["context"].verify_mode == ssl.CERT_REQUIRED
        assert captured["context"].check_hostname is True


@pytest.mark.live_web
def test_live_search_smoke():
    """Tagged live test: run with -m live_web."""
    results = web.search_web("python asyncio tutorial", max_results=3)
    assert len(results) >= 1
    assert all(r.get("url") for r in results)


@pytest.mark.live_web
def test_live_fetch_smoke():
    data = web.fetch_url("https://example.com")
    assert "Example Domain" in (data["title"] + data["content"])
