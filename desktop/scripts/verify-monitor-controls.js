#!/usr/bin/env node
'use strict';

/**
 * Isolated Electron + CDP check for monitor controls and the add-monitor flow.
 *
 *   node scripts/verify-monitor-controls.js
 *
 * CFFIXED_USER_HOME is an absolute temp dir (main.js hard-sets userData, so
 * --user-data-dir is not enough). The script only kills the pid it launched
 * and listeners on its own debugging port.
 */

const { execSync } = require('child_process');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const DESKTOP_DIR = path.join(__dirname, '..');
const PORT = 9373;
const STUB_PORT = 8823;
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;
const STUB_TOKEN = L.STUB_TOKEN;
const OUT = '/tmp/mon-controls-shots';

const results = [];
function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail !== undefined && !ok ? `\n        -> ${detail}` : ''}`);
  return ok;
}

function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', () => resolve(Buffer.alloc(0)));
  });
}

function startStub(port) {
  const now = Date.now();
  const iso = (d) => new Date(now + d).toISOString();
  const watcher = {
    id: 3, kind: 'watcher', name: 'Inbox watcher', type: 'gmail_imap', status: 'running',
    created_at: iso(-86400000), last_event_at: iso(-5 * 60000), last_error: null, event_count: 2,
  };
  const schedule = {
    id: 3, kind: 'schedule', name: 'Hourly page check', type: 'interval', cadence: 'every hour',
    status: 'enabled', created_at: iso(-86400000 * 3), next_run_at: iso(20 * 60000),
    last_run_at: iso(-15 * 60000), run_count: 4, last_error: null,
  };
  const stub = {
    watchers: [watcher],
    scheduled: [schedule],
    controls404: false,
    controlDelayMs: 0,
    log: [],
    createDelayMs: 700,
    // 'monitor' answers with the new row; 'empty' is a bare 200 (a proxy that
    // does not route /monitors*); 'task' / 'task-nothing' answer with a task
    // id that GET /tasks/{id} reports done (with / without a new monitor).
    createMode: 'monitor',
    tasks: {},
    taskSeq: 0,
  };
  const wss = new WebSocket.Server({ noServer: true });
  const sse = new Set();

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    const auth = req.headers.authorization === `Bearer ${STUB_TOKEN}`;
    const json = (code, obj) => {
      const b = Buffer.from(JSON.stringify(obj));
      res.writeHead(code, { 'content-type': 'application/json', 'content-length': b.length });
      res.end(b);
    };
    if (url.pathname === '/health') return json(200, { status: 'ok' });
    if (url.pathname === '/logs/stream' && req.method === 'GET') {
      res.writeHead(200, {
        'content-type': 'text/event-stream',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      });
      res.write(': keep-alive\n\n');
      const iv = setInterval(() => { try { res.write(': keep-alive\n\n'); } catch { clearInterval(iv); } }, 15000);
      sse.add(iv);
      req.on('close', () => { clearInterval(iv); sse.delete(iv); });
      return;
    }
    if (!auth) return json(401, { detail: 'invalid token' });
    let raw = Buffer.alloc(0);
    if (req.method === 'POST' || req.method === 'PUT') raw = await readBody(req);
    let parsed = null;
    if (url.pathname === '/monitors/create') {
      try { parsed = JSON.parse(raw.toString('utf8') || '{}'); } catch { parsed = null; }
    }
    stub.log.push({ method: req.method, path: url.pathname, body: parsed });

    if (url.pathname === '/auth/whoami') {
      return json(200, { user: { id: 'u-verify', email: 'verify@example.com', name: 'Verify', role: 'user' }, session: {} });
    }
    if (url.pathname === '/conversations' && req.method === 'GET') {
      return json(200, {
        conversations: [{ id: 'c1', title: 'Hello', updated_at: iso(0), kind: 'conversation' }],
        total: 1, has_more: false,
      });
    }
    if (url.pathname === '/conversations/c1/messages') {
      return json(200, {
        messages: [{ id: 'm1', created_at: iso(-60000), query: 'hi', response: 'hello', attachments: [], user_attachments: [] }],
        processing: false,
      });
    }
    if (url.pathname === '/tasks') return json(200, { tasks: [] });

    const mutating = req.method === 'POST' && (
      /^\/monitors\/[^/]+\/(start|stop|remove)$/.test(url.pathname)
      || /^\/monitors\/scheduled\/[^/]+\/(enable|disable|cancel)$/.test(url.pathname)
      || url.pathname === '/monitors/create'
    );
    if (stub.controls404 && mutating) return json(404, { detail: 'Not Found' });

    if (url.pathname === '/monitors' && req.method === 'GET') {
      return json(200, { monitors: stub.watchers, scheduled: stub.scheduled, degraded: false });
    }
    let m = /^\/monitors\/scheduled\/([^/]+)$/.exec(url.pathname);
    if (m && req.method === 'GET') {
      const row = stub.scheduled.find((x) => String(x.id) === decodeURIComponent(m[1]));
      return row ? json(200, { monitor: row, events: [] }) : json(404, { detail: 'Not Found' });
    }
    m = /^\/monitors\/([^/]+)$/.exec(url.pathname);
    if (m && req.method === 'GET') {
      const row = stub.watchers.find((x) => String(x.id) === decodeURIComponent(m[1]));
      return row ? json(200, { monitor: row, events: [] }) : json(404, { detail: 'Not Found' });
    }

    const act = (list, id, status) => {
      const row = list.find((x) => String(x.id) === String(id));
      if (!row) return json(404, { detail: 'Not Found' });
      if (status) row.status = status;
      return json(200, { ok: true, monitor: Object.assign({}, row) });
    };
    m = /^\/monitors\/([^/]+)\/(start|stop|remove)$/.exec(url.pathname);
    if (m && req.method === 'POST') {
      const id = decodeURIComponent(m[1]);
      if (m[2] === 'remove') {
        stub.watchers = stub.watchers.filter((x) => String(x.id) !== id);
        return json(200, { ok: true });
      }
      const send = () => act(stub.watchers, id, m[2] === 'stop' ? 'stopped' : 'running');
      if (stub.controlDelayMs) return setTimeout(send, stub.controlDelayMs);
      return send();
    }
    m = /^\/monitors\/scheduled\/([^/]+)\/(enable|disable|cancel)$/.exec(url.pathname);
    if (m && req.method === 'POST') {
      const id = decodeURIComponent(m[1]);
      if (m[2] === 'cancel') {
        stub.scheduled = stub.scheduled.filter((x) => String(x.id) !== id);
        return json(200, { ok: true });
      }
      const send = () => act(stub.scheduled, id, m[2] === 'disable' ? 'disabled' : 'enabled');
      if (stub.controlDelayMs) return setTimeout(send, stub.controlDelayMs);
      return send();
    }
    if (url.pathname === '/monitors/create' && req.method === 'POST' && stub.createMode === 'empty') {
      res.writeHead(200, { 'content-length': 0 });
      return res.end();
    }
    if (url.pathname === '/monitors/create' && req.method === 'POST' && /^task/.test(stub.createMode)) {
      stub.taskSeq += 1;
      const tid = 't-' + stub.taskSeq;
      stub.tasks[tid] = { polls: 0, nothing: stub.createMode === 'task-nothing', added: false };
      return json(200, { ok: true, task_id: tid, status: 'queued', task: { id: tid, status: 'queued' } });
    }
    const taskMatch = url.pathname.match(/^\/tasks\/([^/]+)$/);
    if (taskMatch && req.method === 'GET') {
      const t = stub.tasks[taskMatch[1]];
      if (!t) return json(404, { detail: 'no task' });
      t.polls += 1;
      if (t.polls < 2) return json(200, { id: taskMatch[1], status: 'running', result: null, error: null });
      if (!t.nothing && !t.added) {
        t.added = true;
        stub.watchers.unshift({
          id: 11, kind: 'watcher', name: 'Bank email alerts', type: 'gmail_imap', status: 'running',
          created_at: new Date().toISOString(), last_event_at: null, last_error: null, event_count: 0,
        });
      }
      return json(200, {
        id: taskMatch[1], status: 'done', error: null,
        result: t.nothing ? 'I can\u2019t watch that inbox because Gmail isn\u2019t connected yet.' : 'Set up a watcher.',
      });
    }
    if (url.pathname === '/monitors/create' && req.method === 'POST') {
      const created = {
        id: 9, kind: 'watcher', name: 'Deploy page', type: 'web_page', status: 'starting',
        created_at: new Date().toISOString(), last_event_at: null, event_count: 0, last_error: null,
      };
      return setTimeout(() => {
        stub.watchers.unshift(created);
        json(200, { ok: true, monitor: created, task_id: 't-setup' });
      }, stub.createDelayMs);
    }
    if (url.pathname === '/upload' && req.method === 'POST') {
      return json(200, {
        id: 'up-' + stub.log.length, filename: 'attached.txt', content_type: 'text/plain', size: 12, path: 'attached.txt',
      });
    }
    return json(404, { detail: 'Not Found' });
  });

  // Capture JSON bodies for /monitors/create before the generic drain.
  // The handler above drains every POST. That's fine for routing assertions;
  // a second listener can't see the body. Patch by parsing inside a custom
  // reader — rewrite create to stash the body. Done below via server emit? 
  // Instead, wrap: we already drained. Store nothing. The DOM test checks
  // the request path, and a dedicated pre-handler is added by replacing
  // the drain. See note in the create branch: body isn't asserted here.

  const sockets = new Set();
  server.on('connection', (sock) => { sockets.add(sock); sock.on('close', () => sockets.delete(sock)); });
  server.on('upgrade', (req, socket, head) => {
    if (!String(req.url || '').startsWith('/ws')) { socket.destroy(); return; }
    wss.handleUpgrade(req, socket, head, (ws) => {
      ws.send(JSON.stringify({ type: 'hello' }));
      ws.send(JSON.stringify({ type: 'snapshot', tasks: [], activity_backfill: [], aanya_busy: false }));
    });
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => {
      stub.url = `http://127.0.0.1:${port}`;
      stub.close = () => new Promise((r) => {
        for (const iv of sse) clearInterval(iv);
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
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'mon-verify-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile, settings: path.join(profile, 'settings.json') };
}

function seedProfile(env, stub) {
  fs.mkdirSync(env.profile, { recursive: true });
  fs.writeFileSync(env.settings, `${JSON.stringify({
    serverUrl: stub.url,
    token: STUB_TOKEN,
    theme: 'light',
    fontSize: 15,
    sidebarOpen: true,
    sidebarWidth: 268,
    activityOpen: false,
    lastConversationId: 'c1',
    mode: 'chat',
    layoutVersion: 1,
    window: { width: 1280, height: 820 },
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
    if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 400));
  });
  await cdp.send('Runtime.enable');
  await cdp.send('Page.enable');
  await cdp.send('DOM.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width: 1280, height: 820, deviceScaleFactor: 1, mobile: false,
  });
  return { child, ws, cdp, errors };
}

async function stopApp(env, app) {
  try { app.ws.close(); } catch { /* ignore */ }
  const how = await L.quitApp(app.child, PORT, env.profile);
  await L.sleep(400);
  try {
    const pids = execSync(`lsof -nP -tiTCP:${PORT} -sTCP:LISTEN || true`, { encoding: 'utf8' }).trim();
    for (const pid of pids.split(/\s+/).filter(Boolean)) {
      try { process.kill(Number(pid), 'SIGKILL'); } catch { /* gone */ }
    }
  } catch { /* ignore */ }
  return how;
}

async function waitFor(cdp, fn, ms) {
  const t0 = Date.now();
  while (Date.now() - t0 < (ms || 8000)) {
    const v = await cdp.evaluate(fn);
    if (v) return v;
    await L.sleep(80);
  }
  return null;
}

async function clickSel(cdp, sel) {
  const r = await cdp.evaluate((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    const b = e.getBoundingClientRect();
    if (!b.width || !b.height) return null;
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  }, sel);
  if (!r) throw new Error('no visible element for ' + sel);
  await cdp.click(r.x, r.y);
  await L.sleep(160);
  return r;
}

async function shot(cdp, name) {
  fs.mkdirSync(OUT, { recursive: true });
  const { data } = await cdp.send('Page.captureScreenshot', { format: 'png' });
  const file = path.join(OUT, name + '.png');
  fs.writeFileSync(file, Buffer.from(data, 'base64'));
  console.log('  shot ' + file);
  return file;
}

function pathsSince(stub, mark) {
  return stub.log.slice(mark).map((e) => e.method + ' ' + e.path);
}

// Measured 2026-10-04 on the pre-change detail view (isolated Electron,
// light theme, 1280×820) before the header was compacted. visibleDescendants
// excludes the header element itself.
const BEFORE_HEADER = {
  headHeight: 48,
  directChildren: 7,
  descendantElements: 23,
  visibleDescendants: 18,
  visibleDirect: 5,
  nameHits: 2,
  actionToggle: false,
};

function pageMeasure(name) {
  const visible = (el) => {
    if (!el || el.hidden) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const head = document.querySelector('#aanya-monitors .mon-head');
  if (!head) return null;
  const all = Array.from(head.querySelectorAll('*'));
  const vis = all.filter(visible);
  const surface = document.getElementById('aanya-monitors');
  const sr = surface.getBoundingClientRect();
  const hr = head.getBoundingClientRect();
  const clipped = [];
  [head].concat(all).forEach((el) => {
    if (!visible(el)) return;
    if (el.namespaceURI === 'http://www.w3.org/2000/svg' && String(el.tagName).toLowerCase() !== 'svg') return;
    const r = el.getBoundingClientRect();
    if (r.right > sr.right + 1.5 || r.left < sr.left - 1.5 || r.top < hr.top - 1.5 || r.bottom > hr.bottom + 1.5) {
      clipped.push(String(el.id || el.className || el.tagName).slice(0, 48));
    }
  });
  let nameHits = 0;
  const hitWhere = [];
  Array.from(surface.querySelectorAll('*')).forEach((el) => {
    if (!visible(el) || el.children.length) return;
    if ((el.textContent || '').indexOf(name) >= 0) {
      nameHits += 1;
      hitWhere.push(String(el.className || el.id || el.tagName).slice(0, 40));
    }
  });
  const titles = document.querySelector('.mon-head-titles');
  const tb = titles ? titles.getBoundingClientRect() : { width: 0, height: 0 };
  const sub = document.getElementById('aanya-mon-head-sub');
  const title = document.getElementById('aanya-mon-head-title');
  const toggle = document.querySelector('.mon-actions .mon-toggle');
  const detail = document.querySelector('.mon-detail');
  const cols = detail ? getComputedStyle(detail).gridTemplateColumns : '';
  return {
    headHeight: Math.round(hr.height),
    directChildren: head.children.length,
    descendantElements: all.length,
    visibleDescendants: vis.length,
    visibleDirect: Array.from(head.children).filter(visible).length,
    compact: head.classList.contains('is-compact'),
    title: title ? title.textContent : '',
    sub: sub ? sub.textContent : '',
    titlesH: Math.round(tb.height),
    nameHits,
    hitWhere,
    actionToggle: !!toggle,
    actionKind: toggle ? toggle.getAttribute('data-mon-kind') : '',
    actionBusy: !!(toggle && toggle.classList.contains('is-busy')),
    pointerEvents: toggle ? getComputedStyle(toggle).pointerEvents : '',
    actionLabel: toggle ? ((toggle.querySelector('.mon-toggle-label') || {}).textContent || '') : '',
    listToggles: document.querySelectorAll('.mon-row .mon-toggle').length,
    add: visible(document.getElementById('aanya-mon-add')),
    back: visible(document.getElementById('aanya-mon-back')),
    refresh: visible(document.getElementById('aanya-mon-refresh')),
    close: visible(document.getElementById('aanya-mon-close')),
    sidebarDisplay: getComputedStyle(document.getElementById('aanya-mon-sidebar')).display,
    headOverflow: head.scrollWidth > head.clientWidth + 1,
    clipped,
    columns: cols,
    columnCount: cols.split(/\s+/).filter(Boolean).length,
  };
}

function coolPixels(file) {
  const png = L.decodePng(fs.readFileSync(file));
  let cool = 0;
  let sampled = 0;
  const step = 3;
  for (let y = 0; y < png.height; y += step) {
    for (let x = 0; x < png.width; x += step) {
      const [r, g, b] = L.pixel(png, x, y);
      sampled += 1;
      if (b > r + 12 && b > g + 12) cool += 1;
    }
  }
  return { cool, sampled, width: png.width, height: png.height };
}

async function main() {
  if (!fs.existsSync(ELECTRON)) throw new Error('electron binary missing: ' + ELECTRON);
  fs.mkdirSync(OUT, { recursive: true });
  const dropFile = '/tmp/mon-verify-drop.txt';
  const pickFile = '/tmp/mon-verify-pick.txt';
  fs.writeFileSync(dropFile, 'dropped from the compose surface\n');
  fs.writeFileSync(pickFile, 'picked from the file input\n');

  const stub = await startStub(STUB_PORT);
  const env = makeEnv();
  seedProfile(env, stub);
  let app;
  try {
    app = await startApp(env);
    const booted = await waitFor(app.cdp, () => {
      const el = document.getElementById('app');
      return !!(el && !el.hidden && window.AanyaMonitors && window.AanyaMonitors.__installed
        && document.getElementById('aanya-mon-nav-item'));
    }, 25000);
    check('app booted on the isolated profile', !!booted);

    await clickSel(app.cdp, '#aanya-mon-nav-item');
    const listed = await waitFor(app.cdp, () => {
      const rows = document.querySelectorAll('#aanya-monitors .mon-row');
      return rows.length >= 2 ? rows.length : null;
    });
    check('list renders both monitors', listed === 2, String(listed));

    const labels = await app.cdp.evaluate(() => ({
      watcher: (document.querySelector('.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-toggle-label') || {}).textContent || '',
      schedule: (document.querySelector('.mon-row[data-mon-kind="schedule"][data-mon-id="3"] .mon-toggle-label') || {}).textContent || '',
    }));
    check('watcher toggle says On', labels.watcher === 'On', labels.watcher);
    check('schedule toggle says On', labels.schedule === 'On', labels.schedule);
    await shot(app.cdp, 'list');

    let mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-toggle');
    const stopped = await waitFor(app.cdp, () => {
      const t = document.querySelector('.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-toggle-label');
      return t && t.textContent === 'Paused' ? true : null;
    });
    const watcherPaths = pathsSince(stub, mark);
    check('watcher toggle updates the row from the response', !!stopped);
    check('watcher id 3 hits /monitors/3/stop', watcherPaths.indexOf('POST /monitors/3/stop') >= 0, watcherPaths.join(', '));
    check('watcher toggle does not hit the schedule endpoint',
      !watcherPaths.some((p) => p.indexOf('/monitors/scheduled/3/') >= 0), watcherPaths.join(', '));

    mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row[data-mon-kind="schedule"][data-mon-id="3"] .mon-toggle');
    const disabled = await waitFor(app.cdp, () => {
      const t = document.querySelector('.mon-row[data-mon-kind="schedule"][data-mon-id="3"] .mon-toggle-label');
      return t && t.textContent === 'Paused' ? true : null;
    });
    const schedPaths = pathsSince(stub, mark);
    check('schedule toggle updates the row from the response', !!disabled);
    check('schedule id 3 hits /monitors/scheduled/3/disable',
      schedPaths.indexOf('POST /monitors/scheduled/3/disable') >= 0, schedPaths.join(', '));
    check('schedule toggle does not hit /monitors/3/stop',
      schedPaths.indexOf('POST /monitors/3/stop') < 0, schedPaths.join(', '));

    // ── detail view: toggle + compact header ──────────────────────────
    await clickSel(app.cdp, '.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-row-title');
    const watcherDetail = await waitFor(app.cdp, () => (
      document.querySelector('#aanya-monitors .mon-actions .mon-toggle[data-mon-kind="watcher"]') ? true : null
    ));
    check('detail view has the watcher toggle', !!watcherDetail);
    const watcherMeasure = await app.cdp.evaluate(pageMeasure, 'Inbox watcher');
    console.log('AFTER watcher header ' + JSON.stringify(watcherMeasure));
    console.log('BEFORE header ' + JSON.stringify(BEFORE_HEADER));
    check('detail header is the compact single-line bar',
      !!(watcherMeasure && watcherMeasure.compact && watcherMeasure.titlesH === 0 && watcherMeasure.headHeight <= 48),
      JSON.stringify(watcherMeasure && { compact: watcherMeasure.compact, titlesH: watcherMeasure.titlesH, headHeight: watcherMeasure.headHeight }));
    check('detail header no longer carries the monitor name',
      !!(watcherMeasure && watcherMeasure.title === '' && watcherMeasure.nameHits === 1),
      JSON.stringify(watcherMeasure && { title: watcherMeasure.title, nameHits: watcherMeasure.nameHits, hitWhere: watcherMeasure.hitWhere }));
    check('header visible descendants dropped',
      !!(watcherMeasure && watcherMeasure.visibleDescendants < BEFORE_HEADER.visibleDescendants),
      `before ${BEFORE_HEADER.visibleDescendants} after ${watcherMeasure && watcherMeasure.visibleDescendants}`);
    check('back, add, refresh and close stay reachable',
      !!(watcherMeasure && watcherMeasure.back && watcherMeasure.add && watcherMeasure.refresh && watcherMeasure.close),
      JSON.stringify(watcherMeasure && { back: watcherMeasure.back, add: watcherMeasure.add, refresh: watcherMeasure.refresh, close: watcherMeasure.close }));
    check('detail header does not overflow at 1280',
      !!(watcherMeasure && !watcherMeasure.headOverflow && watcherMeasure.clipped.length === 0),
      JSON.stringify(watcherMeasure && { headOverflow: watcherMeasure.headOverflow, clipped: watcherMeasure.clipped }));
    check('wide detail is still two columns',
      !!(watcherMeasure && watcherMeasure.columnCount >= 2),
      watcherMeasure && watcherMeasure.columns);

    const headRect = await app.cdp.evaluate(() => {
      const e = document.querySelector('.mon-head');
      const c = document.querySelector('.mon-card');
      const b = (el) => {
        const r = el.getBoundingClientRect();
        return { left: r.left, top: r.top, width: r.width, height: r.height };
      };
      return { head: b(e), card: b(c) };
    });
    const lightShot = await shot(app.cdp, 'detail-light');
    const png = L.decodePng(fs.readFileSync(lightShot));
    const dpr = png.width / 1280;
    const headRgb = L.dominantColor(png, headRect.head, dpr);
    const cardRgb = L.dominantColor(png, headRect.card, dpr);
    const warm = (rgb) => rgb[0] >= rgb[1] && rgb[1] >= rgb[2];
    check('header surface is warm (R>=G>=B)', warm(headRgb), headRgb.join(','));
    check('card surface is warm (R>=G>=B)', warm(cardRgb), cardRgb.join(','));
    const cool = coolPixels(lightShot);
    check('detail screenshot has no cool pixels', cool.cool === 0, JSON.stringify(cool));
    console.log('PALETTE head ' + headRgb.join(',') + ' card ' + cardRgb.join(',') + ' cool ' + cool.cool + '/' + cool.sampled);

    await app.cdp.send('Emulation.setDeviceMetricsOverride', {
      width: 1000, height: 760, deviceScaleFactor: 1, mobile: false,
    });
    await L.sleep(250);
    const narrow = await app.cdp.evaluate(pageMeasure, 'Inbox watcher');
    console.log('NARROW ' + JSON.stringify(narrow && { headOverflow: narrow.headOverflow, clipped: narrow.clipped, columnCount: narrow.columnCount, columns: narrow.columns, nameHits: narrow.nameHits, titlesH: narrow.titlesH }));
    check('narrow detail stacks to one column', !!(narrow && narrow.columnCount === 1), narrow && narrow.columns);
    check('narrow header does not overflow or clip',
      !!(narrow && !narrow.headOverflow && narrow.clipped.length === 0 && narrow.nameHits === 1),
      JSON.stringify(narrow && { headOverflow: narrow.headOverflow, clipped: narrow.clipped, nameHits: narrow.nameHits }));
    await shot(app.cdp, 'detail-narrow');
    await app.cdp.send('Emulation.setDeviceMetricsOverride', {
      width: 1280, height: 820, deviceScaleFactor: 1, mobile: false,
    });
    await L.sleep(200);

    await clickSel(app.cdp, '#btn-sidebar-collapse');
    const collapsed = await waitFor(app.cdp, () => (
      document.getElementById('app').classList.contains('sidebar-collapsed') ? true : null
    ));
    const side = await app.cdp.evaluate(() => {
      const e = document.querySelector('.mon-head .mon-sidebar-toggle');
      const r = e.getBoundingClientRect();
      return { display: getComputedStyle(e).display, w: r.width, h: r.height };
    });
    check('collapsed sidebar shows the header reopen button',
      !!(collapsed && side.display === 'grid' && side.w > 0 && side.h > 0), JSON.stringify(side));
    await clickSel(app.cdp, '#aanya-mon-sidebar');
    const reopened = await waitFor(app.cdp, () => (
      document.getElementById('app').classList.contains('sidebar-collapsed') ? null : true
    ));
    check('header sidebar button reopens the sidebar', !!reopened);

    stub.controlDelayMs = 900;
    mark = stub.log.length;
    const beforeBusyLabel = await app.cdp.evaluate(() => (
      (document.querySelector('.mon-actions .mon-toggle-label') || {}).textContent || ''
    ));
    await app.cdp.evaluate(() => {
      const el = document.querySelector('#aanya-monitors .mon-actions .mon-toggle');
      el.click();
      el.click();
    });
    const sawBusy = await waitFor(app.cdp, () => (
      document.querySelector('#aanya-monitors .mon-actions .mon-toggle.is-busy') ? true : null
    ), 2000);
    const busyStyle = await app.cdp.evaluate(() => {
      const el = document.querySelector('#aanya-monitors .mon-actions .mon-toggle');
      if (!el) return null;
      return { busy: el.classList.contains('is-busy'), pe: getComputedStyle(el).pointerEvents };
    });
    await app.cdp.evaluate(() => {
      const el = document.querySelector('#aanya-monitors .mon-actions .mon-toggle');
      if (el) el.click();
    });
    await L.sleep(80);
    const during = pathsSince(stub, mark).filter((p) => p.startsWith('POST'));
    check('detail toggle shows the busy state', !!(sawBusy && busyStyle && busyStyle.busy && busyStyle.pe === 'none'), JSON.stringify(busyStyle));
    check('busy state blocks a second and third fire', during.length === 1, during.join(', '));
    const started = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-actions .mon-toggle-label');
      return t && t.textContent === 'On' ? true : null;
    }, 6000);
    stub.controlDelayMs = 0;
    const watcherDetailPaths = pathsSince(stub, mark);
    const watcherPosts = watcherDetailPaths.filter((p) => p.startsWith('POST'));
    check('detail watcher toggle updates from the re-read', !!started, 'label was ' + beforeBusyLabel);
    check('detail watcher id 3 hits /monitors/3/start',
      watcherPosts.indexOf('POST /monitors/3/start') >= 0, watcherPosts.join(', '));
    check('detail watcher toggle does not hit a schedule endpoint',
      !watcherDetailPaths.some((p) => p.indexOf('/monitors/scheduled/3/') >= 0 && p.startsWith('POST')),
      watcherPosts.join(', '));
    check('detail watcher toggle is followed by a re-read',
      watcherDetailPaths.indexOf('GET /monitors/3') >= 0 && watcherDetailPaths.indexOf('GET /monitors') >= 0,
      watcherDetailPaths.join(', '));
    check('only one watcher POST survived the busy guard', watcherPosts.length === 1, watcherPosts.join(', '));
    const afterReread = await app.cdp.evaluate(() => (
      (document.querySelector('.mon-actions .mon-toggle-label') || {}).textContent || ''
    ));
    check('running state is still on screen after the re-read', afterReread === 'On', afterReread);

    stub.controls404 = true;
    const labelBefore404 = await app.cdp.evaluate(() => (
      (document.querySelector('.mon-actions .mon-toggle-label') || {}).textContent || ''
    ));
    mark = stub.log.length;
    await clickSel(app.cdp, '#aanya-monitors .mon-actions .mon-toggle');
    const detailNote = await waitFor(app.cdp, () => {
      const n = document.getElementById('aanya-mon-control-note');
      return n ? n.textContent : null;
    });
    const labelAfter404 = await app.cdp.evaluate(() => (
      (document.querySelector('.mon-actions .mon-toggle-label') || {}).textContent || ''
    ));
    stub.controls404 = false;
    check('detail 404 says plainly that nothing changed',
      !!detailNote && !/404|server|API/i.test(detailNote) && /nothing was changed/i.test(detailNote), detailNote || '');
    check('detail 404 does not pretend the state changed',
      labelBefore404 === labelAfter404 && labelAfter404 === 'On',
      JSON.stringify({ labelBefore404, labelAfter404 }));

    await clickSel(app.cdp, '#aanya-mon-back');
    const backOnList = await waitFor(app.cdp, () => (
      document.querySelectorAll('#aanya-monitors .mon-row').length >= 2 ? true : null
    ));
    check('back returns to the list', !!backOnList);
    const listToggles = await app.cdp.evaluate(() => document.querySelectorAll('.mon-row .mon-toggle').length);
    check('list rows still have their toggles', listToggles === 2, String(listToggles));

    await clickSel(app.cdp, '.mon-row[data-mon-kind="schedule"][data-mon-id="3"] .mon-row-title');
    const scheduleDetail = await waitFor(app.cdp, () => (
      document.querySelector('#aanya-monitors .mon-actions .mon-toggle[data-mon-kind="schedule"]') ? true : null
    ));
    check('detail view has the schedule toggle', !!scheduleDetail);
    const schedName = await app.cdp.evaluate(pageMeasure, 'Hourly page check');
    console.log('AFTER schedule header ' + JSON.stringify(schedName && { nameHits: schedName.nameHits, hitWhere: schedName.hitWhere, title: schedName.title, actionKind: schedName.actionKind, visibleDescendants: schedName.visibleDescendants }));
    check('schedule name appears once on the detail screen',
      !!(schedName && schedName.nameHits === 1 && schedName.title === ''),
      JSON.stringify(schedName && { nameHits: schedName.nameHits, hitWhere: schedName.hitWhere, title: schedName.title }));
    mark = stub.log.length;
    await clickSel(app.cdp, '#aanya-monitors .mon-actions .mon-toggle');
    const enabled = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-actions .mon-toggle-label');
      return t && t.textContent === 'On' ? true : null;
    });
    const schedDetailPaths = pathsSince(stub, mark);
    const schedPosts = schedDetailPaths.filter((p) => p.startsWith('POST'));
    check('detail schedule toggle updates from the re-read', !!enabled);
    check('detail schedule id 3 hits /monitors/scheduled/3/enable',
      schedPosts.indexOf('POST /monitors/scheduled/3/enable') >= 0, schedPosts.join(', '));
    check('detail schedule toggle does not hit /monitors/3/start or /stop',
      schedPosts.indexOf('POST /monitors/3/start') < 0 && schedPosts.indexOf('POST /monitors/3/stop') < 0,
      schedPosts.join(', '));
    check('detail schedule toggle is followed by a re-read',
      schedDetailPaths.indexOf('GET /monitors/scheduled/3') >= 0 && schedDetailPaths.indexOf('GET /monitors') >= 0,
      schedDetailPaths.join(', '));
    await shot(app.cdp, 'detail-schedule');

    await clickSel(app.cdp, '#aanya-mon-back');
    await waitFor(app.cdp, () => (
      document.querySelectorAll('#aanya-monitors .mon-row').length >= 2 ? true : null
    ));

    mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-remove');
    const confirmText = await waitFor(app.cdp, () => {
      const el = document.getElementById('aanya-mon-confirm-text');
      return el ? el.textContent : null;
    });
    const afterFirstRemoveClick = pathsSince(stub, mark);
    check('one click does not remove', !afterFirstRemoveClick.some((p) => /\/remove|\/cancel/.test(p)), afterFirstRemoveClick.join(', '));
    check('confirm names the watcher and what is destroyed',
      !!confirmText && /Inbox watcher/.test(confirmText) && /stop and be deleted/.test(confirmText) && /found so far/.test(confirmText),
      confirmText || '');
    await shot(app.cdp, 'confirm');

    await clickSel(app.cdp, '#aanya-mon-confirm-cancel');
    await L.sleep(200);
    const cancelled = pathsSince(stub, mark);
    check('cancelling confirm does not remove', !cancelled.some((p) => /\/remove|\/cancel/.test(p)), cancelled.join(', '));
    const stillThere = await app.cdp.evaluate(() => !!document.querySelector('.mon-row[data-mon-kind="watcher"][data-mon-id="3"]'));
    check('cancelling leaves the row', !!stillThere);

    mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row[data-mon-kind="watcher"][data-mon-id="3"] .mon-remove');
    await waitFor(app.cdp, () => document.getElementById('aanya-mon-confirm-yes'));
    await clickSel(app.cdp, '#aanya-mon-confirm-yes');
    const removed = await waitFor(app.cdp, () => (
      document.querySelector('.mon-row[data-mon-kind="watcher"][data-mon-id="3"]') ? null : true
    ));
    const removePaths = pathsSince(stub, mark);
    check('confirming remove drops the watcher row', !!removed);
    check('confirming remove posts /monitors/3/remove', removePaths.indexOf('POST /monitors/3/remove') >= 0, removePaths.join(', '));
    check('watcher remove does not cancel the schedule',
      removePaths.indexOf('POST /monitors/scheduled/3/cancel') < 0, removePaths.join(', '));

    mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row[data-mon-kind="schedule"][data-mon-id="3"] .mon-remove');
    const schedConfirm = await waitFor(app.cdp, () => {
      const el = document.getElementById('aanya-mon-confirm-text');
      return el ? el.textContent : null;
    });
    check('schedule confirm says it will stop checking',
      !!schedConfirm && /Hourly page check/.test(schedConfirm) && /stop checking/.test(schedConfirm),
      schedConfirm || '');
    await clickSel(app.cdp, '#aanya-mon-confirm-yes');
    const empty = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-state-title');
      return t && t.textContent === 'No monitors yet' ? true : null;
    });
    const cancelPaths = pathsSince(stub, mark);
    check('zero monitors still renders the empty state', !!empty);
    check('schedule remove posts /monitors/scheduled/3/cancel',
      cancelPaths.indexOf('POST /monitors/scheduled/3/cancel') >= 0, cancelPaths.join(', '));

    await clickSel(app.cdp, '#aanya-mon-add');
    const prompt = await waitFor(app.cdp, () => {
      const ta = document.getElementById('aanya-mon-prompt');
      return ta ? (ta.getAttribute('placeholder') || '') : null;
    });
    check('compose opens with a prompt field', !!prompt && /new email comes from my bank/.test(prompt), prompt || '');

    const doc = await app.cdp.send('DOM.getDocument', { depth: -1 });
    const found = await app.cdp.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: '#aanya-mon-file' });
    await app.cdp.send('DOM.setFileInputFiles', { nodeId: found.nodeId, files: [pickFile] });
    const picked = await waitFor(app.cdp, () => {
      const n = document.querySelector('#aanya-mon-chips .mon-chip-name');
      const sub = document.querySelector('#aanya-mon-chips .mon-chip-sub');
      if (!n || !sub || /Uploading/.test(sub.textContent || '')) return null;
      return n.textContent;
    }, 8000);
    check('file picker stages a chip', !!picked, picked || '');
    const chipMeta = await app.cdp.evaluate(() => {
      const sub = document.querySelector('#aanya-mon-chips .mon-chip-sub');
      const rm = document.querySelector('#aanya-mon-chips .mon-chip-remove');
      return { sub: sub ? sub.textContent : '', remove: !!rm };
    });
    check('picker chip shows a size and a remove control', !!chipMeta.remove && /\d/.test(chipMeta.sub || ''), JSON.stringify(chipMeta));

    await clickSel(app.cdp, '#aanya-mon-chips .mon-chip-remove');
    const gone = await waitFor(app.cdp, () => (
      document.querySelector('#aanya-mon-chips .mon-chip') ? null : true
    ));
    check('chip remove clears the staged file', !!gone);

    const box = await app.cdp.evaluate(() => {
      const e = document.getElementById('aanya-mon-compose-box');
      const b = e.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + 36 };
    });
    const dragData = {
      items: [{ mimeType: 'text/uri-list', data: 'file://' + dropFile + '\n' }],
      files: [dropFile],
      dragOperationsMask: 1,
    };
    await app.cdp.send('Input.dispatchDragEvent', { type: 'dragEnter', x: box.x, y: box.y, data: dragData });
    await app.cdp.send('Input.dispatchDragEvent', { type: 'drop', x: box.x, y: box.y, data: dragData });
    const dropped = await waitFor(app.cdp, () => {
      const n = document.querySelector('#aanya-mon-chips .mon-chip-name');
      const sub = document.querySelector('#aanya-mon-chips .mon-chip-sub');
      if (!n || !sub || /Uploading/.test(sub.textContent || '')) return null;
      return n.textContent;
    }, 8000);
    check('drop handler stages a chip from the file path', !!dropped, dropped || '');
    await shot(app.cdp, 'compose');

    await app.cdp.evaluate(() => {
      const ta = document.getElementById('aanya-mon-prompt');
      ta.value = 'Watch the deploy page and tell me when it changes';
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await waitFor(app.cdp, () => {
      const b = document.getElementById('aanya-mon-send');
      return b && !b.disabled ? true : null;
    }, 6000);
    mark = stub.log.length;
    await clickSel(app.cdp, '#aanya-mon-send');
    const settingUp = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-state-title');
      return t && t.textContent === 'Setting it up\u2026' ? true : null;
    }, 1500);
    check('send shows that the monitor is being set up', !!settingUp);
    const created = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-row-title');
      return t && t.textContent === 'Deploy page' ? true : null;
    }, 5000);
    const createPaths = pathsSince(stub, mark);
    check('the new monitor shows up in the list', !!created);
    const createEntry = stub.log.slice(mark).find((e) => e.path === '/monitors/create');
    check('create posts /monitors/create', createPaths.indexOf('POST /monitors/create') >= 0, createPaths.join(', '));
    check('create sends the prompt and the uploaded attachment',
      !!(createEntry && createEntry.body && /deploy page/i.test(createEntry.body.prompt || '')
        && Array.isArray(createEntry.body.attachments) && createEntry.body.attachments.length === 1),
      JSON.stringify(createEntry && createEntry.body));

    stub.controls404 = true;
    const before = await app.cdp.evaluate(() => (
      document.querySelector('.mon-row .mon-toggle-label') || {}
    ).textContent || '');
    mark = stub.log.length;
    await clickSel(app.cdp, '.mon-row .mon-toggle');
    const note = await waitFor(app.cdp, () => {
      const n = document.getElementById('aanya-mon-control-note');
      return n ? n.textContent : null;
    });
    const after = await app.cdp.evaluate(() => (
      document.querySelector('.mon-row .mon-toggle-label') || {}
    ).textContent || '');
    const stillRow = await app.cdp.evaluate(() => !!document.querySelector('#aanya-monitors .mon-row'));
    check('a 404 shows a clear degraded message', !!note && !/404|server|API/i.test(note) && /nothing was changed/i.test(note), note || '');
    check('a 404 leaves the list intact', !!stillRow && before === after, JSON.stringify({ before, after, stillRow }));
    stub.controls404 = false;

    // ── create: the failure and follow-through paths ────────────────────
    const typePrompt = async (text) => {
      await app.cdp.evaluate((t) => {
        const ta = document.getElementById('aanya-mon-prompt');
        ta.value = t;
        ta.dispatchEvent(new Event('input', { bubbles: true }));
      }, text);
    };

    stub.createMode = 'empty';
    await clickSel(app.cdp, '#aanya-mon-add');
    await waitFor(app.cdp, () => (document.getElementById('aanya-mon-prompt') ? true : null));
    await typePrompt('Tell me when a new email comes from my bank');
    await clickSel(app.cdp, '#aanya-mon-send');
    const emptyNote = await waitFor(app.cdp, () => {
      const n = document.getElementById('aanya-mon-compose-note');
      return n && !n.hidden && n.textContent ? n.textContent : null;
    }, 5000);
    check('an empty create answer is a failure, not a silent success',
      !!emptyNote && /Couldn.t set that up/.test(emptyNote) && !/404|server|API|routed/i.test(emptyNote), emptyNote || '');
    const kept = await app.cdp.evaluate(() => (document.getElementById('aanya-mon-prompt') || {}).value || '');
    check('the words are kept to try again', /my bank/.test(kept), kept);
    await shot(app.cdp, 'create-empty-200');

    stub.createMode = 'task';
    mark = stub.log.length;
    await clickSel(app.cdp, '#aanya-mon-send');
    const following = await waitFor(app.cdp, () => {
      const t = document.querySelector('#aanya-monitors .mon-state-text');
      return t && /under a minute/.test(t.textContent) ? true : null;
    }, 3000);
    check('a task-backed create says it is setting up', !!following);
    await shot(app.cdp, 'create-following');
    const ready = await waitFor(app.cdp, () => {
      const n = document.getElementById('aanya-mon-control-note');
      const row = [...document.querySelectorAll('#aanya-monitors .mon-row-title')].some((e) => e.textContent === 'Bank email alerts');
      return n && /is set up/.test(n.textContent) && row ? n.textContent : null;
    }, 15000);
    check('when the task finishes, the new monitor is in the list with a plain confirmation', !!ready, ready || '');
    const taskPaths = pathsSince(stub, mark);
    check('the create task is followed via GET /tasks/{id}', taskPaths.some((p) => /^GET \/tasks\/t-/.test(p)), taskPaths.join(', '));
    await shot(app.cdp, 'create-ready');

    stub.createMode = 'task-nothing';
    await clickSel(app.cdp, '#aanya-mon-add');
    await waitFor(app.cdp, () => (document.getElementById('aanya-mon-prompt') ? true : null));
    await typePrompt('Watch my work inbox');
    await clickSel(app.cdp, '#aanya-mon-send');
    await waitFor(app.cdp, () => (document.querySelector('#aanya-mon-setup-back') ? true : null), 3000);
    await clickSel(app.cdp, '#aanya-mon-setup-back');
    const pendingShown = await waitFor(app.cdp, () => (document.getElementById('aanya-mon-pending') ? true : null), 3000);
    check('leaving the setup view keeps a "setting up" line on the list', !!pendingShown);
    const nothingNote = await waitFor(app.cdp, () => {
      const n = document.getElementById('aanya-mon-control-note');
      return n && /couldn.t add/.test(n.textContent) ? n.textContent : null;
    }, 15000);
    check('a task that adds nothing says why, in aanya\u2019s words',
      !!nothingNote && /Gmail isn.t connected/.test(nothingNote), nothingNote || '');
    await shot(app.cdp, 'create-nothing');

    // ── Developer mode adds the technical detail; it is off by default ───
    const plainMeta = await app.cdp.evaluate(() => (document.querySelector('.mon-row[data-mon-kind="watcher"] .mon-row-meta') || {}).textContent || '');
    check('plain row says "Alerts you right away", not watcher/push',
      /Alerts you right away/.test(plainMeta) && !/watcher|instant push/i.test(plainMeta), plainMeta);
    await app.cdp.evaluate(() => window.aanya.settingsSet({ devMode: true }));
    await app.cdp.evaluate(() => { window.AanyaMonitors.close(); window.AanyaMonitors.open(); });
    const devMeta = await waitFor(app.cdp, () => {
      const m = document.querySelector('.mon-row[data-mon-kind="watcher"] .mon-row-meta');
      return m && /watcher/.test(m.textContent) ? m.textContent : null;
    }, 5000);
    check('Developer mode shows the mechanism', !!devMeta, devMeta || '');
    await app.cdp.evaluate(() => window.aanya.settingsSet({ devMode: false }));

    // ── the three surfaces never stack; Teach follows the sidebar ───────
    await app.cdp.evaluate(() => window.AanyaLearn.open());
    const learnUp = await waitFor(app.cdp, () => {
      const l = document.getElementById('aanya-learn');
      const m = document.getElementById('aanya-monitors');
      return l && !l.hidden && m && m.hidden ? true : null;
    });
    check('opening Teach closes Monitors', !!learnUp);
    const learnErr = await waitFor(app.cdp, () => {
      const e = document.querySelector('#aanya-learn .ln-err');
      return e ? e.textContent : null;
    }, 5000);
    check('Teach list failure is plain (stub has no /learn)', !!learnErr && !/404|Not Found/.test(learnErr), learnErr || '');
    await app.cdp.evaluate(() => window.AanyaMonitors.open());
    const monUp = await waitFor(app.cdp, () => {
      const l = document.getElementById('aanya-learn');
      const m = document.getElementById('aanya-monitors');
      return l && l.hidden && m && !m.hidden ? true : null;
    });
    check('opening Monitors closes Teach', !!monUp);
    await app.cdp.evaluate(() => window.AanyaConnectors.open());
    const cxUp = await waitFor(app.cdp, () => {
      const c = document.getElementById('aanya-connectors');
      const m = document.getElementById('aanya-monitors');
      return c && !c.hidden && m && m.hidden ? true : null;
    });
    check('opening Connectors closes Monitors', !!cxUp);
    await app.cdp.evaluate(() => window.AanyaLearn.open());
    const learnOverCx = await waitFor(app.cdp, () => {
      const c = document.getElementById('aanya-connectors');
      const l = document.getElementById('aanya-learn');
      return l && !l.hidden && c && c.hidden ? true : null;
    });
    check('opening Teach closes Connectors', !!learnOverCx);

    const leftOpen = await app.cdp.evaluate(() => getComputedStyle(document.getElementById('aanya-learn')).left);
    await clickSel(app.cdp, '#btn-sidebar-collapse');
    const leftCollapsed = await waitFor(app.cdp, () => {
      const l = getComputedStyle(document.getElementById('aanya-learn')).left;
      return document.getElementById('app').classList.contains('sidebar-collapsed') && l === '0px' ? l : null;
    }, 3000);
    check('Teach follows the sidebar closing (no gap)', !!leftCollapsed, leftOpen + ' -> ' + leftCollapsed);
    const lnHead = await app.cdp.evaluate(() => {
      const t = document.getElementById('ln-sidebar');
      const title = document.querySelector('#aanya-learn .ln-title').getBoundingClientRect();
      return { display: getComputedStyle(t).display, titleLeft: Math.round(title.left) };
    });
    check('Teach shows its own sidebar button, and the title clears the traffic lights',
      lnHead.display === 'grid' && lnHead.titleLeft >= 80, JSON.stringify(lnHead));
    await shot(app.cdp, 'learn-collapsed');
    await clickSel(app.cdp, '#ln-sidebar');
    const lnReopened = await waitFor(app.cdp, () => {
      const l = parseInt(getComputedStyle(document.getElementById('aanya-learn')).left, 10);
      return !document.getElementById('app').classList.contains('sidebar-collapsed') && l > 100 ? l : null;
    }, 3000);
    check('Teach header button reopens the sidebar and the surface moves with it', !!lnReopened, String(lnReopened));
    await clickSel(app.cdp, '.convo-item');
    const lnGone = await waitFor(app.cdp, () => (document.getElementById('aanya-learn').hidden ? true : null), 3000);
    check('clicking a conversation closes Teach', !!lnGone);

    check('no renderer exceptions', app.errors.length === 0, app.errors.join(' | '));
  } finally {
    if (app) {
      const how = await stopApp(env, app);
      console.log('  quit ' + how);
    }
    if (stub) await stub.close();
    try { fs.rmSync(env.home, { recursive: true, force: true }); } catch { /* ignore */ }
    try { fs.rmSync(dropFile, { force: true }); } catch { /* ignore */ }
    try { fs.rmSync(pickFile, { force: true }); } catch { /* ignore */ }
  }

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
