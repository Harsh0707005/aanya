'use strict';

/**
 * Authenticated client for the server's command-log stream
 * (`GET /logs/stream?scope=device|server`, see docs/logs.md).
 *
 * Deliberately NOT built on lib/api.js `request()`: that layer treats 401 AND
 * 403 as "auth failed" and signs the user out. A 403 is the EXPECTED answer
 * when a non-admin asks for `scope=server`, so it must surface as a plain
 * `logs_closed` frame and never touch the auth state.
 *
 * Emitted frames (in addition to the server's own `hello` / row frames):
 *   { type: 'logs_closed', reason: 'http',    status, detail }   terminal, no retry
 *   { type: 'logs_closed', reason: 'network', message }          retried
 *   { type: 'logs_closed', reason: 'eof' }                       retried
 *   { type: 'logs_closed', reason: 'abort' }                     terminal
 */

const { parseSse } = require('./sse');

const MIN_RETRY_MS = 1000;
const MAX_RETRY_MS = 15000;
const DETAIL_MAX = 200;

/** Terminal: the server answered with a non-2xx status. */
function httpClosed(status, detail) {
  return {
    type: 'logs_closed',
    reason: 'http',
    status,
    detail: String(detail || '').slice(0, DETAIL_MAX),
  };
}

/** Transient: the connection failed or ended; the caller will retry. */
function networkClosed(reason, message) {
  const frame = { type: 'logs_closed', reason: reason === 'eof' ? 'eof' : 'network' };
  if (message) frame.message = String(message);
  return frame;
}

function abortClosed() {
  return { type: 'logs_closed', reason: 'abort' };
}

function retryDelayMs(attempt, min = MIN_RETRY_MS, max = MAX_RETRY_MS) {
  return Math.min(max, min * 2 ** Math.max(0, attempt));
}

function streamUrl(baseUrl, scope, afterId) {
  const base = String(baseUrl || '').replace(/\/+$/, '');
  let url = `${base}/logs/stream?scope=${encodeURIComponent(scope)}&limit=200`;
  if (afterId > 0) url += `&after_id=${afterId}`;
  return url;
}

function abortableSleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) return resolve();
    const t = setTimeout(done, ms);
    function done() {
      if (signal) signal.removeEventListener('abort', done);
      clearTimeout(t);
      resolve();
    }
    if (signal) signal.addEventListener('abort', done, { once: true });
  });
}

/**
 * Stream command-log frames until aborted or a terminal (HTTP) failure.
 * Resolves when finished; never throws.
 *
 * @param {object} opts
 * @param {string} opts.baseUrl
 * @param {string} opts.token
 * @param {'device'|'server'} opts.scope
 * @param {(frame: object) => void} opts.onEvent
 * @param {AbortSignal} [opts.signal]
 * @param {typeof fetch} [opts.fetchImpl]
 * @param {(ms: number, signal?: AbortSignal) => Promise<void>} [opts.sleep]
 * @param {number} [opts.minRetryMs]
 * @param {number} [opts.maxRetryMs]
 */
async function createLogStream({
  baseUrl,
  token,
  scope,
  fetchImpl,
  onEvent,
  signal,
  sleep,
  minRetryMs = MIN_RETRY_MS,
  maxRetryMs = MAX_RETRY_MS,
}) {
  const doFetch = fetchImpl || globalThis.fetch;
  const wait = sleep || abortableSleep;
  const emit = (frame) => {
    try { onEvent(frame); } catch { /* a renderer-side bug must not kill the stream */ }
  };

  let lastId = 0;
  let attempt = 0;

  while (!(signal && signal.aborted)) {
    let res;
    try {
      res = await doFetch(streamUrl(baseUrl, scope, lastId), {
        method: 'GET',
        headers: {
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        signal,
      });
    } catch (err) {
      if (signal && signal.aborted) break;
      emit(networkClosed('network', err && err.message ? err.message : String(err)));
      await wait(retryDelayMs(attempt++, minRetryMs, maxRetryMs), signal);
      continue;
    }

    if (!res.ok) {
      const text = await res.text().catch(() => '');
      emit(httpClosed(res.status, text || res.statusText));
      return;
    }

    let gotFrame = false;
    try {
      for await (const frame of parseSse(res.body)) {
        if (signal && signal.aborted) break;
        gotFrame = true;
        if (frame && typeof frame.id === 'number' && frame.id > lastId) lastId = frame.id;
        emit(frame);
      }
      if (signal && signal.aborted) break;
      emit(networkClosed('eof'));
    } catch (err) {
      if (signal && signal.aborted) break;
      emit(networkClosed('network', err && err.message ? err.message : String(err)));
    }
    // A connection that delivered something was healthy: start the backoff over.
    if (gotFrame) attempt = 0;
    await wait(retryDelayMs(attempt++, minRetryMs, maxRetryMs), signal);
  }
  emit(abortClosed());
}

module.exports = {
  createLogStream,
  httpClosed,
  networkClosed,
  abortClosed,
  retryDelayMs,
  streamUrl,
  MIN_RETRY_MS,
  MAX_RETRY_MS,
};
