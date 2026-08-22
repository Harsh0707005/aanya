'use client';

// Persistent WebSocket — live activity + task updates, no polling. Ported
// from client/app.js's connectWs/disconnectWs/heartbeat/backoff block.
//
// Callbacks are read from refs on every use so callers don't need to memoize
// them — matches the rest of this app's "don't fight React over stable
// identities" approach for effect-driven imperative logic.

import { useCallback, useEffect, useRef } from 'react';
import { getBaseUrl, getToken } from '@/lib/storage';
import type { WsEvent } from '@/lib/types';

const WS_PING_MS = 20000;
const WS_BACKOFF_START_MS = 500;
const WS_BACKOFF_CAP_MS = 15000;

export interface UseWebSocketOptions {
  onMessage: (event: WsEvent) => void;
  onOpen?: () => void;
  onClose?: () => void;
  onErrorState?: () => void;
}

export interface UseWebSocketHandle {
  connect: (opts?: { force?: boolean }) => void;
  disconnect: () => void;
  isLive: () => boolean;
}

function wsUrl(): string {
  const token = encodeURIComponent(getToken());
  const base = getBaseUrl();
  let proto: string;
  let host: string;
  if (base) {
    try {
      const u = new URL(base);
      proto = u.protocol === 'https:' ? 'wss:' : 'ws:';
      host = u.host;
    } catch {
      proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      host = window.location.host;
    }
  } else {
    proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    host = window.location.host;
  }
  return `${proto}//${host}/ws?token=${token}`;
}

export function useWebSocket(options: UseWebSocketOptions): UseWebSocketHandle {
  const optionsRef = useRef(options);
  optionsRef.current = options;

  const socketRef = useRef<WebSocket | null>(null);
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const attemptsRef = useRef(0);
  const generationRef = useRef(0);
  const liveRef = useRef(false);

  const stopHeartbeat = useCallback(() => {
    if (pingTimerRef.current) {
      clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
  }, []);

  const startHeartbeat = useCallback((socket: WebSocket) => {
    stopHeartbeat();
    pingTimerRef.current = setInterval(() => {
      if (!socket || socket.readyState !== WebSocket.OPEN) return;
      try { socket.send(JSON.stringify({ type: 'ping' })); } catch { /* drop */ }
    }, WS_PING_MS);
  }, [stopHeartbeat]);

  const disconnect = useCallback(() => {
    generationRef.current += 1;
    stopHeartbeat();
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    const socket = socketRef.current;
    socketRef.current = null;
    liveRef.current = false;
    if (socket) {
      try { socket.close(); } catch { /* already closed */ }
    }
  }, [stopHeartbeat]);

  const scheduleReconnect = useCallback(() => {
    if (reconnectTimerRef.current) return;
    const delay = Math.min(WS_BACKOFF_CAP_MS, WS_BACKOFF_START_MS * 2 ** attemptsRef.current);
    const jitter = Math.random() * 250;
    attemptsRef.current += 1;
    reconnectTimerRef.current = setTimeout(() => {
      reconnectTimerRef.current = null;
      connect();
      // eslint-disable-next-line @typescript-eslint/no-use-before-define
    }, delay + jitter);
  }, []);

  const connect = useCallback((opts: { force?: boolean } = {}) => {
    if (!getToken()) {
      disconnect();
      return;
    }
    const existing = socketRef.current;
    if (!opts.force && existing && (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING)) {
      return;
    }
    disconnect();
    if (opts.force) attemptsRef.current = 0;
    const gen = generationRef.current;
    let socket: WebSocket;
    try {
      socket = new WebSocket(wsUrl());
    } catch {
      liveRef.current = false;
      optionsRef.current.onErrorState?.();
      scheduleReconnect();
      return;
    }
    socketRef.current = socket;
    socket.addEventListener('open', () => {
      if (gen !== generationRef.current || socketRef.current !== socket) return;
      liveRef.current = true;
      attemptsRef.current = 0;
      startHeartbeat(socket);
      optionsRef.current.onOpen?.();
    });
    socket.addEventListener('message', (ev) => {
      if (gen !== generationRef.current) return;
      try {
        optionsRef.current.onMessage(JSON.parse(ev.data));
      } catch { /* ignore a malformed frame */ }
    });
    socket.addEventListener('close', () => {
      if (gen !== generationRef.current) return;
      stopHeartbeat();
      liveRef.current = false;
      if (socketRef.current === socket) socketRef.current = null;
      optionsRef.current.onClose?.();
      scheduleReconnect();
    });
    socket.addEventListener('error', () => {
      if (gen !== generationRef.current) return;
      liveRef.current = false;
    });
  }, [disconnect, scheduleReconnect, startHeartbeat, stopHeartbeat]);

  // Foreground / online: if the socket died while we were backgrounded,
  // force an immediate reconnect (reset backoff) so the snapshot/backfill
  // arrives without waiting out a multi-second delay.
  useEffect(() => {
    const bump = () => {
      if (document.visibilityState && document.visibilityState !== 'visible') return;
      if (!getToken()) return;
      if (liveRef.current && socketRef.current?.readyState === WebSocket.OPEN) return;
      attemptsRef.current = 0;
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      connect({ force: true });
    };
    const onVis = () => { if (document.visibilityState === 'visible') bump(); };
    window.addEventListener('online', bump);
    window.addEventListener('focus', bump);
    document.addEventListener('visibilitychange', onVis);
    return () => {
      window.removeEventListener('online', bump);
      window.removeEventListener('focus', bump);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, [connect]);

  useEffect(() => () => disconnect(), [disconnect]);

  const isLive = useCallback(() => liveRef.current, []);

  return { connect, disconnect, isLive };
}
