"""Hermetic integration tests for web/server.ts HTTP, SSE, and WebSocket proxying."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import aiohttp
import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

WEB_DIR = Path(__file__).resolve().parents[4] / "web"
TSX_CLI = WEB_DIR / "node_modules" / "tsx" / "dist" / "cli.mjs"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_upstream_app() -> FastAPI:
    app = FastAPI()
    app.state.sse_aborted = threading.Event()

    @app.get("/api/health")
    async def health(request: Request):
        return {
            "status": "ok",
            "q": request.query_params.get("q"),
            "auth": request.headers.get("authorization"),
        }

    @app.get("/events")
    async def events():
        async def gen():
            yield "data: hello-1\n\n"
            await asyncio.sleep(0.02)
            yield "data: hello-2\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/events/stream")
    async def events_stream(request: Request):
        async def gen():
            try:
                yield "data: first\n\n"
                for _ in range(200):
                    if await request.is_disconnected():
                        app.state.sse_aborted.set()
                        return
                    await asyncio.sleep(0.05)
                    yield "data: tick\n\n"
            except asyncio.CancelledError:
                app.state.sse_aborted.set()
                raise

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.websocket("/ws/mobile")
    async def ws_mobile(websocket: WebSocket):
        await websocket.accept()
        auth_hdr = websocket.headers.get("authorization", "")
        try:
            msg = await websocket.receive_text()
            await websocket.send_text(f"echo:{msg}|auth:{auth_hdr}")
        except WebSocketDisconnect:
            pass

    return app


def _wait_tcp(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise RuntimeError(f"Port {port} did not open within {timeout}s")


@pytest.fixture()
def proxy_env():
    node = shutil.which("node")
    if not node or not TSX_CLI.exists():
        pytest.skip("Node.js or web/node_modules/tsx is not installed")

    upstream_port = _free_port()
    proxy_port = _free_port()

    uv_app = _build_upstream_app()
    uv_config = uvicorn.Config(
        uv_app,
        host="127.0.0.1",
        port=upstream_port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    uv_thread = threading.Thread(target=server.run, daemon=True)
    uv_thread.start()
    _wait_tcp(upstream_port, timeout=10.0)

    env = os.environ.copy()
    env["PORT"] = str(proxy_port)
    env["AJA_BRIDGE_URL"] = f"http://127.0.0.1:{upstream_port}"

    proc = subprocess.Popen(
        [node, str(TSX_CLI), "server.ts"],
        cwd=str(WEB_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_tcp(proxy_port, timeout=15.0)
        yield {
            "proxy_url": f"http://127.0.0.1:{proxy_port}",
            "proxy_ws": f"ws://127.0.0.1:{proxy_port}",
            "upstream_app": uv_app,
            "upstream_server": server,
            "uv_thread": uv_thread,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        server.should_exit = True
        uv_thread.join(timeout=5)


def test_web_proxy_static_rest_sse_ws_and_502(proxy_env):
    proxy_url = proxy_env["proxy_url"]
    proxy_ws = proxy_env["proxy_ws"]

    async def exercise():
        async with aiohttp.ClientSession() as session:
            # 1. Static asset serving + Wave 3 hardening assertions
            async with session.get(f"{proxy_url}/") as resp:
                assert resp.status == 200
                html = await resp.text()
                assert "AJA" in html
                assert "window.location.hash" in html
                assert "new URLSearchParams(window.location.search)" not in html
                assert "#token=<token>" in html
                assert "?token=<token>" not in html
                assert not re.search(
                    r"""(?<=[\s"'<])on[a-z]+\s*=\s*["'`]""",
                    html,
                    re.IGNORECASE,
                )
                assert "encodeURIComponent(taskId)" in html
                for dead in ("/htn/plans", "/hitl/", "/api/chat", "'/models'", '"/models"'):
                    assert dead not in html

            # 2. Proxied REST + query string + header forwarding
            async with session.get(
                f"{proxy_url}/api/health?q=ping",
                headers={"Authorization": "Bearer secret-token"},
            ) as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data == {"status": "ok", "q": "ping", "auth": "Bearer secret-token"}

            # 3. SSE chunk streaming
            async with session.get(f"{proxy_url}/events") as resp:
                assert resp.status == 200
                assert "text/event-stream" in resp.headers.get("content-type", "")
                body = await resp.text()
                assert "data: hello-1" in body
                assert "data: hello-2" in body

            # 4. Early SSE client disconnect aborts upstream stream promptly
            async with session.get(f"{proxy_url}/events/stream") as resp:
                assert resp.status == 200
                chunk = await resp.content.readuntil(b"\n\n")
                assert b"data: first" in chunk
            # Connection closed on context exit; wait briefly for upstream abort propagation
            deadline = time.monotonic() + 3.0
            while not proxy_env["upstream_app"].state.sse_aborted.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert proxy_env["upstream_app"].state.sse_aborted.is_set()

            # 5. Bidirectional WebSocket relay + authorization header forwarding
            async with session.ws_connect(
                f"{proxy_ws}/ws/mobile",
                headers={"Authorization": "Bearer ws-secret"},
            ) as ws:
                await ws.send_str("hi-aja")
                reply = await ws.receive_str(timeout=5.0)
                assert reply == "echo:hi-aja|auth:Bearer ws-secret"

            # 5b. Cross-origin WebSocket upgrade must be rejected
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                async with session.ws_connect(
                    f"{proxy_ws}/ws/mobile",
                    headers={"Origin": "https://evil.example"},
                ):
                    pass
            assert exc_info.value.status in (401, 403)

            # 6. Stop upstream bridge -> expect 502 JSON from proxy
            proxy_env["upstream_server"].should_exit = True
            proxy_env["uv_thread"].join(timeout=5)
            async with session.get(f"{proxy_url}/api/health") as resp:
                assert resp.status == 502
                err = await resp.json()
                assert err["error"] == "AJA Python bridge unavailable"

    asyncio.run(exercise())


def test_web_proxy_ws_pending_queue_overflow_closes():
    """Verify server.ts closes connecting WebSockets with 1013 (count cap) and 1009 (byte cap)."""
    node = shutil.which("node")
    if not node or not TSX_CLI.exists():
        pytest.skip("Node.js or web/node_modules/tsx is not installed")

    # Blackhole TCP listener accepts connections without replying to WS Upgrade,
    # keeping proxy's upstreamWs in CONNECTING state deterministically.
    stall_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    stall_sock.bind(("127.0.0.1", 0))
    stall_sock.listen(8)
    stall_port = int(stall_sock.getsockname()[1])
    stop_event = threading.Event()
    accepted = []

    def _accept_loop():
        stall_sock.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = stall_sock.accept()
                accepted.append(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    accept_thread = threading.Thread(target=_accept_loop, daemon=True)
    accept_thread.start()

    proxy_port = _free_port()
    env = os.environ.copy()
    env["PORT"] = str(proxy_port)
    env["AJA_BRIDGE_URL"] = f"http://127.0.0.1:{stall_port}"

    proc = subprocess.Popen(
        [node, str(TSX_CLI), "server.ts"],
        cwd=str(WEB_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_tcp(proxy_port, timeout=15.0)

        async def exercise():
            proxy_ws = f"ws://127.0.0.1:{proxy_port}/ws/mobile"
            async with aiohttp.ClientSession() as session:
                # 1. Message count overflow (> 64 queued messages) -> close 1013
                async with session.ws_connect(proxy_ws) as ws:
                    for i in range(65):
                        await ws.send_str(f"m{i}")
                    msg = await ws.receive(timeout=5.0)
                    assert msg.type == aiohttp.WSMsgType.CLOSE
                    assert msg.data == 1013

                # 2. Byte overflow (> 1 MiB queued payload) -> close 1009
                async with session.ws_connect(proxy_ws) as ws:
                    await ws.send_bytes(b"x" * (1024 * 1024 + 1))
                    msg = await ws.receive(timeout=5.0)
                    assert msg.type == aiohttp.WSMsgType.CLOSE
                    assert msg.data == 1009

        asyncio.run(exercise())
    finally:
        stop_event.set()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        for conn in accepted:
            try:
                conn.close()
            except OSError:
                pass
        stall_sock.close()
        accept_thread.join(timeout=5)


def test_web_index_html_csp_and_action_wiring():
    """Verify web/public/index.html has zero inline handlers, dead routes, or broken wiring."""
    html_path = WEB_DIR / "public" / "index.html"
    html = html_path.read_text(encoding="utf-8")

    inline_hits = re.findall(
        r"""(?<=[\s"'<])on[a-z]+\s*=\s*["'`]""",
        html,
        flags=re.IGNORECASE,
    )
    assert not inline_hits, f"Found disallowed inline event handlers in index.html: {inline_hits}"

    for dead in ("/htn/plans", "/hitl/", "/api/chat", "'/models'", '"/models"', "`/models"):
        assert dead not in html, f"Found dead endpoint reference in index.html: {dead}"

    # Verify every fetchJSON(...) call targets a real route in bridge.py
    bridge_path = WEB_DIR.parent / "libs" / "aja-core" / "aja" / "api" / "bridge.py"
    bridge_src = bridge_path.read_text(encoding="utf-8")
    bridge_routes: dict[str, list[re.Pattern[str]]] = {"GET": [], "POST": []}
    for method, route in re.findall(r'@app\.(get|post)\(\s*"([^"]+)"', bridge_src):
        pattern = "^" + re.sub(r"\{[^}]+\}", "[^/]+", route) + "$"
        bridge_routes[method.upper()].append(re.compile(pattern))

    decisions = set(re.findall(r'data-decision="([^"]+)"', html))
    assert decisions == {"approve", "deny"}, f"Unexpected data-decision values: {decisions}"

    fetch_calls = re.findall(
        r"fetchJSON\(\s*(?:('/runtime/'\s*\+\s*action)|'([^']+)'|`([^`]+)`)(?:\s*,\s*\{([^}]*)\})?",
        html,
    )
    assert fetch_calls, "Expected fetchJSON calls in index.html"
    for runtime_expr, lit_path, tmpl_path, opts in fetch_calls:
        method_match = re.search(r"method:\s*'(GET|POST)'", opts or "")
        method = method_match.group(1) if method_match else "GET"
        if runtime_expr:
            candidates = [f"/runtime/{d}" for d in sorted(decisions)]
        elif tmpl_path:
            candidates = [re.sub(r"\$\{[^}]+\}", "sample-id", tmpl_path)]
        else:
            candidates = [lit_path]
        for candidate in candidates:
            assert any(p.match(candidate) for p in bridge_routes[method]), (
                f"fetchJSON {method} {candidate!r} does not match any route in bridge.py"
            )

    used_actions = set(re.findall(r'data-action="([^"]+)"', html))
    handled_actions = set(re.findall(r"action\s*===\s*'([^']+)'", html))
    assert used_actions, "Expected data-action bindings in index.html"
    missing = used_actions - handled_actions
    assert not missing, f"Unhandled data-action values in index.html: {sorted(missing)}"

    # Confirm JS listeners bind to existing DOM ids
    for element_id in ("priority-search",):
        assert f'id="{element_id}"' in html, f"Missing element id={element_id} referenced by event listeners"

    # Parse and syntax-check the inline script with Node.js (hermetic, no browser download)
    node = shutil.which("node")
    if node:
        match = re.search(r"<script>\s*(.*?)\s*</script>", html, flags=re.DOTALL)
        assert match, "Expected inline <script> block in index.html"
        script_src = match.group(1)
        check_js = (
            "const fs = require('node:fs');"
            "const vm = require('node:vm');"
            "const src = fs.readFileSync(0, 'utf8');"
            "new vm.Script(src, { filename: 'index.html' });"
            "const listeners = {};"
            "const elements = {};"
            "const consoleErrors = [];"
            "const fetchCalls = [];"
            "let nextFetchStatus = 200;"
            "const makeEl = (id) => ({ id, value: '', textContent: '', innerHTML: '', tagName: 'BUTTON',"
            "  className: '', style: {}, parentElement: null,"
            "  classList: { _s: new Set(), add(c){this._s.add(c);}, remove(c){this._s.delete(c);}, toggle(c, f){ if(f===undefined){this._s.has(c)?this._s.delete(c):this._s.add(c);} else if(f){this._s.add(c);} else {this._s.delete(c);} }, contains(c){return this._s.has(c);} },"
            "  addEventListener(t, fn){ (listeners[id+':'+t] ||= []).push(fn); },"
            "  getAttribute(k){ return this._attrs ? this._attrs[k] : null; },"
            "  querySelector(){ return null; }, focus(){}, scrollTop: 0, scrollHeight: 0, checked: false });"
            "['nav-overview','nav-workers','nav-mobile-overview','nav-mobile-workers','view-overview','view-workers',"
            " 'mission-modal','modal-objective','mission-objective','mission-feedback',"
            " 'new-task-form','task-title','task-priority','task-due',"
            " 'pf-all','pf-top3','priority-search','stat-agents','stat-batons',"
            " 'stat-alerts','approval-box','priority-list','batons-list',"
            " 'workers-list','events-list','overview-events-list'].forEach(id => elements[id] = makeEl(id));"
            "const docListeners = {};"
            "class ElementStub { constructor(tag, attrs){ this.tagName = tag; this._attrs = attrs || {}; } closest(){ return this; } getAttribute(k){ return this._attrs[k] ?? null; } }"
            "const mockConsole = { log: console.log, warn: console.warn, error: (...a) => consoleErrors.push(a.join(' ')) };"
            "const flush = () => new Promise(r => setImmediate(r));"
            "const ctx = {"
            "  console: mockConsole, URLSearchParams, Element: ElementStub, Date, Number, String, Promise, Object, Array, JSON,"
            "  localStorage: { _m: {}, getItem(k){return this._m[k]??null;}, setItem(k,v){this._m[k]=String(v);} },"
            "  window: { location: { hash: '', pathname: '/', search: '' }, history: { replaceState(){} } },"
            "  document: { getElementById(id){ return elements[id] || null; }, addEventListener(t, fn){ (docListeners[t] ||= []).push(fn); } },"
            "  fetch: async (url, opts) => {"
            "    fetchCalls.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body });"
            "    if (nextFetchStatus === 401) return { ok: false, status: 401, statusText: 'Unauthorized', json: async () => ({}) };"
            "    if (url === '/swarm/run') return { ok: true, status: 200, json: async () => ({ ok: true, message: 'Mission delegated', worker_id: 'aja-coder-v1', brief_file: 'brief-123.json', definition_of_done: ['Tests pass'] }) };"
            "    if (url === '/workers/recommend') return { ok: true, status: 200, json: async () => ({ recommended: [], cautions: ['No active workers available'] }) };"
            "    return { ok: true, status: 200, json: async () => ({ active_agents: 2, baton_count: 1, safety_alerts: 0, workers: [], events: [], batons: [], top3: [{ task_id: 't1', title: 'Alpha task', priority_score: 90, urgency_tier: 'critical', decision_recommendation: 'DO NOW', urgency_pts: 35, stakeholder_pts: 25, consequence_pts: 20, intent_pts: 10 }], all_scored: [{ task_id: 't1', title: 'Alpha task', priority_score: 90, urgency_tier: 'critical', decision_recommendation: 'DO NOW', urgency_pts: 35, stakeholder_pts: 25, consequence_pts: 20, intent_pts: 10 }] }) };"
            "  },"
            "};"
            "process.on('unhandledRejection', (err) => { consoleErrors.push('unhandledRejection: ' + (err && err.stack || err)); });"
            "vm.runInNewContext(src, ctx, { filename: 'index.html' });"
            "(async () => {"
            "  await flush(); await flush();"
            "  if (!docListeners.click || !docListeners.click.length) throw new Error('missing click listener');"
            "  if (!listeners['priority-search:input']) throw new Error('missing priority-search input listener');"
            "  if (listeners['htn-plan-select:change']) throw new Error('unexpected htn-plan-select listener');"
            "  if (listeners['chat-input:input']) throw new Error('unexpected chat-input listener');"
            "  if (listeners['chat-form:submit']) throw new Error('unexpected chat-form listener');"
            "  const initialUrls = fetchCalls.map(c => c.url).sort();"
            "  const expectedInit = ['/priority/engine', '/runtime/batons', '/runtime/events', '/status', '/workers'];"
            "  if (JSON.stringify(initialUrls) !== JSON.stringify(expectedInit)) throw new Error('unexpected initial fetches: ' + JSON.stringify(initialUrls));"
            "  if (elements['stat-agents'].textContent !== 2) throw new Error('expected stat-agents updated');"
            "  let prevented = false;"
            "  docListeners.click[0]({ target: new ElementStub('A', {'data-action':'switch-view','data-view':'workers'}), preventDefault(){ prevented = true; } });"
            "  if (!prevented) throw new Error('expected preventDefault on anchor switch-view');"
            "  if (elements['view-workers'].classList.contains('hidden')) throw new Error('expected view-workers visible');"
            "  if (!elements['view-overview'].classList.contains('hidden')) throw new Error('expected view-overview hidden');"
            "  if (!elements['nav-mobile-workers'].className.includes('bg-slate-800')) throw new Error('expected mobile workers active');"
            "  if (!elements['nav-mobile-overview'].className.includes('bg-slate-900')) throw new Error('expected mobile overview inactive');"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'recommend-workers'}), preventDefault(){} });"
            "  await flush(); await flush();"
            "  if (!elements['mission-feedback'].innerHTML.includes('No active workers available')) throw new Error('expected empty recommend cautions rendered');"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'set-priority-filter','data-filter':'top3'}), preventDefault(){} });"
            "  if (!elements['pf-top3'].className.includes('bg-slate-800')) throw new Error('expected pf-top3 active');"
            "  listeners['priority-search:input'][0]({ target: { value: 'missing-id' } });"
            "  if (!elements['priority-list'].innerHTML.includes('No active tasks matching')) throw new Error('expected empty search state');"
            "  listeners['priority-search:input'][0]({ target: { value: 't1' } });"
            "  if (!elements['priority-list'].innerHTML.includes('Alpha task')) throw new Error('expected Alpha task match');"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'open-mission-modal'}), preventDefault(){} });"
            "  if (elements['mission-modal'].classList.contains('hidden')) throw new Error('expected mission-modal open');"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'close-mission-modal'}), preventDefault(){} });"
            "  if (!elements['mission-modal'].classList.contains('hidden')) throw new Error('expected mission-modal closed');"
            "  fetchCalls.length = 0;"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'open-mission-modal'}), preventDefault(){} });"
            "  elements['modal-objective'].value = 'Verify modal dispatch';"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'submit-modal-mission'}), preventDefault(){} });"
            "  await flush(); await flush();"
            "  const modalSwarm = fetchCalls.find(c => c.url === '/swarm/run');"
            "  if (!modalSwarm || modalSwarm.method !== 'POST') throw new Error('expected POST /swarm/run from modal');"
            "  if (fetchCalls.some(c => c.url.includes('/htn/plans'))) throw new Error('modal must not call /htn/plans');"
            "  if (JSON.parse(modalSwarm.body).dry_run !== undefined) throw new Error('must not send unsupported dry_run field');"
            "  if (JSON.parse(modalSwarm.body).worker_id !== undefined) throw new Error('must not hardcode worker_id in modal dispatch');"
            "  if (!elements['mission-modal'].classList.contains('hidden')) throw new Error('expected modal closed after submit');"
            "  if (elements['view-overview'].classList.contains('hidden')) throw new Error('expected switch back to overview after modal submit');"
            "  if (!elements['mission-feedback'].innerHTML.includes('brief-123.json')) throw new Error('expected brief_file feedback');"
            "  if (!elements['mission-feedback'].innerHTML.includes('aja-coder-v1')) throw new Error('expected worker_id feedback');"
            "  fetchCalls.length = 0;"
            "  elements['mission-objective'].value = 'Quick dispatch';"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'launch-swarm-mission'}), preventDefault(){} });"
            "  await flush(); await flush();"
            "  const quickSwarm = fetchCalls.find(c => c.url === '/swarm/run');"
            "  if (!quickSwarm || JSON.parse(quickSwarm.body).dry_run !== undefined) throw new Error('expected clean POST /swarm/run');"
            "  if (JSON.parse(quickSwarm.body).worker_id !== undefined) throw new Error('must not hardcode worker_id in quick dispatch');"
            "  fetchCalls.length = 0;"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'decide-approval','data-decision':'approve','data-approval-id':'appr-42'}), preventDefault(){} });"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'decide-approval','data-decision':'deny','data-approval-id':'appr-43'}), preventDefault(){} });"
            "  docListeners.click[0]({ target: new ElementStub('BUTTON', {'data-action':'decide-approval','data-decision':'approve'}), preventDefault(){} });"
            "  await flush(); await flush();"
            "  const approveWithId = fetchCalls.find(c => c.url === '/runtime/approve' && c.method === 'POST' && c.body);"
            "  if (!approveWithId || JSON.parse(approveWithId.body).id !== 'appr-42') throw new Error('expected POST /runtime/approve with id=appr-42');"
            "  const denyWithId = fetchCalls.find(c => c.url === '/runtime/deny' && c.method === 'POST' && c.body);"
            "  if (!denyWithId || JSON.parse(denyWithId.body).id !== 'appr-43') throw new Error('expected POST /runtime/deny with id=appr-43');"
            "  const approveNoId = fetchCalls.find(c => c.url === '/runtime/approve' && c.method === 'POST' && !c.body);"
            "  if (!approveNoId) throw new Error('expected zero-body fallback POST /runtime/approve when no id is present');"
            "  nextFetchStatus = 401;"
            "  let err401 = '';"
            "  try { await ctx.fetchJSON('/status'); } catch (e) { err401 = String(e.message || e); }"
            "  if (!err401.includes('#token=<token>')) throw new Error('expected #token=<token> in 401 message, got: ' + err401);"
            "  if (consoleErrors.length) throw new Error('unexpected console errors: ' + consoleErrors.join('; '));"
            "})().catch((err) => { console.error(err && err.stack || err); process.exitCode = 1; });"
        )
        proc = subprocess.run(
            [node, "-e", check_js],
            input=script_src,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"index.html DOM smoke check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_dashboard_backed_bridge_routes_against_memory(tmp_path, monkeypatch):
    """Regression test: kept web console endpoints work end-to-end against real AJAMemory."""
    from fastapi.testclient import TestClient

    import aja.api.bridge as bridge
    from aja.memory.secretary import AJAMemory

    monkeypatch.setenv("AJA_MOCK_EMBEDDINGS", "1")
    monkeypatch.setenv("AJA_API_TOKEN", "test-dashboard-token")
    monkeypatch.setattr(bridge, "API_TOKEN", "test-dashboard-token")
    monkeypatch.setattr(bridge._get_app_context(), "api_token", "test-dashboard-token")

    mem = AJAMemory(db_path=str(tmp_path / "lancedb"))
    monkeypatch.setattr(bridge, "get_aja_memory", lambda: mem)

    headers = {"Authorization": "Bearer test-dashboard-token"}
    client = TestClient(bridge.app, raise_server_exceptions=True)

    # 1. Seed defaults and verify worker recommender matches active workers
    seed = client.post("/workers/seed", headers=headers)
    assert seed.status_code == 200
    assert seed.json()["seeded"] == 2

    rec = client.post(
        "/workers/recommend",
        json={"objective": "Fix bug and add unit tests", "require_tests": True},
        headers=headers,
    )
    assert rec.status_code == 200
    rec_body = rec.json()
    assert rec_body["recommended"], f"Expected seeded active workers to match, got: {rec_body}"

    # 2. Priority engine & /memory/tasks filtering (including include_archived=False and ?status=pending)
    created = client.post(
        "/memory/tasks",
        json={"title": "Urgent recruiter follow-up", "priority": "urgent"},
        headers=headers,
    )
    assert created.status_code == 200
    task_id = created.json()["task"]["task_id"]

    engine = client.get("/priority/engine", headers=headers)
    assert engine.status_code == 200
    assert any(t["task_id"] == task_id for t in engine.json()["all_scored"])

    pending = client.get("/memory/tasks?status=pending", headers=headers)
    assert pending.status_code == 200
    assert any(t["task_id"] == task_id for t in pending.json()["tasks"])

    archived = client.post(f"/memory/tasks/{task_id}/archive", headers=headers)
    assert archived.status_code == 200

    default_list = client.get("/memory/tasks", headers=headers)
    assert default_list.status_code == 200
    assert all(t["task_id"] != task_id for t in default_list.json()["tasks"])

    with_archived = client.get("/memory/tasks?include_archived=true", headers=headers)
    assert with_archived.status_code == 200
    assert any(t["task_id"] == task_id for t in with_archived.json()["tasks"])

    # Archived rows must be excluded BEFORE applying limit, so active tasks
    # are not crowded out when archived tasks exceed `limit`.
    active_task = client.post(
        "/memory/tasks",
        json={"title": "Keep visible past archived limit", "priority": "normal"},
        headers=headers,
    )
    assert active_task.status_code == 200
    active_id = active_task.json()["task"]["task_id"]

    limited = client.get("/memory/tasks?limit=1", headers=headers)
    assert limited.status_code == 200
    limited_ids = [t["task_id"] for t in limited.json()["tasks"]]
    assert limited_ids == [active_id], f"Expected active task with limit=1, got: {limited_ids}"

    archived_only = client.get("/memory/tasks?status=archived", headers=headers)
    assert archived_only.status_code == 200
    assert archived_only.json()["tasks"] == []

    archived_included = client.get("/memory/tasks?status=archived&include_archived=true", headers=headers)
    assert archived_included.status_code == 200
    assert any(t["task_id"] == task_id for t in archived_included.json()["tasks"])
