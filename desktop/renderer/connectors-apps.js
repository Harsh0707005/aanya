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
 *   POST /connectors/apps/{slug}/connect            {name?|account_id?} → { slug, redirect_url, name, account_id }
 *   POST /connectors/apps/{slug}/disconnect         {account_id?} → { slug, removed }
 *   POST /connectors/apps/{slug}/accounts/{id}/rename {name} → { slug, account_id, name }
 *        Optional kind=sign_in|api_key narrows the list.
 *   app = { slug, name, logo, description, category,
 *           status: connected|disconnected|pending|expired|failed,
 *           connect: sign_in|api_key, connect_hint, key_help_url,
 *           accounts: [{ id, name, status }] (oldest first), max_accounts }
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
      accounts: normalizeAccounts(a.accounts),
      max_accounts: a.max_accounts > 0 ? Math.floor(a.max_accounts) : MAX_ACCOUNTS,
    };
  }

  // ── accounts ──────────────────────────────────────────────────────────
  // An app can hold several accounts, each under a name the person chose
  // ("Work", "Personal"). Oldest first, as the server sends them.

  var MAX_ACCOUNTS = 10;
  var NAME_MAX = 40;
  // Mirrors the server: 1-40 characters of letters, numbers, spaces and . @ ' & + - _
  var NAME_RE = /^[\p{L}\p{N} .@'&+\-_]+$/u;
  var ACCOUNT_STATUS = { connected: true, pending: true, expired: true, failed: true };
  var REDO = { pending: true, expired: true, failed: true };
  var BEST = ['connected', 'pending', 'expired', 'failed'];

  function normalizeAccounts(list) {
    var out = [];
    var seen = {};
    for (var i = 0; i < (Array.isArray(list) ? list.length : 0); i++) {
      var a = list[i];
      if (!a || typeof a !== 'object') continue;
      var id = String(a.id || '').trim();
      if (!id || seen[id]) continue;
      seen[id] = true;
      var st = String(a.status || '').toLowerCase();
      out.push({ id: id, name: String(a.name || '').trim() || 'Account', status: ACCOUNT_STATUS[st] ? st : 'pending' });
    }
    return out;
  }

  // An account's pill: Connected / Waiting for you / Expired / Didn't connect.
  function accountStatusInfo(status) { return appStatusInfo(ACCOUNT_STATUS[status] ? status : 'pending'); }

  // What a row offers: always Rename and Disconnect; Reconnect when it is
  // expired, failed or never finished.
  function accountActions(account) {
    var out = ['rename'];
    if (account && REDO[account.status]) out.push('reconnect');
    out.push('disconnect');
    return out;
  }

  // The app's own status is the best of its accounts.
  function bestStatus(accounts) {
    for (var b = 0; b < BEST.length; b++) {
      for (var i = 0; i < (accounts || []).length; i++) if (accounts[i].status === BEST[b]) return BEST[b];
    }
    return 'disconnected';
  }

  function canAddAccount(app) {
    var n = app && app.accounts ? app.accounts.length : 0;
    return n > 0 && n < ((app && app.max_accounts) || MAX_ACCOUNTS);
  }

  // Check a name the way the server will, plus "already used on this app"
  // (case-insensitive; `exceptId` lets a rename keep its own name). Returns
  // { ok, name } or { ok:false, error } with a sentence written for people.
  function validateAccountName(raw, accounts, exceptId) {
    var name = String(raw === null || raw === undefined ? '' : raw).replace(/\s+/g, ' ').trim();
    if (!name) return { ok: false, error: 'Give this account a name, like Work or Personal.' };
    if (name.length > NAME_MAX) return { ok: false, error: 'Keep the name to ' + NAME_MAX + ' characters or fewer.' };
    if (!NAME_RE.test(name)) {
      return { ok: false, error: 'Use letters, numbers, spaces and . @ \' & + - _ only.' };
    }
    var lower = name.toLowerCase();
    for (var i = 0; i < (accounts || []).length; i++) {
      var a = accounts[i];
      if (a.id !== exceptId && String(a.name).toLowerCase() === lower) {
        return { ok: false, error: 'You already have an account named ' + a.name + '. Pick another name.' };
      }
    }
    return { ok: true, name: name };
  }

  // The account being connected, out of a freshly polled app: by id, else by name.
  function pickAccount(app, accountId, name) {
    var list = (app && app.accounts) || [];
    var i;
    if (accountId) for (i = 0; i < list.length; i++) if (list[i].id === accountId) return list[i];
    if (name) {
      var lower = String(name).toLowerCase();
      for (i = 0; i < list.length; i++) if (String(list[i].name).toLowerCase() === lower) return list[i];
    }
    return null;
  }

  // The POST /connect body for what is being connected.
  function connectBody(target) {
    if (target && target.accountId && target.mode === 'reconnect') return { account_id: target.accountId };
    if (target && target.name) return { name: target.name };
    return {};
  }

  function withoutAccount(app, accountId) {
    var accounts = (app.accounts || []).filter(function (a) { return a.id !== accountId; });
    return Object.assign({}, app, { accounts: accounts, status: bestStatus(accounts) });
  }

  function withAccountName(app, accountId, name) {
    var accounts = (app.accounts || []).map(function (a) { return a.id === accountId ? Object.assign({}, a, { name: name }) : a; });
    return Object.assign({}, app, { accounts: accounts });
  }

  // Accounts that need the person: expired or failed.
  function needsAttention(apps) {
    var n = 0;
    for (var i = 0; i < (apps || []).length; i++) {
      var acc = (apps[i] && apps[i].accounts) || [];
      for (var j = 0; j < acc.length; j++) if (acc[j].status === 'expired' || acc[j].status === 'failed') n++;
    }
    return n;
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
  // however far the user scrolls. The data stays in memory; the DOM does not.
  var WINDOW = {
    // Cards per chunk. Each chunk is its own grid, so a chunk that does not
    // fill its last row leaves a hole before the next chunk starts. 60 divides
    // by every column count from 1 to 6, so no chunk ends on a part row.
    chunkSize: 60,
    keepMarginPx: 1600,     // render chunks within this distance of the view
    estCardPx: 128,         // first guess at a card's height before one is measured
  };

  // The chunk size for a grid of `cols` columns: always a whole number of rows.
  function chunkSizeFor(cols) {
    var c = Math.max(1, Math.floor(cols || 1));
    if (WINDOW.chunkSize % c === 0) return WINDOW.chunkSize;
    return c * Math.max(1, Math.round(WINDOW.chunkSize / c));
  }

  function chunkSlugs(slugs, size) {
    var n = Math.max(1, size || WINDOW.chunkSize);
    var out = [];
    for (var i = 0; i < slugs.length; i += n) out.push(slugs.slice(i, i + n));
    return out;
  }

  // A chunk must stay rendered while one of its cards is mid-connect (incl.
  // naming a new account or reading a key hint), waiting on a Disconnect
  // confirmation, renaming an account, busy, or holds keyboard focus —
  // emptying it would throw away what the user is doing.
  function chunkPinned(slugs, ctx) {
    var c = ctx || {};
    for (var i = 0; i < slugs.length; i++) {
      var s = slugs[i];
      var f = c.flows && c.flows[s];
      if (f && f.phase && f.phase !== 'idle') return true;
      if (c.confirm === s || (c.busy && c.busy[s]) || c.focused === s || c.editing === s) return true;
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

  function accountPath(slug, accountId, action) {
    return appPath(slug, 'accounts/' + encodeURIComponent(String(accountId)) + (action ? '/' + action : ''));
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
    // Which status to watch in a polled app: the app's own (default), or one
    // account's — `pick(app)` returns { status } or null (not there yet).
    var pick = opts.pick || function (app) { return app; };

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
        var watched = app ? pick(app) : null;
        var k = watched ? statusKey(watched.status) : 'pending';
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
    accountPath: accountPath,
    createLatest: createLatest,
    createConnectPoller: createConnectPoller,
    chunkSlugs: chunkSlugs,
    chunkSizeFor: chunkSizeFor,
    chunkPinned: chunkPinned,
    estimateHeight: estimateHeight,
    MAX_ACCOUNTS: MAX_ACCOUNTS,
    normalizeAccounts: normalizeAccounts,
    accountStatusInfo: accountStatusInfo,
    accountActions: accountActions,
    bestStatus: bestStatus,
    canAddAccount: canAddAccount,
    validateAccountName: validateAccountName,
    pickAccount: pickAccount,
    connectBody: connectBody,
    withoutAccount: withoutAccount,
    withAccountName: withAccountName,
    needsAttention: needsAttention,
    WINDOW: WINDOW,
  };
  root.AanyaConnectorApps = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);
