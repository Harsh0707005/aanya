/* aanya desktop renderer — state, views, IPC routing */
(function () {
  'use strict';

  const $ = (sel, el = document) => el.querySelector(sel);
  const $$ = (sel, el = document) => [...el.querySelectorAll(sel)];
  const escapeHtml = (s) => AanyaMarkdown.escapeHtml(s);

  const state = {
    settings: null,
    auth: null, // { mode, user, reachable, persisted, serverUrl }
    appBooted: false,
    conversations: [],
    // Open questions aanya asked (ask_user): id -> input row (orchestrator/user_input.py).
    inputs: new Map(),
    // Monitor runs happening now / just finished (GET /monitors/runs), and the one open, if any.
    monitorRuns: new Map(),
    monitorView: null,
    total: 0,
    hasMore: false,
    offset: 0,
    filter: '',
    currentId: null,
    // Bumped every time the visible conversation changes (newChat / openConversation).
    // sendMessage() captures this before any await; if it's moved on by the time
    // a network round trip resolves (the user switched views while we were still
    // creating a new conversation), we must NOT go on to hijack whatever they're
    // now looking at — see sendMessage()'s use of it below.
    viewToken: 0,
    messages: [], // hydrated exchange pairs for current convo
    processing: false,
    loadingList: false,
    // Set when the last conversation-list load failed; cleared on success.
    // { kind: 'offline'|'unreachable'|'expired'|'error', message }
    listError: null,
    moreError: false, // a "load more" page failed (rows already loaded stay)
    connState: 'ok', // last computeConnState() — for change detection only
    loadingMessages: false,
    serverOk: null,
    // The server answered but rejected our credential since we last succeeded
    // (401/403). Feeds computeConnState() so the header can't say "Connected"
    // next to a "your sign-in expired" error.
    authRejected: false,
    serverInfo: null,
    wsState: 'connecting',
    streams: new Map(), // requestId -> { conversationId, messageEl, answered, startedAt, steps }
    // Rows of the Live tab = the COMMAND LOG (GET /logs/stream), not the
    // server brain's thinking lines. Capped at 500, mirrors the DOM.
    liveLines: [],
    cmdLog: { scope: null, streamId: null, seq: 0, ids: new Set(), note: '', gotRows: false },
    tasks: new Map(), // id -> summary
    // True once a snapshot or a successful GET /tasks has filled the map.
    // Opening the Tasks tab after that only re-renders — it does not refetch.
    tasksHydrated: false,
    // taskId -> conversationId, learned from any event that names both.
    // Authoritative regardless of which process/session first created that
    // LOCAL task id — local ids (t1, t2, ...) reset and collide across a
    // server restart, so DOM presence alone isn't a safe way to decide a
    // live update belongs to the conversation currently on screen.
    taskOwners: new Map(),
    activityUnread: 0,
    activityTab: 'live',
    ctxConvoId: null,
    lockCountdown: null,
    update: null, // last update:status payload
    device: null, // last device:status payload (local IPC only)
    updatePanelOpen: false,
    // Attachments staged in the composer, not yet sent — survives view
    // switches / re-renders / settings open-close on purpose (see
    // renderAttachStrip); cleared only by a successful sendMessage() or an
    // explicit remove/clear. { localId, name, size, path, previewUrl,
    // meta, uploading, error }
    staged: [],
    dragDepth: 0,
  };

  const PAGE = 30;
  // New-chat cards: personal ones from GET /suggestions (orchestrator/
  // suggestions.py — drawn from memory and recent work), shown instantly from
  // the last set this Mac saw, then refreshed. These are only the fallback.
  const SUGGESTIONS = [
    { text: 'What can you help me with?', icon: 'chat' },
    { text: 'Summarize what I worked on this week', icon: 'doc' },
    { text: 'What\u2019s on my calendar today?', icon: 'calendar' },
    { text: 'Find something on the web for me', icon: 'search' },
  ];
  const SUGGESTIONS_KEY = 'aanya.suggestions.v1';
  const SUGGESTION_ICONS = {
    continue: 'resume', mail: 'mail', calendar: 'calendar', code: 'fileCode', search: 'search',
    folder: 'folder', chart: 'chart', doc: 'fileText', task: 'task', chat: 'chat', globe: 'globe',
  };

  // ── API helpers ──────────────────────────────────────────────
  async function api(method, path, { query, body } = {}) {
    try {
      const res = await window.aanya.apiRequest({ method, path, query, body });
      return res.data;
    } catch (err) {
      const e = normalizeIpcError(err);
      throw e;
    }
  }

  function normalizeIpcError(err) {
    // Prefer structured fields; fall back to the AANYA_API_ERROR: JSON prefix
    // main.js embeds (Electron often strips custom Error props on invoke).
    let kind = err.kind;
    let status = err.status;
    let message = err.message || 'Request failed';
    let raw = err.raw || err.message;
    const m = typeof message === 'string' && message.match(/^AANYA_API_ERROR:(.+)$/s);
    if (m) {
      try {
        const p = JSON.parse(m[1]);
        kind = p.kind || kind;
        status = p.status !== undefined ? p.status : status;
        message = p.message || message;
        raw = p.raw || raw;
      } catch { /* keep message */ }
    }
    // An error that crossed the IPC boundary unwrapped arrives as
    // "Error invoking remote method 'api:request': ApiError: <message>".
    // Never show that prefix to a person.
    if (typeof message === 'string') {
      message = message
        .replace(/^Error invoking remote method '[^']*':\s*/, '')
        .replace(/^[A-Za-z]*Error:\s*/, '');
    }
    if (!kind) {
      kind = /sign-in expired/i.test(message) ? 'auth'
        : /Can't reach|Couldn.t reach|unreachable|fetch failed/i.test(message) ? 'unreachable'
        : /locked/i.test(message) ? 'locked'
        : 'http';
    }
    return { kind, status, message, raw };
  }

  // ── Bootstrap ────────────────────────────────────────────────
  async function init() {
    // The mirror of still-running work follows whatever message is newest.
    try {
      const mi = document.getElementById('messages-inner');
      if (mi) new MutationObserver(scheduleLiveTail).observe(mi, { childList: true });
    } catch { /* the chat works without it */ }
    wireIcons();
    wireDom();
    wireIpc();
    wireKeys();
    wireSignIn();
    wireProfile();
    wireAttachments();
    wireWalkthrough();
    AanyaFiles.init({
      toast,
      fmtClock,
      onNeedPanel: showOpenedTab,
      onCountChange: onOpenedCountChange,
      conversationTitle,
      jumpToOrigin,
    });

    state.settings = await window.aanya.settingsGet();
    // Init after the FIRST settings load and before #app is ever shown, so the
    // persisted widths are on the very first paint (no flash of default width).
    AanyaSidebars.init({ getSettings: () => state.settings, applySettings });
    applySettings(state.settings);

    const auth = await window.aanya.authStatus();
    await applyAuthStatus(auth);

    wireUpdateUi();
  }

  /**
   * Post-auth bootstrap — conversations, office, health. Runs exactly once
   * after the first successful sign-in / legacy resolve in this process.
   */
  async function bootApp() {
    if (state.appBooted) return;
    state.appBooted = true;

    $('#app').hidden = false;
    $('#signin').hidden = true;

    initOffice(state.settings);
    startCmdLog();

    const health = await window.aanya.serverHealth();
    handleHealth(health);
    updateConnUi();
    // Booted from a stored session main could not verify (server was down),
    // but the server answers now: finish signing in so the socket connects.
    if (health && health.ok && state.auth && state.auth.reachable === false) {
      onConnectionRestored({ force: true }).catch(() => {});
    }

    await loadConversations(true);
    loadPendingInputs();
    startMonitorRunsPoll();
    if (state.settings.lastConversationId) {
      const found = state.conversations.find((c) => c.id === state.settings.lastConversationId);
      // Restoring the last conversation at boot must not pull the user out
      // of Office mode, which they may have left the app in.
      if (found) await openConversation(found.id, { keepMode: true });
      else showEmptyChat();
    } else {
      showEmptyChat();
    }

    // Last, so the app behind it is real rather than mid-boot. First-run setup
    // (once per signed-in person; renderer/onboarding.js, main decides) takes
    // precedence: someone meeting aanya for the first time does not also need
    // "what's new". Otherwise main has already decided whether THIS profile
    // just updated onto a version with a walkthrough; when it hasn't, wtBoot
    // is a no-op.
    let onboarded = false;
    if (window.AanyaOnboarding && typeof window.AanyaOnboarding.boot === 'function') {
      try { onboarded = await window.AanyaOnboarding.boot({ user: state.auth && state.auth.user }); } catch { onboarded = false; }
    }
    if (!onboarded) await wtBoot();
  }

  async function applyAuthStatus(auth) {
    state.auth = auth || { mode: 'none' };
    setTimeout(() => refreshUsage(true), 0);
    renderProfile();

    if (!auth || auth.mode === 'none') {
      showSignIn();
      return;
    }

    // A stored session (even one main could not re-verify because the server
    // or the network is down) or legacy → enter the app. The list and message
    // area then tell the truth about the connection (computeConnState()).
    state.authRejected = false; // fresh sign-in / successful retry
    // A "sign-in expired" notice from before this sign-in is stale now.
    if ($('#top-banner').dataset.kind === 'auth') hideBanner();
    await bootApp();
  }

  function showSignIn(opts = {}) {
    $('#app').hidden = true;
    $('#signin').hidden = false;
    clearSignInError();

    renderSignInNotice(opts.offline ? 'unreachable' : null);

    setTimeout(() => {
      const email = $('#signin-email');
      if (email && !email.value) email.focus();
      else $('#signin-password') && $('#signin-password').focus();
    }, 50);
  }

  /** The aanya menu's "Set Up aanya…" and Settings' "Set up again": the
      first-run setup, on request, for the signed-in person. */
  function runSetupAgain() {
    if (!(window.AanyaOnboarding && typeof window.AanyaOnboarding.replay === 'function')) return;
    closeOverlaySurfaces();
    closeSettings();
    if (wt.open) wtClose(null);
    window.AanyaOnboarding.replay({ user: state.auth && state.auth.user }).catch(() => {});
  }

  function clearAppStateForSignOut() {
    if (wt.open) wtClose(null); // no mark: nothing changed about having seen it
    if (window.AanyaOnboarding && window.AanyaOnboarding.getState && window.AanyaOnboarding.getState().open) {
      try { window.AanyaOnboarding.close(null); } catch { /* optional surface */ }
    }
    // Wipe in-memory conversation/task state so the next user never sees it.
    state.conversations = [];
    state.total = 0;
    state.hasMore = false;
    state.offset = 0;
    state.filter = '';
    state.currentId = null;
    state.viewToken += 1;
    state.messages = [];
    state.processing = false;
    state.listError = null;
    state.moreError = false;
    state.authRejected = false;
    state.liveLines = [];
    state.tasks.clear();
    state.taskOwners.clear();
    state.activityUnread = 0;
    state.appBooted = false;
    clearStaged(); // revokes any pending preview object URLs too
    AanyaFiles.reset(); // and every opened preview: the next user must never see them

    for (const [, stream] of state.streams) {
      if (stream && stream.requestId) {
        try { window.aanya.streamAbort({ requestId: stream.requestId }); } catch { /* ignore */ }
      }
    }
    state.streams.clear();

    const convoList = $('#convo-list');
    if (convoList) convoList.innerHTML = '';
    const messagesInner = $('#messages-inner');
    if (messagesInner) messagesInner.innerHTML = '';
    const live = $('#activity-live');
    stopCmdLog();
    state.cmdLog.scope = null;
    state.cmdLog.ids.clear();
    setCmdNote('');
    if (live) live.innerHTML = activityEmpty('Nothing yet', 'Commands aanya runs on your Mac will appear here.', 'sparkle');
    const tasks = $('#activity-tasks');
    if (tasks) tasks.innerHTML = activityEmpty('No tasks right now', 'Background work will appear here while it runs.', 'office');
    const title = $('#chat-title');
    if (title) title.textContent = 'aanya';
    hideBanner();
    hideListBanner();
    renderConnNotice();
    updateActivityBadge();

    if (window.AanyaOffice && typeof AanyaOffice.reset === 'function') {
      try { AanyaOffice.reset(); } catch { /* optional */ }
    }
  }

  async function doSignOut() {
    try {
      await window.aanya.authLogout();
    } catch (err) {
      toast((err && err.message) || 'Sign out failed');
    }
    clearAppStateForSignOut();
    const auth = await window.aanya.authStatus();
    await applyAuthStatus(auth);
  }

  function wireSignIn() {
    $('#signin-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      await submitSignIn();
    });
    $('#signin-password-show').addEventListener('click', () => {
      const inp = $('#signin-password');
      const btn = $('#signin-password-show');
      const reveal = inp.type === 'password';
      inp.type = reveal ? 'text' : 'password';
      btn.innerHTML = reveal ? Icons.eyeOff(17) : Icons.eye(17);
      btn.setAttribute('aria-label', reveal ? 'Hide password' : 'Show password');
      btn.title = reveal ? 'Hide password' : 'Show password';
      inp.focus();
    });
    // A field the user is fixing stops shouting about the last attempt.
    for (const id of ['#signin-email', '#signin-password']) {
      $(id).addEventListener('input', () => {
        $(id).closest('.input-wrap').classList.remove('invalid');
        if (!$('#signin-error').hidden) clearSignInError();
      });
    }
    // The same card signs in or creates an account.
    $('#signin-signup').addEventListener('click', () => setSignInMode(signInMode === 'signup' ? 'signin' : 'signup'));
    $('#signup-done-back').addEventListener('click', () => setSignInMode('signin'));
    $('#signin-name').addEventListener('input', () => { if (!$('#signin-error').hidden) clearSignInError(); });
    $('#signin-retry').addEventListener('click', async () => {
      const auth = await window.aanya.authRetry();
      await applyAuthStatus(auth);
    });
    const signinSettings = $('#signin-open-settings');
    if (signinSettings) signinSettings.addEventListener('click', () => openSettings());
    $('#signin-theme').addEventListener('click', (e) => {
      e.stopPropagation();
      toggleTheme();
    });
  }

  // 'signin' | 'signup' | 'done' (account created, waiting for approval)
  let signInMode = 'signin';
  function setSignInMode(mode) {
    signInMode = mode;
    const up = mode === 'signup';
    const done = mode === 'done';
    clearSignInError();
    $('#signin-title').textContent = done ? 'Almost there' : up ? 'Create your account' : 'Welcome back';
    $('#signin-sub').textContent = done ? '' : up ? 'It takes a minute. New accounts are approved by hand.' : 'Sign in to pick up where you left off.';
    $('#signin-sub').hidden = done;
    $('#signin-form').hidden = done;
    $('#signup-done').hidden = !done;
    $('#signin-divider').hidden = done;
    $('#signin-signup').hidden = done;
    $('#signin-name-field').hidden = !up;
    $('#signin-password').setAttribute('autocomplete', up ? 'new-password' : 'current-password');
    $('#signin-password').placeholder = up ? 'At least 8 characters' : 'Your password';
    $('#signin-submit-label').textContent = up ? 'Create account' : 'Sign in';
    $('#signin-divider-text').textContent = up ? 'Already have an account?' : 'New to aanya?';
    $('#signin-signup-label').textContent = up ? 'Sign in instead' : 'Create an account';
    if (!done) setTimeout(() => { const f = up ? $('#signin-name') : $('#signin-email'); if (f) f.focus(); }, 30);
  }

  async function submitSignUp() {
    const name = $('#signin-name').value.trim();
    const email = $('#signin-email').value.trim();
    const password = $('#signin-password').value;
    const btn = $('#signin-submit');
    clearSignInError();
    const problem = !name ? ['#signin-name', 'Enter your name.']
      : !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email) ? ['#signin-email', 'Enter a valid email address.']
      : password.length < 8 ? ['#signin-password', 'Choose a password of at least 8 characters.'] : null;
    if (problem) {
      $(problem[0]).closest('.input-wrap').classList.add('invalid');
      showSignInError(problem[1]);
      $(problem[0]).focus();
      return;
    }
    btn.disabled = true;
    btn.classList.add('busy');
    $('#signin-submit-label').textContent = 'Creating your account…';
    try {
      const res = await window.aanya.authSignup({ name, email, password });
      if (res && res.signedIn) {
        $('#signin-password').value = '';
        setSignInMode('signin');
        state.settings = await window.aanya.settingsGet();
        applySettings(state.settings);
        await applyAuthStatus(await window.aanya.authStatus());
        return;
      }
      $('#signin-password').value = '';
      if (res && res.status === 'active') {
        // Approved at once but the automatic sign-in did not go through.
        setSignInMode('signin');
        showSignInError('Your account is ready. Sign in with the password you just chose.');
      } else {
        setSignInMode('done');
      }
    } catch (err) {
      const e = normalizeIpcError(err);
      showSignInError(e.message || 'Could not create the account.');
      if (e.status === 409) $('#signin-email').closest('.input-wrap').classList.add('invalid');
    } finally {
      btn.disabled = false;
      btn.classList.remove('busy');
      if (signInMode !== 'done') $('#signin-submit-label').textContent = signInMode === 'signup' ? 'Create account' : 'Sign in';
    }
  }

  async function submitSignIn() {
    if (signInMode === 'signup') return submitSignUp();
    const email = $('#signin-email').value.trim();
    const password = $('#signin-password').value;
    const btn = $('#signin-submit');
    clearSignInError();
    if (!email || !password) {
      const missing = !email ? '#signin-email' : '#signin-password';
      $(missing).closest('.input-wrap').classList.add('invalid');
      showSignInError(!email ? 'Enter the email you signed up with.' : 'Enter your password.');
      $(missing).focus();
      return;
    }
    btn.disabled = true;
    btn.classList.add('busy');
    $('#signin-submit-label').textContent = 'Signing in…';
    try {
      await window.aanya.authLogin({ email, password });
      $('#signin-password').value = '';
      state.settings = await window.aanya.settingsGet();
      applySettings(state.settings);
      const auth = await window.aanya.authStatus();
      await applyAuthStatus(auth);
    } catch (err) {
      const e = normalizeIpcError(err);
      showSignInError(e.message || 'Sign-in failed.');
      // A wrong-credentials answer marks the password; an unreachable server
      // is not the user's typo, so it marks nothing.
      if (e.kind === 'auth') $('#signin-password').closest('.input-wrap').classList.add('invalid');
      $('#signin-password').focus();
      $('#signin-password').select();
    } finally {
      btn.disabled = false;
      btn.classList.remove('busy');
      $('#signin-submit-label').textContent = 'Sign in';
    }
  }

  function showSignInError(msg) {
    const el = $('#signin-error');
    $('#signin-error-text').textContent = msg;
    el.hidden = false;
    // Re-trigger the shake when the same message appears twice in a row.
    el.style.animation = 'none';
    void el.offsetWidth;
    el.style.animation = '';
  }

  function clearSignInError() {
    const el = $('#signin-error');
    $('#signin-error-text').textContent = '';
    el.hidden = true;
    $$('#signin-form .input-wrap').forEach((w) => w.classList.remove('invalid'));
  }

  function wireIcons() {
    $('#btn-new-chat').innerHTML = Icons.plus();
    $('#btn-settings').innerHTML = Icons.gear();
    $('#btn-theme').innerHTML = Icons.theme();
    $('#signin-theme').innerHTML = Icons.theme();
    $('#signin-mark').innerHTML = Icons.mark(42);
    $('#signin-email-icon').innerHTML = Icons.mail(17);
    $('#signin-password-icon').innerHTML = Icons.lock(17);
    $('#signin-password-show').innerHTML = Icons.eye(17);
    $('#signin-error-icon').innerHTML = Icons.alert(16);
    $('#signin-offline-icon').innerHTML = Icons.wifiOff(16);
    $('#signin-create-arrow').innerHTML = Icons.chevron(15);
    $$('[data-chev]').forEach((el) => { el.innerHTML = Icons.chevronUp(14); });
    $('#top-banner-icon').innerHTML = Icons.alert(16);
    // Same glyph family as #btn-sidebar-toggle (`Icons.sidebar`), mirrored by
    // CSS for the right-hand panel — no analytics/chart glyph left in the chrome.
    $('#btn-activity').insertAdjacentHTML('afterbegin', Icons.sidebar());
    $('#btn-sidebar-toggle').innerHTML = Icons.sidebar();
    // Harsh wants a visible label here, not an icon-only button.
    const officeBtn = $('#btn-office');
    officeBtn.textContent = 'Office';
    officeBtn.setAttribute('aria-label', 'Office (⇧⌘O)');
    $('#office-send').innerHTML = Icons.send();
    $('#btn-send').innerHTML = Icons.send();
    $('#btn-stop').innerHTML = Icons.stop();
    $('#search-icon').innerHTML = Icons.search();
    $('#btn-attach').innerHTML = Icons.paperclip();
    $('#btn-mic').innerHTML = Icons.mic(18);
    $('#drop-overlay-mark').innerHTML = Icons.paperclip(34);
  }

  let officeReady = false;
  function applySettings(s) {
    state.settings = s;
    document.documentElement.style.setProperty('--font-chat', (s.fontSize || 15) + 'px');
    document.getElementById('app').classList.toggle('sidebar-collapsed', !s.sidebarOpen);
    document.getElementById('app').classList.toggle('activity-collapsed', !s.activityOpen);
    if (window.AanyaSidebars) AanyaSidebars.apply();
    applyTheme(s.theme);
    // AANYA_DEV_LOGS is env-driven (surfaced via settingsGet); refresh the
    // Live chrome if the flag flipped between reloads of settings.
    if (typeof renderScopeBar === 'function') renderScopeBar();
    applyDevMode(!!s.devMode);
  }

  // devMode is a persisted user setting that decides whether the Live tab
  // exists. settingsSet does not touch the DOM, so this has to.
  function applyDevMode(on) {
    // body.dev-mode is what the stylesheet keys every developer-only surface
    // off (step lists, raw logs, error details, ids). Toggling it re-shows or
    // re-hides those live, without re-rendering the conversation.
    const was = document.body.classList.contains('dev-mode');
    document.body.classList.toggle('dev-mode', on);
    if (was !== on) {
      if (profilePop.open) fillProfilePop();
      updateConnUi();
      if (window.AanyaOffice && typeof AanyaOffice.refresh === 'function') {
        try { AanyaOffice.refresh(); } catch { /* optional */ }
      }
      refreshVisibleTaskChrome();
    }
    const tab = $('#tab-live');
    if (tab) tab.hidden = !on;
    if (!on && state.activityTab === 'live') setActivityTab('tasks');
    else if ($('#activity-tasks')) renderTasks();
  }

  function initOffice(s) {
    if (!window.AanyaOffice || officeReady) return;
    officeReady = true;
    AanyaOffice.init({
      currentConversationId: () => state.currentId,
      createConversation: async (title) => {
        const created = await api('POST', '/conversations', { body: { title } });
        state.conversations.unshift({
          id: created.id,
          title: created.title || title,
          updated_at: new Date().toISOString(),
          kind: 'conversation',
        });
        renderConvoList();
        return created.id;
      },
      toast,
    });
    if (s.mode === 'office') toggleOffice(true);
  }

  function concreteTheme(theme) {
    return theme === 'dark' ? 'dark' : 'light';
  }

  function themeToggleLabel(theme) {
    return theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme';
  }

  function syncThemeToggleUi(theme) {
    const label = themeToggleLabel(theme);
    for (const id of ['#btn-theme', '#signin-theme']) {
      const el = $(id);
      if (!el) continue;
      el.title = label;
      el.setAttribute('aria-label', label);
      // The button shows what a click gives you: a sun while dark, a moon while light.
      el.innerHTML = theme === 'dark' && Icons.sun ? Icons.sun() : Icons.theme();
      el.removeAttribute('aria-haspopup');
      el.removeAttribute('aria-expanded');
    }
    $$('#set-theme button').forEach((b) => {
      const on = b.dataset.theme === theme;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function applyTheme(theme) {
    const concrete = concreteTheme(theme);
    document.documentElement.setAttribute('data-theme', concrete);
    syncThemeToggleUi(concrete);
  }

  async function setTheme(theme) {
    const concrete = concreteTheme(theme);
    const prev = concreteTheme(document.documentElement.getAttribute('data-theme'));
    applyTheme(concrete);
    try {
      const s = await window.aanya.settingsSet({ theme: concrete });
      applySettings(s);
    } catch (err) {
      applyTheme(prev);
      toast((err && err.message) || 'Could not change theme');
    }
  }

  function toggleTheme() {
    const cur = concreteTheme(document.documentElement.getAttribute('data-theme'));
    return setTheme(cur === 'dark' ? 'light' : 'dark');
  }


  // ── Profile: avatar + name + account popover ─────────────────
  // Identity comes from what the app already holds (auth:status → the user
  // the sign-in returned). No network call, and deliberately nothing about
  // the server address or the credential is ever surfaced here.
  function hashString(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  }

  function initialsOf(name, email) {
    const words = String(name || '').trim().split(/\s+/).filter(Boolean);
    if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
    if (words.length === 1 && words[0].length) return words[0].slice(0, 2).toUpperCase();
    const local = String(email || '').split('@')[0].split(/[._-]+/).filter(Boolean);
    if (local.length >= 2) return (local[0][0] + local[1][0]).toUpperCase();
    return (local[0] || '?').slice(0, 2).toUpperCase();
  }

  // Avatar tints come only from the site's warm, earthy set (terracotta →
  // amber → olive/sage) — never an arbitrary 0–360 hue, which can land on blue
  // or purple. Deterministic per user, as before.
  const AVATAR_HUES = [8, 16, 24, 32, 40, 48, 84, 96];

  function identity() {
    const a = state.auth || {};
    const u = a.user || null;
    const signedIn = a.mode === 'session' || a.mode === 'legacy';
    if (!signedIn) {
      return {
        signedIn: false, name: 'Not signed in', email: '', sub: 'Sign in to sync your chats',
        initials: '', hue: 0,
      };
    }
    if (!u) {
      // Owner running on the device's own key: signed in, but nobody to name.
      return {
        signedIn: true, owner: true, name: 'Owner', email: '', sub: 'Signed in on this Mac',
        initials: 'OW', hue: 32,
      };
    }
    const email = String(u.email || '');
    const display = String(u.display_name || '').trim();
    const local = email.split('@')[0];
    const name = display || (local ? local.replace(/[._-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase()) : 'Signed in');
    return {
      signedIn: true,
      name,
      email,
      sub: email && display ? email : (u.status && u.status !== 'active' ? u.status : 'Signed in'),
      initials: initialsOf(display, email),
      hue: AVATAR_HUES[hashString((email || name).toLowerCase()) % AVATAR_HUES.length],
      user: u,
    };
  }

  function paintAvatar(el, id) {
    if (!el) return;
    if (!id.signedIn) {
      el.classList.add('anon');
      el.style.removeProperty('--h');
      el.innerHTML = Icons.user(18);
      el.removeAttribute('title');
      return;
    }
    el.classList.remove('anon');
    el.style.setProperty('--h', String(id.hue));
    el.textContent = id.initials;
  }

  function renderProfile() {
    const id = identity();
    $$('.profile-chip').forEach((chip) => {
      paintAvatar($('[data-avatar]', chip), id);
      $('[data-name]', chip).textContent = id.name;
      $('[data-sub]', chip).textContent = id.sub;
      chip.setAttribute('aria-label', id.signedIn ? `Account: ${id.name}` : 'Account: not signed in');
    });
    paintAvatar($('#set-avatar'), id);
    if (profilePop.open) fillProfilePop();
  }

  function fmtMonthYear(iso) {
    const t = new Date(iso);
    if (Number.isNaN(t.getTime())) return '';
    return t.toLocaleDateString(undefined, { month: 'short', year: 'numeric' });
  }

  function connectionLabel() {
    const cs = computeConnState();
    if (cs === 'offline') return { text: 'No internet', tone: 'warn' };
    if (cs === 'unreachable') return { text: "Can't reach aanya", tone: 'warn' };
    if (cs === 'expired') return { text: 'Sign-in needs refreshing', tone: 'warn' };
    if (state.serverOk && state.wsState === 'open') return { text: 'Connected', tone: 'ok' };
    return { text: 'Connecting…', tone: '' };
  }

  function deviceLabel() {
    const st = state.device;
    if (!st) return '—';
    const link = st.link || st;
    const phase = link.phase || st.phase || '';
    if (phase === 'connected') return 'Linked';
    if (phase === 'connecting' || phase === 'closed') return 'Connecting…';
    if (phase === 'disabled') return 'Off';
    return 'Not linked';
  }

  function fillProfilePop() {
    const id = identity();
    paintAvatar($('#pp-avatar'), id);
    $('#pp-name').textContent = id.name;
    $('#pp-email').textContent = id.signedIn
      ? (id.email || 'Signed in on this Mac')
      : 'Sign in to sync your conversations.';

    const badges = $('#pp-badges');
    badges.innerHTML = '';
    const rows = $('#pp-rows');
    rows.innerHTML = '';
    const addBadge = (cls, html) => {
      const b = document.createElement('span');
      b.className = 'pp-badge ' + cls;
      b.innerHTML = html;
      badges.appendChild(b);
    };
    const addRow = (k, v, tone) => {
      const row = document.createElement('div');
      row.className = 'pp-row';
      const dt = document.createElement('dt');
      dt.textContent = k;
      const dd = document.createElement('dd');
      dd.textContent = v;
      if (tone === 'ok') dd.style.color = 'var(--success)';
      if (tone === 'warn') dd.style.color = 'var(--warn)';
      row.append(dt, dd);
      rows.appendChild(row);
    };

    if (id.signedIn) {
      const u = id.user || {};
      const status = String(u.status || 'active').toLowerCase();
      if (status === 'active') addBadge('ok', '<span class="dot"></span>Active');
      else addBadge('warn', `<span class="dot"></span>${escapeHtml(status.replace(/_/g, ' '))}`);
      if (u.is_admin && isDevMode()) addBadge('brand', `${Icons.shield(12)}Admin`);
      const since = u.created_at ? fmtMonthYear(u.created_at) : '';
      if (since) addRow('Member since', since);
      const c = connectionLabel();
      addRow('Connection', c.text, c.tone);
      if (isDevMode()) addRow('This Mac', deviceLabel(), state.device && deviceLabel() === 'Linked' ? 'ok' : '');
    }
    const v = state.update && state.update.currentVersion;
    if (v && isDevMode()) addRow('Version', v);

    const actions = $('#pp-actions');
    actions.innerHTML = '';
    const addAction = (cls, icon, label, fn) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'pp-btn ' + cls;
      b.innerHTML = `${icon}<span>${escapeHtml(label)}</span>`;
      b.addEventListener('click', () => { closeProfilePop(); fn(); });
      actions.appendChild(b);
    };
    const old = $('#profile-pop .pp-note');
    if (old) old.remove();
    if (!id.signedIn) {
      const note = document.createElement('p');
      note.className = 'pp-note';
      note.textContent = 'Once you’re signed in, your chats sync and aanya can work on this Mac for you.';
      actions.parentNode.insertBefore(note, actions);
      addAction('primary', Icons.user(14), 'Sign in', () => {
        const email = $('#signin-email');
        if (email && !$('#signin').hidden) (email.value ? $('#signin-password') : email).focus();
      });
      addAction('', Icons.refresh(14), 'Check for updates', () => openUpdatePanelAndCheck());
      addAction('', Icons.gear(14), 'Settings', () => openSettings());
    } else {
      addAction('', Icons.refresh(14), 'Check for updates', () => openUpdatePanelAndCheck());
      addAction('', Icons.gear(14), 'Settings', () => openSettings());
      addAction('danger', Icons.logout(14), 'Sign out', () => doSignOut());
    }
  }

  const profilePop = { open: false, pinned: false, anchor: null, openTimer: 0, closeTimer: 0 };

  function positionProfilePop() {
    const pop = $('#profile-pop');
    const a = profilePop.anchor;
    if (!a) return;
    const rect = a.getBoundingClientRect();
    const w = pop.offsetWidth || 296;
    const left = Math.max(10, Math.min(rect.left, window.innerWidth - w - 10));
    pop.style.left = left + 'px';
    pop.style.top = 'auto';
    pop.style.bottom = Math.max(10, window.innerHeight - rect.top + 8) + 'px';
  }

  async function refreshDeviceForProfile() {
    try {
      if (!window.aanya || typeof window.aanya.deviceStatus !== 'function') return;
      state.device = await window.aanya.deviceStatus();
      if (profilePop.open) fillProfilePop();
    } catch { /* the row just stays as "—" */ }
  }

  function openProfilePop(anchor, pinned) {
    clearTimeout(profilePop.openTimer);
    clearTimeout(profilePop.closeTimer);
    // Only one floating surface at a time.
    closeCtxMenu();
    if (state.updatePanelOpen) closeUpdatePanel();
    if (profilePop.anchor && profilePop.anchor !== anchor) {
      profilePop.anchor.setAttribute('aria-expanded', 'false');
    }
    profilePop.open = true;
    profilePop.pinned = !!pinned;
    profilePop.anchor = anchor;
    anchor.setAttribute('aria-expanded', 'true');
    fillProfilePop();
    const pop = $('#profile-pop');
    pop.hidden = false;
    positionProfilePop();
    refreshDeviceForProfile();
  }

  function closeProfilePop() {
    clearTimeout(profilePop.openTimer);
    clearTimeout(profilePop.closeTimer);
    if (profilePop.anchor) profilePop.anchor.setAttribute('aria-expanded', 'false');
    profilePop.open = false;
    profilePop.pinned = false;
    profilePop.anchor = null;
    $('#profile-pop').hidden = true;
  }

  function scheduleProfileClose() {
    clearTimeout(profilePop.openTimer);
    if (!profilePop.open || profilePop.pinned) return;
    clearTimeout(profilePop.closeTimer);
    profilePop.closeTimer = setTimeout(closeProfilePop, 240);
  }

  function wireProfile() {
    const pop = $('#profile-pop');
    for (const chip of $$('.profile-chip')) {
      chip.addEventListener('mouseenter', () => {
        clearTimeout(profilePop.closeTimer);
        if (profilePop.open && profilePop.anchor === chip) return;
        clearTimeout(profilePop.openTimer);
        profilePop.openTimer = setTimeout(() => openProfilePop(chip, false), 260);
      });
      chip.addEventListener('mouseleave', scheduleProfileClose);
      chip.addEventListener('click', (e) => {
        e.stopPropagation();
        if (profilePop.open && profilePop.anchor === chip && profilePop.pinned) closeProfilePop();
        else openProfilePop(chip, true);
      });
    }
    pop.addEventListener('mouseenter', () => clearTimeout(profilePop.closeTimer));
    pop.addEventListener('mouseleave', scheduleProfileClose);
    pop.addEventListener('click', (e) => e.stopPropagation());
    document.addEventListener('click', () => { if (profilePop.open) closeProfilePop(); });
    window.addEventListener('resize', () => { if (profilePop.open) closeProfilePop(); });
    // Any scroll outside the popover dismisses it (capture: scroll doesn't bubble).
    document.addEventListener('scroll', (e) => {
      if (profilePop.open && !pop.contains(e.target)) closeProfilePop();
    }, true);
    window.addEventListener('blur', () => { if (profilePop.open && !profilePop.pinned) closeProfilePop(); });
  }

  // ── DOM wiring ───────────────────────────────────────────────
  function wireDom() {
    $('#btn-new-chat').addEventListener('click', () => newChat());
    $('#btn-settings').addEventListener('click', () => openSettings());
    $('#usage-meter').addEventListener('click', () => openSettings('usage'));
    $('#set-nav').addEventListener('click', (e) => {
      const b = e.target.closest('[data-set-tab]');
      if (b) setSettingsTab(b.dataset.setTab);
    });
    $('#set-profile').addEventListener('submit', saveProfile);
    // Data: each row opens the screen that already does the job.
    $('#set-open-memory').addEventListener('click', () => { closeSettings(); if (window.AanyaMemory) AanyaMemory.open(); });
    $('#set-import-memory').addEventListener('click', () => { closeSettings(); if (window.AanyaMemoryImport) AanyaMemoryImport.open('home'); });
    $('#set-open-connectors').addEventListener('click', () => { closeSettings(); if (window.AanyaConnectors) AanyaConnectors.open(); });
    $('#btn-theme').addEventListener('click', (e) => {
      e.stopPropagation();
      toggleTheme();
    });
    $('#btn-activity').addEventListener('click', () => toggleActivity());
    $('#btn-office').addEventListener('click', () => toggleOffice());
    $('#btn-office-back').addEventListener('click', () => toggleOffice(false));
    $('#btn-sidebar-toggle').addEventListener('click', () => toggleSidebar(true));
    $('#btn-send').addEventListener('click', () => sendMessage());
    $('#btn-mic').addEventListener('click', () => toggleDictation());
    $('#btn-stop').addEventListener('click', () => abortCurrentStream());
    $('#list-banner-retry').addEventListener('click', () => loadConversations(true));
    $('#top-banner-action').addEventListener('click', onBannerAction);
    $('#btn-clear-live').addEventListener('click', clearLive);
    $('#new-msgs-pill').addEventListener('click', () => {
      const box = $('#messages');
      box.scrollTop = box.scrollHeight;
      $('#new-msgs-pill').classList.remove('show');
    });
    $('#live-jump').addEventListener('click', () => {
      const box = $('#activity-live');
      liveNewBelow = false;
      setLiveJump(false);
      if (!box) return;
      // Reading layout from the scroll listener mid-animation can cancel the
      // smooth jump. Ignore those events until this one finishes.
      liveJumping = true;
      box.addEventListener('scrollend', () => {
        liveJumping = false;
        liveNewBelow = false;
        setLiveJump(false);
      }, { once: true });
      box.scrollTo({ top: box.scrollHeight, behavior: 'smooth' });
    });

    $('#tab-live').addEventListener('click', () => setActivityTab('live'));
    $('#tab-tasks').addEventListener('click', () => setActivityTab('tasks'));
    $('#tab-files').addEventListener('click', () => setActivityTab('files'));
    $('#btn-sidebar-collapse').innerHTML = Icons.sidebar(16);
    $('#btn-sidebar-collapse').addEventListener('click', () => toggleSidebar());

    const input = $('#composer-input');
    input.addEventListener('input', () => {
      autosize(input);
      updateSendEnabled();
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      } else if (e.key === 'Escape' && dictation.phase === 'listening') {
        e.preventDefault();
        finishDictation();
      }
    });

    $('#convo-filter').addEventListener('input', (e) => {
      state.filter = e.target.value.trim().toLowerCase();
      renderConvoList();
    });

    $('#convo-list').addEventListener('scroll', () => {
      closeCtxMenu();
      const el = $('#convo-list');
      if (el.scrollTop + el.clientHeight >= el.scrollHeight - 80) {
        if (state.hasMore && !state.loadingList && !state.moreError) loadConversations(false);
      }
    });

    $('#messages').addEventListener('scroll', () => {
      if (nearBottom()) $('#new-msgs-pill').classList.remove('show');
    });
    // Only ever HIDES the Live jump button. Showing it from a scroll event
    // flickers: a stick-to-bottom assignment fires scroll before layout has
    // settled, and a smooth jump fires it many times on the way down.
    $('#activity-live').addEventListener('scroll', () => {
      if (liveJumping) return;
      // A hidden pane reports clientHeight 0, which looks like "at the bottom"
      // and would clear the jump flag while the user is on another tab.
      if (!liveWatching()) return;
      if (!isNearBottom($('#activity-live'))) return;
      liveNewBelow = false;
      setLiveJump(false);
    });

    $('#messages-inner').addEventListener('click', onMessagesClick);
    // Every bubble grows a small copy button the first time it is hovered or
    // focused — one place for every way a message gets drawn.
    for (const ev of ['mouseover', 'focusin']) {
      $('#messages-inner').addEventListener(ev, (e) => {
        const msg = e.target.closest && e.target.closest('.msg');
        if (msg) ensureCopyButton(msg);
      });
    }
    // Copy buttons are always there, not only after a hover.
    {
      let queued = false;
      const sweep = () => {
        queued = false;
        for (const msg of $('#messages-inner').querySelectorAll('.msg')) ensureCopyButton(msg);
      };
      new MutationObserver(() => { if (!queued) { queued = true; requestAnimationFrame(sweep); } })
        .observe($('#messages-inner'), { childList: true, subtree: true });
    }
    watchPathsIn($('#messages-inner'));
    $('#messages-inner').addEventListener('keydown', (e) => {
      const el = e.key === 'Enter' && e.target.closest && e.target.closest('.md-path');
      if (el && el.dataset.abs) { e.preventDefault(); revealPathEl(el); }
    });
    document.addEventListener('click', (e) => {
      if (!$('#ctx-menu').contains(e.target)) closeCtxMenu();
    });

    // Settings modal
    $('#set-cancel').addEventListener('click', closeSettings);
    $('#set-save').addEventListener('click', saveSettings);
    $('#set-open-browser').addEventListener('click', () => openAanyaBrowser());
    $('#set-run-setup').addEventListener('click', () => runSetupAgain());
    $('#set-signout').addEventListener('click', async () => {
      closeSettings();
      await doSignOut();
    });
    $$('#set-theme button').forEach((b) => {
      b.addEventListener('click', () => setTheme(b.dataset.theme));
    });
    $('#font-dec').addEventListener('click', () => bumpFont(-1));
    $('#font-inc').addEventListener('click', () => bumpFont(1));
    $('#settings-modal').addEventListener('click', (e) => {
      if (e.target === $('#settings-modal')) closeSettings();
    });

    $('#confirm-cancel').addEventListener('click', () => closeConfirm(false));
    $('#confirm-ok').addEventListener('click', () => closeConfirm(true));
    $('#prompt-cancel').addEventListener('click', () => closePrompt(null));
    $('#prompt-ok').addEventListener('click', () => closePrompt($('#prompt-input').value));
    $('#prompt-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') closePrompt($('#prompt-input').value);
      if (e.key === 'Escape') closePrompt(null);
    });

    $('#chat-title').addEventListener('dblclick', () => {
      if (state.currentId) renameConversation(state.currentId);
    });

    // Ctx menu actions
    $('#ctx-menu').addEventListener('click', (e) => {
      const btn = e.target.closest('button');
      if (!btn) return;
      const id = state.ctxConvoId;
      closeCtxMenu();
      if (!id) return;
      if (btn.dataset.action === 'rename') renameConversation(id);
      if (btn.dataset.action === 'delete') deleteConversation(id);
    });
  }

  function wireIpc() {
    window.aanya.onStreamEvent((payload) => handleStreamEvent(payload));
    // Coming back to the window counts as reading the conversation on screen.
    window.addEventListener('focus', () => markConversationRead(state.currentId));
    window.aanya.onWsState((s) => {
      const prevWs = state.wsState;
      state.wsState = s.state;
      updateConnUi();
      // The health poll in main only runs once a health check has failed. A
      // socket that drops while health was last ok would otherwise leave the
      // renderer waiting on nothing — probe so main starts (or clears) it.
      if (s.state === 'closed' && state.appBooted) probeHealthSoon();
      if (s.state === 'open' && prevWs === 'closed') onConnectionRestored().catch(() => {});
      const mode = state.auth && state.auth.mode;
      if (s.state === 'auth-failed') {
        if (mode === 'legacy' || mode === 'none') {
          showBanner('auth', 'Your sign-in expired. Please sign in again.', 'OK');
        }
        // session expiry is handled via auth:changed from main
      }
      if (s.state === 'locked') showBanner('locked', 'Too many tries — please wait 15 minutes.', 'OK');
      // Reconnect / open: re-check live tasks so a label that was lit when the
      // socket dropped (and whose terminal event we therefore missed) can
      // clear itself from the fresh snapshot that follows.
      if (s.state === 'open' || s.state === 'connected') {
        // Socket is healthy again: drop any safety-net timer and take one
        // snapshot of /tasks (a reconnect is one of the three allowed fetches).
        clearProcessingSafetyNet();
        reconcileProcessing().catch(() => {});
      } else if (state.processing || conversationIsBusy(state.currentId)) {
        armProcessingSafetyNet();
      }
    });
    window.aanya.onWsEvent((ev) => handleWsEvent(ev));
    window.aanya.onLogsEvent((p) => handleLogsEvent(p));
    $('#scope-bar').addEventListener('click', (e) => {
      const b = e.target.closest('.scope-btn');
      if (b) setCmdScope(b.dataset.scope);
    });
    window.aanya.onServerHealth((h) => handleHealth(h));
    window.aanya.onThemeEffective((p) => {
      const next = p && p.effective;
      if (next === 'light' || next === 'dark') applyTheme(next);
    });
    window.aanya.onMenuAction((action) => handleMenu(action));
    window.aanya.onSettingsChanged((s) => applySettings(s));
    window.aanya.onAuthChanged(async (auth) => {
      const prev = state.auth && state.auth.mode;
      state.auth = auth;
      renderProfile();
      if (auth.mode === 'none') {
        if (prev && prev !== 'none') {
          clearAppStateForSignOut();
        }
        showSignIn();
        return;
      }
      // Newly signed in (including deep-link) or back online
      state.authRejected = false;
      clearSignInError();
      // Token / admin bit may have changed: restart the command log as the
      // new identity (main already aborted the old stream).
      state.cmdLog.scope = null;
      if (state.appBooted) startCmdLog(); // else bootApp() starts it
      await bootApp();
      updateConnUi();
    });
    // Chromium flips these with the OS network state (and with CDP offline
    // emulation). Main's own health poll can't see this — it uses Node's stack.
    window.addEventListener('offline', () => updateConnUi());
    window.addEventListener('online', onNetworkOnline);
    $('#conn-notice-retry').addEventListener('click', retryConnectionNow);
    window.aanya.onAuthDeepLinkError((payload) => {
      showSignIn();
      showSignInError((payload && payload.message) || 'That sign-in link is invalid or has expired.');
    });
  }

  // Typing with nothing else focused goes to the message box.
  function wireTypeToCompose() {
    document.addEventListener('keydown', (e) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.isComposing) return;
      if (!e.key || e.key.length !== 1) return;
      const a = document.activeElement;
      if (a && a !== document.body) {
        const tag = a.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A'
          || a.isContentEditable) return;
      }
      if (document.querySelector('.modal-backdrop.open')) return;
      const input = $('#composer-input');
      if (!input || input.disabled || input.readOnly || input.offsetParent === null) return;
      if (input.closest('[inert], [hidden]')) return;
      input.focus();
    });
  }

  function wireKeys() {
    wireTypeToCompose();
    document.addEventListener('keydown', (e) => {
      const meta = e.metaKey || e.ctrlKey;
      if (e.key === 'Escape') {
        if (isDropOverlayVisible()) { hideDropOverlay(); return; }
        if (profilePop.open) {
          const anchor = profilePop.anchor;
          const wasPinned = profilePop.pinned;
          closeProfilePop();
          if (wasPinned && anchor) anchor.focus();
          return;
        }
        if ($('#settings-modal').classList.contains('open')) { closeSettings(); return; }
        if ($('#confirm-modal').classList.contains('open')) { closeConfirm(false); return; }
        if ($('#prompt-modal').classList.contains('open')) { closePrompt(null); return; }
        if (state.updatePanelOpen) { closeUpdatePanel(); return; }
        closeCtxMenu();
      }
      if (!meta) return;
      // Accelerator mirrors — native menu also fires; these help when focus is in inputs
      if (e.key === 'k' || e.key === 'K') {
        e.preventDefault();
        $('#convo-filter').focus();
      }
    });
  }

  // The Monitors / Connectors / Teach surfaces sit on top of the chat. A
  // menu command that means "show me the chat" (or Office) has to take them
  // away, or the command runs behind a surface the user can still see.
  function closeOverlaySurfaces() {
    for (const name of ['AanyaMonitors', 'AanyaConnectors', 'AanyaLearn', 'AanyaMemory', 'AanyaListen']) {
      const mod = window[name];
      if (mod && typeof mod.close === 'function') {
        try { mod.close(); } catch { /* optional surface */ }
      }
    }
  }

  // Opening or starting a conversation from Office mode has to show the chat,
  // otherwise it loads behind the office canvas (same as jumpToOrigin).
  function leaveOfficeForChat() {
    if (document.getElementById('app').classList.contains('mode-office')) toggleOffice(false);
  }

  function handleMenu(action) {
    if (action === 'new-chat' || action === 'toggle-office' || action === 'focus-composer') {
      closeOverlaySurfaces();
    }
    switch (action) {
      case 'new-chat': newChat(); break;
      case 'settings': openSettings(); break;
      case 'sign-out': doSignOut(); break;
      case 'toggle-sidebar': toggleSidebar(); break;
      case 'toggle-activity': toggleActivity(); break;
      case 'toggle-office': toggleOffice(); break;
      case 'focus-search': $('#convo-filter').focus(); break;
      case 'focus-composer': leaveOfficeForChat(); $('#composer-input').focus(); break;
      case 'rename-current': if (state.currentId) renameConversation(state.currentId); break;
      case 'delete-current': if (state.currentId) deleteConversation(state.currentId); break;
      case 'check-updates': openUpdatePanelAndCheck(); break;
      case 'whats-new': wtReplay(); break;
      case 'setup': runSetupAgain(); break;
      case 'open-browser': openAanyaBrowser(); break;
    }
  }

  // ── Software update (bottom-left panel) ──────────────────────
  function formatUpdateBytes(n) {
    const num = Number(n);
    if (!Number.isFinite(num) || num < 0) return '0 B';
    if (num < 1000) return `${Math.round(num)} B`;
    if (num < 1000 * 1000) return `${(num / 1000).toFixed(1)} KB`;
    if (num < 1000 * 1000 * 1000) return `${(num / (1000 * 1000)).toFixed(1)} MB`;
    return `${(num / (1000 * 1000 * 1000)).toFixed(1)} GB`;
  }

  function wireUpdateUi() {
    if (!window.aanya || typeof window.aanya.onUpdateStatus !== 'function') return;

    const toggle = () => {
      if (state.updatePanelOpen) closeUpdatePanel();
      else openUpdatePanel();
    };
    const btn = $('#btn-update');
    const signinBtn = $('#signin-update');
    if (btn) btn.addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
    if (signinBtn) signinBtn.addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
    const closeBtn = $('#update-close');
    if (closeBtn) closeBtn.addEventListener('click', (e) => { e.stopPropagation(); closeUpdatePanel(); });

    const primary = $('#update-primary');
    const secondary = $('#update-secondary');
    if (primary) {
      primary.addEventListener('click', async () => {
        primary.disabled = true;
        try {
          const res = await window.aanya.updateInstall();
          if (!res || !res.ok) {
            renderUpdate({
              ...(state.update || {}),
              phase: 'failed',
              message: "Couldn't prepare the update. Your current version is unchanged.",
              error: "Couldn't prepare the update. Your current version is unchanged.",
            });
          }
        } catch {
          renderUpdate({
            ...(state.update || {}),
            phase: 'failed',
            message: "Couldn't prepare the update. Your current version is unchanged.",
            error: "Couldn't prepare the update. Your current version is unchanged.",
          });
        } finally {
          primary.disabled = false;
        }
      });
    }
    if (secondary) {
      secondary.addEventListener('click', async () => {
        secondary.disabled = true;
        try {
          await window.aanya.updateCheck();
        } finally {
          secondary.disabled = false;
        }
      });
    }

    // Clicks outside the panel close it (same spirit as modal backdrops).
    document.addEventListener('click', (e) => {
      const panel = $('#update-panel');
      if (!panel || panel.hidden) return;
      if (panel.contains(e.target)) return;
      if (btn && (e.target === btn || btn.contains(e.target))) return;
      if (signinBtn && (e.target === signinBtn || signinBtn.contains(e.target))) return;
      closeUpdatePanel();
    });

    window.aanya.onUpdateStatus((st) => renderUpdate(st));
    window.aanya.updateGet().then((st) => renderUpdate(st)).catch(() => {});
  }

  function openUpdatePanel() {
    state.updatePanelOpen = true;
    const panel = $('#update-panel');
    if (panel) panel.hidden = false;
    if (state.update) renderUpdate(state.update);
  }

  function closeUpdatePanel() {
    state.updatePanelOpen = false;
    const panel = $('#update-panel');
    if (panel) panel.hidden = true;
  }

  async function openUpdatePanelAndCheck() {
    openUpdatePanel();
    try {
      await window.aanya.updateCheck();
    } catch { /* status push / render handles it */ }
  }

  function renderUpdate(st) {
    if (!st || typeof st !== 'object') return;
    state.update = st;
    const phase = st.phase || 'idle';

    // Footer affordance: both sidebar + sign-in share this.
    const showAffordance = ['available', 'downloading', 'verifying', 'ready', 'installing'].includes(phase);
    const showDot = phase === 'ready';
    setUpdateAffordance($('#btn-update'), $('#update-dot'), showAffordance, showDot);
    setUpdateAffordance($('#signin-update'), $('#signin-update-dot'), showAffordance, showDot);

    const panel = $('#update-panel');
    if (!panel) return;
    // Keep panel content fresh even when closed so opening is instant.
    const versionEl = $('#update-version');
    const msgEl = $('#update-msg');
    const progEl = $('#update-progress');
    const fill = $('#update-bar-fill');
    const pctEl = $('#update-pct');
    const bytesEl = $('#update-bytes');
    const primary = $('#update-primary');
    const secondary = $('#update-secondary');

    const cur = st.currentVersion || '';
    const latest = st.latestVersion || '';
    let versionLine = cur ? `Current version ${cur}` : '';
    if (latest && latest !== cur) versionLine = `Version ${latest}` + (cur ? ` · you have ${cur}` : '');

    let msg = st.message || '';
    let showProgress = false;
    let indeterminate = false;
    let percent = 0;
    let bytesLine = '';
    let primaryLabel = '';
    let secondaryLabel = '';

    switch (phase) {
      case 'checking':
        msg = msg || 'Checking for updates…';
        showProgress = true;
        indeterminate = true;
        break;
      case 'up-to-date':
      case 'idle':
      case 'disabled':
        msg = msg || "You're up to date.";
        if (cur) versionLine = `Version ${cur}`;
        secondaryLabel = 'Check again';
        break;
      case 'available':
        msg = msg || (latest ? `Version ${latest} is available.` : 'An update is available.');
        showProgress = true;
        indeterminate = true;
        break;
      case 'downloading': {
        msg = msg || 'Downloading update…';
        showProgress = true;
        const p = st.progress || {};
        percent = Math.max(0, Math.min(100, Number(p.percent) || 0));
        const received = Number(p.received) || 0;
        const total = Number(p.total) || 0;
        if (total > 0) {
          bytesLine = `${formatUpdateBytes(received)} of ${formatUpdateBytes(total)}`;
        } else if (received > 0) {
          bytesLine = formatUpdateBytes(received);
        }
        break;
      }
      case 'verifying':
        msg = msg || 'Verifying download…';
        showProgress = true;
        indeterminate = true;
        break;
      case 'ready':
        msg = msg || 'Update ready to install.';
        primaryLabel = 'Restart & install';
        break;
      case 'installing':
        msg = msg || 'Restarting to finish the update…';
        showProgress = true;
        indeterminate = true;
        break;
      case 'failed':
        msg = msg || st.error || "Couldn't check for updates. We'll try again later.";
        secondaryLabel = 'Try again';
        break;
      default:
        break;
    }

    if (versionEl) versionEl.textContent = versionLine;
    if (msgEl) msgEl.textContent = msg;

    if (progEl) progEl.hidden = !showProgress;
    if (fill) {
      fill.classList.toggle('indeterminate', !!indeterminate);
      if (!indeterminate) fill.style.width = `${percent.toFixed(1)}%`;
      else fill.style.width = '';
    }
    if (pctEl) {
      pctEl.textContent = showProgress && !indeterminate ? `${Math.round(percent)}%` : '';
      pctEl.hidden = !(showProgress && !indeterminate);
    }
    if (bytesEl) bytesEl.textContent = bytesLine;

    if (primary) {
      primary.hidden = !primaryLabel;
      primary.textContent = primaryLabel;
    }
    if (secondary) {
      secondary.hidden = !secondaryLabel;
      secondary.textContent = secondaryLabel;
    }

    // Auto-open once when an update becomes ready (passive — no focus steal).
    if (phase === 'ready' && !state.updatePanelOpen && !panel.dataset.autoOpened) {
      panel.dataset.autoOpened = '1';
      // Leave closed — footer dot is the cue; user opens when ready.
    }
  }

  function setUpdateAffordance(btn, dot, show, showDot) {
    if (!btn) return;
    btn.hidden = !show;
    if (dot) dot.hidden = !(show && showDot);
  }

  // ── Conversations list ───────────────────────────────────────
  // ── First-run-after-update walkthrough ───────────────────────
  // Content is authored per version next to the release notes
  // (website/data/release-notes.json -> desktop/lib/walkthroughs.json) and
  // bundled into the app. main.js decides whether THIS profile gets it
  // (lib/walkthrough-state.js); this side only draws what it is handed.
  //
  // A step may stage fabricated demo content so you can see how something
  // looks. That content is local-only, visibly labelled, and cleared the
  // moment the step changes or the tour closes: nothing is uploaded, no
  // conversation is touched, and a demo chip can never be sent (evaluateSend
  // filters demo chips out entirely).
  const wt = {
    open: false,
    steps: [],
    index: 0,
    version: null,
    source: null,
    onKey: null,
    onResize: null,
  };

  /** Fabricated, clearly-labelled preview chips for the attachments step. */
  function wtStageDemo(kind) {
    if (kind !== 'attachments') return false;
    state.staged = state.staged.concat([
      {
        localId: 'wt-demo-notes', name: 'field-notes.md', size: 4184,
        path: null, previewUrl: null, meta: null, uploading: false, error: null, demo: true,
      },
      {
        localId: 'wt-demo-sketch', name: 'site-sketch.png', size: 214016,
        path: null, previewUrl: null, meta: null, uploading: false, error: null, demo: true,
      },
    ]);
    renderAttachStrip();
    return true;
  }

  /** Removes ONLY the preview chips — anything the user staged is left alone. */
  function wtClearDemo() {
    if (!state.staged.some((a) => a.demo)) return;
    state.staged = state.staged.filter((a) => !a.demo);
    renderAttachStrip();
  }

  function wtTargetRect(step) {
    if (!step || !step.target) return null;
    let el = null;
    try { el = document.querySelector(step.target); } catch { return null; }
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (!r || r.width <= 0 || r.height <= 0) return null;
    return r;
  }

  /** Spotlight the step's target and park the card near it (above if the
      target sits low, below if it sits high), clamped to the window. */
  function wtPlace(step) {
    const ring = $('#wt-ring');
    const card = $('#wt-card');
    const rect = wtTargetRect(step);
    const cw = card.offsetWidth;
    const ch = card.offsetHeight;
    const pad = 6;
    const edge = 18;

    if (!rect) {
      ring.hidden = true;
      card.style.left = Math.round(Math.max(edge, (window.innerWidth - cw) / 2)) + 'px';
      card.style.top = Math.round(Math.max(edge, (window.innerHeight - ch) / 2)) + 'px';
      return;
    }

    ring.hidden = false;
    ring.style.left = Math.round(rect.left - pad) + 'px';
    ring.style.top = Math.round(rect.top - pad) + 'px';
    ring.style.width = Math.round(rect.width + pad * 2) + 'px';
    ring.style.height = Math.round(rect.height + pad * 2) + 'px';

    const gap = 18;
    let left = Math.round(rect.left + rect.width / 2 - cw / 2);
    left = Math.min(Math.max(left, edge), Math.max(edge, window.innerWidth - cw - edge));

    const roomBelow = window.innerHeight - rect.bottom;
    let top = roomBelow > ch + gap + edge ? rect.bottom + gap : rect.top - ch - gap;
    top = Math.min(Math.max(Math.round(top), edge), Math.max(edge, window.innerHeight - ch - edge));

    card.style.left = left + 'px';
    card.style.top = top + 'px';
  }

  function wtPresent(i) {
    wtClearDemo();
    wt.index = Math.min(Math.max(i, 0), wt.steps.length - 1);
    const step = wt.steps[wt.index];
    if (!step) return;

    $('#wt-title').textContent = step.title || '';
    $('#wt-body').textContent = step.body || '';
    $('#wt-count').textContent = (wt.index + 1) + ' of ' + wt.steps.length;
    const back = $('#wt-back');
    back.hidden = wt.index === 0;
    back.disabled = wt.index === 0;
    $('#wt-next').textContent = wt.index === wt.steps.length - 1 ? 'Done' : 'Next';

    const dots = $('#wt-dots');
    dots.innerHTML = '';
    for (let d = 0; d < wt.steps.length; d += 1) {
      const dot = document.createElement('span');
      dot.className = 'wt-dot' + (d === wt.index ? ' on' : '');
      dots.appendChild(dot);
    }

    if (step.demo) wtStageDemo(step.demo);
    wtPlace(step);
    const focusTarget = $('#wt-next');
    if (focusTarget && focusTarget.focus) focusTarget.focus({ preventScroll: true });
  }

  function wtShow(payload) {
    if (!payload || !Array.isArray(payload.steps) || !payload.steps.length) return false;
    if (wt.open) wtClose(null);
    wt.open = true;
    wt.steps = payload.steps;
    wt.version = payload.version || null;
    wt.source = payload.source || null;
    wt.index = 0;

    $('#wt-kicker').textContent = payload.title || (wt.version ? "what's new in " + wt.version : "what's new");
    $('#wt-root').hidden = false;
    wtPresent(0);

    if (!wt.onKey) {
      wt.onKey = wtOnKey;
      document.addEventListener('keydown', wt.onKey, true);
    }
    if (!wt.onResize) {
      wt.onResize = () => { if (wt.open) wtPlace(wt.steps[wt.index]); };
      window.addEventListener('resize', wt.onResize);
    }
    return true;
  }

  /**
   * Close the tour. `outcome` reports back to main ('completed' | 'skipped');
   * null closes without reporting (sign-out teardown). Either way the version
   * was already recorded as seen when it was shown, so it cannot come back on
   * its own.
   */
  function wtClose(outcome) {
    if (!wt.open) return;
    const version = wt.version;
    wt.open = false;
    wtClearDemo();
    $('#wt-root').hidden = true;
    $('#wt-ring').hidden = true;
    if (wt.onKey) {
      document.removeEventListener('keydown', wt.onKey, true);
      wt.onKey = null;
    }
    if (wt.onResize) {
      window.removeEventListener('resize', wt.onResize);
      wt.onResize = null;
    }
    wt.steps = [];
    wt.index = 0;
    if (version && outcome && window.aanya.walkthroughMark) {
      window.aanya
        .walkthroughMark({ version: version, outcome: outcome })
        .catch(() => { /* bookkeeping only — never worth surfacing */ });
    }
  }

  function wtNext() {
    if (!wt.open) return;
    if (wt.index >= wt.steps.length - 1) wtClose('completed');
    else wtPresent(wt.index + 1);
  }

  function wtBack() {
    if (!wt.open) return;
    wtPresent(wt.index - 1);
  }

  function wtOnKey(e) {
    if (!wt.open) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      wtClose('skipped');
      return;
    }
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      wtNext();
      return;
    }
    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      wtBack();
    }
  }

  function wireWalkthrough() {
    $('#wt-next').addEventListener('click', wtNext);
    $('#wt-back').addEventListener('click', wtBack);
    // Skippable at every step, including the first and the last.
    $('#wt-skip').addEventListener('click', () => wtClose('skipped'));
  }

  /** The real post-boot entry point: ask main, show only if it says so. */
  async function wtBoot() {
    let payload = null;
    try {
      payload = await window.aanya.walkthroughGet({});
    } catch {
      return false; // never let the tour break a launch
    }
    if (!payload || !payload.show) return false;
    // An update used to open the full tour over the app, which read as
    // "set-up again" every time a version with a tour landed. Now it is one
    // line; the tour itself waits in the aanya menu (what's new). Main has
    // already recorded this version as seen, so the line shows once.
    toast(`Updated to ${payload.version || 'a new version'}. What's new is in the aanya menu.`);
    return false;
  }

  /** The "user asked for it" path — the aanya menu's what's new item. */
  async function wtReplay() {
    let payload = null;
    try {
      payload = await window.aanya.walkthroughGet({ force: true });
    } catch {
      payload = null;
    }
    if (!payload || !payload.steps || !payload.steps.length) {
      toast('nothing to show for this version yet');
      return;
    }
    wtShow({ version: payload.version, title: payload.title, steps: payload.steps, source: 'menu' });
  }

  // Bumped on every load so a slow, superseded response (retry + recovery can
  // overlap) can never overwrite a newer one or leave state.loadingList stuck.
  let listSeq = 0;

  async function loadConversations(reset) {
    const seq = ++listSeq;
    state.loadingList = true;
    // A refresh must not blank a list the user is already looking at: only
    // show the skeleton when there is nothing on screen to keep.
    if (reset && !state.conversations.length) renderConvoListSkeleton();
    try {
      const data = await api('GET', '/conversations', {
        query: { limit: PAGE, offset: reset ? 0 : state.offset },
      });
      if (seq !== listSeq) return;
      const rows = (data.conversations || []).filter((c) => c.kind === 'conversation' || !c.kind);
      state.conversations = reset ? rows : state.conversations.concat(rows);
      state.total = data.total || state.conversations.length;
      state.hasMore = !!data.has_more;
      state.offset = state.conversations.length;
      state.listError = null;
      state.moreError = false;
      setAuthRejected(false);
      // Reset rebuilds the whole list. A further page only appends, so the
      // scroll position (and every already-rendered row) stays put.
      if (reset || state.filter) renderConvoList();
      else appendConvoRows(rows);
      // A successful call proves the backend answers; don't leave a "can't
      // reach" state up until main's next poll. The health edge that follows
      // also refreshes whatever else went stale.
      if (state.serverOk === false) window.aanya.serverHealth().then(handleHealth).catch(() => {});
    } catch (err) {
      if (seq !== listSeq) return;
      if (err && err.kind === 'auth') setAuthRejected(true);
      if (reset) {
        // Keep whatever rows we have (renderConvoList shows the banner over
        // them); with none, it renders the failure as the list's own state.
        state.listError = {
          kind: failureKind(err) || (err.status >= 500 ? 'unreachable' : 'error'),
          message: err.message || '',
        };
      } else {
        state.moreError = true;
        const list = $('#convo-list');
        if (state.filter || !list || !list.querySelector('.convo-item')) renderConvoList();
        else {
          const prevScroll = list.scrollTop;
          placeConvoSentinel(list);
          list.scrollTop = prevScroll;
        }
      }
      if (reset) renderConvoList();
      if (err.kind === 'auth') showBanner('auth', err.message, 'OK');
      // The list/notice already say so; make the health state catch up with
      // the failure instead of stacking a second "can't reach" banner on top.
      if (err.kind === 'unreachable') probeHealthSoon();
    } finally {
      if (seq === listSeq) state.loadingList = false;
    }
  }

  function renderConvoListSkeleton() {
    const list = $('#convo-list');
    list.innerHTML = '';
    for (let i = 0; i < 8; i++) {
      const d = document.createElement('div');
      d.className = 'skeleton-row';
      list.appendChild(d);
    }
  }

  // Why the list is in its failed state right now. The live connection state
  // wins over whatever the last request said, so the copy tracks reality
  // (e.g. a failure that was 'unreachable' turns into 'offline' if the Mac
  // then loses its network).
  function listFailureKind() {
    const cs = computeConnState();
    return cs !== 'ok' ? cs : (state.listError && state.listError.kind) || 'error';
  }

  function listErrorBlock() {
    const kind = listFailureKind();
    const c = CONN_COPY[kind];
    const empty = document.createElement('div');
    empty.className = `convo-empty is-error kind-${kind}`;
    empty.setAttribute('role', 'status');
    const icon = c ? Icons[c.icon](18) : Icons.alert(18);
    const title = c ? c.title : "Couldn't load conversations";
    const body = c ? c.body : (state.listError && state.listError.message) || 'Something went wrong. Try again.';
    empty.innerHTML =
      `<span class="ce-icon">${icon}</span>` +
      `<span class="ce-title">${escapeHtml(title)}</span>` +
      `<span>${escapeHtml(body)}</span>` +
      `<button type="button" class="ce-retry">${Icons.refresh(13)}Retry</button>`;
    empty.querySelector('.ce-retry').addEventListener('click', () => loadConversations(true));
    return empty;
  }

  // The banner is only for a list that is ALREADY loaded and failed to refresh:
  // the rows stay, and the banner says they may be out of date.
  function syncListBanner() {
    if (state.listError && state.conversations.length) {
      const c = CONN_COPY[listFailureKind()];
      showListBanner(c ? c.stale : "Couldn't refresh — showing your last loaded chats.");
    } else {
      hideListBanner();
    }
  }

  function renderConvoList() {
    closeCtxMenu();
    syncListBanner();
    const list = $('#convo-list');
    list.innerHTML = '';
    let rows = state.conversations;
    if (state.filter) {
      rows = rows.filter((c) => (c.title || '').toLowerCase().includes(state.filter));
    }
    if (!rows.length) {
      // Empty BECAUSE the load failed is not "no conversations yet".
      if (state.listError && !state.conversations.length) {
        list.appendChild(listErrorBlock());
        return;
      }
      const empty = document.createElement('div');
      empty.className = 'convo-empty';
      empty.innerHTML = state.filter
        ? `<span class="ce-icon">${Icons.search(18)}</span><span class="ce-title">No matches</span><span>Nothing here matches “${escapeHtml(state.filter)}”.</span>`
        : `<span class="ce-icon">${Icons.sparkle(18)}</span><span class="ce-title">No conversations yet</span><span>Start one and it will show up here.</span>`;
      list.appendChild(empty);
      return;
    }
    let lastGroup = null;
    for (const c of rows) {
      if (!state.filter) {
        const g = convoGroup(c.updated_at);
        if (g !== lastGroup) {
          const h = document.createElement('div');
          h.className = 'convo-group';
          h.textContent = g;
          list.appendChild(h);
          lastGroup = g;
        }
      }
      list.appendChild(convoRow(c));
    }
    placeConvoSentinel(list);
  }

  // Trailing "load more" row. Shared by the full rebuild and the append path
  // so a failed page still offers Retry without redrawing the rows above it.
  function placeConvoSentinel(list) {
    const existing = list.querySelector('.convo-sentinel');
    if (existing) existing.remove();
    if (!(state.hasMore && !state.filter)) return;
    const s = document.createElement('div');
    s.className = 'convo-sentinel';
    if (state.moreError) {
      s.innerHTML = `Couldn’t load more · <button type="button" class="sentinel-retry">Retry</button>`;
      s.querySelector('.sentinel-retry').addEventListener('click', () => {
        state.moreError = false;
        s.textContent = 'Loading more…';
        loadConversations(false);
      });
    } else {
      s.textContent = 'Loading more…';
    }
    list.appendChild(s);
  }

  // Append only the page just fetched. Day headers continue from the last
  // group already on screen, and scrollTop is restored so the list doesn't jump.
  function appendConvoRows(newRows) {
    const list = $('#convo-list');
    if (!list || state.filter || !list.querySelector('.convo-item')) {
      renderConvoList();
      return;
    }
    const prevScroll = list.scrollTop;
    let lastGroup = null;
    const groups = list.querySelectorAll('.convo-group');
    if (groups.length) lastGroup = groups[groups.length - 1].textContent;
    const sentinel = list.querySelector('.convo-sentinel');
    if (sentinel) sentinel.remove();
    for (const c of newRows) {
      const g = convoGroup(c.updated_at);
      if (g !== lastGroup) {
        const h = document.createElement('div');
        h.className = 'convo-group';
        h.textContent = g;
        list.appendChild(h);
        lastGroup = g;
      }
      list.appendChild(convoRow(c));
    }
    placeConvoSentinel(list);
    list.scrollTop = prevScroll;
  }

  function convoGroup(iso) {
    const t = new Date(iso).getTime();
    if (!Number.isFinite(t)) return 'Earlier';
    const now = new Date();
    const startOf = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const days = Math.round((startOf(now) - startOf(new Date(t))) / 86400000);
    if (days <= 0) return 'Today';
    if (days === 1) return 'Yesterday';
    if (days < 8) return 'Previous 7 days';
    if (days < 31) return 'Previous 30 days';
    return 'Older';
  }

  // ── Per-conversation status: working (pulse) / finished and unread (green) ──
  // Unread marks live in localStorage so they survive a restart of the app.
  const UNREAD_KEY = 'aanya.unreadDone';
  const unreadDone = (() => {
    try { return new Set(JSON.parse(localStorage.getItem(UNREAD_KEY) || '[]')); } catch { return new Set(); }
  })();
  function saveUnread() {
    try { localStorage.setItem(UNREAD_KEY, JSON.stringify([...unreadDone].slice(-200))); } catch { /* ignore */ }
  }

  /** Is aanya still working on this conversation: a reply streaming, or a
   *  background task it started still running? */
  function conversationWorking(id) {
    if (!id) return false;
    for (const st of state.streams.values()) {
      if (st.conversationId !== id) continue;
      if (!st.answered) return true;
      const tasks = st.messageEl && st.messageEl._tasks;
      if (tasks && [...tasks.values()].some((t) => t.status && !isTerminal(t.status))) return true;
    }
    for (const t of state.tasks.values()) {
      if (t.fromHistory || !t.status || isTerminal(t.status)) continue;
      const owner = t.conversation_id || state.taskOwners.get(t.id);
      if (owner === id) return true;
    }
    return false;
  }

  /** Does aanya need an answer from the person in this conversation? */
  function conversationNeedsYou(id) {
    if (!id) return false;
    for (const inp of state.inputs.values()) {
      if (inp.conversation_id === id && (inp.status || 'pending') === 'pending') return true;
    }
    return false;
  }

  function convoStatusClass(id) {
    if (conversationNeedsYou(id)) return ' needs-you';
    if (conversationWorking(id)) return ' is-working';
    if (unreadDone.has(id) && id !== state.currentId) return ' is-unread';
    return '';
  }

  /** Recompute the dots on the rows already on screen (no list rebuild). */
  function refreshConvoIndicators() {
    for (const row of $$('#convo-list .convo-item')) {
      const id = row.dataset.id;
      const needs = conversationNeedsYou(id);
      const working = !needs && conversationWorking(id);
      row.classList.toggle('needs-you', needs);
      row.classList.toggle('is-working', working);
      row.classList.toggle('is-unread', !needs && !working && unreadDone.has(id) && id !== state.currentId);
      const title = row.querySelector('.ci-title');
      if (title) title.title = needs ? 'aanya needs your answer here' : '';
    }
  }
  let _indicatorTimer = null;
  function scheduleConvoIndicators() {
    if (_indicatorTimer) return;
    _indicatorTimer = setTimeout(() => { _indicatorTimer = null; refreshConvoIndicators(); }, 60);
  }

  /** Work for `id` just ended: if the person isn't looking at it, mark it. */
  function markConversationFinished(id) {
    if (!id) return;
    const looking = id === state.currentId && document.hasFocus() && !document.hidden;
    if (!looking && !conversationWorking(id)) {
      unreadDone.add(id);
      saveUnread();
    }
    scheduleConvoIndicators();
  }

  function markConversationRead(id) {
    if (id && unreadDone.delete(id)) saveUnread();
    scheduleConvoIndicators();
  }

  function convoRow(c) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'convo-item' + (c.id === state.currentId ? ' active' : '') + convoStatusClass(c.id);
    btn.dataset.id = c.id;
    btn.innerHTML =
      `<span class="ci-status" aria-hidden="true"></span>` +
      `<span class="ci-title">${escapeHtml(c.title || 'New conversation')}</span>` +
      `<span class="ci-meta">` +
        `<span class="ci-time">${relTime(c.updated_at)}</span>` +
        `<span class="ci-more" title="More">${Icons.more()}</span>` +
      `</span>`;
    btn.addEventListener('click', (e) => {
      if (e.target.closest('.ci-more')) return;
      openConversation(c.id);
    });
    const more = btn.querySelector('.ci-more');
    more.addEventListener('click', (e) => {
      e.stopPropagation();
      openCtxMenu(e.clientX, e.clientY, c.id, more);
    });
    btn.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      openCtxMenu(e.clientX, e.clientY, c.id, more);
    });
    return btn;
  }

  // Shared error surface: icon, message, optional Retry button. `retryAttrs`
  // is a pre-escaped attribute string (e.g. data-retry-text="...").
  // `detail` is the raw error text. It is only ever shown in Developer mode
  // (behind "Details"); everyone else sees the one friendly sentence.
  function errorBubbleHtml(msg, { detail, retry = true, retryAttrs = '' } = {}) {
    const raw = detail && String(detail).trim() && String(detail).trim() !== String(msg).trim()
      ? `<details class="eb-detail dev-only"><summary>Details</summary><pre>${escapeHtml(String(detail).slice(0, 4000))}</pre></details>`
      : '';
    return `<div class="error-bubble">` +
      `<span class="eb-icon">${Icons.alert(16)}</span>` +
      `<span class="eb-text">${escapeHtml(msg)}</span>` +
      (retry ? `<button type="button" class="retry" ${retryAttrs}>${Icons.refresh(13)}Retry</button>` : '') +
      raw +
      `</div>`;
  }

  function fmtClock(iso) {
    const t = iso ? new Date(iso) : new Date();
    if (Number.isNaN(t.getTime())) return '';
    return t.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }

  function dayLabel(iso) {
    const t = new Date(iso);
    if (Number.isNaN(t.getTime())) return '';
    const startOf = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const diff = Math.round((startOf(new Date()) - startOf(t)) / 86400000);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Yesterday';
    if (diff < 7) return t.toLocaleDateString(undefined, { weekday: 'long' });
    return t.toLocaleDateString(undefined, { month: 'long', day: 'numeric', year: t.getFullYear() === new Date().getFullYear() ? undefined : 'numeric' });
  }

  function dayKey(iso) {
    const t = new Date(iso);
    return Number.isNaN(t.getTime()) ? '' : `${t.getFullYear()}-${t.getMonth()}-${t.getDate()}`;
  }

  function greeting() {
    const h = new Date().getHours();
    const part = h < 5 ? 'Working late' : h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening';
    const id = identity();
    let first = id.signedIn && !id.owner ? String(id.name).split(/\s+/)[0] : '';
    // An account named "owner"/"admin" is a placeholder: use the name she knows.
    if (!first || /^(owner|admin|user|me|test)$/i.test(first)) first = state.suggestionName || '';
    return first ? `${part}, ${first}` : part;
  }

  // Answers settle in block by block (CSS .reveal) rather than popping in whole.
  // Only what changed is touched, and only new blocks settle in: redrawing the
  // whole answer on every helper update replayed the animation and flickered.
  function setAnswer(el, markdown) {
    const html = AanyaMarkdown.renderMarkdownLite(markdown);
    if (el._html === html) return;
    const first = !el._html;
    el._html = html;
    el.classList.remove('reveal');
    const added = window.AanyaMorph ? window.AanyaMorph.morph(el, html) : (el.innerHTML = html, [...el.children]);
    for (const node of (first ? [...el.children] : added)) {
      node.classList.add('settle');
      setTimeout(() => node.classList.remove('settle'), 900);
    }
    wireAnswerLinks(el);
  }

  function relTime(iso) {
    if (!iso) return '';
    const t = new Date(iso).getTime();
    if (!Number.isFinite(t)) return '';
    const sec = Math.max(0, (Date.now() - t) / 1000);
    if (sec < 60) return 'now';
    if (sec < 3600) return Math.floor(sec / 60) + 'm';
    if (sec < 86400) return Math.floor(sec / 3600) + 'h';
    if (sec < 86400 * 7) return Math.floor(sec / 86400) + 'd';
    return new Date(t).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }

  // ── Open / new / rename / delete ─────────────────────────────
  async function newChat() {
    exitMonitorView();
    leaveOfficeForChat();
    state.viewToken += 1;
    state.currentId = null;
    if (window.AanyaQuote) AanyaQuote.clear();   // a quote belongs to the chat it came from
    state.messages = [];
    state.processing = false;
    window.aanya.settingsSet({ lastConversationId: null });
    renderConvoList();
    showEmptyChat(true);
    syncLiveTail();
    $('#composer-input').focus();
  }

  // A turn's own exchange outlives the screen it was drawn on (it is kept on
  // its stream and put back when you return). Whatever path put one on the
  // wrong chat, it never stays: anything tagged for another conversation is
  // taken off the page.
  function purgeForeignExchanges() {
    const inner = $('#messages-inner');
    if (!inner) return;
    for (const ex of inner.querySelectorAll(':scope > .exchange[data-conv]')) {
      if (ex.dataset.conv !== (state.currentId || '')) ex.remove();
    }
  }

  function showEmptyChat(fresh) {
    // An OPEN conversation with no saved turns (e.g. the app was closed
    // before its first reply landed) must still look open: keep its title
    // and say what happened, instead of the brand screen that reads as
    // "nothing is selected".
    const opened = !fresh && state.currentId
      ? state.conversations.find((x) => x.id === state.currentId)
      : null;
    $('#chat-title').textContent = (opened && opened.title) || 'aanya';
    if (!(state.currentId && hasLiveStream(state.currentId))) $('#processing-label').classList.remove('show');
    const inner = $('#messages-inner');
    inner.innerHTML = '';
    inner.dataset.conv = '';
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const hint = fresh || !state.conversations.length
      ? 'Ask aanya anything.'
      : (opened
          ? 'No saved messages in this conversation yet — say something to start it.'
          : 'Say something to start this conversation.');
    empty.innerHTML =
      `<div class="brand-mark">${Icons.mark(60)}</div>` +
      `<div class="brand">${escapeHtml(opened ? (opened.title || 'aanya') : greeting())}</div>` +
      `<div class="hint">${hint}</div>`;
    if (!opened) {
      const chips = document.createElement('div');
      chips.className = 'suggestion-chips';
      empty.appendChild(chips);
      fillSuggestionChips(chips, cachedSuggestions());
      refreshSuggestions();
    }
    inner.appendChild(empty);
    updateSendEnabled();
  }

  function cachedSuggestions() {
    try {
      const c = JSON.parse(localStorage.getItem(SUGGESTIONS_KEY) || 'null');
      const me = (identity().email || 'local');
      if (c && c.who === me && Array.isArray(c.suggestions) && c.suggestions.length >= 2) {
        state.suggestionName = c.name || null;
        return c.suggestions;
      }
    } catch { /* ignore */ }
    return SUGGESTIONS;
  }

  function fillSuggestionChips(chips, list) {
    chips.innerHTML = '';
    for (const s of list.slice(0, 4)) {
      const text = typeof s === 'string' ? s : s.text;
      if (!text) continue;
      const iconFn = Icons[SUGGESTION_ICONS[s.icon] || 'chat'] || Icons.chat;
      const b = document.createElement('button');
      b.type = 'button';
      b.innerHTML = `<span class="sc-icon">${iconFn(15)}</span><span></span>`;
      b.lastChild.textContent = text;
      b.addEventListener('click', () => {
        $('#composer-input').value = text;
        autosize($('#composer-input'));
        updateSendEnabled();
        sendMessage();
      });
      chips.appendChild(b);
    }
  }

  let _suggestionsFetchedAt = 0;
  let _suggestionsRetries = 0;   // looks again a few times, then waits for the next visit
  async function refreshSuggestions() {
    if (Date.now() - _suggestionsFetchedAt < 60 * 1000) return;
    _suggestionsFetchedAt = Date.now();
    let res;
    try { res = await api('GET', '/suggestions'); } catch { return; }
    if (!res || !Array.isArray(res.suggestions)) return;
    if (!res.personal) {
      // Being worked out on the server: look again shortly.
      if (++_suggestionsRetries <= 3) {
        _suggestionsFetchedAt = 0;
        setTimeout(() => { if ($('#messages-inner .suggestion-chips')) refreshSuggestions(); }, 8000);
      }
      return;
    }
    _suggestionsRetries = 0;
    try {
      localStorage.setItem(SUGGESTIONS_KEY, JSON.stringify({
        who: identity().email || 'local', name: res.name || null, suggestions: res.suggestions,
      }));
    } catch { /* ignore */ }
    state.suggestionName = res.name || null;
    const chips = $('#messages-inner .suggestion-chips');
    if (chips) fillSuggestionChips(chips, res.suggestions);
    const brand = $('#messages-inner .empty-state .brand');
    if (brand && chips) brand.textContent = greeting();
  }

  async function openConversation(id, opts = {}) {
    if (!id) return;
    exitMonitorView();
    if (!opts.keepMode) leaveOfficeForChat();
    state.viewToken += 1;
    state.currentId = id;
    if (window.AanyaQuote) AanyaQuote.clear();   // a quote belongs to the chat it came from
    window.aanya.settingsSet({ lastConversationId: id });
    if (unreadDone.delete(id)) saveUnread();
    renderConvoList();
    const c = state.conversations.find((x) => x.id === id);
    $('#chat-title').textContent = (c && c.title) || 'Conversation';
    const loading = loadMessages(id);   // clears the old chat's messages at once
    syncLiveTail();                     // so the "still working" strip of the chat we left goes too
    await loading;
    if (state.currentId === id) scheduleLiveTail();
  }

  async function loadMessages(id) {
    state.loadingMessages = true;
    const requestToken = state.viewToken;
    const inner = $('#messages-inner');
    // Already showing this conversation: refresh it in place, no placeholders.
    const reloading = inner.dataset.conv === id && inner.querySelector('.exchange');
    if (!reloading) inner.innerHTML = '';
    if (!reloading) inner.dataset.conv = '';
    for (let i = 0; !reloading && i < 3; i++) {
      const sk = document.createElement('div');
      sk.className = 'skeleton-row';
      sk.style.height = '48px';
      sk.style.marginBottom = '16px';
      sk.style.maxWidth = i % 2 ? '60%' : '80%';
      sk.style.marginLeft = i % 2 ? 'auto' : '0';
      inner.appendChild(sk);
    }
    try {
      const data = await api('GET', `/conversations/${id}/messages`, { query: { include_pending: 1 } });
      // The user may have switched to a DIFFERENT conversation while this
      // fetch was in flight (two clicks in quick succession can resolve out
      // of order over the network) — rendering a stale response now would
      // paste this conversation's history into whatever is on screen next.
      if (state.viewToken !== requestToken || state.currentId !== id) return;
      // A turn this window is streaming right now is drawn from its own live
      // element (restored below), so the server's copy of it is dropped.
      const liveHere = hasLiveStream(id);
      state.messages = (data.messages || []).filter((m) => !(m.pending && liveHere)).map(publicMessage);
      setAuthRejected(false);
      state.processing = !!data.processing && computeConnState() === 'ok';
      $('#processing-label').classList.toggle('show', state.processing);
      renderMessages();
      loadPendingInputs();   // questions asked while this chat was in the background
      // The messages are on screen by now. Restoring the live state of other
      // chats' running work must never replace them with a load error.
      try {
        // Every task id this conversation's persisted history mentions belongs
        // to it — record that ownership so a later live update naming the same
        // (possibly reused, post-restart) local id can be recognized as
        // belonging elsewhere instead of being guessed onto this conversation.
        //
        // A task's status is recorded MORE THAN ONCE across a conversation (a
        // mid-flight persist writes 'running' with no title, the terminal
        // persist writes 'done' with one), so what matters is the LAST record
        // per id, not the first non-terminal one. Seeding on the first
        // 'running' record left a phantom card labelled just "t12" with a
        // Cancel button, even though the same conversation goes on to record
        // t12 as 'done' ("Bring api.doitaanya.com live on aanya-server + ship
        // DMG 1.0.5"). So reduce to the latest record per id first, and only
        // then decide whether a card should exist at all.
        const latest = new Map();
        for (const m of state.messages) {
          for (const t of m.tasks || []) {
            // A monitor/scheduled run persisted onto a message is not this
            // conversation's task — don't learn ownership from it either.
            if (isMonitorSourced(t)) continue;
            const tid = normalizeTaskId(t.task_id || t.id);
            if (!tid) continue;
            state.taskOwners.set(tid, id);
            latest.set(tid, t);
          }
        }
        // Even the last record can lie: a task whose owning process DIED
        // mid-work never gets a terminal record, so its final persisted status
        // stays 'running' forever (the "Create a new email account for Aanya
        // (retry 1)" card was exactly this — its process died and nothing ever
        // superseded the record). Anything seeded from history is therefore
        // only a provisional, last-known guess: flag it `fromHistory` so the
        // card can say so and withhold Cancel, and never let it overwrite a
        // genuinely live entry that refreshTasks()/GET /tasks already supplied
        // (those are fresh objects from the brain's real registry, so they
        // carry no `fromHistory` key and keep their normal treatment).
        for (const [tid, t] of latest) {
          if (!t.status || isTerminal(t.status)) continue;
          if (state.tasks.has(tid)) continue;
          state.tasks.set(tid, {
            id: tid,
            title: t.title,
            status: t.status,
            result: t.result,
            error: t.error,
            conversation_id: id,
            fromHistory: true,
          });
        }
        renderTasks();
        _restoreLiveExchanges(id);
        _reattachLiveTasks(id);
        if (!liveHere && state.messages.some((m) => m.pending)) watchPendingTurn(id, requestToken);
        // Reconcile against the live task list: a fromHistory 'running' phantom
        // or a leaked server processing flag must not keep the header lit when
        // nothing is actually running for this conversation.
        await reconcileProcessing();
        // reconcileProcessing may have refreshed statuses; re-attach again so
        // chips match the live entries, not the pre-fetch copies.
        if (state.viewToken === requestToken && state.currentId === id) _reattachLiveTasks(id);
      } catch (restoreErr) {
        console.error('restoring live state after load failed', restoreErr);
      }
    } catch (err) {
      if (state.viewToken !== requestToken || state.currentId !== id) return;
      if (err && err.kind === 'auth') setAuthRejected(true);
      const fk = failureKind(err);
      inner.innerHTML = errorBubbleHtml(
        fk ? connSentence(fk) : humanizeClient(err && err.message, "Couldn't load this conversation."),
        { retryAttrs: `data-retry-load="${escapeHtml(id)}"`, detail: err && (err.raw || err.message) },
      );
    } finally {
      if (state.viewToken === requestToken && state.currentId === id) {
        state.loadingMessages = false;
        updateSendEnabled();
        scrollToBottom(true);
      }
    }
  }

  // A saved reply with every step line passed through the display filter, so
  // no surface (work log, developer step list, task card) shows internals.
  function publicMessage(m) {
    const clean = (items) => (items || []).map((x) => {
      if (typeof x === 'string') return AanyaPlain.publicLine(x);
      if (x && (x.text || x.message)) {
        const k = x.text ? 'text' : 'message';
        const v = AanyaPlain.publicLine(x[k]);
        return v ? { ...x, [k]: v } : '';
      }
      if (x && x.name) {
        const n = AanyaPlain.publicLine(x.name);
        return n ? { kind: x.kind, name: n.replace(/ /g, '_'), status: x.status } : '';
      }
      return '';
    }).filter(Boolean);
    const out = { ...m };
    delete out.actions;
    if (out.activity) out.activity = clean(out.activity);
    if (out.steps) out.steps = clean(out.steps);
    if (out.tasks) {
      out.tasks = out.tasks.map((t) => ({
        ...t,
        current_step: t.current_step ? AanyaPlain.publicLine(t.current_step) || undefined : t.current_step,
        activity: t.activity ? clean(t.activity) : t.activity,
        steps: t.steps ? clean(t.steps) : t.steps,
      }));
    }
    return out;
  }

  function hasLiveStream(conversationId) {
    return [...state.streams.values()].some((x) => x.conversationId === conversationId && !x.answered);
  }

  /**
   * loadMessages() rebuilds #messages-inner from saved history, and the turn
   * still being answered has no saved row yet. Put each live turn's own
   * element (question + live reply, kept on the stream since sendMessage)
   * back at the end, so its steps, chips and answer keep landing where the
   * person sees them. This used to repoint the stream at "the last assistant
   * bubble", which is the PREVIOUS, finished reply: the live answer then
   * overwrote it, or with no history at all the chat showed as empty.
   */
  function _restoreLiveExchanges(conversationId) {
    const inner = $('#messages-inner');
    let restored = false;
    for (const stream of state.streams.values()) {
      if (stream.conversationId !== conversationId || stream.answered || !stream.exchangeEl) continue;
      const empty = inner.querySelector('.empty-state');
      if (empty) empty.remove();
      inner.appendChild(stream.exchangeEl);
      for (const ex of stream.extraExchanges || []) inner.appendChild(ex);
      restored = true;
    }
    if (restored) {
      state.processing = computeConnState() === 'ok';
      $('#processing-label').classList.toggle('show', state.processing);
    }
  }

  /** A turn the server is answering that this window is not streaming (the
   *  app restarted mid-turn): check back until it is saved, then redraw. */
  function watchPendingTurn(id, token) {
    setTimeout(async () => {
      if (state.viewToken !== token || state.currentId !== id) return;
      let data;
      try {
        data = await api('GET', `/conversations/${id}/messages`, { query: { include_pending: 1 } });
      } catch {
        watchPendingTurn(id, token);
        return;
      }
      if (state.viewToken !== token || state.currentId !== id) return;
      if ((data.messages || []).some((m) => m.pending)) watchPendingTurn(id, token);
      else await loadMessages(id);
    }, 6000);
  }

  function _reattachLiveTasks(id) {
    // History seeding only paints fromHistory phantoms (no Cancel, "(last
    // known)"). A genuinely live task owned by this conversation — one
    // refreshTasks / the socket already put in state.tasks — has to be
    // hooked back onto the last assistant bubble or switching away and
    // back drops its chip. fromHistory entries are left alone.
    const assistants = $$('.msg-assistant');
    if (!assistants.length) return;
    const last = assistants[assistants.length - 1];
    for (const [tid, t] of state.tasks) {
      if (t.conversation_id !== id) continue;
      if (t.fromHistory) continue;
      if (isMonitorSourced(t)) continue;
      if (!t.status || isTerminal(t.status)) continue;
      if (taskBelongsElsewhere(last, tid, t.title)) continue;
      updateTaskChip(last, {
        task_id: tid,
        title: t.title,
        status: t.status,
        current_step: t.current_step,
      });
    }
  }

  function renderMessages() {
    const inner = $('#messages-inner');
    if (!state.messages.length) {
      inner.innerHTML = '';
      inner.dataset.conv = '';
      showEmptyChat(false);
      return;
    }
    const nodes = [];
    let lastDay = '';
    for (const m of state.messages) {
      const dk = dayKey(m.created_at);
      if (dk && dk !== lastDay) {
        const d = document.createElement('div');
        d.className = 'day-divider';
        d.textContent = dayLabel(m.created_at);
        nodes.push(d);
        lastDay = dk;
      }
      nodes.push(hydrateExchange(m));
    }
    // Reloading the conversation that's already on screen (a reconnect, a
    // reply finishing elsewhere): keep every message that didn't change, so
    // the chat doesn't blank and redraw.
    const same = inner.dataset.conv === state.currentId;
    const old = same ? [...inner.children] : [];
    const atBottom = inner.parentElement
      ? inner.parentElement.scrollHeight - inner.parentElement.scrollTop - inner.parentElement.clientHeight < 40 : true;
    if (!same || old.some((n) => n.classList.contains('skeleton-row') || n.classList.contains('empty-state'))) {
      inner.innerHTML = '';
      nodes.forEach((n) => inner.appendChild(n));
    } else {
      nodes.forEach((n, i) => {
        const o = old[i];
        if (o && o.isEqualNode(n)) return;          // unchanged: leave it alone
        if (o) inner.replaceChild(n, o); else inner.appendChild(n);
      });
      for (let i = old.length - 1; i >= nodes.length; i--) if (old[i].parentNode === inner) old[i].remove();
      if (atBottom) scrollToBottom(true);
    }
    inner.dataset.conv = state.currentId || '';
    purgeForeignExchanges();
    renderInputsForCurrent();
  }

  // The small brand tile that marks aanya's side of the conversation.
  function assistantHead() {
    const head = document.createElement('div');
    head.className = 'asst-head';
    head.innerHTML = `<span class="asst-mark">${Icons.mark(28)}</span>`;
    return head;
  }

  function assistantTime(iso) {
    const t = document.createElement('div');
    t.className = 'asst-time';
    t.textContent = fmtClock(iso);
    return t;
  }

  /** Edit button and the "‹ 2/3 ›" switcher on one of your saved messages.
   *  Editing starts a new version from that message: what came after the old
   *  one is not shown to aanya and stays in the old version. */
  function addEditControls(user, meta, m) {
    const id = Number(m.id);
    if (!Number.isFinite(id) || String(m.id).startsWith('pending')) return;
    const ids = Array.isArray(m.version_ids) ? m.version_ids : [];
    if (ids.length > 1) {
      const at = Math.max(1, Number(m.version_index) || 1);
      const nav = document.createElement('span');
      nav.className = 'msg-versions';
      const mk = (label, title, target) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = label;
        b.title = title;
        b.disabled = target == null;
        b.addEventListener('click', () => switchVersion(target));
        return b;
      };
      const count = document.createElement('span');
      count.textContent = `${at} / ${ids.length}`;
      nav.append(mk('‹', 'Previous version', at > 1 ? ids[at - 2] : null), count,
        mk('›', 'Next version', at < ids.length ? ids[at] : null));
      meta.prepend(nav);
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'msg-edit';
    btn.title = 'Edit message';
    btn.setAttribute('aria-label', 'Edit message');
    btn.innerHTML = Icons.edit();
    btn.addEventListener('click', () => startEdit(user, m));
    meta.prepend(btn);
  }

  async function switchVersion(exchangeId) {
    const cid = state.currentId;
    if (!cid || exchangeId == null) return;
    try {
      await api('POST', `/conversations/${cid}/version`, { body: { exchange_id: exchangeId } });
      await loadMessages(cid);
    } catch (err) {
      toast('Couldn’t switch versions.');
    }
  }

  function startEdit(user, m) {
    if (state.monitorView) return;
    const busy = [...state.streams.values()].some((s) => s.conversationId === state.currentId && !s.answered);
    if (busy) { toast('Wait for aanya to finish, or stop her first.'); return; }
    if (user.querySelector('.msg-editor')) return;
    const bubble = user.querySelector('.bubble');
    const original = AanyaMarkdown.stripAttachedFileBlocks(m.query || '');
    const box = document.createElement('div');
    box.className = 'msg-editor';
    const ta = document.createElement('textarea');
    ta.value = original;
    ta.rows = 1;
    const row = document.createElement('div');
    row.className = 'msg-editor-actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.textContent = 'Cancel';
    const send = document.createElement('button');
    send.type = 'button';
    send.className = 'primary';
    send.textContent = 'Send';
    row.append(cancel, send);
    const note = document.createElement('div');
    note.className = 'msg-editor-note';
    note.textContent = 'Everything after this message will be replaced. The old version stays under the ‹ › arrows.';
    box.append(ta, note, row);
    const close = () => { box.remove(); if (bubble) bubble.hidden = false; };
    if (bubble) bubble.hidden = true;
    user.insertBefore(box, bubble ? bubble.nextSibling : user.firstChild);
    const fit = () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 260) + 'px'; };
    ta.addEventListener('input', fit);
    fit();
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
    cancel.addEventListener('click', close);
    const submit = () => {
      const text = ta.value.trim();
      if (!text) return;
      const exchange = user.closest('.exchange');
      if (exchange) {
        let el = exchange;
        while (el) { const next = el.nextElementSibling; el.remove(); el = next; }
      }
      sendMessage({ text, editOf: Number(m.id), conversationId: state.currentId });
    };
    send.addEventListener('click', submit);
    ta.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { e.preventDefault(); close(); }
      else if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
    });
  }

  function hydrateExchange(m) {
    const wrap = document.createElement('div');
    wrap.className = 'exchange';
    wrap.dataset.exchangeId = m.id || '';
    wrap.dataset.createdAt = m.created_at || '';

    // User bubble
    if (m.query) {
      const user = document.createElement('div');
      user.className = 'msg msg-user';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      setUserText(bubble, AanyaMarkdown.stripAttachedFileBlocks(m.query));
      user.appendChild(bubble);
      if (m.user_attachments && m.user_attachments.length) {
        user.appendChild(attachChips(m.user_attachments, 'user'));
      }
      const meta = document.createElement('div');
      meta.className = 'msg-meta';
      meta.textContent = fmtClock(m.created_at);
      user.appendChild(meta);
      wrap.appendChild(user);
      addEditControls(user, meta, m);
    }
    // What you added while she was still working on it, in the order sent.
    for (const extra of m.interjections || []) {
      const u = document.createElement('div');
      u.className = 'msg msg-user interjected';
      const b = document.createElement('div');
      b.className = 'bubble';
      setUserText(b, extra);
      u.appendChild(b);
      wrap.appendChild(u);
    }

    // A turn that was sent but never answered — the process died mid-reply
    // (see pending_turns.py). Show the user's text and offer to resend it.
    // Being answered right now on the server, but not by a stream in this
    // window (e.g. the app restarted mid-turn). watchPendingTurn() redraws
    // the conversation once it is saved.
    if (m.pending) {
      const asst = document.createElement('div');
      asst.className = 'msg msg-assistant';
      asst.appendChild(assistantHead());
      const busy = document.createElement('div');
      busy.className = 'thoughts live pending-turn';
      busy.innerHTML =
        `<div class="thoughts-plain"><span class="spin"></span><span class="tp-text">Still working on this…</span></div>`;
      asst.appendChild(busy);
      const since = m.created_at ? Date.parse(m.created_at) : Date.now();
      asst._wl = new AanyaWorkLog.WorkLog({ startedAt: Number.isFinite(since) ? since : Date.now() });
      asst._wl.setLive('Still working on this', '', '');
      asst.appendChild(asst._wl.el);
      wrap.appendChild(asst);
      return wrap;
    }

    if (m.interrupted) {
      const note = document.createElement('div');
      note.innerHTML = errorBubbleHtml('aanya was closed before this was answered.', { retry: false })
        + `<button type="button" class="retry">${Icons.refresh(13)}Resend</button>`;
      const failed = note.firstElementChild;
      failed.classList.add('interrupted');
      failed.appendChild(note.lastElementChild);
      note.querySelector('.retry').addEventListener('click', () => {
        $('#composer-input').value = m.query || '';
        autosize($('#composer-input'));
        updateSendEnabled();
        sendMessage();
      });
      wrap.appendChild(failed);
      return wrap;
    }

    // Assistant
    const asst = document.createElement('div');
    asst.className = 'msg msg-assistant';
    asst._thoughts = { live: false, steps: 0, startedAt: null };
    asst._tasks = new Map();
    asst.appendChild(assistantHead());

    const thoughtsData = (m.activity && m.activity.length)
      ? m.activity
      : (m.steps || []);
    if (thoughtsData.length) {
      const panel = buildThoughtsPanel(thoughtsData, m.steps);
      asst.appendChild(panel);
      asst._thoughtsEl = panel;
      asst._thoughts.steps = thoughtsData.length;
    }

    // Monitors / scheduled runs are never a conversation's tasks — even if an
    // older record persisted one onto this message.
    const msgTasks = (m.tasks || []).filter((t) => !isMonitorSourced(t));
    // The same plain work log a live reply has, folded into its summary line.
    if (thoughtsData.length || msgTasks.length) {
      const wl = AanyaWorkLog.WorkLog.fromHistory(
        thoughtsData.filter((x) => typeof x === 'string'
          || (x && (x.text || x.message) && !(Array.isArray(x.attachments) && x.attachments.length))),
        msgTasks, (text, tid) => parseActivityStep(text, tid));
      asst._wl = wl;
      asst.appendChild(wl.el);
    }
    // Things she showed you mid-work (share_with_user).
    for (const item of thoughtsData) {
      if (item && typeof item === 'object' && Array.isArray(item.attachments) && item.attachments.length) {
        addShare(asst, AanyaWorkLog.noteText(item.text || '') || '', item.attachments);
      }
    }
    // "connect app …" lines in this message's activity → Connect cards.
    const connectReqs = appCardsLib() ? appCardsLib().collectConnectRequests(thoughtsData) : [];
    let answerText = (() => {
      if (msgTasks.length) {
        const combined = dispatchAnswerText(m.response, msgTasks, { dev: isDevMode() });
        if (combined) return combined;
      }
      return m.outcome || m.response || '';
    })();
    if (connectReqs.length) answerText = appCardsLib().stripConnectLinks(answerText);
    if (answerText) {
      const ans = document.createElement('div');
      ans.className = 'answer';
      ans.innerHTML = AanyaMarkdown.renderMarkdownLite(answerText);
      wireAnswerLinks(ans);
      asst.appendChild(ans);
      asst._answerEl = ans;
    }
    for (const req of connectReqs) addConnectCard(asst, req, { fromHistory: true });

    if (msgTasks.length) {
      const chips = document.createElement('div');
      chips.className = 'task-chips';
      for (const t of msgTasks) {
        chips.appendChild(taskChipEl(t));
        asst._tasks.set(normalizeTaskId(t.task_id || t.id), t);
      }
      asst.appendChild(chips);
      asst._chipsEl = chips;
    }

    if (m.attachments && m.attachments.length) {
      addFiles(asst, m.attachments);
    }
    asst.appendChild(assistantTime(m.created_at));

    wrap.appendChild(asst);
    return wrap;
  }

  function buildThoughtsPanel(activityOrSteps, steps) {
    const panel = document.createElement('div');
    panel.className = 'thoughts';
    const n = activityOrSteps.length;
    const summary = document.createElement('button');
    summary.type = 'button';
    summary.className = 'thoughts-summary';
    summary.innerHTML =
      `<span class="label">${n} step${n === 1 ? '' : 's'}</span>` +
      `<span class="chev">${Icons.chevron()}</span>`;
    summary.addEventListener('click', () => panel.classList.toggle('open'));
    const body = document.createElement('div');
    body.className = 'thoughts-body';

    const stepOutputs = {};
    if (steps) {
      for (const s of steps) {
        if (s.kind === 'tool' && s.name && s.output) stepOutputs[s.name] = s.output;
      }
    }

    for (const item of activityOrSteps) {
      if (typeof item === 'string' || (item && item.text)) {
        const text = typeof item === 'string' ? item : item.text;
        const tid = item && item.task_id;
        const step = parseActivityStep(text, tid);
        if (step.name && stepOutputs[step.name]) step.output = stepOutputs[step.name];
        body.appendChild(renderThoughtStep(step));
      } else if (item && item.kind) {
        body.appendChild(renderThoughtStep({
          kind: item.kind === 'tool-fail' ? 'tool-fail' : (item.kind || 'info'),
          name: item.name || '',
          args: item.args || '',
          icon: item.icon || '·',
          output: item.output,
          status: item.status,
          raw: item.name || item.args || '',
        }));
      }
    }

    panel.appendChild(summary);
    panel.appendChild(body);
    panel._body = body;
    panel._summary = summary;
    return panel;
  }

  // A conversation's attachment chips. Clicking one opens it as a tab in the
  // right sidebar's "Opened" panel (renderer/files-panel.js) — a real preview,
  // not a toast. `side` is who the file belongs to: 'user' (they attached it)
  // or 'assistant' (aanya shared it).
  function attachChips(list, side) {
    const row = document.createElement('div');
    row.className = 'attach-chips';
    const V = window.AanyaViewer;
    const open = AanyaFiles.openKeys();
    for (const a of list) {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'attach-chip';
      chip.dataset.fileId = a.id || '';
      const info = V.resolveViewer({ filename: a.filename, contentType: a.content_type || a.contentType });
      const ico = document.createElement('span');
      ico.className = 'attach-chip-ico';
      ico.innerHTML = Icons[{
        image: 'fileImage', pdf: 'filePdf', archive: 'fileArchive', code: 'fileCode', text: 'fileText', generic: 'fileGeneric',
      }[info.iconKind] || 'fileGeneric'](14);
      const label = document.createElement('span');
      label.className = 'attach-chip-label';
      label.textContent = `${a.filename || 'file'}${a.size ? ' · ' + formatSize(a.size) : ''}`;
      chip.append(ico, label);
      chip.title = 'Open in the side panel';
      if (open.has(V.tabKey(a.id, state.currentId))) chip.classList.add('is-open');
      chip.addEventListener('click', () => openAttachment(a, chip, side || 'user'));
      row.appendChild(chip);
    }
    return row;
  }

  /**
   * Files aanya sent back on this message. Images and videos are shown in the
   * chat itself as a gallery under the answer; documents (PDFs etc.) keep
   * their chips and open in the side panel. Safe to call repeatedly (an
   * answer, then each background task that finishes): ids are de-duplicated
   * and the block is redrawn in place.
   */
  function addFiles(asst, list) {
    if (!asst || !Array.isArray(list) || !list.length) return;
    asst._files = asst._files || [];
    const seen = new Set(asst._files.map((f) => f.id));
    let changed = false;
    for (const f of list) {
      if (f && f.id && !seen.has(f.id)) {
        asst._files.push(f);
        seen.add(f.id);
        changed = true;
      }
    }
    if (!changed && asst._filesEl) return;
    const { media, docs } = window.AanyaMedia.split(asst._files);
    const box = document.createElement('div');
    box.className = 'msg-files';
    if (media.length) box.appendChild(window.AanyaMedia.gallery(media));
    if (docs.length) box.appendChild(attachChips(docs, 'assistant'));
    if (asst._filesEl) {
      asst._filesEl.replaceWith(box);
    } else if (asst._answerEl && asst._answerEl.parentNode === asst) {
      asst._answerEl.after(box);
    } else {
      const time = asst.querySelector(':scope > .asst-time');
      if (time) asst.insertBefore(box, time);
      else asst.appendChild(box);
    }
    asst._filesEl = box;
  }

  function formatSize(n) {
    return AanyaViewer.formatBytes(n);
  }

  function openAttachment(a, chip, side) {
    if (!a || !a.id) {
      toast('This attachment can’t be opened');
      return;
    }
    const exchange = chip && chip.closest('.exchange');
    AanyaFiles.open({
      fileId: a.id,
      filename: a.filename || 'file',
      size: a.size,
      contentType: a.content_type || a.contentType || '',
      conversationId: state.currentId,
      exchangeId: exchange ? exchange.dataset.exchangeId || '' : '',
      side,
      createdAt: exchange ? exchange.dataset.createdAt || '' : '',
    });
  }

  /** Opening from the chat must reveal the panel: expand it if collapsed, switch to "Opened". */
  function showOpenedTab() {
    setActivityTab('files');
    if (state.settings && !state.settings.activityOpen) {
      window.aanya.settingsSet({ activityOpen: true }).then((s) => {
        applySettings(s);
        state.activityUnread = 0;
        updateActivityBadge();
        AanyaFiles.refresh();
      });
    }
  }

  function onOpenedCountChange(n) {
    const c = $('#tab-files-count');
    if (c) {
      c.hidden = n === 0;
      c.textContent = String(n);
    }
    markOpenChips();
  }

  /** Chips whose file has a tab open in the side panel get a quiet "open" cue. */
  function markOpenChips() {
    const V = window.AanyaViewer;
    const open = AanyaFiles.openKeys();
    for (const chip of $$('.attach-chip')) {
      chip.classList.toggle('is-open', open.has(V.tabKey(chip.dataset.fileId, state.currentId)));
    }
  }

  function conversationTitle(id) {
    const c = state.conversations.find((x) => x.id === id);
    if (c && c.title) return c.title;
    if (id === state.currentId) return $('#chat-title').textContent || 'Conversation';
    return 'Conversation';
  }

  /** "Go to message": switch to the file's conversation, scroll to its chip and flash it. */
  async function jumpToOrigin(tab) {
    if (document.getElementById('app').classList.contains('mode-office')) toggleOffice(false);
    if (state.currentId !== tab.conversationId) {
      await openConversation(tab.conversationId);
      if (state.currentId !== tab.conversationId) return; // navigated away while loading
    }
    const chips = $$('.attach-chip').filter((c) => c.dataset.fileId === tab.fileId);
    const chip = chips.find((c) => {
      const ex = c.closest('.exchange');
      return tab.exchangeId && ex && ex.dataset.exchangeId === tab.exchangeId;
    }) || chips[0];
    if (!chip) {
      toast('That message isn’t in this conversation any more');
      return;
    }
    const exchange = chip.closest('.exchange');
    chip.scrollIntoView({ block: 'center', behavior: 'smooth' });
    for (const n of [chip, exchange]) {
      if (!n) continue;
      const cls = n === chip ? 'flash' : 'jump-flash';
      n.classList.remove(cls);
      void n.offsetWidth;
      n.classList.add(cls);
      setTimeout(() => n.classList.remove(cls), 2400);
    }
  }

  // ── Attachments (drag & drop / native picker) ───────────────────
  // Server contract from the chat API (orchestrator/chat_api.py + attachments.py):
  // POST /upload (multipart field "file") → {id, filename, content_type, size, path};
  // POST /ask/stream body gains attachments: [meta, ...]. The 100MB cap and
  // filename→icon mapping are unit-tested in desktop/lib/attachments.js —
  // duplicated here (not required()'d) because the renderer has no module
  // system under contextIsolation.
  const MAX_UPLOAD_BYTES = 100 * 1024 * 1024;

  function newAttachId() {
    return 'att-' + Date.now() + Math.random().toString(36).slice(2, 8);
  }

  function looksLikeImageName(name) {
    return /\.(png|jpe?g|gif|webp|svg)$/i.test(String(name || ''));
  }

  function attachIconFor(name) {
    const n = String(name || '').toLowerCase();
    if (looksLikeImageName(n)) return Icons.fileImage();
    if (/\.pdf$/.test(n)) return Icons.filePdf();
    if (/\.(zip|tar|gz|tgz|rar|7z)$/.test(n)) return Icons.fileArchive();
    if (/\.(py|jsx?|tsx?|java|go|rs|rb|php|c|cpp|h|hpp|cs|swift|kt|scala|sh|bash|zsh|sql|html|css|json|ya?ml|toml|xml)$/.test(n)) return Icons.fileCode();
    if (/\.(txt|md|markdown|csv|log|ini|cfg|env)$/.test(n)) return Icons.fileText();
    return Icons.fileGeneric();
  }

  // ── Usage: how much of the allowance is used and left ────────────────
  // Shown only when the account has a limit. Asked for at sign-in, when
  // Settings opens, and after a reply (at most once a minute).
  let _usageAt = 0;
  let _usageBusy = false;
  function drawUsage(summary) {
    const view = window.AanyaUsage ? AanyaUsage.usageView(summary) : null;
    const chip = $('#usage-meter');
    const box = $('#set-usage');
    if (!chip || !box) return;
    drawUsageFacts(summary);
    { const none = $('#set-usage-none'); if (none) none.hidden = !!view || !summary; }
    if (!view) { chip.hidden = true; box.hidden = true; return; }
    chip.hidden = false;
    chip.classList.toggle('is-low', view.tight.level === 'low');
    chip.classList.toggle('is-out', view.tight.level === 'out');
    $('#usage-meter-fill').style.width = `${view.tight.used}%`;
    $('#usage-meter-text').textContent = view.short;
    chip.title = view.meters.map((m) => `${m.label}: ${m.usedText}, ${m.leftText}, ${m.resets}`).join('\n');
    const rows = $('#set-usage-rows');
    rows.textContent = '';
    for (const m of view.meters) {
      const row = document.createElement('div');
      row.className = `su-row${m.level === 'ok' ? '' : ` is-${m.level}`}`;
      const head = document.createElement('div');
      head.className = 'su-head';
      const a = document.createElement('span');
      a.textContent = m.label;
      const b = document.createElement('span');
      b.textContent = `${m.usedText} · ${m.leftText}`;
      head.append(a, b);
      const bar = document.createElement('span');
      bar.className = 'um-bar';
      const fill = document.createElement('i');
      fill.style.width = `${m.used}%`;
      bar.appendChild(fill);
      const sub = document.createElement('div');
      sub.className = 'su-sub';
      sub.textContent = m.resets.charAt(0).toUpperCase() + m.resets.slice(1);
      row.append(head, bar, sub);
      rows.appendChild(row);
    }
    box.hidden = false;
  }
  /** What was used, in plain counts, whether or not there is a limit. */
  function drawUsageFacts(summary) {
    const host = $('#set-usage-facts');
    if (!host) return;
    host.textContent = '';
    if (!summary || typeof summary !== 'object') return;
    const fmt = (n) => {
      const v = Math.round(Number(n) || 0);
      if (v >= 1e6) return `${(v / 1e6).toFixed(v >= 1e7 ? 0 : 1).replace(/\.0$/, '')}M`;
      if (v >= 1e3) return `${(v / 1e3).toFixed(v >= 1e4 ? 0 : 1).replace(/\.0$/, '')}k`;
      return String(v);
    };
    const row = (title, block) => {
      if (!block) return;
      const r = document.createElement('div');
      r.className = 'set-row';
      const t = document.createElement('div');
      t.className = 'set-row-text';
      const a = document.createElement('span');
      a.className = 'set-row-title';
      a.textContent = title;
      const h = document.createElement('p');
      h.className = 'hint';
      const runs = Number(block.runs) || 0;
      h.textContent = `${runs} ${runs === 1 ? 'request' : 'requests'}`;
      t.append(a, h);
      const v = document.createElement('span');
      v.className = 'set-row-value';
      v.textContent = `${fmt(block.units)} units`;
      r.append(t, v);
      host.appendChild(r);
    };
    row('This month', summary.this_month);
    row('Today', summary.today);
  }

  async function refreshUsage(force) {
    if (!isSignedIn()) { drawUsage(null); return; }
    const now = Date.now();
    if (_usageBusy || (!force && now - _usageAt < 60000)) return;
    _usageBusy = true;
    _usageAt = now;
    try {
      drawUsage(await api('GET', '/usage'));
    } catch { /* keep what is shown */ }
    _usageBusy = false;
  }

  function isSignedIn() {
    return !!(state.auth && state.auth.mode && state.auth.mode !== 'none');
  }

  function isFileDrag(e) {
    const types = e.dataTransfer && e.dataTransfer.types;
    if (!types) return false;
    if (typeof types.includes === 'function') return types.includes('Files');
    if (typeof types.contains === 'function') return types.contains('Files'); // older DOMStringList
    return false;
  }

  function safeGetPathForFile(file) {
    try {
      return (window.aanya.getPathForFile && window.aanya.getPathForFile(file)) || null;
    } catch {
      return null;
    }
  }

  /**
   * Reads dt.items (preferred — gives webkitGetAsEntry for real directory
   * detection) with a dt.files fallback for browsers/paths that lack it.
   * Resolves each File's absolute path via preload's webUtils bridge (the
   * upload IPC is path-based, not Blob-based — see files:upload) and, for
   * images, creates a preview object URL up front (revoked on remove/clear).
   * Zero-byte entries are silently dropped — often a directory placeholder
   * when the items/webkitGetAsEntry API is unavailable — mirroring
   * web/src/hooks/useAttachments.ts's `f.size > 0` filter exactly. A real
   * directory (webkitGetAsEntry().isDirectory) is counted separately so the
   * caller can show one explicit, calm rejection message instead of
   * silently doing nothing.
   */
  function gatherDropEntries(dt) {
    const files = [];
    let folderCount = 0;
    if (dt.items && dt.items.length) {
      for (const item of Array.from(dt.items)) {
        if (item.kind !== 'file') continue;
        const entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null;
        if (entry && entry.isDirectory) { folderCount += 1; continue; }
        const f = typeof item.getAsFile === 'function' ? item.getAsFile() : null;
        if (f) files.push(f);
      }
    } else if (dt.files && dt.files.length) {
      for (const f of Array.from(dt.files)) files.push(f);
    }
    const validFiles = files.filter((f) => f && f.size > 0);

    let unresolvedCount = 0;
    const entries = [];
    for (const f of validFiles) {
      const filePath = safeGetPathForFile(f);
      if (!filePath) { unresolvedCount += 1; continue; }
      let previewUrl = null;
      if (looksLikeImageName(f.name)) {
        try { previewUrl = URL.createObjectURL(f); } catch { previewUrl = null; }
      }
      entries.push({ localId: newAttachId(), name: f.name, size: f.size, path: filePath, previewUrl });
    }
    return { entries, folderCount, unresolvedCount };
  }

  // Paste: files or an image on the clipboard become attachments; plain text
  // pastes as text as before.
  async function handlePaste(e) {
    const cd = e.clipboardData;
    if (!cd) return;
    const t = e.target;
    const inComposer = t && t.id === 'composer-input';
    const inOtherField = t && t.closest && t.closest('input, textarea, select, [contenteditable="true"]') && !inComposer;
    if (inOtherField || state.monitorView || $('#settings-modal.open')) return;
    const files = [];
    for (const item of Array.from(cd.items || [])) {
      if (item.kind === 'file') { const f = item.getAsFile(); if (f && f.size > 0) files.push(f); }
    }
    if (!files.length) return;           // text only: let it paste
    e.preventDefault();
    if (!isSignedIn()) { toast('Sign in to attach files.'); return; }
    const entries = [];
    for (const f of files) {
      let filePath = safeGetPathForFile(f);   // a file copied in Finder has one
      const name = f.name || (looksLikeImageName(`x.${(f.type || '').split('/')[1] || 'png'}`) ? `pasted-image.${(f.type.split('/')[1] || 'png').replace('jpeg', 'jpg')}` : 'pasted-file');
      if (!filePath) {                        // a screenshot does not
        try {
          const res = await window.aanya.filesStagePasted({ name, bytes: new Uint8Array(await f.arrayBuffer()) });
          filePath = res && res.path;
        } catch (err) { toast((err && err.message) || 'Couldn\u2019t attach that.'); continue; }
      }
      if (!filePath) continue;
      let previewUrl = null;
      if (looksLikeImageName(name)) { try { previewUrl = URL.createObjectURL(f); } catch { previewUrl = null; } }
      entries.push({ localId: newAttachId(), name, size: f.size, path: filePath, previewUrl });
    }
    if (entries.length) await stageEntries(entries);
  }

  function renderAttachStrip() {
    const strip = $('#composer-attach-strip');
    strip.innerHTML = '';
    strip.hidden = !state.staged.length;
    for (const a of state.staged) {
      const demo = !!a.demo;
      const chip = document.createElement('div');
      chip.className = 'stage-chip' + (demo ? ' demo' : '') + (a.uploading ? ' uploading' : '') + (a.error ? ' error' : '');
      chip.dataset.localId = a.localId;
      if (demo) chip.title = 'Preview from the aanya walkthrough — not a real attachment';
      const iconHtml = a.previewUrl ? `<img src="${a.previewUrl}" alt="" />` : attachIconFor(a.name);
      const subText = a.error || (a.uploading ? 'Uploading…' : (demo ? 'demo preview' : formatSize(a.size)));
      chip.innerHTML =
        `<span class="stage-chip-icon">${iconHtml}</span>` +
        `<span class="stage-chip-meta">` +
          `<span class="stage-chip-name">${escapeHtml(a.name || 'file')}</span>` +
          `<span class="stage-chip-sub">${escapeHtml(subText)}</span>` +
        `</span>` +
        `<button type="button" class="stage-chip-remove" aria-label="Remove ${escapeHtml(a.name || 'file')}" title="Remove">${Icons.x(11)}</button>`;
      chip.querySelector('.stage-chip-remove').addEventListener('click', () => removeStaged(a.localId));
      strip.appendChild(chip);
    }
    updateSendEnabled();
  }

  function revokeStagedPreview(a) {
    if (a && a.previewUrl) {
      try { URL.revokeObjectURL(a.previewUrl); } catch { /* best-effort */ }
    }
  }

  function removeStaged(localId) {
    const item = state.staged.find((a) => a.localId === localId);
    revokeStagedPreview(item);
    state.staged = state.staged.filter((a) => a.localId !== localId);
    renderAttachStrip();
  }

  // No argument: drop everything. With a Set of localIds: drop only those
  // (a send clears just what it sent, not files staged while it was starting).
  function clearStaged(onlyIds) {
    const drop = (a) => !onlyIds || onlyIds.has(a.localId);
    for (const a of state.staged) if (drop(a)) revokeStagedPreview(a);
    state.staged = state.staged.filter((a) => !drop(a));
    renderAttachStrip();
  }

  // Uploads sequentially (mirrors web/src/hooks/useAttachments.ts's
  // stageFiles — a for..of with await inside, not Promise.all) so chip
  // order and upload order always agree.
  async function stageEntries(entries) {
    for (const entry of entries) {
      const localId = entry.localId || newAttachId();
      if (entry.size > MAX_UPLOAD_BYTES) {
        state.staged.push({
          localId, name: entry.name, size: entry.size, path: entry.path,
          previewUrl: entry.previewUrl || null, meta: null, uploading: false,
          error: `File too large — max ${MAX_UPLOAD_BYTES / (1024 * 1024)} MB.`,
        });
        renderAttachStrip();
        continue;
      }
      state.staged.push({
        localId, name: entry.name, size: entry.size, path: entry.path,
        previewUrl: entry.previewUrl || null, meta: null, uploading: true, error: null,
      });
      renderAttachStrip();
      try {
        const meta = await window.aanya.filesUpload({ path: entry.path, filename: entry.name });
        const idx = state.staged.findIndex((a) => a.localId === localId);
        if (idx === -1) continue; // removed while uploading
        state.staged[idx] = { ...state.staged[idx], meta, uploading: false };
      } catch (err) {
        const idx = state.staged.findIndex((a) => a.localId === localId);
        if (idx === -1) continue;
        state.staged[idx] = { ...state.staged[idx], uploading: false, error: (err && err.message) || 'File upload failed' };
      }
      renderAttachStrip();
    }
  }

  async function openAttachmentPicker() {
    if ($('#btn-attach').disabled) return;
    let res;
    try {
      res = await window.aanya.pickAttachments();
    } catch (err) {
      toast((err && err.message) || 'Could not open file picker');
      return;
    }
    if (!res || res.canceled || !res.files || !res.files.length) return;
    const entries = res.files
      .filter((f) => f && f.size > 0) // silent zero-byte filter, same as drop
      .map((f) => ({ localId: newAttachId(), name: f.name, size: f.size, path: f.path, previewUrl: null }));
    if (!entries.length) return;
    await stageEntries(entries);
  }

  function isDropOverlayVisible() {
    const el = $('#drop-overlay');
    return !!(el && el.classList.contains('show'));
  }
  function showDropOverlay() { $('#drop-overlay').classList.add('show'); }
  function hideDropOverlay() {
    $('#drop-overlay').classList.remove('show');
    state.dragDepth = 0;
  }

  async function handleWindowDrop(e) {
    if (!e.dataTransfer || !isFileDrag(e)) return;
    if (!isSignedIn()) {
      toast('Sign in to attach files.');
      return;
    }
    const { entries, folderCount, unresolvedCount } = gatherDropEntries(e.dataTransfer);
    if (folderCount > 0) {
      toast("Folders can't be attached — drop the files inside instead.");
    }
    if (!entries.length) {
      if (unresolvedCount > 0 && !folderCount) toast("Couldn't read that file.");
      return;
    }
    const inOffice = document.getElementById('app').classList.contains('mode-office');
    await stageEntries(entries);
    if (inOffice) toast('Attached to chat — switch to Chat to view or send it.');
  }

  // The entire window is the drop target (sidebar, activity drawer, message
  // list, Office view, sign-in screen included — these are all window-level
  // listeners, never scoped to #app) so a stray file drop can never fall
  // through to Chromium's default (pasting a path into a focused input, or
  // navigating the window to the file). A depth counter handles the classic
  // dragenter/dragleave-on-a-child-element thrash.
  function wireAttachments() {
    $('#btn-attach').addEventListener('click', openAttachmentPicker);
    document.addEventListener('paste', handlePaste);

    window.addEventListener('dragenter', (e) => {
      e.preventDefault();
      if (!isFileDrag(e)) return;
      state.dragDepth += 1;
      showDropOverlay();
    });
    window.addEventListener('dragover', (e) => {
      e.preventDefault();
      if (e.dataTransfer && isFileDrag(e)) e.dataTransfer.dropEffect = 'copy';
    });
    window.addEventListener('dragleave', (e) => {
      e.preventDefault();
      state.dragDepth = Math.max(0, state.dragDepth - 1);
      if (state.dragDepth === 0) hideDropOverlay();
    });
    window.addEventListener('drop', (e) => {
      e.preventDefault();
      hideDropOverlay();
      handleWindowDrop(e);
    });
    window.addEventListener('dragend', () => hideDropOverlay());
    window.addEventListener('blur', () => hideDropOverlay());
  }

  // ── Dictation: speak instead of typing ───────────────────────
  // The mic button starts listening; the words appear in the box as they are
  // heard. Nothing stops it on a pause. Pressing the mic again stops and
  // leaves the text to read or edit; pressing send (or Enter) stops and sends.
  const dictation = { ctl: null, phase: 'idle', base: '', finishing: null };

  function dictationSetPhase(phase) {
    dictation.phase = phase;
    const btn = $('#btn-mic');
    const input = $('#composer-input');
    const listening = phase === 'listening';
    btn.classList.toggle('listening', listening);
    btn.classList.toggle('busy', phase === 'starting' || phase === 'finishing');
    btn.disabled = phase === 'starting' || phase === 'finishing';
    btn.setAttribute('aria-pressed', listening ? 'true' : 'false');
    btn.title = listening ? 'Stop listening' : 'Speak instead of typing';
    $('#composer').classList.toggle('dictating', phase !== 'idle');
    input.readOnly = phase !== 'idle';
    input.placeholder = listening ? 'Listening…' : phase === 'finishing' ? 'Writing that down…' : 'Message aanya…';
    updateSendEnabled();
  }

  function dictationShow(said) {
    const input = $('#composer-input');
    input.value = AanyaDictation.joinDictated(dictation.base, said);
    autosize(input);
    input.scrollTop = input.scrollHeight;
    updateSendEnabled();
  }

  async function startDictation() {
    if (dictation.phase !== 'idle' || state.monitorView) return;
    if (!dictation.ctl) {
      dictation.ctl = AanyaDictation.create({
        bridge: window.aanya,
        onPartial: (text) => { if (dictation.phase === 'listening') dictationShow(text); },
        onLimit: () => {
          toast('That is as long as one recording can be. Stopping here.');
          finishDictation();
        },
      });
    }
    dictation.base = $('#composer-input').value;
    dictationSetPhase('starting');
    let res;
    try { res = await dictation.ctl.start(); } catch { res = { ok: false, reason: 'failed' }; }
    if (!res || !res.ok) {
      dictationSetPhase('idle');
      const why = res && res.reason;
      toast(why === 'mic_denied' ? 'aanya can’t use the microphone. Allow it in your system’s privacy settings, then try again.'
        : why === 'no_mic' ? 'No microphone found.'
        : 'Couldn’t start listening. Try again.');
      return;
    }
    dictationSetPhase('listening');
  }

  /** Stop listening and put the final text in the box. Resolves when it is there. */
  function finishDictation() {
    if (dictation.finishing) return dictation.finishing;
    if (dictation.phase !== 'listening') return Promise.resolve();
    dictationSetPhase('finishing');
    dictation.finishing = (async () => {
      let res;
      try { res = await dictation.ctl.stop(); } catch { res = { ok: false, text: '' }; }
      const said = String((res && res.text) || '').trim();
      // Keep what is already showing when nothing better came back.
      if (said) dictationShow(said);
      dictation.finishing = null;
      dictationSetPhase('idle');
      if (!said && $('#composer-input').value === dictation.base) {
        toast(res && res.error ? 'Couldn’t turn that into text. Check your connection and try again.' : 'Didn’t catch anything.');
      }
      $('#composer-input').focus();
    })();
    return dictation.finishing;
  }

  function toggleDictation() {
    if (dictation.phase === 'idle') startDictation();
    else if (dictation.phase === 'listening') finishDictation();
  }

  // ── Send / stream ────────────────────────────────────────────
  function updateSendEnabled() {
    const text = $('#composer-input').value.trim();
    // Walkthrough preview chips are labelled demos, not attachments — they
    // must never arm the send button.
    const hasAttachment = state.staged.some((a) => !a.demo);
    const streamingHere = [...state.streams.values()].some(
      (s) => s.conversationId === state.currentId && !s.answered
    );
    const busy = streamingHere || (state.processing && state.currentId);
    // Sending while she works is normal (it's added to what she's doing), so
    // the button stays "send" and never turns into a stop button: to stop
    // something, people just say so. Files wait until she has answered.
    // While listening, send is live even before a word has appeared: pressing
    // it stops the recording and sends what was said.
    const listening = dictation.phase === 'listening';
    $('#btn-send').disabled = dictation.phase === 'finishing' || dictation.phase === 'starting'
      || (!listening && ((!text && !hasAttachment) || (hasAttachment && !!streamingHere)));
    // Files can be added at any time; sending them waits for her reply (the
    // send button and its notice handle that). The button is only off in a
    // view-only thread.
    void busy;
    $('#btn-attach').disabled = !!state.monitorView;
    $('#composer').classList.toggle('streaming', !!streamingHere && !!state.currentId);
  }

  // <send-guard> — pure (no DOM, no state): scripts/test-attachments.js
  // extracts this block from this file and runs it, so it is tested as
  // written. Order matters: a staged attachment that is uploading or errored
  // must ALWAYS produce its toast, even with empty composer text — an errored
  // chip has meta:null, so checking "anything to send?" first would swallow
  // the click silently. Only meta-bearing attachments count as sendable.
  function evaluateSend(text, staged) {
    // Walkthrough preview chips are not attachments at all: they are local,
    // clearly-labelled stand-ins the first-run tour stages so you can see what
    // a staged file looks like. They are dropped here so they can never be
    // uploaded, sent, or block a real send.
    const list = (staged || []).filter((a) => !a.demo);
    // A chip with no meta and no error is not ready either (never sendable,
    // never dropped silently) — treat it like one still uploading.
    if (list.some((a) => a.uploading || (!a.meta && !a.error))) {
      return { ok: false, reason: 'uploading', message: 'Wait for the attachment to finish uploading.' };
    }
    const failed = list.find((a) => a.error);
    if (failed) {
      return { ok: false, reason: 'failed', message: `${failed.name} failed to attach — remove it before sending.` };
    }
    const attachmentMeta = list.map((a) => a.meta).filter(Boolean);
    if (!text && !attachmentMeta.length) return { ok: false, reason: 'empty', message: '' };
    return { ok: true, attachmentMeta };
  }
  // </send-guard>

  // `opts.text` sends that text instead of the composer's (used by a Connect
  // card's Continue): the composer, its draft and any staged files are left
  // exactly as they are.
  /** A user bubble's text; quoted parts of her reply show as a quote block. */
  function setUserText(bubble, text) {
    if (window.AanyaQuote) AanyaQuote.renderUser(bubble, text);
    else bubble.textContent = text;
  }

  async function sendMessage(opts) {
    if (state.monitorView) return; // a monitor's thread is view-only
    // Sending while dictating: stop, wait for the final words, then send them.
    if (!(opts && typeof opts.text === 'string') && dictation.phase !== 'idle') {
      if (dictation.phase === 'starting') return;
      await finishDictation();
      if (!$('#composer-input').value.trim() && !state.staged.some((a) => !a.demo)) return;
    }
    const override = !!(opts && typeof opts.text === 'string');
    const typed = override ? opts.text.trim() : $('#composer-input').value.trim();
    // Parts of her reply the person selected and quoted go first (quote.js).
    const hasQuote = !override && window.AanyaQuote && AanyaQuote.has();
    if (hasQuote && !typed) { toast('Add your question about the quoted part.'); $('#composer-input').focus(); return; }
    const text = hasQuote ? AanyaQuote.wrap(typed) : typed;
    const staged = override ? [] : state.staged;
    const guard = evaluateSend(text, staged);
    if (!guard.ok) {
      if (guard.message) toast(guard.message);
      return;
    }
    const attachmentMeta = guard.attachmentMeta;
    // Which chips belong to THIS send — cleared by id once it has started,
    // so anything staged for the next message in the meantime survives.
    const sentStagedIds = new Set(staged.map((a) => a.localId));
    // Mirrors web/src/components/App.tsx's `displayText` — a typed message
    // wins; an attachment-only send shows/sends this instead of blank text.
    const displayText = text || '(attached files)';
    // A send can name its chat (text left over from a turn in another chat);
    // otherwise it goes to the chat on screen.
    const targetId = (opts && opts.conversationId) || state.currentId;
    const running = [...state.streams.values()].find(
      (s) => s.conversationId === targetId && !s.answered
    );
    const editOf = opts && Number.isFinite(Number(opts.editOf)) ? Number(opts.editOf) : null;
    if (running && targetId === state.currentId && !editOf) {
      // Files can't ride along into a running turn; plain text can.
      if (attachmentMeta.length) {
        toast('aanya is still on your last message. Send files once she has answered.');
        return;
      }
      if (await addToRunningTurn(running, text)) {
        if (!override) {
          $('#composer-input').value = '';
          autosize($('#composer-input'));
          updateSendEnabled();
        }
        return;
      }
      // Nothing took it (the reply just finished): send it as a normal turn.
    }

    let conversationId = targetId;
    const viewTokenAtSend = state.viewToken;
    try {
      if (!conversationId) {
        const title = displayText.slice(0, 40) + (displayText.length > 40 ? '…' : '');
        const created = await api('POST', '/conversations', { body: { title } });
        conversationId = created.id;
        state.conversations.unshift({
          id: created.id,
          title: created.title || title,
          updated_at: new Date().toISOString(),
          kind: 'conversation',
        });
        // Only take over the visible chat if the user is still looking at
        // the "new chat" placeholder this send started from. The POST above
        // is a network round trip — if the user has since opened a
        // different conversation (or started another new chat) while it was
        // in flight, forcing state.currentId back to this one now would yank
        // their view out from under them and paste this message (and its
        // "Working…" bubble) into whatever they've since switched to. The
        // message still sends and is still tracked below — it just doesn't
        // grab the screen.
        if (state.viewToken === viewTokenAtSend) {
          state.currentId = conversationId;
          window.aanya.settingsSet({ lastConversationId: conversationId });
          $('#chat-title').textContent = created.title || title;
          $('#messages-inner').innerHTML = '';
        }
        // Rendered once, after state.currentId is settled either way, so the
        // new row's active-highlight (or lack of it) reflects reality.
        renderConvoList();
      }
    } catch (err) {
      if (state.viewToken === viewTokenAtSend) {
        showInlineError(err.message, text);
        if (err.kind === 'unreachable') showBanner('offline', unreachableMsg(), 'Retry');
        if (err.kind === 'auth') showBanner('auth', err.message, 'OK');
      } else {
        toast(`Could not send to the new conversation: ${err.message || 'error'}`);
      }
      return;
    }

    // Whether the conversation this message belongs to is what's actually on
    // screen right now — true unconditionally for an existing conversation
    // (nothing async happened above), and only for a new one if nobody
    // navigated elsewhere during its creation (see above).
    const onScreen = state.currentId === conversationId;

    const exchange = document.createElement('div');
    exchange.className = 'exchange';
    exchange.dataset.conv = conversationId || '';
    exchange.dataset.createdAt = new Date().toISOString();
    // Built even when this send targets a conversation that is not on screen:
    // the stream keeps this element, and reopening the conversation mid-turn
    // puts it back (see _restoreLiveExchanges).
    {
      if (onScreen) {
        const empty = $('#messages-inner .empty-state');
        if (empty) empty.remove();
      }
      const user = document.createElement('div');
      user.className = 'msg msg-user';
      user.innerHTML = `<div class="bubble"></div><div class="msg-meta"></div>`;
      setUserText(user.querySelector('.bubble'), displayText);
      if (attachmentMeta.length) {
        user.insertBefore(attachChips(attachmentMeta, 'user'), user.querySelector('.msg-meta'));
      }
      user.querySelector('.msg-meta').textContent = fmtClock();
      exchange.appendChild(user);
    }

    const asst = document.createElement('div');
    asst.className = 'msg msg-assistant';
    asst._thoughts = { live: true, steps: 0, startedAt: Date.now() };
    asst._tasks = new Map();
    asst._sentText = displayText;
    asst.appendChild(assistantHead());
    const panel = document.createElement('div');
    panel.className = 'thoughts open live';
    panel.innerHTML =
      `<button type="button" class="thoughts-summary">` +
      `<span class="spin"></span><span class="label">Working… <span class="typing-dots"><span></span><span></span><span></span></span></span>` +
      `<span class="chev">${Icons.chevron()}</span></button>` +
      `<div class="thoughts-body"></div>` +
      // What the default (non-developer) view shows instead of the step list:
      // one line of what she is doing, gone once the answer lands.
      `<div class="thoughts-plain" aria-live="polite"><span class="spin"></span><span class="tp-text">Thinking…</span></div>`;
    panel.querySelector('.thoughts-summary').addEventListener('click', () => panel.classList.toggle('open'));
    panel._body = panel.querySelector('.thoughts-body');
    panel._summary = panel.querySelector('.thoughts-summary');
    panel._plain = panel.querySelector('.tp-text');
    asst.appendChild(panel);
    asst._thoughtsEl = panel;
    // The plain work log: a live line, milestones, her own updates, helpers.
    asst._wl = new AanyaWorkLog.WorkLog({ startedAt: asst._thoughts.startedAt });
    asst.appendChild(asst._wl.el);
    const ans = document.createElement('div');
    ans.className = 'answer';
    ans.innerHTML = '<div class="answer-skeleton" aria-hidden="true"><i></i><i></i><i></i></div>';
    asst.appendChild(ans);
    asst._answerEl = ans;
    asst.appendChild(assistantTime());

    exchange.appendChild(asst);
    if (onScreen) {
      $('#messages-inner').appendChild(exchange);
      scrollToBottom(true);
      if (!override) {
        $('#composer-input').value = '';
        autosize($('#composer-input'));
      }
    }

    const requestId = 'r' + Date.now() + Math.random().toString(36).slice(2, 8);
    state.streams.set(requestId, {
      conversationId,
      messageEl: asst,
      exchangeEl: exchange,
      answered: false,
      startedAt: Date.now(),
      editOf,
    });
    if (onScreen) {
      state.processing = computeConnState() === 'ok';
      $('#processing-label').classList.toggle('show', state.processing);
    }
    updateSendEnabled();
    markConversationRead(conversationId);

    // Bump convo to top
    const idx = state.conversations.findIndex((c) => c.id === conversationId);
    if (idx > 0) {
      const [row] = state.conversations.splice(idx, 1);
      row.updated_at = new Date().toISOString();
      state.conversations.unshift(row);
      renderConvoList();
    }

    try {
      await window.aanya.streamStart({
        requestId,
        conversationId,
        text: text || displayText,
        attachments: attachmentMeta.length ? attachmentMeta : undefined,
        editOf: editOf || undefined,
      });
      // Cleared only now that the send has actually started: if streamStart
      // rejects, the chips (and their preview URLs) are still staged for a
      // retry, same as the typed text. Cleared regardless of onScreen — they
      // belong to this send, not to whichever conversation is showing.
      clearStaged(sentStagedIds);
    } catch (err) {
      state.streams.delete(requestId);
      if (state.currentId === conversationId) {
        asst._answerEl.innerHTML = errorBubbleHtml(humanizeClient(err && err.message, 'aanya couldn’t send that — please try again.'), {
          retryAttrs: `data-retry-text="${escapeHtml(text)}"`,
          detail: err && (err.raw || err.message),
        });
        finishThoughts(asst, true);
        state.processing = false;
        $('#processing-label').classList.remove('show');
      }
      updateSendEnabled();
    }
  }

  function handleStreamEvent({ requestId, conversationId, event }) {
    const stream = state.streams.get(requestId);
    if (!stream || !event) return;
    const asst = stream.messageEl;
    const onScreen = conversationId === state.currentId;
    if (!onScreen) purgeForeignExchanges();

    if (event.type === 'input_request' || event.type === 'input_resolved') {
      handleInputEvent(event);
      return;
    }
    if (event.type === 'activity' && maybeShare(asst, event)) {
      if (onScreen) maybeScroll();
      return;
    }
    if (event.type === 'activity') {
      // Never show internals (model names, tool/partner names, paths, raw output).
      const text = AanyaPlain.publicLine(event.text || '');
      if (!text) return;
      // A helper's step belongs to the message that started that helper. A
      // later message's stream can carry the same helper's lines (it asked
      // about it, or nudged it); shown there they made a second, nameless
      // "A helper" row under the newest reply, next to the real one.
      const stepTask = event.task_id ? normalizeTaskId(event.task_id) : null;
      if (stepTask && !(asst && asst._tasks && asst._tasks.has(stepTask))) return;
      // Thoughts panel always (even off-screen we keep DOM if messageEl exists)
      if (asst && asst._thoughtsEl) {
        appendThoughtStep(asst, text, event.task_id);
      }
      // The Live tab shows the command log now, not thinking lines — those
      // live only in the per-message thoughts panel above.
      if (onScreen) maybeScroll();
      return;
    }

    if (event.type === 'task') {
      // The stream is the authoritative dispatch for THIS conversation's own
      // task, but a scheduled run / watcher reported on the same stream is
      // not this conversation's task — never upsert it, never claim it as
      // this conversation's, never attach a chip (that is the leak where a
      // 10-minute monitor rendered "… — done" inside the thread).
      if (isMonitorSourced(event)) return;
      // A task another conversation started is not this turn's: its updates
      // arrive on that conversation's own channels. Never adopt it here.
      if (event.conversation_id && event.conversation_id !== conversationId) return;
      upsertTask(event);
      // This stream is itself the authoritative dispatch — it was started
      // with an explicit conversationId (see sendMessage()), so a task it
      // reports belongs there even on the rare event that misses its own
      // conversation_id field.
      const id = normalizeTaskId(event.task_id || event.id);
      if (id && !state.taskOwners.has(id)) state.taskOwners.set(id, conversationId);
      // An earlier message already shows this helper (it started it): don't
      // claim it again here.
      const owner = id && $$('.msg-assistant').find((a) => a !== asst && a._tasks && a._tasks.has(id));
      if (asst && !owner) updateTaskChip(asst, event);
      if (onScreen) {
        syncProcessingLabel();
        maybeScroll();
      }
      if (event.status && isTerminal(event.status) && stream.answered) markConversationFinished(conversationId);
      else scheduleConvoIndicators();
      return;
    }

    // The reply as she writes it. A preview only: the "answer" event that
    // follows carries the finished text and replaces whatever is shown here.
    if (event.type === 'reply_start' || event.type === 'reply_delta') {
      if (stream.answered) return;
      if (event.type === 'reply_start') {
        // A new model step: what was written before it was a step, not the reply.
        stream.preview = '';
        stream.diagrams = {};
        stream._drawSince = {};
        if (stream._writer) stream._writer.shown = 0;
        return;
      }
      stream.preview = (stream.preview || '') + (event.text || '');
      writePreview(stream, asst, conversationId);
      return;
    }

    // She has started writing a file: say which, since there is no text to show meanwhile.
    if (event.type === 'preparing') {
      const plain = asst && asst._thoughtsEl && asst._thoughtsEl._plain;
      if (plain && !stream.answered && event.text) plain.textContent = `${event.text}…`;
      return;
    }

    // A helper finished a drawing: it takes the place of its marker and the
    // text held at that spot carries on.
    if (event.type === 'diagram') {
      if (stream.answered) return;
      stream.diagrams = stream.diagrams || {};
      stream.diagrams[event.index] = event.markdown ? { md: event.markdown } : { failed: true };
      writePreview(stream, asst, conversationId);
      return;
    }

    if (event.type === 'answer') {
      stream.answered = true;
      // You typed something the run finished before reading: it goes out as
      // your next message instead (its bubble is redrawn by that send).
      const leftovers = Array.isArray(event.unconsumed) ? event.unconsumed.filter((t) => t && String(t).trim()) : [];
      if (leftovers.length) {
        for (const ex of stream.extraExchanges || []) {
          const u = ex.querySelector('.msg-user[data-injected]');
          if (u && leftovers.includes(u.dataset.injected)) u.remove();
        }
        setTimeout(() => sendMessage({ text: leftovers.join('\n\n'), conversationId }), 0);
      }
      if (asst && asst._wl) asst._wl.answered();
      const answer = event.answer || '';
      if (asst && Array.isArray(event.attachments) && event.attachments.length) {
        addFiles(asst, event.attachments);
      }
      // If this turn already owns background workers, prefer the live digest
      // over the manager's one-shot ack ("3 workers on it") so the bubble
      // keeps updating as those workers finish.
      if (asst) asst._managerAnswer = answer;
      if (asst && asst._tasks && asst._tasks.size > 0) {
        endPreview(stream, asst);
        refreshDispatchAnswer(asst);
      } else if (asst && asst._answerEl) {
        // Mid-sentence when the answer lands: the writer runs on to the end
        // of the finished text, then the real answer is painted over it.
        finishPreview(stream, asst, answer, () => showAnswerText(asst, answer));
      }
      const stillRunning = [...(asst && asst._tasks ? asst._tasks.values() : [])]
        .some((t) => t.status && !isTerminal(t.status));
      finishThoughts(asst, !stillRunning);
      if (onScreen) {
        syncProcessingLabel();
        maybeScroll();
      }
      updateSendEnabled();
      refreshUsage(false);
      if (!stillRunning) markConversationFinished(conversationId);
      else scheduleConvoIndicators();
      return;
    }

    if (event.type === 'error') {
      // An error ends this turn: hand the composer back instead of leaving it
      // in "streaming" until a trailing done/closed event (which may not come).
      const failedBeforeAnswer = !stream.answered;
      stream.answered = true;
      endPreview(stream, asst);
      if (onScreen) syncProcessingLabel();
      if (failedBeforeAnswer && asst && asst._thoughts && !asst._thoughts.steps && asst._thoughtsEl) {
        asst._thoughtsEl.remove(); // "Worked for 1s · 0 steps" above an error is noise
        asst._thoughtsEl = null;
      }
      updateSendEnabled();
      if (failedBeforeAnswer && asst && asst._answerEl) {
        const msg = event.error || 'Error';
        // kind "provider": the server already wrote a sentence naming which AI
        // model failed and why; show it as is, with the raw detail underneath.
        const shown = event.kind === 'provider' ? msg : humanizeClient(msg);
        asst._answerEl.innerHTML = errorBubbleHtml(shown, { detail: event.detail || msg });
      }
      finishThoughts(asst, true);
      if (event.status === 401) showBanner('auth', 'Your sign-in expired. Please sign in again.', 'OK');
      return;
    }

    if (event.type === 'done' || event.type === 'closed') {
      if (event.type === 'closed' && event.reason === 'network' && stream.answered) {
        // Harmless post-answer tail drop — nothing to show.
      } else if (event.type === 'closed' && !stream.answered && event.reason !== 'abort') {
        if (asst && asst._answerEl && !asst._answerEl.textContent) {
          asst._answerEl.innerHTML = errorBubbleHtml(
            humanizeClient(event.message, 'The reply was cut off — please try again.'),
            { detail: event.message },
          );
        }
        finishThoughts(asst, true);
      }
      const stillRunning = [...(asst && asst._tasks ? asst._tasks.values() : [])]
        .some((t) => t.status && !isTerminal(t.status));
      if (!stillRunning) {
        state.streams.delete(requestId);
      }
      if (conversationId === state.currentId) syncProcessingLabel();
      updateSendEnabled();
      // An edited message's new version has its real ids only once reloaded
      // (that is what gives it its Edit button and 2/2 switcher).
      if (stream.editOf && stream.answered && !stillRunning && conversationId === state.currentId) {
        loadMessages(conversationId);
      }
      if (!stream.answered) scheduleConvoIndicators();
      else if (!conversationWorking(conversationId)) markConversationFinished(conversationId);
      else scheduleConvoIndicators();
    }
  }

  function abortCurrentStream() {
    for (const [id, s] of state.streams) {
      if (s.conversationId === state.currentId) {
        window.aanya.streamAbort({ requestId: id });
        toast('Stopped');
      }
    }
  }

  function finishThoughts(asst, collapse) {
    if (asst && asst._wl) {
      if (collapse) asst._wl.answered();
    }
    if (!asst || !asst._thoughtsEl) return;
    const panel = asst._thoughtsEl;
    const n = asst._thoughts.steps || 0;
    const elapsed = asst._thoughts.startedAt
      ? Math.max(1, Math.round((Date.now() - asst._thoughts.startedAt) / 1000))
      : null;
    const label = elapsed
      ? `Worked for ${elapsed}s · ${n} step${n === 1 ? '' : 's'}`
      : `${n} step${n === 1 ? '' : 's'}`;
    panel._summary.innerHTML =
      `<span class="label">${escapeHtml(label)}</span><span class="chev">${Icons.chevron()}</span>`;
    asst._thoughts.live = false;
    panel.classList.remove('live');
    if (asst._answerEl) {
      const sk = asst._answerEl.querySelector('.answer-skeleton');
      if (sk) sk.remove();
    }
    if (collapse) panel.classList.remove('open');
  }

  function appendThoughtStep(asst, text, taskId) {
    const step = parseActivityStep(text, taskId);
    if (asst._wl) asst._wl.step(step, text, taskId || null);
    if (taskId) scheduleLiveTail();
    if (!asst._thoughtsEl) return;
    asst._thoughtsEl._body.appendChild(renderThoughtStep(step));
    asst._thoughts.steps = (asst._thoughts.steps || 0) + 1;
    asst._thoughts.live = true;
    const plain = asst._thoughtsEl._plain;
    const lib = appCardsLib();
    if (step.kind === 'app-connect') addConnectCard(asst, step.app);
    const phrase = step.app && lib
      ? (step.kind === 'app-use' ? lib.usePhrase(step.app) : lib.connectPhrase(step.app))
      : step.kind === 'tool' && step.name
        ? AanyaPlain.toolPhrase(step.name)
        : AanyaPlain.stepPhrase(text);
    if (plain && phrase && plain.textContent !== phrase) plain.textContent = phrase;
  }

  // ── Monitors running: pinned above the conversations, view-only ───────
  // A scheduled job or watcher that fires runs on its own (not in any
  // conversation). While one runs, and for 15 minutes after, it sits at the
  // top of the sidebar; opening it shows the run like a chat — what it was
  // asked, its steps live, its result — with the composer switched off.

  const MONITOR_TERMINAL = new Set(['done', 'failed', 'cancelled']);
  let _monitorPollTimer = null;

  function startMonitorRunsPoll() {
    if (_monitorPollTimer) return;
    const tick = async () => {
      _monitorPollTimer = null;
      if (isSignedIn()) await pollMonitorRuns();
      const delay = state.monitorView ? 3000 : (document.hidden ? 20000 : 8000);
      _monitorPollTimer = setTimeout(tick, delay);
    };
    tick();
  }

  async function pollMonitorRuns() {
    let res;
    try { res = await api('GET', '/monitors/runs'); } catch { return; }
    const runs = (res && res.runs) || [];
    const ids = new Set();
    for (const r of runs) {
      ids.add(r.id);
      state.monitorRuns.set(r.id, r);
    }
    for (const id of [...state.monitorRuns.keys()]) {
      // Keep the runs of the monitor being viewed even after they leave the list.
      const r = state.monitorRuns.get(id);
      if (!ids.has(id) && !(r && monitorKeyOf(r) === state.monitorView)) state.monitorRuns.delete(id);
    }
    renderMonitorRuns();
    if (state.monitorView) updateMonitorView();
  }

  function monitorRunMeta(r) {
    const st = String(r.status || '').toLowerCase();
    if (st === 'failed') return 'didn’t finish';
    if (st === 'cancelled') return 'stopped';
    if (MONITOR_TERMINAL.has(st)) return 'finished';
    const secs = Number(r.elapsed_seconds) || 0;
    return secs >= 60 ? `running · ${Math.floor(secs / 60)}m` : 'running';
  }

  // Every run of one monitor carries the same key (its schedule or watcher),
  // so a monitor is ONE thread in the sidebar, not one entry per run.
  function monitorKeyOf(r) {
    return r.monitor_key || `${r.source_kind || 'schedule'}:${r.title || r.id}`;
  }

  // Runs grouped by monitor, newest activity first. Each group's `latest` is
  // what the sidebar row shows (a running one wins over a finished one).
  function monitorGroups() {
    const groups = new Map();
    for (const r of state.monitorRuns.values()) {
      const key = monitorKeyOf(r);
      let g = groups.get(key);
      if (!g) { g = { key, runs: [] }; groups.set(key, g); }
      g.runs.push(r);
    }
    for (const g of groups.values()) {
      g.runs.sort((a, b) => (a.created_at || 0) - (b.created_at || 0));
      const running = g.runs.filter((r) => !MONITOR_TERMINAL.has(String(r.status || '').toLowerCase()));
      g.latest = running.length ? running[running.length - 1] : g.runs[g.runs.length - 1];
      g.at = Math.max(...g.runs.map((r) => r.finished_at || r.started_at || r.created_at || 0));
    }
    return [...groups.values()].sort((a, b) => {
      const ar = !MONITOR_TERMINAL.has(String(a.latest.status || '').toLowerCase());
      const br = !MONITOR_TERMINAL.has(String(b.latest.status || '').toLowerCase());
      if (ar !== br) return ar ? -1 : 1;
      return b.at - a.at;
    });
  }

  function renderMonitorRuns() {
    const box = $('#monitor-runs');
    if (!box) return;
    const groups = monitorGroups();
    box.hidden = !groups.length;
    if (!groups.length) { box.innerHTML = ''; return; }
    const anyRunning = groups.some((g) => !MONITOR_TERMINAL.has(String(g.latest.status || '').toLowerCase()));
    const html = `<div class="mr-head">${anyRunning ? 'Monitors running' : 'Monitors'}</div>`
      + groups.map((g) => {
        const r = g.latest;
        const st = String(r.status || '').toLowerCase();
        const cls = MONITOR_TERMINAL.has(st) ? (st === 'done' ? 'is-done' : 'is-failed') : 'is-running';
        const count = g.runs.length > 1 ? ` · ${g.runs.length} runs` : '';
        return `<button type="button" class="mr-item ${cls}${g.key === state.monitorView ? ' active' : ''}" data-run="${escapeHtml(g.key)}">`
          + `<span class="mr-dot" aria-hidden="true"></span>`
          + `<span class="mr-title">${escapeHtml(r.title || 'Monitor')}</span>`
          + `<span class="mr-meta">${escapeHtml(monitorRunMeta(r) + count)}</span></button>`;
      }).join('');
    if (window.AanyaMorph) window.AanyaMorph.morph(box, html); else box.innerHTML = html;
    if (!box._wired) {
      box._wired = true;
      box.addEventListener('click', (e) => {
        const b = e.target.closest('.mr-item');
        if (b) openMonitorRun(b.dataset.run);
      });
    }
  }

  function setComposerViewOnly(on) {
    const input = $('#composer-input');
    $('#composer').classList.toggle('view-only', on);
    input.disabled = on;
    input.placeholder = on ? 'This monitor runs on its own — view only' : 'Message aanya…';
    const hint = $('#composer-hint');
    if (hint) hint.hidden = on;
    updateSendEnabled();
  }

  function exitMonitorView() {
    if (!state.monitorView) return;
    state.monitorView = null;
    state._mv = null;
    setComposerViewOnly(false);
    renderMonitorRuns();
  }

  function monitorRunTime(r) {
    const t = r.started_at || r.created_at;
    if (!t) return '';
    const d = new Date(t * 1000);
    const today = new Date();
    const time = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
    return d.toDateString() === today.toDateString()
      ? time
      : `${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}, ${time}`;
  }

  // One run of the monitor in its thread: a time divider, then aanya's reply.
  function addMonitorRunEntry(mv, run) {
    const id = String(run.id);
    if (mv.entries.has(id)) return mv.entries.get(id);
    const wrap = document.createElement('div');
    wrap.className = 'exchange monitor-run';
    wrap.dataset.run = id;
    wrap.dataset.at = String(run.created_at || 0);
    const when = document.createElement('div');
    when.className = 'monitor-run-time';
    when.textContent = monitorRunTime(run);
    const asst = document.createElement('div');
    asst.className = 'msg msg-assistant';
    asst.appendChild(assistantHead());
    const wl = new AanyaWorkLog.WorkLog({ startedAt: (run.started_at || run.created_at || Date.now() / 1000) * 1000 });
    asst.appendChild(wl.el);
    asst._wl = wl;
    const ans = document.createElement('div');
    ans.className = 'answer';
    asst.appendChild(ans);
    asst._answerEl = ans;
    wrap.append(when, asst);
    // Keep the runs in time order even when history arrives after live runs.
    const after = [...mv.thread.querySelectorAll('.monitor-run')]
      .find((el) => Number(el.dataset.at) > (run.created_at || 0));
    mv.thread.insertBefore(wrap, after || null);
    const entry = { wl, asst, seen: 0, finished: false };
    mv.entries.set(id, entry);
    return entry;
  }

  function fillMonitorRun(entry, run) {
    const lines = (run.recent_activity || []).map((a) => a.message || '').filter(Boolean);
    if (lines.length < entry.seen) entry.seen = 0; // the log was trimmed: start over
    for (const raw of lines.slice(entry.seen)) {
      const text = AanyaPlain.publicLine(raw);
      if (text) entry.wl.step(parseActivityStep(text, null), text, null);
    }
    entry.seen = lines.length;
    const st = String(run.status || '').toLowerCase();
    const ended = MONITOR_TERMINAL.has(st) || st === 'interrupted' || st === 'archived';
    if (ended && !entry.finished) {
      entry.finished = true;
      entry.wl.answered();
      const body = st === 'done'
        ? (run.result || 'Finished.')
        : (st === 'cancelled' ? 'This run was stopped.'
          : (st === 'interrupted' || st === 'archived') ? 'This run was cut off before it finished.'
          : `This run didn’t finish: ${run.error || 'something went wrong'}`);
      setAnswer(entry.asst._answerEl, body);
      if (Array.isArray(run.attachments) && run.attachments.length) addFiles(entry.asst, run.attachments);
      finishThoughts(entry.asst, true);
    } else if (!ended && !lines.length) {
      entry.wl.setLive('Starting', '', '');
    }
  }

  function openMonitorRun(key) {
    const g = monitorGroups().find((x) => x.key === key);
    if (!g) return;
    const run = g.latest;
    leaveOfficeForChat();
    state.viewToken += 1;
    state.currentId = null;
    state.monitorView = key;
    renderConvoList();
    renderMonitorRuns();
    $('#chat-title').textContent = run.title || 'Monitor';
    $('#processing-label').classList.remove('show');
    setComposerViewOnly(true);
    const inner = $('#messages-inner');
    inner.innerHTML = '';
    inner.dataset.conv = '';
    syncLiveTail();
    // What the monitor does, once at the top; then every run in order.
    const head = document.createElement('div');
    head.className = 'exchange monitor-thread';
    const user = document.createElement('div');
    user.className = 'msg msg-user monitor-brief';
    const tag = document.createElement('div');
    tag.className = 'monitor-tag';
    tag.textContent = run.source_kind === 'watcher' ? 'Monitor · fired by a change it watches' : 'Monitor · runs on a schedule';
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    const brief = String(run.request || run.title || '').trim();
    bubble.textContent = brief.length > 900 ? brief.slice(0, 899) + '…' : brief;
    user.append(tag, bubble);
    head.appendChild(user);
    const thread = document.createElement('div');
    thread.className = 'monitor-runs-thread';
    inner.append(head, thread);
    const mv = { key, thread, entries: new Map() };
    state._mv = mv;
    updateMonitorView();
    scrollToBottom(true);
    loadMonitorHistory(mv);
  }

  // Earlier runs of this monitor (finished before the live list's window)
  // come from saved history, so the thread shows the whole conversation.
  async function loadMonitorHistory(mv) {
    let res;
    try { res = await api('GET', `/monitors/thread?key=${encodeURIComponent(mv.key)}&limit=30`); } catch { return; }
    if (state._mv !== mv) return;
    const live = new Set(monitorGroups().find((x) => x.key === mv.key)?.runs.map((r) => String(r.id)) || []);
    for (const r of (res && res.runs) || []) {
      if (!r || r.id == null || live.has(String(r.id)) || mv.entries.has(String(r.id))) continue;
      fillMonitorRun(addMonitorRunEntry(mv, r), r);
    }
    maybeScroll();
  }

  function updateMonitorView() {
    const mv = state._mv;
    if (!mv || state.monitorView !== mv.key) return;
    const g = monitorGroups().find((x) => x.key === mv.key);
    if (!g) return;
    for (const run of g.runs) fillMonitorRun(addMonitorRunEntry(mv, run), run);
    maybeScroll();
  }

  // ── aanya asking you something: question / approval cards ─────────────
  // The brain's ask_user tool (orchestrator/user_input.py). Cards arrive on
  // the reply's stream and on /ws, and come back from GET /inputs after a
  // reload. A background helper waits for the answer; the main reply doesn't,
  // so its answer is sent as your next message.

  function inputPlacement(inp) {
    if (inp.task_id) {
      const host = findAssistantForTask(inp.task_id);
      if (host) return host;
    }
    for (const st of state.streams.values()) {
      // A finished turn's element is no longer on screen (the chat was redrawn
      // from saved history); a card put there would never be seen.
      if (st.conversationId === inp.conversation_id && st.messageEl && st.messageEl.isConnected && !inp.task_id) return st.messageEl;
    }
    return $$('#messages-inner .msg-assistant').pop() || null;
  }

  function placeInputCard(inp) {
    if (!inp || inp.conversation_id !== state.currentId) return;
    let card = $(`.ask-card[data-input-id="${inp.id}"]`);
    if (card) { card.update(inp); return; }
    if ((inp.status || 'pending') !== 'pending') return;
    const host = inputPlacement(inp);
    if (!host) return;
    card = window.AanyaAsk.cardEl(inp, { onAnswer: answerInput, onDismiss: dismissInput });
    const time = host.querySelector(':scope > .asst-time');
    if (time) host.insertBefore(card, time); else host.appendChild(card);
    maybeScroll();
  }

  function renderInputsForCurrent() {
    for (const inp of state.inputs.values()) placeInputCard(inp);
  }

  function handleInputEvent(ev) {
    const inp = ev && ev.input;
    if (!inp || !inp.id) return;
    if (ev.type === 'input_resolved' || (inp.status && inp.status !== 'pending')) {
      state.inputs.delete(inp.id);
      const card = $(`.ask-card[data-input-id="${inp.id}"]`);
      if (card) card.update(inp);
    } else {
      const known = state.inputs.has(inp.id);
      state.inputs.set(inp.id, inp);
      placeInputCard(inp);
      if (!known) notifyNeedsYou(inp);
    }
    scheduleConvoIndicators();
    if (state.currentId === inp.conversation_id) syncProcessingLabel();
  }

  /** A helper finished while the person was elsewhere: one system notice. */
  function notifyTaskFinished(t, conversationId) {
    const looking = conversationId === state.currentId && document.hasFocus() && !document.hidden;
    if (looking) return;
    const st = String(t.status || '').toLowerCase();
    const title = t.title ? String(t.title) : 'your task';
    const head = st === 'done' ? `Finished: ${title}` : st === 'failed' || st === 'error' ? `Couldn’t finish: ${title}` : `Stopped: ${title}`;
    const first = String((st === 'done' ? t.result : t.error) || '').split(/\n/).map((l) => l.trim()).find(Boolean) || '';
    try {
      const n = new Notification(head, { body: first.length > 140 ? `${first.slice(0, 139)}…` : first, silent: false });
      n.onclick = () => { window.focus(); if (conversationId) openConversation(conversationId); };
    } catch { /* notifications unavailable */ }
  }

  /** aanya looked into something on her own and wrote to the person about it
   *  (her "From aanya" chat). Show it now if that chat is open, otherwise put
   *  the chat at the top of the list and raise one notice. */
  function handleInitiativeNote(ev) {
    const cid = ev && ev.conversation_id;
    if (!cid) return;
    try { loadConversations(true); } catch { /* the list refreshes on its next load */ }
    const looking = cid === state.currentId && document.hasFocus() && !document.hidden;
    if (cid === state.currentId) { try { loadMessages(cid); } catch { /* ignore */ } }
    if (looking) return;
    const body = String(ev.text || '').replace(/\s+/g, ' ').trim();
    try {
      const n = new Notification('aanya found something for you', { body: body.length > 140 ? `${body.slice(0, 139)}…` : body, silent: false });
      n.onclick = () => { window.focus(); openConversation(cid); };
    } catch { /* notifications unavailable */ }
  }

  function notifyNeedsYou(inp) {
    const looking = inp.conversation_id === state.currentId && document.hasFocus() && !document.hidden;
    if (looking) return;
    try {
      const n = new Notification('aanya needs your answer', { body: inp.question || '', silent: false });
      n.onclick = () => { window.focus(); if (inp.conversation_id) openConversation(inp.conversation_id); };
    } catch { /* notifications unavailable */ }
  }

  async function loadPendingInputs() {
    try {
      const res = await api('GET', '/inputs');
      state.inputs.clear();
      for (const inp of (res && res.inputs) || []) state.inputs.set(inp.id, inp);
      renderInputsForCurrent();
      scheduleConvoIndicators();
    } catch { /* older brain without /inputs, or offline: no cards */ }
  }

  async function answerInput(inp, body) {
    const res = await api('POST', `/inputs/${encodeURIComponent(inp.id)}/answer`, { body });
    state.inputs.delete(inp.id);
    const card = $(`.ask-card[data-input-id="${inp.id}"]`);
    if (card) card.update({ status: 'answered', answer: (res && res.message || '').split('\n\n(Answer to:')[0] });
    scheduleConvoIndicators();
    // Nobody was waiting (the main reply asked and ended its turn): the answer
    // carries the conversation on as your next message.
    if (res && res.mode === 'message' && res.message) {
      if (state.currentId !== inp.conversation_id && inp.conversation_id) await openConversation(inp.conversation_id);
      await sendMessage({ text: res.message });
    }
  }

  async function dismissInput(inp) {
    try { await api('POST', `/inputs/${encodeURIComponent(inp.id)}/dismiss`); } catch { /* already closed */ }
    state.inputs.delete(inp.id);
    const card = $(`.ask-card[data-input-id="${inp.id}"]`);
    if (card) card.update({ status: 'dismissed' });
    scheduleConvoIndicators();
  }

  // ── Things aanya shows you while she works (share_with_user) ───────────

  function addShare(asst, text, attachments) {
    if (!asst) return;
    const files = (attachments || []).filter((f) => f && f.id);
    let box = asst._sharesEl;
    if (!box) {
      box = document.createElement('div');
      box.className = 'msg-shares';
      const before = asst._answerEl && asst._answerEl.parentNode === asst
        ? asst._answerEl : asst.querySelector(':scope > .asst-time');
      asst.insertBefore(box, before);
      asst._sharesEl = box;
    }
    const key = files.map((f) => f.id).join(',') + '|' + text;
    if ([...box.children].some((c) => c.dataset.key === key)) return;
    const card = document.createElement('div');
    card.className = 'share-card';
    card.dataset.key = key;
    if (text) {
      const t = document.createElement('div');
      t.className = 'share-text';
      t.innerHTML = AanyaMarkdown.renderMarkdownLite(text);
      card.appendChild(t);
    }
    if (files.length) {
      const { media, docs } = window.AanyaMedia.split(files);
      if (media.length) card.appendChild(window.AanyaMedia.gallery(media));
      if (docs.length) card.appendChild(attachChips(docs, 'assistant'));
    }
    box.appendChild(card);
  }

  /** An activity event carrying files is a share: show it as a card. */
  function maybeShare(asst, ev) {
    if (!asst || !ev || !Array.isArray(ev.attachments) || !ev.attachments.length) return false;
    const text = AanyaWorkLog.noteText(ev.text || '') || '';
    addShare(asst, text, ev.attachments);
    return true;
  }

  // ── Replies stay in the order the conversation happened ───────────────
  // A helper that finishes after you've already said something newer posts
  // its result at the bottom, as a reply, instead of only updating a message
  // you'd have to scroll back up to.

  function isLastExchange(asst) {
    const ex = asst && asst.closest('.exchange');
    const all = $$('#messages-inner > .exchange');
    return !ex || all[all.length - 1] === ex;
  }

  function postFollowUp(asst, event) {
    const id = normalizeTaskId(event.task_id || event.id);
    if (!id || !state.currentId || !asst || !asst.isConnected) return;
    asst._followedUp = asst._followedUp || new Set();
    if (asst._followedUp.has(id)) return;
    // One reply per helper per conversation, whichever message saw it finish.
    if ($$('#messages-inner > .exchange.follow-up').some((e) => e.dataset.taskId === id)) return;
    // A later message can hold the same helper (a status question about it).
    // Only the message that started it replies, or the answer shows twice.
    const first = $$('#messages-inner .msg-assistant').find(
      (el) => el._tasks && el._tasks.has(id) && !taskBelongsElsewhere(el, id, event.title)
    );
    if (first && first !== asst) return;
    const st = String(event.status || '').toLowerCase();
    const body = st === 'done' ? (event.result || '') : (event.error ? `I couldn’t finish this: ${event.error}` : '');
    if (!String(body).trim()) return;
    // The same result already shown in a reply on screen: nothing to add.
    const probe = String(body).replace(/\s+/g, ' ').trim().slice(0, 160);
    if (probe.length > 40 && $$('#messages-inner .msg-assistant .answer').some(
      (a) => (a.textContent || '').replace(/\s+/g, ' ').includes(probe.replace(/[*_`#>]/g, '').slice(0, 80))
    )) return;
    asst._followedUp.add(id);
    const prev = asst.closest('.exchange');
    const userText = prev && prev.querySelector('.msg-user .bubble');
    const ex = document.createElement('div');
    ex.className = 'exchange follow-up';
    ex.dataset.taskId = id;
    const msg = document.createElement('div');
    msg.className = 'msg msg-assistant';
    msg.appendChild(assistantHead());
    if (userText && userText.textContent) {
      const ref = document.createElement('button');
      ref.type = 'button';
      ref.className = 'reply-ref';
      const q = userText.textContent.trim();
      ref.textContent = `Re: ${q.length > 80 ? q.slice(0, 79) + '…' : q}`;
      ref.title = 'Show the earlier message';
      ref.addEventListener('click', () => prev.scrollIntoView({ behavior: 'smooth', block: 'center' }));
      msg.appendChild(ref);
    }
    const ans = document.createElement('div');
    ans.className = 'answer';
    ans.innerHTML = AanyaMarkdown.renderMarkdownLite(body);
    wireAnswerLinks(ans);
    msg.appendChild(ans);
    msg._answerEl = ans;
    if (Array.isArray(event.attachments) && event.attachments.length) addFiles(msg, event.attachments);
    msg.appendChild(assistantTime());
    ex.appendChild(msg);
    $('#messages-inner').appendChild(ex);
    maybeScroll();
  }

  // ── Work still going, shown under the newest message ──────────────────
  // A helper belongs to the message that started it. When you've said
  // something newer since, the same live rows are mirrored at the bottom of
  // the chat so you don't scroll up to see how it's going. The rows are the
  // owning message's own helper records, so the two can never disagree.

  let _liveTail = null;
  let _liveTailQueued = false;

  function liveTailEl() {
    if (_liveTail && _liveTail.el.isConnected) return _liveTail;
    const box = $('#messages');
    const inner = $('#messages-inner');
    if (!box || !inner || !window.AanyaWorkLog) return null;
    const el = document.createElement('div');
    el.className = 'live-tail';
    el.hidden = true;
    const ref = document.createElement('button');
    ref.type = 'button';
    ref.className = 'reply-ref';
    ref.title = 'Show the message that started this';
    const wl = new AanyaWorkLog.WorkLog({ live: true });
    wl.streaming = false;
    wl.items = [{ type: 'helpers' }];
    const note = document.createElement('div');
    note.className = 'answer live-tail-note';
    el.append(ref, wl.el, note);
    inner.after(el);
    _liveTail = { el, ref, wl, note, owner: null };
    ref.addEventListener('click', () => {
      const o = _liveTail && _liveTail.owner;
      if (o && o.isConnected) o.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });
    return _liveTail;
  }

  function scheduleLiveTail() {
    if (_liveTailQueued) return;
    _liveTailQueued = true;
    requestAnimationFrame(() => { _liveTailQueued = false; syncLiveTail(); });
  }

  function syncLiveTail() {
    const tail = liveTailEl();
    if (!tail) return;
    const helpers = new Map();
    const tasks = [];
    let owner = null;
    for (const asst of $$('#messages-inner .msg-assistant')) {
      if (!asst._tasks || !asst._wl || isLastExchange(asst)) continue;
      for (const [id, t] of asst._tasks) {
        if (!t.status || isTerminal(t.status) || isMonitorSourced(t)) continue;
        const known = state.tasks.get(id);
        if (known && known.fromHistory) continue;
        // The same id can name a newer helper elsewhere: not this one.
        if (known && known.conversation_id && known.conversation_id !== state.currentId) continue;
        if (known && taskBelongsElsewhere(asst, id, known.title)) continue;
        const h = asst._wl.helpers.get(id);
        if (!h) continue;
        helpers.set(id, h);
        tasks.push(t);
        owner = owner || asst.closest('.exchange');
      }
    }
    if (!helpers.size) {
      if (!tail.el.hidden) { tail.el.hidden = true; tail.owner = null; }
      return;
    }
    const wasHidden = tail.el.hidden;
    tail.owner = owner;
    const q = owner && owner.querySelector('.msg-user .bubble');
    const text = q && q.textContent ? q.textContent.trim() : '';
    tail.ref.textContent = text ? `Still working · Re: ${text.length > 80 ? text.slice(0, 79) + '…' : text}` : 'Still working on an earlier message';
    tail.wl.helpers = helpers;
    tail.wl.live = true;
    tail.wl.render();
    const upd = progressUpdatesText(tasks);
    if (upd !== tail._upd) {
      tail._upd = upd;
      tail.note.innerHTML = upd ? AanyaMarkdown.renderMarkdownLite(upd) : '';
      tail.note.hidden = !upd;
    }
    tail.el.hidden = false;
    if (wasHidden) maybeScroll();
    armLiveTailCheck();
  }

  // While the strip is up, check with the server every 10 s that the work it
  // shows is still running: a "done" lost on the way must not leave it up.
  let _liveTailCheck = null;
  function armLiveTailCheck() {
    if (_liveTailCheck) return;
    _liveTailCheck = setInterval(() => {
      if (!_liveTail || _liveTail.el.hidden) {
        clearInterval(_liveTailCheck);
        _liveTailCheck = null;
        return;
      }
      reconcileProcessing().catch(() => {});
    }, 10000);
  }

  /** Text typed while aanya is still on this conversation's reply: add it to
   *  that reply (the running turn reads it before its next step) and keep the
   *  thread in order — your new message, then her reply below it. Returns
   *  true when the running turn took it. */
  async function addToRunningTurn(stream, text) {
    let res;
    try {
      res = await api('POST', '/ask/inject', { body: { conversation_id: stream.conversationId, text } });
    } catch { return false; }
    if (!res || !res.queued) return false;
    const exchange = document.createElement('div');
    exchange.className = 'exchange interjection';
    exchange.dataset.conv = stream.conversationId || '';
    const user = document.createElement('div');
    user.className = 'msg msg-user';
    user.innerHTML = '<div class="bubble"></div><div class="msg-meta"></div>';
    setUserText(user.querySelector('.bubble'), text);
    user.querySelector('.msg-meta').textContent = fmtClock();
    user.dataset.injected = text;
    exchange.appendChild(user);
    const asst = stream.messageEl;
    if (asst) exchange.appendChild(asst); // her reply now sits under your newest message
    $('#messages-inner').appendChild(exchange);
    stream.extraExchanges = stream.extraExchanges || [];
    stream.extraExchanges.push(exchange);
    scrollToBottom(true);
    return true;
  }

  // ── App work in the chat: "using app" steps + "Connect X?" cards ──────
  // The pure part (parsing, dedupe, link stripping, which connect call, the
  // card's states) lives in renderer/app-cards.js; the connect poller and app
  // normalizing are shared with the Connectors tab (renderer/connectors-apps.js).

  function appCardsLib() {
    return (typeof window !== 'undefined' && window.AanyaAppCards) || null;
  }
  function connectorAppsLib() {
    return (typeof window !== 'undefined' && window.AanyaConnectorApps) || null;
  }

  // A small app logo; a failed load falls back to the plug glyph (no inline
  // handlers — the CSP forbids them).
  function appLogoEl(slug, size) {
    const span = document.createElement('span');
    span.className = 'app-logo';
    const lib = appCardsLib();
    const url = lib ? lib.logoUrl(slug) : '';
    const plug = () => {
      span.innerHTML = `<svg width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" ` +
        'stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0V8zM12 17v4"/></svg>';
    };
    if (!url) { plug(); return span; }
    const img = document.createElement('img');
    img.src = url;
    img.alt = '';
    img.width = size;
    img.height = size;
    img.loading = 'lazy';
    img.decoding = 'async';
    img.referrerPolicy = 'no-referrer';
    img.draggable = false;
    img.addEventListener('error', plug, { once: true });
    span.appendChild(img);
    return span;
  }

  // One thoughts-panel row for an app line: logo, **App**, the action, and a
  // muted account chip.
  function renderAppStep(step) {
    const p = step.app;
    const row = document.createElement('div');
    row.className = `thought-step kind-${step.kind}`;
    if (step.taskId) row.dataset.taskId = step.taskId;
    row.appendChild(appLogoEl(p.slug, 14));
    const text = document.createElement('span');
    text.className = 'ts-app';
    const name = document.createElement('strong');
    name.textContent = p.app;
    text.appendChild(name);
    const what = document.createElement('span');
    what.className = 'ts-app-action';
    what.textContent = p.type === 'use' ? (p.action || 'Working in it') : 'needs connecting';
    text.appendChild(what);
    if (p.account) {
      const chip = document.createElement('span');
      chip.className = 'ts-app-acct';
      chip.textContent = p.account;
      text.appendChild(chip);
    }
    if (isDevMode()) {
      const dev = document.createElement('span');
      dev.className = 'ts-args';
      dev.textContent = p.slug;
      text.appendChild(dev);
    }
    row.appendChild(text);
    return row;
  }

  // Each app's status is read once per session for cards shown from history.
  const appStatusCache = new Map();
  function readApp(slug, { fresh = false } = {}) {
    const CA = connectorAppsLib();
    if (!fresh && appStatusCache.has(slug)) return appStatusCache.get(slug);
    const p = api('GET', `/connectors/apps/${encodeURIComponent(slug)}`)
      .then((d) => (CA ? CA.normalizeApp(d) : null))
      .catch((err) => {
        appStatusCache.delete(slug);   // a failed read is retried next time
        throw err;
      });
    appStatusCache.set(slug, p.catch(() => null));
    return p;
  }

  // The cards under one assistant message (created on demand, right below
  // the answer).
  function appCardsHost(asst) {
    if (asst._appCardsEl) return asst._appCardsEl;
    const host = document.createElement('div');
    host.className = 'app-cards';
    if (asst._answerEl && asst._answerEl.parentNode === asst) asst._answerEl.after(host);
    else asst.appendChild(host);
    asst._appCardsEl = host;
    asst._appCards = asst._appCards || new Map();
    return host;
  }

  // Add a "Connect X?" card once per app + account. Live cards also take the
  // raw connect links out of an answer that is already on screen.
  function addConnectCard(asst, req, { fromHistory = false } = {}) {
    const lib = appCardsLib();
    if (!lib || !asst) return;
    asst._appCards = asst._appCards || new Map();
    const key = lib.cardKey(req);
    if (asst._appCards.has(key)) return;
    const card = buildConnectCard(req, { fromHistory });
    asst._appCards.set(key, card);
    appCardsHost(asst).appendChild(card.el);
    if (!fromHistory && asst._answerRaw && asst._answerEl) showAnswerText(asst, asst._answerRaw);
  }

  // An answer that has a Connect card loses the raw Composio links it replaces.
  function answerForDisplay(asst, text) {
    const lib = appCardsLib();
    return lib && asst && asst._appCards && asst._appCards.size ? lib.stripConnectLinks(text) : text;
  }

  // ── The reply while it is being written ─────────────────────────────
  // Text arrives from the server in uneven bursts. Painting each burst as it
  // lands looks jumpy, so a small writer sits in between: it holds what has
  // arrived and reveals it a few characters per frame, faster when it is
  // behind, so the words flow at an even pace. Each frame the revealed text is
  // drawn through the same in-place updater as a finished answer (nodes that
  // did not change are left alone), with none of the entrance animations a
  // finished answer gets, which is what made it flicker.

  // Half-written markdown would flash its raw marks ("**bol") before turning
  // into formatting: leave an unclosed mark at the end of the last line out
  // until its partner arrives.
  function tidyPartial(text) {
    // The finished answer has its dashes and curly quotes straightened on the
    // server; do the same to the text in flight so it doesn't change look
    // when the final version lands.
    text = text.replace(/\s*[\u2014\u2013]\s*/g, ', ').replace(/[\u201c\u201d]/g, '"')
      .replace(/[\u2018\u2019]/g, "'").replace(/\u2026/g, '...');
    const cut = text.lastIndexOf('\n') + 1;
    let last = text.slice(cut);
    const fences = (text.match(/^```/gm) || []).length;
    if (/^`{1,2}$/.test(last)) return text.slice(0, cut);   // a code fence still arriving (opening or closing)
    if (fences % 2 === 1) return text;                  // inside a code block: show as is
    if (((last.match(/\*/g) || []).length) % 2 === 1 && last.endsWith('*')) last = last.slice(0, -1);   // half of a "**"
    if (((last.match(/\*\*/g) || []).length) % 2 === 1) last = last.slice(0, last.lastIndexOf('**')) + last.slice(last.lastIndexOf('**') + 2);
    if (((last.match(/`/g) || []).length) % 2 === 1) last = last.slice(0, last.lastIndexOf('`')) + last.slice(last.lastIndexOf('`') + 1);
    // A link whose address is still arriving: show its words only.
    last = last.replace(/\[([^\]]*)\]\([^)]*$/, '$1').replace(/\[([^\]]*)$/, '$1');
    return text.slice(0, cut) + last;
  }

  function paintPartial(asst, text) {
    const el = asst && asst._answerEl;
    if (!el || !String(text || '').trim()) return;
    const html = AanyaMarkdown.renderMarkdownLite(tidyPartial(text));
    if (el._html === html) return;
    el._html = html;
    el.classList.remove('reveal');
    if (window.AanyaMorph) window.AanyaMorph.morph(el, html);
    else el.innerHTML = html;
    el.hidden = false;
    el.classList.add('is-streaming');
  }

  // How many characters to reveal this frame: a steady reading pace, rising
  // with the backlog so the writer is never more than about a second behind.
  function revealStep(backlog, dtMs, hurry) {
    const perSecond = hurry ? Math.max(900, backlog * 5) : Math.max(140, backlog * 2.2);
    return Math.max(1, Math.round((perSecond * Math.min(dtMs, 80)) / 1000));
  }

  function writePreview(stream, asst, conversationId) {
    if (!asst || !asst._answerEl) return;
    // Helpers are running for this message: its bubble shows them instead.
    if (asst._tasks && asst._tasks.size > 0) return;
    let w = stream._writer;
    if (!w) w = stream._writer = { shown: 0, raf: 0, last: 0, done: null, target: null };
    if (w.raf) return;
    const tick = (now) => {
      w.raf = 0;
      const raw = w.target != null ? w.target : (stream.preview || '');
      // Drawings still being made hold the text at their spot (placeholder
      // shown); a finished one takes its marker's place.
      let held = window.AanyaDiagramStream.apply(raw, stream.diagrams);
      if (held.waiting >= 0) {
        const since = stream._drawSince || (stream._drawSince = {});
        if (!since[held.waiting]) {
          since[held.waiting] = now;
          setTimeout(() => writePreview(stream, asst, conversationId), 46000);
        } else if (now - since[held.waiting] > 45000) {
          (stream.diagrams || (stream.diagrams = {}))[held.waiting] = { failed: true };
          held = window.AanyaDiagramStream.apply(raw, stream.diagrams);
        }
      }
      const target = held.text;
      if (w.shown > target.length) w.shown = target.length;
      const backlog = target.length - w.shown;
      if (backlog > 0) {
        const dt = w.last ? now - w.last : 16;
        let next = Math.min(target.length, w.shown + revealStep(backlog, dt, w.target != null));
        // Land on a word boundary when one is close, so words appear whole.
        const sp = target.indexOf(' ', next);
        if (sp !== -1 && sp - next <= 6) next = sp + 1;
        next = window.AanyaDiagramStream.atomicEnd(target, next);
        w.shown = next;
        paintPartial(asst, target.slice(0, w.shown));
        if (conversationId === state.currentId) maybeScroll();
      }
      w.last = now;
      if (w.shown < target.length) { w.raf = requestAnimationFrame(tick); return; }
      w.last = 0;
      if (w.done) { const done = w.done; w.done = null; done(); }
    };
    w.raf = requestAnimationFrame(tick);
  }

  // The finished answer arrived. If the writer is still catching up, it runs
  // on (quickly) through the finished text and `paint` is called at the end;
  // otherwise `paint` runs now.
  function finishPreview(stream, asst, finalText, paint) {
    const w = stream && stream._writer;
    const finish = () => { endPreview(stream, asst); paint(); };
    const previewing = w && asst && asst._answerEl && asst._answerEl.classList.contains('is-streaming');
    if (!previewing || document.hidden || w.shown >= String(finalText || '').length) { finish(); return; }
    w.target = String(finalText || '');
    w.done = finish;
    if (!w.raf) writePreview(stream, asst, stream.conversationId);
    // Never leave the real answer waiting on an animation frame that may not come.
    setTimeout(() => { if (w.done) { w.done = null; finish(); } }, 1500);
  }

  function endPreview(stream, asst) {
    const w = stream && stream._writer;
    if (w) {
      if (w.raf) cancelAnimationFrame(w.raf);
      w.raf = 0; w.done = null; w.target = null;
    }
    if (asst && asst._answerEl) asst._answerEl.classList.remove('is-streaming');
  }

  function showAnswerText(asst, text) {
    asst._answerRaw = text;
    const shown = answerForDisplay(asst, text);
    setAnswer(asst._answerEl, shown);
    asst._answerEl.hidden = !String(shown || '').trim();
  }

  const CARD_BUTTON = {
    connect: { label: 'Connect', primary: true },
    dismiss: { label: 'Not now' },
    continue: { label: 'Continue', primary: true },
    cancel: { label: 'Cancel' },
    reopen: { label: 'Open sign-in again' },
    retry: { label: 'Try again', primary: true },
    'continue-chat': { label: 'Continue', primary: true },
  };

  function buildConnectCard(req, { fromHistory }) {
    const lib = appCardsLib();
    const CA = connectorAppsLib();
    const card = {
      req,
      phase: 'offer',
      app: null,       // the app as last read (normalized)
      plan: null,      // planConnect() result
      target: null,    // { accountId, name } being polled
      url: null,
      poller: null,
      error: null,
      continued: false,
      el: document.createElement('div'),
    };
    card.el.className = 'app-card';
    card.el.setAttribute('role', 'group');
    card.el.setAttribute('aria-label', lib.cardTitle(req));

    const go = (event) => {
      const was = card.phase;
      card.phase = lib.next(card.phase, event);
      if (card.phase !== was) render();
    };

    const needsKey = () => !!(CA && card.app && CA.needsKey(card.app));

    function subLine() {
      const who = req.app + (req.account ? ` (${req.account})` : '');
      switch (card.phase) {
        case 'checking': return `Checking ${req.app}…`;
        case 'opening': return 'Opening the sign-in page…';
        case 'waiting': return needsKey()
          ? `Finish connecting ${who} on the connect page in your browser.`
          : `Finish signing in to ${who} in your browser.`;
        case 'timeout': return 'Didn’t finish? Try again.';
        case 'failed': return `${who} didn’t connect. Try again.`;
        case 'error': return card.error || 'That didn’t work. Please try again.';
        case 'connected': return card.continued ? 'Told aanya to carry on.' : 'aanya can use it now.';
        default: return lib.cardNeedLine(req);
      }
    }

    function render() {
      const el = card.el;
      const focusAct = el.contains(document.activeElement)
        ? (document.activeElement.getAttribute('data-act') || '') : null;
      el.dataset.phase = card.phase;
      el.innerHTML = '';
      el.classList.toggle('is-collapsed', card.phase === 'dismissed');
      el.classList.toggle('is-connected', card.phase === 'connected');

      if (card.phase === 'dismissed') {
        const line = document.createElement('span');
        line.className = 'ac-muted';
        line.textContent = lib.dismissedLine(req);
        const sep = document.createElement('span');
        sep.className = 'ac-muted';
        sep.textContent = ' · ';
        const btn = cardButton('reopen', 'Connect', 'ac-link');
        el.append(appLogoEl(req.slug, 14), line, sep, btn);
        restoreFocus(focusAct);
        return;
      }

      const head = document.createElement('div');
      head.className = 'ac-head';
      head.appendChild(appLogoEl(req.slug, 26));
      const text = document.createElement('div');
      text.className = 'ac-text';
      const title = document.createElement('div');
      title.className = 'ac-title';
      if (card.phase === 'connected') {
        title.innerHTML = `<span class="ac-check">${Icons.check()}</span>`;
        title.appendChild(document.createTextNode(lib.connectedLine(req)));
      } else {
        title.textContent = lib.cardTitle(req);
      }
      text.appendChild(title);
      const sub = document.createElement('div');
      sub.className = 'ac-sub' + (card.phase === 'error' || card.phase === 'failed' ? ' is-error' : '');
      sub.setAttribute('aria-live', 'polite');
      if (card.phase === 'checking' || card.phase === 'opening' || card.phase === 'waiting') {
        const spin = document.createElement('span');
        spin.className = 'spin';
        sub.appendChild(spin);
      }
      sub.appendChild(document.createTextNode(subLine()));
      text.appendChild(sub);
      if (isDevMode()) {
        const dev = document.createElement('div');
        dev.className = 'ac-dev';
        dev.textContent = req.slug + (req.account ? ` · ${req.account}` : '');
        text.appendChild(dev);
      }
      head.appendChild(text);
      el.appendChild(head);

      if (card.phase === 'keyhint' && CA && card.app) {
        const hint = document.createElement('div');
        hint.className = 'ac-hint';
        hint.textContent = CA.keyHint(card.app);
        el.appendChild(hint);
      }

      const acts = lib.buttonsFor(card.phase).filter((a) => !(a === 'continue-chat' && card.continued));
      if (acts.length || (card.phase === 'keyhint' && card.app && card.app.key_help_url)) {
        const row = document.createElement('div');
        row.className = 'ac-actions';
        for (const a of acts) row.appendChild(cardButton(a));
        if (card.phase === 'keyhint' && card.app && card.app.key_help_url) {
          const help = cardButton('key-help', 'Where do I find it?', 'ac-link');
          help.insertAdjacentHTML('afterbegin', Icons.external(12));
          row.insertBefore(help, row.lastChild);
        }
        el.appendChild(row);
      }
      restoreFocus(focusAct);
    }

    function cardButton(act, label, cls) {
      const spec = CARD_BUTTON[act] || {};
      const b = document.createElement('button');
      b.type = 'button';
      b.className = cls || ('ac-btn' + (spec.primary ? ' is-primary' : ''));
      b.setAttribute('data-act', act);
      b.textContent = label || spec.label || act;
      if (act === 'connect' || act === 'retry') b.setAttribute('aria-label', `${b.textContent}: ${req.app}`);
      return b;
    }

    function restoreFocus(act) {
      if (act === null) return;
      const el = (act && card.el.querySelector(`[data-act="${act}"]`)) || card.el.querySelector('button');
      if (el) { try { el.focus({ preventScroll: true }); } catch { /* ignore */ } }
    }

    function failText(err) {
      const status = err && err.status;
      if ((status === 400 || status === 409) && err.message) return err.message;
      if (isDevMode() && err && (err.raw || err.message)) return `That didn’t work. (${err.raw || err.message})`;
      return humanizeClient(err && err.message, 'That didn’t work. Please try again.');
    }

    async function startConnect(event) {
      go(event);                                 // → checking
      if (card.phase !== 'checking') return;
      let app;
      try {
        app = await readApp(req.slug, { fresh: true });
      } catch (err) {
        card.error = failText(err);
        go('error');
        return;
      }
      card.app = app;
      card.plan = lib.planConnect(app, req.account);
      if (card.plan.kind === 'already') { go('already'); return; }
      if (needsKey()) { go('keyhint'); return; }
      openConnect();
    }

    async function openConnect() {
      go('open');                                 // → opening
      if (card.phase !== 'opening' || !CA) return;
      const app = card.app;
      const plan = card.plan || { kind: 'first' };
      let data;
      try {
        data = await api('POST', `/connectors/apps/${encodeURIComponent(req.slug)}/connect`, { body: lib.planBody(plan) });
      } catch (err) {
        if (card.phase !== 'opening') return;
        card.error = failText(err);
        go('error');
        return;
      }
      if (card.phase !== 'opening') return;      // cancelled meanwhile
      const url = data && typeof data.redirect_url === 'string' ? data.redirect_url : '';
      if (!/^https:\/\//i.test(url)) {
        card.error = 'That didn’t work. Please try again.';
        go('error');
        return;
      }
      card.url = url;
      card.target = {
        accountId: (data && data.account_id) || plan.accountId || null,
        name: (data && data.name) || plan.name || null,
      };
      window.aanya.openExternal(url);
      go('waiting');
      const before = card.target.accountId ? CA.pickAccount(app, card.target.accountId, null) : null;
      const watch = !!(card.target.accountId || card.target.name);
      card.poller = CA.createConnectPoller({
        initialStatus: before ? before.status : (plan.kind === 'first' ? app.status : 'disconnected'),
        pick: watch ? (fresh) => CA.pickAccount(fresh, card.target.accountId, card.target.name) : null,
        fetchStatus: () => readApp(req.slug, { fresh: true }),
        onChange: (phase, fresh) => {
          if (fresh) { card.app = fresh; appStatusCache.set(req.slug, Promise.resolve(fresh)); }
          if (phase === 'waiting' || phase === 'cancelled') return;
          card.poller = null;
          go(phase);                               // connected | timeout | failed
        },
      });
      card.poller.start();
    }

    function stopPoll() {
      if (card.poller) { card.poller.cancel(); card.poller = null; }
    }

    card.el.addEventListener('click', (e) => {
      const b = e.target.closest('button[data-act]');
      if (!b || !card.el.contains(b) || b.disabled) return;
      const act = b.getAttribute('data-act');
      if (act === 'connect') startConnect('connect');
      else if (act === 'retry') { stopPoll(); startConnect('retry'); }
      else if (act === 'continue') openConnect();
      else if (act === 'key-help') { if (card.app && card.app.key_help_url) window.aanya.openExternal(card.app.key_help_url); }
      else if (act === 'cancel') { stopPoll(); go('cancel'); }
      else if (act === 'dismiss') { stopPoll(); go('dismiss'); }
      else if (act === 'reopen') {
        if (card.phase === 'waiting') { if (card.url) window.aanya.openExternal(card.url); }
        else go('reopen');
      } else if (act === 'continue-chat') {
        const replying = [...state.streams.values()].some((st) => st.conversationId === state.currentId && !st.answered);
        if (replying) { toast('aanya is still replying — try again in a moment.'); return; }
        card.continued = true;
        render();
        sendMessage({ text: lib.continueText(req) });
      }
    });

    render();

    // A card shown from history opens already Connected when it is.
    if (fromHistory) {
      readApp(req.slug).then((app) => {
        if (app && lib.isConnectedFor(app, req.account) && (card.phase === 'offer' || card.phase === 'dismissed')) {
          card.app = app;
          go('already');
        }
      }).catch(() => { /* stays an offer */ });
    }
    return card;
  }

  // ── Activity parse/render (ported) ───────────────────────────
  // Shared with office.js via window.AanyaText (defined in markdown.js).
  // Guarded on `typeof window` so the module's node-test escape hatch (the
  // module.exports block at the bottom) can call the pure helpers below that
  // strip ANSI — `window` simply does not exist in that context.
  function stripAnsi(s) {
    return (typeof window !== 'undefined' && window.AanyaText && AanyaText.stripAnsi)
      ? AanyaText.stripAnsi(s)
      : String(s || '').replace(/\x1b\[[0-9;]*m/g, '');
  }

  function parseActivityStep(text, taskId) {
    const raw = stripAnsi(text).replace(/\s+$/, '');
    // "using app gmail: Gmail · Send email · Work" / "connect app gmail: Gmail"
    const appLine = appCardsLib() ? appCardsLib().parseAppLine(raw) : null;
    if (appLine) {
      return {
        kind: appLine.type === 'use' ? 'app-use' : 'app-connect',
        name: '', args: '', icon: '', raw, app: appLine,
        taskId: taskId || (raw.match(/┃\s*(t\d+)/) || [])[1] || null,
      };
    }
    const cleaned = raw
      .replace(/^\s*[→➜]\s*/, '')
      .replace(/^\s*┃\s*t\d+\s+[^\s]*\s+/, '')
      .replace(/^\s*┃\s*t\d+\s+/, '')
      .replace(/^\s*↳\s*/, '')
      .trim();

    let kind = 'info';
    let name = '';
    let args = '';
    let icon = '·';

    const toolUse = cleaned.match(/^using tool:\s*([a-zA-Z0-9_]+)\s*(?:\((.*)\))?/i);
    if (toolUse) {
      kind = 'tool';
      name = toolUse[1];
      args = toolUse[2] || '';
      icon = '⚙';
    } else if (/^tool\s+\S+\s+failed/i.test(cleaned) || /✗\s*tool/i.test(cleaned)) {
      kind = 'tool-fail';
      const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
      name = m ? m[1] : '';
      args = cleaned;
      icon = '✗';
    } else if (/^tool\s+\S+\s+done/i.test(cleaned)) {
      kind = 'tool-done';
      const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
      name = m ? m[1] : '';
      icon = '✓';
    } else if (/thinking/i.test(cleaned)) {
      kind = 'thinking';
      args = cleaned;
      icon = '…';
    } else if (/↳/.test(raw) || /^\s{2,}/.test(raw)) {
      kind = 'sub';
      args = cleaned || raw.trim();
      icon = '↳';
    } else if (/▶|started|»\s*\[|reviewing/i.test(cleaned)) {
      kind = 'task';
      args = cleaned;
      icon = '▶';
    } else if (/✓|done\b/i.test(cleaned) && /task|t\d+/i.test(raw)) {
      kind = 'task';
      args = cleaned;
      icon = '✓';
    } else if (/✗|error|failed|refused/i.test(cleaned)) {
      kind = 'error';
      args = cleaned;
      icon = '✗';
    } else {
      args = cleaned || raw.trim();
      icon = '·';
    }

    const inferredTask = taskId || (raw.match(/┃\s*(t\d+)/) || raw.match(/\[(t\d+)\]/) || [])[1] || null;
    return { kind, name, args, icon, raw, taskId: inferredTask };
  }

  // ── Saying what background work is doing, in words ──────────────────────
  // Task state reaches the renderer as enum-ish strings: "started"/"running",
  // "thinking (DeepSeekProvider)...", sometimes a raw JSON blob as
  // current_step. These helpers turn that into sentence-shaped prose and are
  // shared by the chat digest, the task chip, the task card and the
  // thought-step output, so every surface talks about work the same way.
  // Pure + DOM-free (the Node routing harness can lock the wording).

  const TASK_STATE_WORD = {
    queued: 'queued',
    started: 'started',
    running: 'running',
    done: 'done',
    failed: 'failed',
    error: 'failed',
    cancelled: 'cancelled',
    canceled: 'cancelled',
    interrupted: 'interrupted',
  };

  function taskStateWord(status) {
    const s = String(status == null ? '' : status).trim().toLowerCase();
    if (!s) return 'running';
    return TASK_STATE_WORD[s] || s;
  }

  // What the state MEANS, for a pill: "working", "finished", "failed"…
  function taskStateVerb(status) {
    const s = taskStateWord(status);
    if (s === 'done') return 'finished';
    if (s === 'failed') return 'failed';
    if (s === 'cancelled' || s === 'canceled') return 'cancelled';
    if (s === 'interrupted') return 'was interrupted';
    if (s === 'queued') return 'queued';
    if (s === 'started') return 'starting';
    return 'working';
  }

  // "DeepSeekProvider" → "DeepSeek"; "openai/gpt-x" → "gpt-x".
  function humanizeProvider(raw) {
    let s = String(raw == null ? '' : raw).trim().replace(/Provider$/i, '').trim();
    if (!s) return '';
    s = s.split(/[/:]/).pop().trim();
    return s;
  }

  function looksLikeJson(text) {
    const s = String(text == null ? '' : text).trim();
    if (!s || (s[0] !== '{' && s[0] !== '[')) return false;
    try { JSON.parse(s); return true; } catch (err) { /* not valid JSON */ }
    // A clipped payload is still JSON-shaped: brace-led, structured, not prose.
    return s.split('\n').length > 1 && /[:{,]\s*"?[A-Za-z0-9_$-]+"?\s*:/.test(s);
  }

  // Markdown the renderer would actually do something with. Anything else keeps
  // its exact line layout instead of being re-flowed into paragraphs.
  function looksLikeMarkdown(text) {
    const s = String(text == null ? '' : text);
    if (!s) return false;
    if (/^```/m.test(s)) return true;
    if (/^[ \t]{0,3}#{1,6}[ \t]+\S/m.test(s)) return true;
    if (/^[ \t]{0,3}([-*+]|\d+[.)])[ \t]+\S/m.test(s)) return true;
    if (/\[[^\]]+\]\([^)\s]+\)/.test(s)) return true;
    if (/\*\*[^*\n]+\*\*|`[^`\n]+`/.test(s)) return true;
    if (/^[ \t]*\|.+\|[ \t]*$/m.test(s)) return true;
    return false;
  }

  // Tool output / task results used to be printed as escaped text, which is why
  // JSON and code arrived as a wall of paragraphs. One renderer for every one
  // of those surfaces: fenced markdown goes through the shared renderer, bare
  // JSON is fenced as ```json so it reads as code, other markup goes through
  // the renderer too, and plain log text keeps every line break it came with.
  const MAX_OUTPUT_CHARS = 20000;

  function renderOutputHtml(text) {
    const raw = stripAnsi(String(text == null ? '' : text)).replace(/\s+$/, '');
    if (!raw) return '';
    const clipped = raw.length > MAX_OUTPUT_CHARS
      ? `${raw.slice(0, MAX_OUTPUT_CHARS)}\n… (truncated)`
      : raw;
    const trimmed = clipped.trim();
    if (looksLikeJson(trimmed)) {
      return AanyaMarkdown.renderMarkdownLite('```json\n' + trimmed + '\n```');
    }
    if (/^```/m.test(clipped) || looksLikeMarkdown(clipped)) {
      return AanyaMarkdown.renderMarkdownLite(clipped);
    }
    return `<div class="out-plain">${escapeHtml(clipped)}</div>`;
  }

  // A markdown-rendered detail block for the task card / error surfaces.
  function outputBlock(text, cls) {
    const div = document.createElement('div');
    div.className = cls || 'md-out';
    div.innerHTML = renderOutputHtml(text);
    return div;
  }

  // current_step → a bare predicate ("thinking the request through with
  // DeepSeek"), so callers can say "it is <predicate>".
  function describeStep(raw) {
    let s = stripAnsi(String(raw == null ? '' : raw)).replace(/\s+/g, ' ').trim();
    if (!s) return '';
    if (looksLikeJson(s)) {
      // The worker posted a structured (JSON) status instead of a sentence.
      return 'posting a structured JSON status update';
    }
    let m = s.match(/^thinking\s*(?:\(([^)]*)\))?\.{0,3}$/i);
    if (m) return 'thinking the request through before its next move';
    m = s.match(/^using\s+(?:tool:?\s*)?([A-Za-z0-9_.\-]+)\s*(?:\(([^)]*)\))?\.{0,3}$/i);
    if (m) {
      const tool = String(m[1]).replace(/[_-]+/g, ' ').trim();
      const arg = String(m[2] || '').replace(/\s+/g, ' ').trim();
      return `running the ${tool} tool${arg ? ` (${arg})` : ''}`;
    }
    m = s.match(/^step\s+(\d+)\s*(?:\/|of)\s*(\d+)\s*:?\s*(.*)$/i);
    if (m) {
      const tail = m[3].replace(/[.\s]+$/, '');
      return tail
        ? `past step ${m[1]} of ${m[2]} — ${tail.charAt(0).toLowerCase()}${tail.slice(1)}`
        : `on step ${m[1]} of ${m[2]}`;
    }
    if (/^(wrapping up|finishing|finali[sz]ing)\b/i.test(s)) {
      return 'wrapping up and writing the final answer';
    }
    if (s.length > 160) s = `${s.slice(0, 160).replace(/\s+\S*$/, '')}…`;
    return s.charAt(0).toLowerCase() + s.slice(1).replace(/[.\s]+$/, '');
  }

  // The card's one-line "where is it" sentence.
  function statusSentence(status, describe, fromHistory) {
    const s = String(status || 'unknown').toLowerCase();
    const suffix = fromHistory ? ' (last known state — the app was closed while this ran)' : '';
    if (s === 'queued') return `It is queued and will start as soon as a worker is free.${suffix}`;
    if (s === 'started' || s === 'running' || s === 'unknown') {
      return `${describe ? `It is working — ${describe}.` : 'It is working right now.'}${suffix}`;
    }
    if (s === 'done') return `It finished.${suffix}`;
    if (s === 'failed' || s === 'error') return `It failed.${suffix}`;
    if (s === 'cancelled' || s === 'canceled') return `It was cancelled.${suffix}`;
    if (s === 'interrupted') return `It was interrupted — aanya restarted before it finished.${suffix}`;
    return `State: ${s}${suffix}`;
  }

  // "2m 14s" — never reads the clock, only what the event carried.
  function elapsedClause(seconds) {
    let secs = Number(seconds);
    if (!Number.isFinite(secs) || secs < 0) return '';
    secs = Math.round(secs);
    const mins = Math.floor(secs / 60);
    const hours = Math.floor(mins / 60);
    if (hours) return `${hours}h ${String(mins % 60).padStart(2, '0')}m`;
    if (mins) return `${mins}m ${String(secs % 60).padStart(2, '0')}s`;
    return `${secs}s`;
  }

  // The pill's text: the work and what it is doing, never "t2 · title · running".
  function taskChipLabel(t, opts = {}) {
    const src = t || {};
    if (!opts.dev) {
      const title = String(src.title || 'Background work').trim() || 'Background work';
      const word = AanyaPlainSafe().statusWord(src.status, src.fromHistory);
      if (word !== 'Working') return `${title} — ${word}`;
      const doing = AanyaPlainSafe().stepPhrase(src.current_step || src.currentStep);
      return doing ? `${title} — ${doing.replace(/…$/, '')}…` : `${title} — Working…`;
    }
    const title = String(src.title || src.id || src.task_id || 'background work').trim() || 'background work';
    const verb = taskStateVerb(src.status);
    if (verb !== 'working' && verb !== 'starting') return `${title} — ${verb}`;
    const stage = describeStep(src.current_step || src.currentStep);
    if (!stage) return `${title} — ${verb}`;
    const brief = stage.length > 64 ? `${stage.slice(0, 64).replace(/\s+\S*$/, '')}…` : stage;
    return `${title} — ${verb}: ${brief}`;
  }

  function renderThoughtStep(step) {
    if (step.app) return renderAppStep(step);
    const isTool = step.kind === 'tool' || step.kind === 'tool-done' || step.kind === 'tool-fail';
    const row = document.createElement(isTool ? 'details' : 'div');
    row.className = `thought-step kind-${step.kind}`;
    if (step.taskId) row.dataset.taskId = step.taskId;

    const nameHtml = step.name
      ? `<span class="ts-name">${escapeHtml(step.name.replace(/_/g, ' '))}</span>`
      : '';
    const argsHtml = step.args
      ? `<span class="ts-args">${escapeHtml(String(step.args).slice(0, 200))}</span>`
      : '';

    if (isTool) {
      // Tool output is markdown: fenced code and inline code render, and a bare
      // JSON payload becomes a ```json block instead of a wall of paragraphs.
      const out = renderOutputHtml(step.output);
      row.innerHTML =
        `<summary><span class="ts-icon">${escapeHtml(step.icon)}</span>` +
        `<span>${nameHtml}${argsHtml ? ' ' + argsHtml : ''}</span></summary>` +
        (out
          ? `<div class="ts-output">${out}</div>`
          : `<div class="ts-output" style="display:none"></div>`);
    } else {
      // A one-line thinking/status row: inline markdown only (bold, `code`,
      // links) — no block structure in a single row.
      row.innerHTML =
        `<span class="ts-icon">${escapeHtml(step.icon)}</span>` +
        `<span>${nameHtml}${argsHtml || AanyaMarkdown.renderInline(escapeHtml(step.raw || ''))}</span>`;
    }
    return row;
  }

  // ── Live / Tasks panel ──────────────────────────────────────
  function classifyLine(text) {
    const t = text.toLowerCase();
    if (t.includes('✗') || t.includes('error') || t.includes('failed') || t.includes('refused')) return 'error';
    if (t.includes('⚠') || t.includes('still working') || t.includes('slow')) return 'warn';
    if (t.includes('✓') || / done\b/.test(t) || t.startsWith('✓')) return 'success';
    return 'info';
  }

  // ---- Live tab: the command log ------------------------------------
  // One row per tool call recorded by the server's command_log, streamed by
  // main via window.aanya.logsStart (GET /logs/stream). 'device' = what ran
  // on this user's Mac; 'server' (admins only) = the aanya-server box.
  //
  // AANYA_DEV_LOGS (state.settings.devLogs): local-dev-only unified Live view
  // that ALSO renders /ws activity + task_log into this same list and hides
  // the scope toggle. AUTHZ: client-side view choice only — never requests
  // scope=server; /ws brain lines remain admin-gated server-side
  // (_ADMIN_ONLY_EVENTS); /logs/stream still goes through logs._authorize.

  function isDevLogs() {
    return !!(state.settings && state.settings.devLogs);
  }

  // Persisted user setting (Settings → Developer mode). Gates whether the
  // Live tab exists at all. Not the same as isDevLogs(), which is the
  // env-driven AANYA_DEV_LOGS flag and only changes what Live shows.
  function isDevMode() {
    return !!(state.settings && state.settings.devMode);
  }

  function isAdminUser() {
    const a = state.auth || {};
    return !!((a.mode === 'session' || a.mode === 'legacy') && a.user && a.user.is_admin);
  }

  function cmdSignedIn() {
    const a = state.auth || {};
    return (a.mode === 'session' || a.mode === 'legacy') && a.reachable !== false;
  }

  function cmdScopeAllowed(scope) {
    return scope === 'device' || (scope === 'server' && isAdminUser());
  }

  function cmdDefaultScope() {
    // Unified dev view must NOT request scope=server (authz: flag is not a bypass).
    if (isDevLogs()) return 'device';
    return isAdminUser() ? 'server' : 'device';
  }

  function cmdEmptyHtml() {
    if (isDevLogs()) {
      return activityEmpty('No activity yet', 'Steps aanya takes will stream in here.', 'sparkle');
    }
    return state.cmdLog.scope === 'server'
      ? activityEmpty('Nothing yet', 'Server activity will appear here.', 'sparkle')
      : activityEmpty('Nothing yet', 'Commands aanya runs on your Mac will appear here.', 'sparkle');
  }

  function renderScopeBar() {
    const bar = $('#scope-bar');
    if (!bar) return;
    // Local-dev unified Live: one list, no scope toggle.
    if (isDevLogs()) {
      bar.innerHTML = '';
      bar.hidden = true;
      return;
    }
    const scope = state.cmdLog.scope || cmdDefaultScope();
    bar.innerHTML = '';
    if (isAdminUser()) {
      const seg = document.createElement('div');
      seg.className = 'scope-seg';
      seg.setAttribute('role', 'tablist');
      seg.setAttribute('aria-label', 'Command log scope');
      for (const [value, label] of [['device', 'This device'], ['server', 'Server']]) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'scope-btn' + (scope === value ? ' active' : '');
        b.dataset.scope = value;
        b.setAttribute('role', 'tab');
        b.setAttribute('aria-selected', scope === value ? 'true' : 'false');
        b.textContent = label;
        seg.appendChild(b);
      }
      bar.appendChild(seg);
    } else {
      // A normal user has no way to ask for the server scope.
      const cap = document.createElement('span');
      cap.className = 'scope-caption';
      cap.textContent = 'This device';
      bar.appendChild(cap);
    }
    bar.hidden = state.activityTab !== 'live';
  }

  function setCmdNote(text) {
    state.cmdLog.note = text || '';
    const el = $('#scope-note');
    if (!el) return;
    el.textContent = state.cmdLog.note;
    el.hidden = !state.cmdLog.note;
  }

  function stopCmdLog() {
    const id = state.cmdLog.streamId;
    state.cmdLog.streamId = null;
    if (id) { try { window.aanya.logsStop({ streamId: id }); } catch { /* ignore */ } }
  }

  // True once a Live row arrived while the reader was not at the tail.
  // The jump button is this flag, not "the user has scrolled".
  let liveNewBelow = false;
  let liveJumping = false;

  function liveWatching() {
    return !!(state.settings && state.settings.activityOpen && state.activityTab === 'live');
  }

  function setLiveJump(show) {
    const btn = $('#live-jump');
    if (!btn) return;
    const on = !!show && liveWatching();
    btn.classList.toggle('show', on);
    btn.hidden = !on;
  }

  function refreshLiveJump() {
    const box = $('#activity-live');
    const empty = !box || !state.liveLines.length || !!box.querySelector('.activity-empty');
    if (!liveWatching() || !liveNewBelow || empty || isNearBottom(box)) {
      if (liveWatching() && box && isNearBottom(box)) liveNewBelow = false;
      setLiveJump(false);
      return;
    }
    setLiveJump(true);
  }

  // stick was measured BEFORE the append. Apply it after the DOM mutation.
  function finishLiveAppend(box, stick, countUnread) {
    if (stick) {
      box.scrollTop = box.scrollHeight;
      liveNewBelow = false;
      setLiveJump(false);
      return;
    }
    liveNewBelow = true;
    const empty = !state.liveLines.length || !!box.querySelector('.activity-empty');
    setLiveJump(liveWatching() && !empty);
    if (!liveWatching() && countUnread) {
      state.activityUnread += 1;
      updateActivityBadge();
    }
  }

  function resetCmdRows() {
    state.liveLines = [];
    state.cmdLog.ids.clear();
    state.cmdLog.gotRows = false;
    liveNewBelow = false;
    const box = $('#activity-live');
    if (box) box.innerHTML = cmdEmptyHtml();
    setLiveJump(false);
  }

  async function startCmdLog() {
    stopCmdLog();
    if (!cmdSignedIn()) { setCmdNote(''); return; }
    // Dev unified view: always device scope — never scope=server (authz).
    if (isDevLogs()) state.cmdLog.scope = 'device';
    else if (!cmdScopeAllowed(state.cmdLog.scope)) state.cmdLog.scope = cmdDefaultScope();
    renderScopeBar();
    resetCmdRows();
    setCmdNote('');
    const streamId = `cmd-${++state.cmdLog.seq}`;
    state.cmdLog.streamId = streamId;
    let res = null;
    try {
      res = await window.aanya.logsStart({ streamId, scope: state.cmdLog.scope });
    } catch {
      res = { started: false };
    }
    if (state.cmdLog.streamId !== streamId) return; // superseded meanwhile
    if (res && res.started === false) {
      state.cmdLog.streamId = null;
      if (res.status === 403) setCmdNote('The server log is only available to admins.');
      else if (res.status !== 401) setCmdNote('Command log unavailable.');
    }
  }

  function setCmdScope(scope) {
    if (isDevLogs()) return; // no toggle in unified view
    if (!cmdScopeAllowed(scope) || scope === state.cmdLog.scope) return;
    state.cmdLog.scope = scope;
    startCmdLog();
  }

  /** Local-dev unified Live: render a brain activity / task_log line.
   * Only called when isDevLogs(); production Live stays command-log-only. */
  function addLiveLine(text, taskId) {
    if (!isDevLogs()) return;
    const clean = stripAnsi(text);
    if (!clean) return;
    state.liveLines.push({ text: clean, taskId });
    if (state.liveLines.length > 500) state.liveLines.shift();

    const box = $('#activity-live');
    // Decide stick before any mutation. After append, scrollHeight has grown,
    // so a post-append "near the bottom?" test is wrong by exactly that delta.
    const stick = liveWatching() && isNearBottom(box);
    if (box.querySelector('.activity-empty')) box.innerHTML = '';
    const line = document.createElement('div');
    const level = classifyLine(clean);
    const isSub = /^\s*(↳|\s{2,}↳)/.test(clean) || clean.trim().startsWith('↳');
    line.className = 'log-line' + (level !== 'info' ? ` lvl-${level}` : '') + (isSub ? ' lvl-sub' : '');
    if (taskId) {
      line.innerHTML = `<span class="task-id-pill">${escapeHtml(normalizeTaskId(taskId))}</span>`;
      line.appendChild(document.createTextNode(clean));
    } else {
      line.textContent = clean;
    }
    box.appendChild(line);
    while (box.children.length > 500) box.removeChild(box.firstChild);
    finishLiveAppend(box, stick, true);
  }

  function fmtClock(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function addCmdRow(row, { live }) {
    if (typeof row.id === 'number') {
      if (state.cmdLog.ids.has(row.id)) return;
      state.cmdLog.ids.add(row.id);
    }
    // Defence-in-depth: strip any ANSI that may already be stored in
    // message / args_preview (legacy rows from before the server strip).
    if (row.message) row = { ...row, message: stripAnsi(row.message) };
    if (row.args_preview) row = { ...row, args_preview: stripAnsi(row.args_preview) };
    state.liveLines.push(row);
    if (state.liveLines.length > 500) state.liveLines.shift();

    const box = $('#activity-live');
    const stick = liveWatching() && isNearBottom(box);
    if (box.querySelector('.activity-empty')) box.innerHTML = '';
    const status = String(row.status || 'ok');
    const line = document.createElement('div');
    line.className = 'log-line cmd-line' +
      (status === 'error' ? ' lvl-error' : (status === 'refused' || status === 'asked') ? ' lvl-warn' : status === 'info' ? ' lvl-sub' : '');

    const mk = (cls, text) => {
      const el = document.createElement('span');
      el.className = cls;
      el.textContent = text;
      return el;
    };
    line.appendChild(mk('cmd-time', fmtClock(row.created_at)));
    // Plain words for people ("Gmail: sent an email", "Asked you first: …");
    // the tool name and its arguments only with Developer mode on.
    if (row.tool && row.summary && !isDevMode()) {
      line.appendChild(mk('cmd-args', String(row.summary)));
    } else if (row.tool) {
      line.appendChild(mk('cmd-tool', String(row.tool)));
      if (row.args_preview) line.appendChild(mk('cmd-args', String(row.args_preview)));
    } else {
      line.appendChild(mk('cmd-args', String(row.message || '')));
    }
    const meta = [];
    if (row.tool && (isDevMode() || status !== 'ok')) meta.push(status === 'asked' ? 'waiting for you' : status);
    if (state.cmdLog.scope === 'device' && row.device_name) meta.push(String(row.device_name));
    if (state.cmdLog.scope === 'server' && row.user_email) meta.push(String(row.user_email));
    if (row.duration_ms != null && row.tool) meta.push(`${row.duration_ms} ms`);
    if (meta.length) line.appendChild(mk('cmd-meta', meta.join(' · ')));
    box.appendChild(line);
    while (box.children.length > 500) box.removeChild(box.firstChild);
    finishLiveAppend(box, stick, live);
  }

  function handleLogsEvent(payload) {
    if (!payload || payload.streamId !== state.cmdLog.streamId) return; // stale stream
    const f = payload.frame;
    if (!f || !f.type && f.id === undefined) return;
    if (f.type === 'hello') { setCmdNote(''); return; }
    if (f.type === 'logs_closed') {
      if (f.reason === 'abort') return;
      if (f.reason === 'http') {
        // Terminal: main does not retry. Quiet inline note, never a toast.
        state.cmdLog.streamId = null;
        if (f.status === 404) setCmdNote("This server doesn't provide a command log yet.");
        else if (f.status === 403) setCmdNote('The server log is only available to admins.');
        else if (f.status === 401) setCmdNote('');
        else setCmdNote('Command log unavailable.');
        return;
      }
      setCmdNote('Reconnecting to the command log…'); // main retries with backoff
      return;
    }
    if (f.id !== undefined && (f.tool || f.message || f.status)) {
      if (state.cmdLog.note) setCmdNote('');
      addCmdRow(f, { live: !f.backfill });
    }
  }

  function activityEmpty(title, sub, icon) {
    return `<div class="activity-empty"><span class="ae-icon">${Icons[icon](18)}</span>` +
      `<span style="color:var(--text-dim);font-weight:550">${escapeHtml(title)}</span><span>${escapeHtml(sub)}</span></div>`;
  }

  function clearLive() {
    // Clears what is shown. The ids stay remembered so a reconnect that
    // re-sends recent rows cannot bring cleared rows back.
    state.liveLines = [];
    liveNewBelow = false;
    $('#activity-live').innerHTML = cmdEmptyHtml();
    setLiveJump(false);
  }

  function setActivityTab(tab) {
    if (tab === 'live' && !isDevMode()) tab = 'tasks';
    state.activityTab = tab;
    $('#tab-live').classList.toggle('active', tab === 'live');
    $('#tab-tasks').classList.toggle('active', tab === 'tasks');
    $('#tab-files').classList.toggle('active', tab === 'files');
    $('#activity-live').hidden = tab !== 'live';
    $('#activity-tasks').hidden = tab !== 'tasks';
    $('#activity-files').hidden = tab !== 'files';
    const scopeBar = $('#scope-bar');
    if (scopeBar) scopeBar.hidden = tab !== 'live' || isDevLogs();
    const scopeNote = $('#scope-note');
    if (scopeNote) scopeNote.hidden = tab !== 'live' || !state.cmdLog.note || isDevLogs();
    // Clear wipes the Live log only — it is meaningless on the other tabs.
    $('#btn-clear-live').style.visibility = tab === 'live' ? 'visible' : 'hidden';
    if (tab === 'live') {
      state.activityUnread = 0;
      updateActivityBadge();
      refreshLiveJump();
    } else {
      setLiveJump(false);
    }
    if (tab === 'tasks') ensureTasksHydrated();
    if (tab === 'files') AanyaFiles.refresh();
  }

  function updateActivityBadge() {
    const b = $('#activity-badge');
    if (state.activityUnread > 0 && !(state.settings && state.settings.activityOpen)) {
      b.hidden = false;
      b.textContent = state.activityUnread > 99 ? '99+' : String(state.activityUnread);
    } else {
      b.hidden = true;
    }
  }

  async function ensureTasksHydrated() {
    if (state.tasksHydrated) {
      renderTasks();
      syncProcessingLabel();
      return;
    }
    await refreshTasks();
  }

  async function refreshTasks() {
    try {
      const data = await api('GET', '/tasks');
      for (const t of data.tasks || []) {
        if (isMonitorSourced(t)) continue;
        state.tasks.set(normalizeTaskId(t.id), t);
      }
      state.tasksHydrated = true;
    } catch {
      /* ignore — leave tasksHydrated false so a later open can retry */
    }
    renderTasks();
    syncProcessingLabel();
  }

  // ── Tasks panel ────────────────────────────────────────────────────────
  // A running task can emit task_log several times a second. Every one of those
  // used to re-append every card AND rebuild each card's body, which is what
  // made this panel feel like it "refreshes harshly": identical DOM re-written
  // dozens of times a second, plus node moves (which drop focus and :hover).
  // Two guards fix that; the WebSocket stays the single source of truth:
  //   1. taskSignals(t) is a signature of EXACTLY the fields a card displays.
  //      An unchanged signature -> the card is not touched at all.
  //   2. a card is only re-appended when the sort order actually changed —
  //      appendChild() on a node already in place is still a remove+insert
  //      (a mutation record, a lost :hover, and a blur if it held focus).
  // Plus rAF coalescing, so a burst costs at most one render per frame.
  function taskSignals(t) {
    const dev = isDevMode();
    const id = normalizeTaskId(t.id || t.task_id);
    const status = (t.status || '').toLowerCase();
    const sig = [
      id,
      t.title || id,
      status,
      t.fromHistory ? 'h' : '',
      isTerminal(status) ? 'T' : 'n',
      dev ? 'dev' : 'plain',
    ];
    if (dev) {
      sig.push(stripAnsi(t.current_step || ''));
      const acts = (t.recent_activity || []).slice(-20);
      sig.push(String(acts.length));
      for (const a of acts) {
        const m = typeof a === 'string' ? a : (a.message || '');
        sig.push(stripAnsi(m));
      }
    } else if (t.error) {
      sig.push('e' + String(t.error));
    } else if (isTerminal(status)) {
      const text = String(t.result || '').trim();
      sig.push('r' + (text.length > 500 ? text.slice(0, 500) + '…' : text));
    } else {
      // "Still working." + "Right now: <step>". recent_activity is NOT shown in
      // the plain body, so a log-only event must leave the signature unchanged.
      sig.push('w' + stripAnsi(t.current_step || ''));
    }
    return sig.join('\u0001');
  }

  let tasksRenderQueued = false;
  function scheduleRenderTasks() {
    if (tasksRenderQueued) return;
    tasksRenderQueued = true;
    requestAnimationFrame(() => {
      tasksRenderQueued = false;
      renderTasks();
    });
  }

  function renderTasks() {
    const box = $('#activity-tasks');
    if (!box) return;
    const list = [...state.tasks.values()].filter((t) => !isMonitorSourced(t)).sort((a, b) => {
      const ae = a.elapsed_seconds || 0;
      const be = b.elapsed_seconds || 0;
      return be - ae;
    });
    if (!list.length) {
      if (!box.querySelector('.activity-empty')) {
        box.innerHTML = activityEmpty('No tasks right now', 'Background work will appear here while it runs.', 'office');
      }
      box._order = [];
      return;
    }
    const empty = box.querySelector('.activity-empty');
    let mutated = !!empty;
    if (empty) empty.remove();
    const existing = new Map();
    for (const card of box.querySelectorAll('.task-card')) existing.set(card.dataset.taskId, card);
    const prevScroll = box.scrollTop;
    const keep = new Set();
    const ids = [];
    const nodes = [];
    for (const t of list) {
      const id = normalizeTaskId(t.id || t.task_id);
      if (!id) continue;
      keep.add(id);
      ids.push(id);
      let card = existing.get(id);
      if (card) {
        if (updateTaskCard(card, t)) mutated = true;
      } else {
        card = taskCardEl(t);
        existing.set(id, card);
        mutated = true;
      }
      nodes.push(card);
    }
    for (const [id, card] of existing) {
      if (!keep.has(id)) { card.remove(); mutated = true; }
    }
    // Reorder ONLY when the order genuinely changed. This preserves scroll, each
    // card's expanded/collapsed state, focus, and the identity of the Cancel
    // button (never destroyed or recreated under the pointer).
    const prevOrder = box._order || [];
    const sameOrder = prevOrder.length === ids.length && prevOrder.every((v, i) => v === ids[i]);
    if (!sameOrder) {
      for (const n of nodes) box.appendChild(n);
      box._order = ids;
      mutated = true;
    }
    if (mutated && box.scrollTop !== prevScroll) box.scrollTop = prevScroll;
  }

  function taskCardEl(t) {
    const id = normalizeTaskId(t.id || t.task_id);
    const card = document.createElement('div');
    card.className = 'task-card';
    card.dataset.taskId = id;
    card.innerHTML =
      `<div class="task-card-top">` +
      `<button type="button" class="task-card-head">` +
      `<span class="tc-title"></span>` +
      `<span class="status-pill"></span>` +
      `</button>` +
      `<button type="button" class="tc-goto" title="Go to the chat this came from" aria-label="Go to the chat this came from" hidden>` +
      `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2.5 3.5h8a1.5 1.5 0 0 1 1.5 1.5v4a1.5 1.5 0 0 1-1.5 1.5H6l-2.5 2.2V10.5h-1A1.5 1.5 0 0 1 1 9V5a1.5 1.5 0 0 1 1.5-1.5Z" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/><path d="M10.5 2.5h3v3M13.5 2.5 9.5 6.5" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" transform="translate(1 -1)"/></svg>` +
      `</button>` +
      `</div>` +
      `<div class="task-card-body"></div>`;
    card.querySelector('.tc-goto').addEventListener('click', () => goToTaskChat(card.dataset.taskId));
    card.querySelector('.task-card-head').addEventListener('click', () => {
      card.classList.toggle('open');
    });
    updateTaskCard(card, t);
    return card;
  }

  // The chat a task was started from, when we know it.
  function taskChatId(t, id) {
    const cid = (t && t.conversation_id) || state.taskOwners.get(id) || '';
    return cid && state.conversations.some((c) => c.id === cid) ? cid : '';
  }

  // Open that chat and bring the task's own message into view.
  async function goToTaskChat(id) {
    const cid = taskChatId(state.tasks.get(id), id);
    if (!cid) { toast('That chat is no longer in your list.'); return; }
    closeOverlaySurfaces();
    if (state.currentId !== cid) await openConversation(cid);
    else leaveOfficeForChat();
    let el = null;
    for (const n of $$('#messages-inner [data-task-id]')) if (n.dataset.taskId === id) { el = n; break; }
    const ex = el && (el.closest('.exchange') || el);
    if (ex) {
      ex.scrollIntoView({ block: 'center', behavior: 'smooth' });
      ex.classList.add('task-jump');
      setTimeout(() => ex.classList.remove('task-jump'), 1600);
    }
  }

  function updateTaskCard(card, t) {
    card._task = t;
    const id = card.dataset.taskId || normalizeTaskId(t.id || t.task_id);
    let changed = false;
    const goto = card.querySelector('.tc-goto');
    if (goto) {
      const hide = !taskChatId(t, id);
      if (goto.hidden !== hide) { goto.hidden = hide; changed = true; }
    }
    const titleEl = card.querySelector('.tc-title');
    const wantTitle = t.title || id;
    if (titleEl && titleEl.textContent !== wantTitle) { titleEl.textContent = wantTitle; changed = true; }
    const status = (t.status || '').toLowerCase();
    // A card seeded from persisted history (loadMessages) is only the last
    // status a conversation happened to record — the "t12" and "Create a new
    // email account for Aanya" phantoms were both mid-flight 'running' records
    // for tasks that were long finished or whose process had died. Say so in
    // the pill, and give it no Cancel button: POST /tasks/<id>/cancel on a
    // task the brain isn't running is meaningless, and that button is what
    // made the phantom look live and actionable.
    const provisional = !!t.fromHistory;
    const pill = card.querySelector('.status-pill');
    if (pill) {
      const dev = isDevMode();
      const pillCls = 'status-pill' + (dev
        ? (status ? ' ' + status : '')
        : ' ' + AanyaPlain.statusClass(status, provisional));
      const pillTxt = dev
        ? (status || '?') + (provisional ? ' (last known)' : '')
        : AanyaPlain.statusWord(status, provisional);
      // Compare before writing: setting an attribute to its current value still
      // emits a MutationRecord, and there is one pill per card.
      if (pill.className !== pillCls) { pill.className = pillCls; changed = true; }
      if (pill.textContent !== pillTxt) { pill.textContent = pillTxt; changed = true; }
    }
    const body = card.querySelector('.task-card-body');
    if (!body) return changed;
    // Rebuild the body only when something it actually renders changed.
    const sig = taskSignals(t);
    if (card._sig !== sig) {
      if (isDevMode()) fillDevTaskBody(card, body, t);
      else fillPlainTaskBody(body, t, id);
      card._sig = sig;
      changed = true;
    }
    const wantCancel = !isTerminal(status) && !provisional;
    let cancel = body.querySelector('.cancel-btn');
    if (wantCancel && !cancel) {
      cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'cancel-btn';
      cancel.textContent = 'Stop';
      cancel.addEventListener('click', () => cancelTaskFromCard(card));
      body.appendChild(cancel);
      changed = true;
    } else if (!wantCancel && cancel) {
      cancel.remove();
      changed = true;
    }
    return changed;
  }

  function fillDevTaskBody(card, body, t) {
    const desc = body.querySelector('.tc-desc');
    if (desc) desc.remove();
    const stepText = t.current_step ? stripAnsi(t.current_step) : '';
    let step = body.querySelector('.tc-step');
    if (stepText) {
      if (!step) {
        step = document.createElement('div');
        step.className = 'tc-step';
        body.insertBefore(step, body.firstChild);
      }
      if (step.textContent !== stepText) step.textContent = stepText;
    } else if (step) {
      step.remove();
    }
    let log = body.querySelector('.tc-log');
    if (!log) {
      log = document.createElement('div');
      log.className = 'tc-log';
      const cancel = body.querySelector('.cancel-btn');
      if (cancel) body.insertBefore(log, cancel);
      else body.appendChild(log);
      card._logCount = -1;
    }
    const acts = (t.recent_activity || []).slice(-20);
    if (card._viewMode !== 'dev' || card._logCount !== acts.length) {
      log.replaceChildren();
      for (const a of acts) {
        const d = document.createElement('div');
        d.className = 'log-line';
        d.textContent = stripAnsi(typeof a === 'string' ? a : (a.message || ''));
        log.appendChild(d);
      }
      card._logCount = acts.length;
    }
    card._viewMode = 'dev';
  }

  function fillPlainTaskBody(body, t, id) {
    const step = body.querySelector('.tc-step');
    if (step) step.remove();
    const log = body.querySelector('.tc-log');
    if (log) log.remove();
    const card = body.parentElement;
    if (card) {
      card._logCount = -1;
      card._viewMode = 'plain';
    }
    let desc = body.querySelector('.tc-desc');
    if (!desc) {
      desc = document.createElement('div');
      desc.className = 'tc-desc';
      const cancel = body.querySelector('.cancel-btn');
      if (cancel) body.insertBefore(desc, cancel);
      else body.appendChild(desc);
    }
    desc.replaceChildren();
    const status = (t.status || 'unknown').toLowerCase();
    const word = AanyaPlain.statusWord(status, t.fromHistory);
    const line = (text) => {
      const d = document.createElement('div');
      d.className = 'tc-desc-meta';
      d.textContent = text;
      desc.appendChild(d);
      return d;
    };

    // One plain sentence for where this stands. Never a raw status, a raw
    // step, a task id, or the raw error — Developer mode shows those.
    if (word === 'Working') {
      const doing = AanyaPlain.stepPhrase(t.current_step);
      line(doing || 'Working on it…');
    } else if (word === 'Done') {
      if (t.result) {
        // The whole result, markdown-rendered: this is the answer itself.
        desc.appendChild(outputBlock(String(t.result), 'tc-md'));
      } else {
        line('Done.');
      }
    } else if (word === 'Stopped') {
      line(t.fromHistory && !isTerminal(status)
        ? 'This was still going when aanya was last open.'
        : 'This was stopped before it finished.');
    } else {
      line('This didn’t finish. You can ask aanya to try it again.');
    }
  }

  async function cancelTaskFromCard(card) {
    const id = card.dataset.taskId;
    const t = card._task || {};
    const ok = await confirmDialog(
      'Stop this?',
      `Stop “${t.title || 'this'}”? aanya won’t finish it.`,
      'Stop'
    );
    if (!ok) return;
    try {
      await api('POST', `/tasks/${id}/cancel`);
      toast('Stopping…');
    } catch (err) {
      toast(err.message || 'Couldn’t stop it — please try again.');
    }
  }

  function taskChipEl(t) {
    const id = normalizeTaskId(t.task_id || t.id);
    const status = (t.status || 'running').toLowerCase();
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = `task-chip ${status}`;
    chip.dataset.taskId = id;
    const label = taskChipLabel(t, { dev: isDevMode() });
    // The id stays on the data attribute; the tooltip only names it in
    // Developer mode.
    chip.title = chipTooltip(label, id);
    chip.innerHTML = `<span class="dot"></span><span class="chip-text">${escapeHtml(label)}</span>`;
    chip.addEventListener('click', () => {
      toggleActivity(true);
      setActivityTab('tasks');
      const card = $(`#activity-tasks .task-card[data-task-id="${id}"]`);
      if (card) {
        card.classList.add('open');
        card.scrollIntoView({ block: 'nearest' });
      }
    });
    return chip;
  }

  function chipTooltip(label, id) {
    return isDevMode() ? `${label} (task ${id} — click for the full log)` : `${label} — click for details`;
  }

  // Developer mode flipped: re-word every on-screen chip and dispatch digest.
  function refreshVisibleTaskChrome() {
    for (const asst of $$('#messages-inner .msg-assistant')) {
      if (!asst._tasks || !asst._tasks.size) continue;
      for (const [id, t] of asst._tasks) {
        const chip = asst._chipsEl && asst._chipsEl.querySelector(`[data-task-id="${id}"]`);
        if (!chip) continue;
        const label = taskChipLabel(t, { dev: isDevMode() });
        chip.title = chipTooltip(label, id);
        const txt = chip.querySelector('.chip-text');
        if (txt) txt.textContent = label;
      }
      if (asst._answerEl) refreshDispatchAnswer(asst);
    }
    if ($('#activity-tasks')) renderTasks();
  }

  function updateTaskChip(asst, event) {
    // Belt-and-braces: no path may attach a monitor/scheduled run to a message.
    if (isMonitorSourced(event)) return;
    // Images/videos a background worker made appear on the message that
    // dispatched it the moment it finishes.
    if (Array.isArray(event.attachments) && event.attachments.length) {
      addFiles(asst, event.attachments);
    }
    const id = normalizeTaskId(event.task_id || event.id);
    if (!id) return;
    // Local task ids (t1, t2…) repeat across conversations. An update that
    // names another conversation never touches a message on this screen.
    if (event.conversation_id && asst.isConnected && event.conversation_id !== state.currentId) return;
    const prev = asst._tasks.get(id) || {};
    // Keep what an update didn't carry (a status ping usually has no title).
    const next = {
      id,
      title: event.title || prev.title,
      status: event.status || prev.status,
      result: event.result !== undefined ? event.result : prev.result,
      error: event.error !== undefined ? event.error : prev.error,
      current_step: event.current_step || prev.current_step,
      elapsed_seconds: event.elapsed_seconds !== undefined ? event.elapsed_seconds : prev.elapsed_seconds,
      // The latest progress update (a task summary carries it too).
      update: typeof event.update === 'string' && event.update ? event.update : prev.update,
    };
    asst._tasks.set(id, next);
    if (next.status && isTerminal(next.status) && !(prev.status && isTerminal(prev.status))) {
      notifyTaskFinished(next, event.conversation_id || state.currentId);
    }
    if (!asst._wl) {
      // A reply drawn from history, or one restored after switching away:
      // give it a work log so its helpers show live too.
      asst._wl = new AanyaWorkLog.WorkLog({ live: true });
      asst._wl.answered();
      const before = asst._answerEl && asst._answerEl.parentNode === asst ? asst._answerEl : asst.querySelector(':scope > .asst-time');
      asst.insertBefore(asst._wl.el, before);
    }
    asst._wl.task(next);
    // Only for a message that is on screen. A reply kept from another chat
    // (its turn is still streaming there) must never post into this one.
    if (next.status && isTerminal(next.status) && asst.isConnected && !isLastExchange(asst)) postFollowUp(asst, { ...event, ...next });
    let chips = asst._chipsEl;
    if (!chips) {
      chips = document.createElement('div');
      chips.className = 'task-chips';
      // Keep the timestamp last, however late the first chip arrives.
      asst.insertBefore(chips, asst.querySelector(':scope > .asst-time'));
      asst._chipsEl = chips;
    }
    let chip = chips.querySelector(`[data-task-id="${id}"]`);
    const label = taskChipLabel(next, { dev: isDevMode() });
    if (!chip) {
      chip = taskChipEl(next);
      chips.appendChild(chip);
    } else {
      chip.className = `task-chip ${(next.status || '').toLowerCase()}`;
      chip.title = chipTooltip(label, id);
      chip.innerHTML = `<span class="dot"></span><span class="chip-text">${escapeHtml(label)}</span>`;
    }
    refreshDispatchAnswer(asst);
    scheduleLiveTail();
  }

  // Rewrite the assistant bubble's answer as workers progress / finish.
  // Skips bubbles that never grew a task chip (plain Q&A) so we don't
  // clobber a normal reply. Creates the .answer node if the manager ack
  // arrived as a streaming skeleton that was never filled.
  function refreshDispatchAnswer(asst) {
    if (!asst || !asst._tasks || asst._tasks.size === 0) return;
    const visible = [...asst._tasks.values()].filter((t) => !isMonitorSourced(t));
    if (!visible.length) return;
    // While helpers run, her reply stays with the live status under it; once
    // every one is terminal the results ARE the answer (dispatchAnswerText
    // drops the stale "working on this, that" ack instead of gluing the
    // outcomes beneath it).
    const digest = dispatchAnswerText(asst._managerAnswer, visible, { dev: isDevMode() });
    if (!digest) return;
    if (!asst._answerEl) {
      const ans = document.createElement('div');
      ans.className = 'answer';
      asst.insertBefore(ans, asst._chipsEl || asst.querySelector(':scope > .asst-time'));
      asst._answerEl = ans;
    }
    setAnswer(asst._answerEl, digest);
    const allDone = visible.every((t) => isTerminal(t.status));
    if (allDone) finishThoughts(asst, true);
  }

  /** aanya's reply, then what her helpers came back with (either may be empty). */
  function combineReplyAndResults(reply, results) {
    const a = String(reply || '').trim();
    const b = String(results || '').trim();
    if (!b) return a;
    if (!a || a === b || a.includes(b)) return b || a;
    return `${a}\n\n${b}`;
  }

  // The answer text for a bubble that dispatched background work. While any
  // helper is still in flight, show aanya's reply with the live digest under
  // it. Once EVERY task is terminal, the results are the answer and the
  // manager's one-shot dispatch ack ("I've started it — two streams running,
  // I'll report back") is dropped: it is transient framing, and leaving it
  // glued above the finished outcomes is exactly the "working on this, that +
  // the result in one blob" that's hard to read. (This finishes the
  // long-intended "prefer the live digest over the manager ack" behaviour —
  // combineReplyAndResults only ever did the running half.) Pure (no DOM) so
  // the Node routing harness can lock the shape. Accepts a Map or an array.
  function dispatchAnswerText(reply, tasks, opts = {}) {
    const list = [];
    if (tasks && typeof tasks.values === 'function') { for (const t of tasks.values()) list.push(t); }
    else if (Array.isArray(tasks)) { for (const t of tasks) list.push(t); }
    const visible = list.filter((t) => !isMonitorSourced(t));
    const digest = formatDispatchDigest(tasks, opts);
    if (!visible.length) return combineReplyAndResults(reply, digest);
    const allDone = visible.every((t) => isTerminal(t.status));
    if (allDone) return digest || String(reply || '').trim();
    return combineReplyAndResults(combineReplyAndResults(reply, digest), progressUpdatesText(visible));
  }

  /** The latest progress update of each helper still working, as markdown.
   *  One helper: "_7 min in:_ I've found 14 postings…". Several: one line each
   *  under its title. Empty when no update has arrived yet. */
  function progressUpdatesText(tasks) {
    const live = (tasks || []).filter((t) => t && t.update && !isTerminal(t.status));
    if (!live.length) return '';
    const when = (t) => {
      const m = Math.round((Number(t.elapsed_seconds) || 0) / 60);
      return m >= 1 ? `${m} min in` : 'So far';
    };
    const clean = (t) => String(t.update).replace(/\s+/g, ' ').trim();
    if (live.length === 1 && tasks.filter((t) => !isTerminal(t.status)).length === 1) {
      return `*${when(live[0])}:* ${clean(live[0])}`;
    }
    return live.map((t) => `**${String(t.title || 'Helper').trim()}** · *${when(t)}:* ${clean(t)}`).join('\n\n');
  }

  // True when THIS conversation still has real work in flight — an unanswered
  // stream, a non-terminal live task (not a fromHistory phantom), or an
  // on-screen chip that hasn't finished. Used to drive #processing-label so
  // the header can never stay on "aanya is working…" after everything ended
  // (including when the terminal WS event was missed).
  function conversationIsBusy(conversationId) {
    if (!conversationId) return false;
    for (const s of state.streams.values()) {
      if (s.conversationId !== conversationId) continue;
      if (!s.answered) return true;
      const tasks = s.messageEl && s.messageEl._tasks;
      if (tasks && [...tasks.values()].some((t) => t.status && !isTerminal(t.status))) {
        return true;
      }
    }
    for (const t of state.tasks.values()) {
      if (t.conversation_id !== conversationId) continue;
      if (t.fromHistory) continue;
      if (isMonitorSourced(t)) continue;
      if (t.status && !isTerminal(t.status)) return true;
    }
    if (conversationId === state.currentId) {
      for (const asst of $$('.msg-assistant')) {
        if (!asst._tasks) continue;
        if ([...asst._tasks.values()].some((t) => t.status && !isTerminal(t.status))) {
          return true;
        }
      }
    }
    return false;
  }

  function syncProcessingLabel() {
    // Never claim aanya is working while we can't reach her: the label (and the
    // safety-net reconcile behind it) is forced off, and comes back through the
    // normal reconcile the moment the connection state returns to 'ok'.
    const busy = computeConnState() === 'ok' && conversationIsBusy(state.currentId);
    state.processing = busy;
    const el = $('#processing-label');
    if (el) el.classList.toggle('show', busy);
    updateSendEnabled();
    // While the label is lit and the socket is down, arm a one-shot GET /tasks
    // so a missed terminal event cannot leave it stuck. While the socket is
    // open, WS events are the source of truth — no timer.
    if (busy) armProcessingSafetyNet();
    else clearProcessingSafetyNet();
  }

  let _processingReconcileTimer = null;
  function socketIsHealthy() {
    return state.wsState === 'open' || state.wsState === 'connected';
  }
  function armProcessingSafetyNet() {
    // While the socket is healthy, WS events are the single source of truth.
    if (socketIsHealthy()) {
      clearProcessingSafetyNet();
      return;
    }
    if (_processingReconcileTimer) return;
    _processingReconcileTimer = setTimeout(() => {
      _processingReconcileTimer = null;
      reconcileProcessing().catch(() => {});
    }, 5000);
  }
  function clearProcessingSafetyNet() {
    if (!_processingReconcileTimer) return;
    clearTimeout(_processingReconcileTimer);
    _processingReconcileTimer = null;
  }

  // Bring what is ON SCREEN in line with the task list the server just gave
  // us. A helper's "done" can be missed (the socket dropped, the app slept, the
  // server restarted), and until now only the header label was re-derived:
  // the message itself kept its spinner and "Still working" for hours after
  // the work had finished. Called whenever state.tasks was just replaced by
  // an authoritative list (a socket snapshot, or GET /tasks).
  function settleOnScreenTasks(listedIds) {
    let changed = false;
    for (const asst of $$('.msg-assistant')) {
      if (!asst._tasks) continue;
      for (const [id, shown] of asst._tasks) {
        if (!shown || !shown.status || isTerminal(shown.status) || isMonitorSourced(shown)) continue;
        const known = state.tasks.get(id);
        if (known && known.fromHistory) continue;
        const other = known && (taskBelongsElsewhere(asst, id, known.title)
          || (known.conversation_id && known.conversation_id !== state.currentId));
        let next = null;
        if (other) {
          // Its id now names a different helper: this one is long gone.
          if (listedIds) next = { task_id: id, title: shown.title, status: 'interrupted', conversation_id: shown.conversation_id };
        } else if (known && known.status && isTerminal(known.status)) {
          // It finished while we were not listening: show how it ended.
          next = { ...known, task_id: id };
        } else if (!known && listedIds) {
          // The server no longer has it at all: it did not survive a restart.
          next = { task_id: id, title: shown.title, status: 'interrupted', conversation_id: shown.conversation_id };
        }
        if (!next) continue;
        try { updateTaskChip(asst, next); } catch (err) { console.error('settle task', err); }
        const after = asst._tasks.get(id);
        if (after && (!after.status || !isTerminal(after.status))) after.status = next.status;
        changed = true;
      }
    }
    if (changed) {
      scheduleLiveTail();
      scheduleConvoIndicators();
    }
    return changed;
  }

  async function reconcileProcessing() {
    try {
      const data = await api('GET', '/tasks');
      const liveIds = new Set();
      for (const t of data.tasks || []) {
        if (isMonitorSourced(t)) continue;
        const tid = normalizeTaskId(t.id);
        liveIds.add(tid);
        const prev = state.tasks.get(tid) || {};
        state.tasks.set(tid, { ...prev, ...t, id: tid, fromHistory: false });
        if (t.conversation_id) state.taskOwners.set(tid, t.conversation_id);
      }
      state.tasksHydrated = true;
      // A non-terminal live entry that the brain no longer lists was orphaned
      // by a restart — mark it interrupted so the label can clear.
      for (const [id, t] of state.tasks) {
        if (t.fromHistory) continue;
        if (!t.status || isTerminal(t.status)) continue;
        if (!liveIds.has(id)) t.status = 'interrupted';
      }
      // …and the messages on screen follow the same list.
      settleOnScreenTasks(liveIds);
      renderTasks();
    } catch {
      /* ignore — syncProcessingLabel re-arms the safety net if still busy */
    }
    syncProcessingLabel();
  }

  function upsertTask(event) {
    // Monitors / scheduled jobs never enter the conversation task registry.
    if (isMonitorSourced(event)) return;
    const id = normalizeTaskId(event.task_id || event.id);
    if (!id) return;
    if (event.conversation_id) state.taskOwners.set(id, event.conversation_id);
    const prev = state.tasks.get(id) || {};
    state.tasks.set(id, {
      ...prev,
      id,
      title: event.title || prev.title,
      status: event.status || prev.status,
      result: event.result !== undefined ? event.result : prev.result,
      error: event.error !== undefined ? event.error : prev.error,
      conversation_id: event.conversation_id || prev.conversation_id,
      current_step: AanyaPlain.publicLine(event.current_step || '') || prev.current_step,
      recent_activity: prev.recent_activity || [],
    });
    if (state.activityTab === 'tasks') scheduleRenderTasks();
  }

  // Local task ids (t1, t2, ...) are only unique within one server process
  // lifetime — after a restart a brand-new, unrelated task can reuse an id
  // that an OLD, already-rendered message still has under a different
  // title. Treat that as "belongs elsewhere" rather than silently
  // overwriting the old message's chip/outcome with the new task's data.
  function taskBelongsElsewhere(asst, taskId, title) {
    const existing = asst && asst._tasks && asst._tasks.get(taskId);
    if (!existing) return false;
    const existingTitle = (existing.title || '').trim();
    const incomingTitle = (title || '').trim();
    return !!existingTitle && !!incomingTitle && existingTitle !== incomingTitle;
  }

  function handleWsEvent(ev) {
    if (!ev || !ev.type) return;
    if (window.AanyaOffice) {
      try { AanyaOffice.handleWsEvent(ev); } catch (err) { console.error('office', err); }
    }
    if (ev.type === 'aanya') return;
    if (ev.type === 'initiative') { handleInitiativeNote(ev); return; }
    if (ev.type === 'input_request' || ev.type === 'input_resolved') {
      handleInputEvent(ev);
      return;
    }
    if (ev.type === 'snapshot') {
      state.tasks.clear();
      for (const t of ev.tasks || []) {
        if (isMonitorSourced(t)) continue;
        const tid = normalizeTaskId(t.id);
        state.tasks.set(tid, t);
        if (t.conversation_id) state.taskOwners.set(tid, t.conversation_id);
      }
      // A snapshot is the authoritative task list — the client was the stale
      // one, and this replaces it. No extra GET /tasks.
      state.tasksHydrated = true;
      // Production: activity_backfill no longer feeds the Live tab.
      // AANYA_DEV_LOGS: restore unified Live (admin-gated lines the server
      // already chose to send — never a client-side authz bypass).
      if (isDevLogs()) {
        for (const line of ev.activity_backfill || []) {
          addLiveLine(line.message || line.text || String(line), line.task_id);
        }
      }
      renderTasks();
      // A helper that finished (or was lost) while the socket was down still
      // shows as working on its message: settle those against this list.
      settleOnScreenTasks(new Set(state.tasks.keys()));
      // Snapshot is what arrives after a WS reconnect (incl. brain reload) —
      // re-derive the header label from the live task list, not from whatever
      // state.processing was stuck at when the connection dropped.
      syncProcessingLabel();
      return;
    }
    if (ev.type === 'activity') {
      if (isDevLogs()) addLiveLine(ev.text || '', ev.task_id);
      // A monitor's command lines may reach the (dev-only) Live log, but they
      // never claim ownership of, or mirror into, a conversation.
      if (isMonitorSourced(ev)) return;
      const id = normalizeTaskId(ev.task_id);
      if (ev.conversation_id) state.taskOwners.set(id, ev.conversation_id);
      // Mirror into the on-screen message's thoughts panel — but only when
      // this task is actually known to belong to the conversation on
      // screen (explicitly, via the event's own conversation_id, or via a
      // previously-learned owner). A task with no resolvable owner is not
      // attached to the conversation on screen.
      const owner = ev.conversation_id || state.taskOwners.get(id);
      if (owner && owner === state.currentId && Array.isArray(ev.attachments) && ev.attachments.length) {
        const host = findAssistantForTask(id) || $$('.msg-assistant').pop();
        if (maybeShare(host, ev)) return;
      }
      const shown = AanyaPlain.publicLine(ev.text || '');
      if (shown && owner && owner === state.currentId) {
        const asst = findAssistantForTask(id, (state.tasks.get(id) || {}).title);
        if (asst) appendThoughtStep(asst, shown, ev.task_id);
      }
      return;
    }
    if (ev.type === 'task_update') {
      // A plain-words progress update, sent without being asked while a
      // helper works. It sits under the message that started the work.
      if (isMonitorSourced(ev) || ev.mine === false) return;
      const id = normalizeTaskId(ev.task_id);
      if (!id || !ev.text) return;
      if (ev.conversation_id) state.taskOwners.set(id, ev.conversation_id);
      const known = state.tasks.get(id);
      if (known) { known.update = ev.text; known.elapsed_seconds = ev.elapsed_seconds; }
      const upOwner = ev.conversation_id || state.taskOwners.get(id);
      if (upOwner && upOwner === state.currentId) {
        const host = findAssistantForTask(id, (known && known.title) || ev.title);
        const t = host && host._tasks && host._tasks.get(id);
        if (t && !isTerminal(t.status)) {
          t.update = ev.text;
          t.elapsed_seconds = ev.elapsed_seconds;
          refreshDispatchAnswer(host);
          scheduleLiveTail();
        }
      }
      return;
    }
    if (ev.type === 'task_log') {
      if (isDevLogs()) addLiveLine(ev.message || '', ev.task_id);
      if (isMonitorSourced(ev)) return;
      const id = normalizeTaskId(ev.task_id);
      if (ev.conversation_id) state.taskOwners.set(id, ev.conversation_id);
      const t = state.tasks.get(id);
      const logLine = AanyaPlain.publicLine(ev.message || '');
      if (t && logLine) {
        t.recent_activity = t.recent_activity || [];
        t.recent_activity.push({ message: logLine });
      }
      const logOwner = ev.conversation_id || state.taskOwners.get(id);
      if (logOwner && logOwner === state.currentId) {
        const host = findAssistantForTask(id, (t && t.title) || ev.title);
        if (host && host._wl && logLine) host._wl.helperLog(id, logLine);
        scheduleLiveTail();
      }
      if (state.activityTab === 'tasks') scheduleRenderTasks();
      return;
    }
    if (ev.type === 'task') {
      // Never register a monitor's id as belonging to this conversation, and
      // never let it grow a chip on any of its messages.
      if (isMonitorSourced(ev)) return;
      upsertTask(ev);
      const id = normalizeTaskId(ev.task_id);
      const owner = ev.conversation_id || state.taskOwners.get(id);
      // Update chips whenever this task belongs to the conversation on screen
      // (explicit conversation_id OR a previously-learned owner). Missing
      // conversation_id used to skip the whole block — including the label
      // recompute — which is one path that left "aanya is working…" stuck.
      let matched = null;
      if (owner && owner === state.currentId) {
        // Only the message that started it shows it: a later message that
        // just mentioned the task (a redirect while it ran) is left alone.
        for (const asst of $$('.msg-assistant')) {
          if (asst._tasks && asst._tasks.has(id) && !taskBelongsElsewhere(asst, id, ev.title)) {
            matched = asst;
            updateTaskChip(asst, ev);
            break;
          }
        }
        if (!matched) {
          // New task for this conversation, not yet attached to any
          // message — the dispatching message is unambiguously the most
          // recent one, UNLESS that slot is already claimed by an
          // unrelated (id-collided) task under a different title.
          const last = $$('.msg-assistant').pop();
          if (last && !taskBelongsElsewhere(last, id, ev.title)) updateTaskChip(last, ev);
        }
      }
      // Always re-derive the header label on every task lifecycle event —
      // not only on terminal+result (failed/cancelled/empty-result and
      // missed events used to leave it lit forever).
      syncProcessingLabel();
      if (owner && ev.status && isTerminal(ev.status)) markConversationFinished(owner);
      else scheduleConvoIndicators();
    }
  }

  function findAssistantForTask(taskId, title) {
    const id = normalizeTaskId(taskId);
    if (!id) return null;
    return $$('.msg-assistant').find(
      (el) => el._tasks && el._tasks.has(id) && !taskBelongsElsewhere(el, id, title)
    ) || null;
  }

  // ── Rename / delete ──────────────────────────────────────────
  async function renameConversation(id) {
    const c = state.conversations.find((x) => x.id === id);
    const current = (c && c.title) || '';
    // Prefer inline in list if row visible
    const row = $(`.convo-item[data-id="${id}"]`);
    if (row && !row.querySelector('.ci-rename')) {
      const titleEl = row.querySelector('.ci-title');
      const input = document.createElement('input');
      input.className = 'ci-rename';
      input.value = current;
      titleEl.replaceWith(input);
      input.focus();
      input.select();
      const commit = async () => {
        const next = input.value.trim();
        if (!next || next === current) {
          renderConvoList();
          return;
        }
        try {
          await api('PATCH', `/conversations/${id}`, { body: { title: next } });
          if (c) c.title = next;
          if (state.currentId === id) $('#chat-title').textContent = next;
          renderConvoList();
          toast('Renamed');
        } catch (err) {
          toast(err.message || 'Rename failed');
          renderConvoList();
        }
      };
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); commit(); }
        if (e.key === 'Escape') { e.preventDefault(); renderConvoList(); }
      });
      input.addEventListener('blur', () => commit());
      return;
    }
    const next = await promptDialog('Rename conversation', current);
    if (next === null) return;
    const title = next.trim();
    if (!title) return;
    try {
      await api('PATCH', `/conversations/${id}`, { body: { title } });
      if (c) c.title = title;
      if (state.currentId === id) $('#chat-title').textContent = title;
      renderConvoList();
      toast('Renamed');
    } catch (err) {
      toast(err.message || 'Rename failed');
    }
  }

  async function deleteConversation(id) {
    const c = state.conversations.find((x) => x.id === id);
    const title = (c && c.title) || 'this conversation';
    const ok = await confirmDialog(
      'Delete conversation?',
      `Delete “${title}”? The messages stay in aanya's memory log but this thread disappears from the list.`,
      'Delete'
    );
    if (!ok) return;
    try {
      await api('DELETE', `/conversations/${id}`);
      const idx = state.conversations.findIndex((x) => x.id === id);
      state.conversations = state.conversations.filter((x) => x.id !== id);
      AanyaFiles.closeForConversation(id);
      if (state.currentId === id) {
        const next = state.conversations[Math.min(idx, state.conversations.length - 1)];
        if (next) await openConversation(next.id);
        else await newChat();
      } else {
        renderConvoList();
      }
      toast('Conversation deleted');
    } catch (err) {
      toast(err.message || 'Delete failed');
    }
  }

  // ── Settings / theme / banners ───────────────────────────────
  async function fillVoiceNotchHint() {
    const hint = $('#set-voice-notch-hint');
    if (!hint) return;
    let available = false;
    try {
      if (window.aanya && typeof window.aanya.notchProbe === 'function') {
        const probe = await window.aanya.notchProbe();
        available = !!(probe && probe.available);
      } else if (window.aanya && typeof window.aanya.notchStatus === 'function') {
        const st = await window.aanya.notchStatus();
        available = !!(st && (st.available || st.engine === 'connected'));
      }
    } catch {
      available = false;
    }
    if (available) {
      hint.textContent = 'Shows while you talk to aanya.';
    } else {
      hint.textContent = 'Voice isn’t set up on this Mac yet.';
    }
  }

  // ── Settings > Account: the optional details a person gives about themselves ──
  const PROFILE_KEYS = ['gender', 'country', 'city', 'timezone', 'language'];
  let _profileLoaded = null;   // what the server last gave, to send only what changed

  function fillProfileChoices() {
    const tz = $('#pf-timezone');
    if (tz && tz.options.length <= 1) {
      let zones = [];
      try { zones = Intl.supportedValuesOf('timeZone'); } catch { zones = []; }
      for (const z of zones) { const o = document.createElement('option'); o.value = z; o.textContent = z.replace(/_/g, ' '); tz.appendChild(o); }
    }
    const list = $('#pf-countries');
    if (list && !list.children.length) {
      try {
        const names = new Intl.DisplayNames(['en'], { type: 'region' });
        const seen = new Set();
        for (let a = 65; a <= 90; a++) for (let b = 65; b <= 90; b++) {
          const code = String.fromCharCode(a, b);
          let n = '';
          try { n = names.of(code); } catch { n = ''; }
          if (n && n !== code && !/^Unknown/i.test(n) && !seen.has(n)) seen.add(n);
        }
        for (const n of [...seen].sort()) { const o = document.createElement('option'); o.value = n; list.appendChild(o); }
      } catch { /* a plain text box is fine */ }
    }
  }

  function profileStatus(text, isError) {
    const el = $('#pf-status');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('is-error', !!isError);
  }

  async function loadProfile() {
    const form = $('#set-profile');
    if (!form) return;
    const auth = state.auth;
    if (!(auth && auth.mode === 'session' && auth.user)) { form.hidden = true; return; }
    fillProfileChoices();
    profileStatus('');
    let p;
    try { p = await api('GET', '/auth/profile'); } catch { form.hidden = true; return; }   // an older server: no such page
    if (!p || p.editable === false) { form.hidden = true; return; }
    _profileLoaded = p;
    $('#pf-name').value = p.display_name || '';
    for (const k of PROFILE_KEYS) {
      const el = $(`#pf-${k}`);
      if (!el) continue;
      let v = p[k] || '';
      // A value the list doesn't have (typed elsewhere) is still shown.
      if (el.tagName === 'SELECT' && v && ![...el.options].some((o) => o.value === v || o.textContent === v)) {
        const o = document.createElement('option'); o.value = v; o.textContent = v; el.appendChild(o);
      }
      el.value = v;
    }
    // Nothing chosen yet: offer this computer's time zone, unsaved until they press Save.
    if (!p.timezone) {
      try { const here = Intl.DateTimeFormat().resolvedOptions().timeZone; if (here) $('#pf-timezone').value = here; } catch { /* ignore */ }
    }
    form.hidden = false;
  }

  async function saveProfile(e) {
    if (e) e.preventDefault();
    const btn = $('#pf-save');
    const name = $('#pf-name').value.trim();
    if (!name) { profileStatus('Your name can\u2019t be empty.', true); $('#pf-name').focus(); return; }
    const body = {};
    const before = _profileLoaded || {};
    if (name !== (before.display_name || '')) body.display_name = name;
    for (const k of PROFILE_KEYS) {
      const v = ($(`#pf-${k}`).value || '').trim();
      if (v !== (before[k] || '')) body[k] = v;
    }
    if (!Object.keys(body).length) { profileStatus('Nothing to save.'); return; }
    btn.disabled = true;
    profileStatus('Saving\u2026');
    try {
      _profileLoaded = await api('PATCH', '/auth/profile', { body });
      profileStatus('Saved.');
      if (body.display_name) {
        // The name shows in the sidebar and here: pick it up from the server.
        try { await window.aanya.authRetry(); state.auth = await window.aanya.authStatus(); } catch { /* shown next launch */ }
        if (state.auth && state.auth.user) {
          const u = state.auth.user;
          $('#set-account-line').textContent = `Signed in as ${u.display_name || u.email}${u.display_name && u.email ? ` (${u.email})` : ''}`;
        }
        renderProfile();
      }
    } catch (err) {
      profileStatus(humanizeClient(err && err.message, 'Couldn\u2019t save your details. Try again.'), true);
    } finally {
      btn.disabled = false;
    }
  }

  function setSettingsTab(name) {
    const tabs = $$('#set-nav [data-set-tab]');
    const want = tabs.some((b) => b.dataset.setTab === name) ? name : 'general';
    for (const b of tabs) b.setAttribute('aria-selected', b.dataset.setTab === want ? 'true' : 'false');
    for (const p of $$('.set-pane')) p.hidden = p.dataset.setPane !== want;
    const scroll = $('#settings-modal .set-scroll');
    if (scroll) scroll.scrollTop = 0;
  }

  function openSettings(tab) {
    setSettingsTab(typeof tab === 'string' ? tab : 'general');
    const s = state.settings || {};
    applyTheme(s.theme);
    $('#set-font-val').textContent = String(s.fontSize || 15);

    const notchCb = $('#set-voice-notch');
    if (notchCb) notchCb.checked = !!(s && s.voiceNotch);
    fillVoiceNotchHint();

    const devCb = $('#set-dev-mode');
    if (devCb) devCb.checked = !!(s && s.devMode);
    // Keep Advanced folded away unless it is already in use.
    const adv = $('#set-advanced');
    if (adv) adv.open = !!(s && s.devMode);

    const acct = $('#set-account');
    const auth = state.auth;
    if (auth && auth.mode === 'session' && auth.user) {
      acct.hidden = false;
      const name = auth.user.display_name || auth.user.email || 'Signed in';
      const email = auth.user.email && auth.user.display_name ? ` (${auth.user.email})` : '';
      $('#set-account-line').textContent = `Signed in as ${name}${email}`;
      renderProfile();
    } else if (auth && auth.mode === 'legacy') {
      acct.hidden = false;
      $('#set-account-line').textContent = 'Signed in';
    } else {
      acct.hidden = true;
    }
    { const none = $('#set-account-none'); if (none) none.hidden = !acct.hidden; }
    loadProfile();

    refreshDeviceStatusLine();
    refreshUsage(true);
    $('#settings-modal').classList.add('open');
  }

  async function refreshDeviceStatusLine() {
    const el = $('#set-device-line');
    if (!el) return;
    const auth = state.auth;
    if (!auth || auth.mode === 'none') {
      el.hidden = true;
      el.textContent = '';
      return;
    }
    try {
      if (!window.aanya || typeof window.aanya.deviceStatus !== 'function') {
        el.hidden = true;
        return;
      }
      const st = await window.aanya.deviceStatus();
      const link = (st && st.link) || st;
      const phase = (link && link.phase) || (st && st.phase) || '';
      const err = (link && link.lastError) || (st && st.lastError) || '';
      if (phase === 'connected') {
        el.textContent = 'Connected to aanya';
        el.hidden = false;
      } else if (err && phase !== 'idle' && phase !== 'disabled') {
        el.textContent = isDevMode() ? String(err) : 'Connecting this Mac to aanya…';
        el.hidden = false;
      } else if (phase === 'connecting' || phase === 'closed') {
        el.textContent = 'Connecting to aanya…';
        el.hidden = false;
      } else {
        el.hidden = true;
        el.textContent = '';
      }
    } catch {
      el.hidden = true;
    }
  }

  function closeSettings() {
    $('#settings-modal').classList.remove('open');
  }

  function bumpFont(delta) {
    let n = Number($('#set-font-val').textContent) + delta;
    n = Math.max(13, Math.min(18, n));
    $('#set-font-val').textContent = String(n);
    document.documentElement.style.setProperty('--font-chat', n + 'px');
  }

  async function saveSettings() {
    const activeThemeBtn = $('#set-theme button.active');
    const patch = {
      theme: concreteTheme(activeThemeBtn && activeThemeBtn.dataset.theme),
      fontSize: Number($('#set-font-val').textContent),
      voiceNotch: !!( $('#set-voice-notch') && $('#set-voice-notch').checked ),
      devMode: !!( $('#set-dev-mode') && $('#set-dev-mode').checked ),
    };
    try {
      const s = await window.aanya.settingsSet(patch);
      applySettings(s);
      closeSettings();
      toast('Settings saved');
      hideBanner();
    } catch (err) {
      fillVoiceNotchHint();
      toast(err.message || 'Save failed');
    }
  }

  // Flip local state + the CSS class at once, then persist. Reading
  // state.settings only after settingsSet resolved made two quick presses
  // both read the same old value (the second press undid nothing / redid
  // the first), and a failed save left the UI out of step with no error.
  function toggleSidebar(forceOpen) {
    const open = forceOpen === true ? true : !state.settings.sidebarOpen;
    state.settings = { ...state.settings, sidebarOpen: open };
    document.getElementById('app').classList.toggle('sidebar-collapsed', !open);
    if (window.AanyaSidebars) AanyaSidebars.apply();
    window.aanya.settingsSet({ sidebarOpen: open }).catch(() => {});
  }

  // ── Office mode ──────────────────────────────────────────────
  function toggleOffice(force) {
    const app = document.getElementById('app');
    const on = force === undefined ? !app.classList.contains('mode-office') : !!force;
    app.classList.toggle('mode-office', on);
    $('#btn-office').classList.toggle('active', on);
    if (window.AanyaOffice) AanyaOffice.setVisible(on);
    window.aanya.settingsSet({ mode: on ? 'office' : 'chat' }).catch(() => {});
    if (!on) $('#composer-input').focus();
  }

  function toggleActivity(forceOpen) {
    const open = forceOpen === true ? true : !state.settings.activityOpen;
    state.settings = { ...state.settings, activityOpen: open };
    document.getElementById('app').classList.toggle('activity-collapsed', !open);
    if (window.AanyaSidebars) AanyaSidebars.apply();
    if (open) {
      state.activityUnread = 0;
      updateActivityBadge();
      if (state.activityTab === 'tasks') ensureTasksHydrated();
      if (state.activityTab === 'live') requestAnimationFrame(() => refreshLiveJump());
    } else {
      setLiveJump(false);
    }
    window.aanya.settingsSet({ activityOpen: open }).catch(() => {});
  }

  // ── Connection state ─────────────────────────────────────────
  // ONE derived answer to "why can't I talk to aanya right now?", read by every
  // surface (status dot, conversation list, message-area notice, processing
  // label, sign-in notice). Never collapse these into a generic "error":
  //   offline     — this Mac has no internet (navigator.onLine)
  //   unreachable — internet is fine but the backend isn't answering
  //   expired     — the server rejected our sign-in (401/403)
  // Priority offline > unreachable > expired (a rejected credential, a dead
  // session, or a refused socket): an expiry can only be learned
  // from a server response, but the server may have gone away since.
  const CONN_COPY = {
    offline: {
      icon: 'wifiOff',
      title: "You're offline",
      body: 'aanya will reconnect when your internet comes back.',
      stale: "You're offline — showing your last loaded chats.",
    },
    unreachable: {
      icon: 'alert',
      title: "Can't reach aanya",
      body: 'aanya will reconnect on her own — this usually takes a minute.',
      stale: "Can't reach aanya — showing your last loaded chats.",
    },
    expired: {
      icon: 'lock',
      title: 'Your sign-in expired',
      body: 'Sign in again to pick up where you left off.',
      stale: 'Your sign-in expired — showing your last loaded chats.',
    },
  };

  function computeConnState() {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return 'offline';
    // /health is the authority on reachability; the socket is a secondary channel.
    if (state.serverOk === false) return 'unreachable';
    // The server IS answering, it just refuses our credential — never 'unreachable'.
    if (state.authRejected) return 'expired';
    const a = state.auth || {};
    if (a.mode === 'none' && a.reason === 'expired') return 'expired';
    // A signed-in app whose socket was refused (legacy token rejected, etc.).
    if ((a.mode === 'session' || a.mode === 'legacy') && state.wsState === 'auth-failed') return 'expired';
    // Only when health has not answered ok yet does a closed socket count as unreachable.
    if (state.serverOk !== true && state.wsState === 'closed') return 'unreachable';
    return 'ok';
  }

  /** Record (or clear) "the server rejected our credential" and refresh the UI. */
  function setAuthRejected(v) {
    v = !!v;
    if (state.authRejected === v) return;
    state.authRejected = v;
    updateConnUi();
  }

  /** Classify a failed API call into a connection kind, or null if it is not one. */
  function failureKind(err) {
    if (navigator.onLine === false) return 'offline';
    if (err && err.kind === 'unreachable') return 'unreachable';
    if (err && err.kind === 'auth') return 'expired';
    const cs = computeConnState();
    return cs === 'ok' ? null : cs;
  }

  /** "Title. body" for a connection kind — used in message-area error bubbles. */
  function connSentence(kind) {
    const c = CONN_COPY[kind];
    return `${c.title}. ${c.body}`;
  }

  /** Everything that derives from the connection state, refreshed in one place. */
  function updateConnUi() {
    const cs = computeConnState();
    const changed = cs !== state.connState;
    state.connState = cs;
    updateStatusDot();
    renderConnNotice();
    if ($('#signin') && !$('#signin').hidden) renderSignInNotice();
    // The offline banner above the chat says the same thing as the notice.
    if (cs !== 'ok' && $('#top-banner').dataset.kind === 'offline') hideBanner();
    if (state.listError) renderConvoList(); // copy follows the live state
    if (changed) syncProcessingLabel();
  }

  function renderConnNotice() {
    const el = $('#conn-notice');
    if (!el) return;
    const cs = computeConnState();
    const shellVisible = !$('#app').hidden;
    if (cs === 'ok' || !shellVisible) {
      el.hidden = true;
      return;
    }
    const c = CONN_COPY[cs];
    el.className = `conn-notice kind-${cs}`;
    // Retrying a rejected credential cannot help — the sign-in form is the fix.
    $('#conn-notice-retry').hidden = cs === 'expired';
    $('#conn-notice-icon').innerHTML = Icons[c.icon](15);
    $('#conn-notice-text').innerHTML = `<b>${escapeHtml(c.title)}</b> · ${escapeHtml(c.body)}`;
    el.hidden = false;
  }

  // The sign-in screen's notice: same three copy sets. `hint` lets a caller
  // force a kind main already knows (showSignIn({ offline: true })).
  function renderSignInNotice(hint) {
    const el = $('#signin-offline');
    if (!el) return;
    let kind = computeConnState();
    if (kind === 'ok' && hint) kind = hint;
    if (kind === 'ok') {
      el.hidden = true;
      return;
    }
    const c = CONN_COPY[kind];
    $('#signin-offline-icon').innerHTML = Icons[c.icon](16);
    $('#signin-offline-text').textContent = `${c.title}. ${c.body}`;
    // Nothing to retry for an expired sign-in — the form below is the fix.
    $('#signin-retry').hidden = kind === 'expired';
    el.hidden = false;
  }

  // ── Recovery ─────────────────────────────────────────────────
  // Re-fetch everything that may have gone stale while disconnected. bootApp()
  // is NOT the way back — it returns early once booted — so this re-runs the
  // data loads directly. Concurrent callers share one run; a second trigger
  // within 2s of the last (health edge + socket edge for the same outage) is
  // dropped unless forced.
  let restorePromise = null;
  let lastRestoreAt = 0;
  function onConnectionRestored({ force = false } = {}) {
    if (!state.appBooted) return Promise.resolve();
    if (restorePromise) return restorePromise;
    if (!force && Date.now() - lastRestoreAt < 2000) return Promise.resolve();
    restorePromise = (async () => {
      try {
        try { window.aanya.wsReconnect(); } catch { /* best effort */ }
        loadPendingInputs();
        // Booted from a session main could not verify: re-resolve it so the
        // socket and device link start (main pushes auth:changed too).
        if (state.auth && state.auth.reachable === false) {
          try {
            const a = await window.aanya.authRetry();
            if (a) {
              state.auth = a;
              renderProfile();
              if (a.mode === 'none') return; // expired — auth:changed took over
              state.authRejected = false;
            }
          } catch { /* fall through to the loads; they report their own errors */ }
        }
        await Promise.all([loadConversations(true), reloadOpenConversation()]);
      } finally {
        lastRestoreAt = Date.now();
        restorePromise = null;
        updateConnUi();
      }
    })();
    return restorePromise;
  }

  async function reloadOpenConversation() {
    const id = state.currentId;
    if (!id) return;
    // Never rebuild the DOM under a turn that is still streaming in.
    const streaming = [...state.streams.values()].some((x) => x.conversationId === id && !x.answered);
    if (streaming) return;
    await loadMessages(id);
  }

  async function onNetworkOnline() {
    updateConnUi();
    try {
      const h = await window.aanya.serverHealth();
      handleHealth(h);
    } catch { /* main unreachable is handled by the health edge later */ }
    await onConnectionRestored({ force: true });
  }

  async function retryConnectionNow() {
    const btn = $('#conn-notice-retry');
    btn.disabled = true;
    try {
      try { window.aanya.wsReconnect(); } catch { /* best effort */ }
      const h = await window.aanya.serverHealth();
      handleHealth(h);
      if (h && h.ok && navigator.onLine !== false) await onConnectionRestored({ force: true });
    } catch { /* stays in its current state; the notice remains */ } finally {
      btn.disabled = false;
    }
  }

  let lastHealthProbeAt = 0;
  function probeHealthSoon() {
    const now = Date.now();
    if (now - lastHealthProbeAt < 5000) return;
    lastHealthProbeAt = now;
    window.aanya.serverHealth().then(handleHealth).catch(() => {});
  }

  function handleHealth(h) {
    const wasDown = state.serverOk === false;
    state.serverInfo = h;
    state.serverOk = !!(h && h.ok);
    updateConnUi();
    if (h && h.ok) {
      if ($('#top-banner').dataset.kind === 'offline') hideBanner();
      // not-ok → ok edge: pull fresh data, no user action needed. The initial
      // boot can't trip this (serverOk starts null, not false), so the same
      // result arriving from bootApp() and from main's push fetches once.
      if (wasDown) onConnectionRestored().catch(() => {});
    } else if (computeConnState() === 'ok') {
      showBanner('offline', unreachableMsg(), 'Retry');
    }
  }

  function updateStatusDot() {
    const dot = $('#status-dot');
    dot.classList.remove('ok', 'bad', 'auth', 'off');
    const cs = computeConnState();
    if (cs === 'offline') {
      dot.classList.add('off');
      dot.title = 'No internet connection';
    } else if (cs === 'unreachable') {
      dot.classList.add('bad');
      dot.title = 'Reconnecting…';
    } else if (cs === 'expired') {
      dot.classList.add('auth');
      dot.title = 'Sign-in expired';
    } else if (state.serverOk === true) {
      dot.classList.add('ok');
      const commit = (state.serverInfo && (state.serverInfo.commit || state.serverInfo.git_commit)) || '';
      dot.title = commit && isDevMode() ? `Connected · build ${commit}` : 'Connected';
    } else {
      dot.title = isDevMode() && state.wsState ? `Connecting… (${state.wsState})` : 'Reconnecting…';
    }
  }

  function unreachableMsg() {
    return "Can't reach aanya right now — she'll reconnect on her own.";
  }

  function showBanner(kind, text, actionLabel) {
    // The connection notice + list state already say this, more quietly.
    if (kind === 'offline' && computeConnState() !== 'ok') return;
    const b = $('#top-banner');
    b.dataset.kind = kind;
    b.classList.add('show');
    b.classList.toggle('auth', kind === 'auth');
    $('#top-banner-icon').innerHTML = kind === 'offline' ? Icons.wifiOff(16) : Icons.alert(16);
    $('#top-banner-text').textContent = text;
    $('#top-banner-action').textContent = actionLabel || 'Retry';
  }

  function hideBanner() {
    $('#top-banner').classList.remove('show');
    delete $('#top-banner').dataset.kind;
  }

  function onBannerAction() {
    const kind = $('#top-banner').dataset.kind;
    if (kind === 'auth') {
      hideBanner();
      return;
    }
    if (kind === 'offline' || kind === 'locked') {
      window.aanya.wsReconnect();
      window.aanya.serverHealth().then(handleHealth);
      return;
    }
    hideBanner();
  }

  function showListBanner(text) {
    $('#list-banner').classList.add('show');
    $('#list-banner-text').textContent = text;
  }
  function hideListBanner() {
    $('#list-banner').classList.remove('show');
  }

  function showInlineError(msg, retryText) {
    const inner = $('#messages-inner');
    const wrap = document.createElement('div');
    wrap.innerHTML = errorBubbleHtml(msg, { retry: !!retryText });
    const div = wrap.firstElementChild;
    const btn = div.querySelector('.retry');
    if (btn) {
      btn.addEventListener('click', () => {
        div.remove();
        $('#composer-input').value = retryText;
        autosize($('#composer-input'));
        sendMessage();
      });
    }
    inner.appendChild(div);
    scrollToBottom(true);
  }

  // ── Dialogs / toast / utils ──────────────────────────────────
  let confirmResolver = null;
  function confirmDialog(title, body, okLabel) {
    return new Promise((resolve) => {
      confirmResolver = resolve;
      $('#confirm-title').textContent = title;
      $('#confirm-body').textContent = body;
      $('#confirm-ok').textContent = okLabel || 'OK';
      $('#confirm-modal').classList.add('open');
    });
  }
  function closeConfirm(ok) {
    $('#confirm-modal').classList.remove('open');
    if (confirmResolver) confirmResolver(ok);
    confirmResolver = null;
  }

  let promptResolver = null;
  function promptDialog(title, initial) {
    return new Promise((resolve) => {
      promptResolver = resolve;
      $('#prompt-title').textContent = title;
      $('#prompt-input').value = initial || '';
      $('#prompt-modal').classList.add('open');
      $('#prompt-input').focus();
      $('#prompt-input').select();
    });
  }
  function closePrompt(val) {
    $('#prompt-modal').classList.remove('open');
    if (promptResolver) promptResolver(val);
    promptResolver = null;
  }

  function toast(msg) {
    const el = document.createElement('div');
    el.className = 'toast';
    el.textContent = msg;
    $('#toasts').appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  function openCtxMenu(x, y, convoId, moreBtn) {
    state.ctxConvoId = convoId;
    const menu = $('#ctx-menu');
    menu.classList.add('open');
    if (moreBtn) moreBtn.classList.add('open');
    const pad = 8;
    menu.style.left = Math.min(x, window.innerWidth - 180) + 'px';
    menu.style.top = Math.min(y, window.innerHeight - 100) + 'px';
    menu._moreBtn = moreBtn;
  }
  function closeCtxMenu() {
    $('#ctx-menu').classList.remove('open');
    if ($('#ctx-menu')._moreBtn) {
      $('#ctx-menu')._moreBtn.classList.remove('open');
      $('#ctx-menu')._moreBtn = null;
    }
    state.ctxConvoId = null;
  }

  // ── File paths in replies: clickable when they exist on this computer ──
  // markdown.js marks path-like text (.md-path-cand); this asks main which of
  // them exist here (relative ones are found next to the other paths in the
  // same message) and turns those into links that show the item in the file
  // manager.

  function fileManagerName() {
    if (window.AanyaDevice) return window.AanyaDevice.fileManager;
    const p = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '';
    if (/mac/i.test(p)) return 'Finder';
    if (/win/i.test(p)) return 'File Explorer';
    return 'your file manager';
  }

  let pathCheckTimer = null;
  function watchPathsIn(root) {
    if (!root || !window.aanya || typeof window.aanya.resolvePaths !== 'function') return;
    const schedule = () => {
      if (pathCheckTimer) return;
      pathCheckTimer = setTimeout(() => { pathCheckTimer = null; checkPaths(root); }, 250);
    };
    new MutationObserver(schedule).observe(root, { childList: true, subtree: true });
    schedule();
  }

  async function checkPaths(root) {
    const pending = $$('.md-path-cand:not([data-checked])', root);
    if (!pending.length) return;
    // One request per message, so paths in it can anchor each other.
    const groups = new Map();
    for (const el of pending) {
      el.dataset.checked = '1';
      const host = el.closest('.msg') || root;
      if (!groups.has(host)) groups.set(host, []);
      groups.get(host).push(el);
    }
    const label = `Show in ${fileManagerName()}`;
    for (const [host, els] of groups) {
      // Every path in the message helps, including ones already linked.
      const all = [...new Set($$('[data-path]', host).map((e) => e.dataset.path))];
      let res;
      try { res = await window.aanya.resolvePaths(all); } catch { continue; }
      const resolved = (res && res.resolved) || {};
      for (const el of els) {
        const abs = resolved[el.dataset.path];
        if (!abs) continue;
        el.classList.add('md-path');
        el.dataset.abs = abs;
        el.title = `${label}: ${abs}`;
        el.setAttribute('role', 'link');
        el.tabIndex = 0;
      }
    }
  }

  async function openAanyaBrowser() {
    const btn = $('#set-open-browser');
    if (btn) { btn.disabled = true; btn.textContent = 'Opening…'; }
    try {
      const res = await window.aanya.openAanyaBrowser();
      if (!res || !res.ok) toast((res && res.error) || 'Couldn’t open aanya’s browser.');
      else toast('aanya’s browser is open. Sign in to anything you want her to use.');
    } catch {
      toast('Couldn’t open aanya’s browser.');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Open aanya’s browser'; }
    }
  }

  async function revealPathEl(el) {
    try {
      const res = await window.aanya.revealPath(el.dataset.abs);
      if (!res || !res.ok) toast('That isn’t there any more.');
    } catch {
      toast('Couldn’t open that location.');
    }
  }

  /** Add the copy button to a bubble's meta row (your message: before the
   *  time; hers: after it). Idempotent; a bubble with nothing to copy yet is
   *  left alone and gets it on a later hover. */
  function ensureCopyButton(msg) {
    if (msg._copyBtn) return;
    const isUser = msg.classList.contains('msg-user');
    let row = msg.querySelector(isUser ? '.msg-meta' : '.asst-time');
    if (!row) {
      if (isUser || !msg.querySelector('.answer')) return;
      row = document.createElement('div');
      row.className = 'asst-time';
      msg.appendChild(row);
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'msg-copy';
    btn.title = 'Copy message';
    btn.setAttribute('aria-label', 'Copy message');
    btn.innerHTML = Icons.copy();
    if (isUser) row.prepend(btn); else row.append(btn);
    msg._copyBtn = btn;
  }

  /** What a bubble holds, for the clipboard: your words as typed, or her
   *  answer as plain text (list markers added, code kept) plus its HTML so a
   *  rich editor keeps the formatting. null while an answer is still coming. */
  function messageCopyPayload(msg) {
    if (msg.classList.contains('msg-user')) {
      const b = msg.querySelector('.bubble');
      if (!b) return { text: '' };
      const quotes = [...b.querySelectorAll('.user-quote')].map((q) => q.textContent);
      if (!quotes.length) return { text: b.textContent.trim() };
      const body = b.querySelector('.user-quote-body');
      return { text: AanyaQuote.format(quotes, body ? body.textContent : '') };
    }
    const ans = msg.querySelector('.answer');
    if (!ans || ans.querySelector('.answer-skeleton')) return null;
    const clone = ans.cloneNode(true);
    for (const el of clone.querySelectorAll('.md-copy, button')) el.remove();
    const html = clone.innerHTML; // formatting kept, buttons gone, before the text-only markers
    for (const li of clone.querySelectorAll('li')) {
      const list = li.parentElement;
      const marker = list && list.tagName === 'OL'
        ? `${Array.prototype.indexOf.call(list.children, li) + (Number(list.getAttribute('start')) || 1)}. `
        : '- ';
      li.prepend(document.createTextNode(marker));
    }
    // innerText needs a laid-out element (a hidden one gives textContent with
    // no line breaks), so the clone is measured off screen, invisible.
    const holder = document.createElement('div');
    holder.style.cssText = 'position:fixed;left:-9999px;top:0;width:640px;opacity:0;pointer-events:none';
    holder.appendChild(clone);
    document.body.appendChild(holder);
    let text = '';
    try { text = clone.innerText || clone.textContent || ''; } finally { holder.remove(); }
    return { text: text.replace(/\n{3,}/g, '\n\n').trim(), html };
  }

  async function writeClipboard(payload) {
    const { text, html } = payload;
    if (html && typeof ClipboardItem !== 'undefined' && navigator.clipboard.write) {
      try {
        await navigator.clipboard.write([new ClipboardItem({
          'text/plain': new Blob([text], { type: 'text/plain' }),
          'text/html': new Blob([html], { type: 'text/html' }),
        })]);
        return true;
      } catch { /* fall through to plain text */ }
    }
    try { await navigator.clipboard.writeText(text); return true; } catch { return false; }
  }

  function copyMessageFrom(btn) {
    const msg = btn.closest('.msg');
    const payload = msg && messageCopyPayload(msg);
    if (!payload || !payload.text) { toast('Nothing to copy yet.'); return; }
    writeClipboard(payload).then((ok) => {
      if (!ok) { toast('Couldn’t copy to the clipboard.'); return; }
      btn.classList.add('copied');
      btn.innerHTML = Icons.check();
      btn.title = 'Copied';
      clearTimeout(btn._copiedTimer);
      btn._copiedTimer = setTimeout(() => {
        btn.classList.remove('copied');
        btn.innerHTML = Icons.copy();
        btn.title = 'Copy message';
      }, 1400);
    });
  }

  function onMessagesClick(e) {
    const copyBtn = e.target.closest('.msg-copy');
    if (copyBtn) { copyMessageFrom(copyBtn); return; }
    const pathEl = e.target.closest('.md-path');
    if (pathEl && pathEl.dataset.abs) {
      e.preventDefault();
      revealPathEl(pathEl);
      return;
    }
    const a = e.target.closest('a[href]');
    if (a) {
      e.preventDefault();
      // A link to one of this server's own files opens in the side panel like
      // an attachment chip does; everything else goes to the browser.
      const ref = AanyaViewer.parseFileRef(a.getAttribute('href'), state.settings && state.settings.serverUrl);
      if (ref && state.currentId) {
        const exchange = a.closest('.exchange');
        AanyaFiles.open({
          fileId: ref,
          filename: 'file',
          conversationId: state.currentId,
          exchangeId: exchange ? exchange.dataset.exchangeId || '' : '',
          side: 'assistant',
          createdAt: exchange ? exchange.dataset.createdAt || '' : '',
        });
        return;
      }
      window.aanya.openExternal(a.getAttribute('href'));
      return;
    }
    const copy = e.target.closest('.md-copy');
    if (copy) {
      const code = copy.parentElement.querySelector('code');
      if (code) {
        navigator.clipboard.writeText(code.textContent || '').then(() => {
          copy.textContent = 'Copied';
          setTimeout(() => { copy.textContent = 'Copy'; }, 1200);
        });
      }
      return;
    }
    const retry = e.target.closest('.retry');
    if (retry) {
      if (retry.dataset.retryLoad) {
        loadMessages(retry.dataset.retryLoad);
        return;
      }
      // A failed live turn: put the same text back through the front door and
      // clear the failed attempt so it doesn't leave a duplicate behind.
      const asstEl = retry.closest('.msg-assistant');
      const text = retry.dataset.retryText || (asstEl && asstEl._sentText);
      if (!text) return;
      for (const [rid, st] of state.streams) {
        if (asstEl && st.messageEl === asstEl) state.streams.delete(rid);
      }
      const exchange = retry.closest('.exchange');
      if (exchange && asstEl && asstEl._sentText) exchange.remove();
      $('#composer-input').value = text;
      autosize($('#composer-input'));
      updateSendEnabled();
      sendMessage();
    }
  }

  function wireAnswerLinks(el) {
    // clicks handled via delegated onMessagesClick
  }

  function autosize(ta) {
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight, parseFloat(getComputedStyle(ta).lineHeight) * 8) + 'px';
  }

  // Shared by the chat transcript and the Live feed. Callers pass the
  // scroll container; the chat path still asks about #messages only.
  function isNearBottom(box, slack = 80) {
    return box.scrollHeight - box.scrollTop - box.clientHeight < slack;
  }

  function nearBottom() {
    return isNearBottom($('#messages'));
  }

  function scrollToBottom(force) {
    const box = $('#messages');
    if (force || nearBottom()) {
      box.scrollTop = box.scrollHeight;
      $('#new-msgs-pill').classList.remove('show');
    } else {
      $('#new-msgs-pill').classList.add('show');
    }
  }

  function maybeScroll() {
    scrollToBottom(false);
  }

  function normalizeTaskId(id) {
    if (!id) return '';
    const s = String(id);
    const m = s.match(/t\d+/i);
    return m ? m[0].toLowerCase() : s;
  }

  function isTerminal(status) {
    const s = String(status || '').toLowerCase();
    return ['done', 'failed', 'cancelled', 'canceled', 'error', 'interrupted'].includes(s);
  }

  // Monitors ("watchers") and scheduled jobs ("schedule") run through the very
  // same task runner as user-dispatched background tasks, so the server tags
  // every task summary / WS task event with `source_kind`. They belong in the
  // Monitors tab: they must NEVER be rendered as, or counted among, a
  // conversation's tasks. Anything else — a plain "task", a MISSING field, or
  // an unknown value — is a normal, visible task. This is the ONE place the
  // rule lives; every ingest point and every count calls it rather than
  // repeating the condition.
  function isMonitorSourced(t) {
    const kind = String((t && (t.source_kind || t.sourceKind)) || '').trim().toLowerCase();
    return kind === 'schedule' || kind === 'watcher';
  }

  // The default (non-developer) wording of a turn that started background
  // work: what each thing is and where it stands, in the plain vocabulary
  // (Working / Done / Didn't finish / Stopped). No task ids, no "worker",
  // no raw status values, no raw errors — Developer mode keeps those.
  function plainDispatchDigest(visible, active, finished, { titleOf, shortKeepLines }) {
    const resultBlock = (text, limit) => {
      const body = shortKeepLines(text, limit);
      if (!body) return '';
      if (/^```/m.test(body) || looksLikeMarkdown(body)) return body;
      if (looksLikeJson(body.replace(/\s*…$/, '').trim())) {
        return '```json\n' + body.replace(/\s*…$/, '').trim() + '\n```';
      }
      return body;
    };
    const outcome = (t) => {
      const st = String(t.status || '').toLowerCase();
      const title = titleOf(t);
      if (st === 'done') return { word: 'Done', text: resultBlock(t.result, 2000) };
      if (st === 'cancelled' || st === 'canceled') return { word: 'Stopped', text: '' };
      return { word: 'Didn’t finish', text: 'You can ask me to try it again.', title };
    };

    if (!active.length) {
      if (visible.length === 1) {
        const only = visible[0];
        const st = String(only.status || '').toLowerCase();
        if (st === 'done' && only.result) return String(only.result);
        const o = outcome(only);
        if (st === 'done') return `**${titleOf(only)}** is done.`;
        if (o.word === 'Stopped') return `**${titleOf(only)}** was stopped.`;
        return `**${titleOf(only)}** didn’t finish. You can ask me to try it again.`;
      }
      const blocks = visible.map((t) => {
        const o = outcome(t);
        return `**${titleOf(t)}** — ${o.word}` + (o.text ? `\n\n${o.text}` : '');
      });
      return `All ${visible.length} are finished.\n\n` + blocks.join('\n\n');
    }

    // While helpers are still going, the work log above shows who is doing
    // what; the reply keeps aanya's own words until there is a result.
    return '';
  }

  // plain-words.js in the renderer; required directly under the Node harness.
  function AanyaPlainSafe() {
    if (typeof window !== 'undefined' && window.AanyaPlain) return window.AanyaPlain;
    // eslint-disable-next-line global-require
    return require('./plain-words.js');
  }

  // Live / final text for a manager turn that dispatched background workers.
  // Pure (no DOM) so the Node routing harness can lock the shape. While any
  // worker is still going it reports counts + per-task lines; once every
  // worker is terminal it consolidates each outcome into one message.
  function formatDispatchDigest(tasks, opts = {}) {
    const list = [];
    if (tasks && typeof tasks.values === 'function') {
      for (const t of tasks.values()) list.push(t);
    } else if (Array.isArray(tasks)) {
      for (const t of tasks) list.push(t);
    }
    // Never count or name a monitor/scheduled run among a conversation's tasks.
    const visible = list.filter((t) => !isMonitorSourced(t));
    if (!visible.length) return '';

    const titleOf = (t) => String((t && (t.title || t.id || t.task_id)) || 'task').trim();
    const short = (text, limit) => {
      const s = String(text || '').replace(/\s+/g, ' ').trim();
      const n = limit || 280;
      return s.length <= n ? s : s.slice(0, n - 1).replace(/\s+\S*$/, '') + '…';
    };
    // Collapsing whitespace would destroy a fenced code block, so this cut keeps
    // the line structure and only trims at a line/sentence/word boundary.
    const shortKeepLines = (text, limit) => {
      const s = stripAnsi(String(text == null ? '' : text)).replace(/\s+$/, '');
      const n = limit || 700;
      if (s.length <= n) return s;
      const window = s.slice(0, n);
      const cut = Math.max(window.lastIndexOf('\n'), window.lastIndexOf('. '), window.lastIndexOf(' '));
      return (cut > 0 ? window.slice(0, cut) : window).replace(/\s+$/, '') + ' …';
    };
    const active = visible.filter((t) => t && t.status && !isTerminal(t.status));
    const finished = visible.filter((t) => t && isTerminal(t.status));
    if (!opts.dev) return plainDispatchDigest(visible, active, finished, { titleOf, shortKeepLines });
    // A finished worker's own output, as markdown: a fenced block survives into
    // the bubble, and a bare JSON result becomes a ```json block instead of a
    // wall of paragraphs. Kept whole up to the limit (the old 160-char budget is
    // why the message read as a fragment).
    const asBlock = (text, limit) => {
      const body = shortKeepLines(text, limit);
      if (!body) return '';
      if (/^```/m.test(body) || looksLikeMarkdown(body)) return body;
      if (looksLikeJson(body.replace(/\s*…$/, '').trim())) {
        return '```json\n' + body.replace(/\s*…$/, '').trim() + '\n```';
      }
      return body;
    };

    if (!active.length) {
      if (visible.length === 1) {
        const only = visible[0];
        const st = String(only.status || '').toLowerCase();
        if (st === 'done' && only.result) return String(only.result);
        if (st === 'failed' && only.error) return `Task failed: ${only.error}`;
        if (st === 'cancelled' || st === 'canceled') return `${titleOf(only)} — cancelled`;
        if (st === 'interrupted') {
          return `${titleOf(only)} — interrupted (process restarted before it finished)`;
        }
      }
      const blocks = visible.map((t) => {
        const st = String(t.status || '').toLowerCase();
        const title = titleOf(t);
        if (st === 'done') {
          const body = asBlock(t.result, 2000);
          return `**${title}** — done` + (body ? `\n\n${body}` : '');
        }
        if (st === 'failed') {
          return `**${title}** — failed: ${short(t.error || 'unknown')}`
            + '\nIt stopped before finishing — open the task card for the full log.';
        }
        if (st === 'cancelled' || st === 'canceled') return `**${title}** — cancelled`;
        if (st === 'interrupted') {
          return `**${title}** — interrupted (process restarted before it finished)`;
        }
        return `**${title}** — ${st || 'done'}`;
      });
      const lead = visible.length > 1
        ? `All ${visible.length} background jobs have finished. Here is what each one came back with.\n\n`
        : '';
      return lead + blocks.join('\n\n');
    }

    // Counts first, but as a sentence — then, per worker, what the work is and
    // what stage it has reached, in words.
    const leadIn = finished.length
      ? 'Here is where things stand — '
      : (active.length === 1 ? 'Still working on this one — ' : 'Still working on these — ');
    const lines = [
      `${leadIn}${active.length} running, ${finished.length} finished (of ${visible.length}).`,
    ];
    for (const t of finished) {
      const st = String(t.status || '').toLowerCase();
      const title = titleOf(t);
      const took = elapsedClause(t.elapsed_seconds);
      if (st === 'done') {
        const detail = asBlock(t.result, 700);
        lines.push(`✓ **${title}** — done${took ? ` · ${took}` : ''}` + (detail ? `\n\n${detail}` : ''));
      } else if (st === 'failed') {
        lines.push(`✗ **${title}** — failed${took ? ` · ${took}` : ''}: ${short(t.error || 'unknown', 300)}`
          + '\nIt stopped before finishing — open the task card for the full log.');
      } else if (st === 'cancelled' || st === 'canceled') {
        lines.push(`· **${title}** — cancelled${took ? ` · ${took}` : ''}`);
      } else if (st === 'interrupted') {
        lines.push(`· **${title}** — interrupted (aanya restarted before it finished)${took ? ` · ${took}` : ''}`);
      } else {
        lines.push(`· **${title}** — ${st}`);
      }
    }
    for (const t of active) {
      const title = titleOf(t);
      const st = taskStateWord(String(t.status || 'running').toLowerCase());
      const stage = describeStep(t.current_step || t.currentStep);
      const took = elapsedClause(t.elapsed_seconds);
      const sentence = st === 'queued'
        ? 'It is queued behind the others and will start as soon as a worker is free.'
        : (stage
          ? `It is still going — ${stage}${took ? `, and it has been running for ${took}` : ''}.`
          : `It is still going${took ? ` and has been for ${took}` : ''}, but nothing has come back from it yet.`);
      lines.push(`… **${title}** — ${st}. ${sentence}`);
    }
    lines.push('I will post each outcome here as it lands.');
    return lines.join('\n');
  }

  // Friendly sentence for an error (allow-list in plain-words.js, the same
  // shapes as lib/api.js humanizeError). The raw text is never shown from
  // here — callers put it behind a Developer-mode "Details" (errorBubbleHtml's
  // `detail`).
  function humanizeClient(raw, fallback) {
    return AanyaPlainSafe().friendlyError(raw, fallback);
  }

  // Test-only escape hatch: expose the pure, DOM-free routing helpers to a
  // Node test harness (see orchestrator/tests/desktop_conversation_routing_cases.js).
  // `module` never exists in the renderer's browser context, so this block —
  // and the early `return` that skips the real app's DOM-dependent init() —
  // is dead code there and changes nothing about how the app actually runs.
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      taskBelongsElsewhere,
      normalizeTaskId,
      isTerminal,
      isMonitorSourced,
      formatDispatchDigest,
      dispatchAnswerText,
      stripAnsi,
      // Human-shaped task copy (shared by the digest, chip, card and thought
      // steps) — exported so the wording is locked by a Node harness too.
      taskChipLabel,
      describeStep,
      statusSentence,
      looksLikeJson,
    };
    return;
  }

  // Lets another surface (memory.js: "where did this come from") open a chat.
  window.AanyaChat = {
    openConversation: (id) => { closeOverlaySurfaces(); return openConversation(id); },
    goToTaskChat: (id) => goToTaskChat(normalizeTaskId(id)),
    // First-run setup's "try asking": a new chat with the words ready to send
    // (not sent — the person presses Enter, so the first thing aanya does is
    // something they chose).
    startWith: (text) => {
      closeOverlaySurfaces();
      return Promise.resolve(newChat()).then(() => {
        const input = $('#composer-input');
        input.value = String(text || '');
        autosize(input);
        updateSendEnabled();
        input.focus();
        try { input.setSelectionRange(input.value.length, input.value.length); } catch { /* ignore */ }
      });
    },
    toast,
  };

  // Small, documented handle so desktop/scripts/verify-walkthrough.js can drive
  // the real controller over CDP (read state, step, skip) instead of a second
  // code path existing only for tests. Same convention as
  // window.AanyaOffice._debug. Placed after the node-test escape hatch above,
  // so it is dead code under `node`.
  window.AanyaWalkthrough = {
    boot: wtBoot,
    replay: wtReplay,
    show: wtShow,
    next: wtNext,
    back: wtBack,
    skip: () => wtClose('skipped'),
    finish: () => wtClose('completed'),
    getState: () => ({
      open: wt.open,
      index: wt.index,
      total: wt.steps.length,
      version: wt.version,
      source: wt.source,
      stepId: wt.open && wt.steps[wt.index] ? wt.steps[wt.index].id : null,
      demoStaged: state.staged.filter((a) => a.demo).map((a) => a.name),
    }),
  };

  // Init live empty state
  $('#activity-live').innerHTML = activityEmpty('Nothing yet', 'Commands aanya runs on your Mac will appear here.', 'sparkle');
  $('#activity-tasks').innerHTML = activityEmpty('No tasks right now', 'Background work will appear here while it runs.', 'office');

  init().catch((err) => {
    console.error(err);
    showBanner('offline', unreachableMsg(), 'Retry');
  });
})();
