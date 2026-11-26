/* desktop/renderer/listen.js — the "Listen" surface.
 *
 * aanya hears a meeting, a call or any conversation on this computer while it
 * is switched on here (or by asking her, or with ⌘⇧Y), and keeps what was
 * said: a transcript, notes, and the recording.
 *
 * Self-contained like learn.js / memory.js: its own sidebar entry and surface
 * (shared styles from learn.css, its own in listen.css). It talks only through
 * the preload bridge: window.aanya.listenStart / listenStop / listenStatus /
 * onListenState for the recorder, window.aanya.apiRequest for
 * /listen/sessions, and aanya-media://listen/<id> to play a recording.
 *
 * Public surface: window.AanyaListen = { init, open, close, refresh }.
 */
(function () {
  'use strict';

  if (window.AanyaListen && window.AanyaListen.__installed) return;
  if (typeof document === 'undefined') return;

  var SURFACE_ID = 'aanya-listen';
  var NAV_ID = 'aanya-listen-nav';
  var OPEN_CLASS = 'aanya-ls-open';
  var LIVE = ['starting', 'listening', 'stopping'];
  var state = { open: false, ready: false, live: null, sessions: [], details: {}, loading: false, error: '',
    expanded: {}, showAll: {}, confirmDelete: null, renaming: null, pollTimer: null, liveTimer: null,
    liveLines: [], liveFor: null, filter: { preset: 'all', from: '', to: '', q: '' }, qTimer: null };
  var els = {};

  var STATUS_LABEL = { listening: 'Listening', processing: 'Writing notes…', failed: 'Didn’t work' };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function clock(ms) {
    var s = Math.max(0, Math.floor((ms || 0) / 1000));
    var h = Math.floor(s / 3600); var m = Math.floor((s % 3600) / 60);
    return (h ? h + ':' + String(m).padStart(2, '0') : String(m)) + ':' + String(s % 60).padStart(2, '0');
  }

  function long(ms) {
    var m = Math.round((ms || 0) / 60000);
    if (m < 1) return 'under a minute';
    if (m < 60) return m + ' min';
    return Math.floor(m / 60) + ' h ' + (m % 60) + ' min';
  }

  function when(iso) {
    if (!iso) return '';
    try {
      var d = new Date(iso);
      return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }) + ', ' +
        d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
    } catch (e) { return ''; }
  }

  function api(method, path, body, query) {
    if (!window.aanya || typeof window.aanya.apiRequest !== 'function') return Promise.reject(new Error('not available'));
    var req = { method: method, path: path };
    if (body) req.body = body;
    if (query && Object.keys(query).length) req.query = query;
    return window.aanya.apiRequest(req).then(function (r) { return r && r.data; });
  }

  // ── DOM ───────────────────────────────────────────────────────────────

  function buildNav() {
    if (document.getElementById(NAV_ID)) return;
    var nav = document.createElement('div');
    nav.className = 'ln-nav';
    nav.id = 'aanya-listen-nav';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ln-nav-item';
    btn.title = 'Let aanya listen to a meeting or conversation (⌘⇧Y)';
    btn.innerHTML = '<span class="ln-nav-icon" aria-hidden="true">' + (window.Icons && Icons.listen ? Icons.listen(16) : '') + '</span><span class="ln-nav-label">Listen</span>' +
      '<span class="ln-nav-rec" hidden>ON</span>';
    btn.addEventListener('click', function () { if (state.open) close(); else open(); });
    nav.appendChild(btn);
    placeNav(nav);
    els.navBtn = btn;
    els.navRec = btn.querySelector('.ln-nav-rec');
  }

  function placeNav(nav) {
    var after = document.getElementById('aanya-mem-nav') || document.getElementById('aanya-cx-nav') ||
      document.getElementById('aanya-mon-nav');
    var search = document.querySelector('#sidebar .sidebar-search');
    var sidebar = document.getElementById('sidebar');
    if (after && after.parentNode) after.parentNode.insertBefore(nav, after.nextSibling);
    else if (search && search.parentNode) search.parentNode.insertBefore(nav, search);
    else if (sidebar) sidebar.appendChild(nav);
  }

  function buildSurface() {
    if (document.getElementById(SURFACE_ID)) return;
    var s = document.createElement('section');
    s.id = SURFACE_ID;
    s.className = 'ls-surface';
    s.setAttribute('role', 'region');
    s.setAttribute('aria-label', 'Listen');
    s.hidden = true;
    s.innerHTML =
      '<header class="ln-head">' +
        '<button type="button" class="ln-iconbtn ln-sidebar-toggle" id="ls-sidebar" title="Show sidebar" aria-label="Show sidebar">' +
          '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" ' +
          'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg>' +
        '</button>' +
        '<span class="ln-head-mark" aria-hidden="true">' + (window.Icons && Icons.listen ? Icons.listen(17) : '') + '</span>' +
        '<div class="ln-head-titles"><div class="ln-title">Listen</div>' +
        '<div class="ln-sub">She hears a meeting or call, keeps the notes, and answers questions about it.</div></div>' +
        '<button type="button" class="ln-iconbtn" id="ls-close" title="Close (Esc)" aria-label="Close">×</button>' +
      '</header>' +
      '<div class="ln-body">' +
        '<div class="ls-live" id="ls-live"></div>' +
        '<h2 class="ln-h2">Conversations</h2>' +
        '<div class="ls-filter" id="ls-filter">' +
          '<div class="ls-chips" role="group" aria-label="When">' +
            ['all:All', 'today:Today', 'yesterday:Yesterday', 'week:This week', 'month:This month'].map(function (c) {
              var kv = c.split(':');
              return '<button type="button" class="ls-chip" data-act="preset" data-preset="' + kv[0] + '">' + kv[1] + '</button>';
            }).join('') +
          '</div>' +
          '<label class="ls-date">From <input type="date" id="ls-from" class="ln-input"></label>' +
          '<label class="ls-date">To <input type="date" id="ls-to" class="ln-input"></label>' +
          '<input type="search" id="ls-q" class="ln-input ls-q" placeholder="Search what was said" autocomplete="off">' +
        '</div>' +
        '<div class="ln-muted ls-count" id="ls-count"></div>' +
        '<div class="ln-list" id="ls-list"></div>' +
      '</div>';
    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(s);
    els.surface = s;
    els.live = s.querySelector('#ls-live');
    els.list = s.querySelector('#ls-list');
    els.count = s.querySelector('#ls-count');
    els.from = s.querySelector('#ls-from');
    els.to = s.querySelector('#ls-to');
    els.q = s.querySelector('#ls-q');
    els.chips = Array.prototype.slice.call(s.querySelectorAll('.ls-chip'));
    var onDate = function () {
      state.filter.from = els.from.value; state.filter.to = els.to.value;
      state.filter.preset = (els.from.value || els.to.value) ? 'custom' : 'all';
      syncFilter(); loadList();
    };
    els.from.addEventListener('change', onDate);
    els.to.addEventListener('change', onDate);
    els.q.addEventListener('input', function () {
      state.filter.q = els.q.value.trim();
      if (state.qTimer) clearTimeout(state.qTimer);
      state.qTimer = setTimeout(loadList, 300);
    });
    syncFilter();
    s.querySelector('#ls-close').addEventListener('click', close);
    s.querySelector('#ls-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
    s.addEventListener('click', onClick);
    s.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' || !e.target) return;
      if (e.target.id === 'ls-title') startListening();
      else if (e.target.classList && e.target.classList.contains('ls-rename-input')) saveRename(Number(e.target.getAttribute('data-id')));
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

  // ── the date filter ──────────────────────────────────────────────────

  function ymd(d) {
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
  }

  // A preset as a pair of days (inclusive), in this computer's own time zone.
  function presetRange(preset, now) {
    var today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    var day = function (offset) { var d = new Date(today); d.setDate(d.getDate() + offset); return d; };
    if (preset === 'today') return [ymd(today), ymd(today)];
    if (preset === 'yesterday') return [ymd(day(-1)), ymd(day(-1))];
    if (preset === 'week') return [ymd(day(-((today.getDay() + 6) % 7))), ymd(today)];   // Monday to today
    if (preset === 'month') return [ymd(new Date(today.getFullYear(), today.getMonth(), 1)), ymd(today)];
    return ['', ''];
  }

  // The days as the instants the server filters on: [start of From, end of To).
  function rangeQuery(f) {
    var q = {};
    var at = function (v, plus) {
      var p = v.split('-');
      return new Date(Number(p[0]), Number(p[1]) - 1, Number(p[2]) + plus).toISOString();
    };
    if (f.from) q.since = at(f.from, 0);
    if (f.to) q.until = at(f.to, 1);
    if (f.q) q.q = f.q;
    return q;
  }

  function syncFilter() {
    if (!els.chips) return;
    els.chips.forEach(function (c) { c.classList.toggle('is-on', c.getAttribute('data-preset') === state.filter.preset); });
    if (els.from.value !== state.filter.from) els.from.value = state.filter.from;
    if (els.to.value !== state.filter.to) els.to.value = state.filter.to;
  }

  function filtered() { return !!(state.filter.from || state.filter.to || state.filter.q); }

  function dayLabel(iso) {
    var d = new Date(iso);
    var today = new Date();
    var that = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    var diff = Math.round((new Date(today.getFullYear(), today.getMonth(), today.getDate()) - that) / 86400000);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Yesterday';
    var opts = { weekday: 'long', month: 'long', day: 'numeric' };
    if (d.getFullYear() !== today.getFullYear()) opts.year = 'numeric';
    return d.toLocaleDateString(undefined, opts);
  }

  function clockTime(iso) {
    try { return new Date(iso).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }); } catch (e) { return ''; }
  }

  // "10:30 – 11:01 · 31 min": when it happened, from the start and how long it ran.
  function span(x) {
    if (!x.started_at) return '';
    var start = clockTime(x.started_at);
    var end = '';
    if (x.status !== 'listening' && x.duration_ms) end = clockTime(new Date(new Date(x.started_at).getTime() + x.duration_ms).toISOString());
    return start + (end && end !== start ? ' – ' + end : '') + (x.duration_ms ? ' · ' + long(x.duration_ms) : '');
  }

  // ── rendering ────────────────────────────────────────────────────────

  function linesHtml(lines, limit) {
    var rows = lines || [];
    if (limit && rows.length > limit) rows = rows.slice(rows.length - limit);
    return rows.map(function (ln) {
      var who = ln.who ? '<span class="ls-who ls-who-' + (ln.who === 'You' ? 'you' : 'others') + '">' + esc(ln.who) + '</span>' : '';
      return '<div class="ls-line"><span class="ls-time">' + clock(ln.start_ms) + '</span>' + who +
        '<span class="ls-text">' + esc(ln.text) + '</span></div>';
    }).join('');
  }

  function notesHtml(notes) {
    return (notes || []).map(function (n) {
      var btn = n.key === 'screen_recording'
        ? ' <button type="button" class="ln-btn ln-btn-small" data-act="perm" data-pane="screen">Open System Settings</button>'
        : (n.key === 'microphone' ? ' <button type="button" class="ln-btn ln-btn-small" data-act="perm" data-pane="microphone">Open System Settings</button>' : '');
      return '<div class="ln-warn ls-note"><span>' + esc(n.text) + '</span>' + btn + '</div>';
    }).join('');
  }

  function meter(level) {
    var lv = level || {};
    var loud = Math.min(1, Math.max(lv.mic || 0, lv.system || 0) / 0.08);
    // The width is set from script after insertion: the page's CSP refuses inline styles.
    return '<span class="ls-meter" aria-hidden="true"><i data-w="' + Math.round(loud * 100) + '"></i></span>';
  }

  function renderLive() {
    var st = state.live || { phase: 'idle' };
    var live = LIVE.indexOf(st.phase) >= 0;
    if (els.navRec) els.navRec.hidden = st.phase !== 'listening';
    if (!els.live) return;
    if (live) {
      var label = st.phase === 'listening' ? 'Listening' : (st.phase === 'starting' ? 'Starting…' : 'Stopping…');
      var hearing = st.phase !== 'listening' ? '' : (st.mic && st.system ? 'your microphone and this computer’s sound'
        : (st.mic ? 'your microphone only' : 'this computer’s sound only'));
      var transcript = state.liveLines.length
        ? '<div class="ls-transcript ls-transcript-live" id="ls-live-lines">' + linesHtml(state.liveLines, 40) + '</div>'
        : '<p class="ln-hint">What is said appears here about a minute after it is spoken.</p>';
      els.live.innerHTML =
        '<div class="ln-card ln-rec">' +
          '<div class="ln-rec-row"><span class="ln-dot" aria-hidden="true"></span>' +
          '<span class="ln-rec-label">' + label + (st.title ? ' · ' + esc(st.title) : '') + '</span>' +
          meter(st.level) +
          '<span class="ln-rec-time">' + clock(st.elapsedMs) + '</span>' +
          '<button type="button" class="ln-btn ln-btn-stop" data-act="stop"' + (st.phase !== 'listening' ? ' disabled' : '') + '>Stop</button></div>' +
          (hearing ? '<p class="ln-hint">Hearing ' + hearing + '. You can ask aanya about it while it is still going.</p>' : '') +
          notesHtml(st.notes) + transcript +
        '</div>';
      var bar = els.live.querySelector('.ls-meter i');
      if (bar) bar.style.width = bar.getAttribute('data-w') + '%';
      var box = document.getElementById('ls-live-lines');
      if (box) box.scrollTop = box.scrollHeight;
      return;
    }
    var status = '';
    if (st.phase === 'finishing') status = '<p class="ln-status">Writing the notes for your last conversation…</p>';
    else if (st.phase === 'ready') status = '<p class="ln-status ln-ok">Notes ready: ' + esc(st.resultTitle || 'your last conversation') + '</p>';
    else if (st.phase === 'failed' && st.error) status = '<p class="ln-status ln-err">' + esc(st.error) + '</p>';
    var stopped = st.stopReason === 'quiet' ? '<p class="ln-hint">It stopped by itself because nothing was heard for a while.</p>'
      : (st.stopReason === 'limit' ? '<p class="ln-hint">It stopped by itself after reaching the longest time it listens in one go.</p>' : '');
    els.live.innerHTML =
      '<div class="ln-card ln-start">' +
        '<label class="ln-label" for="ls-title">What is this conversation? <span class="ln-opt">(optional)</span></label>' +
        '<div class="ln-start-row"><input id="ls-title" class="ln-input" type="text" maxlength="200" ' +
          'placeholder="e.g. weekly sync with the design team" autocomplete="off">' +
          '<button type="button" class="ln-btn ln-btn-go" data-act="start">Start listening</button></div>' +
        '<p class="ln-hint">You can also press ⌘⇧Y. A red pill at the top of the screen stays for as long as she listens, and its Stop button ends it. ' +
        'She hears your microphone and whatever this computer plays. Let the people you are talking to know that notes are being taken.</p>' +
        status + (st.phase === 'failed' ? notesHtml(st.notes) : '') + stopped +
      '</div>';
  }

  function listBlock(title, items) {
    if (!items || !items.length) return '';
    return '<div class="ln-places"><div class="ln-proc-title">' + title + '</div><ul>' +
      items.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul></div>';
  }

  function sessionCard(s) {
    var open = !!state.expanded[s.id];
    var d = state.details[s.id];
    var n = s.notes || {};
    var label = STATUS_LABEL[s.status];
    var pill = label ? '<span class="ln-pill ln-' + (s.status === 'listening' ? 'processing' : esc(s.status)) + '">' + esc(label) + '</span>' : '';
    var sub = span(s);
    var people = (s.people || []).slice(0, 6);
    var extra = (s.people || []).length - people.length;
    var withLine = people.length
      ? '<div class="ls-with"><span class="ls-with-label">With</span> ' + esc(people.join(', ')) + (extra > 0 ? ' and ' + extra + ' more' : '') + '</div>' : '';
    var kind = s.kind && s.kind !== 'other' ? '<span class="ls-kind">' + esc(s.kind) + '</span>' : '';
    var title = state.renaming === s.id
      ? '<input class="ln-input ls-rename-input" data-id="' + s.id + '" type="text" maxlength="200" value="' + esc(s.title || '') + '">' +
        '<button type="button" class="ln-btn ln-btn-small" data-act="rename-save" data-id="' + s.id + '">Save</button>' +
        '<button type="button" class="ln-btn ln-btn-small" data-act="rename-cancel">Cancel</button>'
      : '<div class="ln-session-title">' + esc(s.title || (s.status === 'listening' ? 'Listening now' : 'Untitled conversation')) + '</div>' + pill;
    var body = '';
    if (s.status === 'failed') body += '<p class="ln-err">' + esc(s.error || 'The notes could not be written.') + '</p>';
    if (s.summary) body += '<p class="ln-summary">' + esc(s.summary) + '</p>';
    if (open) {
      body += listBlock('Decisions', n.decisions);
      if ((n.action_items || []).length) {
        body += '<div class="ln-places"><div class="ln-proc-title">Action items</div><ul>' + n.action_items.map(function (it) {
          var tail = [it.owner, it.due].filter(Boolean).join(', ');
          return '<li>' + esc(it.text) + (tail ? ' <span class="ln-muted ls-inline">(' + esc(tail) + ')</span>' : '') + '</li>';
        }).join('') + '</ul></div>';
      }
      body += listBlock('Open questions', n.open_questions);
      if (s.has_audio) {
        body += '<div class="ln-places"><div class="ln-proc-title">Recording</div>' +
          '<audio class="ls-audio" controls preload="none" src="aanya-media://listen/' + s.id + '"></audio></div>';
      }
      if (d && d.lines && d.lines.length) {
        var all = !!state.showAll[s.id];
        var shown = all ? d.lines : d.lines.slice(0, 30);
        body += '<div class="ln-places"><div class="ln-proc-title">Transcript</div><div class="ls-transcript">' +
          linesHtml(shown) + '</div>' +
          (d.lines.length > shown.length
            ? '<button type="button" class="ln-linkbtn" data-act="show-all" data-id="' + s.id + '">Show all ' + d.lines.length + ' lines</button>' : '') +
          '</div>';
      } else if (!d) {
        body += '<p class="ln-muted">Loading…</p>';
      }
    }
    var acts = [];
    if (s.status === 'ready' || s.status === 'listening') {
      acts.push('<button type="button" class="ln-btn ln-btn-small ln-btn-go" data-act="ask" data-id="' + s.id + '">Ask aanya about this</button>');
    }
    if (s.status === 'ready' || s.status === 'listening') {
      acts.push('<button type="button" class="ln-linkbtn" data-act="toggle" data-id="' + s.id + '">' + (open ? 'Hide details' : 'Notes and transcript') + '</button>');
    }
    if (s.status === 'failed') acts.push('<button type="button" class="ln-linkbtn" data-act="retry-one" data-id="' + s.id + '">Try again</button>');
    if (s.status !== 'listening') {
      if (state.renaming !== s.id) acts.push('<button type="button" class="ln-linkbtn" data-act="rename" data-id="' + s.id + '">Rename</button>');
      acts.push(state.confirmDelete === s.id
        ? '<button type="button" class="ln-btn ln-btn-small ln-btn-danger" data-act="delete-yes" data-id="' + s.id + '">Delete with its recording</button>' +
          '<button type="button" class="ln-btn ln-btn-small" data-act="delete-no">Cancel</button>'
        : '<button type="button" class="ln-linkbtn" data-act="delete" data-id="' + s.id + '">Delete</button>');
    }
    return '<article class="ln-card ln-session">' +
      '<div class="ln-session-head">' + title + '</div>' +
      (sub ? '<div class="ln-muted ls-when"><span>' + esc(sub) + '</span>' + kind + '</div>' : '') + withLine + body +
      '<div class="ln-actions">' + acts.join('') + '</div></article>';
  }

  function renderList() {
    if (!els.list) return;
    // Do not redraw under a playing recording or a name being typed.
    var playing = els.list.querySelector('audio.ls-audio');
    if (playing && !playing.paused) return;
    var a = document.activeElement;
    if (a && a.classList && a.classList.contains('ls-rename-input') && state.renaming !== null && !renderList.force) return;
    renderList.force = false;
    var err = state.error ? '<div class="ln-errrow"><p class="ln-err">' + esc(state.error) + '</p>' +
      '<button type="button" class="ln-linkbtn" data-act="retry">Try again</button></div>' : '';
    if (els.count) {
      var n = state.sessions.length;
      var total = state.sessions.reduce(function (a, x) { return a + (x.duration_ms || 0); }, 0);
      els.count.textContent = !n ? '' : n + (n === 1 ? ' conversation' : ' conversations') + (total >= 60000 ? ' · ' + long(total) + ' in all' : '');
    }
    if (!state.sessions.length) {
      els.list.innerHTML = err || (state.loading ? '<p class="ln-muted">Loading…</p>'
        : (filtered() ? '<p class="ln-muted">No conversation matches. <button type="button" class="ln-linkbtn" data-act="preset" data-preset="all">Show all</button></p>'
          : '<p class="ln-muted">Nothing yet. Start listening the next time you are in a meeting or on a call.</p>'));
      return;
    }
    // Grouped under the day each one happened.
    var html = '';
    var lastDay = null;
    state.sessions.forEach(function (x) {
      var label = x.started_at ? dayLabel(x.started_at) : '';
      if (label !== lastDay) { html += '<div class="ls-day">' + esc(label) + '</div>'; lastDay = label; }
      html += sessionCard(x);
    });
    els.list.innerHTML = err + html;
    var input = els.list.querySelector('.ls-rename-input');
    if (input && document.activeElement !== input) { input.focus(); input.select(); }
  }

  // ── data ─────────────────────────────────────────────────────────────

  function loadList() {
    state.loading = true;
    var want = JSON.stringify(state.filter);
    return api('GET', '/listen/sessions', null, rangeQuery(state.filter)).then(function (data) {
      if (want !== JSON.stringify(state.filter)) return;   // the filter changed while this was loading
      state.sessions = (data && data.sessions) || [];
      state.error = '';
    }).catch(function () {
      state.error = 'Couldn’t load your conversations.';
    }).then(function () {
      state.loading = false;
      renderList();
      schedulePoll();
    });
  }

  function loadDetail(id) {
    return api('GET', '/listen/sessions/' + id).then(function (row) {
      state.details[id] = row;
      renderList();
    }).catch(function () { state.details[id] = { lines: [] }; renderList(); });
  }

  function schedulePoll() {
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
    var busy = state.sessions.some(function (s) { return s.status === 'processing'; });
    if (state.open && busy) state.pollTimer = setTimeout(loadList, 4000);
  }

  // The live transcript: read it from the server every few seconds while listening.
  function pollLive() {
    if (state.liveTimer) { clearTimeout(state.liveTimer); state.liveTimer = null; }
    var st = state.live;
    if (!st || st.phase !== 'listening' || !st.sessionId) return;
    if (state.liveFor !== st.sessionId) { state.liveFor = st.sessionId; state.liveLines = []; }
    var next = function () { state.liveTimer = setTimeout(pollLive, 6000); };
    if (!state.open) { next(); return; }
    api('GET', '/listen/sessions/' + st.sessionId).then(function (row) {
      var lines = (row && row.lines) || [];
      if (lines.length !== state.liveLines.length ||
          (lines.length && lines[lines.length - 1].text !== state.liveLines[state.liveLines.length - 1].text)) {
        state.liveLines = lines;
        renderLive();
      }
    }).catch(function () {}).then(next);
  }

  // ── actions ──────────────────────────────────────────────────────────

  function startListening() {
    var input = document.getElementById('ls-title');
    var title = input ? input.value.trim() : '';
    if (window.aanya && window.aanya.listenStart) window.aanya.listenStart({ title: title }).catch(function () {});
  }

  function saveRename(id) {
    var input = els.list.querySelector('.ls-rename-input');
    var title = input ? input.value.trim() : '';
    state.renaming = null;
    renderList.force = true;
    if (!title) { renderList(); return; }
    api('PATCH', '/listen/sessions/' + id, { title: title }).then(loadList).catch(function () {
      state.error = 'Couldn’t rename that. Please try again.';
      renderList();
    });
  }

  function ask(id) {
    var row = state.sessions.find(function (x) { return x.id === id; });
    if (!row || !window.AanyaChat || typeof window.AanyaChat.startWith !== 'function') return;
    var name = row.title ? '“' + row.title + '” ' : '';
    close();
    window.AanyaChat.startWith('About the conversation ' + name + '(#' + id + ') you listened to: ');
  }

  function onClick(e) {
    var t = e.target.closest ? e.target.closest('[data-act]') : null;
    if (!t) return;
    var act = t.getAttribute('data-act');
    var id = Number(t.getAttribute('data-id'));
    if (act === 'preset') {
      var r = presetRange(t.getAttribute('data-preset'), new Date());
      state.filter.preset = t.getAttribute('data-preset');
      state.filter.from = r[0]; state.filter.to = r[1];
      if (state.filter.preset === 'all') { state.filter.q = ''; if (els.q) els.q.value = ''; }
      syncFilter(); loadList();
    } else if (act === 'start') startListening();
    else if (act === 'stop') { if (window.aanya && window.aanya.listenStop) window.aanya.listenStop().catch(function () {}); }
    else if (act === 'retry') loadList();
    else if (act === 'perm') {
      if (window.aanya && window.aanya.permissionsOpenSettings) {
        window.aanya.permissionsOpenSettings({ pane: t.getAttribute('data-pane') }).catch(function () {});
      }
    } else if (act === 'ask') ask(id);
    else if (act === 'toggle') {
      state.expanded[id] = !state.expanded[id];
      renderList();
      if (state.expanded[id]) loadDetail(id);
    } else if (act === 'show-all') { state.showAll[id] = true; renderList(); }
    else if (act === 'rename') { state.renaming = id; renderList.force = true; renderList(); }
    else if (act === 'rename-cancel') { state.renaming = null; renderList.force = true; renderList(); }
    else if (act === 'rename-save') saveRename(id);
    else if (act === 'retry-one') { api('POST', '/listen/sessions/' + id + '/reprocess').then(loadList).catch(loadList); }
    else if (act === 'delete') { state.confirmDelete = id; renderList(); }
    else if (act === 'delete-no') { state.confirmDelete = null; renderList(); }
    else if (act === 'delete-yes') {
      state.confirmDelete = null;
      var playing = els.list.querySelector('audio.ls-audio');
      if (playing) { try { playing.pause(); } catch (err) { /* ignore */ } }
      api('DELETE', '/listen/sessions/' + id).then(loadList).catch(function () {
        state.error = 'Couldn’t delete that. Please try again.';
        renderList();
      });
    }
  }

  function open() {
    init();
    if (!els.surface) return;
    ['AanyaConnectors', 'AanyaMonitors', 'AanyaLearn', 'AanyaMemory'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    if (els.navBtn) els.navBtn.classList.add('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.add(OPEN_CLASS);
    renderLive();
    loadList();
    pollLive();
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    var playing = els.list && els.list.querySelector('audio.ls-audio');
    if (playing) { try { playing.pause(); } catch (e) { /* ignore */ } }
    if (els.surface) els.surface.hidden = true;
    if (els.navBtn) els.navBtn.classList.remove('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.remove(OPEN_CLASS);
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
  }

  // ── wiring (same shape as learn.js) ──────────────────────────────────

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
      if (state.renaming !== null) { state.renaming = null; renderList.force = true; renderList(); return; }
      if (state.confirmDelete !== null) { state.confirmDelete = null; renderList(); return; }
      close();
    }, true);
    var sb = document.getElementById('sidebar');
    var app = document.getElementById('app');
    if (typeof ResizeObserver === 'function') {
      var ro = new ResizeObserver(function () { if (state.open) positionSurface(); });
      if (sb) ro.observe(sb);
      if (app) ro.observe(app);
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
    if (st && st.phase === 'starting') state.liveLines = [];
    // While listening only the clock and the meter move: update them in place
    // so a selection in the live transcript is not thrown away twice a second.
    if (st && st.phase === 'listening' && prev === 'listening' && els.live) {
      var time = els.live.querySelector('.ln-rec-time');
      var bar = els.live.querySelector('.ls-meter i');
      if (time && bar) {
        time.textContent = clock(st.elapsedMs);
        var lv = st.level || {};
        bar.style.width = Math.round(Math.min(1, Math.max(lv.mic || 0, lv.system || 0) / 0.08) * 100) + '%';
        if (els.navRec) els.navRec.hidden = false;
        return;
      }
    }
    var typing = document.activeElement && document.activeElement.id === 'ls-title';
    if (!typing || (st && LIVE.indexOf(st.phase) >= 0)) renderLive();
    else if (els.navRec) els.navRec.hidden = st.phase !== 'listening';
    if (st && st.phase === 'listening' && prev !== 'listening') pollLive();
    if (state.open && st && prev !== st.phase && ['listening', 'finishing', 'ready', 'failed'].indexOf(st.phase) >= 0) loadList();
  }

  function init() {
    if (state.ready) return true;
    if (!document.getElementById('app') || !document.getElementById('sidebar')) return false;
    buildNav();
    buildSurface();
    if (!els.surface) return false;
    state.ready = true;
    wire();
    if (window.aanya && window.aanya.onListenState) window.aanya.onListenState(onLiveState);
    if (window.aanya && window.aanya.listenStatus) window.aanya.listenStatus().then(onLiveState).catch(function () {});
    // memory.js may add its entry after us; keep ours directly beneath it.
    setTimeout(function () {
      var mem = document.getElementById('aanya-mem-nav');
      var mine = document.getElementById(NAV_ID);
      if (mem && mine && mem.nextSibling !== mine) mem.parentNode.insertBefore(mine, mem.nextSibling);
    }, 700);
    return true;
  }

  window.AanyaListen = { __installed: true, init: init, open: open, close: close, refresh: loadList,
    _presetRange: presetRange, _rangeQuery: rangeQuery };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
