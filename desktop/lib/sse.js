'use strict';

/**
 * SSE parser over a fetch Response body.
 * Handles: comment frames (`: keep-alive`), multi-line `data:` fields,
 * chunk boundaries mid-line, blank-line event delimiters.
 */
async function* parseSse(body) {
  const reader = body.getReader ? body.getReader() : null;
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  async function* fromReader() {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      yield* drain();
    }
    buffer += decoder.decode();
    yield* drain(true);
  }

  async function* fromAsyncIter() {
    for await (const chunk of body) {
      const bytes = typeof chunk === 'string' ? chunk : decoder.decode(chunk, { stream: true });
      buffer += typeof chunk === 'string' ? chunk : bytes;
      yield* drain();
    }
    buffer += decoder.decode();
    yield* drain(true);
  }

  function* drain(flush) {
    while (true) {
      const idx = buffer.indexOf('\n\n');
      if (idx < 0) break;
      const block = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const evt = parseBlock(block);
      if (evt !== null) yield evt;
    }
    if (flush && buffer.trim()) {
      const evt = parseBlock(buffer);
      buffer = '';
      if (evt !== null) yield evt;
    }
  }

  function parseBlock(block) {
    const lines = block.split(/\r?\n/);
    const dataLines = [];
    for (const line of lines) {
      if (!line || line.startsWith(':')) continue; // comment / keep-alive
      if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).replace(/^ /, ''));
      }
    }
    if (!dataLines.length) return null;
    const payload = dataLines.join('\n');
    try {
      return JSON.parse(payload);
    } catch {
      return null; // drop bad line — never kill the stream
    }
  }

  if (reader) {
    yield* fromReader();
  } else if (body && typeof body[Symbol.asyncIterator] === 'function') {
    yield* fromAsyncIter();
  } else {
    throw new Error('SSE body is not readable');
  }
}

/**
 * POST /ask/stream and yield parsed frames until done/abort/error.
 * @param {object} opts
 * @param {string} opts.url
 * @param {string} opts.token
 * @param {object} opts.body
 * @param {AbortSignal} [opts.signal]
 * @param {typeof fetch} [opts.fetchImpl]
 * @param {(frame: object) => void} opts.onEvent
 */
async function streamAsk({ url, token, body, signal, fetchImpl, onEvent, deviceId }) {
  const doFetch = fetchImpl || globalThis.fetch;
  let res;
  try {
    res = await doFetch(url, {
      method: 'POST',
      headers: {
        Accept: 'text/event-stream',
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        // Which of the person's computers is asking, so "on my computer"
        // means this one when several are connected.
        ...(deviceId ? { 'X-Aanya-Device': String(deviceId) } : {}),
      },
      body: JSON.stringify(body),
      signal,
    });
  } catch (err) {
    if (signal && signal.aborted) {
      onEvent({ type: 'closed', reason: 'abort' });
      return;
    }
    onEvent({
      type: 'closed',
      reason: 'network',
      message: err && err.message ? err.message : String(err),
    });
    return;
  }

  if (!res.ok) {
    const text = await res.text().catch(() => '');
    onEvent({
      type: 'error',
      error: text || res.statusText || `HTTP ${res.status}`,
      status: res.status,
    });
    onEvent({ type: 'closed', reason: 'network', message: text || `HTTP ${res.status}` });
    return;
  }

  let sawDone = false;
  try {
    for await (const frame of parseSse(res.body)) {
      if (signal && signal.aborted) break;
      if (frame && frame.type === 'done') sawDone = true;
      onEvent(frame);
    }
    if (signal && signal.aborted) {
      onEvent({ type: 'closed', reason: 'abort' });
    } else if (!sawDone) {
      onEvent({ type: 'closed', reason: 'eof' });
    }
  } catch (err) {
    if (signal && signal.aborted) {
      onEvent({ type: 'closed', reason: 'abort' });
    } else {
      onEvent({
        type: 'closed',
        reason: 'network',
        message: err && err.message ? err.message : String(err),
      });
    }
  }
}

module.exports = { parseSse, streamAsk };
