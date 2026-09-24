#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL packaged app over CDP on an ISOLATED profile and reports what
 * the walkthrough actually does — no code reading, no second implementation.
 *
 *   node scripts/verify-walkthrough.js --app <aanya.app> --home <dir> \
 *        --phase fresh|first-versioned|update|same --theme light|dark \
 *        [--out docs/screenshots] [--tag wt-light] [--port 9333] [--relaunch]
 *
 * Phases (all of them launch the real app; the profile is what differs):
 *   fresh           empty profile                 -> nothing shown
 *   first-versioned profile exists, no version    -> shown (an install updating
 *                                                     into the first build that
 *                                                     knows about versions)
 *   update          ran 1.0.22, now 1.0.23        -> shown
 *   same            already saw 1.0.23            -> nothing
 *
 * With --relaunch it starts the app a second time in the same profile after the
 * first run (so skip/seen behaviour is proven across a real process restart)
 * and prints what the second launch decides.
 *
 * The env it launches with is CFFIXED_USER_HOME=<home>, which is what keeps
 * Electron's userData (and therefore the app's real profile) inside <home>
 * instead of ~/Library/Application Support/aanya.
 */

const { spawn } = require('child_process');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const DESKTOP_DIR = path.join(__dirname, '..');

function arg(name, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  if (i === -1) return fallback;
  const v = process.argv[i + 1];
  return v === undefined || v.startsWith('--') ? true : v;
}
function has(name) {
  return process.argv.includes(`--${name}`);
}

// Absolute: a relative CFFIXED_USER_HOME would be resolved against the app's
// own cwd and the app would quietly fall back to the REAL profile — which is
// exactly the isolation this harness exists to guarantee.
const APP = arg('app') ? path.resolve(arg('app')) : null;
const HOME = arg('home') ? path.resolve(arg('home')) : null;
const PHASE = arg('phase', 'update');
const THEME = arg('theme', 'light');
const OUT = path.resolve(arg('out', path.join(DESKTOP_DIR, 'docs', 'screenshots')));
const TAG = arg('tag', `wt-${THEME}`);
const PORT = Number(arg('port', 9333));
const RELAUNCH = has('relaunch');

if (!APP || !HOME || APP === true || HOME === true) {
  console.error('usage: verify-walkthrough.js --app <aanya.app> --home <dir> --phase fresh|first-versioned|update|same [--theme light|dark] [--relaunch]');
  process.exit(2);
}

const BIN = path.join(APP, 'Contents', 'MacOS', 'aanya');
const PROFILE = path.join(HOME, 'Library', 'Application Support', 'aanya');
const SETTINGS = path.join(PROFILE, 'settings.json');
const STATE = path.join(PROFILE, 'walkthrough-state.json');
const LOG = path.join(HOME, 'app.log');

const shots = [];
const report = { phase: PHASE, theme: THEME, app: APP, home: HOME, launches: [] };

function log(msg) {
  console.log(`  ${msg}`);
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function getJson(url) {
  return new Promise((resolve, reject) => {
    http
      .get(url, (res) => {
        let body = '';
        res.on('data', (c) => { body += c; });
        res.on('end', () => {
          try { resolve(JSON.parse(body)); } catch (e) { reject(e); }
        });
      })
      .on('error', reject);
  });
}

async function waitForTarget(timeoutMs = 40000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const list = await getJson(`http://127.0.0.1:${PORT}/json/list`);
      const page = (list || []).find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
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
  const send = (method, params) =>
    new Promise((resolve, reject) => {
      id += 1;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params: params || {} }));
    });
  const evaluate = async (fn, argValue) => {
    const expression = `(${fn.toString()})(${JSON.stringify(argValue === undefined ? null : argValue)})`;
    const res = await send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res && res.exceptionDetails) {
      throw new Error(`renderer exception: ${JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails)}`);
    }
    return res && res.result ? res.result.value : undefined;
  };
  return { send, evaluate };
}

async function screenshot(cdp, name) {
  const res = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  shots.push(file);
  log(`shot -> ${path.relative(process.cwd(), file)}`);
  return file;
}

function prepareProfile() {
  fs.mkdirSync(PROFILE, { recursive: true });
  if (PHASE === 'fresh') {
    // A truly fresh download: no profile at all.
    fs.rmSync(PROFILE, { recursive: true, force: true });
    fs.mkdirSync(PROFILE, { recursive: true });
    return;
  }
  // An existing install: settings.json is there, which is exactly what makes
  // the app treat this profile as "was already here" rather than brand new.
  fs.writeFileSync(
    SETTINGS,
    `${JSON.stringify({
      serverUrl: 'https://api.doitaanya.com',
      token: '',
      theme: THEME,
      fontSize: 15,
      sidebarOpen: true,
      activityOpen: false,
      sidebarWidth: 260,
      lastConversationId: null,
      mode: 'chat',
      window: { width: 1280, height: 800 },
    }, null, 2)}\n`
  );
  if (PHASE === 'first-versioned') {
    fs.rmSync(STATE, { force: true });
  } else if (PHASE === 'update') {
    fs.writeFileSync(STATE, `${JSON.stringify({ schema: 1, previousVersion: '1.0.22', seen: {} }, null, 2)}\n`);
  } else if (PHASE === 'same') {
    fs.writeFileSync(
      STATE,
      `${JSON.stringify({ schema: 1, previousVersion: '1.0.23', seen: { '1.0.23': 'completed' } }, null, 2)}\n`
    );
  }
}

function launch() {
  const logFd = fs.openSync(LOG, 'a');
  const child = spawn(BIN, [`--remote-debugging-port=${PORT}`], {
    env: { ...process.env, CFFIXED_USER_HOME: HOME },
    stdio: ['ignore', logFd, logFd],
    detached: false,
  });
  return child;
}

async function stop(child) {
  try { process.kill(child.pid, 'SIGKILL'); } catch { /* already gone */ }
  await sleep(700);
  // A SIGKILLed Chromium can leave its singleton lock behind; clear it so the
  // next launch in this profile is not mistaken for a second instance.
  for (const name of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) {
    try { fs.rmSync(path.join(PROFILE, name), { force: true }); } catch { /* ignore */ }
  }
}

function readState() {
  try { return JSON.parse(fs.readFileSync(STATE, 'utf8')); } catch { return null; }
}

function appLogLines() {
  try {
    return fs
      .readFileSync(LOG, 'utf8')
      .split('\n')
      .filter((l) => l.includes('[walkthrough]'));
  } catch {
    return [];
  }
}

/** The app's own view switching, only needed because this harness never signs
    in: the walkthrough itself, the decision behind it and every step below are
    the real renderer code paths. */
async function enterApp(cdp) {
  return cdp.evaluate(() => {
    const signin = document.querySelector('#signin');
    const app = document.querySelector('#app');
    if (signin) signin.hidden = true;
    if (app) app.hidden = false;
    const theme = document.documentElement.dataset.theme;
    const hasTour = !!window.AanyaWalkthrough;
    return { theme, hasTour, appVisible: app ? !app.hidden : null };
  });
}

async function runPhaseOnce(cdp, label) {
  const out = { label };

  // 1. What main decided, before anything is drawn.
  out.decision = await cdp.evaluate(() => window.aanya.walkthroughGet({}));
  log(`${label}: decided show=${out.decision.show} reason=${out.decision.reason} previous=${out.decision.previousVersion} version=${out.decision.currentVersion}`);

  // 2. The app view (the tour is an app-view feature; this harness cannot sign
  //    in to production, so it switches views directly).
  out.view = await enterApp(cdp);
  log(`${label}: theme=${out.view.theme} appVisible=${out.view.appVisible}`);

  // 3. Boot the real controller and see what it draws.
  out.shown = await cdp.evaluate(() => window.AanyaWalkthrough.boot());
  out.state = await cdp.evaluate(() => window.AanyaWalkthrough.getState());
  log(`${label}: boot() drew a tour: ${out.shown} (step ${out.state.stepId})`);

  if (!out.shown) {
    await screenshot(cdp, `${TAG}-${label}-nothing`);
    return out;
  }

  // step 1
  await screenshot(cdp, `${TAG}-${label}-step1-welcome`);
  out.step1 = await cdp.evaluate(() => ({
    kicker: document.querySelector('#wt-kicker').textContent,
    title: document.querySelector('#wt-title').textContent,
    count: document.querySelector('#wt-count').textContent,
    ringHidden: document.querySelector('#wt-ring').hidden,
    skipVisible: document.querySelector('#wt-skip').offsetParent !== null,
  }));

  // step 2: the fabricated-demo step
  await cdp.evaluate(() => window.AanyaWalkthrough.next());
  await sleep(260);
  out.demo = await cdp.evaluate(() => ({
    step: window.AanyaWalkthrough.getState(),
    chipNames: [...document.querySelectorAll('#composer-attach-strip .stage-chip .stage-chip-name')].map((e) => e.textContent),
    chipSubs: [...document.querySelectorAll('#composer-attach-strip .stage-chip .stage-chip-sub')].map((e) => e.textContent),
    demoChips: document.querySelectorAll('#composer-attach-strip .stage-chip.demo').length,
    sendDisabled: document.querySelector('#btn-send').disabled,
    ring: (() => {
      const r = document.querySelector('#wt-ring').getBoundingClientRect();
      return { left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
    })(),
  }));
  log(`${label}: demo step staged ${out.demo.chipNames.join(', ')} (subs: ${out.demo.chipSubs.join(' / ')}) -> ${out.demo.demoChips} demo chips, send disabled: ${out.demo.sendDisabled}`);
  await screenshot(cdp, `${TAG}-${label}-step2-demo`);

  // a middle step (activity)
  await cdp.evaluate(() => window.AanyaWalkthrough.next());
  await cdp.evaluate(() => window.AanyaWalkthrough.next());
  await sleep(260);
  out.mid = await cdp.evaluate(() => window.AanyaWalkthrough.getState());
  await screenshot(cdp, `${TAG}-${label}-step4-mid`);
  log(`${label}: mid step ${out.mid.stepId} (${out.mid.index + 1}/${out.mid.total})`);

  // everything the demo staged must be gone the moment the step changes
  out.afterStepChange = await cdp.evaluate(() => ({
    stagedChips: document.querySelectorAll('#composer-attach-strip .stage-chip').length,
  }));
  log(`${label}: chips left in the composer after leaving the demo step: ${out.afterStepChange.stagedChips}`);

  // skip, at a step that is not the first and not the last
  await cdp.evaluate(() => window.AanyaWalkthrough.skip());
  await sleep(320);
  out.afterSkip = await cdp.evaluate(() => ({
    state: window.AanyaWalkthrough.getState(),
    rootHidden: document.querySelector('#wt-root').hidden,
    stagedChips: document.querySelectorAll('#composer-attach-strip .stage-chip').length,
    focused: document.activeElement ? document.activeElement.tagName : null,
  }));
  out.mark = await cdp.evaluate(() => window.aanya.walkthroughGet({}));
  log(`${label}: after skip -> open=${out.afterSkip.state.open} rootHidden=${out.afterSkip.rootHidden} chips=${out.afterSkip.stagedChips}`);
  await screenshot(cdp, `${TAG}-${label}-after-skip`);
  return out;
}

async function main() {
  prepareProfile();
  const child = launch();
  const target = await waitForTarget();
  const ws = await connect(target.webSocketDebuggerUrl);
  const cdp = makeCdp(ws);
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  await cdp.send('Page.reload', {}); // fresh renderer with the profile we just wrote
  await sleep(1500);

  try {
    const first = await runPhaseOnce(cdp, PHASE);
    report.launches.push(first);
    report.stateAfterFirstLaunch = readState();

    if (RELAUNCH) {
      await cdp.send('Page.reload', {});
      await sleep(400);
      await stop(child);
      ws.close();
      const child2 = launch();
      const target2 = await waitForTarget();
      const ws2 = await connect(target2.webSocketDebuggerUrl);
      const cdp2 = makeCdp(ws2);
      await cdp2.send('Runtime.enable');
      await cdp2.send('Page.enable');
      await sleep(1500);
      const second = await runPhaseOnce(cdp2, `${PHASE}-relaunch`);
      report.launches.push(second);
      report.stateAfterSecondLaunch = readState();
      await screenshot(cdp2, `${TAG}-${PHASE}-relaunch`);
      ws2.close();
      await stop(child2);
    } else {
      ws.close();
      await stop(child);
    }
  } catch (err) {
    try { ws.close(); } catch { /* ignore */ }
    await stop(child);
    throw err;
  }

  report.stateFile = readState();
  report.appLog = appLogLines();
  report.screenshots = shots;

  console.log('\n── report ──');
  console.log(JSON.stringify(report, null, 2));
  const outFile = path.join(DESKTOP_DIR, 'docs', `verify-walkthrough-${TAG}.json`);
  fs.mkdirSync(path.dirname(outFile), { recursive: true });
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 2)}\n`);
  console.log(`\nreport written to ${path.relative(process.cwd(), outFile)}`);
  process.exit(0);
}

main().catch((err) => {
  console.error('FAILED:', err && err.message ? err.message : err);
  process.exit(1);
});
