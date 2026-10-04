/* desktop/renderer/monitors.js — aanya's "Monitors" surface.
 *
 * aanya's scheduled monitors (internally: the WATCHERS system) used to leak
 * their results into normal conversations. This file gives them their own
 * surface: a sidebar entry above the conversation filter, a list of every
 * monitor styled like the conversation rows, and — on opening one — a timeline
 * of its runs, each with a friendly relative time AND an absolute timestamp,
 * and an explicit FOUND SOMETHING vs NOTHING NEW distinction.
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

  var TICK_MS = 30000;      // relative-time refresh, ONLY while the view is open
  var FETCH_TIMEOUT_MS = 12000;

  var state = {
    ready: false,
    open: false,
    cssMode: 'none',
    monitorId: null,        // null => list view, otherwise the open monitor
    monitors: null,         // last loaded list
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

  var CSS = [
    /* ── sidebar entry (sits above the conversation filter) ── */
    '.mon-nav{padding:2px 8px 8px;flex-shrink:0;}',
    '.mon-nav-item{position:relative;display:flex;align-items:center;gap:9px;width:100%;height:38px;',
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
    '.mon-iconbtn:hover{background:var(--panel-2);color:var(--text);}',
    '.mon-iconbtn:disabled{opacity:.5;}',
    '.mon-iconbtn.is-spinning svg{animation:mon-spin .9s linear infinite;}',
    '@keyframes mon-spin{to{transform:rotate(360deg);}}',
    '.mon-sidebar-toggle{display:none;}',
    '#app.sidebar-collapsed .mon-head .mon-sidebar-toggle{display:grid;}',

    /* ── body / column ── */
    '.mon-body{flex:1;min-height:0;overflow-y:auto;padding:14px 16px 40px;}',
    '.mon-inner{max-width:720px;margin:0 auto;}',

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

    /* ── detail: monitor card ── */
    '.mon-back{display:inline-flex;align-items:center;gap:5px;height:28px;padding:0 8px 0 4px;margin:0 0 12px -4px;',
    'border-radius:8px;font-size:12px;color:var(--text-dim);}',
    '.mon-back:hover{background:var(--hover);color:var(--text);}',
    '.mon-card{border:1px solid var(--line);background:var(--panel);border-radius:var(--r-lg);padding:16px 16px 14px;',
    'margin-bottom:22px;}',
    '.mon-card-head{display:flex;align-items:center;gap:12px;}',
    '.mon-card-head .mon-row-icon{width:38px;height:38px;border-radius:12px;}',
    '.mon-card-titles{flex:1;min-width:0;}',
    '.mon-card-name{font-family:var(--font-display);font-size:17px;font-weight:500;color:var(--text);margin:0;',
    'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
    '.mon-card-meta{display:flex;align-items:center;gap:7px;margin-top:5px;font-size:11.5px;color:var(--text-faint);',
    'flex-wrap:wrap;}',
    '.mon-stat-row{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap;}',
    '.mon-stat{flex:1;min-width:120px;background:var(--panel-2);border:1px solid var(--line-soft);border-radius:12px;',
    'padding:9px 11px;}',
    '.mon-stat-n{display:block;font-size:15px;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums;}',
    '.mon-stat-l{display:block;font-size:10.5px;letter-spacing:.05em;text-transform:uppercase;color:var(--text-faint);',
    'margin-top:2px;}',
    '.mon-notice{display:flex;gap:8px;align-items:flex-start;font-size:12px;line-height:1.45;color:var(--warn);background:var(--brand-soft);border:1px solid var(--brand-line);border-radius:10px;padding:9px 11px;margin-bottom:12px;}',
    '.mon-notice svg{flex-shrink:0;margin-top:1px;}',
    '.mon-note{margin-top:14px;display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--danger);',
    'background:var(--danger-soft);border:1px solid var(--danger-soft);border-radius:10px;padding:9px 11px;}',
    '.mon-note[hidden]{display:none;}',
    '.mon-note svg{flex-shrink:0;margin-top:1px;}',

    /* ── timeline ── */
    '.mon-timeline{position:relative;padding-left:22px;}',
    '.mon-timeline::before{content:"";position:absolute;left:5px;top:6px;bottom:6px;width:1px;background:var(--line);}',
    '.mon-day{position:relative;font-size:10.5px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;',
    'color:var(--text-faint);margin:0 0 8px -22px;padding-left:22px;}',
    '.mon-run{position:relative;margin-bottom:10px;}',
    '.mon-run-node{position:absolute;left:-21px;top:15px;width:11px;height:11px;border-radius:50%;',
    'background:var(--bg);border:1.5px solid var(--line-strong);box-sizing:border-box;}',
    '.mon-run-body{border:1px solid var(--line);background:var(--panel);border-radius:var(--r-md);padding:11px 13px;',
    'transition:border-color var(--dur-fast) var(--ease),background-color var(--dur-fast) var(--ease);}',
    '.mon-run:hover .mon-run-body{border-color:var(--line-strong);}',
    '.mon-run.is-found .mon-run-node{background:var(--brand);border-color:var(--brand);',
    'box-shadow:0 0 0 4px var(--brand-soft);}',
    '.mon-run.is-found .mon-run-body{border-left:2px solid var(--brand);}',
    '.mon-run-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}',
    '.mon-pill{display:inline-flex;align-items:center;gap:5px;font-size:10.5px;font-weight:650;letter-spacing:.05em;',
    'text-transform:uppercase;border-radius:20px;padding:3px 9px 3px 7px;white-space:nowrap;}',
    '.mon-pill.is-found{color:var(--brand-ink);background:var(--brand-soft);border:1px solid var(--brand-line);}',
    '.mon-pill.is-none{color:var(--text-faint);background:var(--panel-2);border:1px solid var(--line-strong);}',
    '.mon-pill svg{width:12px;height:12px;}',
    '.mon-run-time{margin-left:auto;display:flex;align-items:baseline;gap:7px;white-space:nowrap;}',
    '.mon-run-ago{font-size:11.5px;color:var(--text-dim);font-variant-numeric:tabular-nums;}',
    '.mon-run-abs{font-size:11px;color:var(--text-faint);font-variant-numeric:tabular-nums;}',
    '.mon-run-title{margin-top:8px;font-size:13px;font-weight:550;color:var(--text);word-break:break-word;}',
    '.mon-run-summary{margin-top:3px;font-size:12.5px;line-height:1.45;color:var(--text-dim);word-break:break-word;',
    'white-space:pre-wrap;}',
    '.mon-run-latest{margin-left:6px;font-size:10px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;',
    'color:var(--text-faint);}',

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
        note: (data && data.note) || null,
        degraded: !!(data && data.degraded),
      };
    });
  }

  function fetchMonitor(id) {
    return request('/monitors/' + encodeURIComponent(String(id))).then(function (data) {
      return {
        monitor: (data && data.monitor) || null,
        events: (data && Array.isArray(data.events)) ? data.events : [],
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
    btn.title = 'Monitors \u2014 aanya\u2019s scheduled monitors';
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
        '<button type="button" class="mon-iconbtn" id="aanya-mon-back" title="Back to monitors" aria-label="Back to monitors" hidden>' + icon('chevronLeft', 17) + '</button>' +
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

  function renderList() {
    if (!els.inner) return;
    setHeader({
      title: 'Monitors',
      sub: state.listStatus === 'ready' && state.monitors
        ? (state.monitors.length + (state.monitors.length === 1 ? ' monitor' : ' monitors'))
        : '',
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

    var monitors = state.monitors || [];
    if (!monitors.length) {
      els.inner.innerHTML = stateBlock({
        icon: 'sparkle',
        title: 'No monitors yet',
        text: 'Monitors are aanya\u2019s scheduled watches \u2014 she checks something on a timer (your inbox, a web page, X DMs) and reports what she found, without interrupting a conversation.',
        hint: '<span class="mon-hint">Ask aanya to set one up, e.g. <code>\u201Cwatch my inbox and tell me when a new email arrives\u201D</code> or <code>\u201Ccheck this page every hour\u201D</code>.</span>',
      });
      return;
    }

    var html = noticeHtml();
    for (var i = 0; i < monitors.length; i++) {
      var m = monitors[i] || {};
      var st = statusOf(m.status);
      var count = typeof m.event_count === 'number' ? m.event_count : null;
      html += '<button type="button" class="mon-row" data-mon-id="' + escapeHtml(String(m.id)) + '"' +
        ' title="' + escapeHtml(m.name || 'Monitor') + ' \u00B7 ' + escapeHtml(st.label) + '">' +
        '<span class="mon-row-icon">' + icon(typeIcon(m.type), 17) + '</span>' +
        '<span class="mon-row-main">' +
          '<span class="mon-row-title">' + escapeHtml(m.name || 'Untitled monitor') + '</span>' +
          '<span class="mon-row-meta">' +
            '<span class="mon-dot ' + st.cls + '"></span>' +
            '<span>' + escapeHtml(st.label) + '</span>' +
            '<span class="mon-sep">\u00B7</span>' +
            '<span>' + escapeHtml(prettyType(m.type)) + '</span>' +
            '<span class="mon-sep">\u00B7</span>' +
            '<span class="mon-ago" data-mon-at="' + escapeHtml(m.last_event_at || '') + '">' + escapeHtml(agoText(m.last_event_at)) + '</span>' +
          '</span>' +
        '</span>' +
        '<span class="mon-row-right">' +
          (count !== null ? '<span class="mon-row-count">' + count + (count === 1 ? ' run' : ' runs') + '</span>' : '') +
          '<span class="mon-row-chev">' + icon('chevron', 15) + '</span>' +
        '</span>' +
      '</button>';
    }
    els.inner.innerHTML = html;

    Array.prototype.forEach.call(els.inner.querySelectorAll('.mon-row'), function (row) {
      row.addEventListener('click', function () {
        var id = row.getAttribute('data-mon-id');
        if (id !== null) showMonitor(id);
      });
    });
  }

  function renderDetail() {
    if (!els.inner) return;
    var d = state.detail || {};
    var m = d.monitor || {};
    var events = d.events || [];

    setHeader({
      title: m.name || 'Monitor',
      sub: (m.status ? statusOf(m.status).label : '') + (m.type ? ' \u00B7 ' + prettyType(m.type) : ''),
      icon: typeIcon(m.type),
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

    var html = '' +
      '<button type="button" class="mon-back" id="aanya-mon-back2">' + icon('chevronLeft', 14) + 'All monitors</button>' +
      '<div class="mon-card">' +
        '<div class="mon-card-head">' +
          '<span class="mon-row-icon">' + icon(typeIcon(m.type), 19) + '</span>' +
          '<div class="mon-card-titles">' +
            '<h2 class="mon-card-name" title="' + escapeHtml(m.name || 'Monitor') + '">' + escapeHtml(m.name || 'Untitled monitor') + '</h2>' +
            '<div class="mon-card-meta">' +
              '<span class="mon-dot ' + st.cls + '"></span>' +
              '<span>' + escapeHtml(st.label) + '</span>' +
              '<span class="mon-sep">\u00B7</span>' +
              '<span>' + escapeHtml(prettyType(m.type)) + '</span>' +
              (m.created_at ? '<span class="mon-sep">\u00B7</span><span title="' + escapeHtml(absFull(m.created_at)) + '">created ' + escapeHtml(absDate(m.created_at)) + '</span>' : '') +
            '</div>' +
          '</div>' +
        '</div>' +
        '<div class="mon-stat-row">' +
          '<div class="mon-stat"><span class="mon-stat-n">' + events.length + '</span><span class="mon-stat-l">runs</span></div>' +
          '<div class="mon-stat"><span class="mon-stat-n">' + foundRun + '</span><span class="mon-stat-l">found something</span></div>' +
          '<div class="mon-stat"><span class="mon-stat-n" title="' + escapeHtml(absFull(m.last_event_at)) + '">' + escapeHtml(relLong(m.last_event_at) || '\u2014') + '</span><span class="mon-stat-l">last ran</span></div>' +
        '</div>' +
        (m.last_error ? '<div class="mon-note">' + icon('alert', 15) + '<span>' + escapeHtml(m.last_error) + '</span></div>' : '') +
      '</div>';

    html += noticeHtml(d.note, d.degraded);

    if (!events.length) {
      html += stateBlock({
        icon: 'activity',
        title: 'Hasn\u2019t fired yet',
        text: 'This monitor hasn\u2019t reported a run yet. Its results will appear here, newest first, the moment it checks.',
      });
      els.inner.innerHTML = html;
      wireDetailBack();
      return;
    }

    // Newest first, grouped under day headings.
    var sorted = events.slice().sort(function (a, b) {
      return new Date((b && b.at) || 0).getTime() - new Date((a && a.at) || 0).getTime();
    });

    html += '<div class="mon-timeline">';
    var lastDay = null;
    for (var j = 0; j < sorted.length; j++) {
      var ev = sorted[j] || {};
      var dk = dayKey(ev.at);
      if (dk !== lastDay) {
        html += '<div class="mon-day">' + escapeHtml(dayLabel(ev.at)) + '</div>';
        lastDay = dk;
      }
      var isFound = !!ev.found;
      var pill = isFound
        ? '<span class="mon-pill is-found">' + icon('check', 12) + 'Found something</span>'
        : '<span class="mon-pill is-none">' + icon('dot', 12) + 'Nothing new</span>';
      var when = ev.at ? ('<span class="mon-run-ago" data-mon-at="' + escapeHtml(ev.at) + '">' + escapeHtml(relLong(ev.at)) + '</span>' +
        '<span class="mon-run-abs">' + escapeHtml(absDate(ev.at)) + '</span>') : '';
      html += '<article class="mon-run' + (isFound ? ' is-found' : '') + '" title="' + escapeHtml(absFull(ev.at)) + '">' +
        '<span class="mon-run-node" aria-hidden="true"></span>' +
        '<div class="mon-run-body">' +
          '<div class="mon-run-top">' + pill +
            '<span class="mon-run-time">' + when + (j === 0 ? '<span class="mon-run-latest">latest</span>' : '') + '</span>' +
          '</div>' +
          (ev.title ? '<div class="mon-run-title">' + escapeHtml(prettyType(ev.kind)) + ' \u2014 ' + escapeHtml(ev.title) + '</div>' : '') +
          (ev.summary ? '<div class="mon-run-summary">' + escapeHtml(ev.summary) + '</div>' : '') +
        '</div>' +
      '</article>';
    }
    html += '</div>';

    els.inner.innerHTML = html;
    wireDetailBack();
  }

  function wireDetailBack() {
    var b = document.getElementById('aanya-mon-back2');
    if (b) b.addEventListener('click', function () { showList(); });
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
      var monitors = res.monitors;
      state.monitors = monitors;
      state.note = res.note;
      state.degraded = res.degraded;
      state.listStatus = 'ready';
      state.listError = null;
      setNavCount(monitors.length);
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

    return fetchMonitor(id).then(function (payload) {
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
    state.detail = null;
    state.detailStatus = 'idle';
    if (!state.monitors) loadList();
    else { renderList(); loadList({ silent: true }); } // show it now, freshen it up
    scrollTop();
    positionSurface();
  }

  function showMonitor(id) {
    state.monitorId = String(id);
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
    showList();
    startTicker();
    try { els.surface.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    if (els.surface) els.surface.hidden = true;
    setNavActive(false);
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
      var next = el.className.indexOf('mon-ago') >= 0 ? agoText(iso) : relLong(iso);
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

  // Picking a conversation (or starting a new chat / opening Office) must show
  // that surface again — the monitors view sits on top of the chat column.
  function wireDelegation() {
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      var t = e.target;
      if (!t || !t.closest) return;
      if (t.closest('#convo-list .convo-item') || t.closest('#btn-new-chat') || t.closest('#btn-office')) close();
    }, false);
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
        monitorId: state.monitorId, monitors: state.monitors,
        listStatus: state.listStatus, detailStatus: state.detailStatus,
      };
    },
  };
})();
