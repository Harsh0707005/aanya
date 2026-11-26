'use strict';

const WebSocket = require('ws');

const MIN_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 15000;
// The server pings every 25s. One missed ping is latency on a slow link; two
// missed (plus headroom for a late second one) means the socket is half-open
// (common after sleep or a Wi-Fi change) and it is dropped.
const SERVER_PING_MS = 25000;
const DEAD_MS = 2 * SERVER_PING_MS + 15000;
// A handshake that never completes (captive portal, dead route) is abandoned.
const HANDSHAKE_TIMEOUT_MS = 15000;

/**
 * Main-process WebSocket client for /ws.
 * Uses Bearer header (never query-string token).
 * Stops reconnecting on auth-failed / locked.
 */
function createWsClient({ getSettings, authState, onState, onEvent, WebSocketImpl }) {
  const WsCtor = WebSocketImpl || WebSocket;
  let socket = null;
  let intentionalClose = false;
  let attempt = 0;
  let retryTimer = null;
  let deadTimer = null;
  let lastFrameAt = 0;
  let enabled = true;

  function emitState(state, extra = {}) {
    onState({ state, attempt, ...extra });
  }

  function clearTimers() {
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (deadTimer) {
      clearTimeout(deadTimer);
      deadTimer = null;
    }
  }

  function backoffMs() {
    const base = Math.min(MAX_BACKOFF_MS, MIN_BACKOFF_MS * Math.pow(2, Math.max(0, attempt - 1)));
    const jitter = Math.floor(Math.random() * base * 0.3);
    return base + jitter;
  }

  function scheduleReconnect() {
    if (!enabled || intentionalClose) return;
    if (authState.status === 'auth-failed' || authState.status === 'locked') {
      emitState(authState.status === 'locked' ? 'locked' : 'auth-failed');
      return;
    }
    attempt += 1;
    const retryInMs = backoffMs();
    emitState('closed', { attempt, retryInMs });
    retryTimer = setTimeout(() => {
      retryTimer = null;
      connect();
    }, retryInMs);
  }

  function armDeadWatch() {
    if (deadTimer) clearTimeout(deadTimer);
    deadTimer = setTimeout(() => {
      if (!socket) return;
      try {
        socket.terminate();
      } catch {
        /* ignore */
      }
    }, DEAD_MS);
  }

  function connect() {
    clearTimers();
    if (!enabled) {
      emitState('disabled');
      return;
    }
    if (authState.status === 'auth-failed') {
      emitState('auth-failed');
      return;
    }
    if (authState.status === 'locked') {
      const left = authState.lockedUntil - Date.now();
      if (left > 0) {
        emitState('locked', { retryInMs: left });
        return;
      }
      authState.status = 'ok';
    }

    const settings = getSettings();
    const token = String(settings.token || '').trim();
    const base = String(settings.serverUrl || '').replace(/\/+$/, '');
    if (!base || !token) {
      emitState('disabled');
      return;
    }

    let wsUrl;
    try {
      const u = new URL(base);
      u.protocol = u.protocol === 'https:' ? 'wss:' : 'ws:';
      u.pathname = '/ws';
      u.search = '';
      wsUrl = u.toString();
    } catch {
      emitState('disabled');
      return;
    }

    intentionalClose = false;
    emitState('connecting', { attempt });

    try {
      socket = new WsCtor(wsUrl, {
        headers: { Authorization: `Bearer ${token}` },
        handshakeTimeout: HANDSHAKE_TIMEOUT_MS,
      });
    } catch (err) {
      scheduleReconnect();
      return;
    }

    socket.on('open', () => {
      attempt = 0;
      lastFrameAt = Date.now();
      armDeadWatch();
      emitState('open');
    });

    socket.on('message', (data) => {
      lastFrameAt = Date.now();
      armDeadWatch();
      let frame;
      try {
        frame = JSON.parse(String(data));
      } catch {
        return;
      }
      if (!frame || typeof frame !== 'object') return;

      if (frame.type === 'hello') return;
      if (frame.type === 'ping') {
        try {
          socket.send(JSON.stringify({ type: 'pong' }));
        } catch {
          /* ignore */
        }
        return;
      }
      if (frame.type === 'pong') return;

      if (frame.type === 'error') {
        // May precede close with 4401
        onEvent(frame);
        return;
      }

      onEvent(frame);
    });

    socket.on('close', (code) => {
      socket = null;
      clearTimers();
      if (intentionalClose) {
        emitState('closed');
        return;
      }
      if (code === 4401) {
        authState.status = 'auth-failed';
        emitState('auth-failed');
        return;
      }
      if (code === 4408) {
        authState.status = 'locked';
        authState.lockedUntil = Date.now() + 900 * 1000;
        emitState('locked', { retryInMs: 900000 });
        return;
      }
      if (code === 4503) {
        emitState('closed', { attempt, retryInMs: backoffMs() });
      }
      scheduleReconnect();
    });

    socket.on('error', () => {
      // close handler will fire
    });
  }

  function disconnect() {
    intentionalClose = true;
    clearTimers();
    if (socket) {
      try {
        socket.close();
      } catch {
        /* ignore */
      }
      socket = null;
    }
  }

  function reconnectNow() {
    disconnect();
    intentionalClose = false;
    attempt = 0;
    if (authState.status === 'auth-failed' || authState.status === 'locked') {
      // Manual retry — allow one attempt
      const now = Date.now();
      if (now - authState.lastManualRetryAt < 30000 && authState.status === 'auth-failed') {
        emitState('auth-failed');
        return;
      }
      authState.lastManualRetryAt = now;
      if (authState.status === 'auth-failed') authState.status = 'ok';
      if (authState.status === 'locked' && Date.now() >= authState.lockedUntil) {
        authState.status = 'ok';
      }
    }
    connect();
  }

  /**
   * The Mac just woke (or the network changed). A socket that still looks
   * open may be half-open, and a pending retry may be minutes of backoff away.
   * Drop it and reconnect now — but never past an auth/lockout stop.
   */
  function nudge() {
    if (!enabled) return;
    if (authState.status === 'auth-failed' || authState.status === 'locked') return;
    attempt = 0;
    if (socket) {
      try { socket.terminate(); } catch { /* ignore */ }
      // 'close' fires and schedules the (now immediate-ish) reconnect.
      return;
    }
    if (intentionalClose) return;
    connect();
  }

  function setEnabled(v) {
    enabled = !!v;
    if (!enabled) disconnect();
    else reconnectNow();
  }

  /** True while the socket is connected and usable. */
  function isOpen() {
    return !!socket && socket.readyState === 1;
  }

  /** Send one JSON message. False when the socket is not open. */
  function send(obj) {
    if (!isOpen()) return false;
    try {
      socket.send(JSON.stringify(obj));
      return true;
    } catch {
      return false;
    }
  }

  return {
    connect,
    disconnect,
    reconnectNow,
    nudge,
    setEnabled,
    isOpen,
    send,
  };
}

module.exports = { createWsClient, DEAD_MS, HANDSHAKE_TIMEOUT_MS };
