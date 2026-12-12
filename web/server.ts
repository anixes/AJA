import cors from 'cors';
import dotenv from 'dotenv';
import express, { Request, Response } from 'express';
import http from 'http';
import path from 'path';
import { Readable } from 'stream';
import { fileURLToPath } from 'url';
import { WebSocket, WebSocketServer } from 'ws';

dotenv.config();

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const BRIDGE_URL = (process.env.AJA_BRIDGE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const BRIDGE_WS_URL = BRIDGE_URL.replace(/^http/i, 'ws');
const PORT = Number(process.env.PORT) || 3000;

const HOP_BY_HOP_HEADERS = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailers',
  'transfer-encoding',
  'upgrade',
  'host',
  'content-length',
]);

const app = express();
const server = http.createServer(app);

app.use(cors());
app.use(express.raw({ type: '*/*', limit: '25mb' }));
app.use(express.static(path.join(__dirname, 'public')));

app.use(async (req: Request, res: Response) => {
  const targetUrl = `${BRIDGE_URL}${req.originalUrl}`;
  const headers: Record<string, string> = {};

  for (const [key, value] of Object.entries(req.headers)) {
    if (HOP_BY_HOP_HEADERS.has(key.toLowerCase()) || value === undefined) continue;
    headers[key] = Array.isArray(value) ? value.join(', ') : value;
  }

  const hasBody = !['GET', 'HEAD'].includes(req.method.toUpperCase()) && Buffer.isBuffer(req.body) && req.body.length > 0;

  try {
    const upstream = await fetch(targetUrl, {
      method: req.method,
      headers,
      body: hasBody ? new Uint8Array(req.body) : undefined,
    });

    res.status(upstream.status);
    upstream.headers.forEach((value, key) => {
      if (!HOP_BY_HOP_HEADERS.has(key.toLowerCase())) {
        res.setHeader(key, value);
      }
    });

    if (upstream.body) {
      Readable.fromWeb(upstream.body as unknown as import('stream/web').ReadableStream).pipe(res);
    } else {
      res.end();
    }
  } catch (err) {
    const detail = err instanceof Error ? err.message : String(err);
    res.status(502).json({
      error: 'AJA Python bridge unavailable',
      bridge_url: BRIDGE_URL,
      detail,
    });
  }
});

const wss = new WebSocketServer({ server });
wss.on('connection', (clientWs: WebSocket, req: http.IncomingMessage) => {
  const targetWsUrl = `${BRIDGE_WS_URL}${req.url || '/'}`;
  const upstreamWs = new WebSocket(targetWsUrl);
  const pendingMessages: Array<{ data: WebSocket.RawData; isBinary: boolean }> = [];

  upstreamWs.on('open', () => {
    for (const msg of pendingMessages.splice(0)) {
      upstreamWs.send(msg.data, { binary: msg.isBinary });
    }
  });

  clientWs.on('message', (data, isBinary) => {
    if (upstreamWs.readyState === WebSocket.OPEN) {
      upstreamWs.send(data, { binary: isBinary });
    } else if (upstreamWs.readyState === WebSocket.CONNECTING) {
      pendingMessages.push({ data, isBinary });
    }
  });

  upstreamWs.on('message', (data, isBinary) => {
    if (clientWs.readyState === WebSocket.OPEN) {
      clientWs.send(data, { binary: isBinary });
    }
  });

  const closeBoth = () => {
    if (clientWs.readyState === WebSocket.OPEN || clientWs.readyState === WebSocket.CONNECTING) {
      clientWs.close();
    }
    if (upstreamWs.readyState === WebSocket.OPEN || upstreamWs.readyState === WebSocket.CONNECTING) {
      upstreamWs.close();
    }
  };

  clientWs.on('close', closeBoth);
  clientWs.on('error', closeBoth);
  upstreamWs.on('close', closeBoth);
  upstreamWs.on('error', closeBoth);
});

server.listen(PORT, '0.0.0.0', () => {
  console.log(`AJA Web Proxy listening on http://0.0.0.0:${PORT} -> ${BRIDGE_URL}`);
});
