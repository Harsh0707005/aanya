/* desktop/renderer/monitors.js — aanya's "Monitors" surface.
 *
 * GET /monitors returns two lists on purpose: `monitors` (watchers — instant
 * push: gmail_imap / browser_dom / web_page) and `scheduled` (the schedules
 * system, a check every N minutes). Both are first-class rows here. A
 * scheduled monitor opens via GET /monitors/scheduled/{id}; a watcher opens
 * via GET /monitors/{id}. The id spaces are independent and can collide.
 *
 * Self-contained by design: it injects its own CSS and DOM, talks to the
 * server ONLY through window.aanya.apiRequest (so session/token handling is
 * inherited), and never appends anything to #messages-inner or otherwise
 * touches the conversation rendering owned by app.js.
 *
 * Public surface: window.AanyaMonitors = { init, open, close, refresh }.
 * open() closes Connectors and Teach aanya, so only one surface is ever up.
 *
 * WORDING: plain words by default ("Alerts you right away", "Checks every
 * hour", Pause / Resume / Delete). Watcher/schedule, raw cadence, HTTP status
 * codes and raw server errors appear only with Settings → Developer mode on.
 *
 * CREATING: POST /monitors/create hands the request to a background task and
 * answers with its id. The surface follows that task (GET /tasks/{id}) until
 * it finishes, then re-reads the list and says plainly whether a monitor
 * appeared. A create answer with no task and no monitor is a failure, never a
 * silent success (an empty 200 is what a proxy that does not route /monitors*
 * returns).
 *
 * NOTE ON CSS: index.html ships a strict Content-Security-Policy
 * (style-src 'self', no 'unsafe-inline'), which BLOCKS both <style> elements
 * and constructable stylesheets. applyCss() therefore probes a real <style>
 * element first and, when the page's CSP refuses it, appends the same rules to
 * an accessible same-origin stylesheet with CSSStyleSheet.insertRule (CSSOM
 * manipulation is not an inline-style source, so CSP permits it).
 *
 * NOTE ON DISMISSAL (see wireDelegation): clicking a conversation has to take
 * the surface away. The obvious BUBBLE-phase document listener does NOT work
 * here, and the reason is not stopPropagation — app.js's own .convo-item
 * handler runs FIRST and calls openConversation() → renderConvoList(), which
 * replaces the list's innerHTML, so by the time a bubble listener runs the
 * clicked row is DETACHED and `e.target.closest('#convo-list .convo-item')` is
 * null. The handler therefore matches against composedPath() (snapshotted at
 * dispatch time, so it still holds the original row and #convo-list) and runs
 * in the CAPTURE phase, before app.js can tear the row down.
 */
(function () {
  'use strict';

  // Singleton: if something already installed this surface on the page, do not
  // build a second one (a duplicate <script> tag must not steal the public API
  // while the first instance keeps the DOM).
  if (window.AanyaMonitors && window.AanyaMonitors.__installed) return;

  var SURFACE_ID = 'aanya-monitors';
  var NAV_ID = 'aanya-mon-nav';
  var NAV_ITEM_ID = 'aanya-mon-nav-item';
  var STYLE_ID = 'aanya-monitors-style';
  var OPEN_CLASS = 'aanya-mon-open';   // on #app, while the surface is up

  var TICK_MS = 30000;      // relative-time refresh, ONLY while the view is open
  var FETCH_TIMEOUT_MS = 12000;

  var state = {
    ready: false,
    open: false,
    cssMode: 'none',
    monitorId: null,        // null => list view, otherwise the open monitor
    monitorKind: null,      // 'watcher' | 'schedule' — which id space monitorId is in
    monitors: null,         // last loaded watcher list
    scheduled: null,        // last loaded scheduled-monitor list
    detail: null,           // last loaded { monitor, events }
    listStatus: 'idle',     // idle | loading | ready | error
    detailStatus: 'idle',
    listError: null,
    detailError: null,
    note: null,        // server-supplied health note (store unreachable / daemon down)
    degraded: false,
    ticker: null,
    ro: null,
    compose: false,         // plain-language "add a monitor" surface
    composeDraft: '',
    composeError: null,
    setup: null,            // { phase: 'working' } while create is in flight
    setupToken: 0,
    confirm: null,          // { id, kind, name, fromDetail } — remove is two steps
    confirmBusy: false,
    controlNote: null,      // mutation failure (404 degrade, etc.) — list stays up
    staged: [],             // compose attachments, same shape as the chat composer
    created: [],            // monitors this session created, kept if a refresh omits them
    busyKey: null,          // kind:id while a toggle request is in flight
    controlTone: 'warn',    // 'warn' | 'ok' | 'error' — how controlNote is painted
    controlDetail: null,    // raw reason behind controlNote (Developer mode only)
    pending: null,          // { taskId, prompt, before, token, startedAt, misses, timer } while a create runs
  };

  var MAX_UPLOAD_BYTES = 100 * 1024 * 1024;
  var CONTROL_MISSING = 'That isn\u2019t available yet, so nothing was changed.';
  var CONTROL_MISSING_DEV = 'These controls aren\u2019t on this server yet (404). Start, stop, remove, and create didn\u2019t run, so nothing was changed.';
  var CREATE_POLL_MS = 2500;
  var CREATE_LIMIT_MS = 10 * 60 * 1000;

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
  var attachSeq = 0;

  var els = {};

  // ── local helpers (cannot import from app.js) ──────────────────────────

  function escapeHtml(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  var FALLBACK_ICONS = {
    activity: '<path d="M4 14h3l2-5 3 10 2-7h4"/>',
    mail: '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3.5 7.5l8.5 6 8.5-6"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.7 2.6 4 5.6 4 9s-1.3 6.4-4 9c-2.7-2.6-4-5.6-4-9s1.3-6.4 4-9z"/>',
    user: '<circle cx="12" cy="8.5" r="3.6"/><path d="M4.5 20c.8-3.6 3.7-5.6 7.5-5.6s6.7 2 7.5 5.6"/>',
    refresh: '<path d="M20 11a8 8 0 0 0-14.3-4.3L4 8.5M4 4v4.5h4.5M4 13a8 8 0 0 0 14.3 4.3L20 15.5M20 20v-4.5h-4.5"/>',
    alert: '<circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.2M12 16.3v.1"/>',
    check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    sparkle: '<path d="M12 3.5l1.9 5.1 5.1 1.9-5.1 1.9L12 17.5l-1.9-5.1L5 10.5l5.1-1.9L12 3.5zM18.5 16l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7.7-1.8z"/>',
    chevron: '<path d="M9 6l6 6-6 6"/>',
    chevronLeft: '<path d="M15 6l-6 6 6 6"/>',
    x: '<path d="M18 6L6 18M6 6l12 12"/>',
    sidebar: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    trash: '<path d="M4 7h16M9 7V5h6v2M7 7l1 13h8l1-13"/>',
    paperclip: '<path d="M21.44 11.05 12.25 20.24a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 1 1 5.66 5.66l-9.2 9.19a2 2 0 1 1-2.83-2.83l8.49-8.48"/>',
    send: '<path d="M5 12h14M13 6l6 6-6 6"/>',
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

  function relLong(iso) {
    if (!iso) return '';
    var t = new Date(iso).getTime();
    if (!isFinite(t)) return '';
    var sec = Math.max(0, (Date.now() - t) / 1000);
    if (sec < 45) return 'just now';
    var mins = Math.floor(sec / 60);
    if (mins < 60) return mins <= 1 ? '1 minute ago' : mins + ' minutes ago';
    var hours = Math.floor(mins / 60);
    if (hours < 24) return hours === 1 ? '1 hour ago' : hours + ' hours ago';
    var days = Math.floor(hours / 24);
    if (days < 2) return 'yesterday';
    if (days < 7) return days + ' days ago';
    return absDate(iso);
  }

  function absDate(iso) {
    var t = new Date(iso);
    if (isNaN(t.getTime())) return '';
    var now = new Date();
    var opts = { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' };
    if (t.getFullYear() !== now.getFullYear()) opts.year = 'numeric';
    return t.toLocaleString(undefined, opts);
  }

  function absFull(iso) {
    var t = new Date(iso);
    if (isNaN(t.getTime())) return '';
    return t.toLocaleString(undefined, {
      weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
      hour: 'numeric', minute: '2-digit', second: '2-digit',
    });
  }

  function dayLabel(iso) {
    var t = new Date(iso);
    if (isNaN(t.getTime())) return 'Earlier';
    var startOf = function (d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(); };
    var diff = Math.round((startOf(new Date()) - startOf(t)) / 86400000);
    if (diff <= 0) return 'Today';
    if (diff === 1) return 'Yesterday';
    if (diff < 7) return t.toLocaleDateString(undefined, { weekday: 'long' });
    return t.toLocaleDateString(undefined, {
      day: 'numeric', month: 'long', year: t.getFullYear() === new Date().getFullYear() ? undefined : 'numeric',
    });
  }

  function dayKey(iso) {
    var t = new Date(iso);
    return isNaN(t.getTime()) ? '' : (t.getFullYear() + '-' + t.getMonth() + '-' + t.getDate());
  }

  function prettyType(type) {
    var s = String(type || 'monitor');
    var known = { gmail_imap: 'Gmail', gmail: 'Gmail', web_page: 'Web page', browser_dom: 'Web page', x_dm: 'X DMs' };
    if (known[s]) return known[s];
    return s.replace(/[_-]+/g, ' ').replace(/\b\w/g, function (c) { return c.toUpperCase(); });
  }

  // Plain labels for everyone; the raw server status is the tooltip in
  // Developer mode.
  var STATUS = {
    running: { label: 'On', cls: 'is-running' },
    starting: { label: 'Starting', cls: 'is-running' },
    stopped: { label: 'Paused', cls: 'is-stopped' },
    error: { label: 'Problem', cls: 'is-error' },
    enabled: { label: 'On', cls: 'is-running' },
    disabled: { label: 'Paused', cls: 'is-stopped' },
  };

  function statusOf(status) {
    if (STATUS[status]) return STATUS[status];
    if (devMode()) return { label: String(status || 'idle').replace(/[_-]+/g, ' '), cls: 'is-idle' };
    return { label: 'Waiting', cls: 'is-idle' };
  }

  // "every 1 hour(s)" → "Checks every hour"; "daily at 08:00" → "Checks daily at 8:00 AM".
  function plainCadence(c) {
    var s = String(c || '').replace(/^\s+|\s+$/g, '');
    if (!s) return 'Checks on a schedule';
    if (s === 'once') return 'Checks once';
    s = s.replace(/\b(\d{1,2}):(\d{2})\b/g, function (_m, h, mi) {
      var d = new Date(2000, 0, 1, Number(h), Number(mi));
      try { return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }); } catch (e) { return h + ':' + mi; }
    });
    s = s.replace(/\bevery 1 (day|hour|minute)\(s\)/, 'every $1');
    s = s.replace(/\b(day|hour|minute)\(s\)/, '$1s');
    return 'Checks ' + s;
  }

  // Mechanism line under a monitor's name.
  function mechanismText(m, schedule) {
    if (schedule) return plainCadence(m && m.cadence);
    var t = m && m.type ? prettyType(m.type) : '';
    return 'Alerts you right away' + (t && t !== 'Monitor' ? ' \u00B7 ' + t : '');
  }

  function typeIcon(type) {
    var t = String(type || '');
    if (/gmail|mail|email/i.test(t)) return 'mail';
    if (/x_dm|twitter|dm\b/i.test(t)) return 'user';
    if (/web|browser|url|http|page|dom/i.test(t)) return 'globe';
    return 'activity';
  }

  function agoText(iso) {
    if (!iso) return 'not checked yet';
    return 'last checked ' + relLong(iso);
  }

  // next_run_at is in the future. relLong clamps that to "just now".
  function relFuture(iso) {
    if (!iso) return '';
    var t = new Date(iso).getTime();
    if (!isFinite(t)) return '';
    var sec = (t - Date.now()) / 1000;
    if (sec < 45) return 'any moment';
    var mins = Math.round(sec / 60);
    if (mins < 60) return 'in ' + (mins <= 1 ? '1 minute' : mins + ' minutes');
    var hours = Math.round(mins / 60);
    if (hours < 48) return 'in ' + (hours === 1 ? '1 hour' : hours + ' hours');
    return absDate(iso);
  }

  function isSchedule(m) {
    return !!(m && m.kind === 'schedule');
  }

  // App.js wraps main-process failures as Error('AANYA_API_ERROR:{...}') —
  // decode the structured fields back out, exactly like its normalizeIpcError.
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
    var info = {
      kind: kind, status: status,
      message: String(raw || message || 'Request failed'),
    };
    // Electron's IPC boundary keeps `message` and drops custom Error fields,
    // so a 404 often arrives with no `.status`. The AANYA_API_ERROR prefix
    // above recovers it when present; this catches a bare "404" / "Not Found".
    if (info.status == null && /404|not found/i.test(String(message || '') + '\n' + String(raw || '') + '\n' + info.message)) {
      info.status = 404;
    }
    return info;
  }

  function isNotFound(err) {
    var i = errInfo(err);
    return i.status === 404 || /404|not found/i.test(i.message || '');
  }

  function friendlyError(err) {
    var i = errInfo(err);
    var dm = devMode();
    if (i.status === 404 || i.kind === 'shape') {
      return {
        title: 'Monitors aren\u2019t available yet',
        text: dm
          ? 'This server doesn\u2019t expose /monitors (404, or an empty answer from a proxy that does not route /monitors*). The server said: ' + i.message
          : 'They\u2019ll be ready after aanya\u2019s next update. Please check back soon.',
      };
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
    return { title: 'Couldn\u2019t load your monitors', text: dm ? i.message : 'Please try again in a moment.' };
  }

  // ── CSS ────────────────────────────────────────────────────────────────
  //
  // Restraint is the point. Tokens only (styles.css owns the palette, both
  // themes); no filled amber pills, no coloured left borders on every card, no
  // boxed stat tiles. One small accent dot carries the found/nothing-new
  // distinction and everything else is quiet type on --panel.

  var CSS = [
    /* ── sidebar entry (sits above the conversation filter) ── */
    '.mon-nav{padding:2px 8px 0;flex-shrink:0;}',
    '.mon-nav-item{position:relative;display:flex;align-items:center;gap:8px;width:100%;height:36px;margin-bottom:1px;',
    'text-align:left;padding:0 8px 0 12px;border-radius:10px;overflow:hidden;color:var(--text-dim);}',
    '.mon-nav-item::before{content:"";position:absolute;left:0;top:9px;bottom:9px;width:3px;border-radius:0 3px 3px 0;',
    'background:var(--brand);transform:scaleY(0);transition:transform .2s var(--ease);}',
    '.mon-nav-item:hover{background:var(--hover);color:var(--text);}',
    '.mon-nav-item.is-active{background:var(--active-row);color:var(--text);}',
    '.mon-nav-item.is-active::before{transform:scaleY(1);}',
    '.mon-nav-item .mon-nav-icon{display:grid;place-items:center;flex-shrink:0;color:var(--text-faint);}',
    '.mon-nav-item:hover .mon-nav-icon,.mon-nav-item.is-active .mon-nav-icon{color:var(--brand-ink);}',
    '.mon-nav-item .mon-nav-label{flex:1;min-width:0;font-size:13px;font-weight:550;white-space:nowrap;',
    'overflow:hidden;text-overflow:ellipsis;}',
    '.mon-nav-count{flex-shrink:0;font-size:11px;font-variant-numeric:tabular-nums;color:var(--text-faint);',
    'background:var(--panel-2);border:1px solid var(--line);border-radius:20px;padding:1px 7px 2px;}',
    '.mon-nav-count[hidden]{display:none;}',

    /* ── surface shell ── */
    '#aanya-monitors{position:absolute;top:0;right:0;bottom:0;left:var(--mon-left,268px);z-index:30;',
    'display:flex;flex-direction:column;background:var(--bg);animation:mon-fade .18s var(--ease);}',
    '#aanya-monitors[hidden]{display:none !important;}',
    '@keyframes mon-fade{from{opacity:0;}to{opacity:1;}}',
    '.mon-head{height:48px;flex-shrink:0;display:flex;align-items:center;gap:6px;padding:0 10px 0 16px;',
    'border-bottom:1px solid var(--line-soft);background:color-mix(in srgb, var(--bg) 86%, transparent);',
    '-webkit-app-region:drag;}',
    '.mon-head > *{-webkit-app-region:no-drag;}',
    '#app.sidebar-collapsed .mon-head{padding-left:84px;}',
    '.mon-head-titles{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:1px;}',
    '.mon-head-title{font-size:13.5px;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.mon-head-sub{font-size:11px;color:var(--text-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.mon-head-sub[hidden]{display:none;}',
    /* Detail view: the card already names the monitor. The bar is one line of
       navigation — back, then the actions — so the name and status are not
       printed a second time up here. */
    '.mon-head.is-compact #aanya-mon-head-icon,',
    '.mon-head.is-compact .mon-head-titles{display:none !important;}',
    '.mon-head-fill{display:none;flex:1;min-width:0;height:1px;}',
    '.mon-head.is-compact .mon-head-fill{display:block;}',
    '#aanya-mon-add[hidden]{display:none !important;}',
    '.mon-iconbtn{width:30px;height:30px;flex-shrink:0;border-radius:9px;display:grid;place-items:center;',
    'color:var(--text-dim);}',
    /* The header chevron is the only way back. A visible word sits with the
       icon so it reads as a control, and [hidden] must beat display:grid —
       the author display otherwise overrides the UA hidden rule and the
       button stays on screen in the list. */
    '#aanya-mon-back{display:inline-flex;align-items:center;width:auto;max-width:100%;min-width:0;flex-shrink:1;',
    'height:30px;padding:0 10px 0 6px;gap:2px;font-size:12.5px;font-weight:550;overflow:hidden;}',
    '#aanya-mon-back .mon-back-word{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
    '#aanya-mon-back[hidden]{display:none !important;}',
    '@media (max-width:1120px){.mon-head{gap:4px;padding-right:8px;}',
    '#aanya-mon-back{padding-right:8px;}}',
    '.mon-iconbtn:hover{background:var(--panel-2);color:var(--text);}',
    '.mon-iconbtn:disabled{opacity:.5;}',
    '.mon-iconbtn.is-spinning svg{animation:mon-spin .9s linear infinite;}',
    '@keyframes mon-spin{to{transform:rotate(360deg);}}',
    '.mon-sidebar-toggle{display:none;}',
    '#app.sidebar-collapsed .mon-head .mon-sidebar-toggle{display:grid;}',

    /* ── body: the surface spans sidebar → right edge; the content uses that
          whole width (it used to be a centred 720px column). ── */
    '.mon-body{flex:1;min-height:0;overflow-y:auto;padding:18px 26px 48px;}',
    '.mon-inner{max-width:none;margin:0;}',

    /* While the surface is up, no conversation row may still read as selected —
       the Monitors nav row is the active one. app.js owns `.convo-item.active`,
       so it is neutralised here rather than by touching styles.css. */
    '#app.aanya-mon-open #convo-list .convo-item.active{background:transparent;}',
    '#app.aanya-mon-open #convo-list .convo-item.active::before{transform:scaleY(0);}',
    '#app.aanya-mon-open #convo-list .convo-item.active .ci-title{color:var(--text-dim);font-weight:400;}',

    /* ── list rows (mirrors .convo-item) ── */
    '.mon-row{position:relative;display:flex;align-items:center;gap:12px;width:100%;text-align:left;',
    'padding:10px 12px;border-radius:12px;margin-bottom:2px;overflow:hidden;}',
    '.mon-row:hover{background:var(--hover);}',
    '.mon-row:focus-visible{outline:2px solid var(--focus-ring);outline-offset:-2px;}',
    '.mon-row-icon{width:32px;height:32px;flex-shrink:0;border-radius:10px;display:grid;place-items:center;',
    'background:var(--panel-2);border:1px solid var(--line);color:var(--text-dim);}',
    '.mon-row:hover .mon-row-icon{color:var(--brand-ink);border-color:var(--brand-line);}',
    '.mon-row-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px;}',
    '.mon-row-title{font-size:13.5px;font-weight:550;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;}',
    '.mon-row-meta{display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--text-faint);min-width:0;}',
    '.mon-row-meta .mon-ago{font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.mon-row-meta .mon-sep{opacity:.55;}',
    '.mon-row-right{display:flex;align-items:center;gap:6px;flex-shrink:0;}',
    '.mon-row-count{font-size:11px;font-variant-numeric:tabular-nums;color:var(--text-faint);background:var(--panel-2);',
    'border:1px solid var(--line);border-radius:20px;padding:1px 8px 2px;white-space:nowrap;}',
    '.mon-row-chev{display:grid;place-items:center;color:var(--text-faint);}',
    '.mon-row:hover .mon-row-chev{color:var(--text-dim);}',
    '.mon-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;background:var(--text-faint);}',
    '.mon-dot.is-running{background:var(--success);box-shadow:0 0 0 3px color-mix(in srgb, var(--success) 22%, transparent);}',
    '.mon-dot.is-stopped{background:var(--text-faint);}',
    '.mon-dot.is-error{background:var(--danger);box-shadow:0 0 0 3px var(--danger-soft);}',

    /* ── detail: summary aside (left) + run timeline (right), so a wide
          window is used deliberately instead of a narrow centred column. ── */
    '.mon-detail{display:grid;grid-template-columns:minmax(260px,320px) minmax(0,1fr);gap:26px;align-items:start;}',
    '.mon-aside{position:sticky;top:0;}',
    '@media (max-width:1120px){.mon-detail{grid-template-columns:minmax(0,1fr);gap:18px;}',
    '.mon-aside{position:static;}}',
    '.mon-card{border:1px solid var(--line);background:var(--panel);border-radius:var(--r-lg);padding:16px;}',
    '.mon-card-head{display:flex;align-items:center;gap:12px;}',
    '.mon-card-head .mon-row-icon{width:38px;height:38px;border-radius:12px;}',
    '.mon-card-titles{flex:1;min-width:0;}',
    '.mon-card-name{font-family:var(--font-display);font-size:16.5px;font-weight:500;color:var(--text);margin:0;',
    'line-height:1.25;}',
    '.mon-card-meta{display:flex;align-items:center;gap:7px;margin-top:5px;font-size:11.5px;color:var(--text-faint);',
    'flex-wrap:wrap;}',
    /* facts, not tiles: a single quiet line per value */
    '.mon-facts{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:15px;padding-top:14px;',
    'border-top:1px solid var(--line-soft);}',
    '.mon-fact{display:flex;align-items:baseline;gap:6px;min-width:0;}',
    '.mon-fact-n{font-size:13.5px;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums;}',
    '.mon-fact-l{font-size:11.5px;color:var(--text-faint);}',
    '.mon-notice{display:flex;gap:8px;align-items:flex-start;font-size:12px;line-height:1.45;color:var(--text-dim);',
    'background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:9px 11px;margin-bottom:12px;}',
    '.mon-notice svg{flex-shrink:0;margin-top:1px;color:var(--text-faint);}',
    '.mon-notice.is-ok{color:var(--text);}',
    '.mon-notice.is-ok svg{color:var(--good, #3f8f5a);}',
    '.mon-notice.is-error{color:var(--text);border-color:color-mix(in srgb, var(--danger) 35%, transparent);}',
    '.mon-notice.is-error svg{color:var(--danger);}',
    '.mon-notice.is-pending svg{animation:mon-spin 1.4s linear infinite;color:var(--brand);}',
    '.mon-notice .mon-notice-body{display:flex;flex-direction:column;gap:4px;min-width:0;}',
    '.mon-notice .mon-dev{font:11.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--text-faint);',
    'white-space:pre-wrap;word-break:break-word;}',
    '.mon-notice .mon-notice-x{margin-left:auto;flex-shrink:0;color:var(--text-faint);font-size:12px;}',
    '.mon-notice .mon-notice-x:hover{color:var(--text);}',
    '.mon-note .mon-dev{display:block;margin-top:4px;font:11.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;opacity:.85;}',
    '.mon-note{margin-top:14px;display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--danger);',
    'background:var(--danger-soft);border:1px solid var(--danger-soft);border-radius:10px;padding:9px 11px;}',
    '.mon-note[hidden]{display:none;}',
    '.mon-note svg{flex-shrink:0;margin-top:1px;}',

    /* ── runs: day headings + one calm card per RUN GROUP ── */
    '.mon-day{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--text-faint);',
    'margin:22px 0 8px;}',
    '.mon-day:first-child{margin-top:0;}',
    '.mon-group{border:1px solid var(--line-soft);background:var(--panel);border-radius:var(--r-md);',
    'padding:12px 14px;margin-bottom:8px;transition:border-color var(--dur-fast) var(--ease);}',
    '.mon-group:hover{border-color:var(--line);}',
    '.mon-group-top{display:flex;align-items:center;gap:8px;min-width:0;}',
    '.mon-mark{width:7px;height:7px;border-radius:50%;flex-shrink:0;box-sizing:border-box;}',
    '.mon-mark.is-found{background:var(--accent);}',
    '.mon-mark.is-none{background:transparent;box-shadow:inset 0 0 0 1.5px var(--line-strong);}',
    '.mon-verdict{font-size:11.5px;color:var(--text-faint);white-space:nowrap;}',
    '.mon-verdict.is-found{color:var(--text-dim);}',
    '.mon-run-status{font-size:11px;color:var(--text-faint);border:1px solid var(--line);border-radius:20px;',
    'padding:0 7px;line-height:16px;}',
    '.mon-group-when{margin-left:auto;display:flex;align-items:baseline;gap:7px;white-space:nowrap;}',
    '.mon-group-ago{font-size:11.5px;color:var(--text-dim);font-variant-numeric:tabular-nums;}',
    '.mon-group-abs{font-size:11px;color:var(--text-faint);font-variant-numeric:tabular-nums;}',
    '.mon-group-title{margin-top:7px;font-size:13px;font-weight:550;color:var(--text);word-break:break-word;}',
    '.mon-group-summary{margin-top:3px;font-size:12.5px;line-height:1.5;color:var(--text-dim);word-break:break-word;',
    'white-space:pre-wrap;max-width:76ch;}',
    '.mon-group-span{margin-top:8px;display:flex;align-items:center;gap:8px;font-size:11.5px;color:var(--text-faint);',
    'font-variant-numeric:tabular-nums;flex-wrap:wrap;}',
    '.mon-group-count{background:var(--panel-2);border:1px solid var(--line);border-radius:20px;padding:1px 8px 2px;',
    'color:var(--text-dim);}',

    /* ── states ── */
    '.mon-state{display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:64px 24px;',
    'color:var(--text-faint);}',
    '.mon-state-icon{display:grid;place-items:center;width:44px;height:44px;border-radius:14px;background:var(--panel-2);',
    'border:1px solid var(--line);color:var(--text-dim);margin-bottom:6px;}',
    '.mon-state.is-error .mon-state-icon{color:var(--danger);border-color:var(--danger-soft);background:var(--danger-soft);}',
    '.mon-state-title{font-size:14px;font-weight:600;color:var(--text-dim);}',
    '.mon-state-text{font-size:12.5px;line-height:1.5;max-width:400px;}',
    '.mon-state-actions{margin-top:10px;display:flex;gap:8px;}',
    '.mon-btn{height:30px;padding:0 13px;border-radius:9px;border:1px solid var(--line-strong);background:var(--panel);',
    'font-size:12px;font-weight:550;color:var(--text-dim);display:inline-flex;align-items:center;gap:6px;}',
    '.mon-btn:hover{background:var(--panel-2);color:var(--text);}',
    '.mon-hint{margin-top:14px;display:block;font-size:12px;color:var(--text-faint);background:var(--panel);',
    'border:1px solid var(--line);border-radius:10px;padding:9px 12px;max-width:400px;line-height:1.5;}',
    '.mon-hint code{font-family:inherit;font-size:inherit;color:var(--text-dim);background:none;padding:0;}',
    '.mon-skel{display:flex;align-items:center;gap:12px;padding:10px 12px;margin-bottom:2px;}',
    '.mon-skel-chip{width:32px;height:32px;border-radius:10px;flex-shrink:0;}',
    '.mon-skel-lines{flex:1;display:flex;flex-direction:column;gap:6px;}',
    '.mon-skel-l1{height:11px;width:46%;border-radius:5px;}',
    '.mon-skel-l2{height:9px;width:28%;border-radius:5px;}',
    '.mon-skel-chip,.mon-skel-l1,.mon-skel-l2{background:linear-gradient(90deg,var(--panel-2) 25%,var(--hover) 37%,var(--panel-2) 63%);',
    'background-size:400% 100%;animation:mon-shimmer 1.4s ease-in-out infinite;}',
    '@keyframes mon-shimmer{0%{background-position:100% 0;}100%{background-position:0 0;}}',

    /* ── row controls. The row itself is a <button>, so these are spans.
          They sit in the existing meta / right cluster and use the same type. ── */
    '.mon-act{cursor:pointer;font:inherit;color:inherit;}',
    '.mon-toggle{display:inline-flex;align-items:center;gap:6px;height:20px;padding:0 6px 0 2px;margin:0 -2px;',
    'border-radius:20px;color:var(--text-faint);}',
    '.mon-toggle:hover{background:var(--panel-2);color:var(--text);}',
    '.mon-toggle:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.mon-toggle.is-busy{opacity:.5;pointer-events:none;}',
    '.mon-remove{width:26px;height:26px;border-radius:8px;display:grid;place-items:center;color:var(--text-faint);}',
    '.mon-remove:hover{background:var(--danger-soft);color:var(--danger);}',
    '.mon-remove:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;}',
    '.mon-actions{display:flex;align-items:center;gap:8px;margin-top:14px;padding-top:14px;border-top:1px solid var(--line-soft);}',
    '.mon-actions .mon-toggle{height:28px;padding:0 10px 0 8px;border:1px solid var(--line);background:var(--panel-2);',
    'border-radius:9px;font-size:12px;font-weight:550;color:var(--text-dim);}',
    '.mon-actions .mon-remove{width:30px;height:30px;}',

    '.mon-btn-primary{background:var(--brand);color:var(--on-brand);border-color:transparent;}',
    '.mon-btn-primary:hover{background:var(--brand-hi);color:var(--on-brand);}',
    '.mon-btn-danger{color:var(--danger);border-color:color-mix(in srgb, var(--danger) 40%, var(--line));}',
    '.mon-btn-danger:hover{background:var(--danger-soft);color:var(--danger);}',
    '.mon-btn:disabled{opacity:.5;cursor:default;}',

    /* ── add-a-monitor: the same quiet composer the chat uses, not a form. ── */
    '.mon-compose{max-width:680px;margin:18px auto 0;}',
    '.mon-compose-lead{margin:0;font-family:var(--font-display);font-size:22px;font-weight:500;color:var(--text);',
    'letter-spacing:-.01em;}',
    '.mon-compose-hint{margin:6px 0 16px;font-size:13px;line-height:1.5;color:var(--text-dim);max-width:52ch;}',
    '.mon-compose-box{position:relative;display:flex;flex-direction:column;background:var(--panel);',
    'border:1px solid var(--line);border-radius:18px;padding:8px 8px 8px 16px;box-shadow:var(--shadow-sm);',
    'transition:border-color var(--dur) var(--ease), box-shadow var(--dur) var(--ease);}',
    '.mon-compose-box:hover{border-color:color-mix(in srgb, var(--line) 60%, var(--text-faint));}',
    '.mon-compose-box:focus-within{outline:2px solid var(--accent);outline-offset:1px;border-color:transparent;}',
    '.mon-compose-box.is-drag{outline:2px solid var(--accent);outline-offset:1px;border-color:transparent;',
    'background:color-mix(in srgb, var(--accent-soft) 55%, var(--panel));}',
    '.mon-compose-input{width:100%;min-height:72px;max-height:220px;resize:none;border:0;background:transparent;',
    'color:var(--text);font:inherit;font-size:var(--font-chat, 15px);line-height:1.5;padding:8px 8px 6px 0;outline:none;}',
    '.mon-compose-input::placeholder{color:var(--text-faint);}',
    '.mon-compose-bar{display:flex;align-items:center;gap:4px;padding:2px 0 2px;}',
    '.mon-compose-send{margin-left:auto;width:36px;height:36px;border-radius:12px;display:grid;place-items:center;',
    'background:var(--brand);color:var(--on-brand);flex-shrink:0;}',
    '.mon-compose-send:hover:not(:disabled){background:var(--brand-hi);}',
    '.mon-compose-send:disabled{background:var(--panel-2);color:var(--text-faint);}',
    '.mon-compose-note{margin-top:10px;font-size:12.5px;line-height:1.45;color:var(--text-dim);}',
    '.mon-compose-note.is-error{color:var(--danger);}',
    '.mon-drop{display:none;position:absolute;inset:6px;border-radius:14px;border:1px dashed var(--brand-line);',
    'background:color-mix(in srgb, var(--bg) 72%, transparent);align-items:center;justify-content:center;',
    'font-size:13px;color:var(--text-dim);pointer-events:none;}',
    '.mon-compose-box.is-drag .mon-drop{display:flex;}',

    /* chips mirror the chat composer\'s staged files, with our own class names */
    '.mon-chips{display:flex;flex-wrap:wrap;gap:8px;padding:8px 8px 0 0;}',
    '.mon-chips:empty{display:none;}',
    '.mon-chip{position:relative;display:flex;align-items:center;gap:8px;max-width:230px;padding:6px 8px 6px 6px;',
    'border-radius:12px;background:var(--bg);border:1px solid var(--line);box-shadow:var(--shadow-sm);overflow:hidden;}',
    '.mon-chip.is-error{border-color:color-mix(in srgb, var(--danger) 35%, transparent);background:var(--danger-soft);}',
    '.mon-chip-icon{width:30px;height:30px;border-radius:8px;flex-shrink:0;display:grid;place-items:center;',
    'color:var(--text-dim);background:var(--panel-2);overflow:hidden;}',
    '.mon-chip-icon svg{width:15px;height:15px;}',
    '.mon-chip-icon img{width:100%;height:100%;object-fit:cover;display:block;}',
    '.mon-chip.is-error .mon-chip-icon{color:var(--danger);}',
    '.mon-chip-meta{min-width:0;display:flex;flex-direction:column;gap:1px;}',
    '.mon-chip-name{font-size:12px;font-weight:560;color:var(--text);white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;max-width:140px;}',
    '.mon-chip-sub{font-size:10.5px;color:var(--text-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:140px;}',
    '.mon-chip.is-error .mon-chip-sub{color:var(--danger);}',
    '.mon-chip-remove{width:19px;height:19px;border-radius:50%;display:grid;place-items:center;flex-shrink:0;',
    'color:var(--text-faint);margin-left:2px;background:transparent;border:0;padding:0;cursor:pointer;}',
    '.mon-chip-remove:hover{background:var(--line);color:var(--text);}',
    '.mon-chip.is-uploading::after{content:"";position:absolute;inset:0;pointer-events:none;',
    'background:linear-gradient(100deg, transparent 30%, var(--accent-soft) 50%, transparent 70%);',
    'background-size:220% 100%;animation:mon-chip-shimmer 1.4s ease-in-out infinite;}',
    '@keyframes mon-chip-shimmer{from{background-position:160% 0;}to{background-position:-60% 0;}}',

    '.mon-confirm{max-width:460px;margin:28px auto 0;background:var(--panel);border:1px solid var(--line);',
    'border-radius:var(--r-lg);padding:18px 18px 16px;box-shadow:var(--shadow-sm);}',
    '.mon-confirm-title{margin:0;font-family:var(--font-display);font-size:20px;font-weight:500;color:var(--text);}',
    '.mon-confirm-text{margin:8px 0 0;font-size:13px;line-height:1.5;color:var(--text-dim);}',
    '.mon-confirm-name{color:var(--text);font-weight:550;}',
    '.mon-confirm .mon-state-actions{justify-content:flex-end;}',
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

  // Split a stylesheet into top-level rules so each can be fed to insertRule
  // (insertRule only accepts one rule per call). Handles nested blocks such as
  // @media, string values and comments.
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

    // Preferred: a real <style> element (one element, one sheet).
    var el = document.createElement('style');
    el.id = STYLE_ID;
    el.textContent = CSS;
    (document.head || document.documentElement).appendChild(el);
    if (el.sheet && el.sheet.cssRules && el.sheet.cssRules.length > 0) {
      state.cssMode = 'style-element';
      return state.cssMode;
    }
    // Blocked by the page's CSP (style-src 'self', no 'unsafe-inline').
    // CSSOM insertion into an already-loaded same-origin sheet is permitted.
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

  function requestJson(method, path, body) {
    if (!hasApi()) {
      return Promise.reject(Object.assign(new Error('aanya isn\u2019t ready in this window yet (no API bridge).'), { kind: 'offline' }));
    }
    var payload = { method: method || 'GET', path: path };
    if (body !== undefined) payload.body = body;
    var call = window.aanya.apiRequest(payload);
    // Never leave a spinner up forever if the bridge stops answering.
    var timeout = new Promise(function (_res, rej) {
      setTimeout(function () {
        rej(Object.assign(new Error('The request timed out.'), { kind: 'unreachable' }));
      }, FETCH_TIMEOUT_MS);
    });
    return Promise.race([call, timeout]).then(function (res) {
      return res && res.data !== undefined ? res.data : res;
    });
  }

  function request(path) {
    return requestJson('GET', path);
  }

  function fetchMonitors() {
    return request('/monitors').then(function (data) {
      // An empty 200 (or any answer without either list) is not "no monitors":
      // it is what a proxy that does not route /monitors* sends back.
      if (!data || typeof data !== 'object' || (!Array.isArray(data.monitors) && !Array.isArray(data.scheduled))) {
        throw Object.assign(new Error('GET /monitors answered without a monitors list (empty response)'), { kind: 'shape' });
      }
      return {
        monitors: (data && Array.isArray(data.monitors)) ? data.monitors : [],
        scheduled: (data && Array.isArray(data.scheduled)) ? data.scheduled : [],
        note: (data && data.note) || null,
        degraded: !!(data && data.degraded),
      };
    });
  }

  function fetchMonitor(id, kind) {
    var path = kind === 'schedule'
      ? '/monitors/scheduled/' + encodeURIComponent(String(id))
      : '/monitors/' + encodeURIComponent(String(id));
    return request(path).then(function (data) {
      var events = (data && Array.isArray(data.events)) ? data.events
        : (data && Array.isArray(data.runs)) ? data.runs : [];
      return {
        monitor: (data && data.monitor) || null,
        events: events,
        note: (data && data.note) || null,
        degraded: !!(data && data.degraded),
      };
    });
  }

  // ── DOM: sidebar entry ─────────────────────────────────────────────────

  function buildNav() {
    if (document.getElementById(NAV_ID)) return;

    var nav = document.createElement('div');
    nav.className = 'mon-nav';
    nav.id = NAV_ID;

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'mon-nav-item';
    btn.id = NAV_ITEM_ID;
    btn.setAttribute('aria-pressed', 'false');
    btn.title = 'Monitors \u2014 aanya keeps an eye on things and tells you when they change';
    btn.innerHTML =
      '<span class="mon-nav-icon">' + icon('activity', 16) + '</span>' +
      '<span class="mon-nav-label">Monitors</span>' +
      '<span class="mon-nav-count" id="aanya-mon-nav-count" hidden></span>';
    btn.addEventListener('click', function () {
      if (state.open) close(); else open();
    });
    nav.appendChild(btn);

    // Above the conversation filter, below the sidebar header.
    var search = document.querySelector('#sidebar .sidebar-search');
    var sidebar = document.getElementById('sidebar');
    if (search && search.parentNode) search.parentNode.insertBefore(nav, search);
    else if (sidebar) sidebar.appendChild(nav);

    els.nav = nav;
    els.navBtn = btn;
    els.navCount = btn.querySelector('#aanya-mon-nav-count');
  }

  // ── DOM: surface ───────────────────────────────────────────────────────

  function buildSurface() {
    if (document.getElementById(SURFACE_ID)) return;

    var surface = document.createElement('section');
    surface.id = SURFACE_ID;
    surface.className = 'mon-surface';
    surface.setAttribute('role', 'region');
    surface.setAttribute('aria-label', 'Monitors');
    surface.tabIndex = -1;
    surface.hidden = true;
    surface.innerHTML =
      '<header class="mon-head">' +
        '<button type="button" class="mon-iconbtn mon-sidebar-toggle" id="aanya-mon-sidebar" title="Show sidebar" aria-label="Show sidebar">' + icon('sidebar', 17) + '</button>' +
        '<button type="button" class="mon-iconbtn" id="aanya-mon-back" title="All monitors" aria-label="All monitors" hidden>' + icon('chevronLeft', 16) + '<span class="mon-back-word">All monitors</span></button>' +
        '<span class="mon-row-icon" id="aanya-mon-head-icon">' + icon('activity', 17) + '</span>' +
        '<div class="mon-head-titles">' +
          '<div class="mon-head-title" id="aanya-mon-head-title">Monitors</div>' +
          '<div class="mon-head-sub" id="aanya-mon-head-sub" hidden></div>' +
        '</div>' +
        '<span class="mon-head-fill" aria-hidden="true"></span>' +
        '<button type="button" class="mon-iconbtn" id="aanya-mon-add" title="Add monitor" aria-label="Add monitor">' + icon('plus', 16) + '</button>' +
        '<button type="button" class="mon-iconbtn" id="aanya-mon-refresh" title="Refresh" aria-label="Refresh monitors">' + icon('refresh', 16) + '</button>' +
        '<button type="button" class="mon-iconbtn" id="aanya-mon-close" title="Close (Esc)" aria-label="Close monitors">' + icon('x', 16) + '</button>' +
      '</header>' +
      '<div class="mon-body" id="aanya-mon-body"><div class="mon-inner" id="aanya-mon-inner"></div></div>' +
      '<input type="file" id="aanya-mon-file" multiple hidden>';

    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(surface);

    els.surface = surface;
    els.body = surface.querySelector('#aanya-mon-body');
    els.inner = surface.querySelector('#aanya-mon-inner');
    els.headIcon = surface.querySelector('#aanya-mon-head-icon');
    els.headTitle = surface.querySelector('#aanya-mon-head-title');
    els.headSub = surface.querySelector('#aanya-mon-head-sub');
    els.back = surface.querySelector('#aanya-mon-back');
    els.refreshBtn = surface.querySelector('#aanya-mon-refresh');
    els.addBtn = surface.querySelector('#aanya-mon-add');
    els.fileInput = surface.querySelector('#aanya-mon-file');

    surface.querySelector('#aanya-mon-close').addEventListener('click', function () { close(); });
    els.back.addEventListener('click', function () {
      if (state.confirm) { cancelConfirm(); return; }
      showList();
    });
    els.refreshBtn.addEventListener('click', function () { refresh(); });
    els.addBtn.addEventListener('click', function () { openCompose(); });
    els.fileInput.addEventListener('change', onPickerChange);
    surface.querySelector('#aanya-mon-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
  }

  function setHeader(opts) {
    if (!els.surface) return;
    var head = els.surface.querySelector('.mon-head');
    var compact = !!opts.compact;
    if (head) head.classList.toggle('is-compact', compact);
    // Compact detail bar does not carry the monitor's name or status — that
    // identity lives once, in the aside card.
    if (compact) {
      els.headTitle.textContent = '';
      els.headSub.textContent = '';
      els.headSub.hidden = true;
    } else {
      els.headTitle.textContent = opts.title || 'Monitors';
      if (opts.sub) { els.headSub.textContent = opts.sub; els.headSub.hidden = false; }
      else { els.headSub.textContent = ''; els.headSub.hidden = true; }
    }
    els.headIcon.innerHTML = icon(opts.icon || 'activity', 17);
    els.back.hidden = !opts.back;
    if (els.addBtn) els.addBtn.hidden = opts.keepAdd ? false : !!opts.back;
  }

  function setNavActive(on) {
    if (!els.navBtn) return;
    els.navBtn.classList.toggle('is-active', !!on);
    els.navBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  // While the surface is open the Monitors nav row is the only selected row.
  function setConversationsDimmed(on) {
    var app = document.getElementById('app');
    if (app) app.classList.toggle(OPEN_CLASS, !!on);
  }

  function setNavCount(n) {
    if (!els.navCount) return;
    if (typeof n === 'number' && n > 0) {
      els.navCount.textContent = String(n);
      els.navCount.hidden = false;
      els.navCount.title = n + (n === 1 ? ' monitor' : ' monitors');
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
    els.surface.style.setProperty('--mon-left', left + 'px');
  }

  // ── rendering ─────────────────────────────────────────────────────────

  function skeleton(n) {
    var html = '';
    for (var i = 0; i < n; i++) {
      html += '<div class="mon-skel" aria-hidden="true">' +
        '<div class="mon-skel-chip"></div>' +
        '<div class="mon-skel-lines"><div class="mon-skel-l1"></div><div class="mon-skel-l2"></div></div>' +
        '</div>';
    }
    return html;
  }

  function stateBlock(opts) {
    return '<div class="mon-state' + (opts.error ? ' is-error' : '') + '" role="status">' +
      '<span class="mon-state-icon">' + icon(opts.icon || 'sparkle', 20) + '</span>' +
      '<span class="mon-state-title">' + escapeHtml(opts.title) + '</span>' +
      '<span class="mon-state-text">' + escapeHtml(opts.text) + '</span>' +
      (opts.hint || '') +
      (opts.action ? '<span class="mon-state-actions">' +
        '<button type="button" class="mon-btn" id="' + opts.action.id + '">' + icon(opts.action.icon || 'refresh', 13) + escapeHtml(opts.action.label) + '</button>' +
        '</span>' : '') +
      '</div>';
  }

  // The API reports its own health (watcher store reachable? daemon alive?) in
  // an optional top-level `note`/`degraded`. Surface it rather than silently
  // showing a stale or empty list.
  // The server's own health note is written for operators ("watcher daemon is
  // not reachable on 127.0.0.1:8791"). Say what it means instead, unless
  // Developer mode is on.
  function plainNote(note, degraded) {
    if (!note && !degraded) return '';
    if (devMode()) return note || 'Monitor data may be out of date.';
    var n = String(note || '');
    if (/daemon/i.test(n)) return 'Instant alerts are paused right now, so nothing new is being caught until they\u2019re back.';
    if (/unreachable|could not be read/i.test(n)) return 'Couldn\u2019t read every monitor right now, so this list may be incomplete.';
    return 'Some of this may be out of date.';
  }

  function noticeHtml(note, degraded) {
    var txt = plainNote(note, degraded);
    if (!txt) return '';
    return '<div class="mon-notice" role="status">' + icon('alert', 15) +
      '<span>' + escapeHtml(txt) + '</span></div>';
  }

  function listSub() {
    if (state.listStatus !== 'ready' || !state.monitors) return '';
    var w = state.monitors.length;
    var s = (state.scheduled || []).length;
    if (devMode()) return w + ' watcher' + (w === 1 ? '' : 's') + ' \u00B7 ' + s + ' scheduled';
    var n = w + s;
    return n + (n === 1 ? ' monitor' : ' monitors');
  }

  function monitorTotal() {
    return (state.monitors ? state.monitors.length : 0) + (state.scheduled ? state.scheduled.length : 0);
  }

  function listIsShowing() {
    return !!(state.open && state.monitorId === null && !state.compose && !state.setup && !state.confirm);
  }

  function setControl(text, tone, detail) {
    state.controlNote = text || null;
    state.controlTone = tone || 'warn';
    state.controlDetail = detail || null;
  }

  function pendingBanner() {
    var p = state.pending;
    if (!p) return '';
    return '<div class="mon-notice is-pending" id="aanya-mon-pending" role="status">' + icon('refresh', 15) +
      '<span class="mon-notice-body"><span>Setting up \u201C' + escapeHtml(p.prompt.length > 90 ? p.prompt.slice(0, 87) + '\u2026' : p.prompt) +
      '\u201D\u2026 It will show up here when it\u2019s ready.</span>' +
      (devMode() ? '<span class="mon-dev">task ' + escapeHtml(String(p.taskId)) + '</span>' : '') +
      '</span></div>';
  }

  function controlBanner() {
    var html = pendingBanner();
    if (!state.controlNote) return html;
    var tone = state.controlTone || 'warn';
    var cls = tone === 'ok' ? ' is-ok' : (tone === 'error' ? ' is-error' : '');
    return html + '<div class="mon-notice' + cls + '" id="aanya-mon-control-note" role="status">' +
      icon(tone === 'ok' ? 'check' : 'alert', 15) +
      '<span class="mon-notice-body"><span>' + escapeHtml(state.controlNote) + '</span>' +
      (devMode() && state.controlDetail ? '<span class="mon-dev">' + escapeHtml(state.controlDetail) + '</span>' : '') +
      '</span>' +
      '<button type="button" class="mon-notice-x" data-mon-dismiss-note="1" aria-label="Dismiss">' + icon('x', 13) + '</button>' +
      '</div>';
  }

  function noteFailure(err) {
    if (isNotFound(err)) setControl(devMode() ? CONTROL_MISSING_DEV : CONTROL_MISSING, 'warn', errInfo(err).message);
    else setControl('That didn\u2019t work. Please try again.', 'error', errInfo(err).message);
  }

  function kindOf(kind) {
    return kind === 'schedule' ? 'schedule' : 'watcher';
  }

  function isLive(m, kind) {
    if (!m) return false;
    if (kindOf(kind) === 'schedule') return m.status === 'enabled';
    return m.status === 'running' || m.status === 'starting';
  }

  function findMonitor(id, kind) {
    var k = kindOf(kind);
    var list = k === 'schedule' ? (state.scheduled || []) : (state.monitors || []);
    var sid = String(id);
    for (var i = 0; i < list.length; i++) {
      if (list[i] && String(list[i].id) === sid) return list[i];
    }
    var d = state.detail && state.detail.monitor;
    if (d && String(d.id) === sid && state.monitorKind === k) return d;
    return null;
  }

  function mergeMonitor(mon, fallbackKind) {
    if (!mon || mon.id == null) return;
    var k = mon.kind === 'schedule' || fallbackKind === 'schedule' ? 'schedule' : 'watcher';
    if (!mon.kind) mon.kind = k;
    var key = k === 'schedule' ? 'scheduled' : 'monitors';
    if (!state[key]) state[key] = [];
    var sid = String(mon.id);
    var found = false;
    state[key] = state[key].map(function (m) {
      if (m && String(m.id) === sid) { found = true; return Object.assign({}, m, mon); }
      return m;
    });
    if (!found) state[key].unshift(mon);
    for (var i = 0; i < state.created.length; i++) {
      var c = state.created[i];
      if (c && String(c.id) === sid && kindOf(c.kind) === k) state.created[i] = mon;
    }
    if (state.detail && state.detail.monitor && String(state.detail.monitor.id) === sid && state.monitorKind === k) {
      state.detail.monitor = Object.assign({}, state.detail.monitor, mon);
    }
  }

  function rememberCreated(mon) {
    if (!mon || mon.id == null) return;
    var k = kindOf(mon.kind);
    var sid = String(mon.id);
    for (var i = 0; i < state.created.length; i++) {
      var c = state.created[i];
      if (c && String(c.id) === sid && kindOf(c.kind) === k) { state.created[i] = mon; return; }
    }
    state.created.push(mon);
  }

  function forgetCreated(id, kind) {
    var k = kindOf(kind);
    var sid = String(id);
    state.created = state.created.filter(function (m) {
      return !(m && String(m.id) === sid && kindOf(m.kind) === k);
    });
  }

  function applyCreated(list, kind) {
    var out = (list || []).slice();
    var k = kindOf(kind);
    for (var i = 0; i < state.created.length; i++) {
      var mon = state.created[i];
      if (!mon || kindOf(mon.kind) !== k) continue;
      var sid = String(mon.id);
      var have = false;
      for (var j = 0; j < out.length; j++) if (out[j] && String(out[j].id) === sid) have = true;
      if (!have) out.unshift(mon);
    }
    return out;
  }

  function dropMonitor(id, kind) {
    var k = kindOf(kind);
    var key = k === 'schedule' ? 'scheduled' : 'monitors';
    var sid = String(id);
    state[key] = (state[key] || []).filter(function (m) { return !(m && String(m.id) === sid); });
    forgetCreated(id, k);
    setNavCount(monitorTotal());
  }

  function controlPath(id, kind, action) {
    var enc = encodeURIComponent(String(id));
    if (kindOf(kind) === 'schedule') return '/monitors/scheduled/' + enc + '/' + action;
    return '/monitors/' + enc + '/' + action;
  }

  function paintAfterControl() {
    if (state.confirm || state.compose || state.setup) return;
    if (state.monitorId !== null && state.detailStatus === 'ready') renderDetail();
    else if (listIsShowing()) renderList();
  }

  function flipMonitor(id, kind) {
    var k = kindOf(kind);
    if (state.busyKey) return;
    var m = findMonitor(id, k) || { id: id, kind: k, status: k === 'schedule' ? 'disabled' : 'stopped' };
    var on = isLive(m, k);
    var action = k === 'schedule' ? (on ? 'disable' : 'enable') : (on ? 'stop' : 'start');
    state.busyKey = k + ':' + id;
    paintAfterControl();
    requestJson('POST', controlPath(id, k, action)).then(function (data) {
      var mon = data && data.monitor;
      if (!mon) {
        mon = Object.assign({}, m, {
          kind: k,
          status: k === 'schedule' ? (on ? 'disabled' : 'enabled') : (on ? 'stopped' : 'running'),
        });
      }
      if (!mon.kind) mon.kind = k;
      mergeMonitor(mon, k);
      state.controlNote = null;
      // Re-read. The POST body is not the last word — a stale label must not
      // survive once the list and (if it is open) the detail have been fetched.
      var jobs = [loadList({ silent: !!state.monitors })];
      var viewing = state.monitorId !== null && String(state.monitorId) === String(id)
        && state.monitorKind === k && !state.confirm && !state.compose && !state.setup;
      if (viewing) jobs.push(loadDetail(id, true));
      return Promise.all(jobs).then(function () {
        state.busyKey = null;
        paintAfterControl();
      }, function () {
        // The toggle itself succeeded. A follow-up read failing must not
        // pretend the control 404'd or roll the label back.
        state.busyKey = null;
        paintAfterControl();
      });
    }, function (err) {
      state.busyKey = null;
      noteFailure(err);
      paintAfterControl();
    });
  }

  function askRemove(id, kind) {
    var k = kindOf(kind);
    var m = findMonitor(id, k);
    state.confirm = {
      id: String(id),
      kind: k,
      name: (m && m.name) || 'this monitor',
      fromDetail: state.monitorId !== null && !state.compose && !state.setup,
    };
    state.confirmBusy = false;
    renderConfirm();
  }

  function cancelConfirm() {
    var c = state.confirm;
    state.confirm = null;
    state.confirmBusy = false;
    if (c && c.fromDetail) {
      state.monitorId = String(c.id);
      state.monitorKind = c.kind;
      if (state.detail && state.detailStatus === 'ready') renderDetail();
      else loadDetail(c.id, false);
      return;
    }
    state.monitorId = null;
    state.monitorKind = null;
    renderList();
  }

  function doRemove() {
    var c = state.confirm;
    if (!c || state.confirmBusy) return;
    state.confirmBusy = true;
    renderConfirm();
    var action = c.kind === 'schedule' ? 'cancel' : 'remove';
    requestJson('POST', controlPath(c.id, c.kind, action)).then(function () {
      dropMonitor(c.id, c.kind);
      state.confirm = null;
      state.confirmBusy = false;
      state.controlNote = null;
      state.monitorId = null;
      state.monitorKind = null;
      state.detail = null;
      if (state.listStatus === 'idle') state.listStatus = 'ready';
      renderList();
    }).catch(function (err) {
      state.confirmBusy = false;
      noteFailure(err);
      var back = state.confirm;
      state.confirm = null;
      if (back && back.fromDetail) {
        state.monitorId = String(back.id);
        state.monitorKind = back.kind;
        renderDetail();
      } else {
        renderList();
      }
    });
  }

  function renderConfirm() {
    if (!els.inner || !state.confirm) return;
    var c = state.confirm;
    var schedule = c.kind === 'schedule';
    setHeader({ title: c.name, sub: devMode() ? (schedule ? 'Scheduled' : 'Watcher') : '', icon: 'alert', back: true });
    var title = 'Delete this monitor?';
    var rest = schedule
      ? ' will stop checking and be deleted. This can\u2019t be undone.'
      : ' will stop and be deleted, along with what it has found so far. This can\u2019t be undone.';
    var yes = 'Delete';
    els.inner.innerHTML =
      '<div class="mon-confirm" role="alertdialog" aria-labelledby="aanya-mon-confirm-title" aria-describedby="aanya-mon-confirm-text">' +
        '<h2 class="mon-confirm-title" id="aanya-mon-confirm-title">' + escapeHtml(title) + '</h2>' +
        '<p class="mon-confirm-text" id="aanya-mon-confirm-text"><span class="mon-confirm-name">' + escapeHtml(c.name) + '</span>' + escapeHtml(rest) + '</p>' +
        '<div class="mon-state-actions">' +
          '<button type="button" class="mon-btn" id="aanya-mon-confirm-cancel"' + (c && state.confirmBusy ? ' disabled' : '') + '>Keep it</button>' +
          '<button type="button" class="mon-btn mon-btn-danger" id="aanya-mon-confirm-yes"' + (state.confirmBusy ? ' disabled' : '') + '>' + escapeHtml(yes) + '</button>' +
        '</div>' +
      '</div>';
    var cancelBtn = els.inner.querySelector('#aanya-mon-confirm-cancel');
    var yesBtn = els.inner.querySelector('#aanya-mon-confirm-yes');
    if (cancelBtn) cancelBtn.addEventListener('click', function () { cancelConfirm(); });
    if (yesBtn) yesBtn.addEventListener('click', function () { doRemove(); });
  }

  function toggleHtml(m, kind) {
    var k = kindOf(kind);
    var st = statusOf(m && m.status);
    var on = isLive(m, k);
    var busy = state.busyKey === k + ':' + (m && m.id);
    var verb = on ? 'Pause this monitor' : 'Resume this monitor';
    return '<span class="mon-act mon-toggle' + (busy ? ' is-busy' : '') + '" role="button" tabindex="0" data-mon-action="toggle"' +
      ' data-mon-id="' + escapeHtml(String(m && m.id != null ? m.id : '')) + '" data-mon-kind="' + k + '"' +
      ' aria-pressed="' + (on ? 'true' : 'false') + '"' +
      ' title="' + escapeHtml(verb + (devMode() && m && m.status ? ' (' + m.status + ')' : '')) + '" aria-label="' + escapeHtml(st.label + '. ' + verb) + '">' +
      '<span class="mon-dot ' + st.cls + '"></span>' +
      '<span class="mon-toggle-label">' + escapeHtml(st.label) + '</span>' +
    '</span>';
  }

  function removeHtml(m, kind) {
    var k = kindOf(kind);
    var label = 'Delete this monitor';
    return '<span class="mon-act mon-remove" role="button" tabindex="0" data-mon-action="remove"' +
      ' data-mon-id="' + escapeHtml(String(m && m.id != null ? m.id : '')) + '" data-mon-kind="' + k + '"' +
      ' title="' + escapeHtml(label) + '" aria-label="' + escapeHtml(label) + '">' + icon('trash', 14) + '</span>';
  }

  function onAct(e) {
    e.preventDefault();
    e.stopPropagation();
    var el = e.currentTarget;
    if (!el || !el.getAttribute) return;
    var row = el.closest ? el.closest('.mon-row') : null;
    var id = el.getAttribute('data-mon-id') || (row && row.getAttribute('data-mon-id'));
    var kind = el.getAttribute('data-mon-kind') || (row && row.getAttribute('data-mon-kind')) || 'watcher';
    if (id == null || id === '') return;
    if (el.getAttribute('data-mon-action') === 'remove') askRemove(id, kind);
    else flipMonitor(id, kind);
  }

  function wireActs(root) {
    if (!root) return;
    Array.prototype.forEach.call(root.querySelectorAll('.mon-act'), function (el) {
      el.addEventListener('click', onAct);
      el.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        e.stopPropagation();
        onAct(e);
      });
    });
  }

  // ── compose attachments (path-based upload, same bridge as chat) ─────

  function newAttachId() {
    attachSeq += 1;
    return 'mon-att-' + Date.now() + '-' + attachSeq;
  }

  function looksLikeImageName(name) {
    return /\.(png|jpe?g|gif|webp|svg)$/i.test(String(name || ''));
  }

  function formatSize(bytes) {
    if (bytes == null || isNaN(bytes)) return '';
    if (bytes < 1024) return bytes + ' B';
    var units = ['KB', 'MB', 'GB'];
    var n = bytes / 1024;
    var i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    var rounded = n >= 10 ? Math.round(n) : Math.round(n * 10) / 10;
    return rounded + ' ' + units[i];
  }

  function baseName(p) {
    var s = String(p || '');
    var i = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'));
    return i >= 0 ? s.slice(i + 1) : s;
  }

  function fileUrlToPath(url) {
    var s = String(url || '').replace(/^\s+|\s+$/g, '');
    if (s.indexOf('file:') !== 0) return null;
    try {
      var path = decodeURIComponent(new URL(s).pathname || '');
      if (/^\/[A-Za-z]:\//.test(path)) path = path.slice(1);
      return path || null;
    } catch (e) {
      return null;
    }
  }

  function safeGetPathForFile(file) {
    if (!file) return null;
    if (typeof file.path === 'string' && file.path) return file.path;
    try {
      if (window.aanya && typeof window.aanya.getPathForFile === 'function') {
        var p = window.aanya.getPathForFile(file);
        if (typeof p === 'string' && p) return p;
      }
    } catch (e) { /* bridge missing */ }
    return null;
  }

  function attachIconFor(name) {
    var I = window.Icons || {};
    var n = String(name || '').toLowerCase();
    var key = 'fileGeneric';
    if (looksLikeImageName(n)) key = 'fileImage';
    else if (/\.pdf$/.test(n)) key = 'filePdf';
    else if (/\.(zip|tar|gz|tgz|rar|7z)$/.test(n)) key = 'fileArchive';
    else if (/\.(py|jsx?|tsx?|java|go|rs|rb|php|c|cpp|h|hpp|cs|swift|kt|scala|sh|bash|zsh|sql|html|css|json|ya?ml|toml|xml)$/.test(n)) key = 'fileCode';
    else if (/\.(txt|md|markdown|csv|log|ini|cfg|env)$/.test(n)) key = 'fileText';
    if (typeof I[key] === 'function') {
      try { var svg = I[key](15); if (svg) return svg; } catch (e) { /* fall through */ }
    }
    return icon('paperclip', 15);
  }

  function isFileDrag(e) {
    var dt = e.dataTransfer;
    if (!dt || !dt.types) return false;
    var types = dt.types;
    var has = function (t) {
      if (typeof types.includes === 'function') return types.includes(t);
      if (typeof types.contains === 'function') return types.contains(t);
      return Array.prototype.indexOf.call(types, t) >= 0;
    };
    return has('Files') || has('text/uri-list');
  }

  function gatherDropEntries(dt) {
    var files = [];
    var folderCount = 0;
    if (dt.items && dt.items.length) {
      var items = Array.prototype.slice.call(dt.items);
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        if (!item || item.kind !== 'file') continue;
        var entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null;
        if (entry && entry.isDirectory) { folderCount += 1; continue; }
        var f = typeof item.getAsFile === 'function' ? item.getAsFile() : null;
        if (f) files.push(f);
      }
    } else if (dt.files && dt.files.length) {
      files = Array.prototype.slice.call(dt.files);
    }
    var unresolvedCount = 0;
    var entries = [];
    for (var j = 0; j < files.length; j++) {
      var file = files[j];
      if (!file || !(file.size > 0)) continue;
      var filePath = safeGetPathForFile(file);
      if (!filePath) { unresolvedCount += 1; continue; }
      var previewUrl = null;
      if (looksLikeImageName(file.name)) {
        try { previewUrl = URL.createObjectURL(file); } catch (e2) { previewUrl = null; }
      }
      entries.push({ localId: newAttachId(), name: file.name, size: file.size, path: filePath, previewUrl: previewUrl });
    }
    return { entries: entries, folderCount: folderCount, unresolvedCount: unresolvedCount };
  }

  function entriesFromUriList(dt) {
    var raw = '';
    try { raw = dt.getData('text/uri-list') || ''; } catch (e) { raw = ''; }
    if (!raw) {
      try { raw = dt.getData('text/plain') || ''; } catch (e2) { raw = ''; }
    }
    var lines = String(raw).split(/\r?\n/);
    var out = [];
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i].replace(/^\s+|\s+$/g, '');
      if (!line || line.charAt(0) === '#') continue;
      var p = fileUrlToPath(line);
      if (!p) continue;
      out.push({ localId: newAttachId(), name: baseName(p), size: null, path: p, previewUrl: null });
    }
    return out;
  }

  function chipsHtml() {
    var html = '';
    for (var i = 0; i < state.staged.length; i++) {
      var a = state.staged[i];
      var cls = 'mon-chip' + (a.error ? ' is-error' : '') + (a.uploading ? ' is-uploading' : '');
      var sub = a.error ? a.error : (a.uploading ? 'Uploading\u2026' : formatSize(a.size));
      var glyph = a.previewUrl
        ? '<img src="' + escapeHtml(a.previewUrl) + '" alt="">'
        : attachIconFor(a.name);
      html += '<div class="' + cls + '" data-local-id="' + escapeHtml(a.localId) + '">' +
        '<span class="mon-chip-icon">' + glyph + '</span>' +
        '<span class="mon-chip-meta">' +
          '<span class="mon-chip-name" title="' + escapeHtml(a.name || 'file') + '">' + escapeHtml(a.name || 'file') + '</span>' +
          '<span class="mon-chip-sub">' + escapeHtml(sub || '') + '</span>' +
        '</span>' +
        '<button type="button" class="mon-chip-remove" data-local-id="' + escapeHtml(a.localId) + '" aria-label="Remove ' + escapeHtml(a.name || 'file') + '" title="Remove">' + icon('x', 12) + '</button>' +
      '</div>';
    }
    return html;
  }

  function syncSendEnabled() {
    var btn = els.inner && els.inner.querySelector('#aanya-mon-send');
    if (!btn) return;
    var text = (state.composeDraft || '').replace(/^\s+|\s+$/g, '');
    var blocked = !text;
    for (var i = 0; i < state.staged.length; i++) {
      var a = state.staged[i];
      if (a.uploading || a.error || !a.meta) blocked = true;
    }
    btn.disabled = blocked;
  }

  function paintChips() {
    var strip = els.inner && els.inner.querySelector('#aanya-mon-chips');
    if (!strip) return false;
    strip.innerHTML = chipsHtml();
    wireChipRemoves(strip);
    syncSendEnabled();
    return true;
  }

  function wireChipRemoves(strip) {
    if (!strip) return;
    Array.prototype.forEach.call(strip.querySelectorAll('.mon-chip-remove'), function (btn) {
      btn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        removeStaged(btn.getAttribute('data-local-id'));
      });
    });
  }

  function removeStaged(localId) {
    var next = [];
    for (var i = 0; i < state.staged.length; i++) {
      var a = state.staged[i];
      if (a.localId === localId) {
        if (a.previewUrl) { try { URL.revokeObjectURL(a.previewUrl); } catch (e) { /* ignore */ } }
      } else next.push(a);
    }
    state.staged = next;
    paintChips();
  }

  function clearStaged() {
    for (var i = 0; i < state.staged.length; i++) {
      var a = state.staged[i];
      if (a && a.previewUrl) { try { URL.revokeObjectURL(a.previewUrl); } catch (e) { /* ignore */ } }
    }
    state.staged = [];
  }

  function stageEntries(entries) {
    if (!entries || !entries.length) return;
    var queue = [];
    for (var i = 0; i < entries.length; i++) {
      var e = entries[i];
      if (!e || !e.path) continue;
      var item = {
        localId: e.localId || newAttachId(),
        name: e.name || baseName(e.path),
        size: e.size,
        path: e.path,
        previewUrl: e.previewUrl || null,
        uploading: false,
        error: null,
        meta: null,
      };
      if (item.size != null && item.size > MAX_UPLOAD_BYTES) {
        item.error = 'File too large \u2014 max 100 MB.';
      } else {
        item.uploading = true;
        queue.push(item);
      }
      state.staged.push(item);
    }
    if (!paintChips()) renderCompose();
    uploadNext(queue, 0);
  }

  function uploadNext(queue, index) {
    if (index >= queue.length) { syncSendEnabled(); return; }
    var item = queue[index];
    var still = false;
    for (var i = 0; i < state.staged.length; i++) if (state.staged[i].localId === item.localId) still = true;
    if (!still) { uploadNext(queue, index + 1); return; }
    if (!window.aanya || typeof window.aanya.filesUpload !== 'function') {
      item.uploading = false;
      item.error = 'Upload isn\u2019t available in this window.';
      paintChips();
      uploadNext(queue, index + 1);
      return;
    }
    window.aanya.filesUpload({ path: item.path, filename: item.name }).then(function (meta) {
      if (state.staged.indexOf(item) === -1) { uploadNext(queue, index + 1); return; }
      item.uploading = false;
      item.meta = meta || null;
      if (meta && meta.filename) item.name = meta.filename;
      if (meta && meta.size != null) item.size = meta.size;
      paintChips();
      uploadNext(queue, index + 1);
    }).catch(function (err) {
      if (state.staged.indexOf(item) === -1) { uploadNext(queue, index + 1); return; }
      item.uploading = false;
      item.error = (err && err.message) ? String(err.message) : 'File upload failed';
      paintChips();
      uploadNext(queue, index + 1);
    });
  }

  function quietChatOverlay() {
    var ov = document.getElementById('drop-overlay');
    if (ov) ov.classList.remove('show');
  }

  function handleComposeDrop(dt) {
    var gathered = gatherDropEntries(dt);
    var entries = gathered.entries;
    if (!entries.length) entries = entriesFromUriList(dt);
    if (gathered.folderCount && !entries.length) {
      state.composeError = 'Folders can\u2019t be attached \u2014 drop the files inside instead.';
      renderCompose();
      return;
    }
    if (!entries.length) {
      if (gathered.unresolvedCount) {
        state.composeError = 'Couldn\u2019t read that file.';
        renderCompose();
      }
      return;
    }
    state.composeError = null;
    var note = els.inner && els.inner.querySelector('#aanya-mon-compose-note');
    if (note) { note.hidden = true; note.textContent = ''; }
    stageEntries(entries);
  }

  function wireComposeDrop(box) {
    var depth = 0;
    function guard(e) {
      if (!isFileDrag(e)) return false;
      e.preventDefault();
      e.stopPropagation();
      quietChatOverlay();
      return true;
    }
    box.addEventListener('dragenter', function (e) {
      if (!guard(e)) return;
      depth += 1;
      box.classList.add('is-drag');
    }, true);
    box.addEventListener('dragover', function (e) {
      if (!guard(e)) return;
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    }, true);
    box.addEventListener('dragleave', function (e) {
      if (!isFileDrag(e)) return;
      e.preventDefault();
      e.stopPropagation();
      depth = Math.max(0, depth - 1);
      if (depth === 0) box.classList.remove('is-drag');
    }, true);
    box.addEventListener('drop', function (e) {
      if (!e.dataTransfer) return;
      e.preventDefault();
      e.stopPropagation();
      depth = 0;
      box.classList.remove('is-drag');
      quietChatOverlay();
      handleComposeDrop(e.dataTransfer);
    }, true);
  }

  function openPicker() {
    if (els.fileInput) els.fileInput.click();
  }

  function onPickerChange(e) {
    var input = e.target;
    var files = input && input.files ? Array.prototype.slice.call(input.files) : [];
    if (input) input.value = '';
    if (!files.length) return;
    if (!state.compose) openCompose();
    var entries = [];
    var unresolved = 0;
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      if (!f || !(f.size > 0)) continue;
      var p = safeGetPathForFile(f);
      if (!p) { unresolved += 1; continue; }
      var previewUrl = null;
      if (looksLikeImageName(f.name)) {
        try { previewUrl = URL.createObjectURL(f); } catch (err) { previewUrl = null; }
      }
      entries.push({ localId: newAttachId(), name: f.name, size: f.size, path: p, previewUrl: previewUrl });
    }
    if (!entries.length && unresolved) {
      state.composeError = 'Couldn\u2019t read that file.';
      renderCompose();
      return;
    }
    state.composeError = null;
    stageEntries(entries);
  }

  function monitorFromCreate(data) {
    if (!data || typeof data !== 'object') return null;
    if (data.monitor && typeof data.monitor === 'object') return data.monitor;
    if (data.id != null && (data.name || data.kind || data.status)) return data;
    return null;
  }

  function taskFromCreate(data) {
    if (!data || typeof data !== 'object') return null;
    return data.task_id || data.taskId || (data.task && (data.task.id || data.task.task_id)) || null;
  }

  function renderSetup() {
    if (!els.inner) return;
    setHeader({ title: 'Monitors', sub: 'Setting it up', icon: 'activity', back: true });
    var following = !!state.pending;
    els.inner.innerHTML = stateBlock({
      icon: 'sparkle',
      title: 'Setting it up\u2026',
      text: following
        ? 'aanya is turning that into a monitor. This usually takes under a minute. You can go back to the list \u2014 it will show up there when it\u2019s ready.'
        : 'Sending that to aanya\u2026',
      action: following ? { id: 'aanya-mon-setup-back', label: 'Back to monitors', icon: 'chevronLeft' } : null,
    });
    var b = els.inner.querySelector('#aanya-mon-setup-back');
    if (b) b.addEventListener('click', function () { showList(); });
  }

  function renderCompose() {
    if (!els.inner) return;
    setHeader({ title: 'Add monitor', sub: 'Describe what to watch', icon: 'plus', back: true });
    els.inner.innerHTML =
      '<div class="mon-compose">' +
        '<p class="mon-compose-lead">What should I watch?</p>' +
        '<p class="mon-compose-hint">Say it the way you\u2019d tell a friend \u2014 what to watch, and when to tell you. aanya sets it up.</p>' +
        controlBanner() +
        '<div class="mon-compose-box" id="aanya-mon-compose-box">' +
          '<div class="mon-chips" id="aanya-mon-chips">' + chipsHtml() + '</div>' +
          '<textarea class="mon-compose-input" id="aanya-mon-prompt" rows="3" placeholder="Tell me when a new email comes from my bank"></textarea>' +
          '<div class="mon-compose-bar">' +
            '<button type="button" class="mon-iconbtn" id="aanya-mon-attach" title="Attach files" aria-label="Attach files">' + icon('paperclip', 16) + '</button>' +
            '<button type="button" class="mon-compose-send" id="aanya-mon-send" aria-label="Send" title="Send">' + icon('send', 16) + '</button>' +
          '</div>' +
          '<div class="mon-drop">Drop files to attach</div>' +
        '</div>' +
        '<div class="mon-compose-note' + (state.composeError ? ' is-error' : '') + '" id="aanya-mon-compose-note"' + (state.composeError ? '' : ' hidden') + '>' +
          escapeHtml(state.composeError || '') +
        '</div>' +
      '</div>';
    var ta = els.inner.querySelector('#aanya-mon-prompt');
    if (ta) {
      ta.value = state.composeDraft || '';
      ta.addEventListener('input', function () {
        state.composeDraft = ta.value;
        syncSendEnabled();
      });
      ta.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          sendCompose();
        }
      });
      try { ta.focus(); } catch (err) { /* ignore */ }
    }
    var attach = els.inner.querySelector('#aanya-mon-attach');
    if (attach) attach.addEventListener('click', openPicker);
    var send = els.inner.querySelector('#aanya-mon-send');
    if (send) send.addEventListener('click', sendCompose);
    wireChipRemoves(els.inner.querySelector('#aanya-mon-chips'));
    var box = els.inner.querySelector('#aanya-mon-compose-box');
    if (box) wireComposeDrop(box);
    syncSendEnabled();
  }

  function openCompose() {
    state.compose = true;
    state.confirm = null;
    state.confirmBusy = false;
    state.setup = null;
    state.monitorId = null;
    state.monitorKind = null;
    state.composeError = null;
    renderCompose();
    scrollTop();
  }

  function sendCompose() {
    var text = (state.composeDraft || '').replace(/^\s+|\s+$/g, '');
    if (!text) {
      state.composeError = 'Say what you want watched.';
      var note = els.inner && els.inner.querySelector('#aanya-mon-compose-note');
      if (note) {
        note.hidden = false;
        note.className = 'mon-compose-note is-error';
        note.textContent = state.composeError;
      }
      return;
    }
    for (var i = 0; i < state.staged.length; i++) {
      var a = state.staged[i];
      if (a.uploading || a.error || !a.meta) return;
    }
    var attachments = [];
    for (var j = 0; j < state.staged.length; j++) {
      if (state.staged[j].meta) attachments.push(state.staged[j].meta);
    }
    if (state.pending) {
      state.composeError = 'aanya is still setting up your last one. Give it a moment, then try again.';
      renderCompose();
      return;
    }
    state.setupToken += 1;
    var token = state.setupToken;
    state.compose = false;
    state.composeError = null;
    setControl(null);
    state.setup = { phase: 'working', token: token };
    renderSetup();
    var before = knownIds();
    requestJson('POST', '/monitors/create', { prompt: text, attachments: attachments }).then(function (data) {
      if (state.setupToken !== token) return;
      var mon = monitorFromCreate(data);
      var taskId = taskFromCreate(data);
      var own = state.setup && state.setup.token === token;
      if (!mon && !taskId) {
        // Nothing to show and nothing to follow: an empty 200 (a proxy that
        // does not route /monitors*) or a server too old to answer properly.
        createFailed(own, 'Couldn\u2019t set that up right now. Please try again in a moment.',
          'POST /monitors/create returned neither a task id nor a monitor: ' +
          (data == null || data === '' ? 'empty response \u2014 is /monitors* routed to the app?' : JSON.stringify(data).slice(0, 300)));
        return;
      }
      if (mon) {
        if (!mon.kind) mon.kind = 'watcher';
        if (!state.monitors) state.monitors = [];
        if (!state.scheduled) state.scheduled = [];
        mergeMonitor(mon, mon.kind);
        rememberCreated(mon);
        state.listStatus = 'ready';
        setNavCount(monitorTotal());
        setControl('Your monitor is set up.', 'ok');
      }
      clearStaged();
      state.composeDraft = '';
      if (!mon && taskId) {
        // Without a loaded list there is nothing to compare against yet; the
        // first poll takes the baseline (the task is not done in 400ms).
        state.pending = { taskId: String(taskId), prompt: text, before: before, baselined: !!state.monitors,
          token: token, startedAt: Date.now(), misses: 0, timer: null };
        schedulePendingPoll(400);
        if (own) { renderSetup(); return; }
        if (listIsShowing()) renderList();
        return;
      }
      if (own) {
        state.setup = null;
        state.monitorId = null;
        state.monitorKind = null;
        renderList();
        if (state.monitors) loadList({ silent: true });
        else loadList();
      } else if (listIsShowing()) {
        renderList();
      }
    }).catch(function (err) {
      if (state.setupToken !== token) return;
      var own = state.setup && state.setup.token === token;
      var i = errInfo(err);
      if (isNotFound(err)) {
        createFailed(own, 'Adding monitors isn\u2019t available yet. Please check back after aanya\u2019s next update.',
          'POST /monitors/create: ' + i.message);
      } else if (i.status === 401 || i.status === 403 || i.kind === 'auth') {
        createFailed(own, 'Your sign-in expired. Please sign in again, then try once more.', i.message);
      } else if (i.kind === 'unreachable' || i.kind === 'offline') {
        createFailed(own, 'Couldn\u2019t reach aanya. Check your internet connection and try again.', i.message);
      } else if (i.status === 429) {
        createFailed(own, 'aanya is busy right now. Please try again in a minute.', i.message);
      } else {
        createFailed(own, 'Couldn\u2019t set that up. Please try again.', i.message);
      }
    });
  }

  // A create that did not start: back to the compose box with the words kept
  // (when the user is still there), or a note on the list (when they left).
  function createFailed(own, text, detail) {
    if (own) {
      state.setup = null;
      state.compose = true;
      state.composeError = text + (devMode() && detail ? ' (' + detail + ')' : '');
      renderCompose();
      return;
    }
    setControl(text, 'error', detail);
    if (listIsShowing()) renderList();
  }

  function knownIds() {
    var ids = {};
    (state.monitors || []).forEach(function (m) { if (m && m.id != null) ids['watcher:' + m.id] = true; });
    (state.scheduled || []).forEach(function (m) { if (m && m.id != null) ids['schedule:' + m.id] = true; });
    return ids;
  }

  function newSince(before) {
    var out = [];
    (state.monitors || []).forEach(function (m) { if (m && m.id != null && !before['watcher:' + m.id]) out.push(m); });
    (state.scheduled || []).forEach(function (m) { if (m && m.id != null && !before['schedule:' + m.id]) out.push(m); });
    return out;
  }

  function schedulePendingPoll(ms) {
    var p = state.pending;
    if (!p) return;
    if (p.timer) clearTimeout(p.timer);
    p.timer = setTimeout(pollPending, ms == null ? CREATE_POLL_MS : ms);
  }

  // Follow the create task until it finishes (it keeps going while the
  // surface is closed, so the result is never lost).
  function pollPending() {
    var p = state.pending;
    if (!p) return;
    p.timer = null;
    if (!p.baselined) {
      var take = function () {
        if (state.pending !== p) return;
        p.before = knownIds();
        p.baselined = true;
        schedulePendingPoll();
      };
      loadList({ silent: !!state.monitors }).then(take, take);
      return;
    }
    if (Date.now() - p.startedAt > CREATE_LIMIT_MS) {
      finishPending(null, 'timeout');
      return;
    }
    requestJson('GET', '/tasks/' + encodeURIComponent(p.taskId)).then(function (task) {
      if (state.pending !== p) return;
      p.misses = 0;
      var st = task && task.status;
      if (st === 'done' || st === 'failed' || st === 'cancelled') { finishPending(task, st); return; }
      schedulePendingPoll();
    }).catch(function (err) {
      if (state.pending !== p) return;
      p.misses += 1;
      // The task is gone (the server restarted) or keeps failing: stop
      // following it and look at the list instead.
      if (isNotFound(err) || p.misses >= 6) { finishPending(null, 'lost', errInfo(err).message); return; }
      schedulePendingPoll(CREATE_POLL_MS * 2);
    });
  }

  function finishPending(task, how, detail) {
    var p = state.pending;
    if (!p) return;
    if (p.timer) { clearTimeout(p.timer); p.timer = null; }
    var onSetup = !!(state.setup && state.setup.token === p.token);
    var resultText = task && task.result ? String(task.result) : '';
    var errText = task && task.error ? String(task.error) : '';
    var finish = function () {
      state.pending = null;
      var made = newSince(p.before);
      if (made.length) {
        var name = made[0].name ? '\u201C' + made[0].name + '\u201D' : 'Your monitor';
        setControl(name + ' is set up' + (made.length > 1 ? ' (and ' + (made.length - 1) + ' more)' : '') + '.', 'ok');
      } else if (how === 'done') {
        // Finished without adding anything: say what aanya said, in her words.
        var said = resultText.replace(/\s+/g, ' ').trim();
        if (said.length > 320) said = said.slice(0, 317) + '\u2026';
        setControl(said
          ? 'aanya couldn\u2019t add that monitor. She said: ' + said
          : 'aanya finished, but no new monitor showed up. Please try describing it another way.', 'error',
        'task ' + p.taskId + ' done with no new monitor');
      } else if (how === 'failed' || how === 'cancelled') {
        setControl('aanya couldn\u2019t set that up. Please try again.', 'error',
          'task ' + p.taskId + ' ' + how + (errText ? ': ' + errText : ''));
      } else if (how === 'timeout') {
        setControl('This is taking longer than usual. If it doesn\u2019t show up in a few minutes, please try again.', 'warn',
          'stopped following task ' + p.taskId + ' after ' + Math.round(CREATE_LIMIT_MS / 60000) + ' min');
      } else {
        setControl('Lost track of the setup. If it doesn\u2019t show up in a minute, please try again.', 'warn',
          'task ' + p.taskId + ': ' + (detail || 'unreachable'));
      }
      if (onSetup) {
        state.setup = null;
        state.monitorId = null;
        state.monitorKind = null;
        // A failure brings the words back so they can be tried again.
        if (!made.length && how !== 'done' && how !== 'timeout' && !state.composeDraft) state.composeDraft = p.prompt;
      }
      if (onSetup || listIsShowing()) renderList();
    };
    // Read the list first so "set up" / "couldn't" is judged on what exists.
    loadList({ silent: !!state.monitors }).then(finish, finish);
  }

  function rowHtml(m, kind) {
    var schedule = kind === 'schedule';
    var st = statusOf(m.status);
    var count = schedule
      ? (typeof m.run_count === 'number' ? m.run_count : null)
      : (typeof m.event_count === 'number' ? m.event_count : null);
    var mechanism = mechanismText(m, schedule);
    // Developer mode adds the mechanism and raw cadence/type the server uses.
    var cadence = devMode()
      ? (schedule ? 'scheduled' + (m.cadence ? ' \u00B7 ' + m.cadence : '') : 'watcher' + (m.type ? ' \u00B7 ' + m.type : ''))
      : '';
    var whenIso = schedule ? (m.last_run_at || '') : (m.last_event_at || '');
    var whenText = agoText(whenIso);
    var nextBit = (schedule && m.next_run_at)
      ? '<span class="mon-sep">\u00B7</span>' +
        '<span class="mon-next" data-mon-at="' + escapeHtml(m.next_run_at) + '" data-mon-future="1">' +
        escapeHtml('next check ' + relFuture(m.next_run_at)) + '</span>'
      : '';
    return '<button type="button" class="mon-row" data-mon-id="' + escapeHtml(String(m.id)) + '" data-mon-kind="' + kind + '"' +
      ' title="' + escapeHtml((m.name || 'Monitor') + ' \u00B7 ' + st.label) + '">' +
      '<span class="mon-row-icon">' + icon(schedule ? 'activity' : typeIcon(m.type), 17) + '</span>' +
      '<span class="mon-row-main">' +
        '<span class="mon-row-title">' + escapeHtml(m.name || 'Untitled monitor') + '</span>' +
        '<span class="mon-row-meta">' +
          toggleHtml(m, kind) +
          '<span class="mon-sep">\u00B7</span>' +
          '<span>' + escapeHtml(mechanism) + '</span>' +
          (cadence ? '<span class="mon-sep">\u00B7</span><span>' + escapeHtml(cadence) + '</span>' : '') +
          nextBit +
          '<span class="mon-sep">\u00B7</span>' +
          '<span class="mon-ago" data-mon-at="' + escapeHtml(whenIso) + '">' + escapeHtml(whenText) + '</span>' +
        '</span>' +
      '</span>' +
      '<span class="mon-row-right">' +
        (count !== null ? '<span class="mon-row-count">' + count + (schedule ? (count === 1 ? ' check' : ' checks') : (count === 1 ? ' alert' : ' alerts')) + '</span>' : '') +
        removeHtml(m, kind) +
        '<span class="mon-row-chev">' + icon('chevron', 15) + '</span>' +
      '</span>' +
    '</button>';
  }

  function renderList() {
    if (!els.inner) return;
    setHeader({
      title: 'Monitors',
      sub: listSub(),
      icon: 'activity',
      back: false,
    });

    if (state.listStatus === 'loading' || state.listStatus === 'idle') {
      els.inner.innerHTML = skeleton(4);
      return;
    }

    if (state.listStatus === 'error') {
      var e = friendlyError(state.listError);
      els.inner.innerHTML = stateBlock({
        error: true, icon: 'alert', title: e.title, text: e.text,
        action: { id: 'aanya-mon-retry', label: 'Retry' },
      });
      wireRetry('#aanya-mon-retry', loadList);
      return;
    }

    var watchers = state.monitors || [];
    var scheduled = state.scheduled || [];
    if (!watchers.length && !scheduled.length) {
      els.inner.innerHTML = controlBanner() + noticeHtml(state.note, state.degraded) + stateBlock({
        icon: 'sparkle',
        title: 'No monitors yet',
        text: 'aanya can keep an eye on things for you and tell you when something changes.',
        hint: '<span class="mon-hint">For example: <code>\u201CTell me when a new email comes from my bank\u201D</code>.</span>',
        action: { id: 'aanya-mon-empty-add', label: 'Add monitor', icon: 'plus' },
      });
      var emptyAdd = els.inner.querySelector('#aanya-mon-empty-add');
      if (emptyAdd) emptyAdd.addEventListener('click', function () { openCompose(); });
      wireNoteDismiss();
      return;
    }

    var html = controlBanner() + noticeHtml(state.note, state.degraded);
    for (var i = 0; i < watchers.length; i++) html += rowHtml(watchers[i] || {}, 'watcher');
    for (var k = 0; k < scheduled.length; k++) html += rowHtml(scheduled[k] || {}, 'schedule');
    els.inner.innerHTML = html;
    wireNoteDismiss();

    Array.prototype.forEach.call(els.inner.querySelectorAll('.mon-row'), function (row) {
      row.addEventListener('click', function (e) {
        if (e.target && e.target.closest && e.target.closest('.mon-act')) return;
        var id = row.getAttribute('data-mon-id');
        var kind = row.getAttribute('data-mon-kind');
        if (id !== null) showMonitor(id, kind);
      });
    });
    wireActs(els.inner);
  }

  // Runs that are near-identical (same kind + title + summary + verdict) are
  // ONE event in the real world — a mailbox that keeps surfacing the same
  // message, a page that keeps matching the same line. Rendering twelve loud
  // identical cards for that is what made the surface read as machine-made, so
  // runs sharing a signature are collapsed into ONE card wherever they fall in
  // the list (a single unrelated run in between must not split them). The card
  // still states how many runs it covers, the span they cover, and every exact
  // timestamp in its tooltip; it sits at the newest run's place in the list.
  function runSignature(ev) {
    var foundKey = (ev && ev.status)
      ? (ev.found === true ? '1' : ev.found === false ? '0' : 'u')
      : (ev && ev.found ? '1' : '0');
    return [foundKey, (ev && ev.status) || '', (ev && ev.kind) || '', (ev && ev.title) || '', (ev && ev.summary) || ''].join('\u0001');
  }

  function groupRuns(sorted) {
    var groups = [];
    var seen = {};
    for (var i = 0; i < sorted.length; i++) {
      var ev = sorted[i] || {};
      var sig = runSignature(ev);
      if (seen[sig]) { seen[sig].runs.push(ev); continue; }
      var found = (ev && ev.status)
        ? (ev.found === true ? true : ev.found === false ? false : null)
        : !!ev.found;
      var g = { sig: sig, runs: [ev], newest: ev, found: found, status: ev.status || '' };
      seen[sig] = g;
      groups.push(g);          // groups stay newest-first, like the runs
    }
    return groups;
  }

  function groupHtml(g, index) {
    var n = g.runs.length;
    var newest = g.newest;
    var oldest = g.runs[n - 1];
    var isFound = g.found === true;
    var unknown = g.found !== true && g.found !== false;
    var verdict = isFound ? 'Found something' : unknown ? 'Outcome unknown' : 'Nothing new';
    var allTimes = g.runs.map(function (r) { return absFull(r.at); }).join('\n');

    var when = newest.at
      ? '<span class="mon-group-when" title="' + escapeHtml(absFull(newest.at)) + '">' +
          '<span class="mon-group-ago" data-mon-at="' + escapeHtml(newest.at) + '">' + escapeHtml(relLong(newest.at)) + '</span>' +
          '<span class="mon-group-abs">' + escapeHtml(absDate(newest.at)) + '</span>' +
        '</span>'
      : '';
    var span = n > 1
      ? '<div class="mon-group-span" title="' + escapeHtml(allTimes) + '">' +
          '<span class="mon-group-count">' + n + ' checks</span>' +
          '<span>' + escapeHtml(absDate(oldest.at)) + ' \u2192 ' + escapeHtml(absDate(newest.at)) + '</span>' +
        '</div>'
      : '';
    var title = newest.title && newest.title !== newest.summary
      ? '<div class="mon-group-title">' + escapeHtml(prettyType(newest.kind)) + ' \u2014 ' + escapeHtml(newest.title) + '</div>'
      : '';
    // Raw run status for developers; everyone else only hears about a run
    // that did not finish.
    var statusText = devMode()
      ? String(newest.status || '')
      : (/^(failed|error|cancelled)$/.test(String(newest.status || '')) ? 'Couldn’t check' : '');
    var status = statusText
      ? '<span class="mon-run-status">' + escapeHtml(statusText) + '</span>'
      : '';

    return '<article class="mon-group" data-index="' + index + '">' +
      '<div class="mon-group-top">' +
        '<span class="mon-mark ' + (isFound ? 'is-found' : 'is-none') + '" aria-hidden="true"></span>' +
        '<span class="mon-verdict ' + (isFound ? 'is-found' : '') + '">' + verdict + '</span>' +
        status +
        when +
      '</div>' +
      title +
      (newest.summary ? '<div class="mon-group-summary">' + escapeHtml(newest.summary) + '</div>' : '') +
      span +
    '</article>';
  }

  function renderDetail() {
    if (!els.inner) return;
    var d = state.detail || {};
    var m = d.monitor || {};
    var events = d.events || [];

    var schedule = isSchedule(m) || state.monitorKind === 'schedule';
    var mechanism = mechanismText(m, schedule) + (devMode()
      ? (schedule ? ' \u00B7 scheduled' + (m.cadence ? ' (' + m.cadence + ')' : '') : ' \u00B7 watcher' + (m.type ? ' (' + m.type + ')' : ''))
      : '');

    setHeader({
      compact: true,
      keepAdd: true,
      back: true,
      icon: schedule ? 'activity' : typeIcon(m.type),
    });

    if (state.detailStatus === 'loading' || state.detailStatus === 'idle') {
      els.inner.innerHTML = skeleton(4);
      return;
    }
    if (state.detailStatus === 'error') {
      var e = friendlyError(state.detailError);
      els.inner.innerHTML = stateBlock({
        error: true, icon: 'alert', title: e.title, text: e.text,
        action: { id: 'aanya-mon-retry', label: 'Retry' },
      });
      wireRetry('#aanya-mon-retry', function () { loadDetail(state.monitorId, true); });
      return;
    }

    var foundRun = 0;
    for (var i = 0; i < events.length; i++) if (events[i] && events[i].found) foundRun++;

    var fact = function (value, label, attrs, title) {
      return '<div class="mon-fact">' +
        '<span class="mon-fact-n"' + (title ? ' title="' + escapeHtml(title) + '"' : '') + (attrs || '') + '>' + value + '</span>' +
        '<span class="mon-fact-l">' + escapeHtml(label) + '</span>' +
        '</div>';
    };

    var lastRan = schedule ? m.last_run_at : m.last_event_at;
    var runTotal = schedule && typeof m.run_count === 'number' ? m.run_count : events.length;
    var facts = fact(String(runTotal), schedule ? (runTotal === 1 ? 'check' : 'checks') : (runTotal === 1 ? 'alert' : 'alerts'));
    if (schedule) {
      if (m.next_run_at) {
        facts += fact(escapeHtml(relFuture(m.next_run_at)), 'next check',
          ' data-mon-at="' + escapeHtml(m.next_run_at) + '" data-mon-future="1"',
          absFull(m.next_run_at));
      }
    } else {
      facts += fact(String(foundRun), 'found something');
    }
    facts += fact(escapeHtml((lastRan ? relLong(lastRan) : '') || '\u2014'), 'last checked',
      lastRan ? ' data-mon-at="' + escapeHtml(lastRan) + '"' : '',
      absFull(lastRan));

    var card = '<div class="mon-card">' +
      '<div class="mon-card-head">' +
        '<span class="mon-row-icon">' + icon(schedule ? 'activity' : typeIcon(m.type), 19) + '</span>' +
        '<div class="mon-card-titles">' +
          '<h2 class="mon-card-name" title="' + escapeHtml(m.name || 'Monitor') + '">' + escapeHtml(m.name || 'Untitled monitor') + '</h2>' +
          '<div class="mon-card-meta">' +
            '<span>' + escapeHtml(mechanism) + '</span>' +
            (m.created_at ? '<span class="mon-sep">\u00B7</span><span title="' + escapeHtml(absFull(m.created_at)) + '">created ' + escapeHtml(absDate(m.created_at)) + '</span>' : '') +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="mon-facts">' + facts + '</div>' +
      (m.last_error ? '<div class="mon-note">' + icon('alert', 15) + '<span>This monitor ran into a problem the last time it checked.' +
        (devMode() ? '<span class="mon-dev">' + escapeHtml(m.last_error) + '</span>' : '') + '</span></div>' : '') +
      '<div class="mon-actions">' +
        toggleHtml(m, schedule ? 'schedule' : 'watcher') +
        removeHtml(m, schedule ? 'schedule' : 'watcher') +
      '</div>' +
    '</div>';

    var main;
    if (!events.length) {
      main = stateBlock({
        icon: 'activity',
        title: 'Nothing yet',
        text: 'This monitor hasn\u2019t checked yet. What it finds will show up here, newest first.',
      });
    } else {
      // Newest first, grouped under day headings.
      var sorted = events.slice().sort(function (a, b) {
        return new Date((b && b.at) || 0).getTime() - new Date((a && a.at) || 0).getTime();
      });
      var groups = groupRuns(sorted);
      var lastDay = null;
      main = '';
      for (var j = 0; j < groups.length; j++) {
        var dk = dayKey(groups[j].newest.at);
        if (dk !== lastDay) {
          main += '<div class="mon-day">' + escapeHtml(dayLabel(groups[j].newest.at)) + '</div>';
          lastDay = dk;
        }
        main += groupHtml(groups[j], j);
      }
    }

    els.inner.innerHTML =
      controlBanner() +
      '<div class="mon-detail">' +
        '<aside class="mon-aside">' + card + '</aside>' +
        '<div class="mon-detail-main">' + noticeHtml(d.note, d.degraded) + main + '</div>' +
      '</div>';
    wireActs(els.inner);
    wireNoteDismiss();
  }

  function wireNoteDismiss() {
    if (!els.inner) return;
    var x = els.inner.querySelector('[data-mon-dismiss-note]');
    if (x) x.addEventListener('click', function () {
      setControl(null);
      var n = els.inner.querySelector('#aanya-mon-control-note');
      if (n) n.remove();
    });
  }

  function wireRetry(sel, fn) {
    var b = els.inner && els.inner.querySelector(sel);
    if (b) b.addEventListener('click', function () { fn(); });
  }

  // ── loading ───────────────────────────────────────────────────────────

  function loadList(opts) {
    // 'silent' = we already have a list on screen: refresh it in place instead
    // of flashing the skeleton over it.
    var silent = !!(opts && opts.silent) && !!state.monitors;
    if (!silent) {
      state.listStatus = 'loading';
      state.listError = null;
      renderList();
    }
    setRefreshSpinning(true);

    return fetchMonitors().then(function (res) {
      // A refresh after an earlier failure clears that failure's note.
      if (state.controlTone === 'warn' && state.controlNote === CONTROL_MISSING) setControl(null);
      state.monitors = applyCreated(res.monitors, 'watcher');
      state.scheduled = applyCreated(res.scheduled, 'schedule');
      state.note = res.note;
      state.degraded = res.degraded;
      state.listStatus = 'ready';
      state.listError = null;
      setNavCount(monitorTotal());
      setRefreshSpinning(false);
      if (listIsShowing()) renderList();
    }).catch(function (err) {
      setRefreshSpinning(false);
      if (silent) { state.listError = err; return; } // keep the list we already have
      state.listStatus = 'error';
      state.listError = err;
      if (listIsShowing()) renderList();
    });
  }

  function loadDetail(id, isRefresh) {
    state.detailStatus = isRefresh ? state.detailStatus : 'loading';
    state.detailError = null;
    if (!isRefresh) renderDetail();
    setRefreshSpinning(true);

    return fetchMonitor(id, state.monitorKind).then(function (payload) {
      if (String(state.monitorId) !== String(id)) return; // user navigated away
      state.detail = payload;
      state.detailStatus = 'ready';
      setRefreshSpinning(false);
      renderDetail();
    }).catch(function (err) {
      if (String(state.monitorId) !== String(id)) return;
      state.detailStatus = 'error';
      state.detailError = err;
      setRefreshSpinning(false);
      renderDetail();
    });
  }

  function setRefreshSpinning(on) {
    if (els.refreshBtn) els.refreshBtn.classList.toggle('is-spinning', !!on);
    if (els.refreshBtn) els.refreshBtn.disabled = !!on;
  }

  // ── navigation ────────────────────────────────────────────────────────

  function showList() {
    var creating = !!state.setup;
    state.monitorId = null;
    state.monitorKind = null;
    state.detail = null;
    state.detailStatus = 'idle';
    state.compose = false;
    state.confirm = null;
    state.confirmBusy = false;
    state.setup = null;
    if (creating) {
      clearStaged();
      state.composeDraft = '';
      renderList();
      scrollTop();
      positionSurface();
      return;
    }
    if (!state.monitors) loadList();
    else { renderList(); loadList({ silent: true }); } // show it now, freshen it up
    scrollTop();
    positionSurface();
  }

  function showMonitor(id, kind) {
    state.monitorId = String(id);
    state.monitorKind = kind === 'schedule' ? 'schedule' : 'watcher';
    state.detail = null;
    state.detailStatus = 'idle';
    renderDetail();
    scrollTop();
    loadDetail(id, false);
    if (!state.monitors) loadList();
  }

  function scrollTop() {
    if (els.body) els.body.scrollTop = 0;
  }

  // ── open / close ──────────────────────────────────────────────────────

  function open() {
    init();
    if (!els.surface) return;
    // One surface at a time: Connectors and Teach aanya sit on the same layer.
    ['AanyaConnectors', 'AanyaLearn', 'AanyaMemory', 'AanyaListen'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    watchDevMode(rerenderForDevMode);
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    setNavActive(true);
    setConversationsDimmed(true);
    showList();
    startTicker();
    try { els.surface.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    if (els.surface) els.surface.hidden = true;
    setNavActive(false);
    setConversationsDimmed(false);
    stopTicker();
  }

  function rerenderForDevMode() {
    if (!state.open) return;
    if (state.confirm) renderConfirm();
    else if (state.setup) renderSetup();
    else if (state.compose) return;          // keep what is being typed
    else if (state.monitorId !== null) renderDetail();
    else renderList();
  }

  function startTicker() {
    stopTicker();
    state.ticker = setInterval(tickTimes, TICK_MS);
  }

  function stopTicker() {
    if (state.ticker) { clearInterval(state.ticker); state.ticker = null; }
  }

  function tickTimes() {
    if (!state.open || !els.inner) return;
    Array.prototype.forEach.call(els.inner.querySelectorAll('[data-mon-at]'), function (el) {
      var iso = el.getAttribute('data-mon-at');
      if (!iso) return;
      var next;
      if (el.getAttribute('data-mon-future') === '1') {
        var fut = relFuture(iso);
        next = el.className.indexOf('mon-next') >= 0 ? ('next check ' + fut) : fut;
      } else {
        next = el.className.indexOf('mon-ago') >= 0 ? agoText(iso) : relLong(iso);
      }
      if (el.textContent !== next) el.textContent = next;
    });
  }

  function refresh() {
    if (!state.open) return;
    if (state.confirm || state.compose || state.setup) return;
    if (state.monitorId !== null) loadDetail(state.monitorId, false);
    else loadList();
  }

  // ── wiring ────────────────────────────────────────────────────────────

  function wireKeys() {
    document.addEventListener('keydown', function (e) {
      if (!state.open || e.key !== 'Escape') return;
      // Don't steal Escape from an app modal that is on top of us.
      if (document.querySelector('.modal-backdrop.open, .ctx-menu.show, .theme-menu.show')) return;
      e.preventDefault();
      e.stopPropagation();
      if (state.confirm) { cancelConfirm(); return; }
      if (state.compose || state.setup) { showList(); return; }
      if (state.monitorId !== null) showList();
      else close();
    }, true);
  }

  // True if any node on the event's ORIGINAL propagation path matches `sel`.
  // composedPath() (or, failing that, the live ancestor chain) is used rather
  // than e.target.closest(sel) because app.js's .convo-item handler re-renders
  // the whole list from inside the same click, detaching the clicked row — a
  // closest() walk from the target then finds nothing.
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

  // Picking a conversation (or starting a new chat / opening Office) must show
  // that surface again — the monitors view sits on top of the chat column.
  //
  // CAPTURE, not bubble: app.js's own row handler runs first and calls
  // openConversation() → renderConvoList(), which replaces #convo-list's
  // innerHTML. By the time a bubble-phase document listener runs, the clicked
  // row is detached from #convo-list, so `e.target.closest('#convo-list
  // .convo-item')` returns null and the surface was never closed. Capture runs
  // before that teardown, and composedPath() matching keeps the check correct
  // either way.
  function wireDelegation() {
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (pathMatches(e, DISMISS_IGNORE)) return;   // ⋯ menu / rename / popovers
      if (!pathMatches(e, DISMISS_ON)) return;
      close();
    }, true);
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

  // ── init ──────────────────────────────────────────────────────────────

  function init() {
    if (state.ready) return true;
    if (!document.getElementById('app') || !document.getElementById('sidebar')) return false;

    applyCss();
    buildNav();
    buildSurface();
    if (!els.surface) return false;

    wireKeys();
    wireDelegation();
    wireAppHiding();
    wireResize();
    positionSurface();

    state.ready = true;
    return true;
  }

  function bootstrap() {
    if (init()) return;
    // DOM not ready yet (or #app not mounted) — retry once the document is parsed.
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', function () { init(); });
    } else {
      setTimeout(function () { init(); }, 0);
    }
  }

  bootstrap();

  window.AanyaMonitors = {
    __installed: true,
    init: function () { return init(); },
    open: open,
    close: close,
    refresh: refresh,
    // Introspection for tests / the app's own debugging.
    _debug: function () {
      return {
        ready: state.ready, open: state.open, cssMode: state.cssMode,
        monitorId: state.monitorId, monitorKind: state.monitorKind,
        monitors: state.monitors, scheduled: state.scheduled,
        listStatus: state.listStatus, detailStatus: state.detailStatus,
        compose: state.compose,
        setup: state.setup,
        confirm: state.confirm ? { id: state.confirm.id, kind: state.confirm.kind, name: state.confirm.name } : null,
        controlNote: state.controlNote,
        staged: state.staged.map(function (a) {
          return { name: a.name, size: a.size, uploading: !!a.uploading, error: a.error || null, hasMeta: !!a.meta };
        }),
      };
    },
  };
})();
