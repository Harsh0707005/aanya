#!/usr/bin/env node
'use strict';

/**
 * Isolated Electron check for the footer theme toggle.
 *
 * Proves, against the real renderer over CDP (nothing mocked in the app):
 *   - one click on #btn-theme flips data-theme light -> dark -> light
 *   - no theme menu is opened (the markup is gone)
 *   - Settings offers exactly Light and Dark, and the segment is keyboard-operable
 *   - a stored theme of "system" is resolved to a concrete light|dark and persisted
 *   - dark survives a real quit and relaunch of the same profile
 *   - captured light/dark screenshots stay in the warm palette (R >= G >= B)
 *
 * Isolation: CFFIXED_USER_HOME is an ABSOLUTE temp dir. main.js hard-sets
 * userData, so --user-data-dir is not enough. This script only kills the pid
 * it launched (and that pid's descendants / its debug port).
 *
 *   node scripts/verify-theme-toggle.js
 *
 * Screenshots are left at /tmp/aanya-theme-verify/out/{light,dark}.png.
 */

const { execSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');
const settingsLib = require('../lib/settings');

const DESKTOP_DIR = path.join(__dirname, '..');
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;
const ROOT = '/tmp/aanya-theme-verify';
const OUT = path.join(ROOT, 'out');
const PORT = 9473;
const STUB_PORT = 8813;

const CONVOS = [{
  id: 'c-theme',
  title: 'Theme check',
  updated_at: '2026-10-04T16:00:00Z',
  kind: 'conversation',
  messages: [{
    id: 'ex-theme',
    created_at: '2026-10-04T16:00:00Z',
    query: 'Show a short note with code.',
    user_attachments: [],
    response: 'Here is a **warm** note.\n\n```js\nconst theme = "dark";\n```\n',
    attachments: [],
  }],
}];

const results = [];
function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  const extra = detail !== undefined ? `  ${typeof detail === 'string' ? detail : JSON.stringify(detail)}` : '';
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? (extra ? `  ${extra}` : '') : extra}`);
  return ok;
}

function listProcs() {
  let raw = '';
  try { raw = execSync('ps -ax -o pid=,ppid=,command=', { encoding: 'utf8' }); } catch { return []; }
  return raw.split('\n').map((line) => {
    const m = line.trim().match(/^(\d+)\s+(\d+)\s+([\s\S]+)$/);
    if (!m) return null;
    return { pid: Number(m[1]), ppid: Number(m[2]), cmd: m[3] };
  }).filter(Boolean);
}

function descendantsOf(rootPid) {
  const kids = new Map();
  for (const p of listProcs()) {
    if (!kids.has(p.ppid)) kids.set(p.ppid, []);
    kids.get(p.ppid).push(p.pid);
  }
  const out = [];
  const walk = (pid) => {
    for (const c of kids.get(pid) || []) {
      out.push(c);
      walk(c);
    }
  };
  walk(rootPid);
  return out;
}

/** Kill the Electron whose PPID is this launcher first, then its descendants. */
function killIsolated(child) {
  if (!child || !child.pid) return [];
  const parent = child.pid;
  const kids = descendantsOf(parent);
  const parentInfo = listProcs().find((p) => p.pid === parent);
  console.log(`kill -9 parent pid ${parent} ppid=${parentInfo ? parentInfo.ppid : '?'} launcher=${process.pid} descendants=${kids.join(',') || '(none)'}`);
  try { process.kill(parent, 'SIGKILL'); } catch { /* already gone */ }
  for (const pid of kids) {
    try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
  }
  const alive = listProcs().filter((p) => p.pid === parent || kids.includes(p.pid) || p.cmd.includes(`remote-debugging-port=${PORT}`));
  return alive;
}

function readSettingsFile(env) {
  return JSON.parse(fs.readFileSync(env.settings, 'utf8'));
}

function seedProfile(env, stub) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  const body = {
    serverUrl: stub.url,
    token: L.STUB_TOKEN,
    theme: 'system',
    fontSize: 15,
    sidebarOpen: true,
    activityOpen: false,
    lastConversationId: null,
    mode: 'chat',
    layoutVersion: 1,
    window: { width: 1180, height: 800 },
    devMode: false,
    voiceNotch: false,
  };
  fs.writeFileSync(env.settings, `${JSON.stringify(body, null, 2)}\n`);
  fs.writeFileSync(path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } }, null, 2)}\n`);
}

async function startApp(env) {
  const child = L.launchApp({
    electronBin: ELECTRON,
    desktopDir: DESKTOP_DIR,
    home: env.home,
    port: PORT,
    logFile: path.join(env.home, 'app.log'),
  });
  let target;
  try {
    target = await L.waitForTarget(PORT);
  } catch (err) {
    try { process.kill(child.pid, 'SIGKILL'); } catch { /* ignore */ }
    throw err;
  }
  const ws = await L.connect(target.webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);
  const errors = [];
  cdp.on((m) => {
    if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 400));
  });
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await cdp.send('Page.bringToFront');
  const t0 = Date.now();
  let ready = false;
  while (Date.now() - t0 < 25000) {
    ready = await cdp.evaluate(() => !!document.getElementById('app') && !document.getElementById('app').hidden && !!document.querySelector('.convo-item'));
    if (ready) break;
    await L.sleep(200);
  }
  return { child, ws, cdp, errors, ready };
}

async function stopApp(env, app) {
  try { if (app && app.ws) app.ws.close(); } catch { /* ignore */ }
  if (app && app.child) {
    try { await L.quitApp(app.child, PORT, env.profile); } catch { /* fall through to kill */ }
  }
  const left = killIsolated(app && app.child);
  return left;
}

function page(cdp) {
  const ev = (fn, a) => cdp.evaluate(fn, a);
  const rect = (sel) => ev((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }, sel);
  const clickSel = async (sel) => {
    const r = await rect(sel);
    if (!r || r.width < 1 || r.height < 1) throw new Error(`no visible rect for ${sel}`);
    const x = r.left + r.width / 2;
    const y = r.top + r.height / 2;
    await cdp.click(x, y);
    return { x, y, r };
  };
  const theme = () => ev(() => document.documentElement.getAttribute('data-theme'));
  const waitTheme = async (expected, ms = 5000) => {
    const t0 = Date.now();
    let last = null;
    while (Date.now() - t0 < ms) {
      last = await theme();
      if (last === expected) return last;
      await L.sleep(40);
    }
    return last;
  };
  return { ev, rect, clickSel, theme, waitTheme };
}

async function shot(cdp, name) {
  const meta = await cdp.evaluate(() => {
    const box = (sel) => {
      const e = document.querySelector(sel);
      if (!e) return null;
      const r = e.getBoundingClientRect();
      return { left: r.left, top: r.top, width: r.width, height: r.height };
    };
    const answer = document.querySelector('.answer');
    return {
      w: innerWidth,
      h: innerHeight,
      dpr: window.devicePixelRatio,
      footer: box('.sidebar-footer'),
      tools: box('.footer-tools'),
      button: box('#btn-theme'),
      header: box('.chat-header'),
      hasStrong: !!(answer && answer.querySelector('strong')),
      hasCode: !!(answer && answer.querySelector('pre code')),
      answerText: answer ? answer.innerText.slice(0, 180) : '',
    };
  });
  const res = await cdp.send('Page.captureScreenshot', {
    format: 'png',
    clip: { x: 0, y: 0, width: meta.w, height: meta.h, scale: 1 },
  });
  const buf = Buffer.from(res.data, 'base64');
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, buf);
  return { file, meta, buf };
}

function warmthOf(buf, cssRect, cssW) {
  const png = L.decodePng(buf);
  const dpr = cssW > 0 ? png.width / cssW : 1;
  const rgb = L.dominantColor(png, cssRect, dpr);
  return {
    rgb,
    warm: rgb[0] >= rgb[1] && rgb[1] >= rgb[2],
    png: [png.width, png.height],
    dpr: Math.round(dpr * 100) / 100,
  };
}

function preflightLoad() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-theme-load-'));
  try {
    const file = settingsLib.settingsPath(dir);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(file, `${JSON.stringify({ theme: 'system', token: 'x' })}\n`);
    const asDark = settingsLib.load(dir, { preferDark: true });
    const asLight = settingsLib.load(dir, { preferDark: false });
    check('settings.load maps system + preferDark to dark and flags migration',
      asDark.theme === 'dark' && asDark.__themeMigrated === true, { theme: asDark.theme, flag: asDark.__themeMigrated });
    check('settings.load maps system without preferDark to light',
      asLight.theme === 'light' && asLight.__themeMigrated === true, { theme: asLight.theme });
    fs.writeFileSync(file, `${JSON.stringify({ theme: 'dark' })}\n`);
    const kept = settingsLib.load(dir, { preferDark: false });
    check('settings.load does not flag an already-concrete theme',
      kept.theme === 'dark' && kept.__themeMigrated === undefined, { theme: kept.theme, flag: kept.__themeMigrated });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

async function main() {
  preflightLoad();

  fs.rmSync(path.join(ROOT, 'home'), { recursive: true, force: true });
  fs.mkdirSync(path.join(ROOT, 'home'), { recursive: true });
  const home = fs.realpathSync(path.join(ROOT, 'home'));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  const env = { home, profile, settings: path.join(profile, 'settings.json') };

  const stub = await L.startStub(STUB_PORT, { conversations: CONVOS });
  let app = null;
  let app2 = null;
  try {
    seedProfile(env, stub);
    const seeded = readSettingsFile(env);
    check('seeded profile theme is the legacy value "system" before launch', seeded.theme === 'system', seeded.theme);
    console.log(`  profile ${env.settings}`);
    console.log(`  CFFIXED_USER_HOME ${env.home}`);

    app = await startApp(env);
    check('app booted into the signed-in shell with a conversation row', app.ready === true);
    check('no renderer exceptions during boot', app.errors.length === 0, app.errors.join(' | ') || 'none');

    const P = page(app.cdp);
    const got = await app.cdp.evaluate(() => window.aanya.settingsGet());
    check('isolation: renderer read the stub URL from the temp profile', got.serverUrl === stub.url, got.serverUrl);

    const applied = await P.theme();
    const persisted = readSettingsFile(env);
    console.log(`MIGRATION applied data-theme=${JSON.stringify(applied)} persisted settings.theme=${JSON.stringify(persisted.theme)}`);
    check('migration applied a concrete data-theme', applied === 'light' || applied === 'dark', applied);
    check('migration persisted a concrete theme (not system, not undefined)',
      persisted.theme === 'light' || persisted.theme === 'dark', persisted.theme);
    check('migration did not leave __themeMigrated on disk', persisted.__themeMigrated === undefined);

    await P.clickSel('.convo-item[data-id="c-theme"]');
    const md = await (async () => {
      const t0 = Date.now();
      let last = null;
      while (Date.now() - t0 < 6000) {
        last = await P.ev(() => {
          const a = document.querySelector('.answer');
          return a ? { strong: !!a.querySelector('strong'), code: !!a.querySelector('pre code'), text: a.innerText.slice(0, 120) } : null;
        });
        if (last && last.strong && last.code) return last;
        await L.sleep(80);
      }
      return last;
    })();
    check('conversation rendered markdown bold and a code block', !!(md && md.strong && md.code), md);

    if (await P.theme() !== 'light') {
      console.log(`  normalizing from ${await P.theme()} to light before the proof clicks`);
      await P.clickSel('#btn-theme');
      const norm = await P.waitTheme('light');
      check('normalized to light with one footer click', norm === 'light', norm);
    }

    const before = await P.theme();
    const labelsBefore = await P.ev(() => ({
      title: document.getElementById('btn-theme').title,
      aria: document.getElementById('btn-theme').getAttribute('aria-label'),
      haspopup: document.getElementById('btn-theme').hasAttribute('aria-haspopup'),
      expanded: document.getElementById('btn-theme').hasAttribute('aria-expanded'),
    }));
    console.log(`CLICK 1 before data-theme=${JSON.stringify(before)} title=${JSON.stringify(labelsBefore.title)}`);
    await P.clickSel('#btn-theme');
    const after1 = await P.waitTheme('dark');
    const labelsDark = await P.ev(() => ({
      title: document.getElementById('btn-theme').title,
      aria: document.getElementById('btn-theme').getAttribute('aria-label'),
    }));
    console.log(`CLICK 1 after  data-theme=${JSON.stringify(after1)} title=${JSON.stringify(labelsDark.title)}`);
    check('one footer click flips light -> dark', before === 'light' && after1 === 'dark', { before, after1 });
    check('footer label says what the next click will do (dark -> light)',
      labelsBefore.title === 'Switch to dark theme' && labelsBefore.aria === 'Switch to dark theme'
      && labelsDark.title === 'Switch to light theme' && labelsDark.aria === 'Switch to light theme'
      && labelsBefore.haspopup === false && labelsBefore.expanded === false,
      { labelsBefore, labelsDark });

    const darkShot = await shot(app.cdp, 'dark');
    console.log(`CLICK 2 before data-theme=${JSON.stringify(await P.theme())}`);
    await P.clickSel('#btn-theme');
    const after2 = await P.waitTheme('light');
    console.log(`CLICK 2 after  data-theme=${JSON.stringify(after2)}`);
    check('second footer click flips dark -> light', after2 === 'light', { after1, after2 });
    const lightShot = await shot(app.cdp, 'light');
    check('screenshots written while each theme was actually showing',
      fs.existsSync(lightShot.file) && fs.existsSync(darkShot.file) && (await P.theme()) === 'light',
      { light: lightShot.file, dark: darkShot.file });

    const menu = await P.ev(() => {
      const visible = (el) => {
        const s = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden' && !el.hidden && r.width > 0 && r.height > 0;
      };
      const menus = [...document.querySelectorAll('[role="menu"], [role="menuitemradio"]')];
      return {
        themeMenus: document.querySelectorAll('#theme-menu').length,
        visibleRoles: menus.filter(visible).map((el) => `${el.id || el.className}:${el.getAttribute('role')}`),
      };
    });
    console.log(`MENU check themeMenus=${menu.themeMenus} visibleRoles=${JSON.stringify(menu.visibleRoles)}`);
    check('no #theme-menu element exists', menu.themeMenus === 0, menu);
    check('no visible role=menu or menuitemradio after the click', menu.visibleRoles.length === 0, menu.visibleRoles);

    const signinBefore = await P.theme();
    await P.ev(() => document.getElementById('signin-theme').click());
    const signinAfter = await P.waitTheme(signinBefore === 'dark' ? 'light' : 'dark');
    const signinLabel = await P.ev(() => ({
      title: document.getElementById('signin-theme').title,
      aria: document.getElementById('signin-theme').getAttribute('aria-label'),
      haspopup: document.getElementById('signin-theme').hasAttribute('aria-haspopup'),
    }));
    console.log(`SIGNIN click ${JSON.stringify(signinBefore)} -> ${JSON.stringify(signinAfter)} label=${JSON.stringify(signinLabel)}`);
    check('sign-in theme button toggles the same theme', signinAfter !== signinBefore && (signinAfter === 'light' || signinAfter === 'dark'),
      { signinBefore, signinAfter, signinLabel });
    check('sign-in button label matches the theme a click will switch to',
      signinLabel.title === (signinAfter === 'dark' ? 'Switch to light theme' : 'Switch to dark theme')
      && signinLabel.aria === signinLabel.title && signinLabel.haspopup === false, signinLabel);
    // Return to light so the settings keyboard test has a known start.
    if (await P.theme() !== 'light') {
      await P.clickSel('#btn-theme');
      await P.waitTheme('light');
    }

    await P.clickSel('#btn-settings');
    await L.sleep(200);
    const seg = await P.ev(() => {
      const modal = document.getElementById('settings-modal');
      const buttons = [...document.querySelectorAll('#set-theme button')].map((b) => ({
        label: b.textContent.trim(),
        theme: b.dataset.theme,
        active: b.classList.contains('active'),
        pressed: b.getAttribute('aria-pressed'),
      }));
      const footerText = (document.querySelector('.sidebar-footer') || {}).innerText || '';
      const dockText = (document.querySelector('.signin-dock') || {}).innerText || '';
      const modalText = modal ? modal.innerText : '';
      const hit = (t) => (t.match(/System/gi) || []);
      return {
        open: modal.classList.contains('open'),
        buttons,
        live: document.documentElement.getAttribute('data-theme'),
        footerText,
        dockText,
        modalText,
        footerHits: hit(footerText),
        dockHits: hit(dockText),
        modalHits: hit(modalText),
      };
    });
    console.log(`SEGMENTS ${JSON.stringify(seg.buttons)} live=${seg.live}`);
    console.log(`SEARCHED footer: ${JSON.stringify(seg.footerText)}`);
    console.log(`SEARCHED sign-in dock: ${JSON.stringify(seg.dockText)}`);
    console.log(`SEARCHED settings modal: ${JSON.stringify(seg.modalText.slice(0, 500))}`);
    check('settings modal is open', seg.open === true);
    check('settings theme segment has exactly two buttons',
      seg.buttons.length === 2
      && seg.buttons.some((b) => b.theme === 'light' && b.label === 'Light')
      && seg.buttons.some((b) => b.theme === 'dark' && b.label === 'Dark'),
      seg.buttons);
    const active = seg.buttons.find((b) => b.active);
    check('segment .active matches the live data-theme', active && active.theme === seg.live, { active, live: seg.live });
    check('no "System" text in the footer dock', seg.footerHits.length === 0 && seg.dockHits.length === 0,
      { footerHits: seg.footerHits, dockHits: seg.dockHits });
    check('no "System" text in the settings modal', seg.modalHits.length === 0, seg.modalHits);

    const targetTheme = seg.live === 'dark' ? 'light' : 'dark';
    const focused = await P.ev((t) => {
      const b = [...document.querySelectorAll('#set-theme button')].find((x) => x.dataset.theme === t);
      b.focus();
      const a = document.activeElement;
      return {
        matched: a === b,
        theme: a && a.dataset ? a.dataset.theme : null,
        tag: a ? a.tagName : null,
        text: a ? (a.textContent || '').trim() : null,
      };
    }, targetTheme);
    console.log(`FOCUSED ${JSON.stringify(focused)}`);
    check('segment button took keyboard focus', focused.matched === true && focused.theme === targetTheme, focused);
    // keyDown (not rawKeyDown): the UA activates a focused <button> from keydown.
    const enter = { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: '\r' };
    await app.cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', ...enter });
    await app.cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...enter });
    const keyed = await P.waitTheme(targetTheme);
    const segAfter = await P.ev(() => ({
      live: document.documentElement.getAttribute('data-theme'),
      active: (document.querySelector('#set-theme button.active') || {}).dataset
        ? document.querySelector('#set-theme button.active').dataset.theme : null,
    }));
    console.log(`KEYBOARD Enter -> data-theme=${JSON.stringify(keyed)} active=${JSON.stringify(segAfter.active)}`);
    check('Enter on the other segment changes data-theme', keyed === targetTheme, { targetTheme, keyed });
    check('segment .active matches data-theme after keyboard activation', segAfter.active === segAfter.live, segAfter);

    // Persistence path: land on dark, save through the real settings button, quit, relaunch.
    if (await P.theme() !== 'dark') {
      await P.clickSel('#set-theme button[data-theme="dark"]');
      await P.waitTheme('dark');
    }
    await P.clickSel('#set-save');
    await L.sleep(400);
    const saved = readSettingsFile(env);
    console.log(`SAVE persisted theme=${JSON.stringify(saved.theme)}`);
    check('save wrote theme dark to settings.json', saved.theme === 'dark', saved.theme);

    const survivors1 = await stopApp(env, app);
    app = null;
    check('first Electron instance left no survivors', survivors1.length === 0, survivors1.map((p) => p.cmd.slice(0, 120)));

    app2 = await startApp(env);
    const relaunchTheme = await page(app2.cdp).theme();
    const relaunchFile = readSettingsFile(env);
    console.log(`RELAUNCH data-theme=${JSON.stringify(relaunchTheme)} file=${JSON.stringify(relaunchFile.theme)}`);
    check('relaunch comes up dark', relaunchTheme === 'dark', relaunchTheme);
    check('relaunch file is still dark', relaunchFile.theme === 'dark', relaunchFile.theme);
    check('relaunch had no renderer exceptions', app2.errors.length === 0, app2.errors.join(' | ') || 'none');

    // Warmth from the PNGs captured earlier (light.png overwritten while light; dark.png while dark).
    const lightBuf = fs.readFileSync(path.join(OUT, 'light.png'));
    const darkBuf = fs.readFileSync(path.join(OUT, 'dark.png'));
    for (const [name, buf, meta] of [['light', lightBuf, lightShot.meta], ['dark', darkBuf, darkShot.meta]]) {
      for (const [label, rect] of [['footer', meta.footer], ['tools', meta.tools], ['button', meta.button], ['header', meta.header]]) {
        if (!rect || rect.width < 2 || rect.height < 2) {
          check(`palette ${name} ${label} has a rect`, false, rect);
          continue;
        }
        const w = warmthOf(buf, rect, meta.w);
        console.log(`PALETTE ${name} ${label} rgb(${w.rgb.join(',')}) png=${w.png.join('x')} dpr=${w.dpr} warm=${w.warm}`);
        check(`palette ${name} ${label} is warm (R>=G>=B)`, w.warm, w.rgb.join(','));
      }
      check(`${name} screenshot contains rendered markdown and code`, meta.hasStrong && meta.hasCode, meta.answerText);
    }
  } finally {
    if (app) await stopApp(env, app);
    if (app2) await stopApp(env, app2);
    try { await stub.close(); } catch { /* ignore */ }
    const portLeft = listProcs().filter((p) => p.cmd.includes(`remote-debugging-port=${PORT}`));
    if (portLeft.length) {
      console.log('FAIL  debug-port survivors after cleanup', portLeft.map((p) => `${p.pid} ${p.cmd.slice(0, 140)}`));
      for (const p of portLeft) {
        try { process.kill(p.pid, 'SIGKILL'); } catch { /* ignore */ }
      }
    }
    try { fs.rmSync(path.join(ROOT, 'home'), { recursive: true, force: true }); } catch { /* ignore */ }
  }

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
