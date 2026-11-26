'use strict';

/**
 * A chat turn delivered over the app's one socket instead of its own HTTP
 * stream.
 *
 *   POST /ask/start {..., turn_id}      starts the turn, answers at once
 *   socket: {type:'turn', turn_id, seq, event}   the same events /ask/stream sends
 *   socket: {type:'turn_resume', turn_id, after} asks for what a dropped socket missed
 *
 * The renderer sees exactly the events it always has (`onEvent(event)`), so
 * nothing above this file changes. When the socket is not open, or the server
 * does not have /ask/start, the turn goes through `fallback` (the HTTP stream)
 * as before.
 *
 * One rule protects against doing a turn twice: the HTTP stream is used
 * instead ONLY when the start request was definitely not accepted (socket
 * closed before sending, or the route does not exist). If the start request
 * failed in a way that may have reached the server, we wait for its events
 * and report a failure if none come; we never send the same message again.
 */

const crypto = require('crypto');

const START_GRACE_MS = 8000;        // start request failed with no answer: wait this long for events
const OFFLINE_GIVE_UP_MS = 90000;   // socket gone this long mid-turn: report the reply as cut off
const UNSUPPORTED_RETRY_MS = 10 * 60 * 1000;
const RESUME_MIN_GAP_MS = 400;

function createTurnStreams({ startTurn, sendWs, wsOpen, fallback, now = () => Date.now(), setTimer = setTimeout, clearTimer = clearTimeout }) {
  const byTurn = new Map();      // turn_id -> entry
  const byRequest = new Map();   // requestId -> entry
  let unsupportedUntil = 0;

  function cleanup(entry) {
    if (entry.offlineTimer) clearTimer(entry.offlineTimer);
    if (entry.graceTimer) clearTimer(entry.graceTimer);
    entry.offlineTimer = null;
    entry.graceTimer = null;
    entry.closed = true;
    byTurn.delete(entry.turnId);
    if (byRequest.get(entry.requestId) === entry) byRequest.delete(entry.requestId);
    if (entry.resolve) { const r = entry.resolve; entry.resolve = null; r(); }
  }

  function fail(entry, event) {
    if (entry.closed) return;
    try { entry.onEvent(event); } catch { /* the renderer's problem, not the stream's */ }
    cleanup(entry);
  }

  function deliver(entry, event) {
    if (entry.closed) return;
    entry.onEvent(event);
    if (event && event.type === 'done') cleanup(entry);
  }

  function askResume(entry) {
    const t = now();
    if (t - entry.lastResumeAt < RESUME_MIN_GAP_MS) return;
    entry.lastResumeAt = t;
    sendWs({ type: 'turn_resume', turn_id: entry.turnId, after: entry.lastSeq });
  }

  /** A socket frame. Returns true when it was a turn frame (handled or not ours). */
  function onWsEvent(ev) {
    if (!ev || ev.type !== 'turn') return false;
    const entry = byTurn.get(ev.turn_id);
    if (!entry || entry.closed) return true;   // another window's turn, or one already finished
    if (ev.gone) {
      fail(entry, { type: 'closed', reason: 'network', message: 'The connection dropped before the reply finished.' });
      return true;
    }
    if (ev.resumed) {
      // End of a replay batch: ask again if the server has more than we hold.
      if (Number(ev.latest) > entry.lastSeq) { entry.lastResumeAt = 0; askResume(entry); }
      return true;
    }
    const seq = Number(ev.seq);
    if (!Number.isFinite(seq) || seq <= entry.lastSeq) return true;   // a repeat
    if (seq !== entry.lastSeq + 1) {
      // Something in between was missed: hold this one and ask for the gap.
      entry.held.set(seq, ev.event);
      askResume(entry);
      return true;
    }
    entry.lastSeq = seq;
    deliver(entry, ev.event);
    while (!entry.closed && entry.held.has(entry.lastSeq + 1)) {
      const next = entry.held.get(entry.lastSeq + 1);
      entry.held.delete(entry.lastSeq + 1);
      entry.lastSeq += 1;
      deliver(entry, next);
    }
    return true;
  }

  /** The socket's state changed ('open' | anything else). */
  function onWsState(state) {
    for (const entry of [...byTurn.values()]) {
      if (state === 'open') {
        if (entry.offlineTimer) { clearTimer(entry.offlineTimer); entry.offlineTimer = null; }
        entry.lastResumeAt = 0;
        askResume(entry);
      } else if (!entry.offlineTimer) {
        entry.offlineTimer = setTimer(() => {
          entry.offlineTimer = null;
          fail(entry, { type: 'closed', reason: 'network', message: 'The connection dropped before the reply finished.' });
        }, OFFLINE_GIVE_UP_MS);
      }
    }
  }

  function abort(requestId) {
    const entry = byRequest.get(requestId);
    if (!entry) return false;
    fail(entry, { type: 'closed', reason: 'abort' });
    return true;
  }

  /**
   * Run one turn. Resolves when it has finished (or failed); every event goes
   * to `onEvent`, in order, exactly as the HTTP stream would have sent them.
   */
  async function start({ requestId, conversationId, body, signal, onEvent }) {
    const useFallback = () => fallback({ requestId, conversationId, body, signal, onEvent });
    if (now() < unsupportedUntil || !wsOpen()) return useFallback();

    const turnId = `turn-${crypto.randomBytes(12).toString('hex')}`;
    const entry = {
      turnId, requestId, conversationId, onEvent,
      lastSeq: 0, held: new Map(), lastResumeAt: 0,
      offlineTimer: null, graceTimer: null, closed: false, resolve: null,
    };
    // Registered BEFORE the request goes out: its first events can reach the
    // socket before the request's own answer comes back.
    byTurn.set(turnId, entry);
    byRequest.set(requestId, entry);
    const finished = new Promise((resolve) => { entry.resolve = resolve; });
    if (signal) {
      if (signal.aborted) { fail(entry, { type: 'closed', reason: 'abort' }); return finished; }
      signal.addEventListener('abort', () => fail(entry, { type: 'closed', reason: 'abort' }), { once: true });
    }

    let res;
    try {
      res = await startTurn({ ...body, turn_id: turnId });
    } catch (err) {
      res = { ok: false, status: 0, text: err && err.message ? err.message : String(err) };
    }
    if (entry.closed) return finished;          // aborted, or already ran to the end
    if (res && res.ok) return finished;         // events arrive on the socket

    const status = Number(res && res.status) || 0;
    const text = String((res && res.text) || '');
    if (status === 404 || status === 405) {
      // The server (or the proxy in front of it) has no such route, so nothing
      // started. An ordinary "not found" for some other reason is left to the
      // HTTP stream to report in its own words.
      const routeMissing = !/"detail"\s*:/.test(text) || /"detail"\s*:\s*"Not Found"/i.test(text);
      if (routeMissing) unsupportedUntil = now() + UNSUPPORTED_RETRY_MS;
      cleanup(entry);
      return useFallback();
    }
    if (status > 0) {
      // Refused before anything started: the same two events the HTTP stream gives.
      try { entry.onEvent({ type: 'error', error: text || `HTTP ${status}`, status }); } catch { /* ignore */ }
      fail(entry, { type: 'closed', reason: 'network', message: text || `HTTP ${status}` });
      return finished;
    }
    // No answer at all. The request may or may not have arrived, so it is
    // NOT sent again. If it did arrive its events will show up; if nothing
    // comes, say the message could not be sent.
    if (entry.lastSeq > 0) return finished;
    entry.graceTimer = setTimer(() => {
      entry.graceTimer = null;
      if (entry.lastSeq > 0 || entry.closed) return;
      fail(entry, { type: 'closed', reason: 'network', message: text || 'Could not reach aanya.' });
    }, START_GRACE_MS);
    return finished;
  }

  return { start, onWsEvent, onWsState, abort, _active: () => byTurn.size };
}

module.exports = { createTurnStreams, START_GRACE_MS, OFFLINE_GIVE_UP_MS };
