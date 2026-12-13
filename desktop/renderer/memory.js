/* desktop/renderer/memory.js — the "Memory" surface: what aanya knows about
 * you, where each thing came from, and controls to correct or forget it.
 *
 * Self-contained like learn.js / monitors.js / connectors.js: its own sidebar
 * entry, its own surface (styles in memory.css), and it talks only through
 * window.aanya.apiRequest to the /memory routes (orchestrator/memory_api.py).
 *
 * Sections: About you, Your work and people, How you like things done (facts
 * she can edit / delete / confirm), Places (website and app maps), Routines
 * (saved workflows) and Documents (things she has read). "Needs a look" lists
 * facts that may be out of date: she stops using those until you confirm them
 * ("Still true") or delete them.
 *
 * Plain words by default; ids and raw kinds show only with Settings →
 * Developer mode on.
 *
 * Public surface: window.AanyaMemory = { init, open, close, refresh }. open()
 * closes Monitors / Connectors / Teach aanya; their open() closes this one.
 */
(function () {
  'use strict';

  if (window.AanyaMemory && window.AanyaMemory.__installed) return;
  // Loaded without a DOM (scripts/test-viewer.js runs every renderer script in
  // one vm context to catch global-scope clashes): nothing to mount.
  if (typeof document === 'undefined') return;

  var SURFACE_ID = 'aanya-memory';
  var NAV_ID = 'aanya-mem-nav';
  var OPEN_CLASS = 'aanya-mm-open';   // on #app while the surface is up
  var PAGE = 50;

  var FACT_TABS = ['about', 'work', 'preferences'];
  var TABS = [
    { key: 'about', label: 'About you' },
    { key: 'work', label: 'Your work and people' },
    { key: 'preferences', label: 'How you like things done' },
    { key: 'places', label: 'Places' },
    { key: 'routines', label: 'Routines' },
    { key: 'documents', label: 'Documents' },
    { key: 'radar', label: 'Looking out for' },
    { key: 'map', label: 'Map' },
  ];
  var EMPTY = {
    about: 'Nothing yet. Tell aanya about yourself, or say "remember that…".',
    work: 'Nothing yet. She notes projects, people and facts as you work together.',
    preferences: 'Nothing yet. When you correct how she does something, she remembers it here.',
    review: 'Nothing needs a look right now.',
    places: 'No places yet. She maps websites and apps as she uses them, or when you teach her.',
    routines: 'No routines yet. She saves the steps of a task she has worked out, so she can do it faster next time.',
    documents: 'No documents yet. Ask her to read and learn a document, and it shows up here.',
  };

  var state = {
    open: false, ready: false, tab: 'about', q: '', summary: null,
    items: [], total: 0, nextOffset: null, loading: false, error: '', errorDetail: '',
    places: [], routines: [], documents: [], radar: null,
    editing: null, confirmDelete: null, busy: {}, searchTimer: null, ro: null, seq: 0,
    graph: null,
  };
  var els = {};

  // ── Developer mode (read-only; app.js owns the setting) ──────────────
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

  function day(iso) {
    if (!iso) return '';
    try {
      var d = new Date(iso);
      var sameYear = d.getFullYear() === new Date().getFullYear();
      return d.toLocaleDateString(undefined, sameYear ? { month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' });
    } catch (e) { return ''; }
  }

  function api(method, path, body) {
    if (!window.aanya || typeof window.aanya.apiRequest !== 'function') {
      return Promise.reject(new Error('not available'));
    }
    var req = { method: method, path: path };
    if (body !== undefined) req.body = body;
    return window.aanya.apiRequest(req).then(function (r) { return r && r.data; });
  }

  // A server error's own sentence when it is written for people (the memory
  // API's errors are), otherwise a plain fallback.
  function plainError(err, fallback) {
    var m = err && (err.message || err.error || '');
    if (m && m.length < 160 && !/[{}<>]|\bat \w+\.|Error:|HTTP \d|status \d/.test(m)) return m;
    return fallback;
  }

  // ── DOM ───────────────────────────────────────────────────────────────

  function buildNav() {
    if (document.getElementById(NAV_ID)) return;
    var nav = document.createElement('div');
    nav.className = 'mm-nav';
    nav.id = 'aanya-mem-nav'; // literal: the release check looks for walkthrough targets by id
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'mm-nav-item';
    btn.title = 'See and correct what aanya remembers';
    btn.innerHTML = '<span class="mm-nav-icon" aria-hidden="true">' + (window.Icons && Icons.memory ? Icons.memory(16) : '') + '</span><span class="mm-nav-label">Memory</span>' +
      '<span class="mm-nav-badge" hidden></span>';
    btn.addEventListener('click', function () { if (state.open) close(); else open(); });
    nav.appendChild(btn);
    placeNav(nav);
    els.navBtn = btn;
    els.navBadge = btn.querySelector('.mm-nav-badge');
  }

  // Directly beneath Teach aanya (or Connectors / Monitors if that is missing).
  function placeNav(nav) {
    var after = document.getElementById('aanya-learn-nav') || document.getElementById('aanya-cx-nav') ||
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
    s.className = 'mm-surface';
    s.setAttribute('role', 'region');
    s.setAttribute('aria-label', 'Memory');
    s.hidden = true;
    s.innerHTML =
      '<header class="mm-head">' +
        '<button type="button" class="mm-iconbtn mm-sidebar-toggle" id="mm-sidebar" title="Show sidebar" aria-label="Show sidebar">' +
          '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" ' +
          'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg>' +
        '</button>' +
        '<span class="mm-head-mark" aria-hidden="true">' + (window.Icons && Icons.memory ? Icons.memory(17) : '') + '</span>' +
        '<div class="mm-head-titles"><div class="mm-title">Memory</div>' +
        '<div class="mm-sub" title="What aanya remembers about you and your work, and where she learned it. Correct anything that is wrong or delete it: she uses these the next time you ask.">What she remembers about you. Correct or delete anything.</div></div>' +
        '<button type="button" class="mm-map-btn" id="mm-map-btn" data-act="tab" data-tab="map" aria-pressed="false" title="See how everything she knows connects">' +
          '<svg class="mm-map-ico" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
          '<path d="M4.2 4.6 11 3.4M4.4 5.4l3.2 5.2M11.6 4.4 8.6 10.6" fill="none" stroke="currentColor" stroke-width="1.1" stroke-linecap="round"/>' +
          '<circle cx="3.4" cy="4.8" r="1.9"/><circle cx="12" cy="3.2" r="1.9"/><circle cx="8.1" cy="12" r="1.9"/></svg><span>Map</span></button>' +
        '<button type="button" class="mm-import-btn" id="mm-import-btn" title="Bring what another assistant knows about you into aanya">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><path d="M7.5 10.5 12 15l4.5-4.5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>' +
          '<span>Bring memory over</span></button>' +
        '<button type="button" class="mm-iconbtn" id="mm-close" title="Close (Esc)" aria-label="Close">×</button>' +
      '</header>' +
      '<div id="mm-import-strip" hidden></div>' +
      '<div class="mm-tabs" id="mm-tabs" role="tablist" aria-label="What she knows"></div>' +
      '<div class="mm-body">' +
        '<div id="mm-review"></div>' +
        '<div class="mm-tools" id="mm-tools">' +
          '<input id="mm-search" class="mm-input" type="search" placeholder="Search what aanya remembers" autocomplete="off" aria-label="Search">' +
        '</div>' +
        '<div class="mm-list" id="mm-list" aria-live="polite"></div>' +
      '</div>';
    var app = document.getElementById('app');
    if (!app) return;
    app.appendChild(s);
    els.surface = s;
    els.tabs = s.querySelector('#mm-tabs');
    els.review = s.querySelector('#mm-review');
    els.tools = s.querySelector('#mm-tools');
    els.search = s.querySelector('#mm-search');
    els.list = s.querySelector('#mm-list');
    s.querySelector('#mm-close').addEventListener('click', close);
    var importBtn = s.querySelector('#mm-import-btn');
    importBtn.id = 'mm-import-btn';
    importBtn.addEventListener('click', function () { if (window.AanyaMemoryImport) window.AanyaMemoryImport.open('home'); });
    // Bringing memory over from another assistant (memory-import.js): it shows
    // its progress in the strip, and tells us when there is something new to list.
    if (window.AanyaMemoryImport) {
      window.AanyaMemoryImport.mount({
        strip: s.querySelector('#mm-import-strip'),
        onDone: function () { if (state.open) refresh(); },
        onOpen: open,
        onSee: function () { open(); state.tab = 'about'; state.q = ''; if (els.search) els.search.value = ''; refresh(); },
      });
    }
    s.querySelector('#mm-sidebar').addEventListener('click', function () {
      var t = document.getElementById('btn-sidebar-toggle');
      if (t) t.click();
      setTimeout(positionSurface, 30);
      setTimeout(positionSurface, 220);
    });
    s.addEventListener('click', onClick);
    els.search.addEventListener('input', function () {
      if (state.searchTimer) clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(function () { state.q = els.search.value.trim(); loadTab(); }, 250);
    });
    s.addEventListener('keydown', function (e) {
      if (e.target && e.target.classList && e.target.classList.contains('mm-edit-text')) {
        if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); saveEdit(Number(e.target.getAttribute('data-id'))); }
      }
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
    els.surface.style.setProperty('--mm-left', left + 'px');
  }

  // ── rendering ────────────────────────────────────────────────────────

  function tabCount(key) {
    var s = state.summary;
    if (!s) return null;
    if (key === 'places') return s.places;
    if (key === 'routines') return s.routines;
    if (key === 'documents') return s.documents;
    if (key === 'review') return s.needs_review;
    if (key === 'radar') return state.radar && state.radar.interests ? state.radar.interests.length : null;
    var row = (s.sections || []).find(function (x) { return x.key === key; });
    return row ? row.count : null;
  }

  function renderTabs() {
    if (!els.tabs) return;
    var tabs = TABS.slice();
    if (tabCount('review') > 0) tabs.splice(3, 0, { key: 'review', label: 'Needs a look' });
    // The map is another way to look at all of it, so its button lives in the
    // header; the strip holds only the kinds of memory.
    var mapBtn = els.surface && els.surface.querySelector('#mm-map-btn');
    if (mapBtn) {
      mapBtn.classList.toggle('is-active', state.tab === 'map');
      mapBtn.setAttribute('aria-pressed', state.tab === 'map' ? 'true' : 'false');
    }
    tabs = tabs.filter(function (t) { return t.key !== 'map' || !mapBtn; });
    els.tabs.innerHTML = tabs.map(function (t) {
      var n = tabCount(t.key);
      var on = state.tab === t.key;
      // The map is a different way of looking at all of it, not one more
      // category, so it sits apart at the end of the row with its own mark.
      var isMap = t.key === 'map';
      var icon = isMap
        ? '<svg class="mm-map-ico" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
          '<path d="M4.2 4.6 11 3.4M4.4 5.4l3.2 5.2M11.6 4.4 8.6 10.6" fill="none" stroke="currentColor" stroke-width="1.1" stroke-linecap="round"/>' +
          '<circle cx="3.4" cy="4.8" r="1.9"/><circle cx="12" cy="3.2" r="1.9"/><circle cx="8.1" cy="12" r="1.9"/></svg>'
        : '';
      return '<button type="button" role="tab" class="mm-tab' + (on ? ' is-active' : '') + (t.key === 'review' ? ' mm-tab-review' : '') +
        (isMap ? ' mm-tab-map' : '') +
        '" aria-selected="' + on + '" data-act="tab" data-tab="' + t.key + '"' +
        (isMap ? ' title="See how everything she knows connects"' : '') + '>' + icon + esc(t.label) +
        (n != null ? ' <span class="mm-count">' + n + '</span>' : '') + '</button>';
    }).join('');
    var badge = tabCount('review');
    if (els.navBadge) {
      els.navBadge.hidden = !(badge > 0);
      els.navBadge.textContent = badge > 99 ? '99+' : String(badge || '');
      els.navBadge.title = badge > 0 ? badge + ' may be out of date' : '';
    }
  }

  function renderReviewBanner() {
    if (!els.review) return;
    var n = tabCount('review');
    // Not on the map either: its own toolbar sits where the banner would be.
    if (!(n > 0) || state.tab === 'review' || state.tab === 'map') { els.review.innerHTML = ''; return; }
    els.review.innerHTML =
      '<div class="mm-banner"><span>' + n + (n === 1 ? ' thing she knows may be out of date' : ' things she knows may be out of date') +
      '. She stopped using ' + (n === 1 ? 'it' : 'them') + ' until you check.</span>' +
      '<button type="button" class="mm-btn mm-btn-small" data-act="tab" data-tab="review">Take a look</button></div>';
  }

  function sourceHtml(src) {
    if (!src) return '';
    var label = esc(src.label || '');
    if (src.conversation_id && window.AanyaChat && typeof window.AanyaChat.openConversation === 'function') {
      return '<button type="button" class="mm-src mm-src-link" data-act="open-chat" data-cid="' + esc(src.conversation_id) +
        '" title="Open that chat">' + label + '</button>';
    }
    return '<span class="mm-src">' + label + '</span>';
  }

  function factCard(it) {
    var dm = devMode();
    var outdated = it.status === 'may_be_outdated';
    var meta = [];
    if (it.created_at) meta.push('Saved ' + day(it.created_at));
    meta.push(it.uses ? ('Used ' + it.uses + (it.uses === 1 ? ' time' : ' times') + (it.last_used_at ? ', last ' + day(it.last_used_at) : '')) : 'Not used yet');
    if (dm) meta.push('#' + it.id + ' · ' + it.kind);
    var pills = (outdated ? '<span class="mm-pill mm-pill-warn">May be out of date</span>' : '') +
      (it.confirmed && !outdated ? '<span class="mm-pill">Checked by you</span>' : '');
    var busy = !!state.busy[it.id];
    var body;
    if (state.editing === it.id) {
      body = '<textarea class="mm-edit-text" data-id="' + it.id + '" rows="3" maxlength="2000" aria-label="Edit memory">' + esc(it.text) + '</textarea>' +
        '<div class="mm-actions"><button type="button" class="mm-btn mm-btn-go" data-act="save" data-id="' + it.id + '"' + (busy ? ' disabled' : '') + '>Save</button>' +
        '<button type="button" class="mm-btn" data-act="cancel-edit">Cancel</button>' +
        '<span class="mm-hint">⌘↩ to save</span></div>';
    } else {
      var actions = [];
      if (outdated) actions.push('<button type="button" class="mm-btn mm-btn-small" data-act="confirm" data-id="' + it.id + '"' + (busy ? ' disabled' : '') + '>Still true</button>');
      actions.push('<button type="button" class="mm-linkbtn" data-act="edit" data-id="' + it.id + '">Edit</button>');
      if (state.confirmDelete === it.id) {
        actions.push('<button type="button" class="mm-btn mm-btn-danger mm-btn-small" data-act="delete-yes" data-id="' + it.id + '"' + (busy ? ' disabled' : '') + '>Delete and forget</button>');
        actions.push('<button type="button" class="mm-linkbtn" data-act="delete-no">Cancel</button>');
      } else {
        actions.push('<button type="button" class="mm-linkbtn" data-act="delete" data-id="' + it.id + '">Delete</button>');
      }
      body = '<p class="mm-text">' + esc(it.text) + '</p>' +
        '<div class="mm-meta">' + sourceHtml(it.source) + '<span>' + esc(meta.join(' · ')) + '</span></div>' +
        '<div class="mm-actions">' + actions.join('') + '</div>';
    }
    return '<article class="mm-card' + (outdated ? ' mm-outdated' : '') + '">' +
      (pills ? '<div class="mm-pills">' + pills + '</div>' : '') + body + '</article>';
  }

  function placeCard(p, i) {
    var key = p.kind + ':' + p.name;
    var notes = p.notes.map(function (n, j) {
      return '<li><span>' + esc(n.text) + (devMode() ? ' <span class="mm-dev">(' + esc(n.kind) + ')</span>' : '') + '</span>' +
        '<button type="button" class="mm-linkbtn mm-note-del" data-act="forget-note" data-place="' + i + '" data-note="' + j + '" ' +
        'aria-label="Forget this note">Forget</button></li>';
    }).join('');
    var del = state.confirmDelete === key
      ? '<button type="button" class="mm-btn mm-btn-danger mm-btn-small" data-act="forget-place-yes" data-place="' + i + '">Forget all of it</button>' +
        '<button type="button" class="mm-linkbtn" data-act="delete-no">Cancel</button>'
      : '<button type="button" class="mm-linkbtn" data-act="forget-place" data-place="' + i + '">Forget this ' + (p.kind === 'app' ? 'app' : 'site') + '</button>';
    return '<article class="mm-card"><div class="mm-place-head"><span class="mm-place-name">' + esc(p.name) + '</span>' +
      '<span class="mm-pill">' + (p.kind === 'app' ? 'App' : 'Website') + '</span></div>' +
      '<ul class="mm-notes">' + notes + '</ul>' +
      '<div class="mm-actions">' + del + (p.last_used_at ? '<span class="mm-hint">Last used ' + esc(day(p.last_used_at)) + '</span>' : '') + '</div></article>';
  }

  function simpleCard(kind, r) {
    var key = kind + ':' + r.id;
    var meta = kind === 'routine'
      ? (r.uses ? 'Used ' + r.uses + (r.uses === 1 ? ' time' : ' times') : 'Not used yet') + (r.created_at ? ' · Saved ' + day(r.created_at) : '')
      : (r.topic ? r.topic + ' · ' : '') + (r.updated_at ? 'Read ' + day(r.updated_at) : '');
    var del = state.confirmDelete === key
      ? '<button type="button" class="mm-btn mm-btn-danger mm-btn-small" data-act="' + kind + '-delete-yes" data-id="' + r.id + '">Delete and forget</button>' +
        '<button type="button" class="mm-linkbtn" data-act="delete-no">Cancel</button>'
      : '<button type="button" class="mm-linkbtn" data-act="' + kind + '-delete" data-id="' + r.id + '">Delete</button>';
    return '<article class="mm-card"><div class="mm-place-name">' + esc(r.title) + '</div>' +
      (r.description ? '<p class="mm-text mm-text-dim">' + esc(r.description) + '</p>' : '') +
      '<div class="mm-meta"><span>' + esc(meta) + (devMode() ? ' · #' + r.id : '') + '</span></div>' +
      '<div class="mm-actions">' + del + '</div></article>';
  }

  // What she keeps an eye out for and looks into on her own (/initiative).
  function radarHtml() {
    var r = state.radar;
    if (!r) return '';
    if (!r.available) {
      return '<p class="mm-muted">aanya looking into things on her own is not switched on for your account yet.</p>';
    }
    var head = '<div class="mm-card"><p class="mm-text">' +
      (r.enabled
        ? 'From what you ask, aanya notes what you want or like right now. Now and then she looks into one of these on her own, and writes to you in the “From aanya” chat only when she finds something worth your time. She can only look things up; she never sends, books or buys anything this way.'
        : 'aanya is not looking into anything on her own right now.') + '</p>' +
      '<div class="mm-actions"><button type="button" class="mm-btn mm-btn-small" data-act="radar-switch" data-on="' + (r.enabled ? '0' : '1') + '">' +
      (r.enabled ? 'Stop doing this' : 'Let her do this') + '</button>' +
      (r.conversation_id ? '<button type="button" class="mm-linkbtn" data-act="radar-chat">Open “From aanya”</button>' : '') +
      '</div></div>';
    var kinds = { want: 'Something you want', like: 'Something you like', ongoing: 'Something you have going on' };
    var items = (r.interests || []).map(function (i) {
      var meta = (kinds[i.kind] || '') + (i.last_seen ? ' · Came up ' + day(i.last_seen) : '') +
        (i.times_acted ? ' · Looked into it ' + i.times_acted + (i.times_acted === 1 ? ' time' : ' times') : '') +
        (i.fading ? ' · Fading, since it has not come up lately' : '');
      return '<article class="mm-card"><div class="mm-place-name">' + esc(i.topic) + '</div>' +
        (i.detail ? '<p class="mm-text mm-text-dim">' + esc(i.detail) + '</p>' : '') +
        '<div class="mm-meta"><span>' + esc(meta) + (devMode() ? ' · #' + i.id + ' · ' + i.strength : '') + '</span></div>' +
        '<div class="mm-actions"><button type="button" class="mm-linkbtn" data-act="radar-drop" data-id="' + i.id + '">Stop looking into this</button></div></article>';
    }).join('');
    if (!items) items = '<p class="mm-muted">Nothing yet. As you ask for things, she works out what you are after and lists it here.</p>';
    var outcome = { delivered: 'Told you', silent: 'Found nothing worth telling you', failed: 'Could not finish', running: 'Looking now' };
    var recent = (r.recent || []).slice(0, 8).map(function (d) {
      return '<li><span class="mm-text">' + esc(d.title) + '</span> <span class="mm-text-dim">· ' + esc(outcome[d.status] || d.status) +
        (d.created_at ? ' · ' + day(d.created_at) : '') + (d.why ? ' · ' + esc(d.why) : '') + '</span></li>';
    }).join('');
    return head + items + (recent ? '<div class="mm-card"><div class="mm-place-name">What she looked into on her own lately</div><ul class="mm-radar-recent">' + recent + '</ul></div>' : '');
  }

  function renderList() {
    if (!els.list) return;
    var isFacts = FACT_TABS.indexOf(state.tab) >= 0 || state.tab === 'review';
    if (els.tools) els.tools.hidden = !isFacts;
    renderTabs();
    if (state.tab === 'map') { showMap(); return; }
    hideMap();
    renderReviewBanner();
    var err = state.error
      ? '<div class="mm-errrow"><p class="mm-err">' + esc(state.error) + '</p>' +
        '<button type="button" class="mm-linkbtn" data-act="retry">Try again</button></div>' +
        (devMode() && state.errorDetail ? '<p class="mm-dev">' + esc(state.errorDetail) + '</p>' : '')
      : '';
    var rows = '';
    if (isFacts) {
      rows = state.items.map(factCard).join('');
      if (!state.items.length && !state.loading && !state.error) {
        rows = '<p class="mm-muted">' + esc(state.q ? 'Nothing matches “' + state.q + '”.' : EMPTY[state.tab]) + '</p>';
      }
      if (state.nextOffset != null) rows += '<button type="button" class="mm-btn mm-more" data-act="more"' + (state.loading ? ' disabled' : '') + '>Show more</button>';
      if (state.tab === 'review' && state.items.length) {
        rows = '<p class="mm-muted">These were true when she noted them but may have changed. Confirm what is still true, fix what changed, delete the rest.</p>' + rows;
      }
    } else if (state.tab === 'places') {
      rows = state.places.length ? state.places.map(placeCard).join('') : (state.loading || state.error ? '' : '<p class="mm-muted">' + EMPTY.places + '</p>');
    } else if (state.tab === 'routines') {
      rows = state.routines.length ? state.routines.map(function (r) { return simpleCard('routine', r); }).join('') : (state.loading || state.error ? '' : '<p class="mm-muted">' + EMPTY.routines + '</p>');
    } else if (state.tab === 'radar') {
      rows = radarHtml();
    } else if (state.tab === 'documents') {
      rows = state.documents.length ? state.documents.map(function (r) { return simpleCard('document', r); }).join('') : (state.loading || state.error ? '' : '<p class="mm-muted">' + EMPTY.documents + '</p>');
    }
    if (state.loading && !rows) rows = '<p class="mm-muted">Loading…</p>';
    els.list.innerHTML = err + rows;
  }

  // ── the map (memory-graph.js) ────────────────────────────────────────
  // The graph owns its own element and requests, and is torn down whenever
  // the tab or the screen is left, so nothing keeps animating out of sight.
  function showMap() {
    if (els.review) els.review.innerHTML = '';
    if (els.surface) els.surface.classList.add('mm-map-on');
    if (state.graph || !window.AanyaMemoryGraph) {
      if (!window.AanyaMemoryGraph && els.list) els.list.innerHTML = '<p class="mm-muted">The map isn’t available in this version.</p>';
      return;
    }
    els.list.innerHTML = '';
    state.graph = window.AanyaMemoryGraph.create({
      host: els.list, api: api, esc: esc, day: day,
      onOpenChat: function (id) {
        if (window.AanyaChat && typeof window.AanyaChat.openConversation === 'function') { close(); window.AanyaChat.openConversation(id); }
      },
    });
    state.graph.load();
  }

  function hideMap() {
    if (els.surface) els.surface.classList.remove('mm-map-on');
    if (state.graph) { try { state.graph.destroy(); } catch (e) { /* ignore */ } state.graph = null; }
  }

  // ── data ─────────────────────────────────────────────────────────────

  function loadSummary() {
    return api('GET', '/memory').then(function (s) { state.summary = s; renderTabs(); renderReviewBanner(); })
      .catch(function () { /* the tab data shows its own error */ });
  }

  function fail(err, msg) {
    state.error = plainError(err, msg);
    state.errorDetail = String((err && (err.raw || err.message)) || err || '');
  }

  function loadTab(append) {
    var seq = ++state.seq;
    if (state.tab === 'map') { state.loading = false; state.error = ''; renderList(); return Promise.resolve(); }
    state.loading = true;
    state.error = '';
    if (!append) { state.items = []; state.nextOffset = null; }
    renderList();
    var p;
    var tab = state.tab;
    if (FACT_TABS.indexOf(tab) >= 0 || tab === 'review') {
      var offset = append ? (state.nextOffset || 0) : 0;
      p = api('GET', '/memory/items?section=' + encodeURIComponent(tab) + '&limit=' + PAGE + '&offset=' + offset +
        (state.q ? '&q=' + encodeURIComponent(state.q) : '')).then(function (d) {
        if (seq !== state.seq) return;
        state.items = (append ? state.items : []).concat((d && d.items) || []);
        state.total = (d && d.total) || 0;
        state.nextOffset = d && d.next_offset != null ? d.next_offset : null;
      });
    } else if (tab === 'places') {
      p = api('GET', '/memory/places').then(function (d) { if (seq === state.seq) state.places = (d && d.places) || []; });
    } else if (tab === 'radar') {
      p = api('GET', '/initiative').then(function (d) { if (seq === state.seq) { state.radar = d || null; } });
    } else if (tab === 'routines') {
      p = api('GET', '/memory/routines').then(function (d) { if (seq === state.seq) state.routines = (d && d.routines) || []; });
    } else {
      p = api('GET', '/memory/documents').then(function (d) { if (seq === state.seq) state.documents = (d && d.documents) || []; });
    }
    return p.catch(function (e) { if (seq === state.seq) fail(e, 'Couldn’t load what aanya remembers. Please try again.'); })
      .then(function () { if (seq !== state.seq) return; state.loading = false; renderList(); });
  }

  function refresh() { return Promise.all([loadSummary(), loadTab()]); }

  // ── actions ──────────────────────────────────────────────────────────

  function findItem(id) { return state.items.find(function (x) { return x.id === id; }); }

  function replaceItem(updated) {
    var outdated = updated.status === 'may_be_outdated';
    state.items = state.items
      .map(function (x) { return x.id === updated.id ? updated : x; })
      // Confirmed in "Needs a look": it no longer belongs there.
      .filter(function (x) { return !(state.tab === 'review' && x.id === updated.id && !outdated); });
  }

  function withBusy(id, p, failMsg) {
    state.busy[id] = true;
    state.error = '';
    renderList();
    return p.catch(function (e) { fail(e, failMsg); })
      .then(function () { delete state.busy[id]; renderList(); loadSummary(); });
  }

  function saveEdit(id) {
    var ta = els.list && els.list.querySelector('.mm-edit-text[data-id="' + id + '"]');
    var text = ta ? ta.value.trim() : '';
    if (!text) { state.error = 'A memory can’t be empty. Delete it instead.'; renderList(); return; }
    var it = findItem(id);
    if (it && text === it.text) { state.editing = null; renderList(); return; }
    withBusy(id, api('PATCH', '/memory/items/' + id, { text: text }).then(function (updated) {
      state.editing = null;
      if (updated) replaceItem(updated);
    }), 'Couldn’t save that change. Please try again.');
  }

  function removeItemLocally(id) {
    state.items = state.items.filter(function (x) { return x.id !== id; });
    state.total = Math.max(0, state.total - 1);
  }

  function onClick(e) {
    var t = e.target.closest ? e.target.closest('[data-act]') : null;
    if (!t) return;
    var act = t.getAttribute('data-act');
    var id = Number(t.getAttribute('data-id'));
    if (act === 'tab') {
      var tab = t.getAttribute('data-tab');
      if (tab && tab !== state.tab) {
        state.tab = tab; state.editing = null; state.confirmDelete = null; state.q = '';
        if (els.search) els.search.value = '';
        loadTab();
      }
    } else if (act === 'retry') refresh();
    else if (act === 'more') loadTab(true);
    else if (act === 'open-chat') {
      var cid = t.getAttribute('data-cid');
      if (cid && window.AanyaChat) { close(); window.AanyaChat.openConversation(cid); }
    } else if (act === 'edit') {
      state.editing = id; state.confirmDelete = null; renderList();
      var ta = els.list.querySelector('.mm-edit-text[data-id="' + id + '"]');
      if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
    } else if (act === 'cancel-edit') { state.editing = null; renderList(); }
    else if (act === 'save') saveEdit(id);
    else if (act === 'confirm') {
      withBusy(id, api('POST', '/memory/items/' + id + '/confirm').then(function (u) { if (u) replaceItem(u); }),
        'Couldn’t update that. Please try again.');
    } else if (act === 'delete') { state.confirmDelete = id; state.editing = null; renderList(); }
    else if (act === 'delete-no') { state.confirmDelete = null; renderList(); }
    else if (act === 'delete-yes') {
      state.confirmDelete = null;
      withBusy(id, api('DELETE', '/memory/items/' + id).then(function () { removeItemLocally(id); }),
        'Couldn’t delete that. Please try again.');
    } else if (act === 'forget-note' || act === 'forget-place' || act === 'forget-place-yes') {
      var p = state.places[Number(t.getAttribute('data-place'))];
      if (!p) return;
      if (act === 'forget-place') { state.confirmDelete = p.kind + ':' + p.name; renderList(); return; }
      var body = { kind: p.kind, name: p.name };
      if (act === 'forget-note') body.note = (p.notes[Number(t.getAttribute('data-note'))] || {}).text;
      state.confirmDelete = null;
      withBusy('place:' + p.name, api('DELETE', '/memory/places', body).then(function () {
        if (body.note) p.notes = p.notes.filter(function (n) { return n.text !== body.note; });
        state.places = state.places.filter(function (x) { return x !== p || (body.note && x.notes.length); });
      }), 'Couldn’t forget that. Please try again.');
    } else if (act === 'radar-drop') {
      withBusy('i' + id, api('DELETE', '/initiative/interests/' + id).then(function (d) { state.radar = d || state.radar; }),
        'Couldn’t change that. Please try again.');
    } else if (act === 'radar-switch') {
      withBusy('iswitch', api('PATCH', '/initiative', { enabled: t.getAttribute('data-on') === '1' }).then(function (d) { state.radar = d || state.radar; }),
        'Couldn’t change that. Please try again.');
    } else if (act === 'radar-chat') {
      if (state.radar && state.radar.conversation_id && window.AanyaChat && window.AanyaChat.openConversation) {
        close(); window.AanyaChat.openConversation(state.radar.conversation_id);
      }
    } else if (act === 'routine-delete' || act === 'document-delete') {
      state.confirmDelete = act.split('-')[0] + ':' + id; renderList();
    } else if (act === 'routine-delete-yes' || act === 'document-delete-yes') {
      var isRoutine = act.indexOf('routine') === 0;
      state.confirmDelete = null;
      withBusy((isRoutine ? 'r' : 'd') + id, api('DELETE', '/memory/' + (isRoutine ? 'routines/' : 'documents/') + id).then(function () {
        if (isRoutine) state.routines = state.routines.filter(function (x) { return x.id !== id; });
        else state.documents = state.documents.filter(function (x) { return x.id !== id; });
      }), 'Couldn’t delete that. Please try again.');
    }
  }

  function open() {
    init();
    if (!els.surface) return;
    ['AanyaConnectors', 'AanyaMonitors', 'AanyaLearn', 'AanyaListen'].forEach(function (n) {
      if (window[n] && typeof window[n].close === 'function') { try { window[n].close(); } catch (e) { /* ignore */ } }
    });
    state.open = true;
    positionSurface();
    els.surface.hidden = false;
    if (els.navBtn) els.navBtn.classList.add('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.add(OPEN_CLASS);
    watchDevMode(renderList);
    refresh();
  }

  function close() {
    if (!state.open) return;
    state.open = false;
    state.editing = null;
    state.confirmDelete = null;
    hideMap();
    if (els.surface) els.surface.hidden = true;
    if (els.navBtn) els.navBtn.classList.remove('is-active');
    var app = document.getElementById('app');
    if (app) app.classList.remove(OPEN_CLASS);
  }

  // ── wiring (same shape as learn.js / monitors.js / connectors.js) ─────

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
      var imp = document.getElementById('aanya-mem-import');
      if (imp && !imp.hidden) return;   // its own Escape closes the dialog, not Memory
      if (document.querySelector('.modal-backdrop.open, .ctx-menu.show, .theme-menu.show')) return;
      e.preventDefault();
      if (state.editing !== null) { state.editing = null; renderList(); return; }
      if (state.confirmDelete !== null) { state.confirmDelete = null; renderList(); return; }
      close();
    }, true);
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

  function init() {
    if (state.ready) return true;
    if (!document.getElementById('app') || !document.getElementById('sidebar')) return false;
    buildNav();
    buildSurface();
    if (!els.surface) return false;
    state.ready = true;
    wire();
    watchDevMode(renderList);
    // learn.js / connectors.js may add their entries after us; stay directly beneath Teach aanya.
    setTimeout(function () {
      var mine = document.getElementById(NAV_ID);
      var above = document.getElementById('aanya-learn-nav');
      if (mine && above && above.nextSibling !== mine) above.parentNode.insertBefore(mine, above.nextSibling);
    }, 600);
    return true;
  }

  window.AanyaMemory = { __installed: true, init: init, open: open, close: close, refresh: refresh };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
