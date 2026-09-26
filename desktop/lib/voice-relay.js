'use strict';

/**
 * NDJSON client for the voice event bus socket (orchestrator/voice/relay.py).
 * Main-process only — uses node `net`. Zero-cost idle: socket-driven, no polling.
 */

const net = require('net');
const os = require('os');
const path = require('path');

const DEFAULT_SOCK = path.join(os.homedir(), '.aanya', 'voice_events.sock');
const BACKOFF_START_MS = 250;
const BACKOFF_CAP_MS = 5000;
const BACKOFF_FACTOR = 1.5;

function defaultSockPath() {
  return process.env.AANYA_VOICE_SOCK || DEFAULT_SOCK;
}

/**
 * @param {{ sockPath?: string, onEvent?: function, onStatus?: function, setTimeoutImpl?: function }} opts
 * @returns {{ start(): void, stop(): void, status(): object }}
 */
function createVoiceRelay(opts = {}) {
  const sockPath = opts.sockPath || defaultSockPath();
  const onEvent = typeof opts.onEvent === 'function' ? opts.onEvent : () => {};
  const onStatus = typeof opts.onStatus === 'function' ? opts.onStatus : () => {};
  const setTimeoutImpl = typeof opts.setTimeoutImpl === 'function'
    ? opts.setTimeoutImpl
    : setTimeout;

  let socket = null;
  let buffer = '';
  let stopped = true;
  let reconnectTimer = null;
  let backoffMs = BACKOFF_START_MS;
  let state = 'disconnected';
  let detail = '';

  function setState(next, nextDetail) {
    state = next;
    detail = nextDetail || '';
    try {
      onStatus({ state, detail });
    } catch {
      /* ignore */
    }
  }

  function clearReconnect() {
    if (reconnectTimer != null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function scheduleReconnect() {
    if (stopped) return;
    clearReconnect();
    const delay = backoffMs;
    backoffMs = Math.min(backoffMs * BACKOFF_FACTOR, BACKOFF_CAP_MS);
    reconnectTimer = setTimeoutImpl(() => {
      reconnectTimer = null;
      if (!stopped) connect();
    }, delay);
  }

  function handleUnavailable(err) {
    const code = err && err.code;
    if (code === 'ENOENT' || code === 'ECONNREFUSED' || code === 'ENOTSOCK') {
      setState('unavailable', 'no voice engine on this machine');
      return true;
    }
    return false;
  }

  function destroySocket() {
    const s = socket;
    socket = null;
    if (!s) return;
    try { s.removeAllListeners(); } catch { /* ignore */ }
    try { s.destroy(); } catch { /* ignore */ }
  }

  function feed(chunk) {
    buffer += chunk;
    let idx;
    while ((idx = buffer.indexOf('\n')) !== -1) {
      const line = buffer.slice(0, idx).trim();
      buffer = buffer.slice(idx + 1);
      if (!line) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      if (!msg || typeof msg !== 'object') continue;
      const kind = msg.kind;
      if (typeof kind !== 'string') continue;
      let data = msg.data;
      if (!data || typeof data !== 'object' || Array.isArray(data)) data = {};
      try {
        onEvent(kind, data);
      } catch {
        /* ignore */
      }
    }
  }

  function connect() {
    if (stopped) return;
    destroySocket();
    buffer = '';
    setState('connecting', '');
    let sock;
    try {
      sock = net.createConnection({ path: sockPath });
    } catch (err) {
      if (!handleUnavailable(err)) {
        setState('disconnected', err && err.message ? err.message : 'connect failed');
      }
      scheduleReconnect();
      return;
    }
    socket = sock;

    sock.on('connect', () => {
      if (stopped || socket !== sock) return;
      backoffMs = BACKOFF_START_MS;
      setState('connected', sockPath);
    });

    sock.on('data', (buf) => {
      if (stopped || socket !== sock) return;
      feed(buf.toString('utf8'));
    });

    sock.on('error', (err) => {
      if (stopped) return;
      if (!handleUnavailable(err)) {
        setState('disconnected', err && err.message ? err.message : 'socket error');
      }
    });

    sock.on('close', () => {
      if (socket === sock) socket = null;
      if (stopped) return;
      if (state !== 'unavailable') {
        setState('disconnected', 'connection closed');
      }
      scheduleReconnect();
    });
  }

  function start() {
    if (!stopped && (socket || reconnectTimer)) return;
    stopped = false;
    backoffMs = BACKOFF_START_MS;
    connect();
  }

  function stop() {
    stopped = true;
    clearReconnect();
    destroySocket();
    buffer = '';
    if (state !== 'disconnected') {
      setState('disconnected', 'stopped');
    }
  }

  function status() {
    return { state, detail, sockPath };
  }

  return { start, stop, status };
}

/**
 * One-shot probe: is the voice engine socket accepting connections?
 * Must not leave a socket or timer behind.
 * @returns {Promise<{available:boolean, reason:string}>}
 */
function probe(opts = {}) {
  const sockPath = opts.sockPath || defaultSockPath();
  const timeoutMs = opts.timeoutMs != null ? Number(opts.timeoutMs) : 600;
  return new Promise((resolve) => {
    let settled = false;
    let sock = null;
    let timer = null;

    function finish(available, reason) {
      if (settled) return;
      settled = true;
      if (timer != null) {
        clearTimeout(timer);
        timer = null;
      }
      if (sock) {
        try { sock.removeAllListeners(); } catch { /* ignore */ }
        try { sock.destroy(); } catch { /* ignore */ }
        sock = null;
      }
      resolve({ available: !!available, reason: reason || '' });
    }

    timer = setTimeout(() => {
      finish(false, 'timeout');
    }, Math.max(50, timeoutMs || 600));

    try {
      sock = net.createConnection({ path: sockPath });
    } catch (err) {
      const code = err && err.code;
      if (code === 'ENOENT' || code === 'ECONNREFUSED' || code === 'ENOTSOCK') {
        finish(false, 'no voice engine on this machine');
      } else {
        finish(false, err && err.message ? err.message : 'probe failed');
      }
      return;
    }

    sock.on('connect', () => finish(true, 'connected'));
    sock.on('error', (err) => {
      const code = err && err.code;
      if (code === 'ENOENT' || code === 'ECONNREFUSED' || code === 'ENOTSOCK') {
        finish(false, 'no voice engine on this machine');
      } else {
        finish(false, err && err.message ? err.message : 'probe failed');
      }
    });
  });
}

module.exports = {
  createVoiceRelay,
  probe,
  defaultSockPath,
};
