#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL Electron app over CDP on an ISOLATED profile and verifies the
 * two features end to end — nothing in the app is mocked:
 *
 *   1. attachments open in the right sidebar as tabs with real previews
 *   2. both sidebars drag-resize / collapse, and the widths + collapsed state
 *      survive a real app restart
 *
 * The app talks to a local stub aanya server (scripts/lib-verify.js) that serves
 * a real PNG, text/code/markdown files, a real PDF and a zip, so the actual
 * IPC -> HTTP -> base64 -> Blob path runs. Input is real (Input.dispatchMouseEvent
 * / dispatchKeyEvent); palette checks decode the PNG the browser actually painted.
 *
 *   node scripts/verify-sidebars-and-embeds.js [--out docs/screenshots]
 *        [--only light|dark] [--port 9341] [--stub-port 8799]
 *
 * ISOLATION: the app is launched with CFFIXED_USER_HOME=<absolute temp dir>
 * (main.js hard-sets userData, so --user-data-dir is NOT enough; a relative value
 * would resolve against the app's cwd and silently use the real profile). The
 * script proves it took effect (the app read the stub URL out of the temp
 * profile; the real profiles' settings.json are untouched) before trusting
 * anything. It only ever kills the exact pid it launched.
 */

const { execSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const OUT = path.resolve(arg('out', path.join(DESKTOP_DIR, 'docs', 'screenshots')));
const ONLY = arg('only', '');
const PORT = Number(arg('port', 9341));
const STUB_PORT = Number(arg('stub-port', 8799));
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;

const results = [];
const report = { version: PKG_VERSION, checks: [], palette: [], screenshots: [], notes: [] };

function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  report.checks.push({ name, ok, detail: detail === undefined ? undefined : String(detail) });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail !== undefined && !ok ? `  -> ${detail}` : ''}`);
  return ok;
}
const log = (m) => console.log(`  ${m}`);

// ── profile helpers ─────────────────────────────────────────────────────
function makeEnv() {
  // realpath: /var/folders is a symlink to /private/var on macOS.
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-verify-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile, settings: path.join(profile, 'settings.json') };
}

function readSettings(env) {
  try { return JSON.parse(fs.readFileSync(env.settings, 'utf8')); } catch { return {}; }
}

function writeSettings(env, patch, { replace = false } = {}) {
  const cur = replace ? {} : readSettings(env);
  fs.writeFileSync(env.settings, `${JSON.stringify({ ...cur, ...patch }, null, 2)}\n`);
}

function seedProfile(env, stub, theme, win) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  writeSettings(env, {
    serverUrl: stub.url, token: L.STUB_TOKEN, theme, fontSize: 15,
    sidebarOpen: true, activityOpen: false, lastConversationId: null, mode: 'chat',
    layoutVersion: 1, window: { width: win.width, height: win.height },
    // The Live tab is dev-mode gated (cccf523): the Clear-on-Live assertion below
    // clicks #tab-live, so this harness has to seed the flag that makes it exist.
    devMode: true,
  }, { replace: true });
  // Mark this version's walkthrough as already seen so its overlay can't sit on top of the UI.
  fs.writeFileSync(path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } })}\n`);
}

async function startApp(env) {
  const child = L.launchApp({ electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home: env.home, port: PORT, logFile: path.join(env.home, 'app.log') });
  const target = await L.waitForTarget(PORT);
  const ws = await L.connect(target.webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);
  const errors = [];
  cdp.on((m) => {
    if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 300));
  });
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  // A background window's layout can be throttled; make it behave as the focused, visible one.
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await cdp.send('Page.bringToFront');
  // First-paint probe: records the width of each sidebar the instant #app is shown
  // and every width change for a few seconds afterwards.
  await cdp.send('Page.addScriptToEvaluateOnNewDocument', {
    source: `(${function () {
      window.__paint = { shown: null, widths: [] };
      (function () {
        var snap = function () {
          var app = document.getElementById('app');
          var sb = document.getElementById('sidebar');
          var ac = document.getElementById('activity');
          if (!app || !sb || !ac) return null;
          return {
            sidebar: Math.round(sb.getBoundingClientRect().width),
            activity: Math.round(ac.getBoundingClientRect().width),
            cls: app.className,
          };
        };
        // Capture the FIRST state in which #app is visible. This used to be a
        // MutationObserver attached at DOMContentLoaded watching the `hidden`
        // attribute, but bootApp() reveals #app only after an awaited
        // authStatus() IPC, so on a warm restart that reveal can land before
        // DOMContentLoaded and the mutation was simply missed (`shown: null`,
        // which is what these first-paint assertions were reporting). Polling
        // per animation frame from document-start needs no documentElement and
        // cannot miss the transition, however early it happens.
        var done = false;
        var t0 = performance.now();
        var take = function () {
          if (done) return true;
          var app = document.getElementById('app');
          if (app && !app.hidden) {
            var st = snap();
            if (st) { window.__paint.shown = st; done = true; return true; }
          }
          if (performance.now() - t0 > 20000) { done = true; return true; }
          return false;
        };
        var tick = function () { if (!take()) requestAnimationFrame(tick); };
        var startWidths = function () {
          take();
          var sb = document.getElementById('sidebar');
          var ac = document.getElementById('activity');
          if (!sb || !ac) return;
          var t1 = performance.now();
          var ro = new ResizeObserver(function () {
            var app = document.getElementById('app');
            if (app && !app.hidden && performance.now() - t1 < 6000) window.__paint.widths.push(snap());
          });
          ro.observe(sb);
          ro.observe(ac);
        };
        requestAnimationFrame(tick);
        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startWidths);
        else startWidths();
      })();
    }})()`,
  });
  await cdp.send('Page.reload', { ignoreCache: true });
  const t0 = Date.now();
  while (Date.now() - t0 < 20000) {
    const ready = await cdp.evaluate(() => !!document.getElementById('app') && !document.getElementById('app').hidden && !!document.querySelector('.convo-item'));
    if (ready) break;
    await L.sleep(200);
  }
  return { child, ws, cdp, errors };
}

async function stopApp(env, app) {
  try { app.ws.close(); } catch { /* ignore */ }
  return L.quitApp(app.child, PORT, env.profile);
}

// ── page helpers ────────────────────────────────────────────────────────
function pageApi(cdp) {
  const ev = (fn, a) => cdp.evaluate(fn, a);
  const rect = (sel) => ev((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return { left: r.left, top: r.top, width: r.width, height: r.height, right: r.right, bottom: r.bottom };
  }, sel);
  const center = async (sel) => {
    const r = await rect(sel);
    if (!r || !r.width || !r.height) throw new Error(`no visible rect for ${sel}`);
    return { x: r.left + r.width / 2, y: r.top + r.height / 2, r };
  };
  const clickSel = async (sel) => {
    const c = await center(sel);
    await cdp.click(c.x, c.y);
    return c;
  };
  // Tabs overflow sideways by design; a user scrolls the strip (wheel / menu) before clicking one.
  const clickTab = async (key) => {
    await ev((k) => {
      const t = document.querySelector(`.ftab[data-key="${k}"]`);
      const strip = document.getElementById('files-strip');
      strip.scrollLeft = Math.max(0, t.offsetLeft - (strip.clientWidth - t.offsetWidth) / 2);
    }, key);
    await L.sleep(80);
    return clickSel(`.ftab[data-key="${key}"] .ftab-main`);
  };
  const waitFor = async (fn, a, ms = 6000) => {
    const t0 = Date.now();
    let last;
    while (Date.now() - t0 < ms) {
      last = await ev(fn, a);
      if (last) return last;
      await L.sleep(100);
    }
    return last;
  };
  return { ev, rect, center, clickSel, clickTab, waitFor };
}

/** A real page reload. (`location.reload()` evaluated over CDP does NOT reliably reload — measured.) */
async function reloadPage(cdp) {
  await cdp.send('Page.reload', { ignoreCache: true });
  await L.sleep(600);
  const t0 = Date.now();
  while (Date.now() - t0 < 20000) {
    const ready = await cdp.evaluate(() => !!document.getElementById('app') && !document.getElementById('app').hidden && !!document.querySelector('.convo-item'));
    if (ready) break;
    await L.sleep(200);
  }
  await L.sleep(500);
}

async function shot(cdp, name, tag) {
  const dims = await cdp.evaluate(() => ({ w: innerWidth, h: innerHeight }));
  const res = await cdp.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: dims.w, height: dims.h, scale: 1 } });
  const buf = Buffer.from(res.data, 'base64');
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, buf);
  report.screenshots.push({ file: path.relative(DESKTOP_DIR, file), tag, size: `${dims.w}x${dims.h}` });
  log(`shot -> ${name}.png (${dims.w}x${dims.h} css px)`);
  const png = L.decodePng(buf);
  // The capture is in DEVICE pixels (2560 wide for a 1280 css-px window on a 2x display).
  // Sampling a css-px rect without this scale reads the wrong region of the image.
  png.dpr = png.width / dims.w;
  return png;
}

function sampleAndRecord(png, theme, label, rect, { inset = 0, mode = 'dominant' } = {}) {
  const r = { left: rect.left + inset, top: rect.top + inset, width: Math.max(1, rect.width - 2 * inset), height: Math.max(1, rect.height - 2 * inset) };
  const dpr = png.dpr || 1;
  const rgb = mode === 'point'
    ? L.pixel(png, Math.round((r.left + r.width / 2) * dpr), Math.round((r.top + r.height / 2) * dpr))
    : L.dominantColor(png, r, dpr);
  const warm = L.isWarm(rgb);
  report.palette.push({ theme, surface: label, rgb, warm, dpr, cssRect: { left: Math.round(r.left), top: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height) } });
  check(`palette ${theme}: ${label} rgb(${rgb.join(',')}) is warm (R>G>B)`, warm, rgb.join(','));
  return rgb;
}

// ── the scenarios ───────────────────────────────────────────────────────
const F = (id, conv) => `${id}::${conv}`;
const CHIP = (fileId) => `.attach-chip[data-file-id="${fileId}"]`;
const TAB = (key) => `.ftab[data-key="${key}"] .ftab-main`;

async function openConversation(P, id) {
  await P.clickSel(`.convo-item[data-id="${id}"]`);
  const ok = await P.waitFor((cid) => {
    const active = document.querySelector('.convo-item.active');
    return active && active.dataset.id === cid && document.querySelectorAll('.attach-chip').length > 0;
  }, id);
  await L.sleep(250);
  return ok;
}

async function scenarioEmbeds(env, stub, app, theme) {
  const { cdp } = app;
  const P = pageApi(cdp);
  const T = theme;
  const C1 = 'c-quarterly';

  // ── isolation proof ──
  const s0 = await P.ev(() => window.aanya.settingsGet());
  check(`[${T}] isolation: app read the stub URL out of the TEMP profile`, s0.serverUrl === stub.url, s0.serverUrl);
  check(`[${T}] isolation: temp profile settings.json is the one in use`, fs.existsSync(env.settings) && env.settings.startsWith(env.home));
  check(`[${T}] app booted with no renderer exceptions`, app.errors.length === 0, app.errors.join(' | '));

  // ── initial state ──
  await openConversation(P, C1);
  const chips = await P.ev(() => [...document.querySelectorAll('.attach-chip')].map((c) => c.dataset.fileId));
  check(`[${T}] conversation shows 9 attachment chips (user + assistant)`, chips.length === 9, chips.join(','));
  const init = await P.ev(() => ({
    collapsed: document.getElementById('app').classList.contains('activity-collapsed'),
    countHidden: document.getElementById('tab-files-count').hidden,
  }));
  check(`[${T}] right sidebar starts collapsed, no Opened count`, init.collapsed && init.countHidden);

  // ── open an image: sidebar auto-opens, Opened tab active, real image ──
  await P.clickSel(CHIP('f-chart'));
  const img = await P.waitFor(() => {
    const i = document.querySelector('.fv-img');
    return i && i.complete && i.naturalWidth > 0 ? { w: i.naturalWidth, h: i.naturalHeight, src: i.src.slice(0, 5) } : null;
  });
  check(`[${T}] image renders from a real fetched PNG (${img && img.w}x${img && img.h})`, img && img.w === 640 && img.h === 400 && img.src === 'blob:');
  await L.sleep(450);
  const st1 = await P.ev(async () => ({
    settings: await window.aanya.settingsGet(),
    collapsed: document.getElementById('app').classList.contains('activity-collapsed'),
    activeTab: document.querySelector('#tab-files').classList.contains('active'),
    filesVisible: !document.getElementById('activity-files').hidden,
    clearVisibility: getComputedStyle(document.getElementById('btn-clear-live')).visibility,
    count: document.getElementById('tab-files-count').textContent,
    meta: document.querySelector('.fv-sub').textContent,
    origin: document.querySelector('.fv-origin').textContent,
    name: document.querySelector('.fv-name').textContent,
  }));
  check(`[${T}] opening while collapsed auto-opens the sidebar (setting persisted)`, st1.settings.activityOpen === true && !st1.collapsed);
  check(`[${T}] switches to the Opened tab and shows the panel`, st1.activeTab && st1.filesVisible);
  check(`[${T}] header Clear is hidden on the Opened tab`, st1.clearVisibility === 'hidden', st1.clearVisibility);
  check(`[${T}] metadata: name, type, size, dimensions`, st1.name === 'chart.png' && /PNG image · 7\.9 KB · 640 × 400/.test(st1.meta), st1.meta);
  check(`[${T}] metadata: origin conversation + who + time`, /Quarterly report review/.test(st1.origin) && /attached by you/.test(st1.origin) && /\d{1,2}:\d{2}/.test(st1.origin), st1.origin);
  check(`[${T}] the fetch went through the real /files/:id path with the bearer token`, stub.log.some((l) => l.path === '/files/f-chart' && l.auth));

  // ── open the rest -> stacked tabs ──
  for (const id of ['f-notes', 'f-report', 'f-server', 'f-data', 'f-zip', 'f-heic', 'f-bin', 'f-log']) {
    await P.clickSel(CHIP(id));
    await L.sleep(120);
  }
  await P.waitFor(() => document.querySelectorAll('.ftab').length === 9);
  let tabs = await P.ev(() => document.querySelectorAll('.ftab').length);
  check(`[${T}] 9 attachments -> 9 stacked tabs`, tabs === 9, tabs);
  // Same attachment again reuses its tab.
  await P.clickSel(CHIP('f-chart'));
  await L.sleep(250);
  const re = await P.ev(() => ({
    n: document.querySelectorAll('.ftab').length,
    active: document.querySelector('.ftab.active').dataset.key,
    open: [...document.querySelectorAll('.attach-chip.is-open')].length,
  }));
  check(`[${T}] re-clicking an open attachment reuses its tab (no duplicate)`, re.n === 9 && re.active === F('f-chart', C1), JSON.stringify(re));
  check(`[${T}] open attachments are marked in the conversation`, re.open === 9, re.open);
  await shot(cdp, `sbx-01-tabs-image-${T}`, 'tabs + image preview');

  // ── text / code viewer ──
  await P.clickTab(F('f-server', C1));
  await L.sleep(250);
  const code = await P.ev(() => {
    const pre = document.querySelector('.fv-code');
    const view = document.querySelector('.fv-view');
    return { start: pre.textContent.slice(0, 30), ws: getComputedStyle(pre).whiteSpace, overflow: view.scrollWidth > view.clientWidth + 2, font: getComputedStyle(pre).fontFamily.slice(0, 12), meta: document.querySelector('.fv-sub').textContent };
  });
  check(`[${T}] code viewer shows the real file, monospace, nowrap by default`, code.start.startsWith('"""Tiny status server') && code.ws === 'pre' && code.overflow && /ui-monospace|SF Mono|Menlo/i.test(code.font), JSON.stringify(code));
  check(`[${T}] code metadata: language + size + line count`, /Python source · 1\.0 KB · \d+ lines/.test(code.meta), code.meta);
  await P.clickSel('.fv-btn[data-act="wrap"]');
  await L.sleep(200);
  const wrapped = await P.ev(() => {
    const pre = document.querySelector('.fv-code');
    const view = document.querySelector('.fv-view');
    return { ws: getComputedStyle(pre).whiteSpace, overflow: view.scrollWidth > view.clientWidth + 2, pressed: document.querySelector('.fv-btn[data-act="wrap"]').getAttribute('aria-pressed') };
  });
  check(`[${T}] wrap toggle: pre-wrap, no horizontal overflow, aria-pressed`, wrapped.ws === 'pre-wrap' && !wrapped.overflow && wrapped.pressed === 'true', JSON.stringify(wrapped));
  await P.ev(() => {
    window.__copied = null;
    const orig = navigator.clipboard.writeText.bind(navigator.clipboard);
    navigator.clipboard.writeText = (t) => { window.__copied = t; return orig(t).catch(() => {}); };
  });
  await P.clickSel('.fv-btn[data-act="copy"]');
  await L.sleep(250);
  const copied = await P.ev(() => ({ t: window.__copied, label: document.querySelector('.fv-btn[data-act="copy"] span').textContent }));
  check(`[${T}] copy puts the whole file on the clipboard and confirms`, copied.t && copied.t.startsWith('"""Tiny status server') && copied.t.includes('serve_forever') && copied.label === 'Copied', copied.label);
  await shot(cdp, `sbx-02-code-wrapped-${T}`, 'code viewer, wrap on');

  // ── markdown ──
  await P.clickTab(F('f-notes', C1));
  await L.sleep(250);
  const md = await P.ev(() => ({
    h1: !!document.querySelector('.fv-md h1'), table: !!document.querySelector('.fv-md table'), code: !!document.querySelector('.fv-md .md-code-wrap'),
    li: document.querySelectorAll('.fv-md li').length, seg: [...document.querySelectorAll('.fv-seg button')].map((b) => b.textContent),
  }));
  check(`[${T}] markdown renders (heading, list, table, code block) with Rendered/Source toggle`, md.h1 && md.table && md.code && md.li >= 3 && md.seg.join() === 'Rendered,Source', JSON.stringify(md));
  await shot(cdp, `sbx-03-markdown-rendered-${T}`, 'markdown rendered');
  await P.clickSel('.fv-seg button[data-mode="source"]');
  await L.sleep(200);
  const mdSrc = await P.ev(() => (document.querySelector('.fv-code') || {}).textContent || '');
  check(`[${T}] markdown Source view shows the raw text`, mdSrc.startsWith('# Q3 planning notes'), mdSrc.slice(0, 20));
  await P.clickSel('.fv-seg button[data-mode="rendered"]');

  // ── PDF and other types: a proper card, no dead end ──
  await P.clickTab(F('f-report', C1));
  await L.sleep(250);
  const pdf = await P.ev(() => ({
    title: (document.querySelector('.fv-card-title') || {}).textContent,
    text: (document.querySelector('.fv-card-text') || {}).textContent,
    actions: [...document.querySelectorAll('.fv-card-actions .fv-btn')].map((b) => b.textContent.trim()),
    embed: document.querySelectorAll('iframe, embed, object').length,
    meta: document.querySelector('.fv-sub').textContent,
  }));
  check(`[${T}] PDF is a document card with Open + Save as… (no iframe/embed/object anywhere)`, pdf.title === 'PDF document' && pdf.actions.join('|') === 'Save as…|Open in default app' && pdf.embed === 0, JSON.stringify(pdf));
  check(`[${T}] PDF card metadata shows type + size`, /PDF document · 851 B/.test(pdf.meta), pdf.meta);
  check(`[${T}] a card needs no download (no GET /files/f-report was made)`, !stub.log.some((l) => l.path === '/files/f-report'));
  await shot(cdp, `sbx-04-pdf-card-${T}`, 'PDF document card');
  await P.clickTab(F('f-zip', C1));
  await L.sleep(200);
  const zip = await P.ev(() => ({ actions: [...document.querySelectorAll('.fv-card-actions .fv-btn')].map((b) => b.textContent.trim()), title: document.querySelector('.fv-card-title').textContent }));
  check(`[${T}] zip: card with Save as… only (not openable externally)`, zip.title === 'ZIP archive' && zip.actions.join('|') === 'Save as…', JSON.stringify(zip));
  await P.clickTab(F('f-heic', C1));
  await L.sleep(200);
  const heic = await P.ev(() => ({ text: document.querySelector('.fv-card-text').textContent, actions: [...document.querySelectorAll('.fv-card-actions .fv-btn')].map((b) => b.textContent.trim()) }));
  check(`[${T}] unsupported image format is a card with an explanation`, /can’t be shown inline/.test(heic.text) && heic.actions.includes('Save as…'), JSON.stringify(heic));
  await P.clickTab(F('f-bin', C1));
  await L.sleep(200);
  const refusal = await P.ev(() => window.aanya.filesOpen({ fileId: 'f-bin', filename: 'model.bin' }));
  check(`[${T}] main refuses to open a non-allowlisted type externally (real files:open IPC)`, refusal && refusal.opened === false && refusal.reason === 'not-allowed', JSON.stringify(refusal));
  const traversal = await P.ev(() => window.aanya.filesOpen({ fileId: 'f-bin', filename: '../../../evil.sh' }));
  check(`[${T}] a path-traversal filename is neutralised (still refused)`, traversal && traversal.opened === false, JSON.stringify(traversal));

  // ── large text is truncated for display, complete for Copy ──
  await P.clickTab(F('f-log', C1));
  await L.sleep(400);
  const log2 = await P.ev(() => ({ note: (document.querySelector('.fv-note') || {}).textContent, shown: document.querySelector('.fv-code').textContent.length, meta: document.querySelector('.fv-sub').textContent }));
  check(`[${T}] 262 KB log: display truncated with an honest note`, /Showing the first 200,000 of/.test(log2.note) && log2.shown === 200000, JSON.stringify(log2));
  await P.clickSel('.fv-btn[data-act="copy"]');
  await L.sleep(200);
  const full = await P.ev(() => (window.__copied || '').length);
  check(`[${T}] …while Copy still copies the whole file (${full} chars)`, full > 250000, full);

  // ── jump back to the originating message (across conversations) ──
  await openConversation(P, 'c-design');
  await P.clickSel(CHIP('f-mock'));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await L.sleep(300);
  const mock = await P.ev(() => ({ origin: document.querySelector('.fv-origin-conv').textContent, n: document.querySelectorAll('.ftab').length }));
  check(`[${T}] item from a second conversation stacks alongside (origin: ${mock.origin})`, mock.origin === 'Design review thread' && mock.n === 10, JSON.stringify(mock));
  await P.clickTab(F('f-chart', C1));
  await L.sleep(250);
  await P.clickSel('.fv-jump');
  await L.sleep(500);
  const jump = await P.ev(() => {
    const chip = document.querySelector('.attach-chip[data-file-id="f-chart"]');
    const box = document.getElementById('messages').getBoundingClientRect();
    const r = chip ? chip.getBoundingClientRect() : null;
    return {
      title: document.getElementById('chat-title').textContent,
      active: (document.querySelector('.convo-item.active') || {}).dataset && document.querySelector('.convo-item.active').dataset.id,
      flash: chip ? chip.classList.contains('flash') : false,
      exFlash: chip ? !!chip.closest('.exchange').classList.contains('jump-flash') : false,
      inView: r ? r.top >= box.top - 1 && r.bottom <= box.bottom + 1 : false,
    };
  });
  check(`[${T}] "Go to message" switches conversation, scrolls the chip into view and flashes it`, jump.active === C1 && jump.title === 'Quarterly report review' && jump.flash && jump.exFlash && jump.inView, JSON.stringify(jump));
  await shot(cdp, `sbx-05-jump-to-message-${T}`, 'jumped back to the originating message');

  // ── many attachments: bounded, never wraps, always reachable ──
  await openConversation(P, 'c-many');
  for (let i = 1; i <= 14; i++) {
    await P.clickSel(CHIP(`f-small-${String(i).padStart(2, '0')}`));
    await L.sleep(90);
  }
  await L.sleep(500);
  const many = await P.ev(() => {
    const strip = document.getElementById('files-strip');
    const tabsEl = [...strip.querySelectorAll('.ftab')];
    const tops = new Set(tabsEl.map((t) => Math.round(t.getBoundingClientRect().top)));
    const a = strip.querySelector('.ftab.active').getBoundingClientRect();
    const s = strip.getBoundingClientRect();
    return {
      n: tabsEl.length, rows: tops.size, overflows: strip.scrollWidth > strip.clientWidth + 2, taller: strip.scrollHeight > strip.clientHeight + 1,
      activeInView: a.left >= s.left - 1 && a.right <= s.right + 1, fadeLeft: document.getElementById('files-strip-wrap').classList.contains('fade-l'),
      first: tabsEl[0].dataset.key,
    };
  });
  check(`[${T}] 24 opened items are capped at 12 tabs (LRU eviction)`, many.n === 12, many.n);
  check(`[${T}] the strip never wraps (one row, no vertical overflow) and scrolls sideways`, many.rows === 1 && many.overflows && !many.taller, JSON.stringify(many));
  check(`[${T}] the active (newest) tab is scrolled into view, with a left edge fade`, many.activeInView && many.fadeLeft, JSON.stringify(many));
  await P.clickSel('#files-list-btn');
  await L.sleep(250);
  const menu = await P.ev(() => ({ open: !document.getElementById('files-menu').hidden, items: document.querySelectorAll('.fmenu-item').length }));
  check(`[${T}] the all-items menu lists every open tab`, menu.open && menu.items === 12, JSON.stringify(menu));
  await shot(cdp, `sbx-06-many-tabs-menu-${T}`, '12 tabs, overflow menu open');
  await P.clickSel('.fmenu-row:first-child .fmenu-item');
  await L.sleep(400);
  const viaMenu = await P.ev(() => {
    const strip = document.getElementById('files-strip');
    const a = strip.querySelector('.ftab.active').getBoundingClientRect();
    const s = strip.getBoundingClientRect();
    return { menuClosed: document.getElementById('files-menu').hidden, key: strip.querySelector('.ftab.active').dataset.key === document.querySelector('.ftab').dataset.key, inView: a.left >= s.left - 1 && a.right <= s.right + 1 };
  });
  check(`[${T}] picking a far tab from the menu activates it and scrolls it into view`, viaMenu.menuClosed && viaMenu.key && viaMenu.inView, JSON.stringify(viaMenu));

  // ── closing ──
  const beforeClose = await P.ev(() => document.querySelectorAll('.ftab').length);
  const activeKey = await P.ev(() => document.querySelector('.ftab.active').dataset.key);
  await P.clickSel(`.ftab[data-key="${activeKey}"] .ftab-x`);
  await L.sleep(250);
  const afterX = await P.ev(() => ({ n: document.querySelectorAll('.ftab').length, hasActive: !!document.querySelector('.ftab.active'), gone: null }));
  check(`[${T}] × closes one tab and a neighbour takes over`, afterX.n === beforeClose - 1 && afterX.hasActive, JSON.stringify(afterX));
  const lastKey = await P.ev(() => document.querySelector('.ftab:last-child').dataset.key);
  await P.ev((k) => { const t = document.querySelector(`.ftab[data-key="${k}"]`); const st = document.getElementById('files-strip'); st.scrollLeft = t.offsetLeft; }, lastKey);
  await L.sleep(120);
  const mid = await P.center(`.ftab[data-key="${lastKey}"] .ftab-main`);
  await cdp.move(mid.x, mid.y);
  await cdp.mouse('mousePressed', mid.x, mid.y, { button: 'middle', buttons: 4 });
  await cdp.mouse('mouseReleased', mid.x, mid.y, { button: 'middle', buttons: 0 });
  await L.sleep(250);
  const afterMid = await P.ev(() => document.querySelectorAll('.ftab').length);
  check(`[${T}] middle-click closes a tab`, afterMid === beforeClose - 2, afterMid);
  // Clear applies to Live only.
  await P.clickSel('#tab-live');
  await L.sleep(150);
  const liveClear = await P.ev(() => getComputedStyle(document.getElementById('btn-clear-live')).visibility);
  check(`[${T}] header Clear is back on the Live tab`, liveClear === 'visible', liveClear);
  await P.clickSel('#btn-clear-live');
  await P.clickSel('#tab-files');
  await L.sleep(200);
  const keep = await P.ev(() => document.querySelectorAll('.ftab').length);
  check(`[${T}] Clear on Live leaves the opened tabs alone`, keep === afterMid, keep);
  await P.clickSel('#files-close-all');
  await L.sleep(250);
  const closed = await P.ev(() => ({ n: document.querySelectorAll('.ftab').length, barHidden: document.getElementById('files-bar').hidden, empty: !!document.querySelector('.files-empty'), badgeHidden: document.getElementById('tab-files-count').hidden, chips: document.querySelectorAll('.attach-chip.is-open').length }));
  check(`[${T}] Close all empties the panel, hides the count and clears the "open" cues`, closed.n === 0 && closed.barHidden && closed.empty && closed.badgeHidden && closed.chips === 0, JSON.stringify(closed));
}

async function scenarioPalette(env, stub, app, theme) {
  const { cdp } = app;
  const P = pageApi(cdp);
  const T = theme;
  await openConversation(P, 'c-quarterly');
  for (const id of ['f-chart', 'f-server', 'f-notes', 'f-report']) {
    await P.clickSel(CHIP(id));
    await L.sleep(200);
  }
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return document.querySelectorAll('.ftab').length === 4; });
  const C1 = 'c-quarterly';
  const surfaces = {};
  const grab = async (sel) => (await P.rect(sel));

  // image tab
  await P.clickTab(F('f-chart', C1));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await L.sleep(250);
  let png = await shot(cdp, `sbx-13-palette-image-${T}`, 'palette: image tab');
  const bar = await grab('#files-bar');
  sampleAndRecord(png, T, 'tab strip (.files-bar)', bar);
  sampleAndRecord(png, T, 'active item tab (.ftab.active)', await grab('.ftab.active'), { inset: 3 });
  sampleAndRecord(png, T, 'preview pane header (.fv-head)', await grab('.fv-head'), {});
  sampleAndRecord(png, T, 'origin row (.fv-origin)', await grab('.fv-origin'), { inset: 2 });
  const stage = await grab('.fv-stage');
  sampleAndRecord(png, T, 'image stage margin (.fv-stage corner)', { left: stage.left + 3, top: stage.top + 3, width: 6, height: 6 });
  sampleAndRecord(png, T, 'Go to message button (.fv-jump)', await grab('.fv-jump'), { inset: 3 });
  // an inactive tab, hovered
  const inactive = await P.center(`.ftab:not(.active) .ftab-main`);
  await cdp.move(inactive.x, inactive.y);
  await L.sleep(250);
  png = await shot(cdp, `sbx-14-palette-hover-tab-${T}`, 'palette: inactive tab hovered');
  const hovered = await grab('.ftab:not(.active)');
  sampleAndRecord(png, T, 'inactive item tab, hovered', hovered, { inset: 3 });
  // code viewer
  await P.clickTab(F('f-server', C1));
  await L.sleep(300);
  png = await shot(cdp, `sbx-15-palette-code-${T}`, 'palette: code tab');
  sampleAndRecord(png, T, 'code preview surface (.fv-view)', await grab('.fv-view'), {});
  // markdown
  await P.clickTab(F('f-notes', C1));
  await L.sleep(300);
  png = await shot(cdp, `sbx-16-palette-markdown-${T}`, 'palette: markdown tab');
  sampleAndRecord(png, T, 'markdown preview surface (.fv-view)', await grab('.fv-view'), {});
  // card
  await P.clickTab(F('f-report', C1));
  await L.sleep(300);
  png = await shot(cdp, `sbx-17-palette-card-${T}`, 'palette: document card');
  sampleAndRecord(png, T, 'document card surface (.fv-view)', await grab('.fv-view'), {});
  sampleAndRecord(png, T, 'document card icon tile (.fv-card-icon)', await grab('.fv-card-icon'), { inset: 4 });
  // resize handles: idle, hover, dragging (sample the 3px line's centre column)
  for (const [side, id] of [['left sidebar', 'resize-sidebar'], ['right sidebar', 'resize-activity']]) {
    const h = await grab(`#${id}`);
    const cx = h.left + 4.5;
    const line = { left: cx - 0.5, top: 300, width: 1, height: 200 };
    await cdp.move(700, 300); // well away from the handle
    await L.sleep(250);
    png = await shot(cdp, `sbx-18-palette-handle-idle-${side.split(' ')[0]}-${T}`, `palette: ${side} handle idle`);
    sampleAndRecord(png, T, `${side} resize handle, idle`, line);
    await cdp.move(cx, 400);
    await L.sleep(250);
    png = await shot(cdp, `sbx-18-palette-handle-hover-${side.split(' ')[0]}-${T}`, `palette: ${side} handle hovered`);
    sampleAndRecord(png, T, `${side} resize handle, hover`, line);
    await cdp.mouse('mousePressed', cx, 400);
    await L.sleep(250);
    png = await shot(cdp, `sbx-18-palette-handle-drag-${side.split(' ')[0]}-${T}`, `palette: ${side} handle dragging`);
    sampleAndRecord(png, T, `${side} resize handle, dragging`, line);
    await cdp.mouse('mouseReleased', cx, 400);
    await L.sleep(200);
  }
  void surfaces;
  await cdp.move(700, 300);
}

async function scenarioLayout(env, stub, app, theme) {
  const { cdp } = app;
  const P = pageApi(cdp);
  const T = theme;
  const widths = () => P.ev(async () => ({
    sidebar: Math.round(document.getElementById('sidebar').getBoundingClientRect().width),
    activity: Math.round(document.getElementById('activity').getBoundingClientRect().width),
    chat: Math.round(document.getElementById('chat').getBoundingClientRect().width),
    varS: document.getElementById('app').style.getPropertyValue('--sidebar-w'),
    varA: document.getElementById('app').style.getPropertyValue('--activity-w'),
    cls: document.getElementById('app').className,
    saved: await window.aanya.settingsGet(),
  }));
  const settle = () => L.sleep(450);

  // Start from a known state: both open, defaults.
  await P.ev(() => window.aanya.settingsSet({ sidebarOpen: true, activityOpen: true, sidebarWidth: 268, activityWidth: 330 }).then(() => window.aanya.settingsGet()));
  await reloadPage(cdp);
  await settle();
  let w = await widths();
  check(`[${T}] defaults match the stylesheet: sidebar ${w.sidebar}px / activity ${w.activity}px`, w.sidebar === 268 && w.activity === 330, JSON.stringify(w));
  const handles = await P.ev(() => ['resize-sidebar', 'resize-activity'].map((id) => {
    const h = document.getElementById(id);
    return { role: h.getAttribute('role'), orient: h.getAttribute('aria-orientation'), tab: h.tabIndex, cursor: getComputedStyle(h).cursor, label: !!h.getAttribute('aria-label'), now: h.getAttribute('aria-valuenow'), min: h.getAttribute('aria-valuemin'), max: h.getAttribute('aria-valuemax') };
  }));
  check(`[${T}] both handles are role=separator, vertical, focusable, col-resize, with aria values`, handles.every((h) => h.role === 'separator' && h.orient === 'vertical' && h.tab === 0 && h.cursor === 'col-resize' && h.label && h.now && h.min && h.max), JSON.stringify(handles));

  // ── real pointer drag: left sidebar ──
  const dragHandle = async (id, dx, { release = true, shotName } = {}) => {
    const h = await P.rect(`#${id}`);
    const x0 = h.left + h.width / 2;
    const y = 420;
    await cdp.move(x0, y);
    await cdp.mouse('mousePressed', x0, y);
    const steps = 8;
    for (let i = 1; i <= steps; i++) await cdp.mouse('mouseMoved', x0 + (dx * i) / steps, y);
    await L.sleep(120);
    if (shotName) await shot(cdp, shotName, 'mid-drag');
    const mid = await widths();
    if (release) await cdp.mouse('mouseReleased', x0 + dx, y);
    await L.sleep(400);
    return { mid, end: await widths() };
  };
  let d = await dragHandle('resize-sidebar', 80, { shotName: `sbx-07-drag-resize-${T}` });
  check(`[${T}] dragging the left handle +80px resizes the sidebar live (268 → ${d.mid.sidebar}) and on release (${d.end.sidebar})`, d.mid.sidebar === 348 && d.end.sidebar === 348, JSON.stringify([d.mid.sidebar, d.end.sidebar]));
  check(`[${T}] …and the width is persisted to settings.json (${d.end.saved.sidebarWidth})`, d.end.saved.sidebarWidth === 348 && readSettings(env).sidebarWidth === 348, `${d.end.saved.sidebarWidth}/${readSettings(env).sidebarWidth}`);
  check(`[${T}] chat column shrank by the same amount (${d.end.chat}px)`, d.end.sidebar + d.end.chat + d.end.activity === 1280);
  d = await dragHandle('resize-sidebar', 500);
  check(`[${T}] dragging far right clamps at the sidebar max (${d.end.sidebar} = 420)`, d.end.sidebar === 420, d.end.sidebar);
  d = await dragHandle('resize-sidebar', -600);
  check(`[${T}] dragging far left clamps at the sidebar min (${d.end.sidebar} = 220)`, d.end.sidebar === 220, d.end.sidebar);
  // ── right panel ──
  d = await dragHandle('resize-activity', -110);
  check(`[${T}] dragging the right handle LEFT grows the activity panel (330 → ${d.end.activity})`, d.end.activity === 440 && d.end.saved.activityWidth === 440, JSON.stringify([d.end.activity, d.end.saved.activityWidth]));
  d = await dragHandle('resize-activity', -800);
  check(`[${T}] activity panel clamps at its max (${d.end.activity} = 640) and leaves the chat ≥ 420 (${d.end.chat})`, d.end.activity <= 640 && d.end.chat >= 420, JSON.stringify(d.end));

  // ── keyboard ──
  await P.ev(() => window.aanya.settingsSet({ sidebarWidth: 268, activityWidth: 330 }));
  await reloadPage(cdp);
  await L.sleep(1800);
  await P.waitFor(() => !document.getElementById('app').hidden && !!document.querySelector('.convo-item'));
  await settle();
  await P.ev(() => document.getElementById('resize-sidebar').focus());
  await cdp.key('ArrowRight');
  await L.sleep(500);
  w = await widths();
  check(`[${T}] ArrowRight on the focused sidebar handle grows it 16px (→ ${w.sidebar}), aria-valuenow follows, persisted`, w.sidebar === 284 && w.saved.sidebarWidth === 284, JSON.stringify([w.sidebar, w.saved.sidebarWidth]));
  await cdp.key('ArrowLeft', { modifiers: 8 });
  await L.sleep(500);
  w = await widths();
  check(`[${T}] Shift+ArrowLeft shrinks it 48px (→ ${w.sidebar})`, w.sidebar === 236, w.sidebar);
  await cdp.key('Home');
  await L.sleep(500);
  w = await widths();
  check(`[${T}] Home → minimum (${w.sidebar})`, w.sidebar === 220, w.sidebar);
  await cdp.key('End');
  await L.sleep(500);
  w = await widths();
  check(`[${T}] End → maximum allowed (${w.sidebar})`, w.sidebar === 420 && w.chat >= 420, JSON.stringify(w));
  await P.ev(() => document.getElementById('resize-activity').focus());
  await cdp.key('ArrowLeft');
  await L.sleep(500);
  w = await widths();
  check(`[${T}] ArrowLeft on the RIGHT handle grows the activity panel (${w.activity})`, w.activity === 346 || w.activity > 330, w.activity);
  const aria = await P.ev(() => { const h = document.getElementById('resize-activity'); return h.getAttribute('aria-valuenow'); });
  check(`[${T}] aria-valuenow tracks the applied width (${aria})`, Number(aria) === w.activity, `${aria} vs ${w.activity}`);
  // double-click resets
  const hs = await P.rect('#resize-sidebar');
  const hx = hs.left + hs.width / 2;
  await cdp.move(hx, 420);
  await cdp.mouse('mousePressed', hx, 420, { clickCount: 1 });
  await cdp.mouse('mouseReleased', hx, 420, { clickCount: 1 });
  await cdp.mouse('mousePressed', hx, 420, { clickCount: 2 });
  await cdp.mouse('mouseReleased', hx, 420, { clickCount: 2 });
  await L.sleep(550);
  w = await widths();
  check(`[${T}] double-click resets the sidebar to its default (${w.sidebar} = 268)`, w.sidebar === 268 && w.saved.sidebarWidth === 268, JSON.stringify([w.sidebar, w.saved.sidebarWidth]));
  await P.ev(() => window.aanya.settingsSet({ activityWidth: 330 }));

  // ── collapse: left ──
  await reloadPage(cdp);
  await openConversation(P, 'c-quarterly');
  await P.clickSel(CHIP('f-chart'));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await settle();
  await P.clickSel('#btn-sidebar-collapse');
  await settle();
  w = await widths();
  const hidL = await P.ev(() => ({ handle: getComputedStyle(document.getElementById('resize-sidebar')).display, toggle: getComputedStyle(document.getElementById('btn-sidebar-toggle')).display }));
  check(`[${T}] the collapse button hides the left sidebar (width ${w.sidebar}px), class + setting persisted`, w.sidebar === 0 && /sidebar-collapsed/.test(w.cls) && w.saved.sidebarOpen === false && readSettings(env).sidebarOpen === false, JSON.stringify([w.sidebar, w.cls, w.saved.sidebarOpen]));
  check(`[${T}] its resize handle is disabled while collapsed, and the reopen button appears`, hidL.handle === 'none' && hidL.toggle !== 'none', JSON.stringify(hidL));
  check(`[${T}] chat grew into the freed space (${w.chat}px)`, w.chat >= 1280 - 330 - 5);
  await shot(cdp, `sbx-08-collapsed-left-${T}`, 'left sidebar collapsed');
  await P.clickSel('#btn-sidebar-toggle');
  await settle();
  w = await widths();
  check(`[${T}] reopening restores the remembered width (${w.sidebar}px)`, w.sidebar === 268, w.sidebar);
  // ── collapse: right ──
  await P.clickSel('#btn-activity');
  await settle();
  w = await widths();
  const hidR = await P.ev(() => getComputedStyle(document.getElementById('resize-activity')).display);
  check(`[${T}] the panel's collapse button hides the right sidebar (width ${w.activity}px), handle disabled, persisted`, w.activity === 0 && /activity-collapsed/.test(w.cls) && hidR === 'none' && w.saved.activityOpen === false, JSON.stringify([w.activity, hidR, w.saved.activityOpen]));
  await shot(cdp, `sbx-09-collapsed-right-${T}`, 'right sidebar collapsed');
  await P.clickSel('#btn-activity');
  await settle();
  w = await widths();
  const tabsLeft = await P.ev(() => document.querySelectorAll('.ftab').length);
  check(`[${T}] …and reopening it restores its width (${w.activity}px) with the open tab still there (${tabsLeft})`, w.activity === 330 && tabsLeft === 1, `${w.activity}px, ${tabsLeft} tabs`);
  // ONE right-panel control that never moves or changes face (matching the left
  // sidebar's single #btn-sidebar-toggle): the old in-panel #btn-activity-collapse
  // is gone, and the surviving #btn-activity is a direct child of #app carrying the
  // panel glyph, correctly mirrored, always visible.
  const rpanel = await P.ev(() => {
    const b = document.getElementById('btn-activity');
    const r = b.getBoundingClientRect();
    const svg = b.querySelector('svg');
    return {
      menuCount: document.querySelectorAll('.panel-collapse.right').length,
      oldGone: !document.getElementById('btn-activity-collapse'),
      parent: b.parentElement.id,
      x: r.left, y: r.top, w: r.width, h: r.height,
      display: getComputedStyle(b).display,
      mirror: getComputedStyle(svg).transform,
      paths: [...svg.querySelectorAll('path, rect')].map((q) => (q.tagName.toLowerCase() === 'rect' ? 'RECT' : q.getAttribute('d'))),
      // The zigzag that Harsh objected to. monitors.js keeps one of its own (a
      // different surface, not part of this change), so report both.
      zigzagMine: [...document.querySelectorAll('#app svg path')].filter((q) => q.getAttribute('d') === 'M4 14h3l2-5 3 10 2-7h4' && !q.closest('.mon-nav-item') && !q.closest('#aanya-mon-surface') && !q.closest('.mon-head')).length,
      zigzagOther: [...document.querySelectorAll('.mon-nav-item svg path, #aanya-mon-surface svg path')].filter((q) => q.getAttribute('d') === 'M4 14h3l2-5 3 10 2-7h4').length,
    };
  });
  check(`[${T}] ONE right-panel toggle: #btn-activity-collapse removed, no .panel-collapse.right left`, rpanel.menuCount === 0 && rpanel.oldGone, JSON.stringify(rpanel));
  check(`[${T}] it is a direct child of #app, so its slot is ${rpanel.x},${rpanel.y} in chat AND office mode`, rpanel.parent === 'app' && rpanel.display !== 'none', JSON.stringify(rpanel));
  const sameGlyph = await P.ev(() => {
    const sig = (el) => [...el.querySelectorAll('path, rect')].map((q) => q.tagName.toLowerCase() + ':' + (q.tagName.toLowerCase() === 'rect' ? 'divider' : q.getAttribute('d'))).sort().join('|');
    return { activity: sig(document.querySelector('#btn-activity svg')), sidebar: sig(document.querySelector('#btn-sidebar-toggle svg')) };
  });
  check(`[${T}] it carries the sidebar/panel glyph (mirrored), not an analytics zigzag`, rpanel.mirror.indexOf('matrix(-1') === 0 && sameGlyph.activity === sameGlyph.sidebar && /path:M9 4v16/.test(sameGlyph.activity), JSON.stringify([rpanel.paths, sameGlyph]));
  check(`[${T}] no analytics zigzag path left in the chrome this change owns (${rpanel.zigzagMine} hit(s))`, rpanel.zigzagMine === 0, rpanel.zigzagMine);
  const rpanelOpen = { x: rpanel.x, y: rpanel.y, w: rpanel.w, h: rpanel.h };
  await P.clickSel('#btn-activity');
  await settle();
  const rpanelShut = await P.ev(() => { const b = document.getElementById('btn-activity'); const r = b.getBoundingClientRect(); return { x: r.left, y: r.top, w: r.width, h: r.height, display: getComputedStyle(b).display }; });
  check(`[${T}] …and it does NOT move when the panel collapses (${rpanelOpen.x},${rpanelOpen.y} -> ${rpanelShut.x},${rpanelShut.y})`,
    rpanelShut.x === rpanelOpen.x && rpanelShut.y === rpanelOpen.y && rpanelShut.display !== 'none', JSON.stringify([rpanelOpen, rpanelShut]));
  await P.clickSel('#btn-activity');
  await settle();
  await P.clickSel('#btn-sidebar-collapse'); // both must not be needed together: collapse left again to test both-collapsed
  await P.clickSel('#btn-activity');
  await settle();
  w = await widths();
  check(`[${T}] both sidebars can be collapsed at once (chat = ${w.chat}px of 1280)`, w.sidebar === 0 && w.activity === 0 && w.chat === 1280, JSON.stringify(w));
  await P.clickSel('#btn-sidebar-toggle');
  await P.clickSel('#btn-activity');
  await settle();

  // ── window-size clamp (a real `resize` event, then restored) ──
  await P.ev(() => window.aanya.settingsSet({ sidebarWidth: 420, activityWidth: 640 }));
  await reloadPage(cdp);
  await settle();
  w = await widths();
  check(`[${T}] at 1280px with prefs 420 + 640: chat is held at ≥ 420 (sidebar ${w.sidebar}, activity ${w.activity}, chat ${w.chat})`, w.chat >= 420 && w.sidebar + w.activity + w.chat === 1280, JSON.stringify(w));
  const prefBefore = w.saved.sidebarWidth + '/' + w.saved.activityWidth;
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1000, height: 700, deviceScaleFactor: 1, mobile: false });
  await L.sleep(600);
  w = await widths();
  check(`[${T}] shrinking the window to 1000px re-clamps live (sidebar ${w.sidebar}, activity ${w.activity}, chat ${w.chat} ≥ 420)`, w.chat >= 420 && w.sidebar >= 220 && w.activity >= 280 && w.sidebar + w.activity + w.chat === 1000, JSON.stringify(w));
  check(`[${T}] …without overwriting the saved preference (${prefBefore} unchanged)`, `${w.saved.sidebarWidth}/${w.saved.activityWidth}` === prefBefore && readSettings(env).sidebarWidth === 420);
  await shot(cdp, `sbx-10-clamped-1000-${T}`, 'window shrunk to 1000px, both sidebars wide');
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 720, height: 600, deviceScaleFactor: 1, mobile: false });
  await L.sleep(600);
  w = await widths();
  check(`[${T}] at the 720px window minimum the sidebars sit at their minimums (${w.sidebar}/${w.activity}), chat ${w.chat}px`, w.sidebar === 220 && w.activity === 280, JSON.stringify(w));
  await cdp.send('Emulation.clearDeviceMetricsOverride');
  await L.sleep(600);
  w = await widths();
  check(`[${T}] growing back restores the preferred widths (sidebar ${w.sidebar}, activity ${w.activity})`, w.chat >= 420 && w.sidebar > 220 && w.activity > 280, JSON.stringify(w));
}

// ── restart phases ──────────────────────────────────────────────────────
async function phaseRestart(env, stub, theme) {
  const T = theme;
  // A: set a distinctive state through the real UI paths, then quit for real.
  writeSettings(env, { theme, sidebarOpen: true, activityOpen: true, sidebarWidth: 268, activityWidth: 330, window: { width: 1280, height: 800 } });
  let app = await startApp(env);
  let P = pageApi(app.cdp);
  const setup = async (dxL, dxR) => {
    const dragH = async (id, dx) => {
      const h = await P.rect(`#${id}`);
      const x0 = h.left + h.width / 2;
      await app.cdp.move(x0, 420);
      await app.cdp.mouse('mousePressed', x0, 420);
      for (let i = 1; i <= 6; i++) await app.cdp.mouse('mouseMoved', x0 + (dx * i) / 6, 420);
      await app.cdp.mouse('mouseReleased', x0 + dx, 420);
      await L.sleep(450);
    };
    await dragH('resize-sidebar', dxL);
    await dragH('resize-activity', dxR);
  };
  await setup(72, -140); // 268 -> 340, 330 -> 470
  await openConversation(P, 'c-quarterly');
  await P.clickSel(CHIP('f-chart'));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await L.sleep(400);
  const before = await P.ev(() => ({ s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width), a: Math.round(document.getElementById('activity').getBoundingClientRect().width) }));
  check(`[${T}] before restart: user set sidebar ${before.s}px / activity ${before.a}px`, before.s === 340 && before.a === 470, JSON.stringify(before));
  const how1 = await stopApp(env, app);
  check(`[${T}] the app quit for real (${how1})`, how1 === 'graceful' || how1 === 'killed');
  const onDisk = readSettings(env);
  check(`[${T}] settings.json on disk holds the widths + open state`, onDisk.sidebarWidth === 340 && onDisk.activityWidth === 470 && onDisk.sidebarOpen === true && onDisk.activityOpen === true, JSON.stringify(onDisk));

  // B: relaunch — restored, with no flash of the default width on first paint.
  app = await startApp(env);
  P = pageApi(app.cdp);
  await L.sleep(1200);
  let r = await P.ev(() => ({
    s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width), a: Math.round(document.getElementById('activity').getBoundingClientRect().width),
    cls: document.getElementById('app').className, paint: window.__paint,
  }));
  check(`[${T}] AFTER RESTART: sidebar ${r.s}px / activity ${r.a}px restored (340 / 470)`, r.s === 340 && r.a === 470, JSON.stringify(r));
  const shown = r.paint && r.paint.shown;
  const seen = new Set((r.paint ? r.paint.widths : []).map((x) => `${x.sidebar}/${x.activity}`));
  check(`[${T}] first paint already has the saved widths (${shown ? `${shown.sidebar}/${shown.activity}` : 'n/a'}), no default-width flash (widths seen: ${[...seen].join(', ')})`, shown && shown.sidebar === 340 && shown.activity === 470 && [...seen].every((k) => k === '340/470'), JSON.stringify(r.paint));
  await openConversation(P, 'c-quarterly');
  await shot(app.cdp, `sbx-11-restored-widths-${T}`, 'after a real restart: custom widths restored');
  // C: collapse the left one, change the right, restart again.
  await P.clickSel('#btn-sidebar-collapse');
  await L.sleep(450);
  const hR = await P.rect('#resize-activity');
  await app.cdp.move(hR.left + 4.5, 420);
  await app.cdp.mouse('mousePressed', hR.left + 4.5, 420);
  for (let i = 1; i <= 5; i++) await app.cdp.mouse('mouseMoved', hR.left + 4.5 + (70 * i) / 5, 420);
  await app.cdp.mouse('mouseReleased', hR.left + 4.5 + 70, 420);
  await L.sleep(450);
  await stopApp(env, app);
  const disk2 = readSettings(env);
  check(`[${T}] second state on disk: left collapsed, activity ${disk2.activityWidth}px`, disk2.sidebarOpen === false && disk2.activityWidth === 400 && disk2.sidebarWidth === 340, JSON.stringify(disk2));
  app = await startApp(env);
  P = pageApi(app.cdp);
  await L.sleep(1200);
  r = await P.ev(() => ({
    s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width), a: Math.round(document.getElementById('activity').getBoundingClientRect().width),
    cls: document.getElementById('app').className, handle: getComputedStyle(document.getElementById('resize-sidebar')).display, paint: window.__paint,
  }));
  check(`[${T}] AFTER RESTART #2: left sidebar still collapsed, activity ${r.a}px`, r.s === 0 && /sidebar-collapsed/.test(r.cls) && !/activity-collapsed/.test(r.cls) && r.a === 400 && r.handle === 'none', JSON.stringify(r));
  check(`[${T}] …collapsed from the very first paint (${r.paint && r.paint.shown && r.paint.shown.cls})`, r.paint && r.paint.shown && /sidebar-collapsed/.test(r.paint.shown.cls) && r.paint.shown.sidebar === 0, JSON.stringify(r.paint && r.paint.shown));
  await openConversation(P, 'c-quarterly').catch(() => {});
  await P.clickSel('#btn-sidebar-toggle');
  await L.sleep(450);
  const back = await P.ev(() => Math.round(document.getElementById('sidebar').getBoundingClientRect().width));
  check(`[${T}] expanding after the restart brings back the remembered sidebar width (${back}px)`, back === 340, back);
  await P.clickSel('#btn-sidebar-collapse');
  await L.sleep(450);
  await shot(app.cdp, `sbx-12-restored-collapsed-left-${T}`, 'after a real restart: left collapsed, right 400px');
  await stopApp(env, app);
}

async function phaseNarrow(env, stub, theme) {
  const T = theme;
  writeSettings(env, { theme, sidebarOpen: true, activityOpen: true, sidebarWidth: 420, activityWidth: 640, window: { width: 1000, height: 700 } });
  const app = await startApp(env);
  const P = pageApi(app.cdp);
  await L.sleep(1000);
  await openConversation(P, 'c-quarterly');
  for (const id of ['f-chart', 'f-server', 'f-notes', 'f-report']) {
    await P.clickSel(CHIP(id));
    await L.sleep(200);
  }
  await P.clickTab(F('f-chart', 'c-quarterly'));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await L.sleep(500);
  const r = await P.ev(() => ({
    win: [innerWidth, innerHeight], s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width),
    a: Math.round(document.getElementById('activity').getBoundingClientRect().width), c: Math.round(document.getElementById('chat').getBoundingClientRect().width),
    tabsFit: (() => { const t = document.querySelector('.activity-tabs'); return t.scrollWidth <= t.clientWidth + 1; })(),
    headerFit: (() => { const h = document.querySelector('.activity-header'); return h.scrollWidth <= h.clientWidth + 1; })(),
    tabTexts: [...document.querySelectorAll('.activity-tabs button')].every((b) => b.scrollWidth <= b.clientWidth + 1),
  }));
  check(`[${T}] REAL 1000×700 window with prefs 420 + 640: chat held at ${r.c}px (≥ 420)`, r.win[0] === 1000 && r.c >= 420 && r.s + r.a + r.c === 1000, JSON.stringify(r));
  check(`[${T}] the three header tabs still fit at that width (activity ${r.a}px)`, r.tabsFit && r.headerFit && r.tabTexts, JSON.stringify(r));
  await shot(app.cdp, `sbx-19-narrow-1000x700-tabs-${T}`, 'real 1000x700 window with tabs');
  // minimum activity width: header tabs must still fit
  await P.ev(() => window.aanya.settingsSet({ activityWidth: 280, sidebarWidth: 220 }));
  await reloadPage(app.cdp);
  const m = await P.ev(() => {
    const t = document.querySelector('.activity-tabs');
    return { a: Math.round(document.getElementById('activity').getBoundingClientRect().width), fit: t.scrollWidth <= t.clientWidth + 1, texts: [...t.querySelectorAll('button')].every((b) => b.scrollWidth <= b.clientWidth + 1), hf: (() => { const h = document.querySelector('.activity-header'); return h.scrollWidth <= h.clientWidth + 1; })() };
  });
  check(`[${T}] at the 280px minimum the Live / Tasks / Opened tabs and header still fit`, m.a === 280 && m.fit && m.texts && m.hf, JSON.stringify(m));
  await stopApp(env, app);
}

/**
 * The same feature set at a SECOND real window size (1000×700, the narrow case
 * where the chat-column clamp actually bites): stacked tabs + previews, a real
 * drag, both collapses, and a real restart. Widths differ from the 1280 run
 * because at 1000px the sidebars can only give the chat 420px.
 */
async function phaseSecondSize(env, stub, theme) {
  const T = theme;
  const SZ = '1000x700';
  const C1 = 'c-quarterly';
  writeSettings(env, { theme, sidebarOpen: true, activityOpen: false, sidebarWidth: 268, activityWidth: 330, window: { width: 1000, height: 700 } });
  let app = await startApp(env);
  let P = pageApi(app.cdp);
  const widths = (p) => p.ev(async () => ({
    win: innerWidth,
    s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width),
    a: Math.round(document.getElementById('activity').getBoundingClientRect().width),
    c: Math.round(document.getElementById('chat').getBoundingClientRect().width),
    cls: document.getElementById('app').className,
    saved: await window.aanya.settingsGet(),
  }));
  const drag = async (p, id, dx, shotName) => {
    const h = await p.rect(`#${id}`);
    const x0 = h.left + h.width / 2;
    await app.cdp.move(x0, 420);
    await app.cdp.mouse('mousePressed', x0, 420);
    for (let i = 1; i <= 8; i++) await app.cdp.mouse('mouseMoved', x0 + (dx * i) / 8, 420);
    await L.sleep(150);
    if (shotName) await shot(app.cdp, shotName, 'mid-drag');
    await app.cdp.mouse('mouseReleased', x0 + dx, 420);
    await L.sleep(450);
  };
  await L.sleep(800);
  await openConversation(P, C1);
  for (const id of ['f-chart', 'f-server', 'f-notes', 'f-report']) {
    await P.clickSel(CHIP(id));
    await L.sleep(200);
  }
  await P.clickTab(F('f-chart', C1));
  await P.waitFor(() => { const i = document.querySelector('.fv-img'); return i && i.complete && i.naturalWidth > 0; });
  await L.sleep(400);
  let w = await widths(P);
  const st = await P.ev(() => ({ tabs: document.querySelectorAll('.ftab').length, img: (() => { const i = document.querySelector('.fv-img'); return i ? `${i.naturalWidth}x${i.naturalHeight}` : null; })() }));
  check(`[${T}] @${SZ}: real window is ${w.win}px; 4 attachments -> 4 stacked tabs, the image really rendered (${st.img})`, w.win === 1000 && st.tabs === 4 && st.img === '640x400', JSON.stringify([w.win, st]));
  check(`[${T}] @${SZ}: opening auto-opened the right sidebar and the chat kept ≥ 420px (sidebar ${w.s}, activity ${w.a}, chat ${w.c})`, w.a >= 280 && w.c >= 420 && w.s + w.a + w.c === 1000, JSON.stringify(w));
  await shot(app.cdp, `sbx-20-tabs-image-${SZ}-${T}`, `${SZ}: stacked tabs, image preview`);
  await P.clickTab(F('f-server', C1));
  await L.sleep(300);
  const code = await P.ev(() => ({ start: document.querySelector('.fv-code').textContent.slice(0, 22), font: getComputedStyle(document.querySelector('.fv-code')).fontFamily.slice(0, 12) }));
  check(`[${T}] @${SZ}: the code preview renders the real file in monospace`, code.start.startsWith('"""Tiny status server') && /ui-monospace|SF Mono|Menlo/i.test(code.font), JSON.stringify(code));
  await shot(app.cdp, `sbx-21-code-${SZ}-${T}`, `${SZ}: code preview`);

  // drag: right panel narrower, then the sidebar as wide as the chat minimum allows
  await drag(P, 'resize-activity', 60);
  w = await widths(P);
  check(`[${T}] @${SZ}: dragging the right handle +60px shrinks the activity panel (${w.a}px), persisted (${w.saved.activityWidth})`, w.a === 280 && w.saved.activityWidth === 280, JSON.stringify([w.a, w.saved.activityWidth]));
  await drag(P, 'resize-sidebar', 120, `sbx-22-drag-resize-${SZ}-${T}`);
  w = await widths(P);
  check(`[${T}] @${SZ}: dragging the left handle +120px stops where the chat hits 420px (sidebar ${w.s}px, chat ${w.c}px)`, w.s === 300 && w.c === 420 && w.saved.sidebarWidth === 300, JSON.stringify(w));

  // collapse left, then right
  await P.clickSel('#btn-sidebar-collapse');
  await L.sleep(450);
  w = await widths(P);
  check(`[${T}] @${SZ}: left sidebar collapsed (${w.s}px), chat ${w.c}px, persisted`, w.s === 0 && /sidebar-collapsed/.test(w.cls) && w.saved.sidebarOpen === false, JSON.stringify(w));
  await shot(app.cdp, `sbx-23-collapsed-left-${SZ}-${T}`, `${SZ}: left sidebar collapsed`);
  await P.clickSel('#btn-sidebar-toggle');
  await L.sleep(450);
  await P.clickSel('#btn-activity');
  await L.sleep(450);
  w = await widths(P);
  check(`[${T}] @${SZ}: right sidebar collapsed (${w.a}px), left back at its remembered ${w.s}px, persisted`, w.a === 0 && w.s === 300 && /activity-collapsed/.test(w.cls) && w.saved.activityOpen === false, JSON.stringify(w));
  await shot(app.cdp, `sbx-24-collapsed-right-${SZ}-${T}`, `${SZ}: right sidebar collapsed`);
  await P.clickSel('#btn-activity');
  await L.sleep(450);

  // real restart with both open at custom widths
  await stopApp(env, app);
  const disk = readSettings(env);
  check(`[${T}] @${SZ}: settings.json on disk before restart: ${disk.sidebarWidth}/${disk.activityWidth}, both open`, disk.sidebarWidth === 300 && disk.activityWidth === 280 && disk.sidebarOpen === true && disk.activityOpen === true, JSON.stringify(disk));
  app = await startApp(env);
  P = pageApi(app.cdp);
  await L.sleep(1200);
  const r = await P.ev(() => ({ s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width), a: Math.round(document.getElementById('activity').getBoundingClientRect().width), paint: window.__paint }));
  const seen = new Set((r.paint ? r.paint.widths : []).map((x) => `${x.sidebar}/${x.activity}`));
  check(`[${T}] @${SZ}: AFTER RESTART both restored (${r.s}/${r.a}) and first paint already correct (widths seen: ${[...seen].join(', ')})`, r.s === 300 && r.a === 280 && r.paint && r.paint.shown && r.paint.shown.sidebar === 300 && r.paint.shown.activity === 280 && [...seen].every((k) => k === '300/280'), JSON.stringify(r));
  await openConversation(P, C1);
  await shot(app.cdp, `sbx-25-restored-${SZ}-${T}`, `${SZ}: restored after a real restart`);
  await P.clickSel('#btn-activity');
  await L.sleep(450);
  await stopApp(env, app);
  app = await startApp(env);
  P = pageApi(app.cdp);
  await L.sleep(1200);
  const r2 = await P.ev(() => ({ s: Math.round(document.getElementById('sidebar').getBoundingClientRect().width), a: Math.round(document.getElementById('activity').getBoundingClientRect().width), cls: document.getElementById('app').className, paint: window.__paint }));
  check(`[${T}] @${SZ}: AFTER RESTART #2 right sidebar still collapsed (${r2.a}px), left ${r2.s}px, collapsed from first paint`, r2.a === 0 && r2.s === 300 && /activity-collapsed/.test(r2.cls) && r2.paint && r2.paint.shown && /activity-collapsed/.test(r2.paint.shown.cls) && r2.paint.shown.activity === 0, JSON.stringify(r2));
  await openConversation(P, C1);
  await shot(app.cdp, `sbx-26-restored-collapsed-right-${SZ}-${T}`, `${SZ}: right collapsed, restored after a real restart`);
  check(`[${T}] @${SZ}: no renderer exceptions`, app.errors.length === 0, app.errors.join(' | '));
  await stopApp(env, app);
}

// ── main ────────────────────────────────────────────────────────────────
function realProfileStamps() {
  const base = path.join(os.homedir(), 'Library', 'Application Support');
  const out = {};
  for (const d of ['aanya', 'aanya-dev', 'aanya-desktop']) {
    const f = path.join(base, d, 'settings.json');
    try { const st = fs.statSync(f); out[d] = `${st.mtimeMs}:${st.size}`; } catch { out[d] = 'absent'; }
  }
  return out;
}

function listeners(port) {
  try { return execSync(`lsof -nP -tiTCP:${port} -sTCP:LISTEN || true`, { encoding: 'utf8' }).trim(); } catch { return ''; }
}

async function main() {
  const themes = ONLY ? [ONLY] : ['light', 'dark'];
  if (listeners(PORT)) throw new Error(`port ${PORT} is already in use — pick another with --port`);
  if (listeners(STUB_PORT)) throw new Error(`port ${STUB_PORT} is already in use — pick another with --stub-port`);
  const realBefore = realProfileStamps();
  const env = makeEnv();
  const stub = await L.startStub(STUB_PORT);
  log(`isolated HOME: ${env.home}`);
  log(`stub server: ${stub.url}`);
  report.isolatedHome = env.home;
  let failed = false;
  try {
    for (const theme of themes) {
      console.log(`\n══ ${theme.toUpperCase()} ══════════════════════════════════════════`);
      seedProfile(env, stub, theme, { width: 1280, height: 800 });
      const app = await startApp(env);
      try {
        await scenarioEmbeds(env, stub, app, theme);
        await scenarioPalette(env, stub, app, theme);
        await scenarioLayout(env, stub, app, theme);
        check(`[${theme}] no renderer exceptions during the whole run`, app.errors.length === 0, app.errors.join(' | '));
      } finally {
        await stopApp(env, app);
      }
      await phaseRestart(env, stub, theme);
      await phaseNarrow(env, stub, theme);
      await phaseSecondSize(env, stub, theme);
    }
  } catch (err) {
    failed = true;
    console.error('SCRIPT ERROR:', err && err.stack ? err.stack : err);
    check('script ran to completion', false, err && err.message);
  } finally {
    await stub.close();
    // Isolation + cleanliness proof.
    const realAfter = realProfileStamps();
    check('the REAL profiles (aanya / aanya-dev / aanya-desktop) were not touched', JSON.stringify(realBefore) === JSON.stringify(realAfter), JSON.stringify([realBefore, realAfter]));
    check(`nothing left listening on the CDP port ${PORT} or stub port ${STUB_PORT}`, !listeners(PORT) && !listeners(STUB_PORT));
    report.stubRequests = stub.log.filter((l) => l.method !== 'UPGRADE').length;
    report.stubFilesRequested = [...new Set(stub.log.filter((l) => l.path.startsWith('/files/')).map((l) => l.path))];
    fs.rmSync(env.home, { recursive: true, force: true });
    check('temp profile directory removed', !fs.existsSync(env.home));
  }
  const bad = results.filter((r) => !r.ok);
  console.log(`\n${results.length - bad.length}/${results.length} checks passed${bad.length ? ` — ${bad.length} FAILED` : ''}`);
  const outFile = path.join(DESKTOP_DIR, 'docs', 'verify-sidebars-and-embeds.json');
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 2)}\n`);
  console.log(`report -> ${path.relative(process.cwd(), outFile)}`);
  process.exit(bad.length || failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(2); });
