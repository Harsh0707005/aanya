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
 * Public surface: window.AanyaMonitors = { init, open, close, refresh }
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
  };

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

  var STATUS = {
    running: { label: 'Running', cls: 'is-running' },
    starting: { label: 'Starting', cls: 'is-running' },
    stopped: { label: 'Stopped', cls: 'is-stopped' },
    error: { label: 'Error', cls: 'is-error' },
    enabled: { label: 'Enabled', cls: 'is-running' },
    disabled: { label: 'Disabled', cls: 'is-stopped' },
  };

  function statusOf(status) {
    return STATUS[status] || { label: String(status || 'idle').replace(/[_-]+/g, ' '), cls: 'is-idle' };
  }

  function typeIcon(type) {
    var t = String(type || '');
    if (/gmail|mail|email/i.test(t)) return 'mail';
    if (/x_dm|twitter|dm\b/i.test(t)) return 'user';
    if (/web|browser|url|http|page|dom/i.test(t)) return 'globe';
    return 'activity';
  }

  function agoText(iso) {
    if (!iso) return 'never ran';
    return 'ran ' + relLong(iso);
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
    return {
      kind: kind, status: status,
      message: String(raw || message || 'Request failed'),
    };
  }

  function friendlyError(err) {
    var i = errInfo(err);
    if (i.status === 404) {
      return { title: 'Monitors aren\u2019t available yet', text: 'This server doesn\u2019t expose /monitors (404). It may not be updated to a build that carries the monitors API.' };
    }
    if (i.status === 401 || i.status === 403 || i.kind === 'auth') {
      return { title: 'Sign-in expired', text: 'aanya couldn\u2019t authenticate this request. Sign in again and retry.' };
    }
    if (i.kind === 'unreachable' || i.kind === 'offline') {
      return { title: 'Can\u2019t reach aanya', text: 'The server didn\u2019t answer. Check the connection and retry.' };
    }
    if (i.kind === 'locked') {
      return { title: 'aanya is locked', text: 'Unlock aanya and retry.' };
    }
    return { title: 'Couldn\u2019t load monitors', text: i.message };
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
    '.mon-iconbtn{width:30px;height:30px;flex-shrink:0;border-radius:9px;display:grid;place-items:center;',
    'color:var(--text-dim);}',
    /* The header chevron is the only way back. A visible word sits with the
       icon so it reads as a control, and [hidden] must beat display:grid —
       the author display otherwise overrides the UA hidden rule and the
       button stays on screen in the list. */
    '#aanya-mon-back{display:inline-flex;align-items:center;width:auto;height:30px;padding:0 10px 0 6px;gap:2px;',
    'font-size:12.5px;font-weight:550;}',
    '#aanya-mon-back[hidden]{display:none !important;}',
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
    '.mon-hint code{font-family:var(--font-mono);font-size:11.5px;color:var(--text-dim);}',
    '.mon-skel{display:flex;align-items:center;gap:12px;padding:10px 12px;margin-bottom:2px;}',
    '.mon-skel-chip{width:32px;height:32px;border-radius:10px;flex-shrink:0;}',
    '.mon-skel-lines{flex:1;display:flex;flex-direction:column;gap:6px;}',
    '.mon-skel-l1{height:11px;width:46%;border-radius:5px;}',
    '.mon-skel-l2{height:9px;width:28%;border-radius:5px;}',
    '.mon-skel-chip,.mon-skel-l1,.mon-skel-l2{background:linear-gradient(90deg,var(--panel-2) 25%,var(--hover) 37%,var(--panel-2) 63%);',
    'background-size:400% 100%;animation:mon-shimmer 1.4s ease-in-out infinite;}',
    '@keyframes mon-shimmer{0%{background-position:100% 0;}100%{background-position:0 0;}}',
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

  function request(path) {
    if (!hasApi()) {
      return Promise.reject(Object.assign(new Error('aanya\u2019s API bridge is unavailable in this window.'), { kind: 'offline' }));
    }
    var call = window.aanya.apiRequest({ method: 'GET', path: path });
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

  function fetchMonitors() {
    return request('/monitors').then(function (data) {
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
    btn.title = 'Monitors \u2014 watchers (instant push) and scheduled checks';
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
        '<button type="button" class="mon-iconbtn" id="aanya-mon-refresh" title="Refresh" aria-label="Refresh monitors">' + icon('refresh', 16) + '</button>' +
        '<button type="button" class="mon-iconbtn" id="aanya-mon-close" title="Close (Esc)" aria-label="Close monitors">' + icon('x', 16) + '</button>' +
      '</header>' +
      '<div class="mon-body" id="aanya-mon-body"><div class="mon-inner" id="aanya-mon-inner"></div></div>';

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

    surface.querySelector('#aanya-mon-close').addEventListener('click', function () { close(); });
    els.back.addEventListener('click', function () { showList(); });
    els.refreshBtn.addEventListener('click', function () { refresh(); });
    surface.querySelector('#aanya-mon-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
  }

  function setHeader(opts) {
    if (!els.surface) return;
    els.headTitle.textContent = opts.title || 'Monitors';
    if (opts.sub) { els.headSub.textContent = opts.sub; els.headSub.hidden = false; }
    else { els.headSub.textContent = ''; els.headSub.hidden = true; }
    els.headIcon.innerHTML = icon(opts.icon || 'activity', 17);
    els.back.hidden = !opts.back;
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
        '<button type="button" class="mon-btn" id="' + opts.action.id + '">' + icon('refresh', 13) + escapeHtml(opts.action.label) + '</button>' +
        '</span>' : '') +
      '</div>';
  }

  // The API reports its own health (watcher store reachable? daemon alive?) in
  // an optional top-level `note`/`degraded`. Surface it rather than silently
  // showing a stale or empty list.
  function noticeHtml(note, degraded) {
    var txt = note || (degraded ? 'Monitor data may be out of date.' : '');
    if (!txt) return '';
    return '<div class="mon-notice" role="status">' + icon('alert', 15) +
      '<span>' + escapeHtml(txt) + '</span></div>';
  }

  function listSub() {
    if (state.listStatus !== 'ready' || !state.monitors) return '';
    var w = state.monitors.length;
    var s = (state.scheduled || []).length;
    return w + ' watcher' + (w === 1 ? '' : 's') + ' \u00B7 ' + s + ' scheduled';
  }

  function monitorTotal() {
    return (state.monitors ? state.monitors.length : 0) + (state.scheduled ? state.scheduled.length : 0);
  }

  function rowHtml(m, kind) {
    var schedule = kind === 'schedule';
    var st = statusOf(m.status);
    var count = schedule
      ? (typeof m.run_count === 'number' ? m.run_count : null)
      : (typeof m.event_count === 'number' ? m.event_count : null);
    var mechanism = schedule ? 'Scheduled' : 'Watcher \u00B7 instant push';
    var cadence = schedule ? (m.cadence || '') : prettyType(m.type);
    var whenIso = schedule ? (m.last_run_at || '') : (m.last_event_at || '');
    var whenText = whenIso ? agoText(whenIso) : 'never ran';
    var nextBit = (schedule && m.next_run_at)
      ? '<span class="mon-sep">\u00B7</span>' +
        '<span class="mon-next" data-mon-at="' + escapeHtml(m.next_run_at) + '" data-mon-future="1">' +
        escapeHtml('next ' + relFuture(m.next_run_at)) + '</span>'
      : '';
    return '<button type="button" class="mon-row" data-mon-id="' + escapeHtml(String(m.id)) + '" data-mon-kind="' + kind + '"' +
      ' title="' + escapeHtml((m.name || 'Monitor') + ' \u00B7 ' + st.label) + '">' +
      '<span class="mon-row-icon">' + icon(schedule ? 'activity' : typeIcon(m.type), 17) + '</span>' +
      '<span class="mon-row-main">' +
        '<span class="mon-row-title">' + escapeHtml(m.name || 'Untitled monitor') + '</span>' +
        '<span class="mon-row-meta">' +
          '<span class="mon-dot ' + st.cls + '"></span>' +
          '<span>' + escapeHtml(st.label) + '</span>' +
          '<span class="mon-sep">\u00B7</span>' +
          '<span>' + escapeHtml(mechanism) + '</span>' +
          (cadence ? '<span class="mon-sep">\u00B7</span><span>' + escapeHtml(cadence) + '</span>' : '') +
          nextBit +
          '<span class="mon-sep">\u00B7</span>' +
          '<span class="mon-ago" data-mon-at="' + escapeHtml(whenIso) + '">' + escapeHtml(whenText) + '</span>' +
        '</span>' +
      '</span>' +
      '<span class="mon-row-right">' +
        (count !== null ? '<span class="mon-row-count">' + count + (count === 1 ? ' run' : ' runs') + '</span>' : '') +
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
      els.inner.innerHTML = noticeHtml(state.note, state.degraded) + stateBlock({
        icon: 'sparkle',
        title: 'No monitors yet',
        text: 'Watchers report the moment something happens. Scheduled monitors check on a timer and show up here too.',
        hint: '<span class="mon-hint">Ask aanya to set one up, e.g. <code>\u201Cwatch my inbox and tell me when a new email arrives\u201D</code> or <code>\u201Ccheck this page every hour\u201D</code>.</span>',
      });
      return;
    }

    var html = noticeHtml(state.note, state.degraded);
    for (var i = 0; i < watchers.length; i++) html += rowHtml(watchers[i] || {}, 'watcher');
    for (var k = 0; k < scheduled.length; k++) html += rowHtml(scheduled[k] || {}, 'schedule');
    els.inner.innerHTML = html;

    Array.prototype.forEach.call(els.inner.querySelectorAll('.mon-row'), function (row) {
      row.addEventListener('click', function () {
        var id = row.getAttribute('data-mon-id');
        var kind = row.getAttribute('data-mon-kind');
        if (id !== null) showMonitor(id, kind);
      });
    });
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
          '<span class="mon-group-count">' + n + ' runs</span>' +
          '<span>' + escapeHtml(absDate(oldest.at)) + ' \u2192 ' + escapeHtml(absDate(newest.at)) + '</span>' +
        '</div>'
      : '';
    var title = newest.title && newest.title !== newest.summary
      ? '<div class="mon-group-title">' + escapeHtml(prettyType(newest.kind)) + ' \u2014 ' + escapeHtml(newest.title) + '</div>'
      : '';
    var status = newest.status
      ? '<span class="mon-run-status">' + escapeHtml(String(newest.status)) + '</span>'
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
    var mechanism = schedule
      ? ('Scheduled' + (m.cadence ? ' \u00B7 ' + m.cadence : ''))
      : ('Watcher \u00B7 instant push' + (m.type ? ' \u00B7 ' + prettyType(m.type) : ''));

    setHeader({
      title: m.name || 'Monitor',
      sub: (m.status ? statusOf(m.status).label + ' \u00B7 ' : '') + mechanism,
      icon: schedule ? 'activity' : typeIcon(m.type),
      back: true,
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

    var st = statusOf(m.status);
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
    var facts = fact(String(runTotal), runTotal === 1 ? 'run' : 'runs');
    if (schedule) {
      if (m.cadence) facts += fact(escapeHtml(String(m.cadence)), 'cadence');
      if (m.next_run_at) {
        facts += fact(escapeHtml(relFuture(m.next_run_at)), 'next run',
          ' data-mon-at="' + escapeHtml(m.next_run_at) + '" data-mon-future="1"',
          absFull(m.next_run_at));
      }
    } else {
      facts += fact(String(foundRun), 'found');
    }
    facts += fact(escapeHtml((lastRan ? relLong(lastRan) : '') || '\u2014'), 'last ran',
      lastRan ? ' data-mon-at="' + escapeHtml(lastRan) + '"' : '',
      absFull(lastRan));

    var card = '<div class="mon-card">' +
      '<div class="mon-card-head">' +
        '<span class="mon-row-icon">' + icon(schedule ? 'activity' : typeIcon(m.type), 19) + '</span>' +
        '<div class="mon-card-titles">' +
          '<h2 class="mon-card-name" title="' + escapeHtml(m.name || 'Monitor') + '">' + escapeHtml(m.name || 'Untitled monitor') + '</h2>' +
          '<div class="mon-card-meta">' +
            '<span class="mon-dot ' + st.cls + '"></span>' +
            '<span>' + escapeHtml(st.label) + '</span>' +
            '<span class="mon-sep">\u00B7</span>' +
            '<span>' + escapeHtml(mechanism) + '</span>' +
            (m.created_at ? '<span class="mon-sep">\u00B7</span><span title="' + escapeHtml(absFull(m.created_at)) + '">created ' + escapeHtml(absDate(m.created_at)) + '</span>' : '') +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="mon-facts">' + facts + '</div>' +
      (m.last_error ? '<div class="mon-note">' + icon('alert', 15) + '<span>' + escapeHtml(m.last_error) + '</span></div>' : '') +
    '</div>';

    var main;
    if (!events.length) {
      main = stateBlock({
        icon: 'activity',
        title: 'Hasn\u2019t fired yet',
        text: 'This monitor hasn\u2019t reported a run yet. Its results will appear here, newest first, the moment it checks.',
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
      '<div class="mon-detail">' +
        '<aside class="mon-aside">' + card + '</aside>' +
        '<div class="mon-detail-main">' + noticeHtml(d.note, d.degraded) + main + '</div>' +
      '</div>';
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
      state.monitors = res.monitors;
      state.scheduled = res.scheduled;
      state.note = res.note;
      state.degraded = res.degraded;
      state.listStatus = 'ready';
      state.listError = null;
      setNavCount(monitorTotal());
      setRefreshSpinning(false);
      if (state.monitorId === null) renderList();
    }).catch(function (err) {
      setRefreshSpinning(false);
      if (silent) { state.listError = err; return; } // keep the list we already have
      state.listStatus = 'error';
      state.listError = err;
      if (state.monitorId === null) renderList();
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
    state.monitorId = null;
    state.monitorKind = null;
    state.detail = null;
    state.detailStatus = 'idle';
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
        next = el.className.indexOf('mon-next') >= 0 ? ('next ' + fut) : fut;
      } else {
        next = el.className.indexOf('mon-ago') >= 0 ? agoText(iso) : relLong(iso);
      }
      if (el.textContent !== next) el.textContent = next;
    });
  }

  function refresh() {
    if (!state.open) return;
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
      };
    },
  };
})();
