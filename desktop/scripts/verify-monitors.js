#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL Electron app over CDP on an ISOLATED profile and verifies
 * the Monitors surface (both halves of GET /monitors) plus the shared sidebar
 * rhythm with Connectors.
 *
 *   node scripts/verify-monitors.js [--out /tmp/aanya-monitors]
 *
 * ISOLATION: CFFIXED_USER_HOME is an absolute temp dir (main.js hard-sets
 * userData, so --user-data-dir is not enough; a relative value falls back to
 * the real profile). The script only kills the pid it launched.
 */

const { execSync } = require('child_process');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const OUT = path.resolve(arg('out', '/tmp/aanya-monitors'));
const PORT = Number(arg('port', 9361));
const STUB_PORT = Number(arg('stub-port', 8811));
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;
const STUB_TOKEN = L.STUB_TOKEN;

const results = [];
const report = { version: PKG_VERSION, checks: [], observed: {}, screenshots: [] };

function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  report.checks.push({ name, ok, detail: detail === undefined ? undefined : String(detail) });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail !== undefined && !ok ? `\n        -> ${detail}` : ''}`);
  return ok;
}
const log = (m) => console.log(`  ${m}`);
const J = (v) => JSON.stringify(v);

const NOW = Date.now();
const iso = (deltaMs) => new Date(NOW + deltaMs).toISOString();

function watcherRow(over = {}) {
  return {
    id: 4,
    name: 'Ishita inbox',
    type: 'gmail_imap',
    status: 'running',
    created_at: iso(-86400000 * 12),
    last_event_at: iso(-8 * 60000),
    last_error: null,
    event_count: 3,
    last_summary: 'New mail from Ishita',
    ...over,
  };
}

function scheduledRow(over = {}) {
  return {
    id: 20,
    kind: 'schedule',
    name: 'Ishita email monitor (every 10 min)',
    type: 'interval',
    cadence: 'every 10 minute(s)',
    status: 'enabled',
    created_at: iso(-86400000 * 20),
    next_run_at: iso(9 * 60000),
    last_run_at: iso(-4 * 60000),
    run_count: 48,
    last_summary: '2 new emails from Ishita',
    ...over,
  };
}

function watcherEvents() {
  return [
    {
      id: 101, at: iso(-8 * 60000), kind: 'gmail_imap',
      title: 'New mail from Ishita', summary: 'Subject: the defense deck',
      found: true, task_id: null, task_status: null,
    },
    {
      id: 100, at: iso(-26 * 3600000), kind: 'gmail_imap',
      title: 'Inbox quiet', summary: 'No new messages',
      found: false, task_id: null, task_status: null,
    },
  ];
}

function scheduledRuns() {
  return [
    {
      id: 901, at: iso(-4 * 60000), kind: 'schedule',
      title: '2 new emails from Ishita', summary: '2 new emails from Ishita',
      found: true, status: 'done', task_id: null, task_status: 'done',
    },
    {
      id: 900, at: iso(-3 * 3600000), kind: 'schedule',
      title: 'Inbox unchanged', summary: 'Inbox unchanged',
      found: false, status: 'done', task_id: null, task_status: 'done',
    },
    {
      id: 899, at: iso(-26 * 3600000), kind: 'schedule',
      title: 'Could not reach the mailbox', summary: 'Could not reach the mailbox',
      found: false, status: 'failed', task_id: null, task_status: 'failed',
    },
  ];
}

const NOTE_SCHED = 'schedule store unreachable, so scheduled monitors could not be read: connection refused';
const NOTE_WATCH = 'watcher store unreachable, so monitors could not be read: connection refused';

function payloadFor(scenario) {
  if (scenario === 'sched-down') {
    return {
      monitors: [watcherRow()],
      scheduled: [],
      degraded: true,
      daemon: true,
      note: NOTE_SCHED,
    };
  }
  if (scenario === 'watch-down') {
    return {
      monitors: [],
      scheduled: [scheduledRow()],
      degraded: true,
      daemon: false,
      note: NOTE_WATCH,
    };
  }
  if (scenario === 'collide') {
    return {
      monitors: [watcherRow({ id: 20, name: 'Watcher twenty' })],
      scheduled: [scheduledRow({ id: 20, name: 'Schedule twenty' })],
      degraded: false,
      daemon: true,
      note: null,
    };
  }
  return {
    monitors: [watcherRow()],
    scheduled: [scheduledRow()],
    degraded: false,
    daemon: true,
    note: null,
  };
}

function startStub(port) {
  const logLines = [];
  const stub = { scenario: 'both', paths: [] };
  const wss = new WebSocket.Server({ noServer: true });
  const convos = [
    { id: 'c-one', title: 'Quarterly report review', updated_at: iso(-3600000), kind: 'conversation' },
    { id: 'c-two', title: 'Design review thread', updated_at: iso(-7200000), kind: 'conversation' },
  ];
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    const auth = req.headers.authorization === `Bearer ${STUB_TOKEN}`;
    logLines.push({ method: req.method, path: url.pathname });
    const json = (code, obj) => {
      const b = Buffer.from(JSON.stringify(obj));
      res.writeHead(code, { 'content-type': 'application/json', 'content-length': b.length });
      res.end(b);
    };
    if (url.pathname === '/health') return json(200, { status: 'ok', started_at: iso(0), commit: 'stub' });
    if (!auth) return json(401, { detail: 'invalid token' });
    if (url.pathname === '/auth/whoami') {
      return json(200, { user: { id: 'u-verify', email: 'verify@example.com', name: 'Verify Bot', role: 'user' }, session: {} });
    }
    if (url.pathname === '/conversations' && req.method === 'GET') {
      return json(200, { conversations: convos, total: convos.length, has_more: false });
    }
    if (/^\/conversations\/[^/]+\/messages$/.test(url.pathname)) {
      return json(200, { messages: [], processing: false });
    }
    if (url.pathname === '/tasks') return json(200, { tasks: [] });
    if (url.pathname === '/connectors' && req.method === 'GET') {
      return json(200, {
        connectors: [{
          id: 'google', name: 'Google', blurb: 'Gmail, Calendar and Meet', category: 'Email & Calendar',
          auth: 'oauth', status: 'disconnected', status_detail: null, accounts: [], fields: [],
          actions: { start_auth: true, complete_auth: true, set_credentials: false, disconnect: true },
          docs: null,
        }],
      });
    }
    if (url.pathname === '/monitors' && req.method === 'GET') {
      stub.paths.push('GET /monitors');
      return json(200, payloadFor(stub.scenario));
    }
    let m = /^\/monitors\/scheduled\/(\d+)$/.exec(url.pathname);
    if (m && req.method === 'GET') {
      stub.paths.push(`GET /monitors/scheduled/${m[1]}`);
      const id = Number(m[1]);
      const row = (payloadFor(stub.scenario).scheduled || []).find((s) => s.id === id) || scheduledRow({ id });
      const runs = scheduledRuns();
      return json(200, {
        monitor: row,
        runs,
        run_count: row.run_count,
        degraded: false,
        note: null,
      });
    }
    m = /^\/monitors\/(\d+)$/.exec(url.pathname);
    if (m && req.method === 'GET') {
      stub.paths.push(`GET /monitors/${m[1]}`);
      const id = Number(m[1]);
      const row = (payloadFor(stub.scenario).monitors || []).find((w) => w.id === id) || watcherRow({ id });
      return json(200, {
        monitor: row,
        events: watcherEvents(),
        degraded: false,
        daemon: true,
        note: null,
      });
    }
    return json(404, { detail: `stub: not implemented ${req.method} ${url.pathname}` });
  });
  const sockets = new Set();
  server.on('connection', (sock) => { sockets.add(sock); sock.on('close', () => sockets.delete(sock)); });
  server.on('upgrade', (req, socket, head) => {
    if (!req.url.startsWith('/ws')) { socket.destroy(); return; }
    wss.handleUpgrade(req, socket, head, (ws) => {
      ws.send(JSON.stringify({ type: 'hello' }));
      ws.send(JSON.stringify({ type: 'snapshot', tasks: [], activity_backfill: [], aanya_busy: false }));
    });
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => {
      stub.url = `http://127.0.0.1:${port}`;
      stub.httpLog = logLines;
      stub.close = () => new Promise((r) => {
        wss.clients.forEach((c) => c.terminate());
        for (const s of sockets) s.destroy();
        const t = setTimeout(r, 2000);
        server.close(() => { clearTimeout(t); r(); });
      });
      resolve(stub);
    });
  });
}

function makeEnv() {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-mon-verify-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile, settings: path.join(profile, 'settings.json') };
}

function seedProfile(env, stub) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  fs.writeFileSync(env.settings, `${JSON.stringify({
    serverUrl: stub.url, token: STUB_TOKEN, theme: 'dark', fontSize: 15,
    sidebarOpen: true, activityOpen: false, lastConversationId: null, mode: 'chat',
    layoutVersion: 1, window: { width: 1280, height: 820 },
  }, null, 2)}\n`);
  fs.writeFileSync(path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } })}\n`);
}

async function startApp(env) {
  const child = L.launchApp({
    electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home: env.home, port: PORT,
    logFile: path.join(env.home, 'app.log'),
  });
  const target = await L.waitForTarget(PORT);
  const ws = await L.connect(target.webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);
  const errors = [];
  cdp.on((m) => {
    if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 500));
    if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') {
      const t = String(m.params.entry.text || '');
      if (!/Content Security Policy/i.test(t)) errors.push(`console: ${t}`.slice(0, 400));
    }
  });
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  await cdp.send('Log.enable');
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await cdp.send('Page.bringToFront');
  return { child, ws, cdp, errors };
}

async function stopApp(env, app) {
  try { app.ws.close(); } catch { /* ignore */ }
  const how = await L.quitApp(app.child, PORT, env.profile);
  await L.sleep(400);
  // Helpers can outlive the parent. Kill only processes whose command line
  // carries THIS instance's debugging port — never a pattern that could match
  // another Electron app.
  try {
    const pids = execSync(`lsof -nP -tiTCP:${PORT} -sTCP:LISTEN || true`, { encoding: 'utf8' }).trim();
    for (const pid of pids.split(/\s+/).filter(Boolean)) {
      try { process.kill(Number(pid), 'SIGKILL'); } catch { /* gone */ }
    }
  } catch { /* ignore */ }
  return how;
}

async function bootApp(cdp) {
  await cdp.send('Page.reload', { ignoreCache: true });
  const t0 = Date.now();
  while (Date.now() - t0 < 25000) {
    const ready = await cdp.evaluate(() => {
      const app = document.getElementById('app');
      const convo = document.querySelector('#convo-list .convo-item');
      return !!app && !app.hidden
        && !!window.AanyaMonitors && window.AanyaMonitors.__installed
        && !!window.AanyaConnectors && window.AanyaConnectors.__installed
        && !!document.getElementById('aanya-mon-nav-item')
        && !!document.getElementById('aanya-cx-nav-item')
        && !!convo;
    });
    if (ready) return true;
    await L.sleep(200);
  }
  return false;
}

async function clickEl(cdp, sel) {
  const r = await cdp.evaluate((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    const b = e.getBoundingClientRect();
    if (!b.width || !b.height) return null;
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  }, sel);
  if (!r) throw new Error(`no visible element for ${sel}`);
  await cdp.click(r.x, r.y);
  await L.sleep(180);
}

const measureSidebar = () => {
  const round1 = (n) => Math.round(n * 10) / 10;
  const box = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {
      left: round1(r.left), top: round1(r.top),
      width: round1(r.width), height: round1(r.height),
      bottom: round1(r.bottom),
    };
  };
  const gap = (a, b) => (a && b) ? round1(b.top - a.bottom) : null;
  const app = document.getElementById('app');
  const mon = document.getElementById('aanya-mon-nav-item');
  const cx = document.getElementById('aanya-cx-nav-item');
  const search = document.getElementById('convo-filter');
  const searchWrap = document.querySelector('#sidebar .sidebar-search');
  const items = Array.from(document.querySelectorAll('#convo-list .convo-item'));
  const convo = items[0] || null;
  const group = document.querySelector('#convo-list .convo-group');
  const monIcon = mon && mon.querySelector('.mon-nav-icon');
  const cxIcon = cx && cx.querySelector('.cx-nav-icon');
  const monLabel = mon && mon.querySelector('.mon-nav-label');
  const cxLabel = cx && cx.querySelector('.cx-nav-label');
  const title = convo && convo.querySelector('.ci-title');
  const mb = box(mon); const cb = box(cx); const sb = box(search); const vb = box(convo);
  const gb = box(group);
  const sbWrap = document.getElementById('sidebar');
  return {
    collapsed: !!(app && app.classList.contains('sidebar-collapsed')),
    office: !!(app && app.classList.contains('mode-office')),
    sidebarWidth: sbWrap ? round1(sbWrap.getBoundingClientRect().width) : null,
    placeholder: search ? search.getAttribute('placeholder') : null,
    mon: mb, cx: cb, search: sb, convo: vb,
    gapMonCx: gap(mb, cb),
    gapCxSearch: gap(cb, sb),
    gapSearchGroup: gap(sb, gb),
    gapSearchConvo: gap(sb, vb),
    gapConvos: items.length >= 2 ? gap(box(items[0]), box(items[1])) : null,
    monIconLeft: monIcon ? round1(monIcon.getBoundingClientRect().left) : null,
    cxIconLeft: cxIcon ? round1(cxIcon.getBoundingClientRect().left) : null,
    monLabelLeft: monLabel ? round1(monLabel.getBoundingClientRect().left) : null,
    cxLabelLeft: cxLabel ? round1(cxLabel.getBoundingClientRect().left) : null,
    convoTextLeft: title ? round1(title.getBoundingClientRect().left) : null,
    monNavPad: document.getElementById('aanya-mon-nav') ? getComputedStyle(document.getElementById('aanya-mon-nav')).padding : null,
    cxNavPad: document.getElementById('aanya-cx-nav') ? getComputedStyle(document.getElementById('aanya-cx-nav')).padding : null,
    searchPad: searchWrap ? getComputedStyle(searchWrap).padding : null,
    convoListPad: document.getElementById('convo-list') ? getComputedStyle(document.getElementById('convo-list')).padding : null,
  };
};

function round1(n) { return Math.round(n * 10) / 10; }

function assertRhythm(label, g) {
  log(`${label} geometry ${J(g)}`);
  if (!g || g.collapsed || (g.sidebarWidth !== null && g.sidebarWidth < 8)) {
    check(`${label}: sidebar is collapsed (width ~0), rhythm not asserted on a hidden rail`,
      g && g.collapsed && g.sidebarWidth < 8, J({ collapsed: g && g.collapsed, sidebarWidth: g && g.sidebarWidth }));
    return;
  }
  const near = (a, b, tol, name) => check(
    `${label}: ${name}`,
    a !== null && b !== null && Math.abs(a - b) <= tol,
    `${a} vs ${b}`,
  );
  near(g.mon && g.mon.height, 36, 0.6, 'Monitors row height is 36 (matches .convo-item)');
  near(g.cx && g.cx.height, g.mon && g.mon.height, 0.6, 'Connectors row height matches Monitors');
  near(g.convo && g.convo.height, g.mon && g.mon.height, 0.6, 'conversation row height matches Monitors');
  near(g.cx && g.cx.left, g.mon && g.mon.left, 1, 'Connectors left inset matches Monitors');
  near(g.convo && g.convo.left, g.mon && g.mon.left, 1, 'conversation row left inset matches Monitors');
  near(g.cx && g.cx.width, g.mon && g.mon.width, 1, 'Connectors width matches Monitors');
  near(g.convo && g.convo.width, g.mon && g.mon.width, 1, 'conversation row width matches Monitors');
  near(g.cxIconLeft, g.monIconLeft, 1, 'icon left edges align');
  near(g.cxLabelLeft, g.monLabelLeft, 1, 'label left edges align');
  const monInset = g.mon && g.monIconLeft !== null ? round1(g.monIconLeft - g.mon.left) : null;
  const convoInset = g.convo && g.convoTextLeft !== null ? round1(g.convoTextLeft - g.convo.left) : null;
  near(monInset, convoInset, 1, 'Monitors icon inset matches conversation title inset');
  // Nav rows are siblings of the conversation rows (1px apart). The search field
  // is the separator: the empty gap above it and the empty gap down to the
  // day-group label should match, and neither is a stack of two paddings.
  check(`${label}: Monitors→Connectors matches the gap between conversation rows`,
    typeof g.gapMonCx === 'number' && typeof g.gapConvos === 'number' && Math.abs(g.gapMonCx - g.gapConvos) <= 1.5,
    J({ gapMonCx: g.gapMonCx, gapConvos: g.gapConvos }));
  check(`${label}: gap above the search field matches the gap down to the day group`,
    typeof g.gapCxSearch === 'number' && typeof g.gapSearchGroup === 'number'
      && g.gapCxSearch >= 8 && g.gapCxSearch <= 16
      && Math.abs(g.gapCxSearch - g.gapSearchGroup) <= 2,
    J({ gapCxSearch: g.gapCxSearch, gapSearchGroup: g.gapSearchGroup, gapSearchConvo: g.gapSearchConvo }));
  check(`${label}: search placeholder is unchanged`, g.placeholder === 'Search conversations', J(g.placeholder));
}

const readList = () => {
  const backs = (function () {
    const ids = ['aanya-mon-back', 'aanya-mon-back2'];
    return ids.map((id) => {
      const e = document.getElementById(id);
      if (!e) return { id, present: false, visible: false, text: '' };
      const r = e.getBoundingClientRect();
      const cs = getComputedStyle(e);
      const visible = cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
      return {
        id, present: true, visible, hiddenAttr: !!e.hidden, display: cs.display,
        text: (e.textContent || '').replace(/\s+/g, ' ').trim(),
        aria: e.getAttribute('aria-label'),
      };
    });
  })();
  const badge = document.getElementById('aanya-mon-nav-count');
  const rows = Array.from(document.querySelectorAll('#aanya-monitors .mon-row')).map((r) => ({
    id: r.getAttribute('data-mon-id'),
    kind: r.getAttribute('data-mon-kind'),
    title: (r.querySelector('.mon-row-title') || {}).textContent || '',
    meta: (r.querySelector('.mon-row-meta') || {}).textContent || '',
    count: (r.querySelector('.mon-row-count') || {}).textContent || '',
  }));
  return {
    headTitle: (document.getElementById('aanya-mon-head-title') || {}).textContent || '',
    headSub: (document.getElementById('aanya-mon-head-sub') || {}).textContent || '',
    badge: badge && !badge.hidden ? badge.textContent : null,
    badgeTitle: badge ? badge.getAttribute('title') : null,
    rows,
    notice: (document.querySelector('#aanya-monitors .mon-notice') || {}).textContent || null,
    emptyTitle: (document.querySelector('#aanya-monitors .mon-state-title') || {}).textContent || null,
    backs,
  };
};

const readDetail = () => {
  const backs = ['aanya-mon-back', 'aanya-mon-back2'].map((id) => {
    const e = document.getElementById(id);
    if (!e) return { id, present: false, visible: false, text: '' };
    const r = e.getBoundingClientRect();
    const cs = getComputedStyle(e);
    const visible = cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
    return {
      id, present: true, visible, hiddenAttr: !!e.hidden, display: cs.display,
      text: (e.textContent || '').replace(/\s+/g, ' ').trim(),
      aria: e.getAttribute('aria-label'),
    };
  });
  return {
  headTitle: (document.getElementById('aanya-mon-head-title') || {}).textContent || '',
  headSub: (document.getElementById('aanya-mon-head-sub') || {}).textContent || '',
  cardName: (document.querySelector('#aanya-monitors .mon-card-name') || {}).textContent || '',
  cardMeta: (document.querySelector('#aanya-monitors .mon-card-meta') || {}).textContent || '',
  facts: Array.from(document.querySelectorAll('#aanya-monitors .mon-fact')).map((f) => ({
    n: (f.querySelector('.mon-fact-n') || {}).textContent || '',
    l: (f.querySelector('.mon-fact-l') || {}).textContent || '',
  })),
  days: Array.from(document.querySelectorAll('#aanya-monitors .mon-day')).map((e) => e.textContent),
  groups: Array.from(document.querySelectorAll('#aanya-monitors .mon-group')).map((g) => ({
    verdict: (g.querySelector('.mon-verdict') || {}).textContent || '',
    status: (g.querySelector('.mon-run-status') || {}).textContent || '',
    ago: (g.querySelector('.mon-group-ago') || {}).textContent || '',
    abs: (g.querySelector('.mon-group-abs') || {}).textContent || '',
    summary: (g.querySelector('.mon-group-summary') || {}).textContent || '',
    title: (g.querySelector('.mon-group-title') || {}).textContent || '',
  })),
    backs,
    notice: (document.querySelector('#aanya-monitors .mon-notice') || {}).textContent || null,
  };
};

async function openMonitors(cdp) {
  await cdp.evaluate(() => window.AanyaMonitors.open());
  const t0 = Date.now();
  while (Date.now() - t0 < 8000) {
    const st = await cdp.evaluate(() => {
      const d = window.AanyaMonitors._debug();
      return { open: d.open, listStatus: d.listStatus };
    });
    if (st.open && st.listStatus !== 'loading' && st.listStatus !== 'idle') return st;
    await L.sleep(120);
  }
  throw new Error('monitors list never finished loading');
}

async function waitDetail(cdp) {
  const t0 = Date.now();
  while (Date.now() - t0 < 8000) {
    const st = await cdp.evaluate(() => window.AanyaMonitors._debug().detailStatus);
    if (st === 'ready' || st === 'error') return st;
    await L.sleep(120);
  }
  throw new Error('monitor detail never finished loading');
}

async function shot(cdp, name) {
  const dims = await cdp.evaluate(() => ({ w: innerWidth, h: innerHeight }));
  const res = await cdp.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: dims.w, height: dims.h, scale: 1 } });
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  report.screenshots.push(file);
  log(`shot -> ${file}`);
}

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
  if (!fs.existsSync(ELECTRON)) throw new Error(`electron binary missing: ${ELECTRON}`);
  if (listeners(PORT)) throw new Error(`port ${PORT} is already in use — pass --port`);
  if (listeners(STUB_PORT)) throw new Error(`stub port ${STUB_PORT} is already in use — pass --stub-port`);
  const realBefore = realProfileStamps();
  const env = makeEnv();
  const stub = await startStub(STUB_PORT);
  log(`isolated HOME: ${env.home}`);
  log(`stub server: ${stub.url}`);
  report.isolatedHome = env.home;
  let failed = false;
  let app = null;
  try {
    seedProfile(env, stub);
    app = await startApp(env);
    const booted = await bootApp(app.cdp);
    check('app booted with Monitors, Connectors, and a conversation row', booted);
    if (!booted) throw new Error('boot timed out');

    // ── defect 3: measure the sidebar before opening any surface ──
    const expandedChat = await app.cdp.evaluate(measureSidebar);
    report.observed.expandedChat = expandedChat;
    assertRhythm('expanded chat', expandedChat);
    await shot(app.cdp, 'sidebar-expanded-chat');

    await clickEl(app.cdp, '#btn-sidebar-collapse');
    await L.sleep(280);
    const collapsedChat = await app.cdp.evaluate(measureSidebar);
    report.observed.collapsedChat = collapsedChat;
    log(`collapsed chat ${J(collapsedChat)}`);
    assertRhythm('collapsed chat', collapsedChat);

    await clickEl(app.cdp, '#btn-sidebar-toggle');
    await L.sleep(280);
    const reexpanded = await app.cdp.evaluate(measureSidebar);
    report.observed.reexpandedChat = reexpanded;
    assertRhythm('re-expanded chat', reexpanded);

    await clickEl(app.cdp, '#btn-office');
    await L.sleep(250);
    const office = await app.cdp.evaluate(measureSidebar);
    report.observed.expandedOffice = office;
    assertRhythm('expanded office', office);
    await shot(app.cdp, 'sidebar-expanded-office');

    await clickEl(app.cdp, '#btn-sidebar-collapse');
    await L.sleep(280);
    const collapsedOffice = await app.cdp.evaluate(measureSidebar);
    report.observed.collapsedOffice = collapsedOffice;
    log(`collapsed office ${J(collapsedOffice)}`);
    assertRhythm('collapsed office', collapsedOffice);
    await clickEl(app.cdp, '#btn-sidebar-toggle');
    await L.sleep(220);
    await clickEl(app.cdp, '#btn-office-back');
    await L.sleep(200);

    // ── defect 1: both halves ──
    stub.paths.length = 0;
    stub.scenario = 'both';
    await openMonitors(app.cdp);
    let list = await app.cdp.evaluate(readList);
    report.observed.bothList = list;
    log(`BOTH list ${J(list)}`);
    await shot(app.cdp, 'monitors-both');
    const titles = list.rows.map((r) => r.title);
    check('list shows the watcher', titles.includes('Ishita inbox'), J(titles));
    check('list shows the scheduled monitor', titles.includes('Ishita email monitor (every 10 min)'), J(titles));
    const sched = list.rows.find((r) => r.kind === 'schedule');
    check('scheduled row says how often it checks, in plain words',
      !!sched && /Checks every 10 minutes/.test(sched.meta) && !/\(s\)|Scheduled/.test(sched.meta),
      sched ? sched.meta : 'no schedule row');
    check('scheduled row shows on/paused, next check, last checked, and check count',
      !!sched && /^On/.test(sched.meta) && /next check /.test(sched.meta) && /last checked /.test(sched.meta) && sched.count === '48 checks',
      sched ? J({ meta: sched.meta, count: sched.count }) : 'no schedule row');
    const watch = list.rows.find((r) => r.kind === 'watcher');
    check('watcher row says it alerts right away (no watcher / push jargon)',
      !!watch && /Alerts you right away/.test(watch.meta) && !/watcher|instant push/i.test(watch.meta),
      watch ? watch.meta : 'no watcher row');
    check('sidebar badge counts both halves', list.badge === '2', J(list.badge));
    check('list header counts monitors in plain words',
      /^2 monitors$/.test(list.headSub), J(list.headSub));

    stub.paths.length = 0;
    await clickEl(app.cdp, '#aanya-monitors .mon-row');
    await waitDetail(app.cdp);
    const firstDetail = await app.cdp.evaluate(readDetail);
    report.observed.firstDetail = { title: firstDetail.headTitle, card: firstDetail.cardName, backs: firstDetail.backs, paths: stub.paths.slice() };
    log(`FIRST detail title=${J(firstDetail.headTitle)} backs=${J(firstDetail.backs)} paths=${J(stub.paths)}`);
    await shot(app.cdp, 'monitors-first-detail');
    await app.cdp.evaluate(() => {
      const b = document.getElementById('aanya-mon-back');
      if (b) b.click();
    });
    await L.sleep(200);

    stub.paths.length = 0;
    const schedRow = await app.cdp.evaluate(() => !!document.querySelector('#aanya-monitors .mon-row[data-mon-kind="schedule"]'));
    if (!schedRow) {
      check('scheduled row is in the DOM so it can be opened', false, 'no [data-mon-kind=schedule] row');
    } else {
    await clickEl(app.cdp, '#aanya-monitors .mon-row[data-mon-kind="schedule"]');
    await waitDetail(app.cdp);
    let detail = await app.cdp.evaluate(readDetail);
    report.observed.scheduleDetail = detail;
    report.observed.schedulePaths = stub.paths.slice();
    log(`SCHEDULE detail ${J(detail)}`);
    log(`paths ${J(stub.paths)}`);
    await shot(app.cdp, 'monitors-schedule-detail');
    check('opening a scheduled monitor hits /monitors/scheduled/{id}',
      stub.paths.includes('GET /monitors/scheduled/20'), J(stub.paths));
    check('opening a scheduled monitor does not use the watcher route',
      !stub.paths.some((p) => p === 'GET /monitors/20'), J(stub.paths));
    check('scheduled detail title is the schedule name',
      detail.cardName === 'Ishita email monitor (every 10 min)' && detail.headTitle === detail.cardName,
      J({ card: detail.cardName, head: detail.headTitle }));
    check('scheduled detail says how often it checks',
      /Checks every 10 minutes/.test(detail.headSub + detail.cardMeta),
      J({ meta: detail.cardMeta, sub: detail.headSub }));
    const factText = detail.facts.map((f) => `${f.n} ${f.l}`).join(' | ');
    check('scheduled detail facts include the real run count (48), not just the page of runs',
      detail.facts.some((f) => f.n === '48'), factText);
    check('runs are newest first and grouped by day',
      detail.days[0] === 'Today' && detail.days.includes('Yesterday')
      && detail.groups[0] && /2 new emails/.test(detail.groups[0].summary || detail.groups[0].title),
      J({ days: detail.days, first: detail.groups[0] }));
    check('each run shows outcome status, found-or-not, a time, and a summary',
      detail.groups.length >= 3
      && detail.groups.some((g) => !g.status && g.verdict === 'Found something' && g.ago && g.abs && /2 new emails/.test(g.summary))
      && detail.groups.some((g) => !g.status && g.verdict === 'Nothing new')
      && detail.groups.some((g) => /Couldn.t check/.test(g.status) && /Could not reach/.test(g.summary)),
      J(detail.groups));

    // ── defect 2: one back control ──
    const visibleMonBacks = detail.backs.filter((b) => b.visible);
    report.observed.monBacks = detail.backs;
    log(`mon backs ${J(detail.backs)}`);
    check('Monitors detail has exactly one visible back control', visibleMonBacks.length === 1, J(detail.backs));
    check('the remaining Monitors back control reads as the way back',
      visibleMonBacks.length === 1 && /All monitors/.test(visibleMonBacks[0].text + ' ' + (visibleMonBacks[0].aria || '')),
      J(visibleMonBacks));
    check('the in-body Monitors duplicate is gone',
      !detail.backs.some((b) => b.id === 'aanya-mon-back2' && b.visible), J(detail.backs));

    await clickEl(app.cdp, '#aanya-mon-back');
    await L.sleep(250);
    list = await app.cdp.evaluate(readList);
    check('header back returns to the list, which still has both rows',
      list.rows.length === 2 && list.backs.filter((b) => b.visible).length === 0, J({ rows: list.rows.length, backs: list.backs }));

    stub.paths.length = 0;
    await clickEl(app.cdp, '#aanya-monitors .mon-row[data-mon-kind="watcher"]');
    await waitDetail(app.cdp);
    detail = await app.cdp.evaluate(readDetail);
    report.observed.watcherDetail = detail;
    report.observed.watcherPaths = stub.paths.slice();
    log(`WATCHER detail ${J(detail)}`);
    check('watcher detail still uses GET /monitors/{id}', stub.paths.includes('GET /monitors/4'), J(stub.paths));
    check('watcher detail still shows its runs',
      detail.cardName === 'Ishita inbox' && detail.groups.some((g) => g.verdict === 'Found something'),
      J({ name: detail.cardName, groups: detail.groups.map((g) => g.verdict) }));
    check('watcher detail also has exactly one back control',
      detail.backs.filter((b) => b.visible).length === 1, J(detail.backs));

    // id spaces can collide
    stub.scenario = 'collide';
    stub.paths.length = 0;
    await app.cdp.evaluate(() => window.AanyaMonitors.close());
    await openMonitors(app.cdp);
    list = await app.cdp.evaluate(readList);
    report.observed.collideList = list;
    log(`COLLIDE list ${J(list)}`);
    check('collision fixture lists a watcher and a schedule that share id 20',
      list.rows.filter((r) => r.id === '20').length === 2
      && list.rows.some((r) => r.kind === 'watcher' && r.title === 'Watcher twenty')
      && list.rows.some((r) => r.kind === 'schedule' && r.title === 'Schedule twenty'),
      J(list.rows));
    stub.paths.length = 0;
    await clickEl(app.cdp, '#aanya-monitors .mon-row[data-mon-kind="schedule"][data-mon-id="20"]');
    await waitDetail(app.cdp);
    detail = await app.cdp.evaluate(readDetail);
    report.observed.collideDetail = { title: detail.cardName, paths: stub.paths.slice() };
    log(`COLLIDE detail ${J(report.observed.collideDetail)}`);
    check('shared id 20 opens the scheduled route and the schedule, not the watcher',
      stub.paths.includes('GET /monitors/scheduled/20')
      && !stub.paths.includes('GET /monitors/20')
      && detail.cardName === 'Schedule twenty',
      J({ paths: stub.paths, name: detail.cardName }));

    // one half down, the other still renders
    stub.scenario = 'sched-down';
    await app.cdp.evaluate(() => window.AanyaMonitors.close());
    await openMonitors(app.cdp);
    list = await app.cdp.evaluate(readList);
    report.observed.schedDown = list;
    log(`SCHED DOWN ${J(list)}`);
    check('when the schedule store is down, the watcher still renders',
      list.rows.length === 1 && list.rows[0].kind === 'watcher' && list.rows[0].title === 'Ishita inbox',
      J(list.rows));
    check('schedule-store outage says the list may be incomplete (plain words)',
      list.notice && /may be incomplete/.test(list.notice) && list.notice.indexOf(NOTE_SCHED) < 0, J(list.notice));
    check('badge counts only the half that loaded', list.badge === '1', J(list.badge));

    stub.scenario = 'watch-down';
    await app.cdp.evaluate(() => window.AanyaMonitors.close());
    await openMonitors(app.cdp);
    list = await app.cdp.evaluate(readList);
    report.observed.watchDown = list;
    log(`WATCH DOWN ${J(list)}`);
    check('when the watcher store is down, the scheduled monitor still renders',
      list.rows.length === 1 && list.rows[0].kind === 'schedule'
      && /Checks every 10 minutes/.test(list.rows[0].meta) && list.rows[0].count === '48 checks',
      J(list.rows));
    check('watcher-store outage says the list may be incomplete (plain words)',
      list.notice && /may be incomplete/.test(list.notice) && list.notice.indexOf('watcher store') < 0, J(list.notice));
    }

    // connectors back duplicate
    await app.cdp.evaluate(() => { window.AanyaMonitors.close(); window.AanyaConnectors.open(); });
    const t0 = Date.now();
    let cxReady = false;
    while (Date.now() - t0 < 8000) {
      cxReady = await app.cdp.evaluate(() => {
        const d = window.AanyaConnectors._debug();
        return d.open && d.listStatus === 'ready' && document.querySelectorAll('#aanya-connectors .cx-row').length > 0;
      });
      if (cxReady) break;
      await L.sleep(120);
    }
    check('connectors list loaded', cxReady);
    await clickEl(app.cdp, '#aanya-connectors .cx-row');
    await L.sleep(300);
    const cxBacks = await app.cdp.evaluate(() => {
      const ids = ['aanya-cx-back', 'aanya-cx-back2'];
      return ids.map((id) => {
        const e = document.getElementById(id);
        if (!e) return { id, present: false, visible: false, text: '' };
        const r = e.getBoundingClientRect();
        const cs = getComputedStyle(e);
        const visible = cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0;
        return { id, present: true, visible, text: (e.textContent || '').replace(/\s+/g, ' ').trim(), aria: e.getAttribute('aria-label'), display: cs.display };
      });
    });
    report.observed.cxBacks = cxBacks;
    log(`cx backs ${J(cxBacks)}`);
    await shot(app.cdp, 'connectors-detail-back');
    const visCx = cxBacks.filter((b) => b.visible);
    check('Connectors detail has exactly one visible back control', visCx.length === 1, J(cxBacks));
    check('the remaining Connectors back control reads as the way back',
      visCx.length === 1 && /All connectors/.test(visCx[0].text + ' ' + (visCx[0].aria || '')), J(visCx));

    check('no renderer exceptions', app.errors.length === 0, app.errors.slice(0, 4).join(' | '));
  } catch (err) {
    failed = true;
    console.error('SCRIPT ERROR:', err && err.stack ? err.stack : err);
    check('script ran to completion', false, err && err.message);
  } finally {
    if (app) await stopApp(env, app);
    await stub.close();
    const realAfter = realProfileStamps();
    check('the real profiles were not touched', JSON.stringify(realBefore) === JSON.stringify(realAfter),
      JSON.stringify([realBefore, realAfter]));
    check('nothing left listening on the CDP or stub port', !listeners(PORT) && !listeners(STUB_PORT),
      `cdp=${listeners(PORT) || 'free'} stub=${listeners(STUB_PORT) || 'free'}`);
    fs.rmSync(env.home, { recursive: true, force: true });
    check('temp profile removed', !fs.existsSync(env.home));
  }
  const bad = results.filter((r) => !r.ok);
  console.log(`\n${results.length - bad.length}/${results.length} checks passed${bad.length ? ` — ${bad.length} FAILED` : ''}`);
  fs.mkdirSync(OUT, { recursive: true });
  const outFile = path.join(OUT, 'verify-monitors.json');
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 2)}\n`);
  console.log(`report -> ${outFile}`);
  process.exit(bad.length || failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(2); });
