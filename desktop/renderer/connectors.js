/* desktop/renderer/connectors.js — aanya's "Connectors" surface.
 *
 * One place that answers "what is aanya actually connected to, and what does it
 * look like right now?" — every integration she has (Google,
 * Outlook, Notion, Trello, GitHub, GoDaddy, Render, AWS, Zerodha, WhatsApp,
 * Teams, Contacts, Meetings, model providers), each with its live status, plus
 * the ability to CONNECT one from inside the app instead of hand-editing .env.
 *
 * Self-contained by design, exactly like desktop/renderer/monitors.js: it
 * injects its own CSS and DOM, talks to the server ONLY through
 * window.aanya.apiRequest (so session/token handling is inherited from main),
 * adds its own sidebar entry, and never touches anything app.js owns.
 *
 * Public surface: window.AanyaConnectors = { init, open, close, refresh }.
 * open() closes Monitors and Teach aanya, so only one surface is ever up.
 *
 * WORDING: plain words by default — the developer categories (Code & Deploy,
 * AI & Models) are grouped last as "For developers", fields never fall back to
 * an env-var name, and a missing route reads "Not available yet". The raw
 * server text, HTTP status, env names and redirect URLs show only with
 * Settings → Developer mode on.
 *
 * NOTE ON CSS — index.html ships a strict Content-Security-Policy
 * (style-src 'self', no 'unsafe-inline') which blocks both <style> elements and
 * constructable stylesheets, so applyCss() tries a real <style> element first
 * and falls back to CSSStyleSheet.insertRule on an already-loaded same-origin
 * sheet (CSSOM manipulation is not an inline-style source).
 *
 * NOTE ON SECRETS — a credential value must never reach the DOM. Server-supplied
 * field descriptors carry `is_set` only, never a value; this file renders the
 * set/not-set STATE and an empty input, and typed values live in a plain JS map
 * (state.values), never in an attribute, never in innerHTML.
 *
 * NOTE ON THE SERVER CONTRACT — GET /connectors, POST /connectors/{id}/auth/start,
 * .../auth/complete, .../credentials, .../disconnect. The server may not have
 * them deployed yet, so the UI degrades HONESTLY: a 404 (or any failure) renders
 * a real explanation with the server's own error text and a Retry — never an
 * empty list, which would read as "you have nothing connected".
 */
(function () {
  'use strict';

  // Singleton: a duplicate <script> tag must not build a second surface or
  // steal the public API while the first instance keeps the DOM.
  if (window.AanyaConnectors && window.AanyaConnectors.__installed) return;
  // Loaded without a DOM (scripts/test-viewer.js runs every renderer script in
  // one vm context to catch global-scope clashes): nothing to mount.
  if (typeof document === 'undefined') return;

  var SURFACE_ID = 'aanya-connectors';
  var NAV_ID = 'aanya-cx-nav';
  var NAV_ITEM_ID = 'aanya-cx-nav-item';
  var STYLE_ID = 'aanya-connectors-style';
  var OPEN_CLASS = 'aanya-cx-open';        // on #app while the surface is up

  var GET_TIMEOUT_MS = 15000;
  // auth/start and auth/complete can wait on a provider's own round trip.
  var POST_TIMEOUT_MS = 60000;

  // Quiet group order for the list. Anything the server reports that is not in
  // this list is appended afterwards, in the order it arrived.
  var CATEGORY_ORDER = [
    'Email & Calendar',
    'Workspace',
    'Code & Deploy',
    'Money',
    'AI & Models',
    'Research',
    'On this Mac',
  ];

  // Non-developers see these two categories last, merged under one heading.
  var DEV_CATEGORIES = { 'Code & Deploy': true, 'AI & Models': true };
  var DEV_GROUP = 'For developers';

  var AUTH_LABEL = {
    oauth: 'Signs in with your account',
    token: 'Uses a key you paste in',
    local: 'Read on this Mac',
    browser: 'Signs in through a browser',
  };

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

  function displayCategory(cat) {
    var c = String(cat || 'Other');
    if (!devMode() && DEV_CATEGORIES[c]) return DEV_GROUP;
    return c;
  }

  // A field's label — never an env-var name outside Developer mode.
  function fieldLabel(fld) {
    if (fld.label) return String(fld.label);
    var env = String(fld.env || '');
    if (devMode()) return env;
    var words = env.replace(/^[A-Z0-9]+_/, '').toLowerCase().replace(/_+/g, ' ').trim();
    if (!words) return 'Value';
    return words.charAt(0).toUpperCase() + words.slice(1);
  }

  // An action that failed before the server could say why, in plain words.
  function actionErrorText(err) {
    var i = errInfo(err);
    var text;
    if (isMissingRoute(i)) text = 'That isn\u2019t available yet.';
    else if (i.status === 401 || i.status === 403 || i.kind === 'auth') text = 'Your sign-in expired. Please sign in again, then try once more.';
    else if (i.kind === 'unreachable' || i.kind === 'offline') text = 'Couldn\u2019t reach aanya. Check your internet connection and try again.';
    else text = 'That didn\u2019t work. Please try again.';
    return devMode() ? text + ' (' + i.message + ')' : text;
  }

  var state = {
    ready: false,
    open: false,
    cssMode: 'none',
    connectorId: null,      // null => the list, otherwise the open connector
    connectors: [],         // last loaded list (the detail is derived from it)
    listStatus: 'idle',     // idle | loading | ready | error
    listError: null,
    generatedAt: null,
    flow: {},               // flow[id] => { phase, mode, authUrl, instructions, accountName, pasted, error, busy }
    values: {},             // values[id] => { ENV_NAME: "typed, never rendered" }
    confirm: null,          // { id, account } inline disconnect confirmation
    connectSig: '',         // signature of the rendered connect panel
    query: '',              // list search; filters name + blurb, never the server
    ro: null,
  };

  var els = {};

  // ── small local helpers (app.js's internals are not importable) ────────

  function escapeHtml(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  // Glyphs this surface needs that icons.js does not already carry. `icon()`
  // prefers window.Icons, so anything named there (mail, user, globe, refresh,
  // check, alert, copy, external, chevron, x, sidebar, link, shield…) still
  // comes from the app's one shared icon set.
  var FALLBACK_ICONS = {
    plug: '<path d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0V8zM12 17v4"/>',
    calendar: '<rect x="3.5" y="5.5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17M8 3.5v4M16 3.5v4"/>',
    board: '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><path d="M9 4.5v15M15 4.5v15"/>',
    code: '<path d="M9 8.5L5 12l4 3.5M15 8.5L19 12l-4 3.5"/>',
    wallet: '<rect x="3.5" y="6.5" width="17" height="12" rx="2.5"/><path d="M3.5 11h17M15.5 14.5h2"/>',
    chip: '<rect x="8" y="8" width="8" height="8" rx="1.5"/><path d="M12 3.5v4.5M12 16v4.5M3.5 12H8M16 12h4.5M5.5 5.5l2.5 2.5M16 16l2.5 2.5M18.5 5.5L16 8M8 16l-2.5 2.5"/>',
    chat: '<path d="M4.5 6.5A2 2 0 0 1 6.5 4.5h11a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H10l-4 3.5v-3.5H6.5a2 2 0 0 1-2-2v-7z"/>',
    laptop: '<rect x="3.5" y="5.5" width="17" height="11" rx="2"/><path d="M2.5 19.5h19"/>',
    spinner: '<path d="M12 3.5a8.5 8.5 0 1 1-8.5 8.5"/>',
    chevronLeft: '<path d="M15 6l-6 6 6 6"/>',
    chevron: '<path d="M9 6l6 6-6 6"/>',
  };

  function icon(name, size) {
    var I = window.Icons;
    if (I && typeof I[name] === 'function') {
      try { var s = I[name](size); if (s) return s; } catch (e) { /* fall through */ }
    }
    var body = FALLBACK_ICONS[name];
    if (!body) return '';
    var px = size || 16;
    // A decorative leading icon must never be announced twice; call sites that
    // need a label set aria-hidden on the wrapper instead.
    return '<svg xmlns="http://www.w3.org/2000/svg" width="' + px + '" height="' + px + '" viewBox="0 0 24 24" ' +
      'aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" ' +
      'stroke-linejoin="round">' + body + '</svg>';
  }

  // Brand marks for the connector catalogue (orchestrator/connectors.py). Inline
  // SVG only — the renderer must not fetch a logo. Colourful marks use the
  // brand's own fills (they have to stay recognisable); monochrome marks use
  // currentColor so they stay legible on both the cream and the near-black
  // tile. The tile around them stays on design tokens.
  var LOGO_ALIAS = {
    gmail: 'google',
    'google-workspace': 'google',
    workspace: 'google',
    microsoft: 'outlook',
  };

  var LOGO_INNER = {
    google:
      '<path fill="#4285F4" d="M22.6 12.2c0-.7-.1-1.4-.2-2H12v3.8h6a5.1 5.1 0 0 1-2.2 3.3v2.8h3.6c2.1-1.9 3.2-4.7 3.2-7.9z"/>' +
      '<path fill="#34A853" d="M12 23c2.9 0 5.4-1 7.2-2.6l-3.6-2.8c-1 .7-2.2 1.1-3.6 1.1-2.8 0-5.1-1.9-6-4.4H2.3v2.8A11 11 0 0 0 12 23z"/>' +
      '<path fill="#FBBC05" d="M6 14.3A6.6 6.6 0 0 1 5.6 12c0-.8.1-1.6.4-2.3V6.9H2.3A11 11 0 0 0 1 12c0 1.8.4 3.4 1.3 4.9L6 14.3z"/>' +
      '<path fill="#EA4335" d="M12 5.4c1.6 0 3 .5 4.1 1.6L19.3 4A11 11 0 0 0 2.3 6.9L6 9.7C6.9 7.2 9.2 5.4 12 5.4z"/>',
    outlook:
      '<rect x="1.5" y="5" width="14" height="14" rx="2" fill="#0F6CBD"/>' +
      '<path fill="#28A8EA" d="M14.5 8.2 22 5.2v13.6l-7.5-3V8.2z"/>' +
      '<circle cx="8.5" cy="12" r="3.1" fill="none" stroke="#fff" stroke-width="1.6"/>',
    notion:
      '<path fill="currentColor" d="M6.2 3h8.6c.2 0 .5.1.7.3l3.2 3.3c.2.2.3.5.3.7V20c0 .7-.6 1.2-1.2 1.2H6.2C5.5 21.2 5 20.7 5 20V4.2C5 3.5 5.5 3 6.2 3zm1.8 5.2v8.6h1.8l3.3-4.8v4.8H16V8.2h-1.8l-3.3 4.7V8.2H8z"/>',
    trello:
      '<rect x="2" y="3" width="20" height="18" rx="3" fill="#0079BF"/>' +
      '<rect x="4.6" y="5.6" width="6" height="10.2" rx="1" fill="#fff"/>' +
      '<rect x="12.2" y="5.6" width="6" height="6.4" rx="1" fill="#fff"/>',
    github:
      '<path fill="currentColor" d="M12 2C6.5 2 2 6.6 2 12.2c0 4.5 2.9 8.3 6.9 9.6.5.1.7-.2.7-.5v-1.8c-2.8.6-3.4-1.2-3.4-1.2-.5-1.1-1.1-1.4-1.1-1.4-.9-.6.1-.6.1-.6 1 .1 1.5 1 1.5 1 .9 1.5 2.4 1.1 3 .8.1-.7.4-1.1.6-1.4-2.2-.3-4.6-1.1-4.6-5 0-1.1.4-2 1-2.7-.1-.3-.4-1.3.1-2.7 0 0 .8-.3 2.8 1.1a9.7 9.7 0 0 1 5.1 0c1.9-1.3 2.8-1.1 2.8-1.1.5 1.4.2 2.4.1 2.7.6.7 1 1.6 1 2.7 0 3.9-2.4 4.7-4.6 5 .4.3.7 1 .7 1.9v2.8c0 .3.2.6.7.5A10.2 10.2 0 0 0 22 12.2C22 6.6 17.5 2 12 2z"/>',
    render:
      '<path fill="#0D8A62" d="M12 2.2 21 7.1v9.8L12 21.8 3 16.9V7.1L12 2.2z"/>' +
      '<path fill="#fff" d="M10.1 8.4v7.2l6-3.6-6-3.6z"/>',
    godaddy:
      '<circle cx="12" cy="12" r="10" fill="#00A63F"/>' +
      '<path fill="#fff" d="M16.3 11.1c0-2.5-1.9-4.1-4.4-4.1-2.7 0-4.5 1.8-4.5 4.4 0 2.8 1.9 4.6 4.7 4.6 1.6 0 2.9-.5 3.7-1.5l-1.4-1.1c-.5.6-1.3.9-2.2.9-1.5 0-2.4-.9-2.6-2.3h6.6c.1-.3.1-.6.1-.9zm-6.4-.3c.3-1.2 1.1-1.9 2.2-1.9 1.1 0 1.9.7 2.1 1.9H9.9z"/>',
    aws:
      '<path fill="#FF9900" d="M6.4 14.8c1.6 1.5 3.8 2.4 6.1 2.4 2.2 0 3.9-.7 5.2-1.7.3-.2.6-.2.8.1l.7 1.1c.2.3.1.6-.2.8-1.6 1.3-3.9 2.2-6.5 2.2-2.8 0-5.4-1-7.4-2.9-.3-.2-.3-.6 0-.8l.6-.5c.2-.2.5-.2.7.1z"/>' +
      '<path fill="#FF9900" d="M17.6 13.2c-.4.5-1.2.2-1.5-.2l-2.2-6.4c-.1-.4.1-.7.5-.7h1.3c.3 0 .5.2.6.5l1.3 4.2 1.4-4.2c.1-.3.3-.5.6-.5h1.2c.4 0 .6.3.5.7l-2.1 6.1c-.2.4-.6.7-.9.5z"/>',
    zerodha:
      '<path fill="#387ED1" d="M12 1.8 22 12 12 22.2 2 12 12 1.8z"/>' +
      '<path fill="#fff" d="M12 6.6 17.2 12 12 17.4 6.8 12 12 6.6z"/>',
    entity_research:
      '<circle cx="10" cy="9" r="3.1" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" d="M4.8 19.2c.7-2.6 2.6-3.9 5.2-3.9 1.5 0 2.8.4 3.7 1.2"/>' +
      '<circle cx="16.2" cy="15.2" r="2.5" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" d="M18.2 17.2 20.6 19.6"/>',
    web_search:
      '<circle cx="10.5" cy="10.5" r="6.2" fill="none" stroke="currentColor" stroke-width="1.8"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" d="M15.2 15.2 20.2 20.2"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.4" d="M10.5 6.2c1.6 1.5 2.4 2.8 2.4 4.3s-.8 2.8-2.4 4.3c-1.6-1.5-2.4-2.8-2.4-4.3s.8-2.8 2.4-4.3zM6.4 10.5h8.2"/>',
    image_harvester:
      '<rect x="3" y="4.5" width="18" height="15" rx="2" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<circle cx="8.2" cy="9.2" r="1.5" fill="currentColor"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" d="M4.5 16.2 9 12.2l3 2.6 3.2-3.4L19.5 16"/>',
    instagram:
      '<rect x="3" y="3" width="18" height="18" rx="5" fill="#E1306C"/>' +
      '<circle cx="12" cy="12" r="4" fill="none" stroke="#fff" stroke-width="1.7"/>' +
      '<circle cx="17.1" cy="6.9" r="1.1" fill="#fff"/>',
    whatsapp:
      '<path fill="#25D366" d="M12 2.2A9.6 9.6 0 0 0 3.6 16.4L2.4 21.6l5.4-1.4A9.6 9.6 0 1 0 12 2.2z"/>' +
      '<path fill="#fff" d="M9.1 8.2c.2-.4.4-.4.6-.4h.5c.2 0 .4.1.5.4.2.5.6 1.7.7 1.8.1.2 0 .3-.2.5l-.3.3c-.1.2-.2.3 0 .5.3.4.8 1.2 1.7 1.6.7.3.8.3 1.1.2l.4-.5c.2-.2.4-.2.6 0 .2.1 1.3.6 1.5.7.2.1.4.2.4.4 0 .3-.3 1.1-.7 1.5-.4.4-1.1.7-1.9.6-.6-.1-1.3-.2-2.6-.9-1.6-.8-2.6-2.2-2.7-2.4-.4-.5-1-1.4-1-2.2 0-.7.3-1.2.5-1.7z"/>',
    teams:
      '<rect x="2" y="6" width="12.5" height="12" rx="2" fill="#5B5FC7"/>' +
      '<circle cx="8.2" cy="10.2" r="1.8" fill="#fff"/>' +
      '<path fill="#fff" d="M5.2 16.2c.4-1.5 1.6-2.3 3-2.3s2.6.8 3 2.3H5.2z"/>' +
      '<circle cx="17.4" cy="8" r="2.3" fill="#7B83EB"/>' +
      '<path fill="#7B83EB" d="M14.4 16.6c.4-1.6 1.5-2.5 2.9-2.5 1.3 0 2.4.8 2.8 2.5h-5.7z"/>',
    contacts:
      '<rect x="5" y="3" width="14" height="18" rx="2.2" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<circle cx="12" cy="10" r="2.3" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" d="M8.4 16.6c.6-1.6 1.9-2.4 3.6-2.4s3 .8 3.6 2.4"/>',
    meetings:
      '<rect x="3" y="6" width="13" height="12" rx="2" fill="none" stroke="currentColor" stroke-width="1.7"/>' +
      '<path fill="currentColor" d="M16 10.2 21 7.6v8.8l-5-2.6v-3.6z"/>',
    models:
      '<path fill="currentColor" d="M12 2.2 13.6 7.4 18.8 9 13.6 10.6 12 15.8 10.4 10.6 5.2 9l4.6-1.6L12 2.2z"/>' +
      '<path fill="currentColor" opacity=".55" d="M18.2 14.2 19 16.6 21.4 17.4 19 18.2 18.2 20.6 17.4 18.2 15 17.4 17.4 16.6 18.2 14.2z"/>',
    fallback:
      '<path fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0V8zM12 17v4"/>',
  };

  function brandLogo(c, size) {
    var id = String((c && c.id) || '').toLowerCase();
    var key = LOGO_ALIAS[id] || id;
    var inner = LOGO_INNER[key] || LOGO_INNER.fallback;
    var px = Number(size) || 26;
    if (!isFinite(px) || px < 8 || px > 64) px = 26;
    return '<svg class="cx-logo" xmlns="http://www.w3.org/2000/svg" width="' + px + '" height="' + px +
      '" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + inner + '</svg>';
  }

  // ── status ─────────────────────────────────────────────────────────────
  //
  // A status has to read as a STATE, not as a badge. One dot in the semantic
  // token plus a short phrase, e.g.
  //   "Connected · sheisaanya@gmail.com"   "Not set up"
  //   "Needs attention — token expired"    "On this Mac"

  var DOT_CLS = {
    connected: 'is-connected',
    partial: 'is-partial',
    disconnected: 'is-off',
    error: 'is-error',
    unavailable: 'is-off',
  };

  function accountIdentity(a) {
    if (!a) return '';
    return String(a.identity || a.name || '').trim();
  }

  function accountIdentities(c) {
    var out = [];
    var list = (c && c.accounts) || [];
    for (var i = 0; i < list.length; i++) {
      var id = accountIdentity(list[i]);
      if (id) out.push(id);
    }
    return out;
  }

  function okAccounts(c) {
    var n = 0;
    var list = (c && c.accounts) || [];
    for (var i = 0; i < list.length; i++) if (String((list[i] || {}).state) === 'ok') n++;
    return n;
  }

  function statusInfo(c) {
    c = c || {};
    var s = String(c.status || 'disconnected');
    var detail = c.status_detail ? String(c.status_detail) : '';
    var ids = accountIdentities(c);
    var accounts = c.accounts || [];
    var text;
    if (s === 'connected') {
      if (ids.length === 1) text = 'Connected \u00B7 ' + ids[0];
      else if (ids.length > 1) text = 'Connected \u00B7 ' + ids.length + ' accounts';
      else if (String(c.auth) === 'local') text = 'On this Mac';
      else text = 'Connected';
    } else if (s === 'partial') {
      text = 'Partly connected';
      if (accounts.length) text += ' \u00B7 ' + okAccounts(c) + ' of ' + accounts.length + ' working';
    } else if (s === 'error') {
      text = 'Needs attention' + (detail ? ' \u2014 ' + detail : '');
    } else if (s === 'unavailable') {
      text = String(c.auth) === 'local' ? 'Not available on this Mac' : 'Not available here';
    } else if (s === 'disconnected') {
      text = 'Not set up';
    } else {
      text = s.replace(/[_-]+/g, ' ');
      text = text.charAt(0).toUpperCase() + text.slice(1);
    }
    return { key: s, cls: DOT_CLS[s] || 'is-off', text: text, detail: detail };
  }

  // The account's own state, as a word. 'ok' is the quiet default and renders as
  // nothing at all — only a problem earns a word.
  function accountStateInfo(a) {
    var s = String((a && a.state) || 'ok');
    if (s === 'ok') return { cls: 'is-connected', label: '' };
    if (s === 'error') return { cls: 'is-error', label: 'Failing' };
    return { cls: 'is-partial', label: s.replace(/[_-]+/g, ' ') };
  }

  function iconFor(c) {
    var byId = {
      google: 'mail', gmail: 'mail', 'google-workspace': 'mail', workspace: 'mail',
      notion: 'board', trello: 'board',
      outlook: 'calendar', 'microsoft': 'mail',
      github: 'code', render: 'code', vercel: 'code', netlify: 'code',
      godaddy: 'wallet', zerodha: 'wallet', stripe: 'wallet',
      aws: 'chip', 'model-providers': 'chip', models: 'chip', anthropic: 'chip', openai: 'chip',
      whatsapp: 'chat', teams: 'chat', slack: 'chat', x: 'chat', twitter: 'chat', telegram: 'chat',
      contacts: 'user', meetings: 'activity',
      browser: 'globe', device: 'laptop', mac: 'laptop',
    };
    var id = String((c && c.id) || '').toLowerCase();
    if (byId[id]) return byId[id];
    var byCat = {
      'Email & Calendar': 'mail',
      'Workspace': 'board',
      'Code & Deploy': 'code',
      'Money': 'wallet',
      'AI & Models': 'chip',
      'Research': 'globe',
      'On this Mac': 'laptop',
    };
    return byCat[String((c && c.category) || '')] || 'plug';
  }

  // App.js wraps main-process failures as Error('AANYA_API_ERROR:{...}') — decode
  // the structured fields back out, exactly like its own normalizeIpcError.
  function errInfo(err) {
    var kind = err && err.kind;
    var status = err && err.status;
    var message = (err && err.message) || 'Request failed';
    var raw = err && err.raw;
    var m = typeof message === 'string' && message.match(/^AANYA_API_ERROR:([\s\S]+)$/);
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

  // A failed GET /connectors must never look like an empty list.
  function isMissingRoute(i) {
    if (i.status === 404) return true;
    // Electron strips custom Error props when it serialises across the IPC
    // boundary, so a 404 frequently arrives as text only. Recognise it from the
    // message rather than falling through to the generic failure wording.
    return /404|no such route|not found/i.test(i.message || '');
  }

  function friendlyError(err, what) {
    var i = errInfo(err);
    var dm = devMode();
    // A 404, or a 200 with no list (what a proxy that does not route
    // /connectors* answers), both mean "not on this server".
    if (isMissingRoute(i) || (err && err.kind === 'shape')) {
      return dm
        ? {
          title: 'Connectors aren\u2019t available on this server yet',
          text: 'This server doesn\u2019t expose /connectors (404, or an empty answer from a proxy that does not route /connectors*). The server said: ' + i.message,
        }
        : { title: 'Not available yet', text: 'Connecting your apps will be ready after aanya\u2019s next update. Please check back soon.' };
    }
    if (i.status === 401 || i.status === 403 || i.kind === 'auth') {
      return { title: 'Sign-in expired', text: 'Please sign in again, then try once more.' };
    }
    if (i.kind === 'unreachable' || i.kind === 'offline') {
      return { title: 'Can\u2019t reach aanya', text: 'Check your internet connection and try again.' + (dm ? ' (' + i.message + ')' : '') };
    }
    if (i.kind === 'locked') {
      return { title: 'aanya is locked', text: 'Unlock aanya and try again.' };
    }
    return { title: 'Couldn\u2019t load ' + (what || 'connectors'), text: dm ? i.message : 'Please try again in a moment.' };
  }

  // ── CSS ────────────────────────────────────────────────────────────────
  //
  // Tokens only — styles.css owns the palette in both themes. Deliberately the
  // same shapes, spacing and radii as the Monitors surface so the two read as
  // one product: 48px header, 32px row chip, 12px row radius, --r-lg cards, one
  // small dot carrying the state. No filled pills, no coloured left borders on
  // every row, no boxed stat tiles, no glass, no gradients.

  var CSS = [
    /* ── sidebar entry ── */
    '.cx-nav{padding:0 8px 8px;flex-shrink:0;}',
    '.cx-nav-item{position:relative;display:flex;align-items:center;gap:8px;width:100%;height:36px;',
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
    '.cx-head-titles{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:1px;}',
    '.cx-head-title{font-size:13.5px;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.cx-head-sub{font-size:11px;color:var(--text-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.cx-head-sub[hidden]{display:none;}',
    '.cx-iconbtn{width:30px;height:30px;flex-shrink:0;border-radius:9px;display:grid;place-items:center;',
    'color:var(--text-dim);}',
    '#aanya-cx-back{display:inline-flex;align-items:center;width:auto;height:30px;padding:0 10px 0 6px;gap:2px;',
    'font-size:12.5px;font-weight:550;}',
    '#aanya-cx-back[hidden]{display:none !important;}',
    '.cx-iconbtn:hover{background:var(--panel-2);color:var(--text);}',
    '.cx-iconbtn:disabled{opacity:.5;}',
    '.cx-iconbtn.is-spinning svg{animation:cx-spin .9s linear infinite;}',
    '@keyframes cx-spin{to{transform:rotate(360deg);}}',
    '.cx-sidebar-toggle{display:none;}',
    '#app.sidebar-collapsed .cx-head .cx-sidebar-toggle{display:grid;}',

    '.cx-body{flex:1;min-height:0;overflow-y:auto;padding:18px 26px 48px;}',
    '.cx-inner{max-width:none;margin:0;min-width:0;}',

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

    /* ── the list: category headings over a responsive card grid ── */
    '.cx-group{margin-bottom:22px;min-width:0;}',
    '.cx-group-head{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;',
    'color:var(--text-faint);margin:0 0 10px 2px;}',
    '.cx-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,220px),1fr));gap:12px;min-width:0;}',
    '.cx-row{position:relative;display:flex;flex-direction:column;align-items:flex-start;gap:8px;width:100%;',
    'min-width:0;height:168px;text-align:left;padding:14px 14px 12px;border-radius:var(--r-lg);',
    'border:1px solid var(--line);background:var(--bg-elevated);box-shadow:var(--shadow-sm);overflow:hidden;',
    'transition:border-color var(--dur) var(--ease),background-color var(--dur) var(--ease),box-shadow var(--dur) var(--ease);}',
    '.cx-row:hover{background:var(--hover);border-color:var(--brand-line);box-shadow:var(--shadow-md);}',
    '.cx-row:focus-visible{outline:2px solid var(--focus-ring);outline-offset:2px;}',
    '.cx-row-icon{width:40px;height:40px;flex-shrink:0;border-radius:12px;display:grid;place-items:center;',
    'background:var(--panel);border:1px solid var(--line);color:var(--text);}',
    '.cx-row-icon .cx-logo{display:block;width:26px;height:26px;}',
    '.cx-row-main{min-width:0;width:100%;display:flex;flex-direction:column;gap:3px;}',
    '.cx-row-title{font-size:13.5px;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.cx-row-blurb{font-size:12px;line-height:1.35;color:var(--text-faint);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.cx-row-status{display:flex;align-items:flex-start;gap:7px;width:100%;max-width:100%;min-width:0;',
    'margin-top:auto;font-size:12px;line-height:1.35;color:var(--text-dim);}',
    '.cx-status-text{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.cx-row .cx-status-text{white-space:normal;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;',
    'line-height:1.35;max-height:2.7em;}',
    /* status transitions animate the ONE thing that changed */
    '.cx-row-status.is-changed .cx-status-text{animation:cx-flip .5s var(--ease);}',
    '@keyframes cx-flip{from{opacity:0;}to{opacity:1;}}',
    '.cx-row .cx-dot{margin-top:4px;}',
    '.cx-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;background:var(--text-faint);',
    'transition:background-color var(--dur) var(--ease),box-shadow var(--dur) var(--ease);}',
    '.cx-dot.is-connected{background:var(--success);box-shadow:0 0 0 3px color-mix(in srgb, var(--success) 22%, transparent);}',
    '.cx-dot.is-partial{background:var(--warn);box-shadow:0 0 0 3px color-mix(in srgb, var(--warn) 18%, transparent);}',
    '.cx-dot.is-error{background:var(--danger);box-shadow:0 0 0 3px var(--danger-soft);}',
    '.cx-dot.is-off{background:transparent;box-shadow:inset 0 0 0 1.5px var(--line-strong);}',

    /* ── detail: card aside + the working column ── */
    '.cx-detail{display:grid;grid-template-columns:minmax(260px,320px) minmax(0,1fr);gap:26px;align-items:start;}',
    '.cx-aside{position:sticky;top:0;}',
    '@media (max-width:1120px){.cx-detail{grid-template-columns:minmax(0,1fr);gap:18px;}',
    '.cx-aside{position:static;}}',
    '.cx-card{border:1px solid var(--line);background:var(--panel);border-radius:var(--r-lg);padding:16px;}',
    '.cx-card-head{display:flex;align-items:center;gap:12px;}',
    '.cx-card-head .cx-row-icon{width:44px;height:44px;border-radius:12px;}',
    '.cx-card-head .cx-row-icon .cx-logo{width:28px;height:28px;}',
    '#aanya-cx-head-icon{width:28px;height:28px;border-radius:9px;}',
    '#aanya-cx-head-icon .cx-logo{width:18px;height:18px;}',
    '.cx-card-titles{flex:1;min-width:0;}',
    '.cx-card-name{font-family:var(--font-display);font-size:16.5px;font-weight:500;color:var(--text);margin:0;',
    'line-height:1.25;}',
    '.cx-card-meta{display:flex;align-items:center;gap:7px;margin-top:5px;font-size:11.5px;color:var(--text-faint);',
    'flex-wrap:wrap;min-width:0;}',
    '.cx-card-meta .cx-status-text{color:var(--text-dim);}',
    '.cx-facts{display:flex;flex-direction:column;gap:6px;margin-top:15px;padding-top:14px;',
    'border-top:1px solid var(--line-soft);}',
    '.cx-fact{display:flex;align-items:baseline;gap:8px;font-size:12px;min-width:0;}',
    '.cx-fact-l{color:var(--text-faint);flex-shrink:0;min-width:74px;}',
    '.cx-fact-v{color:var(--text-dim);min-width:0;overflow-wrap:anywhere;}',
    '.cx-detail-note{margin-top:13px;font-size:12px;line-height:1.5;color:var(--text-dim);}',

    /* ── sections ── */
    '.cx-section{margin-bottom:26px;}',
    '.cx-section:last-child{margin-bottom:0;}',
    '.cx-section-head{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;',
    'color:var(--text-faint);margin-bottom:9px;}',
    '.cx-lede{margin:0 0 12px;font-size:12.5px;line-height:1.55;color:var(--text-dim);max-width:64ch;}',
    '.cx-lede:last-child{margin-bottom:0;}',
    '.cx-hint{margin:0;font-size:12px;line-height:1.5;color:var(--text-faint);max-width:64ch;}',
    '.cx-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}',

    /* ── accounts ── */
    '.cx-accounts{border:1px solid var(--line);background:var(--panel);border-radius:var(--r-md);overflow:hidden;}',
    '.cx-account{display:flex;align-items:center;gap:10px;padding:11px 13px;min-width:0;}',
    '.cx-account + .cx-account{border-top:1px solid var(--line-soft);}',
    '.cx-account-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px;}',
    '.cx-account-name{font-size:12.5px;font-weight:550;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.cx-account-id{font-family:var(--font-mono);font-size:11px;color:var(--text-faint);white-space:nowrap;',
    'overflow:hidden;text-overflow:ellipsis;}',
    '.cx-account-id[hidden]{display:none;}',
    '.cx-account-state{font-size:11.5px;color:var(--warn);white-space:nowrap;flex-shrink:0;}',
    '.cx-account-state[hidden]{display:none;}',
    '.cx-account-detail{font-size:11.5px;line-height:1.45;color:var(--text-faint);overflow-wrap:anywhere;}',
    '.cx-account-detail[hidden]{display:none;}',
    '.cx-account-actions{display:flex;align-items:center;gap:8px;flex-shrink:0;}',

    /* ── controls ── */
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
    '.cx-btn-quiet{height:26px;padding:0 9px;border-color:transparent;background:none;color:var(--text-faint);',
    'font-weight:400;}',
    '.cx-btn-quiet:hover{background:var(--hover);color:var(--text-dim);}',
    '.cx-btn-danger{border-color:var(--danger-soft);background:var(--danger-soft);color:var(--danger);}',
    '.cx-btn-danger:hover{background:color-mix(in srgb, var(--danger) 20%, transparent);color:var(--danger);}',
    '.cx-linkbtn{display:inline-flex;align-items:center;gap:5px;height:26px;padding:0 2px;font-size:11.5px;',
    'color:var(--text-faint);text-decoration:underline;text-underline-offset:2px;',
    'text-decoration-color:var(--line-strong);}',
    '.cx-linkbtn:hover{color:var(--text-dim);text-decoration-color:var(--line);}',
    '.cx-linkbtn:focus-visible{outline:2px solid var(--focus-ring);outline-offset:2px;border-radius:4px;}',
    '.cx-ext{color:var(--text-dim);text-decoration:underline;text-underline-offset:2px;',
    'text-decoration-color:var(--line-strong);overflow-wrap:anywhere;}',
    '.cx-ext:hover{color:var(--text);}',

    /* ── fields ── */
    '.cx-field{margin-bottom:15px;}',
    '.cx-field:last-of-type{margin-bottom:0;}',
    '.cx-field-top{display:flex;align-items:baseline;gap:8px;margin-bottom:6px;}',
    '.cx-label{font-size:12px;font-weight:550;color:var(--text-dim);}',
    '.cx-set{font-size:10.5px;letter-spacing:.03em;color:var(--text-faint);background:var(--panel-2);',
    'border:1px solid var(--line);border-radius:20px;padding:1px 7px 2px;}',
    '.cx-set.is-set{color:var(--success);border-color:color-mix(in srgb, var(--success) 30%, transparent);',
    'background:color-mix(in srgb, var(--success) 12%, transparent);}',
    '.cx-input{display:block;width:100%;max-width:520px;padding:8px 11px;border-radius:var(--r-sm);',
    'border:1px solid var(--line-strong);background:var(--panel-2);font-size:13px;color:var(--text);',
    'outline:none;transition:border-color var(--dur-fast) var(--ease);}',
    '.cx-input::placeholder{color:var(--text-faint);}',
    '.cx-input:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;border-color:transparent;}',
    '.cx-input:disabled{opacity:.6;}',
    '.cx-input-mono{font-family:var(--font-mono);font-size:11.5px;}',
    '.cx-env{margin-left:6px;font-family:var(--font-mono);font-size:10.5px;font-weight:400;color:var(--text-faint);}',
    '.cx-help{margin:6px 0 0;font-size:11.5px;line-height:1.5;color:var(--text-faint);max-width:64ch;',
    'overflow-wrap:anywhere;}',
    '.cx-urlrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}',
    '.cx-urlrow .cx-input{flex:1 1 260px;max-width:none;}',

    /* ── inline error (next to the control that failed) ── */
    '.cx-inline-error{display:flex;gap:8px;align-items:flex-start;margin-top:12px;font-size:12px;line-height:1.5;',
    'color:var(--danger);background:var(--danger-soft);border:1px solid var(--danger-soft);border-radius:10px;',
    'padding:9px 11px;max-width:64ch;overflow-wrap:anywhere;}',
    '.cx-inline-error[hidden]{display:none !important;}',
    '.cx-inline-error svg{flex-shrink:0;margin-top:1px;}',
    '.cx-inline-ok{display:flex;gap:8px;align-items:flex-start;margin-top:12px;font-size:12px;line-height:1.5;',
    'color:var(--text-dim);background:var(--panel);border:1px solid var(--line);border-radius:10px;',
    'padding:9px 11px;max-width:64ch;}',
    '.cx-inline-ok[hidden]{display:none !important;}',
    '.cx-inline-ok svg{flex-shrink:0;margin-top:1px;color:var(--success);}',
    '.cx-notice{display:flex;gap:8px;align-items:flex-start;font-size:12px;line-height:1.5;color:var(--text-dim);',
    'background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:9px 11px;max-width:64ch;}',
    '.cx-notice svg{flex-shrink:0;margin-top:1px;color:var(--text-faint);}',
    /* A re-read that failed while content is already on screen: say so at the
       top of the surface, without taking the content away. */
    '.cx-banner{display:flex;align-items:flex-start;gap:8px;margin:0 26px 14px;padding:9px 11px;',
    'font-size:12px;line-height:1.5;color:var(--text-dim);background:var(--panel);border:1px solid var(--line);',
    'border-radius:10px;max-width:72ch;overflow-wrap:anywhere;}',
    '.cx-banner[hidden]{display:none !important;}',
    '.cx-banner svg{flex-shrink:0;margin-top:1px;color:var(--warn);}',
    '.cx-banner-text{flex:1;min-width:0;}',
    '.cx-banner .cx-linkbtn{flex-shrink:0;}',
    '.cx-banner.is-error{color:var(--danger);background:var(--danger-soft);border-color:var(--danger-soft);}',
    '.cx-banner.is-error svg{color:var(--danger);}',

    /* ── states + skeletons (shaped like the real rows) ── */
    '.cx-state{display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:64px 24px;',
    'color:var(--text-faint);}',
    '.cx-state-icon{display:grid;place-items:center;width:44px;height:44px;border-radius:14px;background:var(--panel-2);',
    'border:1px solid var(--line);color:var(--text-dim);margin-bottom:6px;}',
    '.cx-state.is-error .cx-state-icon{color:var(--danger);border-color:var(--danger-soft);background:var(--danger-soft);}',
    '.cx-state-title{font-size:14px;font-weight:600;color:var(--text-dim);}',
    '.cx-state-text{font-size:12.5px;line-height:1.5;max-width:440px;overflow-wrap:anywhere;}',
    '.cx-state-actions{margin-top:10px;display:flex;gap:8px;}',
    '.cx-skel{display:flex;flex-direction:column;align-items:flex-start;gap:10px;height:168px;padding:14px;',
    'border:1px solid var(--line);border-radius:var(--r-lg);background:var(--panel);min-width:0;}',
    '.cx-skel-chip{width:40px;height:40px;border-radius:12px;flex-shrink:0;}',
    '.cx-skel-lines{flex:1;display:flex;flex-direction:column;gap:6px;}',
    '.cx-skel-l1{height:11px;width:32%;border-radius:5px;}',
    '.cx-skel-l2{height:9px;width:52%;border-radius:5px;}',
    '.cx-skel-status{height:9px;width:42%;max-width:150px;border-radius:5px;flex-shrink:0;margin-top:auto;}',
    '.cx-skel-chip,.cx-skel-l1,.cx-skel-l2,.cx-skel-status{background:linear-gradient(90deg,var(--panel-2) 25%,var(--hover) 37%,var(--panel-2) 63%);',
    'background-size:400% 100%;animation:cx-shimmer 1.4s ease-in-out infinite;}',
    '@keyframes cx-shimmer{0%{background-position:100% 0;}100%{background-position:0 0;}}',
    '.cx-skel-head{height:10px;width:120px;border-radius:5px;margin:0 0 10px 12px;',
    'background:linear-gradient(90deg,var(--panel-2) 25%,var(--hover) 37%,var(--panel-2) 63%);',
    'background-size:400% 100%;animation:cx-shimmer 1.4s ease-in-out infinite;}',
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

  // ── data ───────────────────────────────────────────────────────────────

  function hasApi() {
    return !!(window.aanya && typeof window.aanya.apiRequest === 'function');
  }

  function request(method, path, body, timeoutMs) {
    if (!hasApi()) {
      return Promise.reject(Object.assign(new Error('aanya\u2019s API bridge is unavailable in this window.'), { kind: 'offline' }));
    }
    var payload = { method: method, path: path };
    if (body !== undefined) payload.body = body;
    var call = window.aanya.apiRequest(payload);
    // Never leave a button busy forever if the bridge stops answering.
    var ms = timeoutMs || GET_TIMEOUT_MS;
    var timeout = new Promise(function (_res, rej) {
      setTimeout(function () {
        rej(Object.assign(new Error('The request timed out.'), { kind: 'unreachable' }));
      }, ms);
    });
    return Promise.race([call, timeout]).then(function (res) {
      return res && res.data !== undefined ? res.data : res;
    });
  }

  function getConnectors() {
    return request('GET', '/connectors').then(function (data) {
      if (!data || !Array.isArray(data.connectors)) {
        // A 200 with no list is still not a list we can show — say so rather
        // than rendering an empty surface that reads as "nothing connected".
        throw Object.assign(new Error('GET /connectors answered without a "connectors" list (empty response)'), { kind: 'shape' });
      }
      return { connectors: data.connectors, generatedAt: data.generated_at || null };
    });
  }

  function connectorById(id) {
    var list = state.connectors || [];
    for (var i = 0; i < list.length; i++) {
      if (String(list[i] && list[i].id) === String(id)) return list[i];
    }
    return null;
  }

  function flowOf(id) {
    var f = state.flow[id];
    if (!f) {
      f = { phase: 'idle', mode: null, authUrl: null, instructions: '', accountName: null, pasted: '', error: null, ok: null };
      state.flow[id] = f;
    }
    return f;
  }

  function valuesOf(id) {
    if (!state.values[id]) state.values[id] = {};
    return state.values[id];
  }

  function resetFlow(id) {
    state.flow[id] = { phase: 'idle', mode: null, authUrl: null, instructions: '', accountName: null, pasted: '', error: null, ok: null };
    state.connectSig = '';
  }

  function applyCredentialValues(id) {
    if (state.values[id]) delete state.values[id];
  }

  // The mutation endpoints answer with a fresh `status` block. Apply it straight
  // away so the thing he was looking at flips immediately, then reconcile with a
  // real re-read of GET /connectors.
  function applyStatus(id, status) {
    if (!status || typeof status !== 'object') return false;
    var c = connectorById(id);
    if (!c) return false;
    var keys = ['status', 'status_detail', 'accounts', 'fields'];
    var touched = false;
    for (var i = 0; i < keys.length; i++) {
      if (status[keys[i]] !== undefined) { c[keys[i]] = status[keys[i]]; touched = true; }
    }
    return touched;
  }

  // ── DOM: sidebar entry ─────────────────────────────────────────────────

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
    btn.title = 'Connectors \u2014 what aanya is connected to';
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
    var monNav = document.getElementById(NAV_ID.replace('cx-nav', 'mon-nav'));
    var search = document.querySelector('#sidebar .sidebar-search');
    if (monNav && monNav.parentNode) monNav.parentNode.insertBefore(nav, monNav.nextSibling);
    else if (search && search.parentNode) search.parentNode.insertBefore(nav, search);
    else if (sidebar) sidebar.appendChild(nav);

    els.nav = nav;
    els.navBtn = btn;
    els.navCount = btn.querySelector('#aanya-cx-nav-count');
  }

  // monitors.js may already have built its entry, or may build it later; either
  // way Connectors belongs directly underneath it.
  function reorderNav() {
    if (!els.nav) return;
    var monNav = document.getElementById('aanya-mon-nav');
    if (monNav && monNav.parentNode && monNav.nextSibling !== els.nav) {
      monNav.parentNode.insertBefore(els.nav, monNav.nextSibling);
    }
    setNavCount(needsAttentionCount());
  }

  // ── DOM: surface ───────────────────────────────────────────────────────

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
        '<button type="button" class="cx-iconbtn" id="aanya-cx-back" title="All connectors" aria-label="All connectors" hidden>' + icon('chevronLeft', 16) + '<span class="cx-back-word">All connectors</span></button>' +
        '<span class="cx-row-icon" id="aanya-cx-head-icon">' + icon('plug', 17) + '</span>' +
        '<div class="cx-head-titles">' +
          '<div class="cx-head-title" id="aanya-cx-head-title">Connectors</div>' +
          '<div class="cx-head-sub" id="aanya-cx-head-sub" hidden></div>' +
        '</div>' +
        '<button type="button" class="cx-iconbtn" id="aanya-cx-refresh" title="Recheck" aria-label="Recheck connectors">' + icon('refresh', 16) + '</button>' +
        '<button type="button" class="cx-iconbtn" id="aanya-cx-close" title="Close (Esc)" aria-label="Close connectors">' + icon('x', 16) + '</button>' +
      '</header>' +
      '<div class="cx-body" id="aanya-cx-body">' +
        '<div class="cx-banner" id="aanya-cx-banner" role="status" hidden>' +
          icon('alert', 15) +
          '<span class="cx-banner-text" id="aanya-cx-banner-text"></span>' +
          '<button type="button" class="cx-linkbtn" id="aanya-cx-banner-retry">Recheck</button>' +
        '</div>' +
        '<div class="cx-search" id="aanya-cx-search-wrap" role="search" hidden>' +
          '<span class="cx-search-icon">' + icon('search', 14) + '</span>' +
          '<input id="aanya-cx-search" type="search" placeholder="Search connectors" aria-label="Search connectors" autocomplete="off" spellcheck="false">' +
          '<button type="button" class="cx-search-clear" id="aanya-cx-search-clear" hidden aria-label="Clear search">' + icon('x', 13) + '</button>' +
        '</div>' +
        '<div class="cx-inner" id="aanya-cx-inner"></div>' +
      '</div>';

    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(surface);

    els.surface = surface;
    els.body = surface.querySelector('#aanya-cx-body');
    els.inner = surface.querySelector('#aanya-cx-inner');
    els.headIcon = surface.querySelector('#aanya-cx-head-icon');
    els.headTitle = surface.querySelector('#aanya-cx-head-title');
    els.headSub = surface.querySelector('#aanya-cx-head-sub');
    els.back = surface.querySelector('#aanya-cx-back');
    els.refreshBtn = surface.querySelector('#aanya-cx-refresh');
    els.banner = surface.querySelector('#aanya-cx-banner');
    els.bannerText = surface.querySelector('#aanya-cx-banner-text');
    els.search = surface.querySelector('#aanya-cx-search-wrap');
    els.searchInput = surface.querySelector('#aanya-cx-search');
    els.searchClear = surface.querySelector('#aanya-cx-search-clear');

    surface.querySelector('#aanya-cx-close').addEventListener('click', function () { close(); });
    if (els.searchInput) {
      els.searchInput.addEventListener('input', function () {
        state.query = els.searchInput.value;
        if (state.connectorId === null && state.listStatus === 'ready') renderList();
        else updateSearchChrome();
      });
    }
    if (els.searchClear) {
      els.searchClear.addEventListener('click', function () { clearSearch(); });
    }
    els.back.addEventListener('click', function () { showList(); });
    els.refreshBtn.addEventListener('click', function () { refresh(); });
    surface.querySelector('#aanya-cx-banner-retry').addEventListener('click', function () { refresh(); });
    surface.querySelector('#aanya-cx-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
  }

  function setHeader(opts) {
    if (!els.surface) return;
    els.headTitle.textContent = opts.title || 'Connectors';
    if (opts.sub) { els.headSub.textContent = opts.sub; els.headSub.hidden = false; }
    else { els.headSub.textContent = ''; els.headSub.hidden = true; }
    els.headIcon.innerHTML = opts.mark || icon(opts.icon || 'plug', 17);
    els.back.hidden = !opts.back;
  }

  function setNavActive(on) {
    if (!els.navBtn) return;
    els.navBtn.classList.toggle('is-active', !!on);
    els.navBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  function setConversationsDimmed(on) {
    var app = document.getElementById('app');
    if (app) app.classList.toggle(OPEN_CLASS, !!on);
  }

  function needsAttentionCount() {
    var list = state.connectors || [];
    var n = 0;
    for (var i = 0; i < list.length; i++) if (String((list[i] || {}).status) === 'error') n++;
    return n;
  }

  // Only something that genuinely needs him earns a chip; a count of "things you
  // haven't connected" would be noise.
  function setNavCount(n) {
    if (!els.navCount) return;
    if (typeof n === 'number' && n > 0) {
      els.navCount.textContent = String(n);
      els.navCount.hidden = false;
      els.navCount.title = n === 1 ? '1 connector needs attention' : n + ' connectors need attention';
    } else {
      els.navCount.hidden = true;
    }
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

  function setRefreshSpinning(on) {
    if (!els.refreshBtn) return;
    els.refreshBtn.classList.toggle('is-spinning', !!on);
    els.refreshBtn.disabled = !!on;
  }

  function showBanner(msg, isError) {
    if (!els.banner) return;
    if (!msg) { els.banner.hidden = true; els.bannerText.textContent = ''; return; }
    els.bannerText.textContent = String(msg);
    els.banner.classList.toggle('is-error', !!isError);
    els.banner.hidden = false;
  }

  // ── rendering: shared pieces ───────────────────────────────────────────

  function skeleton(n) {
    // Shaped like the real cards — chip, two text lines, a status stub — so
    // nothing jumps when the data lands.
    var html = '<div class="cx-skel-head" aria-hidden="true"></div><div class="cx-grid">';
    for (var i = 0; i < n; i++) {
      html += '<div class="cx-skel" aria-hidden="true">' +
        '<div class="cx-skel-chip"></div>' +
        '<div class="cx-skel-lines"><div class="cx-skel-l1"></div><div class="cx-skel-l2"></div></div>' +
        '<div class="cx-skel-status"></div>' +
        '</div>';
    }
    return html + '</div>';
  }

  function stateBlock(opts) {
    return '<div class="cx-state' + (opts.error ? ' is-error' : '') + (opts.extraClass ? ' ' + opts.extraClass : '') + '" role="status">' +
      '<span class="cx-state-icon">' + icon(opts.icon || 'plug', 20) + '</span>' +
      '<span class="cx-state-title">' + escapeHtml(opts.title) + '</span>' +
      '<span class="cx-state-text">' + escapeHtml(opts.text) + '</span>' +
      (opts.action ? '<span class="cx-state-actions">' +
        '<button type="button" class="cx-btn" id="' + opts.action.id + '">' + icon('refresh', 13) + escapeHtml(opts.action.label) + '</button>' +
        '</span>' : '') +
      '</div>';
  }

  function statusLineHtml(c, opts) {
    var st = statusInfo(c);
    var cls = 'cx-row-status' + (opts && opts.small ? ' is-small' : '');
    return '<span class="' + cls + '" id="' + ((opts && opts.id) || '') + '" data-cx-status-of="' + escapeHtml(String(c.id)) + '">' +
      '<span class="cx-dot ' + st.cls + '"></span>' +
      '<span class="cx-status-text">' + escapeHtml(st.text) + '</span>' +
      '</span>';
  }

  function rowHtml(c) {
    var st = statusInfo(c);
    var blurb = c.blurb ? String(c.blurb) : '';
    // The card itself is the only control. Status is text, never a nested button.
    return '<button type="button" class="cx-row" data-cx-id="' + escapeHtml(String(c.id)) + '"' +
      ' title="' + escapeHtml((c.name || 'Connector') + ' \u00B7 ' + st.text) + '">' +
      '<span class="cx-row-icon">' + brandLogo(c, 26) + '</span>' +
      '<span class="cx-row-main">' +
        '<span class="cx-row-title">' + escapeHtml(c.name || 'Connector') + '</span>' +
        (blurb ? '<span class="cx-row-blurb">' + escapeHtml(blurb) + '</span>' : '') +
      '</span>' +
      statusLineHtml(c, {}) +
      '</button>';
  }

  function grouped(list) {
    var groups = [];
    var index = {};
    var i;
    var push = function (cat) {
      if (index[cat] !== undefined) return index[cat];
      var g = { category: cat, items: [] };
      index[cat] = groups.length;
      groups.push(g);
      return index[cat];
    };
    for (i = 0; i < CATEGORY_ORDER.length; i++) {
      if (!devMode() && DEV_CATEGORIES[CATEGORY_ORDER[i]]) continue;
      push(CATEGORY_ORDER[i]);
    }
    for (i = 0; i < list.length; i++) {
      var c = list[i] || {};
      var cat = displayCategory(c.category);
      if (cat === DEV_GROUP) continue;  // added last, below
      push(cat);                       // ensure the group exists, even if new
      groups[index[cat]].items.push(c);
    }
    var devGroup = { category: DEV_GROUP, items: [] };
    for (i = 0; i < list.length; i++) {
      if (displayCategory((list[i] || {}).category) === DEV_GROUP) devGroup.items.push(list[i]);
    }
    var out = [];
    for (i = 0; i < groups.length; i++) if (groups[i].items.length) out.push(groups[i]);
    if (devGroup.items.length) out.push(devGroup);
    return out;
  }

  function queryText() {
    return String(state.query || '');
  }

  function queryNorm() {
    return queryText().trim().toLowerCase();
  }

  function connectorMatches(c, q) {
    if (!q) return true;
    var name = String((c && c.name) || '').toLowerCase();
    var blurb = String((c && c.blurb) || '').toLowerCase();
    return name.indexOf(q) !== -1 || blurb.indexOf(q) !== -1;
  }

  function visibleList() {
    var q = queryNorm();
    var list = state.connectors || [];
    if (!q) return list.slice();
    var out = [];
    for (var i = 0; i < list.length; i++) {
      if (connectorMatches(list[i], q)) out.push(list[i]);
    }
    return out;
  }

  function flatGrouped(list) {
    var groups = grouped(list);
    var out = [];
    for (var i = 0; i < groups.length; i++) {
      for (var j = 0; j < groups[i].items.length; j++) out.push(groups[i].items[j]);
    }
    return out;
  }

  function updateSearchChrome() {
    if (!els.search) return;
    var show = state.connectorId === null && state.listStatus === 'ready' && (state.connectors || []).length > 0;
    els.search.hidden = !show;
    if (els.searchClear) els.searchClear.hidden = !queryText().length;
  }

  function clearSearch() {
    state.query = '';
    if (els.searchInput && els.searchInput.value) els.searchInput.value = '';
    if (state.connectorId === null && state.listStatus === 'ready') renderList();
    else updateSearchChrome();
    if (els.searchInput) {
      try { els.searchInput.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    }
  }

  // ── rendering: the list ────────────────────────────────────────────────

  function renderList() {
    if (!els.inner) return;
    var list = state.connectors || [];
    var shown = visibleList();
    var q = queryNorm();
    var connected = 0;
    for (var i = 0; i < list.length; i++) {
      var s = String((list[i] || {}).status);
      if (s === 'connected' || s === 'partial') connected++;
    }

    setHeader({
      title: 'Connectors',
      sub: state.listStatus === 'ready'
        ? (q
            ? (shown.length + ' of ' + list.length + ' connectors')
            : (list.length + (list.length === 1 ? ' connector \u00B7 ' : ' connectors \u00B7 ') + connected + ' connected'))
        : '',
      icon: 'plug',
      back: false,
    });
    updateSearchChrome();

    if (state.listStatus === 'loading' || state.listStatus === 'idle') {
      els.inner.innerHTML = skeleton(6);
      return;
    }

    if (state.listStatus === 'error') {
      var e = friendlyError(state.listError);
      els.inner.innerHTML = stateBlock({
        error: true, icon: 'alert', title: e.title, text: e.text,
        action: { id: 'aanya-cx-retry', label: 'Retry' },
      });
      wireAction('#aanya-cx-retry', function () { loadList(); });
      return;
    }

    if (!list.length) {
      els.inner.innerHTML = stateBlock({
        icon: 'plug',
        title: devMode() ? 'No connectors on this server' : 'Nothing to connect yet',
        text: devMode()
          ? 'The server answered, but it listed nothing to connect. That is unusual \u2014 it usually reports every integration, even the ones that are not set up yet.'
          : 'Please check back after aanya\u2019s next update.',
        action: { id: 'aanya-cx-retry', label: 'Check again' },
      });
      wireAction('#aanya-cx-retry', function () { loadList(); });
      return;
    }

    if (!shown.length) {
      els.inner.innerHTML = stateBlock({
        extraClass: 'cx-search-empty',
        icon: 'search',
        title: 'No matching connectors',
        text: 'Nothing matches \u201C' + queryText().trim() + '\u201D. Search looks at the name and the short description. Clear it to see every connector again.',
        action: { id: 'aanya-cx-search-reset', label: 'Clear search' },
      });
      wireAction('#aanya-cx-search-reset', function () { clearSearch(); });
      return;
    }

    var groups = grouped(shown);
    var html = '';
    for (var g = 0; g < groups.length; g++) {
      html += '<div class="cx-group" data-cx-group="' + escapeHtml(groups[g].category) + '">' +
        '<div class="cx-group-head">' + escapeHtml(groups[g].category) + '</div>' +
        '<div class="cx-grid">';
      for (var j = 0; j < groups[g].items.length; j++) html += rowHtml(groups[g].items[j]);
      html += '</div></div>';
    }
    els.inner.innerHTML = html;

    Array.prototype.forEach.call(els.inner.querySelectorAll('.cx-row'), function (row) {
      row.addEventListener('click', function () {
        var id = row.getAttribute('data-cx-id');
        if (id !== null) showConnector(id);
      });
      // A real <button> activates on Enter/Space. preventDefault keeps that to
      // a single click (and stops Space from scrolling the list).
      row.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        row.click();
      });
    });
  }

  // A refresh must not rebuild the surface he is reading. When the same
  // connectors come back in the same order, update only what changed — the dot
  // and the status line, and the copy if the server reworded it.
  function patchList() {
    var list = flatGrouped(visibleList());
    var rows = els.inner ? els.inner.querySelectorAll('.cx-row') : [];
    if (!rows.length || rows.length !== list.length) return false;
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].getAttribute('data-cx-id') !== String(list[i].id)) return false;
    }
    for (var k = 0; k < rows.length; k++) {
      var c = list[k];
      var row = rows[k];
      var st = statusInfo(c);
      var status = row.querySelector('.cx-row-status');
      var dot = row.querySelector('.cx-dot');
      var text = row.querySelector('.cx-status-text');
      var title = row.querySelector('.cx-row-title');
      var blurb = row.querySelector('.cx-row-blurb');
      var changed = dot && dot.className !== 'cx-dot ' + st.cls;

      if (title && title.textContent !== String(c.name || 'Connector')) title.textContent = String(c.name || 'Connector');
      if (blurb && blurb.textContent !== String(c.blurb || '')) blurb.textContent = String(c.blurb || '');
      if (dot) dot.className = 'cx-dot ' + st.cls;
      if (text && text.textContent !== st.text) text.textContent = st.text;
      if (row.getAttribute('title') !== ((c.name || 'Connector') + ' \u00B7 ' + st.text)) {
        row.setAttribute('title', (c.name || 'Connector') + ' \u00B7 ' + st.text);
      }
      if (changed && status) {
        status.classList.remove('is-changed');
        void status.offsetWidth;
        status.classList.add('is-changed');
        (function (el) { setTimeout(function () { el.classList.remove('is-changed'); }, 700); })(status);
      }
    }
    return true;
  }

  // ── rendering: the detail ──────────────────────────────────────────────

  function factHtml(label, value) {
    if (!value) return '';
    return '<div class="cx-fact"><span class="cx-fact-l">' + escapeHtml(label) + '</span>' +
      '<span class="cx-fact-v">' + value + '</span></div>';
  }

  function accountRowHtml(c, a, i) {
    var st = accountStateInfo(a);
    var name = String((a && (a.name || a.identity)) || 'Account');
    var identity = (a && a.identity && a.name && a.identity !== a.name) ? String(a.identity) : '';
    var detail = (a && a.detail) ? String(a.detail) : '';
    var canDisconnect = !!(c.actions && c.actions.disconnect) && !!(a && (a.name || a.identity));
    var confirming = state.confirm && String(state.confirm.id) === String(c.id)
      && String(state.confirm.account) === String(a && (a.name || a.identity));

    var actions = '';
    if (canDisconnect) {
      if (confirming) {
        actions = '<span class="cx-account-actions">' +
          '<button type="button" class="cx-btn cx-btn-quiet" data-cx-confirm-cancel="1">Cancel</button>' +
          '<button type="button" class="cx-btn cx-btn-danger" data-cx-disconnect="' + escapeHtml(String(a.name || a.identity)) + '">Disconnect</button>' +
          '</span>';
      } else {
        actions = '<span class="cx-account-actions">' +
          '<button type="button" class="cx-btn cx-btn-quiet" data-cx-confirm="' + escapeHtml(String(a.name || a.identity)) + '">Disconnect</button>' +
          '</span>';
      }
    }

    return '<div class="cx-account" data-cx-account="' + escapeHtml(String((a && a.name) || i)) + '">' +
      '<span class="cx-dot ' + st.cls + '"></span>' +
      '<span class="cx-account-main">' +
        '<span class="cx-account-name">' + escapeHtml(name) + '</span>' +
        '<span class="cx-account-id"' + (identity ? '' : ' hidden') + '>' + escapeHtml(identity) + '</span>' +
        '<span class="cx-account-detail"' + (detail ? '' : ' hidden') + '>' + escapeHtml(detail) + '</span>' +
      '</span>' +
      '<span class="cx-account-state"' + (st.label ? '' : ' hidden') + '>' + escapeHtml(st.label) + '</span>' +
      actions +
      '</div>';
  }

  function accountsSectionHtml(c) {
    var accounts = c.accounts || [];
    if (!accounts.length) {
      var detail = c.status_detail ? '<p class="cx-lede">' + escapeHtml(String(c.status_detail)) + '</p>' : '';
      return '<section class="cx-section" id="cx-d-accounts">' +
        '<div class="cx-section-head">Accounts</div>' +
        '<div class="cx-notice">' + icon('alert', 15) + '<span>No account is signed in.</span></div>' +
        detail +
        '</section>';
    }
    var rows = '';
    for (var i = 0; i < accounts.length; i++) rows += accountRowHtml(c, accounts[i], i);
    return '<section class="cx-section" id="cx-d-accounts">' +
      '<div class="cx-section-head">' + (accounts.length === 1 ? 'Account' : 'Accounts') + '</div>' +
      '<div class="cx-accounts">' + rows + '</div>' +
      (c.status_detail ? '<p class="cx-lede">' + escapeHtml(String(c.status_detail)) + '</p>' : '') +
      '</section>';
  }

  function hintHtml(hint) {
    if (!hint) return '';
    var h = String(hint).trim();
    var m = h.match(/https?:\/\/[^\s]+/) || h.match(/^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?:\/\S*)?$/i);
    if (!m) return escapeHtml(h);
    var shown = m[0];
    var url = shown.indexOf('http') === 0 ? shown : 'https://' + shown;
    return escapeHtml(h.slice(0, m.index)) +
      '<a class="cx-ext" href="' + escapeHtml(url) + '" data-cx-ext="' + escapeHtml(url) + '" rel="noreferrer">' + escapeHtml(shown) + '</a>' +
      escapeHtml(h.slice(m.index + shown.length));
  }

  // Which "connect" affordance belongs on screen, as a short signature. A silent
  // refresh only rebuilds the panel when this changes, so typed text and focus
  // survive a background re-read.
  function connectSignature(c) {
    var f = flowOf(c.id);
    var parts = [f.phase, f.mode, f.error ? 'e' : '', f.ok ? 'k' : '', devMode() ? 'dev' : ''];
    var fields = c.fields || [];
    for (var i = 0; i < fields.length; i++) parts.push(String(fields[i].env) + ':' + (fields[i].is_set ? '1' : '0') + ':' + (fields[i].kind || ''));
    parts.push('a' + ((c.accounts || []).length));
    parts.push(JSON.stringify(c.actions || {}));
    parts.push(state.confirm && String(state.confirm.id) === String(c.id) ? 'c' + state.confirm.account : 'n');
    return parts.join('|');
  }

  function errorHtml(msg) {
    return '<div class="cx-inline-error"' + (msg ? '' : ' hidden') + ' id="cx-inline-err">' +
      icon('alert', 15) + '<span id="cx-inline-err-text">' + escapeHtml(msg || '') + '</span></div>';
  }

  function okHtml(msg) {
    return '<div class="cx-inline-ok"' + (msg ? '' : ' hidden') + ' id="cx-inline-ok">' +
      icon('check', 15) + '<span>' + escapeHtml(msg || '') + '</span></div>';
  }

  function sectionHtml(head, body) {
    return '<section class="cx-section">' +
      (head ? '<div class="cx-section-head">' + escapeHtml(head) + '</div>' : '') +
      body + '</section>';
  }

  // auth="local" — nothing to sign in to; say what makes it work and its real state.
  function localPanelHtml(c) {
    var st = statusInfo(c);
    return sectionHtml('How it works',
      '<div class="cx-notice">' + icon('laptop', 15) +
        '<span>This one is read straight off this Mac, so there is nothing to sign in to. It works whenever the thing it reads is here.</span>' +
      '</div>' +
      '<p class="cx-lede">' + escapeHtml(st.detail || 'aanya reads it locally whenever it is needed.') + '</p>');
  }

  function signInPanelHtml(c) {
    var acts = c.actions || {};
    var f = flowOf(c.id);
    var browser = String(c.auth) === 'browser';

    if (!acts.start_auth) {
      return sectionHtml('Connect',
        '<div class="cx-notice">' + icon('alert', 15) +
          '<span>' + (devMode()
            ? 'This server does not offer an in-app sign-in for ' + escapeHtml(c.name || 'this connector') + ' yet. It is configured elsewhere for now.'
            : 'Connecting ' + escapeHtml(c.name || 'this') + ' from the app isn\u2019t available yet.') + '</span>' +
        '</div>');
    }

    // The operator has not enabled this sign-in on the server (a shared server
    // registers one OAuth app for everyone): say so instead of offering a
    // button that can only fail.
    if (String(c.status) === 'unavailable' && f.phase !== 'paste' && f.phase !== 'completing') {
      return sectionHtml('Connect',
        '<div class="cx-notice">' + icon('alert', 15) +
          '<span>' + escapeHtml(devMode()
            ? (statusInfo(c).detail || ('Signing in to ' + (c.name || 'this connector') + ' is not enabled on this server yet.'))
            : ('Connecting ' + (c.name || 'this') + ' isn\u2019t available yet.')) + '</span>' +
        '</div>');
    }

    if (f.phase === 'starting') {
      return sectionHtml('Connect',
        '<div class="cx-actions">' +
          '<button type="button" class="cx-btn cx-btn-primary is-busy" disabled>' + icon('spinner', 14) + 'Starting sign-in</button>' +
        '</div>');
    }

    if (f.phase === 'paste') {
      var dmPaste = devMode();
      var who = escapeHtml(c.name || 'this app');
      // Plain mode shows two steps and no raw URL; Developer mode keeps the
      // link field, the server's own instructions and the redirect placeholder.
      var linkRow = dmPaste
        ? '<div class="cx-field">' +
            '<label class="cx-label" for="cx-auth-url">Sign-in link</label>' +
            '<div class="cx-urlrow">' +
              '<input id="cx-auth-url" class="cx-input cx-input-mono" type="text" readonly value="' + escapeHtml(f.authUrl || '') + '">' +
              '<button type="button" class="cx-btn" id="cx-copy">' + icon('copy', 13) + '<span id="cx-copy-label">Copy</span></button>' +
              '<button type="button" class="cx-btn" id="cx-open">' + icon('external', 13) + 'Open in browser</button>' +
            '</div>' +
          '</div>'
        : '<div class="cx-field">' +
            '<div class="cx-label">Step 1 \u2014 Sign in and approve</div>' +
            '<div class="cx-actions">' +
              '<button type="button" class="cx-btn cx-btn-primary" id="cx-open">' + icon('external', 13) + 'Open sign-in page</button>' +
              '<button type="button" class="cx-btn" id="cx-copy">' + icon('copy', 13) + '<span id="cx-copy-label">Copy link</span></button>' +
            '</div>' +
          '</div>';
      return sectionHtml('Connect',
        '<p class="cx-lede">' + (dmPaste
          ? escapeHtml(f.instructions || 'Open the sign-in link, approve access for ' + (c.name || 'this connector') +
              ', then paste the whole address you land on back here.')
          : 'Your browser will open ' + who + '\u2019s sign-in page. After you approve, copy the address from your browser\u2019s address bar and paste it here.') + '</p>' +
        linkRow +
        '<form class="cx-field" id="cx-paste-form" novalidate>' +
          '<label class="cx-label" for="cx-paste">' + (dmPaste ? 'Address you land on' : 'Step 2 \u2014 Paste the address from your browser') + '</label>' +
          '<div class="cx-urlrow">' +
            '<input id="cx-paste" class="cx-input' + (dmPaste ? ' cx-input-mono' : '') + '" type="text" autocomplete="off" spellcheck="false" ' +
              'placeholder="' + (dmPaste ? 'http://localhost:8080/callback?code=...' : 'Paste the address here') + '" value="' + escapeHtml(f.pasted || '') + '">' +
            '<button type="submit" class="cx-btn cx-btn-primary" id="cx-continue">Continue</button>' +
          '</div>' +
          '<p class="cx-help">' + (dmPaste
            ? 'The page itself will probably fail to load \u2014 that is expected. Copy the whole address from the browser bar, including everything after the question mark.'
            : 'After you approve, your browser may show a page that can\u2019t load. That\u2019s normal \u2014 the address at the top is all aanya needs. Copy all of it.') + '</p>' +
        '</form>' +
        errorHtml(f.error) +
        okHtml(f.ok) +
        '<p class="cx-help"><button type="button" class="cx-linkbtn" id="cx-restart">Start over</button></p>');
    }

    if (f.phase === 'completing') {
      return sectionHtml('Connect',
        '<p class="cx-lede">' + escapeHtml(f.instructions || 'Finishing the sign-in.') + '</p>' +
        '<div class="cx-actions">' +
          '<button type="button" class="cx-btn cx-btn-primary is-busy" disabled>' + icon('spinner', 14) + 'Checking the sign-in</button>' +
        '</div>' +
        errorHtml(f.error) +
        okHtml(f.ok));
    }

    if (f.phase === 'waiting') {
      return sectionHtml('Connect',
        '<p class="cx-lede">' + escapeHtml(f.instructions ||
          'The sign-in page is open in your browser. Finish it there, then come back and check.') + '</p>' +
        '<div class="cx-actions">' +
          '<button type="button" class="cx-btn cx-btn-primary" id="cx-check">Check again</button>' +
          (f.authUrl ? '<button type="button" class="cx-btn" id="cx-open">' + icon('external', 13) + 'Open the link again</button>' : '') +
        '</div>' +
        okHtml(f.ok) +
        errorHtml(f.error) +
        '<p class="cx-help"><button type="button" class="cx-linkbtn" id="cx-restart">Start over</button></p>');
    }

    // idle
    var connected = String(c.status) === 'connected' || String(c.status) === 'partial';
    return sectionHtml('Connect',
      '<p class="cx-lede">' + (browser
        ? 'aanya opens the sign-in page in her own browser window, where she is already signed in, and you approve access there.'
        : 'Sign in with ' + escapeHtml(c.name || 'the provider') + ' in your browser, then paste the address you land on back here.') + '</p>' +
      '<div class="cx-actions">' +
        '<button type="button" class="cx-btn cx-btn-primary" id="cx-connect">' +
          (connected ? 'Connect again' : 'Connect') + '</button>' +
      '</div>' +
      (connected ? '<p class="cx-help">Connecting again replaces the stored sign-in with a new one.</p>' : '') +
      errorHtml(f.error));
  }

  function tokenPanelHtml(c) {
    var acts = c.actions || {};
    var f = flowOf(c.id);
    var fields = c.fields || [];
    var vals = valuesOf(c.id);

    if (!acts.set_credentials) {
      return sectionHtml('Credentials',
        '<div class="cx-notice">' + icon('alert', 15) +
          '<span>' + (devMode()
            ? 'This server does not accept credentials for ' + escapeHtml(c.name || 'this connector') + ' from the app. It is configured elsewhere for now.'
            : 'Connecting ' + escapeHtml(c.name || 'this') + ' from the app isn\u2019t available yet.') + '</span>' +
        '</div>');
    }

    if (!fields.length) {
      return sectionHtml('Credentials',
        '<div class="cx-notice">' + icon('alert', 15) +
          '<span>' + (devMode()
            ? 'The server did not list any settings for this connector, so there is nothing to fill in here.'
            : 'Connecting ' + escapeHtml(c.name || 'this') + ' isn\u2019t available yet.') + '</span>' +
        '</div>');
    }

    var rows = '';
    for (var i = 0; i < fields.length; i++) {
      var fld = fields[i] || {};
      var env = String(fld.env || '');
      if (!env) continue;
      var inputId = 'cx-f-' + env;
      var secret = String(fld.kind || '') === 'secret';
      var val = vals[env] !== undefined ? String(vals[env]) : '';
      rows += '<div class="cx-field">' +
        '<div class="cx-field-top">' +
          '<label class="cx-label" for="' + escapeHtml(inputId) + '">' + escapeHtml(fieldLabel(fld)) +
            (devMode() && fld.label ? ' <span class="cx-env">' + escapeHtml(env) + '</span>' : '') + '</label>' +
          '<span class="cx-set' + (fld.is_set ? ' is-set' : '') + '" data-cx-set-for="' + escapeHtml(env) + '">' +
            (fld.is_set ? 'Set' : (fld.required ? 'Not set' : 'Not set, optional')) + '</span>' +
        '</div>' +
        '<input id="' + escapeHtml(inputId) + '" class="cx-input' + (secret || !devMode() ? '' : ' cx-input-mono') + '" ' +
          'type="' + (secret ? 'password' : 'text') + '" data-cx-env="' + escapeHtml(env) + '" ' +
          'autocomplete="off" autocapitalize="off" spellcheck="false" ' +
          'placeholder="' + escapeHtml(fld.placeholder || (fld.is_set ? 'Stored \u2014 leave blank to keep' : '')) + '" ' +
          'value="' + escapeHtml(val) + '">' +
        (fld.hint ? '<p class="cx-help">' + hintHtml(fld.hint) + '</p>' : '') +
        '</div>';
    }

    var setCount = 0;
    for (var k = 0; k < fields.length; k++) if (fields[k] && fields[k].is_set) setCount++;

    return sectionHtml('Credentials',
      '<p class="cx-lede">' + (setCount
        ? (devMode()
            ? 'These values are stored on the server. Only the ones you type here are written \u2014 leave a field blank to keep what is already stored.'
            : 'Kept private to your account. Leave a field blank to keep what\u2019s already saved.')
        : (devMode()
            ? 'Fill these in and aanya will use them straight away, without editing any files by hand.'
            : 'Fill these in and aanya can use them right away. They\u2019re kept private to your account.')) + '</p>' +
      '<form id="cx-cred-form" novalidate>' + rows +
        '<div class="cx-actions">' +
          '<button type="submit" class="cx-btn cx-btn-primary" id="cx-save">Save</button>' +
        '</div>' +
      '</form>' +
      errorHtml(f.error) +
      okHtml(f.ok));
  }

  function connectPanelHtml(c) {
    var auth = String(c.auth || '');
    if (auth === 'local') return localPanelHtml(c);
    if (auth === 'token') return tokenPanelHtml(c);
    return signInPanelHtml(c);
  }

  function detailCardHtml(c) {
    var st = statusInfo(c);
    var accounts = c.accounts || [];
    return '<div class="cx-card">' +
      '<div class="cx-card-head">' +
        '<span class="cx-row-icon">' + brandLogo(c, 28) + '</span>' +
        '<div class="cx-card-titles">' +
          '<h2 class="cx-card-name" title="' + escapeHtml(c.name || 'Connector') + '">' + escapeHtml(c.name || 'Connector') + '</h2>' +
          '<div class="cx-card-meta" id="cx-d-status">' +
            '<span class="cx-dot ' + st.cls + '"></span>' +
            '<span class="cx-status-text">' + escapeHtml(st.text) + '</span>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="cx-facts">' +
        factHtml('Group', escapeHtml(c.category ? displayCategory(c.category) : '\u2014')) +
        factHtml('Signs in by', escapeHtml(AUTH_LABEL[String(c.auth)] || String(c.auth || '\u2014'))) +
        factHtml('Accounts', escapeHtml(accounts.length ? String(accounts.length) : 'None')) +
      '</div>' +
      (st.detail && String(c.status) !== 'error'
        ? '<p class="cx-detail-note">' + escapeHtml(st.detail) + '</p>' : '') +
      (c.docs
        ? '<p class="cx-detail-note"><a class="cx-ext" href="' + escapeHtml(String(c.docs)) + '" data-cx-ext="' + escapeHtml(String(c.docs)) + '" rel="noreferrer">Set-up guide</a></p>'
        : '') +
      '</div>';
  }

  function renderDetail() {
    if (!els.inner) return;
    var c = connectorById(state.connectorId);
    if (!c) {
      // The connector disappeared between the list and the detail (server
      // changed under us) — go back rather than show a broken page.
      showList();
      return;
    }
    var st = statusInfo(c);
    setHeader({
      title: c.name || 'Connector',
      sub: (c.category ? displayCategory(c.category) + ' \u00B7 ' : '') + st.text,
      mark: brandLogo(c, 18),
      back: true,
    });
    updateSearchChrome();

    els.inner.innerHTML =
      '<div class="cx-detail">' +
        '<aside class="cx-aside">' + detailCardHtml(c) + '</aside>' +
        '<div class="cx-detail-main">' +
          accountsSectionHtml(c) +
          '<div id="cx-d-connect"></div>' +
        '</div>' +
      '</div>';

    renderConnect();
    wireAccounts();
  }

  function renderConnect() {
    var c = connectorById(state.connectorId);
    if (!c) return;
    var host = document.getElementById('cx-d-connect');
    if (!host) return;
    host.innerHTML = connectPanelHtml(c);
    state.connectSig = connectSignature(c);
    wireConnect();
    restoreFocusIfNeeded();
  }

  // Re-read the parts of the detail that a background refresh can change.
  function paintDetail() {
    var c = connectorById(state.connectorId);
    if (!c) return;
    var st = statusInfo(c);
    var status = document.getElementById('cx-d-status');
    if (status) {
      status.innerHTML = '<span class="cx-dot ' + st.cls + '"></span>' +
        '<span class="cx-status-text">' + escapeHtml(st.text) + '</span>';
    }
    setHeader({
      title: c.name || 'Connector',
      sub: (c.category ? displayCategory(c.category) + ' \u00B7 ' : '') + st.text,
      mark: brandLogo(c, 18),
      back: true,
    });
    var accHost = document.getElementById('cx-d-accounts');
    if (accHost) {
      var tmp = document.createElement('div');
      tmp.innerHTML = accountsSectionHtml(c);
      // Replacing innerHTML destroys the listeners on the old nodes, so the
      // accounts must be re-wired EVERY time — otherwise the disconnect control
      // goes dead the moment a background re-read repaints this block.
      accHost.innerHTML = tmp.firstChild.innerHTML;
      wireAccounts();
    }
    // Only rebuild the working panel if its shape actually changed — otherwise
    // whatever he was typing and wherever his focus was would be thrown away.
    if (state.connectSig !== connectSignature(c)) renderConnect();
  }

  // ── wiring ─────────────────────────────────────────────────────────────

  function wireAction(sel, fn) {
    var b = els.inner && els.inner.querySelector(sel);
    if (b) b.addEventListener('click', fn);
  }

  var FOCUS_KEY = { field: null, pos: null };

  function rememberFocus() {
    var a = document.activeElement;
    if (!a || !els.inner || !els.inner.contains(a)) { FOCUS_KEY.field = null; return; }
    var key = null;
    if (a.id === 'cx-paste') key = 'paste';
    else if (a.id === 'cx-auth-url') key = 'authurl';
    else if (a.id && a.id.indexOf('cx-f-') === 0) key = a.id;
    else if (a.id === 'cx-connect') key = 'connect';
    else if (a.id === 'cx-save') key = 'save';
    else if (a.id === 'cx-continue') key = 'continue';
    FOCUS_KEY.field = key;
    FOCUS_KEY.pos = typeof a.selectionStart === 'number' ? a.selectionStart : null;
  }

  function restoreFocusIfNeeded() {
    if (!FOCUS_KEY.field) return;
    var el = els.inner && els.inner.querySelector('#' + FOCUS_KEY.field);
    if (!el) return;
    try {
      el.focus({ preventScroll: true });
      if (FOCUS_KEY.pos !== null && typeof el.setSelectionRange === 'function'
          && el.type !== 'password') {
        el.setSelectionRange(FOCUS_KEY.pos, FOCUS_KEY.pos);
      }
    } catch (e) { /* ignore */ }
  }

  function setBusy(btn, on, busyLabel) {
    if (!btn) return;
    if (on) {
      if (!btn.getAttribute('data-cx-label')) btn.setAttribute('data-cx-label', btn.textContent);
      btn.disabled = true;
      btn.classList.add('is-busy');
      if (busyLabel) btn.innerHTML = icon('spinner', 14) + escapeHtml(busyLabel);
    } else {
      var label = btn.getAttribute('data-cx-label');
      btn.disabled = false;
      btn.classList.remove('is-busy');
      if (label !== null) btn.textContent = label;
    }
  }

  function showInlineError(msg) {
    var box = document.getElementById('cx-inline-err');
    var text = document.getElementById('cx-inline-err-text');
    if (!box) return;
    if (text) text.textContent = String(msg || '');
    box.hidden = !msg;
  }

  function showInlineOk(msg) {
    var box = document.getElementById('cx-inline-ok');
    if (!box) return;
    box.hidden = !msg;
  }

  function wireAccounts() {
    Array.prototype.forEach.call(els.inner.querySelectorAll('[data-cx-confirm]'), function (b) {
      b.addEventListener('click', function () {
        state.confirm = { id: state.connectorId, account: b.getAttribute('data-cx-confirm') };
        paintDetail();
      });
    });
    Array.prototype.forEach.call(els.inner.querySelectorAll('[data-cx-confirm-cancel]'), function (b) {
      b.addEventListener('click', function () {
        state.confirm = null;
        paintDetail();
      });
    });
    Array.prototype.forEach.call(els.inner.querySelectorAll('[data-cx-disconnect]'), function (b) {
      b.addEventListener('click', function () {
        var account = b.getAttribute('data-cx-disconnect');
        state.confirm = null;
        disconnect(state.connectorId, account, b);
      });
    });
  }

  function wireConnect() {
    var id = state.connectorId;
    if (!id) return;

    var connectBtn = document.getElementById('cx-connect');
    if (connectBtn) connectBtn.addEventListener('click', function () { startAuth(id, connectBtn); });

    var checkBtn = document.getElementById('cx-check');
    if (checkBtn) checkBtn.addEventListener('click', function () { startAuth(id, checkBtn); });

    var restart = document.getElementById('cx-restart');
    if (restart) restart.addEventListener('click', function () {
      resetFlow(id);
      paintDetail();
    });

    var copy = document.getElementById('cx-copy');
    if (copy) copy.addEventListener('click', function () {
      var url = (flowOf(id).authUrl) || '';
      var label = document.getElementById('cx-copy-label');
      var done = function () { if (label) label.textContent = 'Copied'; };
      var fail = function () { if (label) label.textContent = 'Copy failed'; };
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(url).then(done, fail);
        } else {
          var ta = document.createElement('textarea');
          ta.value = url;
          ta.setAttribute('readonly', '');
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.select();
          var ok = document.execCommand('copy');
          document.body.removeChild(ta);
          ok ? done() : fail();
        }
      } catch (e) { fail(); }
    });

    var open = document.getElementById('cx-open');
    if (open) open.addEventListener('click', function () {
      var url = flowOf(id).authUrl;
      if (url) openExternal(url);
    });

    var paste = document.getElementById('cx-paste');
    if (paste) {
      paste.addEventListener('input', function () { flowOf(id).pasted = paste.value; });
      paste.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') {
          e.preventDefault();
          completeAuth(id, null);
        }
      });
    }

    var form = document.getElementById('cx-paste-form');
    if (form) form.addEventListener('submit', function (e) {
      e.preventDefault();
      completeAuth(id, null);
    });

    var credForm = document.getElementById('cx-cred-form');
    if (credForm) {
      Array.prototype.forEach.call(credForm.querySelectorAll('[data-cx-env]'), function (input) {
        input.addEventListener('input', function () {
          valuesOf(id)[input.getAttribute('data-cx-env')] = input.value;
        });
      });
      credForm.addEventListener('submit', function (e) {
        e.preventDefault();
        saveCredentials(id, null);
      });
    }

    Array.prototype.forEach.call(els.inner.querySelectorAll('[data-cx-ext]'), function (a) {
      a.addEventListener('click', function (e) {
        e.preventDefault();
        openExternal(a.getAttribute('data-cx-ext'));
      });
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

  // ── flows ──────────────────────────────────────────────────────────────

  function startAuth(id, btn) {
    var f = flowOf(id);
    var first = f.phase === 'idle' || f.phase === 'failed';
    f.error = null;
    f.ok = null;
    f.phase = first ? 'starting' : 'completing';
    if (first) { f.mode = null; f.authUrl = null; f.instructions = ''; }
    setBusy(btn, true, first ? 'Starting sign-in' : 'Checking the sign-in');
    paintDetail();

    var body = f.accountName ? { account_name: f.accountName } : {};
    return request('POST', '/connectors/' + encodeURIComponent(id) + '/auth/start', body, POST_TIMEOUT_MS)
      .then(function (data) {
        data = data || {};
        var mode = String(data.mode || 'none');
        f.mode = mode;
        f.authUrl = data.auth_url || null;
        f.instructions = data.instructions || '';
        if (data.account_name) f.accountName = data.account_name;
        f.error = null;
        if (mode === 'paste_back') f.phase = 'paste';
        else if (mode === 'browser_url') f.phase = 'waiting';
        else f.phase = 'waiting';
        paintDetail();
        if (mode === 'browser_url' && f.authUrl) openExternal(f.authUrl);
        return null;
      })
      .catch(function (err) {
        f.phase = 'failed';
        f.error = actionErrorText(err);
        paintDetail();
        return null;
      });
  }

  function completeAuth(id, btn) {
    var f = flowOf(id);
    var pasted = String(f.pasted || '').trim();
    var c = connectorById(id);
    if (!pasted) {
      f.error = 'Paste the address you landed on first.';
      paintDetail();
      var p = document.getElementById('cx-paste');
      if (p) p.focus();
      return Promise.resolve();
    }
    f.error = null;
    f.ok = null;
    f.phase = 'completing';
    setBusy(btn || document.getElementById('cx-continue'), true, 'Checking');
    paintDetail();

    var body = { callback: pasted };
    if (f.accountName) body.account_name = f.accountName;

    return request('POST', '/connectors/' + encodeURIComponent(id) + '/auth/complete', body, POST_TIMEOUT_MS)
      .then(function (data) {
        data = data || {};
        if (data.ok === false || data.error) {
          // Keep every character he pasted so he can fix it instead of retyping.
          f.phase = 'paste';
          f.error = String(data.error || 'That did not complete the sign-in.');
          paintDetail();
          return null;
        }
        if (Array.isArray(data.accounts) && c) c.accounts = data.accounts;
        if (data.status) applyStatus(id, data.status);
        f.phase = 'done';
        f.pasted = '';
        f.ok = 'Signed in.';
        paintDetail();
        return loadList({ silent: true });
      })
      .catch(function (err) {
        f.phase = 'paste';
        f.error = actionErrorText(err);
        paintDetail();
        return null;
      });
  }

  function saveCredentials(id, btn) {
    var f = flowOf(id);
    var c = connectorById(id);
    var vals = valuesOf(id);
    var fields = (c && c.fields) || [];
    var values = {};
    var i;
    for (i = 0; i < fields.length; i++) {
      var env = fields[i] && fields[i].env;
      if (!env) continue;
      var v = vals[String(env)];
      if (typeof v === 'string' && v.length) values[String(env)] = v;
    }
    if (!Object.keys(values).length) {
      f.error = 'Nothing to save \u2014 fill in at least one field.';
      f.ok = null;
      paintDetail();
      return Promise.resolve();
    }
    f.error = null;
    f.ok = null;
    setBusy(btn || document.getElementById('cx-save'), true, 'Saving');

    return request('POST', '/connectors/' + encodeURIComponent(id) + '/credentials', { values: values }, POST_TIMEOUT_MS)
      .then(function (data) {
        data = data || {};
        if (data.error) {
          f.error = String(data.error);
          paintDetail();
          return null;
        }
        // Typed values are dropped the moment they are stored — they must not
        // live on in this window any longer than the request needs them.
        applyCredentialValues(id);
        if (data.status) applyStatus(id, data.status);
        f.ok = 'Saved.';
        paintDetail();
        // The password inputs are now empty; do not put focus back in one.
        FOCUS_KEY.field = null;
        return loadList({ silent: true });
      })
      .catch(function (err) {
        f.error = actionErrorText(err);
        paintDetail();
        return null;
      });
  }

  function disconnect(id, account, btn) {
    var f = flowOf(id);
    f.error = null;
    f.ok = null;
    setBusy(btn, true, 'Disconnecting');

    var body = {};
    if (account) body.account_name = account;

    return request('POST', '/connectors/' + encodeURIComponent(id) + '/disconnect', body, POST_TIMEOUT_MS)
      .then(function (data) {
        data = data || {};
        if (data.error) {
          f.error = String(data.error);
          paintDetail();
          return null;
        }
        if (data.status) applyStatus(id, data.status);
        else {
          var c = connectorById(id);
          if (c) { c.accounts = []; c.status = 'disconnected'; }
        }
        f.ok = 'Disconnected.';
        paintDetail();
        return loadList({ silent: true });
      })
      .catch(function (err) {
        f.error = actionErrorText(err);
        paintDetail();
        return null;
      });
  }

  // ── loading ────────────────────────────────────────────────────────────

  function loadList(opts) {
    // 'silent' = we already have something on screen: refresh in place instead of
    // flashing the skeleton over content he was reading.
    var silent = !!(opts && opts.silent) && state.listStatus === 'ready';
    if (!silent) {
      state.listStatus = 'loading';
      state.listError = null;
      if (state.connectorId === null) renderList();
    }
    setRefreshSpinning(true);

    return getConnectors().then(function (res) {
      state.connectors = res.connectors;
      state.generatedAt = res.generatedAt;
      state.listStatus = 'ready';
      state.listError = null;
      showBanner(null);
      setNavCount(needsAttentionCount());
      setRefreshSpinning(false);
      repaint();
    }).catch(function (err) {
      setRefreshSpinning(false);
      if (silent) {
        // Keep what he is reading, but never let a failed re-read pass as fresh.
        state.listError = err;
        showBanner('Couldn\u2019t recheck just now \u2014 this is the last status aanya read.' + (devMode() ? ' ' + errInfo(err).message : ''), true);
        return null;
      }
      state.listStatus = 'error';
      state.listError = err;
      state.connectors = [];
      setNavCount(0);
      repaint();
      return null;
    });
  }

  // Repaint whichever view is current, preferring an in-place update.
  function repaint() {
    if (state.connectorId === null) {
      if (state.listStatus === 'error' || state.listStatus === 'loading' || state.listStatus === 'idle') {
        renderList();
        return;
      }
      if (!patchList()) renderList();
      else updateSearchChrome();
      return;
    }
    if (state.listStatus === 'error') { renderList(); return; }
    paintDetail();
  }

  // ── navigation ─────────────────────────────────────────────────────────

  function scrollTop() {
    if (els.body) els.body.scrollTop = 0;
  }

  function showList() {
    if (state.connectorId !== null) resetFlow(state.connectorId);
    state.connectorId = null;
    state.confirm = null;
    if (state.listStatus === 'ready' && state.connectors.length) {
      renderList();
      loadList({ silent: true });
    } else {
      // A previous failure has to be retried deliberately, not silently.
      if (state.listStatus === 'error') loadList();
      else if (state.listStatus !== 'loading') loadList();
    }
    scrollTop();
    positionSurface();
  }

  function showConnector(id) {
    state.connectorId = String(id);
    state.confirm = null;
    resetFlow(state.connectorId);
    renderDetail();
    scrollTop();
    positionSurface();
    // Re-read on open so the detail is never stale, but without a skeleton over
    // content that is already there.
    loadList({ silent: true });
  }

  // ── open / close ───────────────────────────────────────────────────────

  function open() {
    init();
    if (!els.surface) return;
    // Overlays must never stack — opening Connectors takes Monitors and
    // Teach aanya away (they sit on the same layer).
    ['AanyaMonitors', 'AanyaLearn'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    watchDevMode(rerenderForDevMode);
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    setNavActive(true);
    setConversationsDimmed(true);
    showList();
    try { els.surface.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    if (els.surface) els.surface.hidden = true;
    setNavActive(false);
    setConversationsDimmed(false);
  }

  function rerenderForDevMode() {
    if (!state.open) return;
    if (state.connectorId !== null) renderDetail();
    else if (state.listStatus === 'ready' || state.listStatus === 'error') renderList();
  }

  function refresh() {
    if (!state.open) return;
    // Rechecking is the same read either way; the current view repaints in place.
    return loadList({ silent: state.listStatus === 'ready' });
  }

  function wireKeys() {
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      if (!state.open) return;
      // Don't steal Escape from an app modal that is on top of us.
      if (document.querySelector('.modal-backdrop.open, .ctx-menu.show, .theme-menu.show')) return;
      e.preventDefault();
      e.stopPropagation();
      // A typed search clears first; closing the surface on the first Escape
      // would throw away the filter before he can see the full list again.
      if (state.connectorId === null && els.searchInput &&
          document.activeElement === els.searchInput && queryText()) {
        clearSearch();
        return;
      }
      if (state.connectorId !== null) showList();
      else close();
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

  // Two overlays must never stack. Connectors closing Monitors is easy (it calls
  // AanyaMonitors.close() directly); the reverse has to come from this side,
  // because monitors.js knows nothing about this surface. Two ways, so neither
  // path can leave both up: the Monitors sidebar row is intercepted before it
  // swaps (instant), and if Monitors appears for any other reason the surface
  // itself is watched and this one stands down.
  function wireMonitorsGuard() {
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (!pathMatches(e, '#aanya-mon-nav-item')) return;
      close();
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
    var mo = new MutationObserver(function () {
      if (app.hidden && state.open) close();
    });
    mo.observe(app, { attributes: true, attributeFilter: ['hidden'] });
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
      return {
        ready: state.ready,
        open: state.open,
        cssMode: state.cssMode,
        connectorId: state.connectorId,
        listStatus: state.listStatus,
        count: (state.connectors || []).length,
        flow: state.connectorId && state.flow[state.connectorId] ? state.flow[state.connectorId].phase : null,
        confirm: state.confirm ? { id: state.confirm.id, account: state.confirm.account } : null,
      };
    },
  };
})();
