'use strict';

/**
 * http_request — make an HTTP request FROM THE MAC for the app-native device
 * link, so a user's live browser session (cookies the brain built into the
 * request) is never replayed from the datacentre's IP.
 *
 *   args:    {method, url, headers?, body?, timeout?}
 *   payload: {"status": int, "headers": {<lowercased name>: value}, "body": "<text>"}
 *
 * Implementation: Node's global `fetch` (undici) — present in the Node 22 that
 * Electron 37 bundles (verified: process.versions.node 22.21.1, typeof fetch
 * === 'function'). Redirects are NOT followed (`redirect: "manual"`): the
 * brain classifies a 3xx / login bounce itself.
 *
 * The handler returns `{ ok: true, payload }` / `{ ok: false, error }` and
 * never throws. Request/response headers and bodies carry cookies and session
 * data, so NOTHING here logs them and no error message ever includes them.
 */

const DEFAULT_TIMEOUT_S = 25;
const MAX_TIMEOUT_S = 300;
const MAX_BODY_CHARS = 200_000;
const METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']);

const URL_ERROR = "error: 'url' must be a full http(s) URL.";

/** Parse + validate the URL; returns a URL object or null. */
function parseHttpUrl(value) {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value.trim())) return null;
  try {
    return new URL(value.trim());
  } catch {
    return null;
  }
}

/** Truncate a body at MAX_BODY_CHARS with the trailing marker. */
function truncateBody(text) {
  const s = String(text == null ? '' : text);
  if (s.length <= MAX_BODY_CHARS) return s;
  return `${s.slice(0, MAX_BODY_CHARS)}… (truncated, ${s.length} chars total)`;
}

/** Only string-valued header entries are forwarded. */
function cleanHeaders(headers) {
  const out = {};
  if (!headers || typeof headers !== 'object' || Array.isArray(headers)) return out;
  for (const [k, v] of Object.entries(headers)) {
    if (typeof k === 'string' && k && v != null && typeof v !== 'object') out[k] = String(v);
  }
  return out;
}

/** fetch failures carry the useful reason on err.cause (ENOTFOUND, ECONNREFUSED, …). */
function failureMessage(err) {
  const base = (err && err.message) || String(err);
  const cause = err && err.cause && (err.cause.code || err.cause.message);
  return cause && !String(base).includes(String(cause)) ? `${base} (${cause})` : base;
}

/**
 * @param {{ fetchImpl?: typeof fetch }} opts injectable: tests never hit the network.
 */
function createHttpTools(opts = {}) {
  const fetchImpl = opts.fetchImpl || (typeof fetch === 'function' ? fetch : null);
  const fail = (error) => ({ ok: false, error });

  async function http_request(args = {}) {
    const url = parseHttpUrl(args.url);
    if (!url) return fail(URL_ERROR);

    const method = String(args.method || 'GET').trim().toUpperCase();
    if (!METHODS.has(method)) {
      return fail(`error: unsupported method '${method.slice(0, 20)}'.`);
    }
    let body;
    if (args.body !== undefined && args.body !== null) {
      if (method === 'GET' || method === 'HEAD') {
        return fail(`error: a ${method} request cannot carry a body.`);
      }
      body = typeof args.body === 'string' ? args.body : String(args.body);
    }

    let timeoutS = Number(args.timeout);
    if (!Number.isFinite(timeoutS) || timeoutS <= 0) timeoutS = DEFAULT_TIMEOUT_S;
    timeoutS = Math.min(timeoutS, MAX_TIMEOUT_S);

    if (!fetchImpl) return fail('error: request failed: fetch is not available in this runtime');

    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutS * 1000);

    try {
      const res = await fetchImpl(url.toString(), {
        method,
        headers: cleanHeaders(args.headers),
        body,
        redirect: 'manual',
        signal: controller.signal,
      });
      const headers = {};
      if (res.headers && typeof res.headers.forEach === 'function') {
        res.headers.forEach((value, name) => { headers[String(name).toLowerCase()] = String(value); });
      }
      const text = await res.text();
      return {
        ok: true,
        payload: { status: Number(res.status), headers, body: truncateBody(text) },
      };
    } catch (err) {
      if (timedOut) {
        return fail(`error: request to ${url.host} timed out after ${timeoutS}s`);
      }
      return fail(`error: request failed: ${failureMessage(err)}`);
    } finally {
      clearTimeout(timer);
    }
  }

  return { http_request };
}

module.exports = {
  createHttpTools,
  parseHttpUrl,
  truncateBody,
  cleanHeaders,
  DEFAULT_TIMEOUT_S,
  MAX_BODY_CHARS,
};
