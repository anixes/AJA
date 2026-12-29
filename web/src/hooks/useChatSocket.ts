import { useCallback, useEffect, useRef, useState } from 'react';
import { probeAuth } from '../api';
import type { AgentMode, ServerWsEvent, SocketStatus, UploadedAttachment } from '../types';

const PING_INTERVAL_MS = 30_000;
const BASE_BACKOFF_MS = 1_000;
const MAX_BACKOFF_MS = 15_000;

export interface UseChatSocketOptions {
  enabled: boolean;
  sessionId: string | null;
  onEvent: (event: ServerWsEvent) => void;
  onAuthRequired: () => void;
}

export function useChatSocket({
  enabled,
  sessionId,
  onEvent,
  onAuthRequired,
}: UseChatSocketOptions) {
  const [status, setStatus] = useState<SocketStatus>('idle');
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const pingTimerRef = useRef<number | null>(null);
  const backoffRef = useRef(BASE_BACKOFF_MS);
  const haltedRef = useRef(false);
  const unmountedRef = useRef(false);
  const onEventRef = useRef(onEvent);
  const onAuthRequiredRef = useRef(onAuthRequired);
  const sessionIdRef = useRef(sessionId);

  onEventRef.current = onEvent;
  onAuthRequiredRef.current = onAuthRequired;
  sessionIdRef.current = sessionId;

  const clearTimers = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    if (pingTimerRef.current !== null) {
      window.clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
  }, []);

  const connect = useCallback(() => {
    if (unmountedRef.current || haltedRef.current || !enabled) return;

    clearTimers();
    if (wsRef.current) {
      wsRef.current.onclose = null;
      wsRef.current.close();
      wsRef.current = null;
    }

    setStatus((prev) => (prev === 'idle' ? 'connecting' : 'reconnecting'));

    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const query = sessionIdRef.current
      ? `?session_id=${encodeURIComponent(sessionIdRef.current)}`
      : '';
    // Strictly NO ?token= in WebSocket URL — relies on HttpOnly session cookie / CF Access.
    const url = `${proto}//${window.location.host}/api/v1/chat/ws${query}`;
    const socket = new WebSocket(url);
    wsRef.current = socket;

    socket.onopen = () => {
      if (wsRef.current !== socket) return;
      backoffRef.current = BASE_BACKOFF_MS;
      setStatus('connected');
      pingTimerRef.current = window.setInterval(() => {
        if (socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: 'ping' }));
        }
      }, PING_INTERVAL_MS);
    };

    socket.onmessage = (ev) => {
      if (wsRef.current !== socket) return;
      try {
        const data = JSON.parse(String(ev.data)) as ServerWsEvent;
        if (data.type === 'ping') {
          if (socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify({ type: 'pong', ts: data.ts }));
          }
          return;
        }
        if (data.type === 'pong') return;
        onEventRef.current(data);
      } catch {
        // Ignore malformed frame.
      }
    };

    socket.onclose = async (closeEv) => {
      if (wsRef.current !== socket) return;
      wsRef.current = null;
      clearTimers();

      if (unmountedRef.current || haltedRef.current || !enabled) {
        setStatus('disconnected');
        return;
      }

      if (closeEv.code === 4401 || closeEv.code === 1008) {
        haltedRef.current = true;
        setStatus('auth_required');
        onAuthRequiredRef.current();
        return;
      }

      // Circuit breaker: probe /api/v1/auth-ping before scheduling reconnect.
      const authState = await probeAuth();
      if (unmountedRef.current || haltedRef.current || !enabled) return;
      if (authState === 'unauth') {
        haltedRef.current = true;
        setStatus('auth_required');
        onAuthRequiredRef.current();
        return;
      }

      setStatus('reconnecting');
      const delay = backoffRef.current;
      backoffRef.current = Math.min(MAX_BACKOFF_MS, Math.round(backoffRef.current * 1.6));
      reconnectTimerRef.current = window.setTimeout(() => {
        connect();
      }, delay);
    };

    socket.onerror = () => {
      // onclose handles cleanup and circuit-breaker probe.
    };
  }, [clearTimers, enabled]);

  useEffect(() => {
    unmountedRef.current = false;
    if (!enabled) {
      haltedRef.current = false;
      clearTimers();
      if (wsRef.current) {
        wsRef.current.onclose = null;
        wsRef.current.close();
        wsRef.current = null;
      }
      setStatus('idle');
      return;
    }
    haltedRef.current = false;
    connect();
    return () => {
      unmountedRef.current = true;
      clearTimers();
      if (wsRef.current) {
        wsRef.current.onclose = null;
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [enabled, connect, clearTimers]);

  // Reconnect promptly when switching back from background / Wi-Fi <-> 5G.
  useEffect(() => {
    if (!enabled) return;
    const handleOnline = () => {
      if (!haltedRef.current && (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN)) {
        backoffRef.current = BASE_BACKOFF_MS;
        connect();
      }
    };
    const handleVisible = () => {
      if (document.visibilityState === 'visible') {
        handleOnline();
      }
    };
    window.addEventListener('online', handleOnline);
    document.addEventListener('visibilitychange', handleVisible);
    return () => {
      window.removeEventListener('online', handleOnline);
      document.removeEventListener('visibilitychange', handleVisible);
    };
  }, [enabled, connect]);

  const sendMessage = useCallback(
    (payload: {
      text: string;
      sessionId: string;
      mode: AgentMode;
      attachments: UploadedAttachment[];
    }): boolean => {
      const ws = wsRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) return false;
      ws.send(
        JSON.stringify({
          type: 'message',
          text: payload.text,
          session_id: payload.sessionId,
          mode: payload.mode,
          attachments: payload.attachments.map((a) => ({
            id: a.id,
            kind: a.kind,
            name: a.name,
            mime: a.mime,
            url: a.url,
          })),
        }),
      );
      return true;
    },
    [],
  );

  const sendCancel = useCallback((): boolean => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify({ type: 'cancel' }));
    return true;
  }, []);

  const sendSwitchSession = useCallback((nextSessionId: string): void => {
    sessionIdRef.current = nextSessionId;
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'switch_session', session_id: nextSessionId }));
    }
  }, []);

  const reconnectNow = useCallback(() => {
    haltedRef.current = false;
    backoffRef.current = BASE_BACKOFF_MS;
    connect();
  }, [connect]);

  return {
    status,
    sendMessage,
    sendCancel,
    sendSwitchSession,
    reconnectNow,
  };
}
