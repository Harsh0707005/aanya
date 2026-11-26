#!/usr/bin/env node
'use strict';

/**
 * UI audit: opens the REAL app on an ISOLATED profile, walks every screen in
 * light and dark at two window sizes, takes a screenshot of each, and lists
 * layout problems it can measure (content wider than its box, text cut off
 * with no ellipsis, things past the window edge, sideways scrollbars).
 *
 *   node scripts/ui-audit.js --server http://127.0.0.1:8017 --token-env AANYA_API_TOKEN \
 *        --out /some/dir [--only light|dark]
 *
 * The token is read from the named variable in ../.env (never printed). Only
 * screens are opened and read; nothing is sent, saved or deleted.
 * Not part of the shipped app.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const OUT = path.resolve(arg('out', path.join(os.tmpdir(), 'aanya-ui-audit')));
const ONLY = arg('only', '');
const PORT = Number(arg('port', 9347));
const SERVER = arg('server', 'http://127.0.0.1:8017');
const TOKEN_ENV = arg('token-env', 'AANYA_API_TOKEN');
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;

function readToken() {
  if (process.env[TOKEN_ENV]) return process.env[TOKEN_ENV];
  const text = fs.readFileSync(path.join(DESKTOP_DIR, '..', '.env'), 'utf8');
  const m = new RegExp(`^${TOKEN_ENV}=(.*)$`, 'm').exec(text);
  if (!m) throw new Error(`${TOKEN_ENV} not found in .env`);
  return m[1].trim().replace(/^["']|["']$/g, '');
}

function makeEnv() {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-uiaudit-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile };
}

function seed(env, theme, win, token) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  fs.writeFileSync(path.join(env.profile, 'settings.json'), `${JSON.stringify({
    serverUrl: SERVER, token, theme, fontSize: 15, sidebarOpen: true, activityOpen: false,
    lastConversationId: null, mode: 'chat', layoutVersion: 1, voiceNotch: false,
    window: { width: win.width, height: win.height },
  }, null, 2)}\n`);
  fs.writeFileSync(path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } })}\n`);
  fs.writeFileSync(path.join(env.profile, 'onboarding-state.json'),
    `${JSON.stringify({ schema: 1, users: { legacy: { status: 'completed' } } })}\n`);
}

// Runs in the page. Returns measurable layout problems on what is visible now.
function findProblems() {
  const out = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const label = (el) => {
    const parts = [];
    let e = el;
    for (let i = 0; e && e.nodeType === 1 && i < 4; i++, e = e.parentElement) {
      let s = e.tagName.toLowerCase();
      if (e.id) s += `#${e.id}`;
      else if (e.classList.length) s += `.${[...e.classList].slice(0, 2).join('.')}`;
      parts.unshift(s);
    }
    return parts.join(' > ');
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) > 0.05;
  };
  const clippedByAncestor = (el) => {
    for (let p = el.parentElement; p; p = p.parentElement) {
      const cs = getComputedStyle(p);
      if (/(auto|scroll|hidden|clip)/.test(cs.overflowX)) return p;
    }
    return null;
  };
  const seen = new Set();
  const add = (kind, el, extra) => {
    const key = `${kind}|${label(el)}`;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({ kind, where: label(el), text: (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 70), ...extra });
  };
  for (const el of document.querySelectorAll('body *')) {
    if (!visible(el)) continue;
    if (el.closest('svg') && el.tagName.toLowerCase() !== 'svg') continue;
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    // 1. Past the window's right edge and nothing scrolls it.
    if (r.right > vw + 1 && !clippedByAncestor(el)) add('past-window-edge', el, { by: Math.round(r.right - vw) });
    // 2. Content wider than its own box.
    const over = el.scrollWidth - el.clientWidth;
    if (over > 2 && el.clientWidth > 0) {
      const hasText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
      if (/(auto|scroll)/.test(cs.overflowX)) {
        // A sideways scrollbar is expected for code and tables, not elsewhere.
        if (!el.closest('pre, table, .md-table-wrap, .code-block, .tab-strip, .fp-tabs, canvas') && !/pre|table/.test(el.tagName.toLowerCase())) add('sideways-scroll', el, { by: over });
      } else if (/(hidden|clip)/.test(cs.overflowX)) {
        if (hasText && cs.textOverflow !== 'ellipsis' && cs.whiteSpace === 'nowrap') add('cut-off-no-ellipsis', el, { by: over });
      } else if (hasText || el.children.length) {
        // overflow visible: the content spills over its neighbours
        const clip = clippedByAncestor(el);
        const limit = clip ? clip.getBoundingClientRect().right : vw;
        const range = document.createRange();
        range.selectNodeContents(el);
        const cr = range.getBoundingClientRect();
        if (cr.right > limit + 1 || cr.right > r.right + 3) add('spills-out', el, { by: Math.round(cr.right - r.right) });
      }
    }
    // 3. A control too small to hit.
    if (/^(button|a)$/.test(el.tagName.toLowerCase()) && (r.width < 20 || r.height < 20) && el.offsetParent) {
      add('small-target', el, { size: `${Math.round(r.width)}x${Math.round(r.height)}` });
    }
  }
  return { vw, vh, problems: out.slice(0, 60) };
}

async function shot(cdp, file) {
  const res = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
}

async function main() {
  fs.mkdirSync(OUT, { recursive: true });
  const token = readToken();
  const health = await L.getJson(`${SERVER}/health`).catch(() => null);
  if (!health) throw new Error(`no aanya server at ${SERVER}`);
  const report = { server: SERVER, runs: [] };
  const sizes = [{ name: 'wide', width: 1360, height: 860 }, { name: 'small', width: 760, height: 560 }]
    .concat(arg('width', '') ? [{ name: 'custom', width: Number(arg('width')), height: 760 }] : [])
    .filter((z) => !arg('size', '') || z.name === arg('size'));
  const themes = ['light', 'dark'].filter((t) => !ONLY || t === ONLY);

  for (const theme of themes) {
    for (const win of sizes) {
      const env = makeEnv();
      seed(env, theme, win, token);
      const child = L.launchApp({ electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home: env.home, port: PORT, logFile: path.join(env.home, 'app.log') });
      const errors = [];
      try {
        const target = await L.waitForTarget(PORT);
        const ws = await L.connect(target.webSocketDebuggerUrl);
        const cdp = L.makeCdp(ws);
        cdp.on((m) => { if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 240)); });
        await cdp.send('Runtime.enable');
        await cdp.send('Page.enable');
        await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
        const t0 = Date.now();
        while (Date.now() - t0 < 25000) {
          const ready = await cdp.evaluate(() => !!document.getElementById('app') && !document.getElementById('app').hidden && !!document.querySelector('.convo-item'));
          if (ready) break;
          await L.sleep(250);
        }
        const tag = `${theme}-${win.name}`;
        const record = async (name) => {
          await L.sleep(700);
          const file = path.join(OUT, `${tag}-${name}.png`);
          await shot(cdp, file);
          const found = await cdp.evaluate(findProblems);
          report.runs.push({ screen: `${tag}-${name}`, ...found });
          console.log(`${tag}-${name}: ${found.problems.length} problem(s) at ${found.vw}x${found.vh}`);
        };
        const click = (sel) => cdp.evaluate((s) => { const el = document.querySelector(s); if (el) { el.click(); return true; } return false; }, sel);

        await record('01-home');
        // The longest recent conversation: the most content to lay out.
        await cdp.evaluate(() => { const rows = [...document.querySelectorAll('.convo-item')]; if (rows[0]) rows[0].click(); });
        await L.sleep(2500);
        await record('02-chat');
        await cdp.evaluate(() => { const m = document.getElementById('messages'); if (m) m.scrollTop = 0; });
        await record('03-chat-top');
        await cdp.evaluate(() => { const rows = [...document.querySelectorAll('.convo-item')]; if (rows[3]) rows[3].click(); });
        await L.sleep(2500);
        await record('04-chat-other');
        await click('#btn-activity');
        await record('05-activity');
        await click('#btn-activity');
        await click('#btn-settings');
        await record('06-settings');
        for (const tab of ['account', 'usage', 'data', 'advanced']) {
          await click(`#set-nav [data-set-tab="${tab}"]`);
          await record(`07-settings-${tab}`);
        }
        await cdp.key('Escape');
        await cdp.evaluate(() => { const m = document.getElementById('settings-modal'); if (m) m.classList.remove('open'); });
        await click('#profile-chip');
        await record('08-profile');
        await cdp.key('Escape');
        await cdp.evaluate(() => { document.body.click(); });
        // Every screen that added itself to the sidebar.
        const navs = await cdp.evaluate(() => [...document.querySelectorAll('#sidebar [id$="-nav"] button, #sidebar [id$="nav"] button')]
          .map((b, i) => { b.dataset.auditNav = String(i); return (b.textContent || '').trim().slice(0, 30); }));
        for (let i = 0; i < navs.length; i++) {
          await click(`[data-audit-nav="${i}"]`);
          await L.sleep(2200);
          const slug = navs[i].toLowerCase().replace(/[^a-z]+/g, '-').replace(/^-|-$/g, '') || `nav${i}`;
          await record(`1${i}-${slug}`);
          if (/connectors/i.test(navs[i])) {
            await click('.cx-accts-toggle');
            await record(`1${i}-connectors-accounts-open`);
            await click('.cx-accts-toggle');
          }
          if (/memory/i.test(navs[i])) {
            const tabs = await cdp.evaluate(() => [...document.querySelectorAll('[class*="mm-"] button, .mm-tabs button')].filter((b) => /Map|Places|Routines|Documents/.test(b.textContent)).map((b, k) => { b.dataset.auditTab = String(k); return b.textContent.trim(); }));
            for (let k = 0; k < tabs.length; k++) {
              await click(`[data-audit-tab="${k}"]`);
              await L.sleep(1800);
              await record(`1${i}-memory-${tabs[k].toLowerCase().replace(/[^a-z]+/g, '-')}`);
            }
          }
        }
        await cdp.evaluate(() => { const rows = [...document.querySelectorAll('.convo-item')]; if (rows[0]) rows[0].click(); });
        await L.sleep(1200);
        await click('#btn-office');
        await L.sleep(1800);
        await record('20-office');
        await click('#btn-office-back');
        try { ws.close(); } catch { /* ignore */ }
      } catch (err) {
        console.error(`${theme}-${win.name}: ${err.message}`);
        report.runs.push({ screen: `${theme}-${win.name}`, error: err.message });
      }
      if (errors.length) report.runs.push({ screen: `${theme}-${win.name}`, exceptions: errors.slice(0, 10) });
      await L.quitApp(child, PORT, env.profile);
      fs.rmSync(env.home, { recursive: true, force: true });
    }
  }
  fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify(report, null, 2));
  console.log(`report: ${path.join(OUT, 'report.json')}`);
}

main().catch((e) => { console.error(e); process.exit(1); });
