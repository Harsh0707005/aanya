#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL Electron app over CDP on an ISOLATED profile and checks the
 * Connectors tab (the Composio apps list) against a local stub of
 * GET/POST /connectors/apps*. Isolation: CFFIXED_USER_HOME temp dir, and only
 * the launched pid is ever killed.
 *
 * Covers: page one only, "Your apps" / "All apps", lazy logos, descriptions,
 * the "Needs an API key" label, the only input being the search box, infinite
 * scroll (one request per page, de-duped, appended not rebuilt), the All /
 * Sign in / Needs a key filter, debounced search with a stale answer arriving
 * last, a key app's hint + "Where do I find it?" BEFORE its connect page opens,
 * Connect → browser link → poll → Connected, Cancel, Disconnect confirmation,
 * Connect failing in plain words, and the "Not available yet" state on a 404 /
 * configured:false server. GET /connectors (the legacy list) must never be called.
 *
 * shell.openExternal is replaced in the MAIN process (via --inspect) so no
 * real browser opens; if that fails, the connect flow is skipped rather than
 * launching a browser on this machine.
 *
 *   node scripts/verify-connectors-apps.js [--port 9356] [--stub-port 8808] [--inspect-port 9357]
 */

const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const PORT = Number(arg('port', 9356));
const INSPECT_PORT = Number(arg('inspect-port', 9357));
const SHOTS = arg('shots', '');   // optional: a directory for screenshots (never inside the repo)
async function shot(cdp, name) {
  if (!SHOTS) return;
  const r = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.mkdirSync(SHOTS, { recursive: true });
  fs.writeFileSync(path.join(SHOTS, name + '.png'), Buffer.from(r.data, 'base64'));
}
const STUB_PORT = Number(arg('stub-port', 8808));
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;

const results = [];
function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${!ok && detail !== undefined ? `\n        -> ${detail}` : ''}`);
  return ok;
}
const J = (v) => JSON.stringify(v);
const logo = (s) => `https://logos.composio.dev/api/${s}`;

function catalog() {
  const app = (slug, name, status, extra) => ({
    slug, name, logo: logo(slug), status, description: `${name} for your work.`, category: null,
    connect: 'sign_in', connect_hint: null, key_help_url: null, ...(extra || {}),
  });
  const key = (name, help) => ({
    connect: 'api_key',
    connect_hint: `You\u2019ll need an API key from ${name}. You enter it on the connect page; aanya never sees it.`,
    key_help_url: help || null,
  });
  return {
    gmail: app('gmail', 'Gmail', 'connected', { category: 'email' }),
    slack: app('slack', 'Slack', 'disconnected', { category: 'team chat' }),
    googlecalendar: app('googlecalendar', 'Google Calendar', 'expired'),
    notion: app('notion', 'Notion', 'disconnected'),
    perplexity: app('perplexity', 'Perplexity', 'disconnected', key('Perplexity', 'https://docs.perplexity.ai/guides/getting-started')),
    googledrive: app('googledrive', 'Google Drive', 'disconnected'),
    googlesheets: app('googlesheets', 'Google Sheets', 'disconnected'),
    googledocs: app('googledocs', 'Google Docs', 'disconnected'),
    ...Object.fromEntries(Array.from({ length: 123 }, (_, i) => {
      const n = String(i + 1).padStart(3, '0');
      const slug = `app${n}`;
      return [slug, app(slug, `Tool ${n}`, 'disconnected', i % 2 ? key(`Tool ${n}`) : null)];
    })),
  };
}

// The real catalog's size: windowing must hold the page to a few hundred cards
// however far the user scrolls through all of these.
function bigCatalog() {
  return Object.fromEntries(Array.from({ length: 1518 }, (_, i) => {
    const n = String(i + 1).padStart(4, '0');
    const slug = `big${n}`;
    return [slug, {
      slug, name: `Big app ${n}`, logo: logo(slug), status: 'disconnected', description: `Big app ${n} for your work.`,
      category: null, connect: i % 3 ? 'api_key' : 'sign_in',
      connect_hint: i % 3 ? `You\u2019ll need an API key from Big app ${n}. You enter it on the connect page; aanya never sees it.` : null,
      key_help_url: null,
    }];
  }));
}

function startStub(port) {
  const stub = { mode: 'ok', apps: catalog(), pollsUntilConnected: 2, polls: 0, log: [], connectFails: false, big: false };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    const json = (code, obj, delay) => {
      const send = () => {
        const b = Buffer.from(JSON.stringify(obj));
        res.writeHead(code, { 'content-type': 'application/json', 'content-length': b.length });
        res.end(b);
      };
      if (delay) setTimeout(send, delay); else send();
    };
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      stub.log.push(`${req.method} ${url.pathname}${url.search}`);
      const p = url.pathname;
      if (p === '/health') return json(200, { status: 'ok' });
      if (p === '/auth/whoami') return json(200, { user: { id: 'u', email: 'v@example.com', name: 'V', role: 'user' }, session: {} });
      if (p === '/conversations') return json(200, { conversations: [], total: 0, has_more: false });
      if (p === '/tasks') return json(200, { tasks: [] });
      // The compat stub the brain keeps; the tab must never call it.
      if (p === '/connectors') return json(200, { connectors: [], generated_at: 'now' });
      if (p.startsWith('/connectors/apps')) {
        if (stub.mode === '404') return json(404, { detail: 'Not Found' });
        if (stub.mode === 'unconfigured') return json(200, { configured: false, apps: [], next_cursor: null });
      }
      if (p === '/connectors/apps') {
        const q = (url.searchParams.get('search') || '').toLowerCase();
        const kind = url.searchParams.get('kind');
        if (kind && kind !== 'sign_in' && kind !== 'api_key') return json(400, { detail: 'bad kind' });
        const all = Object.values(stub.apps).filter((a) => !kind || a.connect === kind);
        if (!q) {
          // The whole catalog, 50 a page: page one opens with the user's own
          // apps; page two deliberately repeats one app from page one (the
          // client must de-dupe by slug). Page two answers slowly, so a scroll
          // that fires twice would show up as a second request.
          const yours = all.filter((a) => a.slug === 'gmail' || a.slug === 'googlecalendar');
          const rest = all.filter((a) => !yours.includes(a));
          const ordered = yours.concat(rest);
          const cursor = Number(url.searchParams.get('cursor') || 0);
          let page = ordered.slice(cursor, cursor + 50);
          if (cursor === 50 && !kind && !stub.big) page = [ordered[10]].concat(page.slice(0, 49));
          const nextAt = cursor === 50 && !kind && !stub.big ? 99 : cursor + 50;
          return json(200, { configured: true, apps: page, total: ordered.length,
            next_cursor: nextAt < ordered.length ? String(nextAt) : null }, cursor ? (stub.big ? 30 : 400) : 0);
        }
        const hits = all.filter((a) => a.name.toLowerCase().includes(q));
        // "to" answers slowly so it lands AFTER the newer "goo" answer.
        const delay = q === 'to' ? 1500 : 0;
        const off = Number(url.searchParams.get('cursor') || 0);
        const page = hits.slice(off, off + 2);
        return json(200, { configured: true, apps: page, total: hits.length,
          next_cursor: off + 2 < hits.length ? String(off + 2) : null }, delay);
      }
      let m = /^\/connectors\/apps\/([^/]+)$/.exec(p);
      if (m) {
        const a = stub.apps[decodeURIComponent(m[1])];
        if (!a) return json(404, { detail: 'Unknown app' });
        if (a.slug === 'slack' && a.status === 'pending') {
          stub.polls += 1;
          if (stub.polls >= stub.pollsUntilConnected) a.status = 'connected';
        }
        return json(200, a);
      }
      m = /^\/connectors\/apps\/([^/]+)\/connect$/.exec(p);
      if (m) {
        if (stub.connectFails) return json(502, { detail: 'Composio said: upstream exploded (trace 9f3)' });
        const a = stub.apps[decodeURIComponent(m[1])];
        a.status = 'pending';
        stub.polls = 0;
        return json(200, { slug: a.slug, redirect_url: `https://connect.composio.dev/link/lk_stub_${a.slug}` });
      }
      m = /^\/connectors\/apps\/([^/]+)\/disconnect$/.exec(p);
      if (m) {
        const a = stub.apps[decodeURIComponent(m[1])];
        a.status = 'disconnected';
        return json(200, { slug: a.slug, removed: 1 });
      }
      return json(404, { detail: 'Not Found' });
    });
  });
  const sockets = new Set();
  server.on('connection', (s) => { sockets.add(s); s.on('close', () => sockets.delete(s)); });
  server.on('upgrade', (_req, socket) => socket.destroy());
  return new Promise((resolve) => server.listen(port, '127.0.0.1', () => {
    stub.url = `http://127.0.0.1:${port}`;
    stub.close = () => new Promise((r) => { for (const s of sockets) s.destroy(); server.close(() => r()); });
    resolve(stub);
  }));
}

async function waitFor(cdp, fn, arg0, ms = 8000) {
  const t0 = Date.now();
  let last;
  while (Date.now() - t0 < ms) {
    last = await cdp.evaluate(fn, arg0);
    if (last) return last;
    await L.sleep(150);
  }
  return last;
}

const readApps = () => {
  const host = document.getElementById('aanya-cx-list');
  return {
    hidden: !host || host.hidden,
    debug: window.AanyaConnectors._debug().apps,
    cards: Array.from(document.querySelectorAll('#aanya-cx-list .cx-app')).map((c) => ({
      slug: c.getAttribute('data-cx-app-card'),
      name: c.querySelector('.cx-app-name').textContent,
      pill: c.querySelector('.cx-pill').textContent,
      img: !!c.querySelector('img.cx-app-logo'),
      tag: (c.querySelector('.cx-tag') || {}).textContent || null,
      desc: (c.querySelector('.cx-app-desc') || {}).textContent || null,
      buttons: Array.from(c.querySelectorAll('button')).map((b) => b.textContent.trim()),
      msg: (c.querySelector('.cx-app-msg') || {}).textContent || null,
      slugShown: !!c.querySelector('.cx-app-slug'),
    })),
    yours: Array.from(document.querySelectorAll('#aanya-cx-yours .cx-app')).map((c) => c.getAttribute('data-cx-app-card')),
    all: Array.from(document.querySelectorAll('#aanya-cx-all .cx-app')).map((c) => c.getAttribute('data-cx-app-card')),
    subs: Array.from(document.querySelectorAll('#aanya-cx-list .cx-sub')).filter((e) => !e.hidden).map((e) => e.textContent),
    more: (() => { const w = document.getElementById('aanya-cx-more-wrap'); return !!w && !w.hidden; })(),
    empty: (document.querySelector('#aanya-cx-list .cx-empty') || {}).textContent || null,
    inputs: Array.from(document.querySelectorAll('#aanya-connectors input, #aanya-connectors textarea')).map((i) => ({
      id: i.id, type: i.type, nameField: i.classList.contains('cx-name-input'),
    })),
    searchVisible: !document.getElementById('aanya-cx-search-wrap').hidden,
  };
};

async function click(cdp, slug, act) {
  const ok = await cdp.evaluate((a) => {
    const b = document.querySelector(`[data-cx-app="${a.slug}"][data-cx-app-act="${a.act}"]`);
    if (!b) return false;
    b.click();
    return true;
  }, { slug, act });
  if (!ok) throw new Error(`no ${act} button for ${slug}`);
  await L.sleep(100);
}

async function typeSearch(cdp, text) {
  await cdp.evaluate((t) => {
    const el = document.getElementById('aanya-cx-search');
    el.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, t);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  }, text);
}

async function main() {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-cxapps-verify-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  const stub = await startStub(STUB_PORT);
  fs.writeFileSync(path.join(profile, 'settings.json'), JSON.stringify({
    serverUrl: stub.url, token: L.STUB_TOKEN, theme: 'dark', fontSize: 15, sidebarOpen: true,
    activityOpen: false, lastConversationId: null, mode: 'chat', layoutVersion: 1, window: { width: 1280, height: 860 },
  }));
  fs.writeFileSync(path.join(profile, 'walkthrough-state.json'),
    JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } }));

  // Launched here (not L.launchApp) so the MAIN process is inspectable too: the
  // connect flow swaps shell.openExternal there, so no real browser opens.
  const { spawn } = require('child_process');
  const logFd = fs.openSync(path.join(home, 'app.log'), 'a');
  const child = spawn(ELECTRON, [DESKTOP_DIR, `--remote-debugging-port=${PORT}`, `--inspect=${INSPECT_PORT}`], {
    env: { ...process.env, CFFIXED_USER_HOME: home }, stdio: ['ignore', logFd, logFd], detached: false,
  });
  const errors = [];
  try {
    const target = await L.waitForTarget(PORT);
    const ws = await L.connect(target.webSocketDebuggerUrl);
    const cdp = L.makeCdp(ws);
    cdp.on((m) => { if (m.method === 'Runtime.exceptionThrown') errors.push(J(m.params.exceptionDetails).slice(0, 300)); });
    await cdp.send('Runtime.enable');
    await cdp.send('Page.enable');
    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(cdp, () => !!window.AanyaConnectors && !!window.AanyaConnectorApps && !document.getElementById('app').hidden, null, 25000);

    // No real browser: replace shell.openExternal in the MAIN process.
    let mainCdp = null;
    let replaced = false;
    try {
      const list = await L.getJson(`http://127.0.0.1:${INSPECT_PORT}/json/list`);
      const mws = await L.connect(list[0].webSocketDebuggerUrl);
      mainCdp = L.makeCdp(mws);
      await mainCdp.send('Runtime.enable');
      const r = await mainCdp.send('Runtime.evaluate', {
        expression: "(() => { const req = (typeof require === 'function') ? require : process.mainModule.require.bind(process.mainModule); " +
          "const { shell } = req('electron'); global.__opened = []; " +
          "shell.openExternal = async (u) => { global.__opened.push(u); }; return String(shell.openExternal).includes('__opened'); })()",
        returnByValue: true,
        includeCommandLineAPI: true,
      });
      replaced = !!(r && r.result && r.result.value);
      if (!replaced) console.log('  main-process swap failed: ' + JSON.stringify(r).slice(0, 300));
    } catch (e) { console.log('  main-process inspector unavailable: ' + e.message); }
    const openedUrls = async () => {
      const r = await mainCdp.send('Runtime.evaluate', { expression: 'JSON.stringify(global.__opened)', returnByValue: true });
      return JSON.parse(r.result.value);
    };

    await cdp.evaluate(() => window.AanyaConnectors.open());
    let s = await waitFor(cdp, () => { const r = document.querySelectorAll('#aanya-cx-list .cx-app').length; return r ? true : null; });
    s = await cdp.evaluate(readApps);
    check('catalog: page one only (50 cards), not every page up front', s.cards.length === 50 && stub.log.filter((l) => l.startsWith('GET /connectors/apps?')).length === 1, s.cards.length + ' ' + J(stub.log));
    check('catalog: "Your apps" then "All apps"', J(s.subs) === J(['Your apps', 'All apps']) && J(s.yours) === J(['gmail', 'googlecalendar']) && s.all[0] === 'slack', J({ subs: s.subs, yours: s.yours, all: s.all.slice(0, 3) }));
    const top = s.cards.slice(0, 4);
    check('catalog: plain pills', J(top.map((c) => c.pill)) === J(['Connected', 'Expired', 'Not connected', 'Not connected']), J(top.map((c) => c.pill)));
    check('catalog: buttons per status', J(top.map((c) => c.buttons)) === J([['Disconnect'], ['Reconnect', 'Disconnect'], ['Connect'], ['Connect']]), J(top.map((c) => c.buttons)));
    check('catalog: logos are lazy <img> from logos.composio.dev, no slug in plain mode', s.cards.every((c) => c.img && !c.slugShown) &&
      await cdp.evaluate(() => Array.from(document.querySelectorAll('#aanya-cx-list img.cx-app-logo')).every((i) => i.loading === 'lazy')));
    check('catalog: "Show more" fallback present while more pages exist', s.more);
    await shot(cdp, 'cx-apps-list');

    // Infinite scroll: scrolling to the bottom pulls exactly the next page.
    await cdp.evaluate(() => { const b = document.getElementById('aanya-cx-body'); b.scrollTop = b.scrollHeight; });
    await L.sleep(100);
    await cdp.evaluate(() => { const b = document.getElementById('aanya-cx-body'); b.scrollTop = b.scrollHeight; });
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.count >= 99 || null);
    await L.sleep(300);
    s = await cdp.evaluate(readApps);
    const slugs = s.debug.slugs;
    check('scroll: page two appended (99 unique, the repeated app shown once)', slugs.length === 99 && new Set(slugs).size === 99, slugs.length + '/' + new Set(slugs).size);
    check('scroll: one request per page, no overlapping loads', stub.log.filter((l) => l.startsWith('GET /connectors/apps?')).length === 2, J(stub.log.filter((l) => l.startsWith('GET /connectors/apps?'))));
    const kept = await cdp.evaluate(() => { const c = document.querySelector('#aanya-cx-all .cx-chunk'); c.__mark = 1; return true; });
    await cdp.evaluate(() => { const b = document.getElementById('aanya-cx-body'); b.scrollTop = b.scrollHeight; });
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.count >= 131 || null);
    await L.sleep(300);
    s = await cdp.evaluate(readApps);
    check('scroll: last page appended, no more to load', s.debug.count === 131 && new Set(s.debug.slugs).size === 131 && !s.more && !s.debug.more, s.debug.count + ' more=' + s.more);
    check('scroll: earlier chunks were not rebuilt (appended, not re-rendered)', kept && await cdp.evaluate(() => document.querySelector('#aanya-cx-all .cx-chunk').__mark === 1));
    await cdp.evaluate(() => { document.getElementById('aanya-cx-body').scrollTop = 0; });
    // Cards scrolled far away were windowed out; wait for the top to be rebuilt.
    await waitFor(cdp, () => !!document.querySelector('[data-cx-app-card="perplexity"]') || null);
    s = await cdp.evaluate(readApps);
    check('no built-in connectors, and GET /connectors is never called', !stub.log.some((l) => /^GET \/connectors(\?|$)/.test(l)) &&
      !(await cdp.evaluate(() => !!document.querySelector('#aanya-connectors .cx-row'))), J(stub.log));
    check('search box visible', s.searchVisible);
    // Besides search, the only inputs allowed are account-name fields (a
    // label the person picks, e.g. "Work") — never a key, secret or token.
    check('only the search box and account-name fields are inputs (never a key field)',
      s.inputs.filter((i) => i.id === 'aanya-cx-search').length === 1 &&
      s.inputs.every((i) => i.id === 'aanya-cx-search' || (i.nameField && i.type === 'text')), J(s.inputs));
    check('description shown as a second line', s.cards[0].desc === 'Gmail for your work.', s.cards[0].desc);
    const px = s.cards.find((c) => c.slug === 'perplexity');
    check('a key app is labelled "Needs an API key"; sign-in apps are not', px && px.tag === 'Needs an API key' && s.cards[0].tag === null, J(px));

    // Search: "to" (slow, ~123 "Tool" apps) then "goo" (fast) — the stale
    // answer must not win.
    await typeSearch(cdp, 'to');
    await L.sleep(400);
    await typeSearch(cdp, 'goo');
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.query === 'goo' || null);
    await L.sleep(1800);
    s = await cdp.evaluate(readApps);
    check('search: newest query owns the list after the slow stale answer lands (and its page two loaded on its own)',
      s.debug.query === 'goo' && J(s.cards.map((c) => c.slug).sort()) === J(['googlecalendar', 'googledocs', 'googledrive', 'googlesheets']),
      J(s.debug) + J(s.cards.map((c) => c.slug)));
    check('search: results shown without any error/empty block', !(await cdp.evaluate(() => !!document.querySelector('#aanya-connectors .cx-state'))));
    check('search: "Show more" gone once the last page is in', !s.more && s.cards.length === 4, J(s.cards.map((c) => c.slug)));
    await typeSearch(cdp, 'zzzz');
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.query === 'zzzz' || null);
    s = await cdp.evaluate(readApps);
    check('search: no apps → one plain line', /No apps match/.test(s.empty || ''), s.empty);
    await cdp.evaluate(() => document.getElementById('aanya-cx-search-clear').click());
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.query === '' || null);

    // The filter: Needs a key → kind=api_key, list starts over.
    await cdp.evaluate(() => document.querySelector('#aanya-cx-filter [data-cx-kind="api_key"]').click());
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.kind === 'api_key' || null);
    s = await cdp.evaluate(readApps);
    check('filter "Needs a key": asks with kind=api_key and shows only key apps from page one',
      stub.log.some((l) => /^GET \/connectors\/apps\?kind=api_key&limit=50$/.test(l)) && s.cards.length === 50 && s.cards.every((c) => c.tag === 'Needs an API key'),
      s.cards.length + ' ' + J(stub.log.slice(-2)));
    check('filter: pressed state follows', await cdp.evaluate(() => document.querySelector('[data-cx-kind="api_key"]').getAttribute('aria-pressed') === 'true'));
    await cdp.evaluate(() => document.querySelector('#aanya-cx-filter [data-cx-kind="sign_in"]').click());
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.kind === 'sign_in' || null);
    s = await cdp.evaluate(readApps);
    check('filter "Sign in": only sign-in apps', s.cards.length > 0 && s.cards.every((c) => c.tag === null), s.cards.length);
    await cdp.evaluate(() => document.querySelector('#aanya-cx-filter [data-cx-kind=""]').click());
    await waitFor(cdp, () => (window.AanyaConnectors._debug().apps.kind === '' && window.AanyaConnectors._debug().apps.count === 50) || null);

    // Connect → link opened → poll → Connected.
    if (replaced) {
      // A key app: the hint comes BEFORE any link opens.
      await click(cdp, 'perplexity', 'connect');
      s = await cdp.evaluate(readApps);
      let pc = s.cards.find((c) => c.slug === 'perplexity');
      check('key app: Connect first shows the hint, nothing opened or POSTed yet',
        /API key from Perplexity/.test(pc.msg || '') && J(pc.buttons) === J(['Continue', 'Where do I find it?', 'Cancel']) &&
        !stub.log.some((l) => l.includes('perplexity/connect')) && (await openedUrls()).length === 0, J(pc));
      await shot(cdp, 'cx-apps-keyhint');
      await click(cdp, 'perplexity', 'key-help');
      check('key app: "Where do I find it?" opens the platform guide', J(await openedUrls()) === J(['https://docs.perplexity.ai/guides/getting-started']), J(await openedUrls()));
      await click(cdp, 'perplexity', 'continue');
      s = await waitFor(cdp, () => { const c = document.querySelector('[data-cx-app-card="perplexity"] .cx-app-msg.is-busy'); return c ? c.textContent : null; });
      check('key app: Continue opens the connect page and waits', /Finish connecting Perplexity on the connect page/.test(s || '') &&
        (await openedUrls()).includes('https://connect.composio.dev/link/lk_stub_perplexity'), s);
      await click(cdp, 'perplexity', 'cancel');

      await click(cdp, 'slack', 'connect');
      s = await waitFor(cdp, () => { const c = document.querySelector('[data-cx-app-card="slack"] .cx-app-msg'); return c ? c.textContent : null; });
      check('connect: "Finish signing in to Slack in your browser"', /Finish signing in to Slack in your browser/.test(s || ''), s);
      const opened = await openedUrls();
      check('connect: redirect_url opened via openExternal', opened[opened.length - 1] === 'https://connect.composio.dev/link/lk_stub_slack', J(opened));
      s = await cdp.evaluate(readApps);
      const slack = s.cards.find((c) => c.slug === 'slack');
      check('connect: waiting card has Cancel + Open again, pill "Waiting for you"', slack.pill === 'Waiting for you' && slack.buttons.includes('Cancel'), J(slack));
      const focused = await cdp.evaluate(() => document.activeElement && document.activeElement.getAttribute('data-cx-app-act'));
      check('connect: focus moves to Cancel', focused === 'cancel', focused);
      s = await waitFor(cdp, () => { const c = document.querySelector('[data-cx-app-card="slack"] .cx-pill'); return c && c.textContent === 'Connected' ? c.textContent : null; }, null, 12000);
      check('connect: polling flips to Connected', s === 'Connected', s);
      s = await cdp.evaluate(readApps);
      check('connect: connected card offers Disconnect', J(s.cards.find((c) => c.slug === 'slack').buttons) === J(['Disconnect']));
      check('connect: polled GET /connectors/apps/slack', stub.log.filter((l) => l === 'GET /connectors/apps/slack').length >= 2, J(stub.log.slice(-6)));

      // Cancel stops polling.
      stub.pollsUntilConnected = 999;
      await click(cdp, 'notion', 'connect');
      await L.sleep(300);
      await click(cdp, 'notion', 'cancel');
      const n0 = stub.log.length;
      await L.sleep(4000);
      check('cancel: no more polls after Cancel', stub.log.slice(n0).filter((l) => l.includes('/notion')).length === 0, J(stub.log.slice(n0)));
      s = await cdp.evaluate(readApps);
      check('cancel: card back to Connect', s.cards.find((c) => c.slug === 'notion').buttons[0] === 'Connect', J(s.cards.find((c) => c.slug === 'notion')));

      // Connect failing: plain words, no server text.
      stub.connectFails = true;
      await click(cdp, 'notion', 'connect');
      s = await waitFor(cdp, () => { const c = document.querySelector('[data-cx-app-card="notion"] .cx-app-msg.is-error'); return c ? c.textContent : null; });
      check('connect error: plain sentence, no server detail', !!s && !/Composio|502|trace/.test(s), s);
      stub.connectFails = false;
    } else {
      console.log('  SKIP connect flow: shell.openExternal could not be replaced; not opening a real browser.');
    }

    // Disconnect needs a confirmation.
    await click(cdp, 'gmail', 'ask-disconnect');
    s = await cdp.evaluate(readApps);
    const gm = s.cards.find((c) => c.slug === 'gmail');
    check('disconnect: inline confirm (Cancel / Disconnect), no request yet', J(gm.buttons) === J(['Cancel', 'Disconnect']) && !stub.log.some((l) => l.includes('gmail/disconnect')), J(gm));
    await click(cdp, 'gmail', 'disconnect');
    s = await waitFor(cdp, () => { const c = document.querySelector('[data-cx-app-card="gmail"] .cx-pill'); return c && c.textContent === 'Not connected' ? c.textContent : null; });
    check('disconnect: POSTed and the card reads Not connected', s === 'Not connected' && stub.log.includes('POST /connectors/apps/gmail/disconnect'));

    // Windowing at the real catalog's size: scroll through all 1,518 apps.
    stub.big = true;
    stub.apps = bigCatalog();
    await cdp.evaluate(() => window.AanyaConnectors.close());
    await cdp.evaluate(() => window.AanyaConnectors.open());
    await waitFor(cdp, () => window.AanyaConnectors._debug().apps.count >= 50 || null);
    const heap0 = await cdp.evaluate(() => (performance.memory || {}).usedJSHeapSize || 0);
    const domCount = () => ({
      cards: document.querySelectorAll('#aanya-cx-list .cx-app').length,
      imgs: document.querySelectorAll('#aanya-cx-list img').length,
      nodes: document.querySelectorAll('#aanya-cx-list *').length,
      count: window.AanyaConnectors._debug().apps.count,
    });
    let maxCards = 0, maxImgs = 0, maxNodes = 0, d = null;
    for (let i = 0; i < 200; i++) {
      await cdp.evaluate(() => { const b = document.getElementById('aanya-cx-body'); b.scrollTop = b.scrollHeight; });
      await L.sleep(120);
      d = await cdp.evaluate(domCount);
      maxCards = Math.max(maxCards, d.cards); maxImgs = Math.max(maxImgs, d.imgs); maxNodes = Math.max(maxNodes, d.nodes);
      if (d.count >= 1518 && !(await cdp.evaluate(() => window.AanyaConnectors._debug().apps.more))) break;
    }
    const dbg = await cdp.evaluate(() => window.AanyaConnectors._debug().apps);
    check('windowing: all 1,518 apps load as you scroll, each once', dbg.count === 1518 && new Set(dbg.slugs).size === 1518, J({ count: dbg.count, more: dbg.more, loadingMore: dbg.loadingMore, moreFailed: dbg.moreFailed, chunks: dbg.chunks, live: dbg.liveChunks }));
    check('windowing: the page never holds more than ~250 cards', maxCards <= 250, `max cards on page ${maxCards}`);
    check('windowing: logo images are dropped with their cards', maxImgs <= 250, `max imgs ${maxImgs}`);
    check('windowing: most chunks are blanks once scrolled past', dbg.chunks >= 45 && dbg.liveChunks <= 8, `${dbg.liveChunks}/${dbg.chunks} live`);
    const heap1 = await cdp.evaluate(() => (performance.memory || {}).usedJSHeapSize || 0);
    console.log(`        (page elements max ${maxNodes}; JS heap ${(heap0 / 1e6).toFixed(1)} MB -> ${(heap1 / 1e6).toFixed(1)} MB)`);
    // Back to the top: the first cards are rebuilt from state.
    await cdp.evaluate(() => { document.getElementById('aanya-cx-body').scrollTop = 0; });
    const back = await waitFor(cdp, () => !!document.querySelector('[data-cx-app-card="big0001"]') || null);
    check('windowing: scrolling back up rebuilds the first cards', !!back);
    // A card in the middle of connecting is never dropped while scrolled away.
    if (replaced) {
      await click(cdp, 'big0004', 'connect');
      await waitFor(cdp, () => /Finish/.test((document.querySelector('[data-cx-app-card="big0004"] .cx-app-msg') || {}).textContent || '') || null);
      await cdp.evaluate(() => { const b = document.getElementById('aanya-cx-body'); b.scrollTop = b.scrollHeight; });
      await L.sleep(600);
      check('windowing: a card mid-connect stays on the page while scrolled away',
        await cdp.evaluate(() => !!document.querySelector('[data-cx-app-card="big0004"] [data-cx-app-act="cancel"]')));
      await cdp.evaluate(() => document.querySelector('[data-cx-app-card="big0004"] [data-cx-app-act="cancel"]').click());
    }
    stub.big = false;
    stub.apps = catalog();

    // Older server (404) and Composio not configured: section hidden, the rest works.
    for (const mode of ['404', 'unconfigured']) {
      stub.mode = mode;
      await cdp.evaluate(() => window.AanyaConnectors.close());
      await cdp.evaluate(() => window.AanyaConnectors.open());
      await waitFor(cdp, () => window.AanyaConnectors._debug().apps.status === 'unavailable' || null);
      s = await cdp.evaluate(readApps);
      const st = await cdp.evaluate(() => (document.querySelector('#aanya-connectors .cx-state-title') || {}).textContent || null);
      check(`${mode}: a calm "Not available yet" state, no list`, st === 'Not available yet' && s.cards.length === 0, J({ st, d: s.debug }));
    }
    stub.mode = 'ok';

    check('no renderer exceptions', errors.length === 0, errors.join(' | '));
    ws.close();
  } finally {
    await L.quitApp(child, PORT, profile);
    await stub.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  const bad = results.filter((r) => !r.ok);
  console.log(`\n${results.length - bad.length}/${results.length} checks passed`);
  process.exit(bad.length ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(2); });
