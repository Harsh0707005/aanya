/* desktop/renderer/learn.js — "Teach aanya" (learn mode) surface.
 *
 * Self-contained like connectors.js / monitors.js: its own sidebar entry, its
 * own surface (styles in learn.css), and it talks only through the preload
 * bridge — window.aanya.learnStart/learnStop/learnStatus/onLearnState for the
 * recording, and window.aanya.apiRequest for /learn/sessions.
 *
 * Shows: a Start teaching control with an optional topic, the live recording
 * state (a missing macOS permission is named, with a button that opens its
 * System Settings pane), and every learned session with its status, summary,
 * the procedures and places it learned, and Delete.
 *
 * Plain words by default. Technical detail (raw status/stage, the device, the
 * raw error, a step's tool call) shows only with Settings → Developer mode on.
 *
 * Public surface: window.AanyaLearn = { init, open, close, refresh }. open()
 * closes Monitors / Connectors; their open() closes this one.
 */
(function () {
  'use strict';

  if (window.AanyaLearn && window.AanyaLearn.__installed) return;
  // Loaded without a DOM (scripts/test-viewer.js runs every renderer script in
  // one vm context to catch global-scope clashes): nothing to mount.
  if (typeof document === 'undefined') return;

  var SURFACE_ID = 'aanya-learn';
  var NAV_ID = 'aanya-learn-nav';
  var OPEN_CLASS = 'aanya-ln-open';   // on #app while the surface is up
  var state = { open: false, ready: false, live: null, sessions: [], loading: false, error: '',
    errorDetail: '', expanded: {}, confirmDelete: null, pollTimer: null, ro: null };
  var els = {};

  // Plain words for each macOS permission the recorder can lack. The keys
  // match lib/learn-mode.js PERMISSIONS (which also owns the Settings panes).
  var PERMS = {
    screen_recording: { label: 'Screen Recording', why: 'so she can see your screen' },
    accessibility: { label: 'Accessibility', why: 'so she can see what you click' },
    input_monitoring: { label: 'Input Monitoring', why: 'so she can see what you type' },
    microphone: { label: 'Microphone', why: 'so she can hear you explain' },
  };

  var STATUS_LABEL = { learned: 'Learned', processing: 'Learning\u2026', uploaded: 'Learning\u2026', failed: 'Didn\u2019t work' };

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

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function fmt(ms) {
    var s = Math.max(0, Math.round((ms || 0) / 1000));
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }

  function when(iso) {
    if (!iso) return '';
    try {
      var d = new Date(iso);
      return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ', ' +
        d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
    } catch (e) { return ''; }
  }

  function api(method, path) {
    if (!window.aanya || typeof window.aanya.apiRequest !== 'function') {
      return Promise.reject(new Error('not available'));
    }
    return window.aanya.apiRequest({ method: method, path: path }).then(function (r) { return r && r.data; });
  }

  // ── DOM ───────────────────────────────────────────────────────────────

  function buildNav() {
    if (document.getElementById(NAV_ID)) return;
    var nav = document.createElement('div');
    // Teach aanya is hidden for now, for everyone (remove this line to bring it back).
    nav.className = 'ln-nav';
    nav.hidden = true;
    nav.id = NAV_ID;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ln-nav-item';
    btn.title = 'Teach aanya by showing her (⌘⇧L)';
    btn.innerHTML = '<span class="ln-nav-icon" aria-hidden="true">' + (window.Icons && Icons.teach ? Icons.teach(16) : '') + '</span><span class="ln-nav-label">Teach aanya</span>' +
      '<span class="ln-nav-rec" hidden>REC</span>';
    btn.addEventListener('click', function () { if (state.open) close(); else open(); });
    nav.appendChild(btn);
    var after = document.getElementById('aanya-cx-nav') || document.getElementById('aanya-mon-nav');
    var search = document.querySelector('#sidebar .sidebar-search');
    var sidebar = document.getElementById('sidebar');
    if (after && after.parentNode) after.parentNode.insertBefore(nav, after.nextSibling);
    else if (search && search.parentNode) search.parentNode.insertBefore(nav, search);
    else if (sidebar) sidebar.appendChild(nav);
    els.navBtn = btn;
    els.navRec = btn.querySelector('.ln-nav-rec');
  }

  function buildSurface() {
    if (document.getElementById(SURFACE_ID)) return;
    var s = document.createElement('section');
    s.id = SURFACE_ID;
    s.className = 'ln-surface';
    s.setAttribute('role', 'region');
    s.setAttribute('aria-label', 'Teach aanya');
    s.hidden = true;
    s.innerHTML =
      '<header class="ln-head">' +
        '<button type="button" class="ln-iconbtn ln-sidebar-toggle" id="ln-sidebar" title="Show sidebar" aria-label="Show sidebar">' +
          '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" ' +
          'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg>' +
        '</button>' +
        '<span class="ln-head-mark" aria-hidden="true">' + (window.Icons && Icons.teach ? Icons.teach(17) : '') + '</span>' +
        '<div class="ln-head-titles"><div class="ln-title">Teach aanya</div>' +
        '<div class="ln-sub">Show her how you do something once. She does it next time.</div></div>' +
        '<button type="button" class="ln-iconbtn" id="ln-close" title="Close (Esc)" aria-label="Close">×</button>' +
      '</header>' +
      '<div class="ln-body">' +
        '<div class="ln-live" id="ln-live"></div>' +
        '<h2 class="ln-h2">What aanya has learned</h2>' +
        '<div class="ln-list" id="ln-list"></div>' +
      '</div>';
    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(s);
    els.surface = s;
    els.live = s.querySelector('#ln-live');
    els.list = s.querySelector('#ln-list');
    s.querySelector('#ln-close').addEventListener('click', close);
    s.querySelector('#ln-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
    s.addEventListener('click', onClick);
    s.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && e.target && e.target.id === 'ln-topic') startTeaching();
    });
  }

  function positionSurface() {
    if (!els.surface) return;
    var app = document.getElementById('app');
    var sb = document.getElementById('sidebar');
    var left = 0;
    if (app && sb && !app.classList.contains('sidebar-collapsed')) {
      left = Math.max(0, Math.round(sb.getBoundingClientRect().right - app.getBoundingClientRect().left));
    }
    els.surface.style.setProperty('--ln-left', left + 'px');
  }

  // ── rendering ────────────────────────────────────────────────────────

  function renderLive() {
    var st = state.live || { phase: 'idle' };
    var busy = ['starting', 'recording', 'stopping'].indexOf(st.phase) >= 0;
    if (els.navRec) els.navRec.hidden = st.phase !== 'recording';
    if (!els.live) return;
    // A missing permission is named, with a button to its Settings pane; any
    // other warning the recorder sends is shown as-is.
    var warn = permsHtml(st.missing) +
      ((st.missing && st.missing.length) ? '' : (st.warnings || []).map(function (w) { return '<p class="ln-warn">' + esc(w) + '</p>'; }).join(''));
    if (busy) {
      var label = st.phase === 'recording' ? 'Recording' : (st.phase === 'starting' ? 'Starting…' : 'Stopping…');
      if (st.extend) label = (st.phase === 'recording' ? 'Re-teaching' : label) + ' · adding to an earlier lesson';
      els.live.innerHTML =
        '<div class="ln-card ln-rec">' +
          '<div class="ln-rec-row"><span class="ln-dot" aria-hidden="true"></span>' +
          '<span class="ln-rec-label">' + label + (st.topic ? ' · ' + esc(st.topic) : '') + '</span>' +
          '<span class="ln-rec-time">' + fmt(st.elapsedMs) + '</span>' +
          '<button type="button" class="ln-btn ln-btn-stop" data-act="stop"' + (st.phase !== 'recording' ? ' disabled' : '') + '>Stop</button></div>' +
          '<p class="ln-hint">Do the task as you normally would and say what you are doing — "to see grades, go here". Passwords are never recorded.</p>' +
          warn +
        '</div>';
      return;
    }
    var status = '';
    if (st.phase === 'uploading' || st.phase === 'processing') {
      status = '<p class="ln-status">Learning from your last recording' + (devMode() && st.stage ? ' — ' + esc(st.stage) : '') + '…</p>';
    } else if (st.phase === 'learned') {
      status = '<p class="ln-status ln-ok">Learned: ' + esc(st.title || st.topic || 'your last recording') + '</p>';
    } else if (st.phase === 'failed' && st.error) {
      status = '<p class="ln-status ln-err">' + esc(st.error) + '</p>' +
        (devMode() && st.errorDetail ? '<p class="ln-dev">' + esc(st.errorDetail) + '</p>' : '');
    }
    els.live.innerHTML =
      '<div class="ln-card ln-start">' +
        '<label class="ln-label" for="ln-topic">What will you show her? <span class="ln-opt">(optional)</span></label>' +
        '<div class="ln-start-row"><input id="ln-topic" class="ln-input" type="text" maxlength="200" ' +
          'placeholder="e.g. checking grades and attendance on my university portal" autocomplete="off">' +
          '<button type="button" class="ln-btn ln-btn-go" data-act="start">Start teaching</button></div>' +
        '<p class="ln-hint">Or say "aanya, learn this", or press ⌘⇧L. A red pill at the top of the screen shows while she is watching, and its Stop button ends it.</p>' +
        status + warn +
      '</div>';
  }

  function permsHtml(keys) {
    if (!keys || !keys.length) return '';
    var known = keys.filter(function (k) { return PERMS[k]; });
    if (!known.length) return '';
    var rows = known.map(function (k) {
      return '<li class="ln-perm"><span class="ln-perm-text"><strong>' + esc(PERMS[k].label) + '</strong> \u2014 ' +
        esc(PERMS[k].why) + '</span>' +
        '<button type="button" class="ln-btn ln-btn-small" data-act="perm" data-key="' + esc(k) + '">Open System Settings</button></li>';
    }).join('');
    return '<div class="ln-warn ln-perms"><p class="ln-perms-lead">aanya needs your permission on this Mac. In System Settings, turn on <strong>aanya</strong> under ' +
      (known.length === 1 ? 'this' : 'each of these') + ', then try again:</p>' +
      '<ul>' + rows + '</ul></div>';
  }

  function statusLabel(s) {
    if (devMode()) return String(s || '');
    return STATUS_LABEL[s] || 'Learning\u2026';
  }

  function sessionCard(s) {
    var k = s.knowledge || null;
    var open = !!state.expanded[s.id];
    var dm = devMode();
    var pill = '<span class="ln-pill ln-' + esc(s.status) + '">' + esc(statusLabel(s.status)) + '</span>';
    var sub = [when(s.created_at), s.duration_ms ? fmt(s.duration_ms) : '', dm ? (s.device || '') : ''].filter(Boolean).join(' · ');
    var body = '';
    if (dm && s.status === 'processing' && s.stage) body += '<p class="ln-muted">' + esc(s.stage) + '…</p>';
    if (s.status === 'failed') {
      body += '<p class="ln-err">aanya couldn\u2019t learn from this one. Try showing her again.</p>';
      if (dm && s.error) body += '<p class="ln-dev">' + esc(s.error) + '</p>';
    }
    if (s.summary) body += '<p class="ln-summary">' + esc(s.summary) + '</p>';
    if (open && k) {
      (k.procedures || []).forEach(function (p) {
        var steps = (p.steps_text && p.steps_text.length) ? p.steps_text : [];
        // A step with no written form is a raw tool call — only useful to a developer.
        if (!steps.length && dm) {
          steps = (p.steps || []).map(function (x) { return x.tool + ' ' + JSON.stringify(x.arguments); });
        }
        body += '<div class="ln-proc"><div class="ln-proc-title">' + esc(p.title) + '</div>' +
          (p.where ? '<div class="ln-muted">' + esc(p.where) + '</div>' : '') +
          (steps.length ? '<ol>' + steps.map(function (t) { return '<li>' + esc(t) + '</li>'; }).join('') + '</ol>' : '') +
          '</div>';
      });
      (k.sites || []).forEach(function (site) {
        body += '<div class="ln-places"><div class="ln-proc-title">' + esc(site.host) + '</div><ul>' +
          site.landmarks.map(function (l) { return '<li>' + esc(l.note) + '</li>'; }).join('') + '</ul></div>';
      });
      (k.apps || []).forEach(function (a) {
        body += '<div class="ln-places"><div class="ln-proc-title">' + esc(a.app) + '</div><ul>' +
          a.notes.map(function (l) { return '<li>' + esc(l.note) + '</li>'; }).join('') + '</ul></div>';
      });
      if ((k.facts || []).length) {
        body += '<div class="ln-places"><div class="ln-proc-title">Facts</div><ul>' +
          k.facts.map(function (f) { return '<li>' + esc(f) + '</li>'; }).join('') + '</ul></div>';
      }
    }
    var del = state.confirmDelete === s.id
      ? '<button type="button" class="ln-btn ln-btn-danger" data-act="delete-yes" data-id="' + s.id + '">Delete and forget</button>' +
        '<button type="button" class="ln-btn" data-act="delete-no">Cancel</button>'
      : '<button type="button" class="ln-linkbtn" data-act="delete" data-id="' + s.id + '">Delete</button>';
    var more = s.status === 'learned'
      ? '<button type="button" class="ln-linkbtn" data-act="toggle" data-id="' + s.id + '">' + (open ? 'Hide details' : 'Show what she learned') + '</button>'
      : '';
    // Re-teach: record more and merge it into THIS session (newest wins on
    // overlap). Disabled while any recording is in flight.
    var recBusy = state.live && ['starting', 'recording', 'stopping', 'uploading'].indexOf(state.live.phase) >= 0;
    var extend = s.status === 'learned'
      ? '<button type="button" class="ln-linkbtn" data-act="extend" data-id="' + s.id + '"' + (recBusy ? ' disabled' : '') +
        ' title="Show her more and fold it into this lesson">Re-teach / add to this</button>'
      : '';
    return '<article class="ln-card ln-session">' +
      '<div class="ln-session-head"><div class="ln-session-title">' + esc(s.title || s.topic || 'Untitled session') + '</div>' + pill + '</div>' +
      (sub ? '<div class="ln-muted">' + esc(sub) + '</div>' : '') + body +
      '<div class="ln-actions">' + more + extend + del + '</div></article>';
  }

  function renderList() {
    if (!els.list) return;
    var errBlock = state.error
      ? '<div class="ln-errrow"><p class="ln-err">' + esc(state.error) + '</p>' +
          '<button type="button" class="ln-linkbtn" data-act="retry">Try again</button></div>' +
          (devMode() && state.errorDetail ? '<p class="ln-dev">' + esc(state.errorDetail) + '</p>' : '')
      : '';
    if (state.error && !state.sessions.length) {
      els.list.innerHTML = errBlock;
      return;
    }
    if (!state.sessions.length) {
      els.list.innerHTML = state.loading ? '<p class="ln-muted">Loading…</p>'
        : '<p class="ln-muted">Nothing yet. Start teaching and show her something you do often.</p>';
      return;
    }
    els.list.innerHTML = errBlock + state.sessions.map(sessionCard).join('');
  }

  // ── data ─────────────────────────────────────────────────────────────

  function loadList() {
    state.loading = true;
    renderList();
    return api('GET', '/learn/sessions').then(function (data) {
      var rows = (data && data.sessions) || [];
      // Fetch full knowledge for learned sessions that are expanded.
      state.sessions = rows.map(function (r) {
        var prev = state.sessions.find(function (x) { return x.id === r.id; });
        if (prev && prev.knowledge && prev.status === r.status) r.knowledge = prev.knowledge;
        return r;
      });
      state.error = '';
      state.errorDetail = '';
    }).catch(function (e) {
      state.error = 'Couldn\u2019t load what aanya has learned.';
      state.errorDetail = String((e && e.message) || e || '');
    }).then(function () {
      state.loading = false;
      renderList();
      schedulePoll();
    });
  }

  function loadDetail(id) {
    return api('GET', '/learn/sessions/' + id).then(function (row) {
      state.sessions = state.sessions.map(function (s) { return s.id === id ? row : s; });
      renderList();
    }).catch(function () { /* keep the summary */ });
  }

  function schedulePoll() {
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
    var busy = state.sessions.some(function (s) { return s.status === 'processing' || s.status === 'uploaded'; });
    if (state.open && busy) state.pollTimer = setTimeout(loadList, 3000);
  }

  // ── actions ──────────────────────────────────────────────────────────

  function startTeaching() {
    var input = document.getElementById('ln-topic');
    var topic = input ? input.value.trim() : '';
    if (window.aanya && window.aanya.learnStart) window.aanya.learnStart({ topic: topic }).catch(function () {});
  }

  function onClick(e) {
    var t = e.target.closest ? e.target.closest('[data-act]') : null;
    if (!t) return;
    var act = t.getAttribute('data-act');
    var id = Number(t.getAttribute('data-id'));
    if (act === 'start') startTeaching();
    else if (act === 'retry') loadList();
    else if (act === 'perm') {
      // learn:start {openSettings} — lib/learn-window.js opens that privacy pane.
      var key = t.getAttribute('data-key');
      if (window.aanya && window.aanya.learnStart) window.aanya.learnStart({ openSettings: key }).catch(function () {});
    }
    else if (act === 'stop') { if (window.aanya && window.aanya.learnStop) window.aanya.learnStop().catch(function () {}); }
    else if (act === 'extend') {
      var row = state.sessions.find(function (x) { return x.id === id; });
      var topic = row ? (row.title || row.topic || '') : '';
      if (window.aanya && window.aanya.learnStart) window.aanya.learnStart({ topic: topic, extend: id }).catch(function () {});
    }
    else if (act === 'toggle') {
      state.expanded[id] = !state.expanded[id];
      var row = state.sessions.find(function (s) { return s.id === id; });
      if (state.expanded[id] && row && !row.knowledge) loadDetail(id); else renderList();
    } else if (act === 'delete') { state.confirmDelete = id; renderList(); }
    else if (act === 'delete-no') { state.confirmDelete = null; renderList(); }
    else if (act === 'delete-yes') {
      state.confirmDelete = null;
      api('DELETE', '/learn/sessions/' + id).then(loadList).catch(function (err) {
        state.error = 'Couldn\u2019t delete that. Please try again.';
        state.errorDetail = String((err && err.message) || err || '');
        renderList();
      });
    }
  }

  function open() {
    init();
    if (!els.surface) return;
    ['AanyaConnectors', 'AanyaMonitors', 'AanyaMemory', 'AanyaListen'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    if (els.navBtn) els.navBtn.classList.add('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.add(OPEN_CLASS);
    watchDevMode(rerender);
    renderLive();
    loadList();
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    if (els.surface) els.surface.hidden = true;
    if (els.navBtn) els.navBtn.classList.remove('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.remove(OPEN_CLASS);
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
  }

  function rerender() {
    if (!state.ready) return;
    var typing = document.activeElement && document.activeElement.id === 'ln-topic';
    if (!typing) renderLive();
    renderList();
  }

  // ── wiring (same shape as monitors.js / connectors.js) ───────────────

  // True if any node on the event's ORIGINAL propagation path matches `sel` —
  // app.js re-renders the conversation list inside the same click, so a
  // closest() walk from the (by then detached) target would miss it.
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

  function wire() {
    // Picking a conversation, New chat or Office shows that surface again.
    // Capture phase: app.js's row handler tears the list down mid-click.
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (pathMatches(e, DISMISS_IGNORE)) return;
      if (!pathMatches(e, DISMISS_ON)) return;
      close();
    }, true);
    document.addEventListener('keydown', function (e) {
      if (!state.open || e.key !== 'Escape') return;
      if (document.querySelector('.modal-backdrop.open, .ctx-menu.show, .theme-menu.show')) return;
      e.preventDefault();
      if (state.confirmDelete !== null) { state.confirmDelete = null; renderList(); return; }
      close();
    }, true);
    // Follow the sidebar as it opens, closes or is dragged wider.
    var sb = document.getElementById('sidebar');
    var app = document.getElementById('app');
    if (typeof ResizeObserver === 'function') {
      state.ro = new ResizeObserver(function () { if (state.open) positionSurface(); });
      if (sb) state.ro.observe(sb);
      if (app) state.ro.observe(app);
    }
    if (app && typeof MutationObserver === 'function') {
      new MutationObserver(function () {
        if (!state.open) return;
        if (app.hidden) { close(); return; }
        positionSurface();
      }).observe(app, { attributes: true, attributeFilter: ['class', 'hidden'] });
    }
    window.addEventListener('resize', function () { if (state.open) positionSurface(); });
  }

  function onLiveState(st) {
    var prev = state.live && state.live.phase;
    state.live = st;
    // Re-render the live card unless the user is typing a topic in it.
    var typing = document.activeElement && document.activeElement.id === 'ln-topic';
    if (!typing || (st && st.phase !== 'idle' && st.phase !== 'learned' && st.phase !== 'failed')) renderLive();
    else if (els.navRec) els.navRec.hidden = st.phase !== 'recording';
    if (state.open && st && prev !== st.phase && ['processing', 'learned', 'failed'].indexOf(st.phase) >= 0) loadList();
  }

  function init() {
    if (state.ready) return true;
    if (!document.getElementById('app') || !document.getElementById('sidebar')) return false;
    buildNav();
    buildSurface();
    if (!els.surface) return false;
    state.ready = true;
    wire();
    watchDevMode(rerender);
    if (window.aanya && window.aanya.onLearnState) window.aanya.onLearnState(onLiveState);
    if (window.aanya && window.aanya.learnStatus) {
      window.aanya.learnStatus().then(onLiveState).catch(function () {});
    }
    // connectors.js may add its entry after us; keep ours directly beneath it.
    setTimeout(function () {
      var cx = document.getElementById('aanya-cx-nav');
      var mine = document.getElementById(NAV_ID);
      if (cx && mine && cx.nextSibling !== mine) cx.parentNode.insertBefore(mine, cx.nextSibling);
    }, 500);
    return true;
  }

  window.AanyaLearn = { __installed: true, init: init, open: open, close: close, refresh: loadList };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
