#!/usr/bin/env node
'use strict';

/**
 * Uses the REAL dev app the way a brand-new person would, against a REAL
 * server (meant to be one running in production mode, on a scratch database),
 * on an ISOLATED profile — and writes down what happened: a screenshot of
 * every screen, every reply with how long it took, and what each surface
 * showed. Nothing is stubbed except opening a browser window for an app
 * sign-in (recorded instead, so no window pops up on the operator's Mac).
 *
 *   node scripts/dogfood-stranger.js --home <dir> --server http://127.0.0.1:8012 \
 *        --account <json: {email, password}> [--out <dir>] [--port 9335] [--theme light|dark]
 *        [--only signin,setup,chat,surfaces,again]
 *
 * The walk: the sign-in screen → sign in with the account → first-run setup,
 * every step, including a real Connect (the sign-in link is recorded, then
 * cancelled) → the starter prompt it offers, sent for real → a handful of
 * everyday requests typed into the composer, each timed → Memory,
 * Connectors, Monitors, Teach aanya and Settings → sign out → sign in again
 * (no setup the second time; the earlier chats are still there).
 *
 * The server is never given anything but what the app itself sends. The
 * account must already exist and be approved (see docs/DOGFOOD.md).
 */

const { spawn } = require('child_process');
const fs = require('fs');
const http = require('http');
const path = require('path');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const DESKTOP_DIR = path.join(__dirname, '..');

function arg(name, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  if (i === -1) return fallback;
  const v = process.argv[i + 1];
  return v === undefined || v.startsWith('--') ? true : v;
}

const HOME = arg('home') ? path.resolve(arg('home')) : null;
const SERVER = String(arg('server', '')).replace(/\/+$/, '');
const ACCOUNT_FILE = arg('account') ? path.resolve(arg('account')) : null;
const THEME = arg('theme', 'light');
const OUT = path.resolve(arg('out', path.join(DESKTOP_DIR, 'docs', 'dogfood')));
const PORT = Number(arg('port', 9335));
const ONLY = String(arg('only', 'signin,setup,chat,surfaces,again')).split(',').map((s) => s.trim()).filter(Boolean);
const ANSWER_TIMEOUT_MS = Number(arg('answer-timeout', 240000));

if (!HOME || !SERVER || !ACCOUNT_FILE) {
  console.error('usage: dogfood-stranger.js --home <dir> --server <url> --account <json> [--out <dir>]');
  process.exit(2);
}
const ACCOUNT = JSON.parse(fs.readFileSync(ACCOUNT_FILE, 'utf8'));

const ELECTRON = require(path.join(DESKTOP_DIR, 'node_modules', 'electron'));
const PROFILE = path.join(HOME, 'Library', 'Application Support', 'aanya-dev');
const SETTINGS = path.join(PROFILE, 'settings.json');
const LOG = path.join(HOME, 'app.log');

const report = {
  server: SERVER, theme: THEME, home: HOME, startedAt: new Date().toISOString(),
  steps: [], replies: [], problems: [],
};

function log(msg) { console.log(`  ${msg}`); }
function problem(msg, extra) {
  report.problems.push({ msg, ...(extra || {}) });
  console.log(`  !! ${msg}`);
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

function getJson(url) {
  return new Promise((resolve, reject) => {
    http.get(url, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => { try { resolve(JSON.parse(body)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

async function waitForTarget(timeoutMs = 40000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const list = await getJson(`http://127.0.0.1:${PORT}/json/list`);
      const page = (list || []).find((t) => t.type === 'page' && t.webSocketDebuggerUrl && /index\.html/.test(t.url || ''));
      if (page) return page;
    } catch { /* not up yet */ }
    await sleep(400);
  }
  throw new Error(`no CDP page target on port ${PORT} after ${timeoutMs}ms`);
}

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl, { perMessageDeflate: false, maxPayload: 256 * 1024 * 1024 });
    ws.on('open', () => resolve(ws));
    ws.on('error', reject);
  });
}

function makeCdp(ws) {
  let id = 0;
  const pending = new Map();
  ws.on('message', (raw) => {
    let msg;
    try { msg = JSON.parse(raw.toString()); } catch { return; }
    const p = pending.get(msg.id);
    if (!p) return;
    pending.delete(msg.id);
    if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
    else p.resolve(msg.result);
  });
  const send = (method, params) => new Promise((resolve, reject) => {
    id += 1;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
  const evaluate = async (fn, argValue) => {
    const expression = `(${fn.toString()})(${JSON.stringify(argValue === undefined ? null : argValue)})`;
    const res = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (res && res.exceptionDetails) {
      throw new Error(`renderer exception: ${JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails)}`);
    }
    return res && res.result ? res.result.value : undefined;
  };
  return { send, evaluate };
}

let shotIndex = 0;
async function screenshot(cdp, name, settleMs = 450) {
  await sleep(settleMs);
  const res = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.mkdirSync(OUT, { recursive: true });
  shotIndex += 1;
  const file = path.join(OUT, `${String(shotIndex).padStart(2, '0')}-${name}.png`);
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  log(`shot -> ${path.relative(process.cwd(), file)}`);
  return file;
}

async function waitUntil(cdp, fn, argValue, { timeoutMs = 20000, every = 250, label = 'condition' } = {}) {
  const deadline = Date.now() + timeoutMs;
  let last;
  while (Date.now() < deadline) {
    last = await cdp.evaluate(fn, argValue);
    if (last) return last;
    await sleep(every);
  }
  throw new Error(`timed out waiting for ${label} (${timeoutMs}ms); last=${JSON.stringify(last)}`);
}

/** Real keystrokes into the focused element (the renderer's own handlers see them). */
async function typeInto(cdp, selector, text) {
  await cdp.evaluate((sel) => { const el = document.querySelector(sel); el.focus(); el.value = ''; return !!el; }, selector);
  await cdp.send('Input.insertText', { text });
  await cdp.evaluate((sel) => { const el = document.querySelector(sel); el.dispatchEvent(new Event('input', { bubbles: true })); return el.value.length; }, selector);
}

async function pressEnter(cdp) {
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: '\r' });
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
}

function click(cdp, selector) {
  return cdp.evaluate((sel) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    el.click();
    return true;
  }, selector);
}

function prepareProfile() {
  fs.rmSync(PROFILE, { recursive: true, force: true });
  fs.mkdirSync(PROFILE, { recursive: true });
  // A fresh install: no token. (A dev launch fills in the repo's master token,
  // which this server does not accept — so the app lands on its sign-in
  // screen exactly as a packaged install does.)
  fs.writeFileSync(SETTINGS, `${JSON.stringify({
    serverUrl: SERVER, token: '', theme: THEME, fontSize: 15, sidebarOpen: true, activityOpen: false,
    sidebarWidth: 268, activityWidth: 330, layoutVersion: 1, lastConversationId: null, mode: 'chat',
    voiceNotch: false, devMode: false, window: { width: 1280, height: 820 },
  }, null, 2)}\n`);
}

function launch() {
  const logFd = fs.openSync(LOG, 'a');
  return spawn(ELECTRON, ['.', `--remote-debugging-port=${PORT}`], {
    cwd: DESKTOP_DIR,
    env: { ...process.env, CFFIXED_USER_HOME: HOME, AANYA_DESKTOP_QUIT_ON_CLOSE: '1' },
    stdio: ['ignore', logFd, logFd],
    detached: false,
  });
}

async function stop(child) {
  try { process.kill(child.pid, 'SIGKILL'); } catch { /* already gone */ }
  await sleep(600);
  try {
    require('child_process').execFileSync('pkill', ['-9', '-f', `node_modules/electron/dist/.*--remote-debugging-port=${PORT}`], { stdio: 'ignore' });
  } catch { /* nothing left */ }
  for (const name of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) {
    try { fs.rmSync(path.join(PROFILE, name), { force: true }); } catch { /* ignore */ }
  }
}

// ── in-page helpers ──────────────────────────────────────────────────────────

/** Record (not open) browser windows: the one seam, so a Connect click never pops a window here. */
function installRecorder() {
  const real = window.aanya;
  const rec = { opened: [] };
  window.__dfRec = rec;
  const bridge = { ...real, openExternal: (url) => { rec.opened.push(url); return Promise.resolve(); } };
  if (window.AanyaOnboarding) window.AanyaOnboarding._bridge = bridge;
  return Object.keys(bridge).length;
}

function visible(sel) {
  const el = document.querySelector(sel);
  if (!el || el.hidden) return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}

/** What the chat shows for the LAST exchange: answered?, the answer text, steps label, any error, ask cards. */
function lastExchange() {
  const ex = Array.from(document.querySelectorAll('#messages-inner .exchange')).pop();
  if (!ex) return null;
  const asst = ex.querySelector('.msg-assistant');
  const thoughts = asst && asst.querySelector('.thoughts');
  const ans = asst && asst.querySelector('.answer');
  const err = ex.querySelector('.error-bubble');
  const ask = Array.from(ex.querySelectorAll('.ask-card')).map((c) => c.innerText.trim().slice(0, 300));
  const live = !!(thoughts && thoughts.classList.contains('live'));
  const text = ans ? ans.innerText.trim() : '';
  const label = thoughts && thoughts.querySelector('.label') ? thoughts.querySelector('.label').innerText.trim() : '';
  const chips = Array.from(ex.querySelectorAll('.task-chip, .chip')).map((c) => c.innerText.trim()).filter(Boolean);
  return { live, text, label, error: err ? err.innerText.trim().slice(0, 300) : '', ask, chips, user: (ex.querySelector('.msg-user .bubble') || {}).innerText || '' };
}

// ── the walk ─────────────────────────────────────────────────────────────────

async function signIn(cdp, tag) {
  const t0 = Date.now();
  await waitUntil(cdp, visible, '#signin', { timeoutMs: 30000, label: 'sign-in screen' });
  const shown = await cdp.evaluate(() => ({
    title: (document.querySelector('.signin-title') || {}).innerText,
    offline: !document.querySelector('#signin-offline').hidden,
    offlineText: (document.querySelector('#signin-offline-text') || {}).innerText,
    createLabel: (document.querySelector('#signin-signup') || {}).innerText,
  }));
  report.steps.push({ step: `${tag}:signin-screen`, ...shown, afterMs: Date.now() - t0 });
  await screenshot(cdp, `${tag}-signin`);
  if (shown.offline) problem('sign-in screen shows an offline notice although the server is up', shown);

  // The wrong password first: a real person mistypes.
  await typeInto(cdp, '#signin-email', ACCOUNT.email);
  await typeInto(cdp, '#signin-password', 'definitely-not-it');
  await click(cdp, '#signin-submit');
  const err = await waitUntil(cdp, () => {
    const e = document.querySelector('#signin-error');
    return e && !e.hidden ? (document.querySelector('#signin-error-text') || {}).innerText : '';
  }, null, { timeoutMs: 15000, label: 'wrong-password error' }).catch(() => '');
  report.steps.push({ step: `${tag}:wrong-password`, error: err });
  if (!err) problem('a wrong password showed no error');
  await screenshot(cdp, `${tag}-signin-wrong-password`);

  await typeInto(cdp, '#signin-password', ACCOUNT.password);
  const t1 = Date.now();
  await click(cdp, '#signin-submit');
  await waitUntil(cdp, visible, '#app', { timeoutMs: 30000, label: 'the app after sign-in' });
  const who = await cdp.evaluate(() => ({
    name: (document.querySelector('#profile-chip [data-name]') || {}).innerText,
    sub: (document.querySelector('#profile-chip [data-sub]') || {}).innerText,
  }));
  report.steps.push({ step: `${tag}:signed-in`, ...who, ms: Date.now() - t1 });
  log(`signed in as ${who.name} (${who.sub}) in ${Date.now() - t1} ms`);
  if (!who.name || /aanya|you\b/i.test(String(who.name)) && !new RegExp(ACCOUNT.email.split('@')[0], 'i').test(who.name + who.sub)) {
    problem('profile chip does not show the signed-in person', who);
  }
}

async function setup(cdp) {
  const st = await waitUntil(cdp, () => {
    const o = window.AanyaOnboarding && window.AanyaOnboarding.getState && window.AanyaOnboarding.getState();
    return o && o.open ? o : null;
  }, null, { timeoutMs: 20000, label: 'first-run setup' }).catch(() => null);
  if (!st) { problem('first-run setup did not open for a new account'); return; }
  await cdp.evaluate(installRecorder);
  report.steps.push({ step: 'setup:opened', state: st });
  await screenshot(cdp, 'setup-1-welcome');

  await click(cdp, '#ob-next');
  await waitUntil(cdp, () => document.querySelector('#aanya-onboarding').getAttribute('data-step') === 'interests', null, { label: 'interests step' });
  for (const id of ['email', 'docs', 'routine']) await click(cdp, `.ob-tile[data-interest="${id}"]`);
  await screenshot(cdp, 'setup-2-interests');

  await click(cdp, '#ob-next');
  await waitUntil(cdp, () => document.querySelector('#aanya-onboarding').getAttribute('data-step') === 'apps', null, { label: 'apps step' });
  const t0 = Date.now();
  const apps = await waitUntil(cdp, () => {
    const rows = Array.from(document.querySelectorAll('.ob-app:not(.is-skel)'));
    const note = document.querySelector('.ob-pane .ob-note');
    if (rows.length) return rows.map((r) => ({ slug: r.dataset.slug, name: (r.querySelector('.ob-app-name') || {}).innerText, cat: (r.querySelector('.ob-app-cat') || {}).innerText, btn: (r.querySelector('.ob-app-btn') || {}).innerText, logo: !!(r.querySelector('img') && r.querySelector('img').complete && r.querySelector('img').naturalWidth) }));
    if (note) return { note: note.innerText };
    return null;
  }, null, { timeoutMs: 30000, label: 'the app list' }).catch((e) => ({ error: String(e) }));
  report.steps.push({ step: 'setup:apps', ms: Date.now() - t0, apps });
  if (!Array.isArray(apps)) problem('the apps step did not list apps', apps);
  else {
    log(`apps: ${apps.map((a) => a.name).join(', ')} (${Date.now() - t0} ms)`);
    const nologo = apps.filter((a) => !a.logo).map((a) => a.name);
    await sleep(1500);
    const stillNoLogo = await cdp.evaluate(() => Array.from(document.querySelectorAll('.ob-app:not(.is-skel)')).filter((r) => !(r.querySelector('img') && r.querySelector('img').naturalWidth)).map((r) => r.dataset.slug));
    if (stillNoLogo.length) report.steps.push({ step: 'setup:apps-without-logo', slugs: stillNoLogo, initial: nologo });
  }
  await screenshot(cdp, 'setup-3-apps');

  if (Array.isArray(apps) && apps.length) {
    const first = apps[0].slug;
    const t1 = Date.now();
    await click(cdp, `.ob-app[data-slug="${first}"] .ob-app-btn[data-act="connect"]`);
    const state = await waitUntil(cdp, (slug) => {
      const row = document.querySelector(`.ob-app[data-slug="${slug}"]`);
      const wait = row && row.querySelector('.ob-app-wait');
      const note = row && row.querySelector('.ob-app-note');
      const opened = (window.__dfRec && window.__dfRec.opened) || [];
      if (wait && /Waiting/.test(wait.innerText)) return { waiting: true, note: note ? note.innerText : '', opened: opened.length, openedHost: opened[0] ? new URL(opened[0]).host : '' };
      if (note && /didn’t go through|didn't go through/.test(note.innerText)) return { failed: true, note: note.innerText };
      return null;
    }, first, { timeoutMs: 30000, label: 'connect to start' }).catch((e) => ({ error: String(e) }));
    report.steps.push({ step: 'setup:connect', slug: first, ms: Date.now() - t1, ...state });
    if (!state.waiting) problem(`Connect on ${first} did not reach "Waiting for you"`, state);
    else log(`connect ${first}: sign-in link opened at ${state.openedHost} in ${Date.now() - t1} ms`);
    await screenshot(cdp, 'setup-3-apps-connecting');
    await click(cdp, `.ob-app[data-slug="${first}"] .ob-app-cancel`);
    await sleep(400);
  }

  await click(cdp, '#ob-next');
  await waitUntil(cdp, () => document.querySelector('#aanya-onboarding').getAttribute('data-step') === 'access', null, { label: 'access step' });
  await sleep(800);
  const perms = await cdp.evaluate(() => Array.from(document.querySelectorAll('.ob-pill')).map((p) => p.innerText.trim()));
  report.steps.push({ step: 'setup:access', pills: perms });
  await screenshot(cdp, 'setup-4-access');

  await click(cdp, '#ob-next');
  await waitUntil(cdp, () => document.querySelector('#aanya-onboarding').getAttribute('data-step') === 'how', null, { label: 'how step' });
  await screenshot(cdp, 'setup-5-how');

  await click(cdp, '#ob-next');
  await waitUntil(cdp, () => document.querySelector('#aanya-onboarding').getAttribute('data-step') === 'done', null, { label: 'done step' });
  const done = await cdp.evaluate(() => ({
    title: (document.querySelector('#ob-title') || {}).innerText,
    prompts: Array.from(document.querySelectorAll('.ob-prompt')).map((p) => p.dataset.text),
    recap: (document.querySelector('.ob-recap, .ob-pill') || {}).innerText,
  }));
  report.steps.push({ step: 'setup:done', ...done });
  await screenshot(cdp, 'setup-6-done');

  // Click the first starter prompt: the composer fills, nothing is sent.
  await click(cdp, '.ob-prompt');
  const prefilled = await waitUntil(cdp, () => {
    const o = window.AanyaOnboarding.getState();
    const v = document.querySelector('#composer-input').value;
    return !o.open && v ? v : null;
  }, null, { timeoutMs: 10000, label: 'the prompt in the composer' }).catch(() => '');
  const inert = await cdp.evaluate(() => document.querySelector('#app').hasAttribute('inert'));
  report.steps.push({ step: 'setup:prompt-prefilled', text: prefilled, appInert: inert });
  if (!prefilled) problem('clicking a starter prompt did not fill the composer');
  if (inert) problem('#app stayed inert after setup closed');
  await screenshot(cdp, 'setup-7-prompt-ready');
  // The memory the setup wrote (sent as the overlay closes — give it a moment).
  let mem = null;
  for (let i = 0; i < 10; i += 1) {
    mem = await cdp.evaluate(async () => {
      const r = await window.aanya.apiRequest({ method: 'GET', path: '/memory/items?section=about' });
      return r && r.data ? (r.data.items || []).map((i) => i.text || i.content).slice(0, 5) : r;
    }).catch((e) => String(e));
    if (Array.isArray(mem) && mem.some((t) => /help with/i.test(String(t)))) break;
    await sleep(500);
  }
  report.steps.push({ step: 'setup:memory-written', items: mem });
  if (!Array.isArray(mem) || !mem.some((t) => /help with/i.test(String(t)))) problem('the "what you need" answer is not in memory', { mem });
  return prefilled;
}

async function askInChat(cdp, text, { newChat = true, name = 'ask', prefilled = false } = {}) {
  if (!prefilled) {
    if (newChat) await cdp.evaluate((t) => window.AanyaChat.startWith(t), text);
    else {
      await typeInto(cdp, '#composer-input', text);
    }
  }
  await cdp.evaluate(() => { document.querySelector('#composer-input').focus(); return true; });
  const t0 = Date.now();
  await pressEnter(cdp);
  const sent = await waitUntil(cdp, () => { const e = window.__df_last = (function () { const ex = Array.from(document.querySelectorAll('#messages-inner .exchange')).pop(); return ex ? ex.querySelector('.msg-user .bubble') : null; }()); return e ? e.innerText : null; }, null, { timeoutMs: 15000, label: 'the message to appear' }).catch(() => null);
  if (!sent) { problem(`message was not sent: ${text}`); return null; }
  let firstStepAt = null;
  const final = await waitUntil(cdp, lastExchange, null, { timeoutMs: ANSWER_TIMEOUT_MS, every: 500, label: 'the answer' }).then(async () => {
    const deadline = Date.now() + ANSWER_TIMEOUT_MS;
    let last = null;
    while (Date.now() < deadline) {
      last = await cdp.evaluate(lastExchange);
      if (last && !firstStepAt && /step/.test(last.label || '')) firstStepAt = Date.now();
      if (last && !last.live && (last.text || last.error || last.ask.length)) return last;
      await sleep(600);
    }
    return { ...(last || {}), timedOut: true };
  });
  const ms = Date.now() - t0;
  const row = { name, request: text, ms, answer: final.text, label: final.label, error: final.error, ask: final.ask, chips: final.chips, timedOut: !!final.timedOut };
  report.replies.push(row);
  log(`${name}: ${ms} ms · ${final.label || ''} · ${(final.text || final.error || '(no text)').replace(/\s+/g, ' ').slice(0, 140)}`);
  if (final.timedOut) problem(`no answer within ${ANSWER_TIMEOUT_MS / 1000}s: ${text}`);
  if (final.error) problem(`error in chat for: ${text}`, { error: final.error });
  await screenshot(cdp, `chat-${name}`, 300);
  return row;
}

async function surfaces(cdp) {
  // Memory
  await cdp.evaluate(() => window.AanyaMemory.open());
  const mem = await waitUntil(cdp, () => {
    const s = document.querySelector('#aanya-memory');
    if (!s || s.hidden) return null;
    const items = Array.from(s.querySelectorAll('#mm-list .mm-card')).map((i) => i.innerText.trim().slice(0, 160));
    const empty = s.querySelector('#mm-list .mm-empty, #mm-list .empty');
    if (items.length || empty) return { items, empty: empty ? empty.innerText : '' };
    return null;
  }, null, { timeoutMs: 20000, label: 'the Memory screen' }).catch((e) => ({ error: String(e) }));
  report.steps.push({ step: 'surface:memory', ...mem });
  await screenshot(cdp, 'surface-memory');
  if (mem.error) problem('Memory screen did not render', mem);
  // the tabs
  const tabs = await cdp.evaluate(() => Array.from(document.querySelectorAll('#mm-tabs [role=tab], #mm-tabs button')).map((t) => t.innerText.trim()));
  report.steps.push({ step: 'surface:memory-tabs', tabs });
  await cdp.evaluate(() => window.AanyaMemory.close());

  // Connectors
  await cdp.evaluate(() => window.AanyaConnectors.open());
  const t0 = Date.now();
  const cx = await waitUntil(cdp, () => {
    const s = document.querySelector('#aanya-connectors');
    if (!s || s.hidden) return null;
    const cards = Array.from(s.querySelectorAll('[data-cx-app-card]')).slice(0, 12).map((c) => c.dataset.cxAppCard);
    return cards.length ? { cards, count: s.querySelectorAll('[data-cx-app-card]').length } : null;
  }, null, { timeoutMs: 30000, label: 'the Connectors list' }).catch((e) => ({ error: String(e) }));
  report.steps.push({ step: 'surface:connectors', ms: Date.now() - t0, ...cx });
  if (cx.error) problem('Connectors did not list apps', cx);
  await screenshot(cdp, 'surface-connectors');
  const searchSel = await cdp.evaluate(() => { const i = document.querySelector('#aanya-connectors input[type=search], #aanya-connectors input'); return i ? '#' + i.id : null; });
  if (searchSel && searchSel !== '#') {
    await typeInto(cdp, searchSel, 'gmail');
    const found = await waitUntil(cdp, () => {
      const names = Array.from(document.querySelectorAll('#aanya-connectors [data-cx-app-card]')).map((c) => c.dataset.cxAppCard);
      return names.length && names.length <= 12 && names.some((n) => /gmail/.test(n)) ? names : null;
    }, null, { timeoutMs: 15000, label: 'the search result' }).catch(() => null);
    report.steps.push({ step: 'surface:connectors-search', query: 'gmail', found });
    if (!found) problem('searching Connectors for gmail did not narrow to Gmail');
    await screenshot(cdp, 'surface-connectors-search');
  }
  await cdp.evaluate(() => window.AanyaConnectors.close());

  // Monitors
  await cdp.evaluate(() => window.AanyaMonitors.open());
  await sleep(1500);
  const mon = await cdp.evaluate(() => { const s = document.querySelector('#aanya-monitors'); return s && !s.hidden ? { text: s.innerText.trim().slice(0, 400) } : null; });
  report.steps.push({ step: 'surface:monitors', ...(mon || { error: 'not shown' }) });
  if (!mon) problem('Monitors surface did not show');
  await screenshot(cdp, 'surface-monitors');
  await cdp.evaluate(() => window.AanyaMonitors.close());

  // Teach aanya
  await cdp.evaluate(() => window.AanyaLearn.open());
  await sleep(1200);
  const learn = await cdp.evaluate(() => { const s = document.querySelector('#aanya-learn'); return s && !s.hidden ? { text: s.innerText.trim().slice(0, 400) } : null; });
  report.steps.push({ step: 'surface:learn', ...(learn || { error: 'not shown' }) });
  if (!learn) problem('Teach aanya surface did not show');
  await screenshot(cdp, 'surface-teach');
  await cdp.evaluate(() => window.AanyaLearn.close());

  // Settings
  await click(cdp, '#btn-settings');
  await sleep(600);
  const set = await cdp.evaluate(() => ({
    account: (document.querySelector('#set-account-line') || {}).innerText,
    device: (document.querySelector('#set-device-line') || {}).innerText,
    deviceHidden: document.querySelector('#set-device-line').hidden,
    voiceHint: (document.querySelector('#set-voice-notch-hint') || {}).innerText,
    whatsapp: !document.querySelector('#set-whatsapp').hidden,
  }));
  report.steps.push({ step: 'surface:settings', ...set });
  await screenshot(cdp, 'surface-settings');
  await click(cdp, '#set-cancel');
  // Device link status as main reports it.
  const dev = await cdp.evaluate(async () => { const s = await window.aanya.deviceStatus(); return s; }).catch((e) => ({ error: String(e) }));
  report.steps.push({ step: 'device-link', ...(dev || {}) });
  if (!dev || dev.phase !== 'connected') problem('device link is not connected after sign-in', dev);
}

async function signOutAndBack(cdp) {
  await click(cdp, '#btn-settings');
  await sleep(400);
  await click(cdp, '#set-signout');
  await waitUntil(cdp, visible, '#signin', { timeoutMs: 20000, label: 'sign-in screen after sign-out' });
  await screenshot(cdp, 'again-signed-out');
  await typeInto(cdp, '#signin-email', ACCOUNT.email);
  await typeInto(cdp, '#signin-password', ACCOUNT.password);
  await click(cdp, '#signin-submit');
  await waitUntil(cdp, visible, '#app', { timeoutMs: 30000, label: 'the app after the second sign-in' });
  await sleep(2500);
  const st = await cdp.evaluate(() => ({
    setupOpen: !!(window.AanyaOnboarding.getState() || {}).open,
    conversations: Array.from(document.querySelectorAll('#convo-list .convo-item .ci-title, #convo-list .convo-item')).map((c) => c.innerText.trim().slice(0, 60)),
    title: (document.querySelector('#chat-title') || {}).innerText,
  }));
  report.steps.push({ step: 'again:signed-in', ...st });
  if (st.setupOpen) problem('first-run setup opened AGAIN on the second sign-in');
  if (!st.conversations.length) problem('earlier conversations are gone after signing in again');
  await screenshot(cdp, 'again-back-in');
}

async function main() {
  prepareProfile();
  const child = launch();
  let cdp;
  try {
    const target = await waitForTarget();
    const ws = await connect(target.webSocketDebuggerUrl);
    cdp = makeCdp(ws);
    await cdp.send('Runtime.enable');
    await cdp.send('Page.enable');
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 820, deviceScaleFactor: 1, mobile: false });
    await sleep(1500);
    await cdp.evaluate(async (theme) => { await window.aanya.settingsSet({ theme }); document.documentElement.setAttribute('data-theme', theme); return theme; }, THEME).catch(() => {});

    if (ONLY.includes('signin')) await signIn(cdp, 'first');
    let prefilled = '';
    if (ONLY.includes('setup')) prefilled = await setup(cdp);
    if (ONLY.includes('chat')) {
      if (prefilled) await askInChat(cdp, prefilled, { name: 'starter-prompt', prefilled: true });
      await askInChat(cdp, 'hi! what can you actually do for me?', { name: 'what-can-you-do' });
      await askInChat(cdp, 'how many files are on my Desktop right now?', { name: 'files-on-desktop' });
      await askInChat(cdp, "remember that I'm a product designer at a small studio in Lagos", { name: 'remember' });
      await askInChat(cdp, 'what do you know about me so far?', { name: 'what-do-you-know', newChat: false });
      await askInChat(cdp, 'email sam@example.test and tell them the sample is ready', { name: 'email-without-gmail' });
      await askInChat(cdp, 'what time is it in Tokyo right now?', { name: 'tokyo-time' });
    }
    if (ONLY.includes('surfaces')) await surfaces(cdp);
    if (ONLY.includes('again')) await signOutAndBack(cdp);
  } catch (err) {
    problem(`harness stopped: ${err && err.message}`);
    try { await screenshot(cdp, 'failure', 100); } catch { /* ignore */ }
  } finally {
    // The app's own log lines worth a look.
    try {
      const tail = fs.readFileSync(LOG, 'utf8').split('\n').filter((l) => /error|warn|device-link|auth/i.test(l)).slice(-40);
      report.appLog = tail;
    } catch { /* ignore */ }
    report.finishedAt = new Date().toISOString();
    fs.mkdirSync(OUT, { recursive: true });
    const file = path.join(OUT, 'report.json');
    fs.writeFileSync(file, JSON.stringify(report, null, 2));
    log(`report -> ${path.relative(process.cwd(), file)}`);
    await stop(child);
    const left = require('child_process').spawnSync('pgrep', ['-f', `node_modules/electron/dist/.*--remote-debugging-port=${PORT}`]).stdout.toString().trim();
    log(`electron left: ${left ? left.split('\n').length : 0}`);
  }
  console.log(`\n${report.problems.length} problem(s)`);
  for (const p of report.problems) console.log(`  - ${p.msg}`);
}

main().catch((e) => { console.error(e); process.exit(1); });
