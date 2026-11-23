/* desktop/renderer/onboarding.js — first-run setup ("Set up aanya").
 *
 * A full-window, six-step setup shown once per signed-in person (main decides
 * via lib/onboarding-state.js; this file only draws and acts):
 *
 *   welcome → what you need → your apps → voice & screen → how she works → ready
 *
 * Every step can be skipped, and the whole thing can be re-run from the aanya
 * menu ("Set Up aanya…") or Settings. It borrows the shape of the setups
 * people already know (Raycast: the one essential thing first, permissions
 * second, revisitable; Claude's getting-started: connect apps first, access
 * optional and grantable later; Linear/Notion: one question that shapes what
 * comes next) without copying any of them.
 *
 * Self-contained like learn.js / memory.js: its own DOM (built once, as a
 * sibling of #app so the app behind it can be made inert), its own CSS
 * (onboarding.css), decisions in onboarding-model.js, and it talks only through
 * the preload bridge — window.aanya.onboardingGet/Mark, permissionsGet/AskMic/
 * OpenSettings, settingsSet, apiRequest (the Composio app list via the same
 * /connectors/apps routes the Connectors tab uses), openExternal.
 *
 * Public surface: window.AanyaOnboarding = { boot, replay, show, close, next,
 * back, getState } plus _debug for scripts/verify-onboarding.js.
 */
(function () {
  'use strict';

  if (window.AanyaOnboarding && window.AanyaOnboarding.__installed) return;
  // Loaded without a DOM (scripts/test-viewer.js runs every renderer script in
  // one vm context to catch global-scope clashes): nothing to mount.
  if (typeof document === 'undefined') return;

  var ROOT_ID = 'aanya-onboarding';
  var APPS_LIMIT = 8;
  var GET_TIMEOUT_MS = 15000;
  var POST_TIMEOUT_MS = 20000;

  var M = window.AanyaOnboardingModel;
  var APPS = window.AanyaConnectorApps;

  // The preload bridge, behind one function so scripts/verify-onboarding.js
  // can hand in a stand-in (window.aanya itself is a sealed contextBridge
  // object and cannot be patched in place).
  function B() { return (window.AanyaOnboarding && window.AanyaOnboarding._bridge) || window.aanya; }

  var state = {
    open: false,
    built: false,
    index: 0,
    userKey: null,
    source: null,
    user: null,
    interests: [],
    // apps step
    apps: { loaded: false, loading: false, error: null, configured: true, all: [], shown: [], flows: {} },
    // access step
    perms: { microphone: 'unknown', screen: 'unknown', platform: '' },
    voiceOn: false,
    // close bookkeeping
    memorySaved: null,
    onKey: null,
  };
  var els = {};

  // ── small helpers ──────────────────────────────────────────────────────

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function icon(name, size) {
    var I = window.Icons;
    if (I && typeof I[name] === 'function') {
      try { return I[name](size || 16) || ''; } catch (e) { return ''; }
    }
    return '';
  }

  function request(method, path, body, timeoutMs) {
    if (!(B() && typeof B().apiRequest === 'function')) {
      return Promise.reject(Object.assign(new Error('aanya’s API bridge is unavailable in this window.'), { kind: 'offline' }));
    }
    var payload = { method: method, path: path };
    if (body !== undefined) payload.body = body;
    var call = B().apiRequest(payload);
    var timeout = new Promise(function (_res, rej) {
      setTimeout(function () { rej(Object.assign(new Error('The request timed out.'), { kind: 'unreachable' })); }, timeoutMs || GET_TIMEOUT_MS);
    });
    return Promise.race([call, timeout]).then(function (res) {
      return res && res.data !== undefined ? res.data : res;
    });
  }

  function openExternal(url) {
    try {
      if (B() && typeof B().openExternal === 'function') { B().openExternal(url); return true; }
    } catch (e) { /* fall through */ }
    try { window.open(url, '_blank', 'noopener'); return true; } catch (e) { return false; }
  }

  function toast(msg) {
    if (window.AanyaChat && typeof window.AanyaChat.toast === 'function') {
      try { window.AanyaChat.toast(msg); return; } catch (e) { /* fall through */ }
    }
    try { console.log('[onboarding]', msg); } catch (e) { /* ignore */ }
  }

  function currentStep() { return M.STEPS[state.index]; }

  function connectedApps() {
    return state.apps.all.filter(function (a) { return a.status === 'connected'; });
  }

  function reducedMotion() {
    try { return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) { return false; }
  }

  // ── DOM ────────────────────────────────────────────────────────────────

  function build() {
    if (state.built) return;
    state.built = true;
    var root = document.createElement('div');
    root.id = ROOT_ID;
    root.className = 'ob';
    root.hidden = true;
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'true');
    root.setAttribute('aria-labelledby', 'ob-title');
    var railSteps = M.STEPS.map(function (s, i) {
      return '<li class="ob-step" data-step="' + esc(s.id) + '">' +
        '<span class="ob-step-num"><span class="ob-step-n">' + (i + 1) + '</span><span class="ob-step-check">' + icon('check', 13) + '</span></span>' +
        '<span class="ob-step-label">' + esc(s.label) + '</span></li>';
    }).join('');
    root.innerHTML =
      '<div class="ob-drag" aria-hidden="true"></div>' +
      '<aside class="ob-rail">' +
        '<div class="ob-brand"><span class="ob-brand-mark">' + icon('mark', 30) + '</span><span class="ob-brand-word">aanya</span></div>' +
        '<ol class="ob-steps" aria-label="Setup steps">' + railSteps + '</ol>' +
        '<div class="ob-rail-foot">' +
          '<button type="button" class="ob-skip" id="ob-skip">Skip setup</button>' +
          '<p class="ob-rail-hint">You can run this again any time from the aanya menu.</p>' +
        '</div>' +
      '</aside>' +
      '<section class="ob-main">' +
        '<div class="ob-aura" aria-hidden="true"></div>' +
        '<div class="ob-scroll"><div class="ob-pane" id="ob-pane"></div></div>' +
        '<footer class="ob-foot">' +
          '<button type="button" class="ob-ghost" id="ob-back">Back</button>' +
          '<div class="ob-dots" id="ob-dots" aria-hidden="true"></div>' +
          '<span class="ob-count" id="ob-count"></span>' +
          '<button type="button" class="ob-primary" id="ob-next">Continue</button>' +
        '</footer>' +
      '</section>';
    document.body.appendChild(root);
    els.root = root;
    els.pane = root.querySelector('#ob-pane');
    els.back = root.querySelector('#ob-back');
    els.next = root.querySelector('#ob-next');
    els.skip = root.querySelector('#ob-skip');
    els.count = root.querySelector('#ob-count');
    els.dots = root.querySelector('#ob-dots');
    els.railSteps = Array.prototype.slice.call(root.querySelectorAll('.ob-step'));

    els.next.addEventListener('click', next);
    els.back.addEventListener('click', back);
    els.skip.addEventListener('click', function () { close('skipped'); });
    els.railSteps.forEach(function (li, i) {
      // Done steps can be revisited by clicking them; later ones not yet.
      li.addEventListener('click', function () { if (i < state.index) present(i); });
    });
    els.pane.addEventListener('click', onPaneClick);
    els.pane.addEventListener('change', onPaneChange);
  }

  function setAppInert(on) {
    var app = document.getElementById('app');
    if (!app) return;
    try { app.inert = !!on; } catch (e) { /* older Chromium: nothing to do */ }
  }

  // ── step panes ─────────────────────────────────────────────────────────

  function paneWelcome() {
    var name = M.firstName(state.user);
    return '<div class="ob-hero">' +
      '<div class="ob-hero-mark">' + icon('mark', 76) + '</div>' +
      '<p class="ob-kicker">' + (name ? 'Hi ' + esc(name) + ',' : 'Hi,') + '</p>' +
      '<h1 class="ob-title" id="ob-title">I’m aanya. I get things done for you.</h1>' +
      '<p class="ob-lead">Ask in plain words. I work inside your apps, on your Mac and across the web, and come back when it’s done. A couple of minutes now and I’ll know what you need.</p>' +
      '<ul class="ob-points">' +
        '<li><span class="ob-point-ic">' + icon('task', 16) + '</span><span><b>The work, not just an answer.</b> Reply to the email, book the slot, fix the file.</span></li>' +
        '<li><span class="ob-point-ic">' + icon('shield', 16) + '</span><span><b>Your ok before anything you can’t undo.</b> Sending, paying, deleting — I show you first.</span></li>' +
        '<li><span class="ob-point-ic">' + icon('sparkle', 16) + '</span><span><b>I remember, and you can see all of it.</b> Everything I keep about you is yours to read, fix or delete.</span></li>' +
      '</ul>' +
    '</div>';
  }

  function paneInterests() {
    var tiles = M.INTERESTS.map(function (it) {
      var on = state.interests.indexOf(it.id) !== -1;
      return '<button type="button" class="ob-tile' + (on ? ' is-on' : '') + '" data-interest="' + esc(it.id) + '" aria-pressed="' + (on ? 'true' : 'false') + '">' +
        '<span class="ob-tile-ic">' + icon(it.icon, 18) + '</span>' +
        '<span class="ob-tile-text"><span class="ob-tile-label">' + esc(it.label) + '</span><span class="ob-tile-sub">' + esc(it.sub) + '</span></span>' +
        '<span class="ob-tile-check">' + icon('check', 13) + '</span>' +
      '</button>';
    }).join('');
    return '<div class="ob-head">' +
      '<p class="ob-kicker">Step 2</p>' +
      '<h1 class="ob-title" id="ob-title">What do you want a hand with?</h1>' +
      '<p class="ob-lead">Pick anything that fits. It only shapes what I suggest first — you can ask me for the rest whenever.</p>' +
    '</div>' +
    '<div class="ob-tiles" role="group" aria-label="What you need">' + tiles + '</div>';
  }

  function logoHtml(app) {
    var url = APPS ? APPS.safeLogoUrl(app.logo) : '';
    if (url) return '<img class="ob-app-logo" src="' + esc(url) + '" alt="" loading="lazy" referrerpolicy="no-referrer" data-logo="1">';
    return '<span class="ob-app-logo ob-app-logo-fallback">' + icon('link', 16) + '</span>';
  }

  function appRowHtml(app) {
    var f = state.apps.flows[app.slug] || { phase: 'idle' };
    var status = app.status;
    var right = '';
    var note = '';
    if (f.phase === 'waiting') {
      right = '<span class="ob-app-wait"><span class="ob-spin" aria-hidden="true"></span>Waiting for you</span>' +
        '<button type="button" class="ob-app-btn ob-app-cancel" data-act="cancel" data-slug="' + esc(app.slug) + '">Cancel</button>';
      note = 'Finish signing in in the browser window that just opened.';
    } else if (f.phase === 'busy') {
      right = '<span class="ob-app-wait"><span class="ob-spin" aria-hidden="true"></span>Opening…</span>';
    } else if (status === 'connected') {
      right = '<span class="ob-app-done">' + icon('check', 14) + 'Connected</span>';
    } else {
      var label = (APPS && APPS.connectLabel(status)) || 'Connect';
      right = '<button type="button" class="ob-app-btn" data-act="connect" data-slug="' + esc(app.slug) + '">' + esc(label) + '</button>';
      if (f.phase === 'failed') note = 'That didn’t go through. Try again, or come back to it later in Connectors.';
      else if (f.phase === 'timeout') note = 'Still waiting on the sign-in — it’ll show as connected once you finish it.';
      else if (f.error) note = f.error;
    }
    return '<li class="ob-app' + (status === 'connected' ? ' is-connected' : '') + '" data-slug="' + esc(app.slug) + '">' +
      logoHtml(app) +
      '<span class="ob-app-text"><span class="ob-app-name">' + esc(app.name) + '</span>' +
        '<span class="ob-app-cat">' + esc(app.category || '') + '</span></span>' +
      '<span class="ob-app-right">' + right + '</span>' +
      (note ? '<span class="ob-app-note">' + esc(note) + '</span>' : '') +
    '</li>';
  }

  function paneApps() {
    var a = state.apps;
    var body;
    if (!a.loaded && a.loading) {
      body = '<ul class="ob-apps">' + new Array(7).join('<li class="ob-app is-skel"><span class="ob-app-logo ob-skel"></span><span class="ob-app-text"><span class="ob-skel ob-skel-line"></span><span class="ob-skel ob-skel-line short"></span></span><span class="ob-skel ob-skel-btn"></span></li>') + '</ul>';
    } else if (a.error || !a.configured) {
      body = '<div class="ob-note">' +
        '<span class="ob-note-ic">' + icon('wifiOff', 16) + '</span>' +
        '<span>' + (a.configured
          ? 'I couldn’t reach the app list right now. Nothing is lost — you can connect apps any time from Connectors in the sidebar.'
          : 'App connections aren’t set up on this server yet. You can still ask me for anything on your Mac and the web.') + '</span>' +
        (a.configured ? '<button type="button" class="ob-link" data-act="retry-apps">Try again</button>' : '') +
      '</div>';
    } else if (!a.shown.length) {
      body = '<div class="ob-note"><span>No apps to show right now. You can browse all of them in Connectors.</span></div>';
    } else {
      body = '<ul class="ob-apps">' + a.shown.map(appRowHtml).join('') + '</ul>';
    }
    var n = connectedApps().length;
    return '<div class="ob-head">' +
      '<p class="ob-kicker">Step 3' + (n ? ' · ' + n + ' connected' : '') + '</p>' +
      '<h1 class="ob-title" id="ob-title">Connect the apps you live in</h1>' +
      '<p class="ob-lead">Each one opens a sign-in in your browser. I only get what you approve there, and you can add or remove apps later in Connectors.</p>' +
    '</div>' + body +
    '<p class="ob-more"><button type="button" class="ob-link" data-act="open-connectors">Browse all 1,500+ apps in Connectors ' + icon('chevron', 13) + '</button></p>';
  }

  function permPill(status) {
    var label = M.permissionLabel(status);
    var cls = status === 'granted' ? 'is-ok' : (status === 'denied' || status === 'restricted') ? 'is-off' : '';
    return '<span class="ob-pill ' + cls + '">' + (status === 'granted' ? icon('check', 12) : '') + esc(label) + '</span>';
  }

  function paneAccess() {
    var p = state.perms;
    var mac = p.platform === 'darwin' || p.platform === '';
    var micAction = '';
    if (p.microphone === 'not-determined' || p.microphone === 'unknown') {
      micAction = '<button type="button" class="ob-app-btn" data-act="ask-mic">Allow microphone</button>';
    } else if (p.microphone === 'denied') {
      micAction = '<button type="button" class="ob-app-btn" data-act="open-settings" data-pane="microphone">Open System Settings</button>';
    }
    var screenAction = p.screen === 'granted' ? '' :
      '<button type="button" class="ob-app-btn" data-act="open-settings" data-pane="screen">Open System Settings</button>';
    return '<div class="ob-head">' +
      '<p class="ob-kicker">Step 4</p>' +
      '<h1 class="ob-title" id="ob-title">' + 'Let me see what you see' + '</h1>' +
      '<p class="ob-lead">Optional. Allow it now or later — I work fine without it.</p>' +
    '</div>' +
    '<ul class="ob-rows">' +
      // Voice is hidden for now, for everyone: flip VOICE_HIDDEN to bring the row back.
      (VOICE_HIDDEN ? '' : '<li class="ob-row">' +
        '<span class="ob-row-ic">' + icon('activity', 18) + '</span>' +
        '<span class="ob-row-text"><span class="ob-row-title">Voice</span>' +
          '<span class="ob-row-sub">Say “aanya” from anywhere and just talk. A small bar at the top of your screen shows when I’m listening.</span>' +
          (mac ? '<span class="ob-row-status">Microphone: ' + permPill(p.microphone) + micAction + '</span>' : '') +
        '</span>' +
        '<label class="ob-switch" for="ob-voice"><input type="checkbox" id="ob-voice" ' + (state.voiceOn ? 'checked' : '') + '><span class="ob-switch-track" aria-hidden="true"></span></label>' +
      '</li>') +
      '<li class="ob-row">' +
        '<span class="ob-row-ic">' + icon('eye', 18) + '</span>' +
        '<span class="ob-row-text"><span class="ob-row-title">Screen</span>' +
          '<span class="ob-row-sub">Ask “what’s this error?” and I’ll look at what’s on your screen — only when you ask, never on my own.</span>' +
          (mac ? '<span class="ob-row-status">Screen Recording: ' + permPill(p.screen) + screenAction + '</span>' : '') +
        '</span>' +
      '</li>' +
      '<li class="ob-row">' +
        '<span class="ob-row-ic">' + icon('globe', 18) + '</span>' +
        '<span class="ob-row-text"><span class="ob-row-title">My own browser</span>' +
          '<span class="ob-row-sub">I browse in a Chrome window of my own. Sign in to a site there once and I can use it for you from then on.</span>' +
          '<span class="ob-row-status"><button type="button" class="ob-app-btn" data-act="open-browser">Open aanya’s browser</button></span>' +
        '</span>' +
      '</li>' +
    '</ul>';
  }

  var VOICE_HIDDEN = true;
  // Teach aanya is hidden for now; Developer mode still shows it.
  function showHidden() { return document.body.classList.contains('dev-mode'); }

  function paneHow() {
    var cards = [
      { ic: 'office', t: 'I work in the background', b: 'Hand me something long and keep chatting. Each step shows in plain words, and I report back the moment it’s done.' },
      { ic: 'shield', t: 'I ask before anything you can’t undo', b: 'Sending, paying, deleting, publishing. I show you exactly what will happen and wait for your yes.' },
      { ic: 'user', t: 'You can see what I remember', b: 'Everything I keep about you lives in Memory, in the sidebar. Edit it, delete it, or tell me I’ve got it wrong.' },
    ];
    if (showHidden()) cards.push({ ic: 'resume', t: 'Teach me by showing', b: 'Record yourself doing something once in Teach aanya, and I’ll do it your way next time.' });
    return '<div class="ob-head">' +
      '<p class="ob-kicker">Step 5</p>' +
      '<h1 class="ob-title" id="ob-title">A few things worth knowing</h1>' +
      '<p class="ob-lead">How I work, in ' + (cards.length === 4 ? 'four' : 'three') + ' lines.</p>' +
    '</div>' +
    '<div class="ob-cards">' + cards.map(function (c, i) {
      return '<div class="ob-card" style="--i:' + i + '"><span class="ob-card-ic">' + icon(c.ic, 18) + '</span><span class="ob-card-t">' + c.t + '</span><span class="ob-card-b">' + c.b + '</span></div>';
    }).join('') + '</div>';
  }

  function paneDone() {
    var name = M.firstName(state.user);
    var connected = connectedApps();
    var prompts = M.starterPrompts(state.interests, connected.map(function (a) { return a.slug; }));
    var chips = prompts.map(function (p, i) {
      return '<button type="button" class="ob-prompt" data-act="prompt" data-text="' + esc(p.text) + '" style="--i:' + i + '">' +
        '<span class="ob-prompt-ic">' + icon('chat', 15) + '</span><span>' + esc(p.text) + '</span></button>';
    }).join('');
    return '<div class="ob-hero ob-hero-done">' +
      '<div class="ob-hero-mark ob-hero-mark-sm">' + icon('mark', 56) + '</div>' +
      '<h1 class="ob-title" id="ob-title">You’re set' + (name ? ', ' + esc(name) : '') + '.</h1>' +
      '<p class="ob-summary">' + esc(M.summary({ connectedCount: connected.length, voiceOn: state.voiceOn, screenAllowed: state.perms.screen === 'granted' })) + '</p>' +
      '<p class="ob-lead">Try one of these, or ask me anything in your own words.</p>' +
      '<div class="ob-prompts">' + chips + '</div>' +
    '</div>';
  }

  var PANES = { welcome: paneWelcome, interests: paneInterests, apps: paneApps, access: paneAccess, how: paneHow, done: paneDone };
  var NEXT_LABEL = { welcome: 'Set me up', interests: 'Continue', apps: 'Continue', access: 'Continue', how: 'Continue', done: 'Start chatting' };

  // ── presenting a step ──────────────────────────────────────────────────

  function present(i, dir) {
    state.index = Math.min(Math.max(i, 0), M.STEPS.length - 1);
    var step = currentStep();
    els.root.setAttribute('data-step', step.id);
    paint(dir, true);
    els.railSteps.forEach(function (li, k) {
      li.classList.toggle('is-current', k === state.index);
      li.classList.toggle('is-done', k < state.index);
      li.setAttribute('aria-current', k === state.index ? 'step' : 'false');
    });
    els.back.hidden = state.index === 0;
    els.next.textContent = NEXT_LABEL[step.id] || 'Continue';
    els.count.textContent = (state.index + 1) + ' of ' + M.STEPS.length;
    els.dots.innerHTML = M.STEPS.map(function (_s, k) {
      return '<span class="ob-dot' + (k === state.index ? ' on' : k < state.index ? ' done' : '') + '"></span>';
    }).join('');
    els.skip.hidden = step.id === 'done';
    // Pre-fetch what the next steps need so they open instantly.
    if (step.id === 'interests' || step.id === 'welcome') loadApps();
    if (step.id === 'apps' || step.id === 'access' || step.id === 'how') refreshPerms();
    // Focus the pane itself (not the button): screen readers read the new
    // title, Tab reaches the first control, and no focus ring is painted on
    // a button nobody has tabbed to yet.
    els.pane.tabIndex = -1;
    try { els.pane.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    var scroll = els.root.querySelector('.ob-scroll');
    if (scroll) scroll.scrollTop = 0;
  }

  // Redraw the current pane. Only a STEP change (`animate`) replays the
  // slide-in; a repaint because data arrived (apps loaded, a permission
  // answered) must not make the page move under the person's eyes.
  function paint(dir, animate) {
    var step = currentStep();
    var html = PANES[step.id] ? PANES[step.id]() : '';
    els.pane.innerHTML = html;
    els.pane.classList.remove('dir-back');
    if (dir === 'back') els.pane.classList.add('dir-back');
    if (animate && !reducedMotion()) {
      els.pane.style.animation = 'none';
      void els.pane.offsetWidth; // restart the enter animation
      els.pane.style.animation = '';
    } else if (!animate) {
      els.pane.style.animation = 'none';
    }
    Array.prototype.forEach.call(els.pane.querySelectorAll('img[data-logo]'), function (img) {
      img.addEventListener('error', function () {
        var span = document.createElement('span');
        span.className = 'ob-app-logo ob-app-logo-fallback';
        span.innerHTML = icon('link', 16);
        img.replaceWith(span);
      }, { once: true });
    });
  }

  function repaintApp(slug) {
    if (currentStep().id !== 'apps') return;
    var li = els.pane.querySelector('.ob-app[data-slug="' + slug.replace(/"/g, '') + '"]');
    var app = state.apps.all.filter(function (a) { return a.slug === slug; })[0];
    if (!li || !app) { paint(); return; }
    var tmp = document.createElement('ul');
    tmp.innerHTML = appRowHtml(app);
    li.replaceWith(tmp.firstElementChild);
    var k = els.pane.querySelector('.ob-kicker');
    var n = connectedApps().length;
    if (k) k.textContent = 'Step 3' + (n ? ' · ' + n + ' connected' : '');
  }

  // ── events ─────────────────────────────────────────────────────────────

  function onPaneClick(e) {
    var tile = e.target.closest && e.target.closest('.ob-tile');
    if (tile && els.pane.contains(tile)) { toggleInterest(tile.getAttribute('data-interest'), tile); return; }
    var btn = e.target.closest && e.target.closest('[data-act]');
    if (!btn || !els.pane.contains(btn)) return;
    var act = btn.getAttribute('data-act');
    var slug = btn.getAttribute('data-slug');
    if (act === 'connect') connectApp(slug);
    else if (act === 'cancel') cancelConnect(slug);
    else if (act === 'retry-apps') { state.apps.loaded = false; state.apps.error = null; loadApps(); paint(); }
    else if (act === 'open-connectors') { close('completed'); if (window.AanyaConnectors && window.AanyaConnectors.open) { try { window.AanyaConnectors.open(); } catch (err) { /* ignore */ } } }
    else if (act === 'ask-mic') askMic(btn);
    else if (act === 'open-settings') { if (B() && B().permissionsOpenSettings) B().permissionsOpenSettings({ pane: btn.getAttribute('data-pane') }); }
    else if (act === 'open-browser') { if (B() && B().openAanyaBrowser) { B().openAanyaBrowser(); toast('Opening aanya’s browser…'); } }
    else if (act === 'prompt') startWith(btn.getAttribute('data-text'));
  }

  function onPaneChange(e) {
    if (e.target && e.target.id === 'ob-voice') setVoice(!!e.target.checked);
  }

  function toggleInterest(id, tile) {
    if (!M.INTEREST_BY_ID[id]) return;
    var at = state.interests.indexOf(id);
    if (at === -1) state.interests.push(id); else state.interests.splice(at, 1);
    var on = at === -1;
    tile.classList.toggle('is-on', on);
    tile.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  function onKey(e) {
    if (!state.open) return;
    var tag = e.target && e.target.tagName;
    var typing = tag === 'INPUT' || tag === 'TEXTAREA' || (e.target && e.target.isContentEditable);
    if (typing) return;
    if (e.key === 'ArrowRight') { e.preventDefault(); next(); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); back(); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); /* deliberate: Skip is a button, not a reflex */ }
  }

  // ── apps ───────────────────────────────────────────────────────────────

  function loadApps() {
    var a = state.apps;
    if (a.loaded || a.loading) return Promise.resolve();
    if (!APPS) { a.loaded = true; a.error = 'unavailable'; return Promise.resolve(); }
    a.loading = true;
    return request('GET', APPS.appsPath({ limit: 60 }))
      .then(function (data) {
        var norm = APPS.normalizeAppsResponse(data);
        a.loading = false;
        a.loaded = true;
        a.configured = norm.configured;
        a.error = null;
        a.all = norm.apps;
        a.shown = M.rankApps(a.all, state.interests, { limit: APPS_LIMIT });
        if (state.open && currentStep().id === 'apps') paint();
      })
      .catch(function (err) {
        a.loading = false;
        a.loaded = true;
        a.error = (err && err.message) || 'failed';
        if (state.open && currentStep().id === 'apps') paint();
      });
  }

  function flow(slug) {
    if (!state.apps.flows[slug]) state.apps.flows[slug] = { phase: 'idle', poller: null, error: null };
    return state.apps.flows[slug];
  }

  function setApp(fresh) {
    if (!fresh || !fresh.slug) return;
    state.apps.all = APPS.replaceApp(state.apps.all, fresh);
    state.apps.shown = state.apps.shown.map(function (a) { return a.slug === fresh.slug ? fresh : a; });
  }

  function connectApp(slug) {
    var app = state.apps.all.filter(function (a) { return a.slug === slug; })[0];
    if (!app) return;
    var f = flow(slug);
    if (f.phase === 'busy' || f.phase === 'waiting') return;
    if (f.poller) { f.poller.cancel(); f.poller = null; }
    f.phase = 'busy';
    f.error = null;
    repaintApp(slug);
    var initialStatus = app.status;
    request('POST', APPS.appPath(slug, 'connect'), {}, POST_TIMEOUT_MS)
      .then(function (data) {
        var url = data && data.redirect_url ? String(data.redirect_url) : '';
        if (!/^https:\/\//i.test(url)) {
          f.phase = 'idle';
          f.error = 'That didn’t work. Please try again.';
          repaintApp(slug);
          return;
        }
        var target = { accountId: data.account_id ? String(data.account_id) : null, name: data.name ? String(data.name) : null };
        f.accountId = target.accountId; // so Cancel can remove the sign-in it started
        openExternal(url);
        f.poller = APPS.createConnectPoller({
          initialStatus: initialStatus,
          pick: (target.accountId || target.name) ? function (fresh) { return APPS.pickAccount(fresh, target.accountId, target.name); } : null,
          fetchStatus: function () { return request('GET', APPS.appPath(slug)).then(function (d) { return APPS.normalizeApp(d); }); },
          onChange: function (phase, fresh) {
            f.phase = phase === 'cancelled' ? 'idle' : phase;
            if (fresh && fresh.slug === slug) setApp(fresh);
            if (phase !== 'waiting') f.poller = null;
            if (phase === 'connected') toast(app.name + ' connected');
            if (currentStep().id === 'apps') repaintApp(slug);
            else if (currentStep().id === 'done' && phase === 'connected') paint();
          },
        });
        f.poller.start();
      })
      .catch(function (err) {
        f.phase = 'idle';
        var msg = err && err.message ? String(err.message) : '';
        f.error = /timed out|unreachable|offline/i.test(msg) ? 'I couldn’t reach the server. Try again in a moment.' : 'That didn’t work. Please try again.';
        repaintApp(slug);
      });
  }

  function cancelConnect(slug) {
    var f = flow(slug);
    if (f.poller) { f.poller.cancel(); f.poller = null; }
    f.phase = 'idle';
    repaintApp(slug);
    // The sign-in this Connect started is an account "waiting for you" on
    // the server; left alone it sits in Connectors as a dead entry (then
    // "Expired") forever. Remove it, best-effort, and refresh the row.
    var accountId = f.accountId;
    f.accountId = null;
    if (!accountId) return;
    request('POST', APPS.appPath(slug, 'disconnect'), { account_id: accountId }, POST_TIMEOUT_MS)
      .then(function () { return request('GET', APPS.appPath(slug)); })
      .then(function (d) { var fresh = APPS.normalizeApp(d); if (fresh && fresh.slug === slug) { setApp(fresh); if (currentStep().id === 'apps') repaintApp(slug); } })
      .catch(function () { /* it will show in Connectors, where it can be removed */ });
  }

  function stopAllPolls() {
    Object.keys(state.apps.flows).forEach(function (slug) {
      var f = state.apps.flows[slug];
      if (f.poller) { try { f.poller.cancel(); } catch (e) { /* ignore */ } f.poller = null; }
      f.phase = 'idle';
    });
  }

  // ── access ─────────────────────────────────────────────────────────────

  function refreshPerms() {
    if (!(B() && typeof B().permissionsGet === 'function')) return Promise.resolve();
    return B().permissionsGet().then(function (p) {
      if (!p) return;
      var changed = p.microphone !== state.perms.microphone || p.screen !== state.perms.screen;
      state.perms = { microphone: p.microphone || 'unknown', screen: p.screen || 'unknown', platform: p.platform || '' };
      if (changed && state.open && currentStep().id === 'access') paint();
    }).catch(function () { /* the pills just say Unknown */ });
  }

  function askMic(btn) {
    if (!(B() && typeof B().permissionsAskMic === 'function')) return;
    if (btn) { btn.disabled = true; btn.textContent = 'Asking…'; }
    B().permissionsAskMic().then(function (r) {
      state.perms.microphone = (r && r.status) || state.perms.microphone;
      if (state.open && currentStep().id === 'access') paint();
    }).catch(function () { if (state.open) paint(); });
  }

  function setVoice(on) {
    state.voiceOn = on;
    if (!(B() && typeof B().settingsSet === 'function')) return;
    B().settingsSet({ voiceNotch: on }).then(function () {
      if (on) { toast('Voice is on — say “aanya” to talk'); refreshPerms(); }
    }).catch(function () {
      state.voiceOn = !on;
      var cb = els.pane.querySelector('#ob-voice');
      if (cb) cb.checked = !on;
      toast('Couldn’t change the voice setting right now.');
    });
  }

  // ── finishing ──────────────────────────────────────────────────────────

  // The "what you need" answer becomes one memory, once per distinct wording,
  // through the same dedup path the remember tool uses.
  function saveInterestsMemory() {
    var text = M.interestsSentence(state.interests);
    if (!text || text === state.memorySaved) return;
    state.memorySaved = text;
    request('POST', '/memory/items', { text: text, type: 'user' }, POST_TIMEOUT_MS).catch(function () { state.memorySaved = null; });
  }

  function startWith(text) {
    close('completed');
    if (window.AanyaChat && typeof window.AanyaChat.startWith === 'function') {
      try { window.AanyaChat.startWith(text); } catch (e) { /* ignore */ }
    }
  }

  function show(payload) {
    build();
    payload = payload || {};
    if (state.open) close(null);
    state.open = true;
    state.userKey = payload.userKey || null;
    state.source = payload.source || null;
    state.user = payload.user || null;
    state.interests = M.normalizeInterests(payload.interests || []);
    state.memorySaved = null;
    state.index = 0;
    state.apps = { loaded: false, loading: false, error: null, configured: true, all: [], shown: [], flows: {} };
    state.perms = { microphone: 'unknown', screen: 'unknown', platform: '' };
    if (B() && typeof B().settingsGet === 'function') {
      B().settingsGet().then(function (s) { state.voiceOn = !!(s && s.voiceNotch); if (state.open && currentStep().id === 'access') paint(); }).catch(function () {});
    }
    els.root.hidden = false;
    els.root.classList.add('is-open');
    setAppInert(true);
    if (!state.onKey) { state.onKey = onKey; document.addEventListener('keydown', state.onKey, true); }
    present(0);
    refreshPerms();
    return true;
  }

  /**
   * Close. `outcome` 'completed' | 'skipped' is reported to main (and the
   * interests saved as a memory); null closes without reporting (sign-out).
   */
  function close(outcome) {
    if (!state.open) return;
    state.open = false;
    stopAllPolls();
    if (outcome) saveInterestsMemory();
    els.root.classList.remove('is-open');
    els.root.hidden = true;
    setAppInert(false);
    if (state.onKey) { document.removeEventListener('keydown', state.onKey, true); state.onKey = null; }
    if (outcome && B() && typeof B().onboardingMark === 'function') {
      B().onboardingMark({ outcome: outcome, userKey: state.userKey, interests: state.interests.slice() })
        .catch(function () { /* bookkeeping only */ });
    }
    if (outcome === 'skipped') toast('You can set up any time from the aanya menu');
  }

  function next() {
    if (!state.open) return;
    if (state.index >= M.STEPS.length - 1) { close('completed'); return; }
    if (currentStep().id === 'interests') {
      state.apps.shown = M.rankApps(state.apps.all, state.interests, { limit: APPS_LIMIT });
    }
    present(state.index + 1);
  }

  function back() {
    if (!state.open || state.index === 0) return;
    present(state.index - 1, 'back');
  }

  /** The real post-boot entry point: ask main, show only if it says so. */
  function boot(ctx) {
    if (!(B() && typeof B().onboardingGet === 'function')) return Promise.resolve(false);
    return B().onboardingGet({}).then(function (payload) {
      if (!payload || !payload.show) return false;
      return show({ userKey: payload.userKey, interests: payload.interests, source: payload.reason, user: ctx && ctx.user });
    }).catch(function () { return false; }); // never let setup break a launch
  }

  /** The "user asked for it" path — the aanya menu / Settings. */
  function replay(ctx) {
    if (!(B() && typeof B().onboardingGet === 'function')) return Promise.resolve(false);
    return B().onboardingGet({ force: true }).then(function (payload) {
      if (!payload || !payload.show) { toast('Sign in first to run setup'); return false; }
      return show({ userKey: payload.userKey, interests: payload.interests, source: 'menu', user: ctx && ctx.user });
    }).catch(function () { return false; });
  }

  function getState() {
    return {
      open: state.open,
      index: state.index,
      total: M.STEPS.length,
      stepId: state.open ? currentStep().id : null,
      interests: state.interests.slice(),
      apps: state.apps.shown.map(function (a) { return { slug: a.slug, status: a.status, phase: (state.apps.flows[a.slug] || {}).phase || 'idle' }; }),
      appsLoaded: state.apps.loaded,
      appsError: state.apps.error,
      perms: Object.assign({}, state.perms),
      voiceOn: state.voiceOn,
      source: state.source,
    };
  }

  window.AanyaOnboarding = {
    __installed: true,
    boot: boot,
    replay: replay,
    show: show,
    close: close,
    next: next,
    back: back,
    skip: function () { close('skipped'); },
    getState: getState,
    _debug: { state: state, els: els, present: present, paint: paint, loadApps: loadApps },
  };
})();
