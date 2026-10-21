#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL dev app (electron .) over CDP on an ISOLATED profile and
 * walks first-run setup end to end — screenshots of every step, in light or
 * dark, wide and narrow — so the design is looked at, not imagined.
 *
 *   node scripts/verify-onboarding.js --home <dir> [--theme light|dark]
 *        [--out docs/screenshots] [--tag ob-light] [--port 9333]
 *
 * The server is never contacted: the harness installs a stand-in bridge
 * (AanyaOnboarding._bridge) that answers /connectors/apps with a canned
 * catalogue (real Composio logo URLs, so the logos render), returns a fake
 * sign-in link on connect (recorded, not opened), reports the app connected
 * after two polls, answers permissions with a scripted status, and records the
 * memory write and the final mark instead of sending them. Everything else —
 * the DOM, the step logic, the poller, the keyboard, the theme — is the real
 * renderer code path.
 *
 * CFFIXED_USER_HOME=<home> keeps Electron's userData inside <home>, so the real
 * profile is never touched.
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
const THEME = arg('theme', 'light');
const OUT = path.resolve(arg('out', path.join(DESKTOP_DIR, 'docs', 'screenshots')));
const TAG = arg('tag', `ob-${THEME}`);
const PORT = Number(arg('port', 9333));

if (!HOME) {
  console.error('usage: verify-onboarding.js --home <dir> [--theme light|dark]');
  process.exit(2);
}

// The real binary, not node_modules/.bin/electron: that is a shell wrapper,
// and killing it leaves the actual Electron process (and its helpers) alive,
// reparented to launchd.
const ELECTRON = require(path.join(DESKTOP_DIR, 'node_modules', 'electron'));
const PROFILE = path.join(HOME, 'Library', 'Application Support', 'aanya-dev');
const SETTINGS = path.join(PROFILE, 'settings.json');
const LOG = path.join(HOME, 'app.log');

const shots = [];
const report = { theme: THEME, home: HOME, steps: [] };

function log(msg) { console.log(`  ${msg}`); }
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

async function screenshot(cdp, name) {
  await sleep(420); // let the enter animation settle
  const res = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  shots.push(file);
  log(`shot -> ${path.relative(process.cwd(), file)}`);
  return file;
}

function prepareProfile() {
  fs.rmSync(PROFILE, { recursive: true, force: true });
  fs.mkdirSync(PROFILE, { recursive: true });
  fs.writeFileSync(SETTINGS, `${JSON.stringify({
    serverUrl: 'http://127.0.0.1:1', // nothing listens: the app must cope
    token: '',
    theme: THEME,
    fontSize: 15,
    sidebarOpen: true,
    activityOpen: false,
    sidebarWidth: 268,
    activityWidth: 330,
    layoutVersion: 1,
    lastConversationId: null,
    mode: 'chat',
    voiceNotch: false,
    devMode: false,
    window: { width: 1240, height: 800 },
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
  // Belt and braces: nothing from this harness may outlive it.
  try {
    require('child_process').execFileSync('pkill', ['-9', '-f', `node_modules/electron/dist/.*--remote-debugging-port=${PORT}`], { stdio: 'ignore' });
  } catch { /* nothing left to kill */ }
  for (const name of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) {
    try { fs.rmSync(path.join(PROFILE, name), { force: true }); } catch { /* ignore */ }
  }
}

/** Installed in the renderer: the stand-in bridge. Runs in the page. */
function installBridge() {
  const real = window.aanya;
  const rec = { opened: [], memory: [], marks: [], settings: [], polls: {} };
  const logo = (s) => `https://logos.composio.dev/api/${s}`;
  const app = (slug, name, category, status) => ({
    slug, name, logo: logo(slug), description: '', category, status: status || 'disconnected',
    connect: 'sign_in', accounts: status === 'connected' ? [{ id: 'a1', name: 'Personal', status: 'connected' }] : [], max_accounts: 10,
  });
  const catalog = [
    app('gmail', 'Gmail', 'email'), app('googlecalendar', 'Google Calendar', 'scheduling & booking'),
    app('notion', 'Notion', 'notes'), app('github', 'GitHub', 'developer tools'), app('slack', 'Slack', 'team chat'),
    app('googledrive', 'Google Drive', 'file management & storage'), app('outlook', 'Outlook', 'email'),
    app('linear', 'Linear', 'project management'), app('hubspot', 'HubSpot', 'crm'), app('jira', 'Jira', 'project management'),
    app('stripe', 'Stripe', 'payment processing'), app('googledocs', 'Google Docs', 'documents'),
    app('perplexityai', 'Perplexity AI', 'artificial intelligence'), app('youtube', 'YouTube', 'video & audio'),
  ];
  catalog[12].connect = 'api_key';
  const states = {};
  const view = (a) => ({ ...a, status: states[a.slug] || a.status, accounts: (states[a.slug] === 'connected') ? [{ id: 'new1', name: 'account 1', status: 'connected' }] : a.accounts });
  const bridge = {
    ...real,
    apiRequest: (p) => {
      const path = String(p && p.path || '');
      let m;
      if (p.method === 'GET' && /^\/connectors\/apps\?/.test(path)) {
        return new Promise((r) => setTimeout(() => r({ data: { configured: true, apps: catalog.map(view), next_cursor: null, total: catalog.length } }), 350));
      }
      if ((m = path.match(/^\/connectors\/apps\/([^/?]+)\/connect$/)) && p.method === 'POST') {
        rec.polls[m[1]] = 0;
        return Promise.resolve({ data: { slug: m[1], redirect_url: `https://connect.example.test/${m[1]}`, name: 'account 1', account_id: 'new1' } });
      }
      if ((m = path.match(/^\/connectors\/apps\/([^/?]+)$/)) && p.method === 'GET') {
        rec.polls[m[1]] = (rec.polls[m[1]] || 0) + 1;
        if (rec.polls[m[1]] >= 2) states[m[1]] = 'connected';
        const a = catalog.find((x) => x.slug === m[1]);
        return Promise.resolve({ data: view(a) });
      }
      if (path === '/memory/items' && p.method === 'POST') { rec.memory.push(p.body); return Promise.resolve({ data: { created: true, id: 1 } }); }
      return Promise.reject(new Error(`unexpected request ${p.method} ${path}`));
    },
    openExternal: (url) => { rec.opened.push(url); return Promise.resolve(); },
    openAanyaBrowser: () => { rec.opened.push('aanya-browser'); return Promise.resolve(); },
    permissionsGet: () => Promise.resolve({ platform: 'darwin', microphone: window.__obMic || 'not-determined', screen: 'denied' }),
    permissionsAskMic: () => { window.__obMic = 'granted'; return Promise.resolve({ granted: true, status: 'granted' }); },
    permissionsOpenSettings: (p) => { rec.opened.push(`settings:${p.pane}`); return Promise.resolve({ ok: true }); },
    settingsGet: () => Promise.resolve({ voiceNotch: false }),
    settingsSet: (patch) => { rec.settings.push(patch); return Promise.resolve({}); },
    onboardingMark: (p) => { rec.marks.push(p); return Promise.resolve({ ok: true }); },
    onboardingGet: (p) => Promise.resolve({ supported: true, show: true, reason: p && p.force ? 'requested' : 'new-user', userKey: 'user:test', interests: [] }),
  };
  window.AanyaOnboarding._bridge = bridge;
  window.__obRec = rec;
  return Object.keys(bridge).length;
}

function enterApp() {
  const signin = document.querySelector('#signin');
  const app = document.querySelector('#app');
  if (signin) signin.hidden = true;
  if (app) app.hidden = false;
  return { theme: document.documentElement.dataset.theme, hasSetup: !!window.AanyaOnboarding };
}

async function main() {
  prepareProfile();
  const child = launch();
  const target = await waitForTarget();
  const ws = await connect(target.webSocketDebuggerUrl);
  const cdp = makeCdp(ws);
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  await cdp.send('Page.reload', {});
  await sleep(1800);
  // The theme, through the app's own settings call (a dev launch re-resolves
  // the stored theme; the packaged-app harness proves a stored dark survives).
  await cdp.evaluate(async (theme) => {
    await window.aanya.settingsSet({ theme });
    document.documentElement.setAttribute('data-theme', theme);
    return theme;
  }, THEME);
  await sleep(300);

  try {
    // What main really decides for a signed-out window: nobody to set up.
    report.realDecision = await cdp.evaluate(() => window.aanya.onboardingGet({}));
    log(`main's real decision while signed out: show=${report.realDecision.show} reason=${report.realDecision.reason}`);
    report.realPermissions = await cdp.evaluate(() => window.aanya.permissionsGet());
    log(`real permissions on this Mac: mic=${report.realPermissions.microphone} screen=${report.realPermissions.screen}`);

    report.view = await cdp.evaluate(enterApp);
    report.bridgeKeys = await cdp.evaluate(installBridge);

    // 1. welcome (boot path, through the stand-in get)
    report.booted = await cdp.evaluate(() => window.AanyaOnboarding.boot({ user: { display_name: 'Leo Carter', email: 'leo@example.com' } }));
    const s1 = await cdp.evaluate(() => window.AanyaOnboarding.getState());
    report.steps.push(s1);
    log(`boot -> open=${s1.open} step=${s1.stepId}`);
    report.appInert = await cdp.evaluate(() => document.getElementById('app').inert === true);
    await screenshot(cdp, `${TAG}-1-welcome`);

    // 2. interests: pick two by clicking the real tiles
    await cdp.evaluate(() => window.AanyaOnboarding.next());
    await sleep(300);
    await cdp.evaluate(() => { document.querySelector('.ob-tile[data-interest="code"]').click(); document.querySelector('.ob-tile[data-interest="email"]').click(); });
    const s2 = await cdp.evaluate(() => window.AanyaOnboarding.getState());
    report.steps.push(s2);
    log(`interests picked: ${s2.interests.join(', ')}`);
    await screenshot(cdp, `${TAG}-2-interests`);

    // narrow layout, same step
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 720, height: 700, deviceScaleFactor: 0, mobile: false });
    await sleep(300);
    await screenshot(cdp, `${TAG}-2-interests-narrow`);
    await cdp.send('Emulation.clearDeviceMetricsOverride');
    await sleep(200);

    // 3. apps: ranked by the picks, logos from Composio, connect one
    await cdp.evaluate(() => window.AanyaOnboarding.next());
    await sleep(900);
    const s3 = await cdp.evaluate(() => window.AanyaOnboarding.getState());
    report.steps.push(s3);
    log(`apps shown: ${s3.apps.map((a) => a.slug).join(', ')} (loaded=${s3.appsLoaded} error=${s3.appsError})`);
    await screenshot(cdp, `${TAG}-3-apps`);
    await cdp.evaluate(() => document.querySelector('.ob-app[data-slug="github"] [data-act="connect"]').click());
    await sleep(500);
    const waiting = await cdp.evaluate(() => ({
      state: window.AanyaOnboarding.getState().apps.find((a) => a.slug === 'github'),
      opened: window.__obRec.opened.slice(),
      rowText: document.querySelector('.ob-app[data-slug="github"]').textContent.replace(/\s+/g, ' ').trim(),
    }));
    report.connectWaiting = waiting;
    log(`connect github -> phase=${waiting.state.phase} opened=${waiting.opened.join(',')}`);
    await screenshot(cdp, `${TAG}-3-apps-waiting`);
    await sleep(6800); // two polls at 3 s
    const done = await cdp.evaluate(() => ({
      state: window.AanyaOnboarding.getState().apps.find((a) => a.slug === 'github'),
      polls: window.__obRec.polls,
      kicker: document.querySelector('.ob-kicker').textContent,
    }));
    report.connectDone = done;
    log(`after polls -> status=${done.state.status} phase=${done.state.phase} kicker="${done.kicker}"`);
    await screenshot(cdp, `${TAG}-3-apps-connected`);

    // 4. access: ask for the mic, turn voice on
    await cdp.evaluate(() => window.AanyaOnboarding.next());
    await sleep(500);
    await screenshot(cdp, `${TAG}-4-access`);
    await cdp.evaluate(() => document.querySelector('[data-act="ask-mic"]').click());
    await sleep(400);
    await cdp.evaluate(() => { const cb = document.querySelector('#ob-voice'); cb.checked = true; cb.dispatchEvent(new Event('change', { bubbles: true })); });
    await sleep(400);
    const s4 = await cdp.evaluate(() => ({ state: window.AanyaOnboarding.getState(), settings: window.__obRec.settings, pills: [...document.querySelectorAll('.ob-pill')].map((p) => p.textContent.trim()) }));
    report.steps.push(s4.state);
    report.access = { settings: s4.settings, pills: s4.pills };
    log(`access -> mic=${s4.state.perms.microphone} voiceOn=${s4.state.voiceOn} settingsSet=${JSON.stringify(s4.settings)} pills=${s4.pills.join(' | ')}`);
    await screenshot(cdp, `${TAG}-4-access-on`);

    // 5. how
    await cdp.evaluate(() => window.AanyaOnboarding.next());
    await sleep(500);
    report.steps.push(await cdp.evaluate(() => window.AanyaOnboarding.getState()));
    await screenshot(cdp, `${TAG}-5-how`);

    // 6. done: prompts reflect the picks + the connected app; one click starts a chat
    await cdp.evaluate(() => window.AanyaOnboarding.next());
    await sleep(500);
    const s6 = await cdp.evaluate(() => ({
      state: window.AanyaOnboarding.getState(),
      prompts: [...document.querySelectorAll('.ob-prompt')].map((b) => b.getAttribute('data-text')),
      summary: document.querySelector('.ob-summary').textContent,
      title: document.querySelector('#ob-title').textContent,
      nextLabel: document.querySelector('#ob-next').textContent,
    }));
    report.steps.push(s6.state);
    report.done = s6;
    log(`done -> "${s6.title}" / ${s6.summary} / prompts: ${s6.prompts.join(' | ')} / next="${s6.nextLabel}"`);
    await screenshot(cdp, `${TAG}-6-done`);

    await cdp.evaluate(() => document.querySelector('.ob-prompt').click());
    await sleep(600);
    report.afterPrompt = await cdp.evaluate(() => ({
      open: window.AanyaOnboarding.getState().open,
      rootHidden: document.getElementById('aanya-onboarding').hidden,
      appInert: document.getElementById('app').inert === true,
      composer: document.querySelector('#composer-input').value,
      marks: window.__obRec.marks,
      memory: window.__obRec.memory,
    }));
    log(`after prompt -> open=${report.afterPrompt.open} composer="${report.afterPrompt.composer}" marks=${JSON.stringify(report.afterPrompt.marks)} memory=${JSON.stringify(report.afterPrompt.memory)}`);
    await screenshot(cdp, `${TAG}-7-after`);

    // Replay from the menu path, then skip: a skipped mark, no second memory.
    report.replayed = await cdp.evaluate(() => window.AanyaOnboarding.replay({ user: { display_name: 'Leo Carter' } }));
    await sleep(300);
    await cdp.evaluate(() => window.AanyaOnboarding.skip());
    await sleep(200);
    report.afterSkip = await cdp.evaluate(() => ({ open: window.AanyaOnboarding.getState().open, marks: window.__obRec.marks, memory: window.__obRec.memory }));
    log(`replay+skip -> marks=${JSON.stringify(report.afterSkip.marks.map((m) => m.outcome))} memories=${report.afterSkip.memory.length}`);
  } finally {
    try { ws.close(); } catch { /* ignore */ }
    await stop(child);
  }

  report.screenshots = shots;
  const outFile = path.join(DESKTOP_DIR, 'docs', `verify-onboarding-${TAG}.json`);
  fs.mkdirSync(path.dirname(outFile), { recursive: true });
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 2)}\n`);
  console.log(`\nreport written to ${path.relative(process.cwd(), outFile)}`);
}

main().catch((err) => {
  console.error('FAILED:', err && err.message ? err.message : err);
  process.exit(1);
});
