#!/usr/bin/env node
'use strict';

/**
 * desktop/lib/logs.js (the authenticated /logs/stream client) plus static
 * guards on the wiring: the Live tab is the command log, the server scope is
 * admin-only in main AND the renderer, and the brain's thinking lines no
 * longer reach the Live tab. Real local HTTP server on an ephemeral port —
 * no Electron, no aanya-server. Run: node scripts/test-logs-scope.js
 */

const assert = require('assert');
const fs = require('fs');
const http = require('http');
const path = require('path');

const { createLogStream, retryDelayMs, streamUrl, httpClosed, networkClosed } = require('../lib/logs');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }

const frame = (o) => `data: ${JSON.stringify(o)}\n\n`;
const noSleep = () => Promise.resolve();

function serve(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push({ url: req.url, headers: req.headers });
    handler(req, res, requests.length);
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({
        base: `http://127.0.0.1:${server.address().port}`,
        requests,
        close: () => new Promise((r) => { server.closeAllConnections?.(); server.close(r); }),
      });
    });
  });
}

async function collect(opts) {
  const frames = [];
  await createLogStream({ ...opts, onEvent: (f) => frames.push(f) });
  return frames;
}

async function testRequestShapeAndFrames() {
  const srv = await serve((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.write(frame({ type: 'hello', scope: 'device', admin: false }));
    res.write(frame({ id: 5, tool: 'run_shell', status: 'ok', backfill: true }));
    res.write(': keepalive\n\n');
    res.end(frame({ id: 9, tool: 'read_file', status: 'error' }));
  });
  const ac = new AbortController();
  const frames = [];
  const done = createLogStream({
    baseUrl: srv.base + '/', token: 'tok-123', scope: 'device', signal: ac.signal,
    sleep: noSleep,
    onEvent: (f) => { frames.push(f); if (f.type === 'logs_closed') ac.abort(); },
  });
  await done;
  const r = srv.requests[0];
  assert.ok(r.url.startsWith('/logs/stream?scope=device&limit=200'), r.url);
  assert.ok(!r.url.includes('after_id'), 'no after_id on first connect');
  assert.strictEqual(r.headers.authorization, 'Bearer tok-123');
  assert.strictEqual(r.headers.accept, 'text/event-stream');
  assert.deepStrictEqual(frames.slice(0, 3).map((f) => f.type || f.tool), ['hello', 'run_shell', 'read_file']);
  assert.strictEqual(frames[1].backfill, true);
  assert.strictEqual(frames[3].type, 'logs_closed');
  assert.strictEqual(frames[3].reason, 'eof');
  await srv.close();
  pass('request shape (url, Bearer, Accept) and parsed frames incl. backfill; EOF reported');
}

async function testForbiddenIsTerminalAndAuthNeutral() {
  const srv = await serve((req, res) => {
    res.writeHead(403, { 'Content-Type': 'application/json' });
    res.end('{"detail":"admin only"}');
  });
  const frames = await collect({ baseUrl: srv.base, token: 't', scope: 'server', sleep: noSleep });
  assert.strictEqual(srv.requests.length, 1, 'no retry after a 403');
  assert.deepStrictEqual(frames, [httpClosed(403, '{"detail":"admin only"}')]);
  assert.strictEqual(frames[0].reason, 'http');
  assert.strictEqual(frames[0].status, 403);
  await srv.close();
  pass('403 -> one logs_closed{http,403}, single request, no retry');
}

async function testOldServer404() {
  const srv = await serve((req, res) => { res.writeHead(404); res.end('Not Found'); });
  const frames = await collect({ baseUrl: srv.base, token: 't', scope: 'device', sleep: noSleep });
  assert.strictEqual(srv.requests.length, 1, 'a 404 must not tight-loop');
  assert.strictEqual(frames[0].status, 404);
  await srv.close();
  pass('404 (older server) is terminal - no tight loop');
}

async function testResumeWithAfterId() {
  const srv = await serve((req, res, n) => {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    if (n === 1) {
      res.write(frame({ id: 100, tool: 'a', status: 'ok' }));
      res.end(frame({ id: 250, tool: 'b', status: 'ok' })); // then the connection drops
    } else {
      res.end(frame({ id: 300, tool: 'c', status: 'ok' }));
    }
  });
  const ac = new AbortController();
  const seen = [];
  await createLogStream({
    baseUrl: srv.base, token: 't', scope: 'device', signal: ac.signal, sleep: noSleep,
    onEvent: (f) => {
      seen.push(f);
      if (f.tool === 'c') ac.abort();
    },
  });
  assert.ok(srv.requests.length >= 2);
  assert.ok(!srv.requests[0].url.includes('after_id'));
  assert.ok(srv.requests[1].url.endsWith('&after_id=250'), srv.requests[1].url);
  assert.strictEqual(seen[seen.length - 1].type, 'logs_closed');
  assert.strictEqual(seen[seen.length - 1].reason, 'abort');
  await srv.close();
  pass('reconnect after a drop resumes with after_id = largest id seen');
}

async function testNetworkErrorRetriesAndAbortStops() {
  const ac = new AbortController();
  let calls = 0;
  const frames = [];
  const fetchImpl = async () => {
    calls += 1;
    if (calls === 3) ac.abort();
    throw new Error('ECONNREFUSED');
  };
  const delays = [];
  await createLogStream({
    baseUrl: 'http://x', token: 't', scope: 'device', signal: ac.signal, fetchImpl,
    sleep: (ms) => { delays.push(ms); return Promise.resolve(); },
    onEvent: (f) => frames.push(f),
  });
  assert.strictEqual(calls, 3);
  assert.deepStrictEqual(frames.slice(0, 2), [networkClosed('network', 'ECONNREFUSED'), networkClosed('network', 'ECONNREFUSED')]);
  assert.deepStrictEqual(delays, [1000, 2000], 'exponential backoff');
  assert.strictEqual(frames[frames.length - 1].reason, 'abort');
  pass('network errors retry with backoff; abort ends the loop');
}

async function testAbortWhileStreaming() {
  const srv = await serve((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.write(frame({ type: 'hello', scope: 'device', admin: false }));
    // held open
  });
  const ac = new AbortController();
  const frames = [];
  const done = createLogStream({
    baseUrl: srv.base, token: 't', scope: 'device', signal: ac.signal,
    onEvent: (f) => { frames.push(f); if (f.type === 'hello') setTimeout(() => ac.abort(), 20); },
  });
  await done;
  assert.strictEqual(frames[frames.length - 1].reason, 'abort');
  assert.strictEqual(srv.requests.length, 1);
  await srv.close();
  pass('abort mid-stream ends cleanly with logs_closed{abort}');
}

function testHelpers() {
  assert.strictEqual(retryDelayMs(0), 1000);
  assert.strictEqual(retryDelayMs(10), 15000);
  assert.strictEqual(streamUrl('http://h/', 'server', 0), 'http://h/logs/stream?scope=server&limit=200');
  assert.strictEqual(streamUrl('http://h', 'device', 7), 'http://h/logs/stream?scope=device&limit=200&after_id=7');
  pass('helpers: backoff cap and url building');
}

function read(rel) { return fs.readFileSync(path.join(__dirname, '..', rel), 'utf8'); }

function testWiringGuards() {
  const main = read('main.js');
  const handler = main.slice(main.indexOf("ipcMain.handle('logs:start'"), main.indexOf("ipcMain.handle('logs:stop'"));
  assert.ok(handler.includes("scope === 'server' && !isAdminStatus(st)"), 'main refuses server scope for non-admins');
  assert.ok(handler.includes('status: 403'));
  assert.ok(!handler.includes('api.request('), 'must not go through api.request (would sign the user out on 403)');
  assert.ok(handler.includes('createLogStream('));
  assert.ok(/function onAuthChanged\(status\) \{\s*[^}]*abortAllLogStreams\(\)/.test(main), 'log streams stop on auth change');
  assert.ok(main.includes('AANYA_DEV_LOGS') && main.includes('function isDevLogsEnv'), 'dev-logs env flag in main');
  assert.ok(main.includes('masked.devLogs') || main.includes('devLogs = isDevLogsEnv'), 'devLogs surfaced to renderer');
  // AUTHZ comment must stay next to the flag so a future edit can't forget.
  assert.ok(/AUTHZ:[\s\S]*cannot become an authz bypass/i.test(main)
    && /does not request scope=server/i.test(main),
    'authz argument documented next to the flag');
  const preload = read('preload.js');
  for (const k of ['logsStart', 'logsStop', 'onLogsEvent']) assert.ok(preload.includes(k), k);

  const app = read('renderer/app.js');
  // Production path: brain lines must NOT unconditionally feed Live.
  // addLiveLine exists but is gated by isDevLogs() — never call it without the gate.
  assert.ok(app.includes('function isDevLogs()'), 'isDevLogs helper');
  assert.ok(app.includes('function addLiveLine'), 'addLiveLine restored for AANYA_DEV_LOGS');
  assert.ok(/if \(isDevLogs\(\)\) addLiveLine/.test(app), 'WS activity/task_log Live feed is gated');
  assert.ok(/if \(isDevLogs\(\)\) return;/.test(app) || /if \(!isDevLogs\(\)\) return;/.test(app),
    'addLiveLine / setCmdScope gated');
  const ws = app.slice(app.indexOf('function handleWsEvent'), app.indexOf("if (ev.type === 'task') {", app.indexOf('function handleWsEvent')));
  assert.ok(ws.includes('isDevLogs()') && ws.includes('addLiveLine'), 'handleWsEvent Live feed is gated by isDevLogs');
  assert.ok(ws.includes('appendThoughtStep'), 'thoughts panel still fed from ws activity');
  assert.ok(ws.includes('recent_activity'), 'task cards still fed from ws task_log');
  const se = app.slice(app.indexOf('function handleStreamEvent'), app.indexOf("if (event.type === 'task') {", app.indexOf('function handleStreamEvent')));
  assert.ok(se.includes('appendThoughtStep') && !se.includes('addLiveLine'));
  assert.ok(app.includes('function cmdScopeAllowed(scope)') && app.includes("scope === 'server' && isAdminUser()"), 'renderer gate');
  assert.ok(app.includes("isAdminUser() ? 'server' : 'device'"), 'default scope: admin server, others device');
  assert.ok(/if \(isDevLogs\(\)\) return 'device'/.test(app), 'devLogs forces device scope (never server)');
  pass('wiring: main gate, no api.request, preload bridge, brain lines gated by AANYA_DEV_LOGS, thoughts/tasks intact');
}

(async () => {
  testHelpers();
  await testRequestShapeAndFrames();
  await testForbiddenIsTerminalAndAuthNeutral();
  await testOldServer404();
  await testResumeWithAfterId();
  await testNetworkErrorRetriesAndAbortStops();
  await testAbortWhileStreaming();
  testWiringGuards();
  console.log(`\n${passed} passed`);
})().catch((err) => { console.error(err); process.exit(1); });
