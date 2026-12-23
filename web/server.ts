import cors from 'cors';
import dotenv from 'dotenv';
import express, { type Request, type Response } from 'express';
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
const HOST = process.env.HOST || '127.0.0.1';
const ALLOWED_ORIGINS = new Set(
  (process.env.AJA_ALLOWED_ORIGINS || `http://127.0.0.1:${PORT},http://localhost:${PORT}`)
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean),
);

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
  'content-encoding',
]);

const app = express();
const server = http.createServer(app);

app.use(
  cors({
    origin: (origin, callback) => {
      if (!origin || ALLOWED_ORIGINS.has(origin)) {
        callback(null, true);
      } else {
        callback(null, false);
      }
    },
  }),
);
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
  const controller = new AbortController();
  let upstreamStream: Readable | null = null;
  const abortUpstream = () => {
    if (!res.writableEnded) {
      controller.abort();
      if (upstreamStream && !upstreamStream.destroyed) {
        upstreamStream.destroy();
      }
    }
  };
  res.on('close', abortUpstream);

  try {
    const upstream = await fetch(targetUrl, {
      method: req.method,
      headers,
      body: hasBody ? new Uint8Array(req.body) : undefined,
      signal: controller.signal,
    });

    if (controller.signal.aborted || res.writableEnded) {
      res.off('close', abortUpstream);
      if (!res.writableEnded) {
        res.end();
      }
      return;
    }

    res.status(upstream.status);
    upstream.headers.forEach((value, key) => {
      if (!HOP_BY_HOP_HEADERS.has(key.toLowerCase())) {
        res.setHeader(key, value);
      }
    });

    if (upstream.body) {
      const stream = Readable.fromWeb(upstream.body as unknown as import('stream/web').ReadableStream);
      upstreamStream = stream;
      stream.on('error', () => {
        res.off('close', abortUpstream);
        if (!res.writableEnded) {
          res.end();
        }
      });
      stream.on('end', () => {
        res.off('close', abortUpstream);
      });
      stream.pipe(res);
    } else {
      res.off('close', abortUpstream);
      res.end();
    }
  } catch (err) {
    res.off('close', abortUpstream);
    if (controller.signal.aborted || res.headersSent || res.writableEnded) {
      if (!res.writableEnded) {
        res.end();
      }
      return;
    }
    const detail = err instanceof Error ? err.message : String(err);
    res.status(502).json({
      error: 'AJA Python bridge unavailable',
      bridge_url: BRIDGE_URL,
      detail,
    });
  }
});

const wss = new WebSocketServer({
  server,
  verifyClient: ({ origin }) => !origin || ALLOWED_ORIGINS.has(origin),
});
wss.on('connection', (clientWs: WebSocket, req: http.IncomingMessage) => {
  const targetWsUrl = `${BRIDGE_WS_URL}${req.url || '/'}`;
  const wsHeaders: Record<string, string> = {};
  for (const h of ['authorization', 'cookie']) {
    const val = req.headers[h];
    if (val !== undefined) {
      wsHeaders[h] = Array.isArray(val) ? val.join(', ') : val;
    }
  }
  const upstreamWs = new WebSocket(
    targetWsUrl,
    Object.keys(wsHeaders).length > 0 ? { headers: wsHeaders } : undefined,
  );
  const MAX_PENDING_WS_MESSAGES = 64;
  const MAX_PENDING_WS_BYTES = 1024 * 1024;
  const pendingMessages: Array<{ data: WebSocket.RawData; isBinary: boolean }> = [];
  let pendingBytes = 0;

  const rawDataByteLength = (data: WebSocket.RawData): number => {
    if (Array.isArray(data)) {
      return data.reduce((sum, buf) => sum + buf.byteLength, 0);
    }
    if (data instanceof ArrayBuffer) {
      return data.byteLength;
    }
    return data.byteLength;
  };

  upstreamWs.on('open', () => {
    pendingBytes = 0;
    for (const msg of pendingMessages.splice(0)) {
      upstreamWs.send(msg.data, { binary: msg.isBinary });
    }
  });

  clientWs.on('message', (data, isBinary) => {
    if (upstreamWs.readyState === WebSocket.OPEN) {
      upstreamWs.send(data, { binary: isBinary });
    } else if (upstreamWs.readyState === WebSocket.CONNECTING) {
      const msgBytes = rawDataByteLength(data);
      if (pendingBytes + msgBytes > MAX_PENDING_WS_BYTES) {
        pendingMessages.length = 0;
        pendingBytes = 0;
        clientWs.close(1009, 'Pending message buffer exceeded');
        upstreamWs.close();
        return;
      }
      if (pendingMessages.length >= MAX_PENDING_WS_MESSAGES) {
        pendingMessages.length = 0;
        pendingBytes = 0;
        clientWs.close(1013, 'Upstream connecting; too many queued messages');
        upstreamWs.close();
        return;
      }
      pendingMessages.push({ data, isBinary });
      pendingBytes += msgBytes;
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

server.listen(PORT, HOST, () => {
  console.log(`AJA Web Proxy listening on http://${HOST}:${PORT} -> ${BRIDGE_URL}`);
});
