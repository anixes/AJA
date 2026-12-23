"""Hermetic integration tests for web/server.ts HTTP, SSE, and WebSocket proxying."""

from __future__ import annotations

import asyncio
import os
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
                assert "onclick=\"prefillChatInput('${m.cmd}')\"" not in html
                assert 'data-action="prefill-slash"' in html
                assert "encodeURIComponent(taskId)" in html
                assert "encodeURIComponent(selectedPlanId)" in html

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
        for conn in accepted:
            try:
                conn.close()
            except OSError:
                pass
        stall_sock.close()
        accept_thread.join(timeout=5)
