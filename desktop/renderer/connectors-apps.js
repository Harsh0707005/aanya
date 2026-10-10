/* desktop/renderer/connectors-apps.js — pure helpers for the "Apps" section
 * of the Connectors surface (apps connected through Composio).
 *
 * No DOM, no network: connectors.js owns rendering and requests, this file
 * owns the decisions — what a status reads as, which button an app gets, how
 * a "Show more" page merges into the list, which search answer is still
 * current, and the connect poll's state machine. Loaded as a classic script
 * (window.AanyaConnectorApps) and as a CommonJS module for
 * scripts/test-connectors-apps.js.
 *
 * Server contract (orchestrator):
 *   GET  /connectors/apps?search=&cursor=&limit=  → { configured, apps[], next_cursor, total }
 *        Every connectable app (sign-in and API-key), most popular first, 50 a page;
 *        page one starts with the user's connected / pending / expired apps.
 *        next_cursor is an offset string ("50", "100"), passed back as cursor.
 *   GET  /connectors/apps/{slug}                   → one app
 *   POST /connectors/apps/{slug}/connect            → { slug, redirect_url }
 *   POST /connectors/apps/{slug}/disconnect         → { slug, removed }
 *        Optional kind=sign_in|api_key narrows the list.
 *   app = { slug, name, logo, description, category,
 *           status: connected|disconnected|pending|expired|failed,
 *           connect: sign_in|api_key, connect_hint, key_help_url }
 */
(function (root) {
  'use strict';

  var POLL_INTERVAL_MS = 3000;
  var POLL_TIMEOUT_MS = 5 * 60 * 1000;
  var PAGE_LIMIT = 50;
  var LOGO_ORIGIN = 'https://logos.composio.dev';

  var STATUS = {
    connected: { cls: 'is-connected', label: 'Connected' },
    pending: { cls: 'is-partial', label: 'Waiting for you' },
    expired: { cls: 'is-partial', label: 'Expired' },
    failed: { cls: 'is-error', label: 'Didn’t connect' },
    disconnected: { cls: 'is-off', label: 'Not connected' },
  };

  function statusKey(status) {
    var s = String(status || '').toLowerCase();
    return STATUS[s] ? s : 'disconnected';
  }

  // What the status pill says, in plain words.
  function appStatusInfo(status) {
    var k = statusKey(status);
    return { key: k, cls: STATUS[k].cls, label: STATUS[k].label };
  }

  // The primary button an app gets, or null when it is connected (it gets
  // Disconnect instead). Expired / failed connections are re-done, not new.
  function connectLabel(status) {
    var k = statusKey(status);
    if (k === 'connected') return null;
    if (k === 'expired' || k === 'failed') return 'Reconnect';
    return 'Connect';
  }

  function canDisconnect(status) {
    var k = statusKey(status);
    return k === 'connected' || k === 'expired';
  }

  // Only a logo served from Composio's logo host is rendered — anything else
  // falls back to the generic mark (the renderer's CSP allows that host only).
  function safeLogoUrl(url) {
    var u = String(url || '').trim();
    if (u.indexOf(LOGO_ORIGIN + '/') !== 0) return '';
    if (/["'<>\s\\]/.test(u)) return '';
    return u;
  }

  function safeHttpsUrl(url) {
    var u = String(url || '').trim();
    if (!/^https:\/\/[^\s"'<>\\]+$/i.test(u)) return null;
    return u;
  }

  // Apps whose connect page asks for that platform's API key / token / login.
  // The key is only ever typed on Composio's page — never in this app.
  function needsKey(app) { return !!app && app.connect === 'api_key'; }

  function keyHint(app) {
    if (!needsKey(app)) return null;
    if (app.connect_hint) return app.connect_hint;
    return 'You\u2019ll need an API key from ' + (app.name || 'this app') +
      '. You enter it on the connect page; aanya never sees it.';
  }

  // The list filter → the `kind` query value ('' = all).
  var KINDS = { '': true, sign_in: true, api_key: true };
  function normalizeKind(k) { return KINDS[k] ? k : ''; }

  function normalizeApp(a) {
    if (!a || typeof a !== 'object') return null;
    var slug = String(a.slug || '').trim();
    if (!slug) return null;
    return {
      slug: slug,
      name: String(a.name || '').trim() || slug.replace(/[_-]+/g, ' ').replace(/\b\w/g, function (c) { return c.toUpperCase(); }),
      logo: safeLogoUrl(a.logo),
      description: String(a.description || '').replace(/\s+/g, ' ').trim().slice(0, 200),
      category: a.category ? String(a.category).trim() : null,
      status: statusKey(a.status),
      connect: a.connect === 'api_key' ? 'api_key' : 'sign_in',
      connect_hint: a.connect_hint ? String(a.connect_hint).trim() : null,
      key_help_url: safeHttpsUrl(a.key_help_url),
      no_auth: !!a.no_auth,
    };
  }

  // GET /connectors/apps → { configured, apps, nextCursor }. Anything that is
  // not that shape is treated as "not configured" so the section stays hidden.
  function normalizeAppsResponse(data) {
    if (!data || typeof data !== 'object') return { configured: false, apps: [], nextCursor: null };
    var apps = [];
    var seen = {};
    var list = Array.isArray(data.apps) ? data.apps : [];
    for (var i = 0; i < list.length; i++) {
      var a = normalizeApp(list[i]);
      if (!a || seen[a.slug]) continue;
      seen[a.slug] = true;
      apps.push(a);
    }
    var configured = data.configured !== false && Array.isArray(data.apps);
    var next = data.next_cursor;
    return { configured: configured, apps: apps, nextCursor: next === null || next === undefined || next === '' ? null : String(next) };
  }

  // "Show more" appends a page; an app already on screen keeps its place but
  // takes the newer data.
  function mergeApps(existing, incoming) {
    var out = [];
    var index = {};
    var i;
    for (i = 0; i < (existing || []).length; i++) {
      var e = existing[i];
      if (!e || !e.slug || index[e.slug] !== undefined) continue;
      index[e.slug] = out.length;
      out.push(e);
    }
    for (i = 0; i < (incoming || []).length; i++) {
      var n = incoming[i];
      if (!n || !n.slug) continue;
      if (index[n.slug] !== undefined) out[index[n.slug]] = n;
      else { index[n.slug] = out.length; out.push(n); }
    }
    return out;
  }

  // Of an incoming page, only the apps not already on screen (by slug, and
  // de-duplicated within the page itself). `seen` is { slug: true } and is
  // updated in place, so appending a page never shows an app twice.
  function freshApps(seen, incoming) {
    var out = [];
    for (var i = 0; i < (incoming || []).length; i++) {
      var a = incoming[i];
      if (!a || !a.slug || seen[a.slug]) continue;
      seen[a.slug] = true;
      out.push(a);
    }
    return out;
  }

  // "Your apps" (top) vs "All apps". Decided once, when an app first arrives,
  // so connecting one later does not make its card jump between sections.
  var YOURS = { connected: true, pending: true, expired: true };
  function isYours(app) { return !!(app && YOURS[statusKey(app.status)]); }
  function partitionApps(apps) {
    var yours = [];
    var all = [];
    for (var i = 0; i < (apps || []).length; i++) (isYours(apps[i]) ? yours : all).push(apps[i]);
    return { yours: yours, all: all };
  }

  // Replace one app in the list (after a poll or a disconnect).
  function replaceApp(list, app) {
    var out = (list || []).slice();
    for (var i = 0; i < out.length; i++) {
      if (out[i] && out[i].slug === app.slug) { out[i] = app; return out; }
    }
    return out;
  }

  // ── windowing ─────────────────────────────────────────────────────────
  // The list can grow to ~1,500 cards. Cards are rendered in chunks; a chunk
  // far from the visible area is emptied and replaced by a blank of the same
  // height, so the page holds a few hundred cards (and their logos) at most,
  // however far he scrolls. The data stays in memory; the DOM does not.
  var WINDOW = {
    chunkSize: 30,          // cards per chunk
    keepMarginPx: 1600,     // render chunks within this distance of the view
    estCardPx: 128,         // first guess at a card's height before one is measured
  };

  function chunkSlugs(slugs, size) {
    var n = Math.max(1, size || WINDOW.chunkSize);
    var out = [];
    for (var i = 0; i < slugs.length; i += n) out.push(slugs.slice(i, i + n));
    return out;
  }

  // A chunk must stay rendered while one of its cards is mid-connect, waiting
  // on a Disconnect confirmation, busy, or holds keyboard focus — emptying it
  // would throw away what the user is doing.
  function chunkPinned(slugs, ctx) {
    var c = ctx || {};
    for (var i = 0; i < slugs.length; i++) {
      var s = slugs[i];
      var f = c.flows && c.flows[s];
      if (f && f.phase && f.phase !== 'idle') return true;
      if (c.confirm === s || (c.busy && c.busy[s]) || c.focused === s) return true;
    }
    return false;
  }

  // Height of a chunk that has never been on screen: rows × the measured
  // height per row (or the first guess). Scroll anchoring absorbs the error
  // when the real chunk renders.
  function estimateHeight(count, columns, rowPx, gapPx) {
    var cols = Math.max(1, columns || 1);
    var rows = Math.ceil(Math.max(0, count) / cols);
    if (!rows) return 0;
    var row = rowPx > 0 ? rowPx : WINDOW.estCardPx;
    var gap = gapPx >= 0 ? gapPx : 12;
    return Math.round(rows * row + (rows - 1) * gap);
  }

  function appsPath(opts) {
    opts = opts || {};
    var parts = [];
    var search = String(opts.search || '').trim();
    if (search) parts.push('search=' + encodeURIComponent(search));
    var kind = normalizeKind(opts.kind || '');
    if (kind) parts.push('kind=' + kind);
    if (opts.cursor) parts.push('cursor=' + encodeURIComponent(String(opts.cursor)));
    parts.push('limit=' + encodeURIComponent(String(opts.limit || PAGE_LIMIT)));
    return '/connectors/apps?' + parts.join('&');
  }

  function appPath(slug, action) {
    return '/connectors/apps/' + encodeURIComponent(String(slug)) + (action ? '/' + action : '');
  }

  // Only the newest search may paint: typing "gm", "gma", "gmail" sends three
  // requests and the answers can come back in any order.
  function createLatest() {
    var n = 0;
    return {
      next: function () { n += 1; return n; },
      isLatest: function (t) { return t === n; },
    };
  }

  // After Connect opens the browser, ask the server every 3 s whether the app
  // is connected yet, for up to 5 minutes. Phases:
  //   waiting → connected | failed | timeout | cancelled
  // A failed poll request is not the user's failure: keep polling. 'failed' is
  // final only when it is new — a Reconnect of an app that was already failed
  // may still read 'failed' until the fresh sign-in lands.
  function createConnectPoller(opts) {
    var fetchStatus = opts.fetchStatus;
    var onChange = opts.onChange || function () {};
    var interval = opts.intervalMs || POLL_INTERVAL_MS;
    var timeout = opts.timeoutMs || POLL_TIMEOUT_MS;
    var setT = opts.setTimeout || setTimeout;
    var clearT = opts.clearTimeout || clearTimeout;
    var now = opts.now || function () { return Date.now(); };
    var initial = statusKey(opts.initialStatus);

    var phase = 'idle';
    var timer = null;
    var startedAt = 0;
    var inFlight = false;

    function finish(p, app) {
      if (phase !== 'waiting') return;
      phase = p;
      if (timer !== null) { clearT(timer); timer = null; }
      onChange(p, app || null);
    }

    function schedule() {
      if (phase !== 'waiting') return;
      timer = setT(tick, interval);
    }

    function tick() {
      timer = null;
      if (phase !== 'waiting') return;
      if (now() - startedAt >= timeout) { finish('timeout'); return; }
      if (inFlight) { schedule(); return; }
      inFlight = true;
      var p;
      try { p = Promise.resolve(fetchStatus()); } catch (e) { p = Promise.reject(e); }
      p.then(function (app) {
        inFlight = false;
        if (phase !== 'waiting') return;
        var k = statusKey(app && app.status);
        if (k === 'connected') { finish('connected', app); return; }
        if (k === 'failed' && initial !== 'failed') { finish('failed', app); return; }
        if (now() - startedAt >= timeout) { finish('timeout', app); return; }
        schedule();
      }, function () {
        inFlight = false;
        if (phase !== 'waiting') return;
        if (now() - startedAt >= timeout) { finish('timeout'); return; }
        schedule();
      });
    }

    return {
      start: function () {
        if (phase === 'waiting') return;
        phase = 'waiting';
        startedAt = now();
        onChange('waiting', null);
        schedule();
      },
      cancel: function () { finish('cancelled'); },
      phase: function () { return phase; },
    };
  }

  var api = {
    POLL_INTERVAL_MS: POLL_INTERVAL_MS,
    POLL_TIMEOUT_MS: POLL_TIMEOUT_MS,
    PAGE_LIMIT: PAGE_LIMIT,
    appStatusInfo: appStatusInfo,
    connectLabel: connectLabel,
    canDisconnect: canDisconnect,
    safeLogoUrl: safeLogoUrl,
    safeHttpsUrl: safeHttpsUrl,
    needsKey: needsKey,
    keyHint: keyHint,
    normalizeKind: normalizeKind,
    normalizeApp: normalizeApp,
    normalizeAppsResponse: normalizeAppsResponse,
    mergeApps: mergeApps,
    freshApps: freshApps,
    isYours: isYours,
    partitionApps: partitionApps,
    replaceApp: replaceApp,
    appsPath: appsPath,
    appPath: appPath,
    createLatest: createLatest,
    createConnectPoller: createConnectPoller,
    chunkSlugs: chunkSlugs,
    chunkPinned: chunkPinned,
    estimateHeight: estimateHeight,
    WINDOW: WINDOW,
  };
  root.AanyaConnectorApps = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);
