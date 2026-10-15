'use strict';

/**
 * aanya-media://file/<id> — images and videos aanya sends back, shown inline
 * in the chat.
 *
 * The renderer can't attach the sign-in token to an <img>/<video> src, and
 * loading a whole video into a data: URL (what the side panel does for
 * documents) would hold hundreds of MB in memory and never let it seek. This
 * scheme proxies GET /files/<id> from the main process with the token and the
 * Range header passed through, so a video streams and scrubs like any web
 * video and an image loads straight from the network cache.
 */

const SCHEME = 'aanya-media';
const ID_RE = /^[0-9a-f]{32}$/;
// aanya-media://logo/<slug> — an app's logo, served by aanya so the app never
// talks to (or names) the partner that connects apps.
const SLUG_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

/** Must run before app 'ready'. */
function registerMediaScheme(protocol) {
  protocol.registerSchemesAsPrivileged([
    {
      scheme: SCHEME,
      privileges: { standard: true, secure: true, stream: true, supportFetchAPI: true },
    },
  ]);
}

/** The URL the renderer uses for a file id, or '' for anything else. */
function mediaUrl(fileId) {
  return ID_RE.test(String(fileId || '')) ? `${SCHEME}://file/${fileId}` : '';
}

/** The URL the renderer uses for an app logo, or '' for a bad slug. */
function logoUrl(slug) {
  const s = String(slug || '').trim().toLowerCase();
  return SLUG_RE.test(s) ? `${SCHEME}://logo/${s}` : '';
}

/**
 * @param {object} opts
 * @param {() => string} opts.baseUrl  brain base URL
 * @param {() => string} opts.token    current bearer token
 * @param {() => void} [opts.onAuthFailed]
 * @param {typeof fetch} [opts.fetchImpl]
 */
function createMediaHandler({ baseUrl, token, onAuthFailed, fetchImpl }) {
  const doFetch = fetchImpl || fetch;
  return async function handle(request) {
    let url;
    try {
      url = new URL(request.url);
    } catch {
      return new Response('bad url', { status: 400 });
    }
    const id = url.pathname.replace(/^\/+/, '');
    if (url.host === 'logo') {
      if (!SLUG_RE.test(id)) return new Response('not found', { status: 404 });
      let res;
      try {
        res = await doFetch(`${baseUrl()}/connectors/logo/${id}`, { headers: { Authorization: `Bearer ${token() || ''}` } });
      } catch {
        return new Response('unreachable', { status: 502 });
      }
      if (res.status === 401 && onAuthFailed) onAuthFailed();
      const out = new Headers();
      const ct = res.headers.get('content-type');
      if (ct) out.set('content-type', ct);
      if (res.ok) out.set('cache-control', 'private, max-age=604800');
      return new Response(res.body, { status: res.status, headers: out });
    }
    if (url.host !== 'file' || !ID_RE.test(id)) return new Response('not found', { status: 404 });

    const headers = { Authorization: `Bearer ${token() || ''}` };
    const range = request.headers.get('range');
    if (range) headers.Range = range;
    let res;
    try {
      res = await doFetch(`${baseUrl()}/files/${id}`, { headers });
    } catch {
      return new Response('unreachable', { status: 502 });
    }
    if (res.status === 401 && onAuthFailed) onAuthFailed();
    const out = new Headers();
    for (const name of ['content-type', 'content-length', 'content-range', 'accept-ranges', 'etag', 'last-modified']) {
      const v = res.headers.get(name);
      if (v) out.set(name, v);
    }
    // Same file id never changes content, so let the renderer cache it.
    if (res.ok) out.set('cache-control', 'private, max-age=86400');
    return new Response(res.body, { status: res.status, headers: out });
  };
}

module.exports = { SCHEME, registerMediaScheme, mediaUrl, logoUrl, createMediaHandler };
