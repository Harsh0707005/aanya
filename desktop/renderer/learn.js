/* desktop/renderer/learn.js — "Teach aanya" (learn mode) surface.
 *
 * Self-contained like connectors.js / monitors.js: its own sidebar entry, its
 * own surface (styles in learn.css), and it talks only through the preload
 * bridge — window.aanya.learnStart/learnStop/learnStatus/onLearnState for the
 * recording, and window.aanya.apiRequest for /learn/sessions.
 *
 * Shows: a Start teaching control with an optional topic, the live recording
 * state (with permission warnings), and every learned session with its status,
 * summary, the procedures and places it learned, and Delete.
 */
(function () {
  'use strict';

  if (window.AanyaLearn && window.AanyaLearn.__installed) return;

  var SURFACE_ID = 'aanya-learn';
  var NAV_ID = 'aanya-learn-nav';
  var state = { open: false, ready: false, live: null, sessions: [], loading: false, error: '',
    expanded: {}, confirmDelete: null, pollTimer: null };
  var els = {};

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
    nav.className = 'ln-nav';
    nav.id = NAV_ID;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ln-nav-item';
    btn.title = 'Teach aanya by showing her (⌘⇧L)';
    btn.innerHTML = '<span class="ln-nav-dot" aria-hidden="true"></span><span class="ln-nav-label">Teach aanya</span>' +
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
        '<div class="ln-head-titles"><div class="ln-title">Teach aanya</div>' +
        '<div class="ln-sub">Show her how you use a site or an app, and talk her through it. She learns where things are and the steps, and uses them next time you ask.</div></div>' +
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
    s.addEventListener('click', onClick);
    s.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') close();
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
    var warn = (st.warnings || []).map(function (w) { return '<p class="ln-warn">' + esc(w) + '</p>'; }).join('');
    if (busy) {
      var label = st.phase === 'recording' ? 'Recording' : (st.phase === 'starting' ? 'Starting…' : 'Stopping…');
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
      status = '<p class="ln-status">Learning from your last recording' + (st.stage ? ' — ' + esc(st.stage) : '') + '…</p>';
    } else if (st.phase === 'learned') {
      status = '<p class="ln-status ln-ok">Learned: ' + esc(st.title || st.topic || 'your last recording') + '</p>';
    } else if (st.phase === 'failed' && st.error) {
      status = '<p class="ln-status ln-err">' + esc(st.error) + '</p>';
    }
    els.live.innerHTML =
      '<div class="ln-card ln-start">' +
        '<label class="ln-label" for="ln-topic">What will you show her? <span class="ln-opt">(optional)</span></label>' +
        '<div class="ln-start-row"><input id="ln-topic" class="ln-input" type="text" maxlength="200" ' +
          'placeholder="e.g. checking grades and attendance on my university portal" autocomplete="off">' +
          '<button type="button" class="ln-btn ln-btn-go" data-act="start">Start teaching</button></div>' +
        '<p class="ln-hint">Or say "aanya, learn this", or press ⌘⇧L anywhere. A red pill at the top of the screen shows while she is watching.</p>' +
        status + warn +
      '</div>';
  }

  function sessionCard(s) {
    var k = s.knowledge || null;
    var open = !!state.expanded[s.id];
    var pill = '<span class="ln-pill ln-' + esc(s.status) + '">' + esc(s.status === 'learned' ? 'learned' : s.status) + '</span>';
    var sub = [when(s.created_at), s.duration_ms ? fmt(s.duration_ms) : '', s.device || ''].filter(Boolean).join(' · ');
    var body = '';
    if (s.status === 'processing' && s.stage) body += '<p class="ln-muted">' + esc(s.stage) + '…</p>';
    if (s.status === 'failed' && s.error) body += '<p class="ln-err">' + esc(s.error) + '</p>';
    if (s.summary) body += '<p class="ln-summary">' + esc(s.summary) + '</p>';
    if (open && k) {
      (k.procedures || []).forEach(function (p) {
        var steps = (p.steps_text && p.steps_text.length ? p.steps_text : (p.steps || []).map(function (x) {
          return x.tool + ' ' + JSON.stringify(x.arguments);
        }));
        body += '<div class="ln-proc"><div class="ln-proc-title">' + esc(p.title) + '</div>' +
          (p.where ? '<div class="ln-muted">' + esc(p.where) + '</div>' : '') +
          '<ol>' + steps.map(function (t) { return '<li>' + esc(t) + '</li>'; }).join('') + '</ol></div>';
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
    return '<article class="ln-card ln-session">' +
      '<div class="ln-session-head"><div class="ln-session-title">' + esc(s.title || s.topic || 'Untitled session') + '</div>' + pill + '</div>' +
      (sub ? '<div class="ln-muted">' + esc(sub) + '</div>' : '') + body +
      '<div class="ln-actions">' + more + del + '</div></article>';
  }

  function renderList() {
    if (!els.list) return;
    if (state.error && !state.sessions.length) {
      els.list.innerHTML = '<p class="ln-err">' + esc(state.error) + '</p>';
      return;
    }
    if (!state.sessions.length) {
      els.list.innerHTML = state.loading ? '<p class="ln-muted">Loading…</p>'
        : '<p class="ln-muted">Nothing yet. Start teaching and show her something you do often.</p>';
      return;
    }
    els.list.innerHTML = state.sessions.map(sessionCard).join('');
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
    }).catch(function (e) {
      state.error = 'Could not load learned sessions: ' + ((e && e.message) || e);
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
    else if (act === 'stop') { if (window.aanya && window.aanya.learnStop) window.aanya.learnStop().catch(function () {}); }
    else if (act === 'toggle') {
      state.expanded[id] = !state.expanded[id];
      var row = state.sessions.find(function (s) { return s.id === id; });
      if (state.expanded[id] && row && !row.knowledge) loadDetail(id); else renderList();
    } else if (act === 'delete') { state.confirmDelete = id; renderList(); }
    else if (act === 'delete-no') { state.confirmDelete = null; renderList(); }
    else if (act === 'delete-yes') {
      state.confirmDelete = null;
      api('DELETE', '/learn/sessions/' + id).then(loadList).catch(function (err) {
        state.error = 'Delete failed: ' + ((err && err.message) || err); renderList();
      });
    }
  }

  function open() {
    init();
    if (!els.surface) return;
    ['AanyaConnectors', 'AanyaMonitors'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    if (els.navBtn) els.navBtn.classList.add('is-active');
    renderLive();
    loadList();
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    if (els.surface) els.surface.hidden = true;
    if (els.navBtn) els.navBtn.classList.remove('is-active');
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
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
    window.addEventListener('resize', function () { if (state.open) positionSurface(); });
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
