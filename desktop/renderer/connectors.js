/* desktop/renderer/connectors.js — aanya's "Connectors" surface.
 *
 * The apps aanya can work in for you — Gmail, Calendar, Slack, Notion, GitHub
 * and every other app Composio can connect (about 1,500).
 * Connecting is "click Connect, approve": the sign-in opens in the browser and
 * finishes there, and this window polls the app until it reads connected.
 * Apps that need that platform's API key say so ("Needs an API key") and show
 * a hint before the connect page opens; the key is only ever typed on
 * Composio's page. Nothing in THIS app ever asks for a key, secret or token.
 *
 * ACCOUNTS — one app can hold several accounts, each under a name the person
 * picks ("Work", "Personal"). A card lists them as compact rows (one row when
 * there is one): name, status pill, Rename (inline; Enter saves, Esc cancels),
 * Reconnect when expired / failed / unfinished, and Disconnect (per account,
 * confirmed inline). "Add another account" asks for a name first (the only
 * input besides search — a label, never a secret), then connects and polls
 * until THAT account is connected.
 *
 * Self-contained by design, exactly like desktop/renderer/monitors.js: it
 * injects its own CSS and DOM, talks to the server ONLY through
 * window.aanya.apiRequest (so session/token handling is inherited from main),
 * adds its own sidebar entry, and never touches anything app.js owns. The pure
 * decisions (status words, which button, paging, the poll) live in
 * connectors-apps.js (window.AanyaConnectorApps).
 *
 * Public surface: window.AanyaConnectors = { init, open, close, refresh }.
 * open() closes Monitors and Teach aanya, so only one surface is ever up.
 *
 * SERVER CONTRACT
 *   GET  /connectors/apps?search=&cursor=&limit=  → { configured, apps[], next_cursor, total }
 *        Every connectable app, most popular first, 50 a page; page one
 *        opens with the user's connected / pending / expired apps. next_cursor
 *        is an offset string, passed back as `cursor`.
 *   GET  /connectors/apps/{slug}                   → one app (polled after Connect)
 *   POST /connectors/apps/{slug}/connect   {name?|account_id?} → { slug, redirect_url, name, account_id }
 *   POST /connectors/apps/{slug}/disconnect {account_id?}       → { slug, removed }
 *   POST /connectors/apps/{slug}/accounts/{id}/rename {name}    → { slug, account_id, name }
 *        Optional kind=sign_in|api_key (the All / Sign in / Needs a key filter).
 *   app = { slug, name, logo, description, category,
 *           status: connected|disconnected|pending|expired|failed,
 *           connect: sign_in|api_key, connect_hint, key_help_url,
 *           accounts: [{ id, name, status }], max_accounts }
 *   An older server (404) or one without Composio (configured:false / 503)
 *   gets a calm "not available yet" state, never an empty list.
 *
 * SIZE — pages are APPENDED as the user scrolls (an IntersectionObserver on
 * a sentinel under the list, "Show more" as the fallback); the list is never
 * rebuilt for a new page, and one card is repainted on its own when only that
 * app changed. "All apps" is WINDOWED: it lives in chunks of ~30 cards, and a
 * chunk far from the view is emptied to a same-height blank, so the page
 * holds a few hundred cards and logos at most even after scrolling through
 * all ~1,500. Every click and logo error goes through one delegated listener.
 *
 * WORDING — plain words by default: no slugs, no tool names, no server text.
 * Settings → Developer mode adds the slug / category on each card and the raw
 * error text.
 *
 * CSS — index.html ships a strict Content-Security-Policy (style-src 'self',
 * no 'unsafe-inline') which blocks <style> elements, so applyCss() falls back
 * to CSSStyleSheet.insertRule on an already-loaded same-origin sheet. App
 * logos are <img loading="lazy"> from https://logos.composio.dev, the one
 * remote origin the CSP allows (img-src only).
 */
(function () {
  'use strict';

  // Singleton: a duplicate <script> tag must not build a second surface or
  // steal the public API while the first instance keeps the DOM.
  if (window.AanyaConnectors && window.AanyaConnectors.__installed) return;
  // Loaded without a DOM (scripts/test-viewer.js runs every renderer script in
  // one vm context to catch global-scope clashes): nothing to mount.
  if (typeof document === 'undefined') return;

  var APPS = window.AanyaConnectorApps || null;

  var SURFACE_ID = 'aanya-connectors';
  var NAV_ID = 'aanya-cx-nav';
  var NAV_ITEM_ID = 'aanya-cx-nav-item';
  var STYLE_ID = 'aanya-connectors-style';
  var OPEN_CLASS = 'aanya-cx-open';        // on #app while the surface is up

  var GET_TIMEOUT_MS = 15000;
  var POST_TIMEOUT_MS = 60000;
  var SEARCH_DEBOUNCE_MS = 300;

  // ── state ──────────────────────────────────────────────────────────────

  var state = {
    ready: false,
    open: false,
    cssMode: 'none',
    query: '',              // the search box, as typed
    kind: '',               // the filter: '' (all) | 'sign_in' | 'api_key'
    stale: true,            // re-read the list on the next open
    ro: null,
    apps: {
      // idle | loading | ready | unavailable | error
      status: 'idle',
      configured: true,
      error: null,
      query: '',            // the search the list on screen answers
      kind: '',             // ...and the filter it answers
      total: null,
      list: [],             // every app loaded so far, in arrival order
      bySlug: {},           // slug => app
      seen: {},             // slug => true, de-duplicates appended pages
      inYours: {},          // slug => true when it sits under "Your apps"
      nextCursor: null,
      loadingMore: false,
      moreFailed: false,    // the last page failed: wait for "Show more"
      flows: {},            // slug => { phase, error, poller, url }
      confirm: null,        // { slug, account } awaiting a Disconnect confirmation (account null = all)
      rename: null,         // { slug, accountId, value, error } while an account name is being edited
      busy: {},             // slug => 'connect' | 'disconnect'
      chunks: [],           // "All apps" in windowed chunks: { slugs, el, live }
      rowPx: 0,             // measured height of one card row (for blank chunks)
      cols: 1,              // measured grid columns
    },
  };

  var els = {};
  var seq = APPS ? APPS.createLatest() : null;
  var searchTimer = null;
  var observer = null;

  // ── Developer mode (read-only; app.js owns the setting) ──────────────
  // settingsGet for the starting value, then two live signals: settings:changed
  // pushes, and app.js toggling #tab-live's `hidden` when the setting changes.

  var dev = { on: false, watching: false };
  function devMode() { return dev.on; }
  function watchDevMode(onChange) {
    var set = function (v) { v = !!v; if (v === dev.on) return; dev.on = v; try { onChange(); } catch (e) { /* ignore */ } };
    if (window.aanya && typeof window.aanya.settingsGet === 'function') {
      window.aanya.settingsGet().then(function (st) { set(st && st.devMode); }).catch(function () {});
    }
    if (dev.watching) return;
    dev.watching = true;
    if (window.aanya && typeof window.aanya.onSettingsChanged === 'function') {
      window.aanya.onSettingsChanged(function (st) { if (st && 'devMode' in st) set(st.devMode); });
    }
    var tab = document.getElementById('tab-live');
    if (tab && typeof MutationObserver === 'function') {
      new MutationObserver(function () { set(!tab.hidden); }).observe(tab, { attributes: true, attributeFilter: ['hidden'] });
    }
  }

  // ── small helpers ──────────────────────────────────────────────────────

  function escapeHtml(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function cssEscape(s) {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(s);
    return String(s).replace(/["\\]/g, '\\$&');
  }

  // Glyphs this surface needs that icons.js does not already carry. `icon()`
  // prefers window.Icons, so anything named there (alert, check, external,
  // refresh, search, sidebar, x…) comes from the app's one shared icon set.
  var FALLBACK_ICONS = {
    plug: '<path d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0V8zM12 17v4"/>',
    spinner: '<path d="M12 3.5a8.5 8.5 0 1 1-8.5 8.5"/>',
  };

  function icon(name, size) {
    var I = window.Icons;
    if (I && typeof I[name] === 'function') {
      try { var s = I[name](size); if (s) return s; } catch (e) { /* fall through */ }
    }
    var body = FALLBACK_ICONS[name];
    if (!body) return '';
    var px = size || 16;
    return '<svg xmlns="http://www.w3.org/2000/svg" width="' + px + '" height="' + px + '" viewBox="0 0 24 24" ' +
      'aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" ' +
      'stroke-linejoin="round">' + body + '</svg>';
  }

  // The generic mark for an app with no logo (or one that failed to load).
  function fallbackLogo() {
    return '<svg class="cx-app-logo" xmlns="http://www.w3.org/2000/svg" width="26" height="26" viewBox="0 0 24 24" ' +
      'aria-hidden="true" focusable="false"><path fill="none" stroke="currentColor" stroke-width="1.7" ' +
      'stroke-linecap="round" stroke-linejoin="round" d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0V8zM12 17v4"/></svg>';
  }

  // ── errors ─────────────────────────────────────────────────────────────

  // app.js wraps main-process failures as Error('AANYA_API_ERROR:{...}') —
  // decode the structured fields back out. Not anchored: across the IPC
  // boundary Electron prefixes the message ("Error invoking remote method…").
  function errInfo(err) {
    var kind = err && err.kind;
    var status = err && err.status;
    var message = (err && err.message) || 'Request failed';
    var raw = err && err.raw;
    var m = typeof message === 'string' && message.match(/AANYA_API_ERROR:([\s\S]+)$/);
    if (m) {
      try {
        var p = JSON.parse(m[1]);
        kind = p.kind || kind;
        status = p.status !== undefined ? p.status : status;
        message = p.message || message;
        raw = p.raw || raw;
      } catch (e) { /* keep the raw message */ }
    }
    return { kind: kind, status: status, message: String(raw || message || 'Request failed') };
  }

  // Electron frequently strips the status across IPC, and lib/api.js humanizes
  // a 404 to "That couldn't be found...", so recognise it from the text too.
  function isMissingRoute(i) {
    if (i.status === 404) return true;
    return /\b404\b|no such route|not found|couldn.t be found/i.test(i.message || '');
  }

  function isUnconfigured(i) {
    return i.status === 503 || /\b503\b/.test(i.message || '');
  }

  // A failed action, in plain words; the server's own sentence only in Developer mode.
  function actionErrorText(err) {
    var i = errInfo(err);
    var text;
    if (isUnconfigured(i)) text = 'Connecting apps isn\u2019t available right now.';
    else if (isMissingRoute(i)) text = 'That isn\u2019t available yet.';
    else if (i.status === 401 || i.status === 403 || i.kind === 'auth') text = 'Your sign-in expired. Please sign in again, then try once more.';
    else if (i.kind === 'unreachable' || i.kind === 'offline') text = 'Couldn\u2019t reach aanya. Check your internet connection and try again.';
    else text = 'That didn\u2019t work. Please try again.';
    return devMode() ? text + ' (' + i.message + ')' : text;
  }

  // Why the whole list could not load, as a title + one sentence.
  function loadErrorText(err) {
    var i = errInfo(err);
    var dm = devMode();
    if (i.status === 401 || i.status === 403 || i.kind === 'auth') {
      return { title: 'Sign-in expired', text: 'Please sign in again, then try once more.' };
    }
    if (i.kind === 'unreachable' || i.kind === 'offline') {
      return { title: 'Can\u2019t reach aanya', text: 'Check your internet connection and try again.' + (dm ? ' (' + i.message + ')' : '') };
    }
    if (i.kind === 'locked') return { title: 'aanya is locked', text: 'Unlock aanya and try again.' };
    return { title: 'Couldn\u2019t load your apps', text: dm ? i.message : 'Please try again in a moment.' };
  }

  // ── CSS ────────────────────────────────────────────────────────────────
  //
  // Tokens only — styles.css owns the palette in both themes. The same shapes,
  // spacing and radii as the Monitors surface so the two read as one product.

  var CSS = [
    /* ── sidebar entry ── */
    '.cx-nav{padding:0 8px;flex-shrink:0;}',
    '.cx-nav-item{position:relative;display:flex;align-items:center;gap:8px;width:100%;height:36px;margin-bottom:1px;',
    'text-align:left;padding:0 8px 0 12px;border-radius:10px;overflow:hidden;color:var(--text-dim);}',
    '.cx-nav-item::before{content:"";position:absolute;left:0;top:9px;bottom:9px;width:3px;border-radius:0 3px 3px 0;',
    'background:var(--brand);transform:scaleY(0);transition:transform .2s var(--ease);}',
    '.cx-nav-item:hover{background:var(--hover);color:var(--text);}',
    '.cx-nav-item.is-active{background:var(--active-row);color:var(--text);}',
    '.cx-nav-item.is-active::before{transform:scaleY(1);}',
    '.cx-nav-item .cx-nav-icon{display:grid;place-items:center;flex-shrink:0;color:var(--text-faint);}',
    '.cx-nav-item:hover .cx-nav-icon,.cx-nav-item.is-active .cx-nav-icon{color:var(--brand-ink);}',
    '.cx-nav-item .cx-nav-label{flex:1;min-width:0;font-size:13px;font-weight:550;white-space:nowrap;',
    'overflow:hidden;text-overflow:ellipsis;}',
    '.cx-nav-count{flex-shrink:0;font-size:11px;font-variant-numeric:tabular-nums;color:var(--warn);',
    'background:color-mix(in srgb, var(--warn) 12%, transparent);border:1px solid var(--line);',
    'border-radius:20px;padding:1px 7px 2px;}',
    '.cx-nav-count[hidden]{display:none;}',

    /* ── surface shell (same geometry as #aanya-monitors) ── */
    '#aanya-connectors{position:absolute;top:0;right:0;bottom:0;left:var(--cx-left,268px);z-index:30;',
    'display:flex;flex-direction:column;background:var(--panel);animation:cx-fade .18s var(--ease);}',
    '#aanya-connectors[hidden]{display:none !important;}',
    '@keyframes cx-fade{from{opacity:0;}to{opacity:1;}}',
    '.cx-head{height:48px;flex-shrink:0;display:flex;align-items:center;gap:6px;padding:0 10px 0 16px;',
    'border-bottom:1px solid var(--line-soft);background:color-mix(in srgb, var(--bg) 86%, transparent);',
    '-webkit-app-region:drag;}',
    '.cx-head > *{-webkit-app-region:no-drag;}',
    '#app.sidebar-collapsed .cx-head{padding-left:84px;}',
    '.cx-head-mark{width:28px;height:28px;flex-shrink:0;border-radius:9px;display:grid;place-items:center;',
    'background:var(--panel);border:1px solid var(--line);color:var(--text);}',
    '.cx-head-titles{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:1px;}',
    '.cx-head-title{font-size:13.5px;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.cx-head-sub{font-size:11px;color:var(--text-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.cx-head-sub[hidden]{display:none;}',
    '.cx-iconbtn{width:30px;height:30px;flex-shrink:0;border-radius:9px;display:grid;place-items:center;',
    'color:var(--text-dim);}',
    '.cx-iconbtn:hover{background:var(--panel-2);color:var(--text);}',
    '.cx-iconbtn:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.cx-iconbtn:disabled{opacity:.5;}',
    '.cx-iconbtn.is-spinning svg{animation:cx-spin .9s linear infinite;}',
    '@keyframes cx-spin{to{transform:rotate(360deg);}}',
    '.cx-sidebar-toggle{display:none;}',
    '#app.sidebar-collapsed .cx-head .cx-sidebar-toggle{display:grid;}',

    '.cx-body{flex:1;min-height:0;overflow-y:auto;padding:18px 26px 48px;}',

    /* Search — same quiet field as the conversation filter (#convo-filter). */
    '.cx-search{position:relative;margin:0 0 18px;max-width:420px;}',
    '.cx-search[hidden]{display:none !important;}',
    '.cx-search input{display:block;width:100%;height:34px;background:var(--panel-2);',
    'border:1px solid var(--line-strong);border-radius:var(--r-sm);padding:0 34px 0 32px;',
    'font-size:13px;color:var(--text);outline:none;',
    'transition:border-color var(--dur-fast) var(--ease);}',
    '.cx-search input::placeholder{color:var(--text-faint);}',
    '.cx-search input::-webkit-search-cancel-button,.cx-search input::-webkit-search-decoration{-webkit-appearance:none;appearance:none;}',
    '.cx-search input:focus,.cx-search input:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;border-color:transparent;}',
    '.cx-search-icon{position:absolute;left:10px;top:50%;transform:translateY(-50%);color:var(--text-faint);',
    'pointer-events:none;display:grid;place-items:center;}',
    '.cx-search-clear{position:absolute;right:4px;top:50%;transform:translateY(-50%);width:26px;height:26px;',
    'border-radius:7px;display:grid;place-items:center;color:var(--text-faint);}',
    '.cx-search-clear:hover{background:var(--hover);color:var(--text);}',
    '.cx-search-clear:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.cx-search-clear[hidden]{display:none !important;}',

    /* While the surface is up, no conversation row may still read as selected. */
    '#app.aanya-cx-open #convo-list .convo-item.active{background:transparent;}',
    '#app.aanya-cx-open #convo-list .convo-item.active::before{transform:scaleY(0);}',
    '#app.aanya-cx-open #convo-list .convo-item.active .ci-title{color:var(--text-dim);font-weight:400;}',

    /* A re-read that failed while the list is on screen: say so, keep the list. */
    '.cx-banner{display:flex;align-items:flex-start;gap:8px;margin:0 0 14px;padding:9px 11px;',
    'font-size:12px;line-height:1.5;color:var(--danger);background:var(--danger-soft);border:1px solid var(--danger-soft);',
    'border-radius:10px;max-width:72ch;overflow-wrap:anywhere;}',
    '.cx-banner[hidden]{display:none !important;}',
    '.cx-banner svg{flex-shrink:0;margin-top:1px;}',
    '.cx-banner-text{flex:1;min-width:0;}',

    /* ── buttons ── */
    '.cx-btn{height:30px;padding:0 13px;border-radius:9px;border:1px solid var(--line-strong);background:var(--panel);',
    'font-size:12px;font-weight:550;color:var(--text-dim);display:inline-flex;align-items:center;gap:6px;',
    'white-space:nowrap;}',
    '.cx-btn:hover{background:var(--panel-2);color:var(--text);}',
    '.cx-btn:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.cx-btn:disabled{opacity:.55;}',
    '.cx-btn:disabled:hover{background:var(--panel);color:var(--text-dim);}',
    '.cx-btn svg{flex-shrink:0;}',
    '.cx-btn.is-busy svg{animation:cx-spin .9s linear infinite;}',
    '.cx-btn-primary{border-color:var(--brand-line);background:var(--brand-soft);color:var(--brand-ink);}',
    '.cx-btn-primary:hover{background:color-mix(in srgb, var(--brand) 20%, transparent);color:var(--text);}',
    '.cx-btn-primary:disabled:hover{background:var(--brand-soft);color:var(--brand-ink);}',
    '.cx-btn-quiet{border-color:transparent;background:none;color:var(--text-faint);font-weight:400;}',
    '.cx-btn-quiet:hover{background:var(--hover);color:var(--text-dim);}',
    '.cx-btn-danger{border-color:var(--danger-soft);background:var(--danger-soft);color:var(--danger);}',
    '.cx-btn-danger:hover{background:color-mix(in srgb, var(--danger) 20%, transparent);color:var(--danger);}',

    /* ── the list ── */
    '.cx-lede{margin:0 0 16px 2px;font-size:12.5px;line-height:1.5;color:var(--text-dim);max-width:64ch;}',
    '.cx-sub{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;',
    'color:var(--text-faint);margin:22px 0 10px 2px;}',
    '.cx-lede + .cx-sub{margin-top:0;}',
    '.cx-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,260px),1fr));gap:12px;min-width:0;}',
    '.cx-sub[hidden],.cx-grid[hidden],.cx-empty[hidden],.cx-more[hidden]{display:none !important;}',
    '.cx-empty{font-size:12.5px;color:var(--text-faint);margin:2px 0 0 2px;}',
    '.cx-more{display:flex;justify-content:center;margin-top:16px;}',
    '.cx-sentinel{height:1px;}',
    '.cx-chunks{display:flex;flex-direction:column;gap:12px;min-width:0;}',
    '.cx-chunks[hidden]{display:none !important;}',

    /* ── an app card ── */
    '.cx-app{display:flex;flex-direction:column;gap:12px;min-width:0;padding:14px;border-radius:var(--r-lg);',
    'border:1px solid var(--line);background:var(--bg-elevated);box-shadow:var(--shadow-sm);',
    'transition:border-color var(--dur) var(--ease);}',
    '.cx-app:hover{border-color:var(--brand-line);}',
    '.cx-app-top{display:flex;align-items:flex-start;gap:12px;min-width:0;}',
    '.cx-app-icon{width:40px;height:40px;flex-shrink:0;border-radius:12px;display:grid;place-items:center;',
    'background:var(--panel);border:1px solid var(--line);color:var(--text);}',
    '.cx-app-logo{display:block;width:26px;height:26px;object-fit:contain;}',
    '.cx-app-titles{flex:1;min-width:0;display:flex;flex-direction:column;gap:4px;}',
    '.cx-app-name{font-size:13.5px;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.cx-app-desc{font-size:12px;line-height:1.4;color:var(--text-faint);display:-webkit-box;-webkit-box-orient:vertical;',
    '-webkit-line-clamp:2;overflow:hidden;}',
    '.cx-app-dev{font-family:var(--font-mono);font-size:10.5px;color:var(--text-faint);}',
    '.cx-pill{align-self:flex-start;display:inline-flex;align-items:center;gap:6px;font-size:11px;line-height:1;',
    'color:var(--text-dim);background:var(--panel-2);border:1px solid var(--line);border-radius:20px;padding:3px 8px 4px;',
    'white-space:nowrap;}',
    '.cx-dot{width:6px;height:6px;border-radius:50%;flex-shrink:0;background:transparent;box-shadow:inset 0 0 0 1.5px var(--line-strong);}',
    '.cx-pill.is-connected{color:var(--success);border-color:color-mix(in srgb, var(--success) 30%, transparent);',
    'background:color-mix(in srgb, var(--success) 12%, transparent);}',
    '.cx-pill.is-connected .cx-dot{background:var(--success);box-shadow:none;}',
    '.cx-pill.is-partial{color:var(--warn);border-color:color-mix(in srgb, var(--warn) 30%, transparent);',
    'background:color-mix(in srgb, var(--warn) 12%, transparent);}',
    '.cx-pill.is-partial .cx-dot{background:var(--warn);box-shadow:none;}',
    '.cx-pill.is-error{color:var(--danger);border-color:var(--danger-soft);background:var(--danger-soft);}',
    '.cx-pill.is-error .cx-dot{background:var(--danger);box-shadow:none;}',
    '.cx-app-msg{display:flex;align-items:flex-start;gap:8px;font-size:12px;line-height:1.45;color:var(--text-dim);}',
    '.cx-app-msg svg{flex-shrink:0;margin-top:1px;}',
    '.cx-app-msg.is-busy svg{animation:cx-spin .9s linear infinite;color:var(--brand-ink);}',
    '.cx-app-msg.is-error{color:var(--danger);}',
    '.cx-app-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:auto;}',
    '.cx-app-tags{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;}',
    '.cx-tag{display:inline-flex;align-items:center;font-size:11px;line-height:1;color:var(--text-faint);',
    'border:1px dashed var(--line-strong);border-radius:20px;padding:3px 8px 4px;white-space:nowrap;}',
    '.cx-app-msg.is-key svg{color:var(--text-faint);}',

    /* ── accounts on a card ── */
    '.cx-accts{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:10px;min-width:0;container-type:inline-size;}',
    '.cx-app{position:relative;}',
    '.cx-app.is-open{z-index:5;border-color:var(--line-strong);}',
    '.cx-accts-toggle{display:flex;align-items:center;gap:8px;width:100%;min-height:34px;margin-top:auto;padding:5px 8px 5px 10px;',
    'border:1px solid var(--line);border-radius:10px;background:transparent;color:var(--text);font:inherit;font-size:12.5px;',
    'cursor:pointer;text-align:left;transition:background-color var(--dur-fast) var(--ease),border-color var(--dur-fast) var(--ease);}',
    '.cx-accts-toggle:hover{background:var(--hover);border-color:var(--line-strong);}',
    '.cx-accts-toggle:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.cx-accts-toggle{min-width:0;overflow:hidden;}',
    '.cx-accts-count{font-weight:550;white-space:nowrap;flex-shrink:0;}',
    // The status gives way first: it shortens with an ellipsis before anything is pushed out.
    '.cx-accts-toggle .cx-pill{flex:0 1 auto;align-self:center;min-width:0;white-space:nowrap;overflow:hidden;}',
    '.cx-accts-toggle .cx-pill .cx-dot{flex-shrink:0;}',
    '.cx-accts-status{min-width:0;overflow:hidden;text-overflow:ellipsis;}',
    '.cx-accts-view{margin-left:auto;padding-left:4px;flex:0 1000 auto;min-width:0;overflow:hidden;white-space:nowrap;color:var(--text-dim);font-size:12px;}',
    '.cx-accts-chev{display:grid;place-items:center;flex-shrink:0;color:var(--text-faint);transition:transform var(--dur-fast) var(--ease);}',
    '.cx-accts-chev.is-open{transform:rotate(180deg);}',
    '.cx-accts-pop{position:absolute;left:-1px;right:-1px;top:calc(100% - 10px);z-index:6;display:flex;flex-direction:column;gap:10px;',
    'padding:6px 14px 14px;border:1px solid var(--line-strong);border-top:0;border-radius:0 0 var(--r-lg) var(--r-lg);',
    'background:var(--bg-elevated);box-shadow:var(--shadow-md);}',
    '.cx-accts-pop .cx-accts.is-single{border:1px solid var(--line);}',
    '.cx-accts-pop .cx-accts.is-single .cx-acct{padding:5px 6px 5px 10px;}',
    '@container (max-width: 330px){.cx-acct-actions{flex-basis:100%;justify-content:flex-end;}}',
    '.cx-accts.is-single{border:0;}',
    '.cx-acct{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;padding:5px 6px 5px 10px;min-height:34px;min-width:0;}',
    '.cx-accts.is-single .cx-acct{padding:0;}',
    '.cx-acct + .cx-acct{border-top:1px solid var(--line-soft);}',
    '.cx-acct-name{flex:1 1 auto;min-width:0;font-size:12.5px;font-weight:550;color:var(--text);white-space:nowrap;',
    'overflow:hidden;text-overflow:ellipsis;}',
    '.cx-acct-actions{display:flex;align-items:center;gap:2px;margin-left:auto;}',
    '.cx-acct-err{flex-basis:100%;font-size:11.5px;line-height:1.4;color:var(--danger);}',
    '.cx-pill.is-sm{font-size:10.5px;padding:2px 7px 3px;gap:5px;}',
    '.cx-btn-sm{height:24px;padding:0 8px;font-size:11.5px;border-radius:7px;}',
    '.cx-name-field{display:flex;flex-direction:column;gap:5px;min-width:0;}',
    '.cx-name-label{font-size:12px;font-weight:550;color:var(--text-dim);}',
    '.cx-name-input{display:block;width:100%;height:30px;padding:0 10px;border-radius:var(--r-sm);',
    'border:1px solid var(--line-strong);background:var(--panel-2);font-size:13px;color:var(--text);outline:none;}',
    '.cx-name-input::placeholder{color:var(--text-faint);}',
    '.cx-name-input:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;border-color:transparent;}',
    '.cx-acct-input{flex:1 1 140px;width:auto;min-width:0;height:26px;font-size:12.5px;}',

    /* ── the filter: All / Sign in / Needs a key ── */
    '.cx-filter{display:inline-flex;gap:2px;padding:2px;margin:-6px 0 18px;border:1px solid var(--line);',
    'border-radius:10px;background:var(--panel-2);}',
    '.cx-filter[hidden]{display:none !important;}',
    '.cx-filter-btn{height:26px;padding:0 11px;border-radius:8px;font-size:12px;font-weight:550;color:var(--text-dim);}',
    '.cx-filter-btn:hover{color:var(--text);}',
    '.cx-filter-btn[aria-pressed="true"]{background:var(--bg-elevated);color:var(--text);box-shadow:var(--shadow-sm);}',
    '.cx-filter-btn:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',

    /* ── whole-surface states + skeletons ── */
    '.cx-state{display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:64px 24px;',
    'color:var(--text-faint);}',
    '.cx-state-icon{display:grid;place-items:center;width:44px;height:44px;border-radius:14px;background:var(--panel-2);',
    'border:1px solid var(--line);color:var(--text-dim);margin-bottom:6px;}',
    '.cx-state.is-error .cx-state-icon{color:var(--danger);border-color:var(--danger-soft);background:var(--danger-soft);}',
    '.cx-state-title{font-size:14px;font-weight:600;color:var(--text-dim);}',
    '.cx-state-text{font-size:12.5px;line-height:1.5;max-width:440px;overflow-wrap:anywhere;}',
    '.cx-state-actions{margin-top:10px;display:flex;gap:8px;}',
    '.cx-skel{height:132px;border:1px solid var(--line);border-radius:var(--r-lg);',
    'background:linear-gradient(90deg,var(--panel-2) 25%,var(--hover) 37%,var(--panel-2) 63%);',
    'background-size:400% 100%;animation:cx-shimmer 1.4s ease-in-out infinite;}',
    '@keyframes cx-shimmer{0%{background-position:100% 0;}100%{background-position:0 0;}}',
  ].join('');

  function findAccessibleSheet() {
    var sheets = document.styleSheets;
    for (var i = 0; i < sheets.length; i++) {
      try {
        if (sheets[i].cssRules) return sheets[i];
      } catch (e) { /* cross-origin sheet — not usable */ }
    }
    return null;
  }

  // Split a stylesheet into top-level rules: insertRule accepts exactly one rule
  // per call. Handles nested blocks, strings and comments.
  function splitTopLevelRules(css) {
    var rules = [];
    var depth = 0;
    var quote = null;
    var buf = '';
    for (var i = 0; i < css.length; i++) {
      var ch = css[i];
      if (quote) {
        buf += ch;
        if (ch === '\\') { buf += css[++i] || ''; continue; }
        if (ch === quote) quote = null;
        continue;
      }
      if (ch === '"' || ch === "'") { quote = ch; buf += ch; continue; }
      if (ch === '/' && css[i + 1] === '*') {
        var end = css.indexOf('*/', i + 2);
        i = end < 0 ? css.length : end + 1;
        continue;
      }
      if (ch === '{') { depth++; buf += ch; continue; }
      if (ch === '}') {
        depth--;
        buf += ch;
        if (depth <= 0) {
          var r = buf.trim();
          if (r) rules.push(r);
          buf = '';
          depth = 0;
        }
        continue;
      }
      buf += ch;
    }
    var tail = buf.trim();
    if (tail) rules.push(tail);
    return rules;
  }

  function applyCss() {
    var existing = document.getElementById(STYLE_ID);
    if (existing) existing.remove();

    var el = document.createElement('style');
    el.id = STYLE_ID;
    el.textContent = CSS;
    (document.head || document.documentElement).appendChild(el);
    if (el.sheet && el.sheet.cssRules && el.sheet.cssRules.length > 0) {
      state.cssMode = 'style-element';
      return state.cssMode;
    }
    // Blocked by the page's CSP — CSSOM insertion into an already-loaded
    // same-origin sheet is permitted.
    el.remove();
    var sheet = findAccessibleSheet();
    if (!sheet) { state.cssMode = 'none'; return state.cssMode; }
    var rules = splitTopLevelRules(CSS);
    var applied = 0;
    for (var i = 0; i < rules.length; i++) {
      try { sheet.insertRule(rules[i], sheet.cssRules.length); applied++; } catch (e) { /* skip */ }
    }
    state.cssMode = applied ? 'insertRule' : 'none';
    return state.cssMode;
  }

  // ── requests ───────────────────────────────────────────────────────────

  function request(method, path, body, timeoutMs) {
    if (!(window.aanya && typeof window.aanya.apiRequest === 'function')) {
      return Promise.reject(Object.assign(new Error('aanya\u2019s API bridge is unavailable in this window.'), { kind: 'offline' }));
    }
    var payload = { method: method, path: path };
    if (body !== undefined) payload.body = body;
    var call = window.aanya.apiRequest(payload);
    // Never leave a button busy forever if the bridge stops answering.
    var timeout = new Promise(function (_res, rej) {
      setTimeout(function () {
        rej(Object.assign(new Error('The request timed out.'), { kind: 'unreachable' }));
      }, timeoutMs || GET_TIMEOUT_MS);
    });
    return Promise.race([call, timeout]).then(function (res) {
      return res && res.data !== undefined ? res.data : res;
    });
  }

  function openExternal(url) {
    try {
      if (window.aanya && typeof window.aanya.openExternal === 'function') {
        window.aanya.openExternal(url);
        return true;
      }
    } catch (e) { /* fall through */ }
    try { window.open(url, '_blank', 'noopener'); return true; } catch (e) { return false; }
  }

  // ── the app list: data ─────────────────────────────────────────────────

  function queryText() { return String(state.query || '').trim(); }

  function appBySlug(slug) {
    return Object.prototype.hasOwnProperty.call(state.apps.bySlug, slug) ? state.apps.bySlug[slug] : null;
  }

  function setApp(app) {
    if (!app || !app.slug || !appBySlug(app.slug)) return;
    state.apps.bySlug[app.slug] = app;
    state.apps.list = APPS.replaceApp(state.apps.list, app);
  }

  function appFlow(slug) {
    var f = state.apps.flows[slug];
    // phase: idle | naming | keyhint | waiting | connected | failed | timeout
    // target: what is being connected { mode: first|new|reconnect, name, accountId }
    if (!f) {
      f = { phase: 'idle', error: null, poller: null, url: null, target: null, draft: '', draftError: null };
      state.apps.flows[slug] = f;
    }
    return f;
  }

  function resetList() {
    state.apps.list = [];
    state.apps.bySlug = {};
    state.apps.seen = {};
    state.apps.inYours = {};
    state.apps.nextCursor = null;
    state.apps.loadingMore = false;
    state.apps.moreFailed = false;
    state.apps.confirm = null;        // these point at cards that are about to go
    state.apps.rename = null;
    dropChunks();
  }

  // Record a page; returns only the apps new on screen, split by section.
  // Which section an app sits in is decided once, on arrival, so connecting
  // one later does not make its card jump.
  function addApps(apps) {
    var fresh = APPS.freshApps(state.apps.seen, apps);
    var parts = APPS.partitionApps(fresh);
    for (var i = 0; i < fresh.length; i++) {
      state.apps.list.push(fresh[i]);
      state.apps.bySlug[fresh[i].slug] = fresh[i];
    }
    for (var j = 0; j < parts.yours.length; j++) state.apps.inYours[parts.yours[j].slug] = true;
    return parts;
  }

  // Page one for the current search. 'silent' keeps the list on screen until
  // the answer lands (a refresh, a new search over an existing list).
  function loadApps(opts) {
    if (!APPS) { state.apps.status = 'unavailable'; render(); return Promise.resolve(null); }
    var q = queryText();
    var kind = state.kind;
    var token = seq.next();
    state.apps.loadingMore = false;            // a page still in flight is now stale
    var silent = !!(opts && opts.silent) && state.apps.status === 'ready';
    if (!silent) {
      state.apps.status = 'loading';
      state.apps.error = null;
      render();
    }
    setRefreshSpinning(true);
    var stale = function () { return !seq.isLatest(token) || q !== queryText() || kind !== state.kind; };
    return request('GET', APPS.appsPath({ search: q, kind: kind }))
      .then(function (data) {
        // A newer search owns the screen, or the box / filter no longer says this.
        if (stale()) return null;
        setRefreshSpinning(false);
        showBanner(null);
        var res = APPS.normalizeAppsResponse(data);
        state.apps.configured = res.configured;
        state.apps.query = q;
        state.apps.kind = kind;
        resetList();
        if (!res.configured) {
          state.apps.status = 'unavailable';
        } else {
          state.apps.status = 'ready';
          state.apps.error = null;
          state.apps.total = typeof (data && data.total) === 'number' ? data.total : null;
          addApps(res.apps);
          state.apps.nextCursor = res.nextCursor;
        }
        render();
        return null;
      })
      .catch(function (err) {
        if (stale()) return null;
        setRefreshSpinning(false);
        var i = errInfo(err);
        if (isMissingRoute(i) || isUnconfigured(i)) {
          // An older server, or no Composio here: not news, not an error.
          state.apps.status = 'unavailable';
          state.apps.configured = false;
          resetList();
        } else if (silent) {
          // Keep the list the user is reading; never let a failed re-read pass as fresh.
          showBanner('Couldn\u2019t recheck just now \u2014 this is the last list aanya read.' + (devMode() ? ' ' + i.message : ''));
          return null;
        } else {
          state.apps.status = 'error';
          state.apps.error = err;
          resetList();
        }
        render();
        return null;
      });
  }

  // The next page, appended. One at a time; dropped if the search changed.
  function loadMore() {
    var a = state.apps;
    if (!APPS || a.status !== 'ready' || !a.nextCursor || a.loadingMore) return Promise.resolve(null);
    var q = a.query;
    var kind = a.kind;
    var token = seq.next();
    a.loadingMore = true;
    a.moreFailed = false;
    updateMore();
    var stale = function () { return !seq.isLatest(token) || q !== a.query || kind !== a.kind; };
    return request('GET', APPS.appsPath({ search: q, kind: kind, cursor: a.nextCursor }))
      .then(function (data) {
        if (stale()) return null;
        var res = APPS.normalizeAppsResponse(data);
        a.loadingMore = false;
        a.nextCursor = res.nextCursor;
        appendCards(addApps(res.apps));
        updateMore();
        rearmSentinel();
        return null;
      })
      .catch(function () {
        if (stale()) return null;
        // Stop loading on scroll until the user asks: "Show more" is the retry.
        a.loadingMore = false;
        a.moreFailed = true;
        updateMore();
        return null;
      });
  }

  function scheduleSearch(ms) {
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
    // Nothing changed (e.g. a trailing space): keep what is on screen.
    if (state.apps.status === 'ready' && queryText() === state.apps.query && state.kind === state.apps.kind) return;
    searchTimer = setTimeout(function () {
      searchTimer = null;
      loadApps({ silent: state.apps.status === 'ready' });
    }, ms || 0);
  }

  // ── the app list: rendering ────────────────────────────────────────────

  function logoHtml(app) {
    if (!app.logo) return fallbackLogo();
    return '<img class="cx-app-logo" src="' + escapeHtml(app.logo) + '" alt="" width="26" height="26" ' +
      'loading="lazy" decoding="async" referrerpolicy="no-referrer" draggable="false">';
  }

  // Who a connect is for, in words: "Gmail" or "Gmail (Work)".
  // Who a connect is for, in words: "Gmail", or "Gmail (Work)" when a named
  // account is being added or reconnected.
  function whoLabel(app, f) {
    var t = f && f.target;
    return app.name + (t && t.mode !== 'first' && t.name ? ' (' + t.name + ')' : '');
  }

  function messageHtml(app, f) {
    var who = escapeHtml(whoLabel(app, f));
    if (f.phase === 'keyhint') {
      return '<div class="cx-app-msg is-key" role="status">' + icon('alert', 14) +
        '<span>' + escapeHtml(APPS.keyHint(app)) + '</span></div>';
    }
    if (f.phase === 'waiting') {
      return '<div class="cx-app-msg is-busy" role="status">' + icon('spinner', 14) + '<span>' + (APPS.needsKey(app)
        ? 'Finish connecting ' + who + ' on the connect page in your browser.'
        : 'Finish signing in to ' + who + ' in your browser.') + '</span></div>';
    }
    if (f.phase === 'timeout') {
      return '<div class="cx-app-msg" role="status">' + icon('alert', 14) + '<span>Didn’t finish? Try again.</span></div>';
    }
    if (f.phase === 'failed') {
      return '<div class="cx-app-msg is-error" role="status">' + icon('alert', 14) +
        '<span>' + who + ' didn’t connect. Try again.</span></div>';
    }
    if (f.phase === 'connected') {
      return '<div class="cx-app-msg" role="status">' + icon('check', 14) +
        '<span>Connected. aanya can use ' + who + ' now.</span></div>';
    }
    if (f.error) {
      return '<div class="cx-app-msg is-error" role="alert">' + icon('alert', 14) + '<span>' + escapeHtml(f.error) + '</span></div>';
    }
    return '';
  }

  function actBtn(app, act, cls, label, extra, acctId) {
    return '<button type="button" class="cx-btn' + (cls ? ' ' + cls : '') + '" data-cx-app="' + escapeHtml(app.slug) + '"' +
      (acctId ? ' data-cx-acct="' + escapeHtml(acctId) + '"' : '') +
      ' data-cx-app-act="' + act + '"' + (extra || '') + '>' + label + '</button>';
  }

  // The name field for a new account. The ONLY input on a card: a label the
  // person chooses — never a key, secret or token.
  function nameFieldHtml(app, f) {
    return '<label class="cx-name-field">' +
      '<span class="cx-name-label">Name this account</span>' +
      '<input type="text" class="cx-name-input" data-cx-app="' + escapeHtml(app.slug) + '" data-cx-name="new" ' +
        'maxlength="40" placeholder="Work" autocomplete="off" autocapitalize="words" spellcheck="false" ' +
        'value="' + escapeHtml(f.draft || '') + '">' +
      '</label>' +
      (f.draftError ? '<div class="cx-app-msg is-error" role="alert">' + icon('alert', 14) + '<span>' + escapeHtml(f.draftError) + '</span></div>' : '');
  }

  function actionsHtml(app, f) {
    var name = escapeHtml(app.name);
    var busy = state.apps.busy[app.slug];
    var dis = busy ? ' disabled' : '';
    var accounts = app.accounts || [];
    if (f.phase === 'keyhint') {
      return '<div class="cx-app-actions">' +
        actBtn(app, 'continue', 'cx-btn-primary', 'Continue', ' aria-label="Continue to connect ' + name + '"') +
        (app.key_help_url ? actBtn(app, 'key-help', 'cx-btn-quiet', icon('external', 13) + 'Where do I find it?') : '') +
        actBtn(app, 'cancel', 'cx-btn-quiet', 'Cancel') +
        '</div>';
    }
    if (f.phase === 'naming') {
      return '<div class="cx-app-actions">' +
        actBtn(app, 'name-continue', 'cx-btn-primary', 'Continue', ' aria-label="Continue to connect another ' + name + ' account"') +
        actBtn(app, 'cancel', 'cx-btn-quiet', 'Cancel') +
        '</div>';
    }
    if (f.phase === 'waiting') {
      return '<div class="cx-app-actions">' +
        actBtn(app, 'reopen', '', icon('external', 13) + 'Open sign-in again') +
        actBtn(app, 'cancel', 'cx-btn-quiet', 'Cancel') +
        '</div>';
    }
    var retry = (f.phase === 'timeout' || f.phase === 'failed') && f.target;
    var html = '<div class="cx-app-actions">';
    if (!accounts.length) {
      // No accounts yet: one Connect (the server names it "Account 1"; it can
      // be renamed afterwards).
      var cf = state.apps.confirm;
      if (cf && cf.slug === app.slug && !cf.account) {
        return '<div class="cx-app-actions">' +
          '<span class="cx-app-msg">Disconnect ' + name + '?</span>' +
          actBtn(app, 'confirm-cancel', 'cx-btn-quiet', 'Cancel') +
          actBtn(app, 'disconnect', 'cx-btn-danger', 'Disconnect') +
          '</div>';
      }
      var label = retry ? 'Try again' : APPS.connectLabel(app.status);
      if (label) {
        html += actBtn(app, retry ? 'retry' : 'connect', 'cx-btn-primary' + (busy === 'connect' ? ' is-busy' : ''),
          busy === 'connect' ? icon('spinner', 14) + 'Opening sign-in' : escapeHtml(label),
          dis + ' aria-label="' + escapeHtml(label) + ' ' + name + '"');
      }
      // An older server reports a connection without accounts: still removable.
      if (APPS.canDisconnect(app.status)) {
        html += actBtn(app, 'ask-disconnect', (label ? 'cx-btn-quiet' : '') + (busy === 'disconnect:' ? ' is-busy' : ''),
          busy === 'disconnect:' ? icon('spinner', 14) + 'Disconnecting' : 'Disconnect', dis + ' aria-label="Disconnect ' + name + '"');
      }
      return html + '</div>';
    }
    if (retry) {
      html += actBtn(app, 'retry', 'cx-btn-primary' + (busy === 'connect' ? ' is-busy' : ''),
        busy === 'connect' ? icon('spinner', 14) + 'Opening sign-in' : 'Try again', dis);
    } else if (busy === 'connect') {
      html += actBtn(app, 'retry', 'cx-btn-primary is-busy', icon('spinner', 14) + 'Opening sign-in', ' disabled');
    }
    if (APPS.canAddAccount(app)) {
      html += actBtn(app, 'add', 'cx-btn-quiet cx-btn-sm', '+ Add another account', dis + ' aria-label="Add another ' + name + ' account"');
    }
    return html === '<div class="cx-app-actions">' ? '' : html + '</div>';
  }

  // One compact line per account: name, its own pill, and its actions. A
  // card with a single account shows just that one line.
  function accountRowHtml(app, acct) {
    var busy = state.apps.busy[app.slug];
    var dis = busy ? ' disabled' : '';
    var nm = escapeHtml(acct.name);
    var r = state.apps.rename;
    var cf = state.apps.confirm;
    var head = '<div class="cx-acct" data-cx-acct-row="' + escapeHtml(acct.id) + '">';
    if (r && r.slug === app.slug && r.accountId === acct.id) {
      return head +
        '<input type="text" class="cx-name-input cx-acct-input" data-cx-app="' + escapeHtml(app.slug) + '" data-cx-acct="' +
          escapeHtml(acct.id) + '" data-cx-name="rename" maxlength="40" autocomplete="off" spellcheck="false" ' +
          'aria-label="New name for ' + nm + '" value="' + escapeHtml(r.value) + '">' +
        '<span class="cx-acct-actions">' +
          actBtn(app, 'rename-save', 'cx-btn-sm cx-btn-primary' + (busy === 'rename' ? ' is-busy' : ''),
            busy === 'rename' ? icon('spinner', 13) + 'Saving' : 'Save', dis, acct.id) +
          actBtn(app, 'rename-cancel', 'cx-btn-sm cx-btn-quiet', 'Cancel', '', acct.id) +
        '</span>' +
        (r.error ? '<span class="cx-acct-err" role="alert">' + escapeHtml(r.error) + '</span>' : '') +
        '</div>';
    }
    if (cf && cf.slug === app.slug && cf.account === acct.id) {
      return head +
        '<span class="cx-acct-name">Disconnect ' + nm + '?</span>' +
        '<span class="cx-acct-actions">' +
          actBtn(app, 'confirm-cancel', 'cx-btn-sm cx-btn-quiet', 'Cancel', '', acct.id) +
          actBtn(app, 'disconnect', 'cx-btn-sm cx-btn-danger', 'Disconnect', '', acct.id) +
        '</span></div>';
    }
    var st = APPS.accountStatusInfo(acct.status);
    var acts = APPS.accountActions(acct);
    var html = head +
      '<span class="cx-acct-name" title="' + nm + '">' + nm + '</span>' +
      '<span class="cx-pill is-sm ' + st.cls + '"><span class="cx-dot"></span>' + escapeHtml(st.label) + '</span>' +
      '<span class="cx-acct-actions">';
    if (acts.indexOf('reconnect') !== -1) {
      html += actBtn(app, 'reconnect', 'cx-btn-sm cx-btn-primary', 'Reconnect', dis + ' aria-label="Reconnect ' + nm + '"', acct.id);
    }
    html += actBtn(app, 'rename', 'cx-btn-sm cx-btn-quiet', 'Rename', dis + ' aria-label="Rename ' + nm + '"', acct.id);
    html += actBtn(app, 'ask-disconnect', 'cx-btn-sm cx-btn-quiet' + (busy === 'disconnect:' + acct.id ? ' is-busy' : ''),
      busy === 'disconnect:' + acct.id ? icon('spinner', 13) + 'Disconnecting' : 'Disconnect',
      dis + ' aria-label="Disconnect ' + nm + '"', acct.id);
    return html + '</span></div>';
  }

  function accountsHtml(app) {
    var accounts = app.accounts || [];
    if (!accounts.length) return '';
    var html = '<div class="cx-accts' + (accounts.length === 1 ? ' is-single' : '') + '" role="list" aria-label="' +
      escapeHtml(app.name) + ' accounts">';
    for (var i = 0; i < accounts.length; i++) html += accountRowHtml(app, accounts[i]);
    return html + '</div>';
  }

  function cardHtml(app) {
    var f = appFlow(app.slug);
    var hasAccounts = (app.accounts || []).length > 0;
    var st = APPS.appStatusInfo(f.phase === 'waiting' ? 'pending' : app.status);
    var dev = devMode()
      ? '<span class="cx-app-dev">' + escapeHtml(app.slug + (app.category ? ' · ' + app.category : '')) + '</span>'
      : '';
    // With accounts, each row carries its own status; the card-level pill
    // would only repeat it.
    var pill = hasAccounts ? '' : '<span class="cx-pill ' + st.cls + '"><span class="cx-dot"></span>' + escapeHtml(st.label) + '</span>';
    var tag = APPS.needsKey(app) ? '<span class="cx-tag" title="' + escapeHtml(APPS.keyHint(app)) + '">Needs an API key</span>' : '';
    return '<div class="cx-app' + (hasAccounts && accountsOpen(app, f) ? ' is-open' : '') + '" data-cx-app-card="' + escapeHtml(app.slug) + '">' +
      '<div class="cx-app-top">' +
        '<span class="cx-app-icon">' + logoHtml(app) + '</span>' +
        '<span class="cx-app-titles">' +
          '<span class="cx-app-name" title="' + escapeHtml(app.name) + '">' + escapeHtml(app.name) + '</span>' +
          (app.description ? '<span class="cx-app-desc" title="' + escapeHtml(app.description) + '">' + escapeHtml(app.description) + '</span>' : '') +
          dev +
          (pill || tag ? '<span class="cx-app-tags">' + pill + tag + '</span>' : '') +
        '</span>' +
      '</div>' +
      (hasAccounts ? accountsSummaryHtml(app, f) : '') +
      (hasAccounts
        // The list floats under the card, so opening it never changes the
        // height of this card or the ones beside it.
        ? (accountsOpen(app, f)
            ? '<div class="cx-accts-pop" role="group" aria-label="' + escapeHtml(app.name) + ' accounts">' +
                accountsHtml(app) +
                (f.phase === 'naming' ? nameFieldHtml(app, f) : '') +
                messageHtml(app, f) +
                actionsHtml(app, f) +
              '</div>'
            : '')
        : (f.phase === 'naming' ? nameFieldHtml(app, f) : '') + messageHtml(app, f) + actionsHtml(app, f)) +
      '</div>';
  }

  // A card with accounts shows one line: how many, whether any needs
  // attention, and a control that opens the list.
  function accountsOpen(app, f) {
    if (state.apps.openAccts === app.slug) return true;
    // Something in progress on this card must stay in view.
    var r = state.apps.rename, cf = state.apps.confirm;
    if (f.phase && f.phase !== 'idle' && f.phase !== 'connected') return true;
    return !!((r && r.slug === app.slug) || (cf && cf.slug === app.slug));
  }

  function accountsSummaryHtml(app, f) {
    var accounts = app.accounts || [];
    var bad = 0;
    for (var i = 0; i < accounts.length; i++) {
      if (APPS.accountActions(accounts[i]).indexOf('reconnect') !== -1) bad += 1;
    }
    var open = accountsOpen(app, f);
    var n = accounts.length;
    var pill = bad
      ? '<span class="cx-pill is-sm is-partial" title="' + (bad === n && n === 1 ? 'Needs reconnecting' : bad + ' of ' + n + ' need reconnecting') + '"><span class="cx-dot"></span><span class="cx-accts-status">' + (bad === n && n === 1 ? 'Reconnect' : bad + ' to reconnect') + '</span></span>'
      : '<span class="cx-pill is-sm is-connected"><span class="cx-dot"></span><span class="cx-accts-status">Connected</span></span>';
    return '<button type="button" class="cx-accts-toggle" data-cx-app="' + escapeHtml(app.slug) + '" data-cx-app-act="toggle-accts" ' +
      'aria-expanded="' + (open ? 'true' : 'false') + '">' +
      '<span class="cx-accts-count">' + n + (n === 1 ? ' account' : ' accounts') + '</span>' + pill +
      '<span class="cx-accts-view">' + (open ? 'Hide' : 'View') + '</span>' +
      '<span class="cx-accts-chev' + (open ? ' is-open' : '') + '">' + icon('chevronDown', 14) + '</span>' +
      '</button>';
  }

  function stateBlock(opts) {
    return '<div class="cx-state' + (opts.error ? ' is-error' : '') + '" role="status">' +
      '<span class="cx-state-icon">' + icon(opts.icon || 'plug', 20) + '</span>' +
      '<span class="cx-state-title">' + escapeHtml(opts.title) + '</span>' +
      '<span class="cx-state-text">' + escapeHtml(opts.text) + '</span>' +
      (opts.retry ? '<span class="cx-state-actions"><button type="button" class="cx-btn" id="aanya-cx-retry">' +
        icon('refresh', 13) + escapeHtml(opts.retry) + '</button></span>' : '') +
      '</div>';
  }

  // The whole list, from state. Used for page one and for state changes;
  // later pages go through appendCards() instead.
  function render() {
    if (!els.list) return;
    var a = state.apps;
    setHeaderSub();
    updateSearchChrome();
    if (observer) observer.disconnect();
    dropChunks();

    if (a.status === 'idle' || a.status === 'loading') {
      els.list.innerHTML = '<div class="cx-grid" aria-hidden="true">' +
        '<div class="cx-skel"></div><div class="cx-skel"></div><div class="cx-skel"></div>' +
        '<div class="cx-skel"></div><div class="cx-skel"></div><div class="cx-skel"></div></div>';
      return;
    }
    if (a.status === 'unavailable') {
      els.list.innerHTML = stateBlock(devMode()
        ? { title: 'Apps aren\u2019t set up on this server', text: 'Connecting apps isn’t available on this server yet.', retry: 'Check again' }
        : { title: 'Not available yet', text: 'Connecting your apps will be ready after aanya\u2019s next update. Please check back soon.', retry: 'Check again' });
      return;
    }
    if (a.status === 'error') {
      var e = loadErrorText(a.error);
      els.list.innerHTML = stateBlock({ error: true, icon: 'alert', title: e.title, text: e.text, retry: 'Try again' });
      return;
    }

    var q = a.query;
    els.list.innerHTML =
      (q ? '' : '<p class="cx-lede">Connect the apps you use and aanya can work in them for you. Click Connect and finish in your browser.</p>') +
      '<div class="cx-sub" id="aanya-cx-yours-head" hidden>Your apps</div>' +
      '<div class="cx-grid" id="aanya-cx-yours" hidden></div>' +
      '<div class="cx-sub" id="aanya-cx-all-head" hidden>' + (q ? 'Results' : 'All apps') + '</div>' +
      '<div class="cx-chunks" id="aanya-cx-all" hidden></div>' +
      '<p class="cx-empty" id="aanya-cx-empty" hidden>' +
        (q ? 'No apps match \u201C' + escapeHtml(q) + '\u201D.' : 'No apps to show yet.') + '</p>' +
      '<div class="cx-sentinel" id="aanya-cx-sentinel" aria-hidden="true"></div>' +
      '<div class="cx-more" id="aanya-cx-more-wrap" hidden>' +
        '<button type="button" class="cx-btn" id="aanya-cx-more">Show more</button></div>';

    var yours = [];
    var all = [];
    for (var i = 0; i < a.list.length; i++) (a.inYours[a.list[i].slug] ? yours : all).push(a.list[i]);
    appendCards({ yours: yours, all: all }, { rebuild: true });
    updateMore();
    rearmSentinel();
  }

  // "Your apps" is small and stays fully rendered. "All apps" goes into
  // windowed chunks (see the windowing section below).
  function appendCards(parts, opts) {
    var yoursGrid = document.getElementById('aanya-cx-yours');
    if (!yoursGrid) return;
    var html = '';
    for (var i = 0; i < parts.yours.length; i++) html += cardHtml(parts.yours[i]);
    if (html) yoursGrid.insertAdjacentHTML('beforeend', html);
    if (parts.all.length) addChunks(parts.all.map(function (app) { return app.slug; }), opts);
    syncSections();
  }

  // ── windowing ──────────────────────────────────────────────────────────
  // ~1,500 apps would be ~20,000 elements and every logo decoded in memory
  // if each card stayed on the page. Instead "All apps" is cut into chunks;
  // a chunk more than APPS.WINDOW.keepMarginPx from the view is emptied and
  // left as a blank of the same height, and rebuilt from state when it comes
  // back near. The page holds a few hundred cards at most, however long the
  // list. Scroll position is kept by the browser's scroll anchoring.

  function chunkHtml(c) {
    var html = '';
    for (var i = 0; i < c.slugs.length; i++) {
      var app = appBySlug(c.slugs[i]);
      if (app) html += cardHtml(app);
    }
    return html;
  }

  function measure(c) {
    var el = c.el;
    var cols = 1;
    try {
      var tpl = getComputedStyle(el).gridTemplateColumns || '';
      cols = Math.max(1, tpl.split(' ').filter(Boolean).length);
    } catch (e) { /* ignore */ }
    var rows = Math.ceil(c.slugs.length / cols);
    var h = el.getBoundingClientRect().height;
    if (rows > 0 && h > 0) {
      state.apps.cols = cols;
      state.apps.rowPx = Math.max(40, (h - (rows - 1) * 12) / rows);
    }
  }

  function mountChunk(c) {
    if (c.live) return;
    c.el.style.height = '';
    c.el.innerHTML = chunkHtml(c);
    c.live = true;
    measure(c);
  }

  function unmountChunk(c) {
    if (!c.live) return;
    var active = document.activeElement;
    var focused = active && c.el.contains(active) ? active.getAttribute('data-cx-app') : null;
    var a = state.apps;
    if (APPS.chunkPinned(c.slugs, {
      flows: a.flows, busy: a.busy, focused: focused,
      confirm: a.confirm && a.confirm.slug, editing: a.rename && a.rename.slug,
    })) return;
    var h = c.el.getBoundingClientRect().height;
    c.el.style.height = Math.max(1, Math.round(h)) + 'px';
    c.el.textContent = '';              // drops the cards and their logo images
    c.live = false;
  }

  // One pass over the chunks (about 50 at most): render the ones within
  // keepMarginPx of the view, empty the rest. Driven by scroll (throttled to
  // one pass per ~30 ms) and after every change to the list. A plain timer,
  // not requestAnimationFrame or an observer: macOS pauses frame callbacks
  // for a covered window, and a list that stops paging until the window is
  // uncovered looks broken.
  var windowQueued = false;
  function scheduleWindow() {
    if (windowQueued) return;
    windowQueued = true;
    setTimeout(function () { windowQueued = false; updateWindow(); }, 30);
  }

  function updateWindow() {
    var body = els.body;
    var a = state.apps;
    if (!body || !state.open || a.status !== 'ready') return;
    var view = body.getBoundingClientRect();
    var m = APPS.WINDOW.keepMarginPx;
    var top = view.top - m;
    var bottom = view.bottom + m;
    for (var i = 0; i < a.chunks.length; i++) {
      var c = a.chunks[i];
      var r = c.el.getBoundingClientRect();
      if (r.bottom >= top && r.top <= bottom) mountChunk(c); else unmountChunk(c);
    }
    nearEndLoad();
  }

  // Near the bottom with more to fetch → the next page. Same check the
  // observer makes, run from the scroll position as well so a missed observer
  // callback can never stall the list.
  function nearEndLoad() {
    var body = els.body;
    var a = state.apps;
    if (!body || !state.open || a.status !== 'ready' || !a.nextCursor || a.loadingMore || a.moreFailed) return;
    if (body.scrollTop + body.clientHeight >= body.scrollHeight - APPS.WINDOW.keepMarginPx) loadMore();
  }

  function newChunk(slugs, mountNow) {
    var host = document.getElementById('aanya-cx-all');
    if (!host) return null;
    var c = { slugs: slugs, el: document.createElement('div'), live: false };
    c.el.className = 'cx-grid cx-chunk';
    c.el.setAttribute('data-cx-chunk', String(state.apps.chunks.length));
    state.apps.chunks.push(c);
    host.appendChild(c.el);
    if (mountNow) mountChunk(c);
    else c.el.style.height = APPS.estimateHeight(slugs.length, state.apps.cols, state.apps.rowPx, 12) + 'px';
    return c;
  }

  // New apps go to the end. The last chunk is topped up first (rendered in
  // place if it is live), then new chunks are added. A page that just arrived
  // lands at the bottom, next to where the user is reading, so its chunks
  // render at once; the observer empties them again once they are far away.
  // A full re-render ({rebuild}) renders only the first two chunks and leaves
  // the rest as blanks for the observer to fill as they come near.
  function addChunks(slugs, opts) {
    var rebuild = !!(opts && opts.rebuild);
    var a = state.apps;
    var size = APPS.chunkSizeFor(a.cols);
    var last = a.chunks[a.chunks.length - 1];
    var rest = slugs;
    if (last && last.slugs.length < size) {
      var room = size - last.slugs.length;
      var head = rest.slice(0, room);
      rest = rest.slice(room);
      last.slugs = last.slugs.concat(head);
      if (last.live) {
        var html = '';
        for (var i = 0; i < head.length; i++) { var app = appBySlug(head[i]); if (app) html += cardHtml(app); }
        if (html) last.el.insertAdjacentHTML('beforeend', html);
      } else {
        last.el.style.height = APPS.estimateHeight(last.slugs.length, a.cols, a.rowPx, 12) + 'px';
      }
    }
    var groups = APPS.chunkSlugs(rest, size);
    for (var g = 0; g < groups.length; g++) newChunk(groups[g], !rebuild || a.chunks.length < 2);
    scheduleWindow();
  }

  // Forget every chunk (a new search, filter or a full re-render).
  function dropChunks() {
    state.apps.chunks = [];
  }

  function syncSections() {
    var yoursGrid = document.getElementById('aanya-cx-yours');
    var allGrid = document.getElementById('aanya-cx-all');
    if (!yoursGrid || !allGrid) return;
    var hasYours = !!yoursGrid.firstElementChild;
    var hasAll = state.apps.chunks.length > 0;
    yoursGrid.hidden = !hasYours;
    document.getElementById('aanya-cx-yours-head').hidden = !hasYours;
    allGrid.hidden = !hasAll;
    // "All apps" only needs a heading when something sits above it.
    document.getElementById('aanya-cx-all-head').hidden = !hasAll || (!hasYours && !state.apps.query);
    document.getElementById('aanya-cx-empty').hidden = hasYours || hasAll || !!state.apps.nextCursor;
  }

  // Repaint ONE card (its flow, an account or its status changed), keeping
  // focus where it was: the same button (and account row), or the same name
  // field with the caret where it was.
  function repaintCard(slug) {
    var app = appBySlug(slug);
    var card = els.list && els.list.querySelector('[data-cx-app-card="' + cssEscape(slug) + '"]');
    if (!app || !card) { setNavCount(); return; }
    var a = document.activeElement;
    var keep = null;
    if (a && card.contains(a)) {
      keep = {
        act: a.getAttribute('data-cx-app-act'),
        name: a.getAttribute('data-cx-name'),
        acct: a.getAttribute('data-cx-acct'),
        caret: typeof a.selectionStart === 'number' ? a.selectionStart : null,
      };
    }
    card.insertAdjacentHTML('afterend', cardHtml(app));
    var next = card.nextElementSibling;
    card.remove();
    if (keep && next) {
      var sel = keep.name ? '[data-cx-name="' + keep.name + '"]' : (keep.act ? '[data-cx-app-act="' + keep.act + '"]' : null);
      if (sel && keep.acct) sel += '[data-cx-acct="' + cssEscape(keep.acct) + '"]';
      var el = sel ? next.querySelector(sel) : null;
      if (el && !el.disabled) {
        try {
          el.focus({ preventScroll: true });
          if (keep.caret !== null && typeof el.setSelectionRange === 'function') el.setSelectionRange(keep.caret, keep.caret);
        } catch (e) { /* ignore */ }
      }
    }
    setNavCount();
  }

  function focusAction(slug, act, acctId) {
    var sel = '[data-cx-app="' + cssEscape(slug) + '"][data-cx-app-act="' + act + '"]' +
      (acctId ? '[data-cx-acct="' + cssEscape(acctId) + '"]' : '');
    var el = els.list && els.list.querySelector(sel);
    if (el) { try { el.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
  }

  // Focus a name field (new account or rename); `select` selects the text.
  function focusName(slug, kind, acctId, select) {
    var sel = '[data-cx-app="' + cssEscape(slug) + '"][data-cx-name="' + kind + '"]' +
      (acctId ? '[data-cx-acct="' + cssEscape(acctId) + '"]' : '');
    var el = els.list && els.list.querySelector(sel);
    if (!el) return;
    try {
      el.focus({ preventScroll: true });
      if (select) el.select(); else el.setSelectionRange(el.value.length, el.value.length);
    } catch (e) { /* ignore */ }
  }

  function updateMore() {
    var wrap = document.getElementById('aanya-cx-more-wrap');
    var btn = document.getElementById('aanya-cx-more');
    if (!wrap || !btn) return;
    wrap.hidden = !state.apps.nextCursor;
    btn.disabled = !!state.apps.loadingMore;
    btn.classList.toggle('is-busy', !!state.apps.loadingMore);
    btn.innerHTML = state.apps.loadingMore
      ? icon('spinner', 14) + 'Loading more apps'
      : (state.apps.moreFailed ? 'Couldn\u2019t load more \u2014 try again' : 'Show more');
    syncSections();
  }

  // ── infinite scroll ────────────────────────────────────────────────────

  function ensureObserver() {
    if (observer || typeof IntersectionObserver !== 'function' || !els.body) return observer;
    observer = new IntersectionObserver(function (entries) {
      for (var i = 0; i < entries.length; i++) {
        if (!entries[i].isIntersecting) continue;
        if (state.open && !state.apps.moreFailed) loadMore();
        return;
      }
    }, { root: els.body, rootMargin: '0px 0px 900px 0px' });
    return observer;
  }

  // Observing again makes the observer report the sentinel's CURRENT position,
  // so a page that did not fill the view still pulls the next one.
  function rearmSentinel() {
    var o = ensureObserver();
    var s = document.getElementById('aanya-cx-sentinel');
    if (!o) return;
    o.disconnect();
    if (s && state.apps.nextCursor) o.observe(s);
    scheduleWindow();
  }

  // ── actions ────────────────────────────────────────────────────────────

  function onAction(slug, act, acctId) {
    var app = appBySlug(slug);
    if (!slug || !app) return;
    var f = appFlow(slug);
    var acct = acctId ? APPS.pickAccount(app, acctId, null) : null;

    switch (act) {
      case 'toggle-accts': {
        var was = state.apps.openAccts;
        state.apps.openAccts = was === slug ? null : slug;
        if (was && was !== slug) repaintCard(was);
        repaintCard(slug);
        return;
      }
      case 'connect':                       // no accounts yet
        beginConnect(slug, { mode: 'first' });
        return;
      case 'retry': {
        // If the first try already created the account, finish THAT one
        // (asking for the same name again would clash with it).
        var t = f.target || { mode: 'first' };
        var made = t.accountId ? APPS.pickAccount(app, t.accountId, null) : null;
        beginConnect(slug, made ? { mode: 'reconnect', accountId: made.id, name: made.name } : t);
        return;
      }
      case 'reconnect':
        if (acct) beginConnect(slug, { mode: 'reconnect', accountId: acct.id, name: acct.name });
        return;
      case 'add':
        stopPoll(f);
        f.phase = 'naming';
        f.draft = '';
        f.draftError = null;
        f.error = null;
        repaintCard(slug);
        focusName(slug, 'new');
        return;
      case 'name-continue': {
        var v = APPS.validateAccountName(f.draft, app.accounts);
        if (!v.ok) { f.draftError = v.error; repaintCard(slug); focusName(slug, 'new'); return; }
        f.draftError = null;
        beginConnect(slug, { mode: 'new', name: v.name });
        return;
      }
      case 'continue':
        connectApp(slug);
        return;
      case 'key-help':
        if (app.key_help_url) openExternal(app.key_help_url);
        return;
      case 'reopen':
        if (f.url) openExternal(f.url);
        return;
      case 'cancel':
        stopPoll(f);
        f.phase = 'idle';
        f.error = null;
        f.draftError = null;
        repaintCard(slug);
        focusAction(slug, (app.accounts || []).length ? 'add' : 'connect');
        return;
      case 'ask-disconnect': {
        var prev = state.apps.confirm;
        state.apps.confirm = { slug: slug, account: acctId || null };
        f.error = null;
        if (prev && prev.slug !== slug) repaintCard(prev.slug);
        repaintCard(slug);
        focusAction(slug, 'confirm-cancel', acctId);
        return;
      }
      case 'confirm-cancel':
        state.apps.confirm = null;
        repaintCard(slug);
        focusAction(slug, 'ask-disconnect', acctId);
        return;
      case 'disconnect':
        state.apps.confirm = null;
        disconnectApp(slug, acctId || null);
        return;
      case 'rename': {
        if (!acct) return;
        var was = state.apps.rename;
        state.apps.rename = { slug: slug, accountId: acct.id, value: acct.name, error: null };
        if (was && was.slug !== slug) repaintCard(was.slug);
        repaintCard(slug);
        focusName(slug, 'rename', acct.id, true);
        return;
      }
      case 'rename-save':
        renameAccount(slug);
        return;
      case 'rename-cancel':
        state.apps.rename = null;
        repaintCard(slug);
        focusAction(slug, 'rename', acctId);
        return;
      default:
    }
  }

  function stopPoll(f) {
    if (f.poller) { f.poller.cancel(); f.poller = null; }
  }

  // A key-based app says what it will ask for BEFORE the connect page opens.
  function beginConnect(slug, target) {
    var f = appFlow(slug);
    stopPoll(f);
    f.target = target;
    f.error = null;
    if (APPS.needsKey(appBySlug(slug))) {
      f.phase = 'keyhint';
      repaintCard(slug);
      focusAction(slug, 'continue');
      return;
    }
    connectApp(slug);
  }

  // A sentence the server wrote for people (a bad or taken name, the account
  // limit) is shown as is; anything else gets the plain fallback.
  function peopleSentence(err) {
    var i = errInfo(err);
    var m = String(i.message || '').trim();
    if (!m) return null;
    if (i.status === 400 || i.status === 409) return m;
    if (/already have an account named|pick another name|accounts? (for|per|on)|at most|maximum|up to \d+ accounts/i.test(m)) return m;
    return null;
  }

  // Connect → the sign-in link opens in the browser → poll the app until the
  // account being connected (matched by id, else name) reads connected.
  function connectApp(slug) {
    var app = appBySlug(slug);
    if (!app || state.apps.busy[slug]) return Promise.resolve(null);
    var f = appFlow(slug);
    var target = f.target || { mode: 'first' };
    f.target = target;
    stopPoll(f);
    f.error = null;
    f.phase = 'idle';
    state.apps.busy[slug] = 'connect';
    repaintCard(slug);
    var before = target.accountId ? APPS.pickAccount(app, target.accountId, null) : null;
    var initialStatus = before ? before.status : (target.mode === 'first' ? app.status : 'disconnected');
    return request('POST', APPS.appPath(slug, 'connect'), APPS.connectBody(target), POST_TIMEOUT_MS)
      .then(function (data) {
        delete state.apps.busy[slug];
        var url = data && data.redirect_url ? String(data.redirect_url) : '';
        if (!/^https:\/\//i.test(url)) {
          f.error = devMode() ? 'The server did not return a sign-in link.' : 'That didn’t work. Please try again.';
          repaintCard(slug);
          return null;
        }
        if (data.account_id) target.accountId = String(data.account_id);
        if (data.name) target.name = String(data.name);
        f.url = url;
        openExternal(url);
        var watchAccount = !!(target.accountId || target.name);
        f.poller = APPS.createConnectPoller({
          initialStatus: initialStatus,
          pick: watchAccount ? function (fresh) { return APPS.pickAccount(fresh, target.accountId, target.name); } : null,
          fetchStatus: function () {
            return request('GET', APPS.appPath(slug)).then(function (d) { return APPS.normalizeApp(d); });
          },
          onChange: function (phase, fresh) {
            f.phase = phase === 'cancelled' ? 'idle' : phase;
            if (fresh && fresh.slug === slug) setApp(fresh);
            if (phase !== 'waiting') f.poller = null;
            repaintCard(slug);
            if (phase === 'connected') { focusAction(slug, 'add'); setHeaderSub(); }
            // Gave up without a fresh read: re-read once so an account the
            // server already made (unfinished) shows up as its own row.
            if (phase === 'timeout' && !fresh) {
              request('GET', APPS.appPath(slug)).then(function (d) {
                var n = APPS.normalizeApp(d);
                if (n && n.slug === slug) { setApp(n); repaintCard(slug); }
              }).catch(function () { /* the row appears on the next refresh */ });
            }
          },
        });
        f.poller.start();
        focusAction(slug, 'cancel');
        return null;
      })
      .catch(function (err) {
        delete state.apps.busy[slug];
        var said = peopleSentence(err);
        if (said && target.mode === 'new') {
          // A taken or bad name: back to the name field, with what the user typed.
          f.phase = 'naming';
          f.draft = target.name || f.draft;
          f.draftError = said;
          repaintCard(slug);
          focusName(slug, 'new');
          return null;
        }
        f.error = said || actionErrorText(err);
        repaintCard(slug);
        return null;
      });
  }

  // One account (account_id), or — for an app with no account list — all.
  function disconnectApp(slug, acctId) {
    var f = appFlow(slug);
    f.error = null;
    if (f.phase === 'connected') f.phase = 'idle';
    state.apps.busy[slug] = 'disconnect:' + (acctId || '');
    repaintCard(slug);
    return request('POST', APPS.appPath(slug, 'disconnect'), acctId ? { account_id: acctId } : {}, POST_TIMEOUT_MS)
      .then(function () {
        delete state.apps.busy[slug];
        var app = appBySlug(slug);
        if (app) {
          setApp(acctId ? APPS.withoutAccount(app, acctId)
            : Object.assign({}, app, { accounts: [], status: 'disconnected' }));
        }
        f.phase = 'idle';
        repaintCard(slug);
        var left = appBySlug(slug);
        focusAction(slug, left && (left.accounts || []).length ? 'add' : 'connect');
        setHeaderSub();
        return null;
      })
      .catch(function (err) {
        delete state.apps.busy[slug];
        f.error = peopleSentence(err) || actionErrorText(err);
        repaintCard(slug);
        return null;
      });
  }

  function renameAccount(slug) {
    var r = state.apps.rename;
    var app = appBySlug(slug);
    if (!r || r.slug !== slug || !app || state.apps.busy[slug]) return Promise.resolve(null);
    var acct = APPS.pickAccount(app, r.accountId, null);
    if (!acct) { state.apps.rename = null; repaintCard(slug); return Promise.resolve(null); }
    var v = APPS.validateAccountName(r.value, app.accounts, r.accountId);
    if (!v.ok) { r.error = v.error; repaintCard(slug); focusName(slug, 'rename', r.accountId); return Promise.resolve(null); }
    if (v.name === acct.name) {
      state.apps.rename = null;
      repaintCard(slug);
      focusAction(slug, 'rename', acct.id);
      return Promise.resolve(null);
    }
    r.error = null;
    state.apps.busy[slug] = 'rename';
    repaintCard(slug);
    return request('POST', APPS.accountPath(slug, acct.id, 'rename'), { name: v.name }, POST_TIMEOUT_MS)
      .then(function (data) {
        delete state.apps.busy[slug];
        var now = appBySlug(slug);
        if (now) setApp(APPS.withAccountName(now, acct.id, (data && data.name) ? String(data.name) : v.name));
        state.apps.rename = null;
        repaintCard(slug);
        focusAction(slug, 'rename', acct.id);
        return null;
      })
      .catch(function (err) {
        delete state.apps.busy[slug];
        if (state.apps.rename && state.apps.rename.slug === slug) state.apps.rename.error = peopleSentence(err) || actionErrorText(err);
        repaintCard(slug);
        focusName(slug, 'rename', acct.id);
        return null;
      });
  }

  // ── chrome: sidebar entry, header, search, banner ─────────────────────

  function buildNav() {
    if (document.getElementById(NAV_ID)) return;

    var nav = document.createElement('div');
    nav.className = 'cx-nav';
    nav.id = NAV_ID;

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cx-nav-item';
    btn.id = NAV_ITEM_ID;
    btn.setAttribute('aria-pressed', 'false');
    btn.title = 'Connectors \u2014 the apps aanya can work in for you';
    btn.innerHTML =
      '<span class="cx-nav-icon">' + icon('plug', 16) + '</span>' +
      '<span class="cx-nav-label">Connectors</span>' +
      '<span class="cx-nav-count" id="aanya-cx-nav-count" hidden></span>';
    btn.addEventListener('click', function () {
      if (state.open) close(); else open();
    });
    nav.appendChild(btn);

    // Target order is: sidebar-header, Monitors, Connectors, search.
    var sidebar = document.getElementById('sidebar');
    var monNav = document.getElementById('aanya-mon-nav');
    var search = document.querySelector('#sidebar .sidebar-search');
    if (monNav && monNav.parentNode) monNav.parentNode.insertBefore(nav, monNav.nextSibling);
    else if (search && search.parentNode) search.parentNode.insertBefore(nav, search);
    else if (sidebar) sidebar.appendChild(nav);

    els.nav = nav;
    els.navBtn = btn;
    els.navCount = btn.querySelector('#aanya-cx-nav-count');
  }

  // monitors.js may build its entry after us; Connectors belongs right under it.
  function reorderNav() {
    if (!els.nav) return;
    var monNav = document.getElementById('aanya-mon-nav');
    if (monNav && monNav.parentNode && monNav.nextSibling !== els.nav) {
      monNav.parentNode.insertBefore(els.nav, monNav.nextSibling);
    }
  }

  // Only something that genuinely needs the user earns a chip: an expired or
  // failed connection among their apps. "Not connected yet" would be noise.
  // Only something that genuinely needs the user earns a chip: accounts that are
  // expired or failed. "Not connected yet" would be noise.
  function setNavCount() {
    if (!els.navCount) return;
    var list = state.apps.list || [];
    var n = APPS ? APPS.needsAttention(list) : 0;
    // An older server sends no account list: count the app itself.
    for (var i = 0; i < list.length; i++) {
      var s = list[i].status;
      if (!(list[i].accounts || []).length && state.apps.inYours[list[i].slug] && (s === 'expired' || s === 'failed')) n++;
    }
    if (n > 0) {
      els.navCount.textContent = String(n);
      els.navCount.hidden = false;
      els.navCount.title = n === 1 ? '1 account needs reconnecting' : n + ' accounts need reconnecting';
    } else {
      els.navCount.hidden = true;
    }
  }

  function buildSurface() {
    if (document.getElementById(SURFACE_ID)) return;

    var surface = document.createElement('section');
    surface.id = SURFACE_ID;
    surface.className = 'cx-surface';
    surface.setAttribute('role', 'region');
    surface.setAttribute('aria-label', 'Connectors');
    surface.tabIndex = -1;
    surface.hidden = true;
    surface.innerHTML =
      '<header class="cx-head">' +
        '<button type="button" class="cx-iconbtn cx-sidebar-toggle" id="aanya-cx-sidebar" title="Show sidebar" aria-label="Show sidebar">' + icon('sidebar', 17) + '</button>' +
        '<span class="cx-head-mark" aria-hidden="true">' + icon('plug', 17) + '</span>' +
        '<div class="cx-head-titles">' +
          '<div class="cx-head-title">Connectors</div>' +
          '<div class="cx-head-sub" id="aanya-cx-head-sub" hidden></div>' +
        '</div>' +
        '<button type="button" class="cx-iconbtn" id="aanya-cx-refresh" title="Recheck" aria-label="Recheck your apps">' + icon('refresh', 16) + '</button>' +
        '<button type="button" class="cx-iconbtn" id="aanya-cx-close" title="Close (Esc)" aria-label="Close connectors">' + icon('x', 16) + '</button>' +
      '</header>' +
      '<div class="cx-body" id="aanya-cx-body">' +
        '<div class="cx-banner" id="aanya-cx-banner" role="status" hidden>' +
          icon('alert', 15) + '<span class="cx-banner-text" id="aanya-cx-banner-text"></span>' +
        '</div>' +
        '<div class="cx-search" id="aanya-cx-search-wrap" role="search" hidden>' +
          '<span class="cx-search-icon">' + icon('search', 14) + '</span>' +
          '<input id="aanya-cx-search" type="search" placeholder="Search apps" aria-label="Search apps" autocomplete="off" spellcheck="false">' +
          '<button type="button" class="cx-search-clear" id="aanya-cx-search-clear" hidden aria-label="Clear search">' + icon('x', 13) + '</button>' +
        '</div>' +
        '<div class="cx-filter" id="aanya-cx-filter" role="group" aria-label="Show" hidden>' +
          '<button type="button" class="cx-filter-btn" data-cx-kind="" aria-pressed="true">All</button>' +
          '<button type="button" class="cx-filter-btn" data-cx-kind="sign_in" aria-pressed="false">Sign in</button>' +
          '<button type="button" class="cx-filter-btn" data-cx-kind="api_key" aria-pressed="false">Needs a key</button>' +
        '</div>' +
        '<section class="cx-list" id="aanya-cx-list" aria-label="Apps"></section>' +
      '</div>';

    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(surface);

    els.surface = surface;
    els.body = surface.querySelector('#aanya-cx-body');
    els.body.addEventListener('scroll', scheduleWindow, { passive: true });
    els.list = surface.querySelector('#aanya-cx-list');
    els.headSub = surface.querySelector('#aanya-cx-head-sub');
    els.refreshBtn = surface.querySelector('#aanya-cx-refresh');
    els.banner = surface.querySelector('#aanya-cx-banner');
    els.bannerText = surface.querySelector('#aanya-cx-banner-text');
    els.search = surface.querySelector('#aanya-cx-search-wrap');
    els.searchInput = surface.querySelector('#aanya-cx-search');
    els.searchClear = surface.querySelector('#aanya-cx-search-clear');
    els.filter = surface.querySelector('#aanya-cx-filter');
    surface.querySelector('#aanya-cx-close').addEventListener('click', function () { close(); });
    els.refreshBtn.addEventListener('click', function () { refresh(); });
    els.searchInput.addEventListener('input', function () {
      state.query = els.searchInput.value;
      updateSearchChrome();
      scheduleSearch(SEARCH_DEBOUNCE_MS);
    });
    els.searchClear.addEventListener('click', function () { clearSearch(); });
    els.filter.addEventListener('click', function (e) {
      var b = e.target && e.target.closest ? e.target.closest('[data-cx-kind]') : null;
      if (b) setKind(b.getAttribute('data-cx-kind'));
    });
    surface.querySelector('#aanya-cx-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
    wireList();
  }

  // One delegated listener for every card button, retry and "Show more" —
  // nothing to re-wire when a page is appended or a card repainted.
  function wireList() {
    // A click anywhere outside the open account list closes it.
    document.addEventListener('click', function (e) {
      var open = state.apps.openAccts;
      if (!open) return;
      var card = e.target && e.target.closest ? e.target.closest('[data-cx-app-card]') : null;
      if (card && card.getAttribute('data-cx-app-card') === open) return;
      if (e.target && e.target.closest && e.target.closest('.cx-accts-toggle')) return;   // its own handler runs
      state.apps.openAccts = null;
      repaintCard(open);
    });
    els.list.addEventListener('click', function (e) {
      var b = e.target && e.target.closest ? e.target.closest('button') : null;
      if (!b || !els.list.contains(b) || b.disabled) return;
      if (b.id === 'aanya-cx-retry') { loadApps(); return; }
      if (b.id === 'aanya-cx-more') { state.apps.moreFailed = false; loadMore(); return; }
      var act = b.getAttribute('data-cx-app-act');
      if (act) onAction(b.getAttribute('data-cx-app'), act, b.getAttribute('data-cx-acct'));
    });
    // The account-name fields: typing is kept in state (so a repaint never
    // loses it); Enter saves / continues.
    els.list.addEventListener('input', function (e) {
      var t = e.target;
      if (!t || !t.classList || !t.classList.contains('cx-name-input')) return;
      var slug = t.getAttribute('data-cx-app');
      if (t.getAttribute('data-cx-name') === 'rename') {
        var r = state.apps.rename;
        if (r && r.slug === slug && r.accountId === t.getAttribute('data-cx-acct')) r.value = t.value;
      } else {
        appFlow(slug).draft = t.value;
      }
    });
    els.list.addEventListener('keydown', function (e) {
      var t = e.target;
      if (e.key !== 'Enter' || !t || !t.classList || !t.classList.contains('cx-name-input')) return;
      e.preventDefault();
      var rename = t.getAttribute('data-cx-name') === 'rename';
      onAction(t.getAttribute('data-cx-app'), rename ? 'rename-save' : 'name-continue', t.getAttribute('data-cx-acct'));
    });
    // A logo that fails to load falls back to the generic mark ('error' does
    // not bubble, so listen in the capture phase).
    els.list.addEventListener('error', function (e) {
      var img = e.target;
      if (!img || img.tagName !== 'IMG' || !img.classList.contains('cx-app-logo')) return;
      if (img.parentNode) img.parentNode.innerHTML = fallbackLogo();
    }, true);
  }

  function setHeaderSub() {
    if (!els.headSub) return;
    var a = state.apps;
    var text = '';
    if (a.status === 'ready' && !a.query) {
      var connected = 0;
      for (var i = 0; i < a.list.length; i++) if (a.list[i].status === 'connected') connected++;
      var total = typeof a.total === 'number' ? a.total : null;
      text = (total !== null ? total + (total === 1 ? ' app' : ' apps') + ' \u00B7 ' : '') + connected + ' connected';
    } else if (a.status === 'ready' && a.query && typeof a.total === 'number') {
      text = a.total + (a.total === 1 ? ' match' : ' matches');
    }
    els.headSub.textContent = text;
    els.headSub.hidden = !text;
    setNavCount();
  }

  function updateSearchChrome() {
    if (!els.search) return;
    var st = state.apps.status;
    var show = st === 'ready' || !!queryText() || !!state.kind || (st === 'loading' && !!state.apps.query);
    els.search.hidden = !show;
    if (els.filter) els.filter.hidden = !show;
    els.searchClear.hidden = !String(state.query || '').length;
  }

  // The filter maps to `kind`; a change starts the list over from page one.
  function setKind(kind) {
    kind = APPS ? APPS.normalizeKind(kind) : '';
    if (kind === state.kind) return;
    state.kind = kind;
    syncFilter();
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
    loadApps({ silent: state.apps.status === 'ready' });
  }

  function syncFilter() {
    if (!els.filter) return;
    Array.prototype.forEach.call(els.filter.querySelectorAll('[data-cx-kind]'), function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-cx-kind') === state.kind ? 'true' : 'false');
    });
  }

  function clearSearch() {
    state.query = '';
    if (els.searchInput) els.searchInput.value = '';
    updateSearchChrome();
    scheduleSearch(0);
    try { els.searchInput.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function setRefreshSpinning(on) {
    if (!els.refreshBtn) return;
    els.refreshBtn.classList.toggle('is-spinning', !!on);
    els.refreshBtn.disabled = !!on;
  }

  function showBanner(msg) {
    if (!els.banner) return;
    els.bannerText.textContent = msg ? String(msg) : '';
    els.banner.hidden = !msg;
  }

  function setNavActive(on) {
    if (!els.navBtn) return;
    els.navBtn.classList.toggle('is-active', !!on);
    els.navBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  function positionSurface() {
    if (!els.surface) return;
    var app = document.getElementById('app');
    var sb = document.getElementById('sidebar');
    var left = 0;
    if (app && sb && !app.classList.contains('sidebar-collapsed')) {
      var ar = app.getBoundingClientRect();
      var sr = sb.getBoundingClientRect();
      left = Math.max(0, Math.round(sr.right - ar.left));
    }
    els.surface.style.setProperty('--cx-left', left + 'px');
  }

  // ── open / close ───────────────────────────────────────────────────────

  function open() {
    init();
    if (!els.surface) return;
    // Overlays must never stack — opening Connectors takes Monitors and
    // Teach aanya away (they sit on the same layer).
    ['AanyaMonitors', 'AanyaLearn', 'AanyaMemory', 'AanyaListen'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    watchDevMode(rerenderForDevMode);
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    setNavActive(true);
    var app = document.getElementById('app');
    if (app) app.classList.add(OPEN_CLASS);
    // Every open re-reads the list (connections may have changed elsewhere);
    // an existing list stays up until the answer lands.
    if (state.stale || state.apps.status !== 'ready') {
      state.stale = false;
      loadApps({ silent: state.apps.status === 'ready' });
    } else {
      rearmSentinel();
    }
    try { els.surface.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    state.stale = true;
    if (observer) observer.disconnect();
    if (els.surface) els.surface.hidden = true;
    setNavActive(false);
    var app = document.getElementById('app');
    if (app) app.classList.remove(OPEN_CLASS);
  }

  function rerenderForDevMode() {
    if (state.open) render();
  }

  function refresh() {
    if (!state.open) return Promise.resolve(null);
    return loadApps({ silent: true });
  }

  // ── global wiring ──────────────────────────────────────────────────────

  function wireKeys() {
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape' || !state.open) return;
      // Don't steal Escape from an app modal that is on top of us.
      if (document.querySelector('.modal-backdrop.open, .ctx-menu.show, .theme-menu.show')) return;
      e.preventDefault();
      e.stopPropagation();
      // An account name being typed: Escape cancels that edit, nothing else.
      var ae = document.activeElement;
      if (ae && ae.classList && ae.classList.contains('cx-name-input') && els.list && els.list.contains(ae)) {
        var kind = ae.getAttribute('data-cx-name');
        onAction(ae.getAttribute('data-cx-app'), kind === 'rename' ? 'rename-cancel' : 'cancel', ae.getAttribute('data-cx-acct'));
        return;
      }
      // A pending Disconnect confirmation is dismissed next.
      var cf = state.apps.confirm;
      if (cf) { onAction(cf.slug, 'confirm-cancel', cf.account); return; }
      // A typed search clears before the surface closes.
      if (els.searchInput && document.activeElement === els.searchInput && state.query) { clearSearch(); return; }
      close();
    }, true);
  }

  // True if any node on the event's ORIGINAL propagation path matches `sel`.
  // app.js's .convo-item handler re-renders the list from inside the same click
  // (detaching the clicked row), so composedPath() is used instead of
  // e.target.closest(), and the listener runs in the CAPTURE phase.
  function pathMatches(e, sel) {
    var path = null;
    if (typeof e.composedPath === 'function') path = e.composedPath();
    if (!path || !path.length) {
      path = [];
      var n = e.target;
      while (n && n.nodeType === 1) { path.push(n); n = n.parentElement; }
    }
    for (var i = 0; i < path.length; i++) {
      var el = path[i];
      if (el && el.nodeType === 1 && typeof el.matches === 'function' && el.matches(sel)) return true;
    }
    return false;
  }

  var DISMISS_ON = '.convo-item, #btn-new-chat, #btn-office';
  var DISMISS_IGNORE = '.ci-more, .ci-rename, .ctx-menu, .theme-menu, .modal-backdrop';

  function wireDelegation() {
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (pathMatches(e, DISMISS_IGNORE)) return;
      // The Monitors row is another view, not a dismissal — let it swap.
      if (pathMatches(e, '#aanya-mon-nav-item')) return;
      if (!pathMatches(e, DISMISS_ON)) return;
      close();
    }, true);
  }

  // Two overlays must never stack. monitors.js knows nothing about this
  // surface, so the reverse has to come from this side: the Monitors sidebar
  // row is intercepted before it swaps, and if Monitors appears for any other
  // reason this one stands down.
  function wireMonitorsGuard() {
    document.addEventListener('click', function (e) {
      if (state.open && pathMatches(e, '#aanya-mon-nav-item')) close();
    }, true);

    var guarded = null;
    var attach = function () {
      if (typeof MutationObserver !== 'function') return true;
      var mon = document.getElementById('aanya-monitors');
      if (!mon) return false;
      if (mon === guarded) return true;
      guarded = mon;
      new MutationObserver(function () {
        if (state.open && !mon.hidden) close();
      }).observe(mon, { attributes: true, attributeFilter: ['hidden'] });
      return true;
    };
    if (attach()) return;
    var tries = 0;
    var t = setInterval(function () {
      if (attach() || ++tries > 40) clearInterval(t);
    }, 250);
  }

  function wireAppHiding() {
    var app = document.getElementById('app');
    if (!app || typeof MutationObserver !== 'function') return;
    new MutationObserver(function () {
      if (app.hidden && state.open) close();
    }).observe(app, { attributes: true, attributeFilter: ['hidden'] });
  }

  function wireResize() {
    if (state.ro) return;
    if (typeof ResizeObserver === 'function') {
      state.ro = new ResizeObserver(function () { if (state.open) positionSurface(); });
      var sb = document.getElementById('sidebar');
      var app = document.getElementById('app');
      if (sb) state.ro.observe(sb);
      if (app) state.ro.observe(app);
    }
    window.addEventListener('resize', function () { if (state.open) positionSurface(); });
  }

  // ── init ───────────────────────────────────────────────────────────────

  function init() {
    if (state.ready) return true;
    if (!document.getElementById('app') || !document.getElementById('sidebar')) return false;

    applyCss();
    buildNav();
    buildSurface();
    if (!els.surface) return false;

    wireKeys();
    wireDelegation();
    wireMonitorsGuard();
    wireAppHiding();
    wireResize();
    positionSurface();

    // monitors.js may build its entry after us; keep Connectors directly below it.
    var tries = 0;
    var t = setInterval(function () {
      reorderNav();
      if (++tries > 20) clearInterval(t);
    }, 250);

    state.ready = true;
    return true;
  }

  function bootstrap() {
    if (init()) return;
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', function () { init(); });
    } else {
      setTimeout(function () { init(); }, 0);
    }
  }

  bootstrap();

  window.AanyaConnectors = {
    __installed: true,
    init: function () { return init(); },
    open: open,
    close: close,
    refresh: refresh,
    // Introspection for the verification harness and the app's own debugging.
    _debug: function () {
      var a = state.apps;
      return {
        ready: state.ready,
        open: state.open,
        cssMode: state.cssMode,
        listStatus: a.status,
        apps: {
          status: a.status,
          query: a.query,
          kind: a.kind,
          count: (a.list || []).length,
          slugs: (a.list || []).map(function (x) { return x.slug; }),
          chunks: (a.chunks || []).length,
          liveChunks: (a.chunks || []).filter(function (c) { return c.live; }).length,
          loadingMore: a.loadingMore,
          moreFailed: a.moreFailed,
          total: a.total,
          more: !!a.nextCursor,
          confirm: a.confirm ? { slug: a.confirm.slug, account: a.confirm.account } : null,
          rename: a.rename ? { slug: a.rename.slug, accountId: a.rename.accountId } : null,
        },
      };
    },
  };
})();
