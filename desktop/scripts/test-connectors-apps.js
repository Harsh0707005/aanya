#!/usr/bin/env node
'use strict';

// Pure helpers behind the Connectors → Apps (Composio) section:
// renderer/connectors-apps.js. No DOM, no network, fake timers.

const assert = require('assert');
const A = require('../renderer/connectors-apps.js');

function pass(msg) { console.log('ok - ' + msg); }

function testStatus() {
  assert.deepStrictEqual(A.appStatusInfo('connected'), { key: 'connected', cls: 'is-connected', label: 'Connected' });
  assert.strictEqual(A.appStatusInfo('disconnected').label, 'Not connected');
  assert.strictEqual(A.appStatusInfo('pending').label, 'Waiting for you');
  assert.strictEqual(A.appStatusInfo('expired').label, 'Expired');
  assert.strictEqual(A.appStatusInfo('failed').cls, 'is-error');
  assert.strictEqual(A.appStatusInfo('INITIATED').label, 'Not connected', 'unknown → not connected');
  assert.strictEqual(A.appStatusInfo(undefined).key, 'disconnected');

  assert.strictEqual(A.connectLabel('connected'), null);
  assert.strictEqual(A.connectLabel('disconnected'), 'Connect');
  assert.strictEqual(A.connectLabel('pending'), 'Connect');
  assert.strictEqual(A.connectLabel('expired'), 'Reconnect');
  assert.strictEqual(A.connectLabel('failed'), 'Reconnect');
  assert.strictEqual(A.canDisconnect('connected'), true);
  assert.strictEqual(A.canDisconnect('expired'), true);
  assert.strictEqual(A.canDisconnect('disconnected'), false);
  pass('status → pill label / button');
}

function testLogo() {
  assert.strictEqual(A.safeLogoUrl('https://logos.composio.dev/api/gmail'), 'https://logos.composio.dev/api/gmail');
  assert.strictEqual(A.safeLogoUrl('http://logos.composio.dev/api/gmail'), '');
  assert.strictEqual(A.safeLogoUrl('https://logos.composio.dev.evil.com/x'), '');
  assert.strictEqual(A.safeLogoUrl('https://logos.composio.dev/a" onerror="x'), '');
  assert.strictEqual(A.safeLogoUrl('javascript:alert(1)'), '');
  assert.strictEqual(A.safeLogoUrl(null), '');
  pass('only logos.composio.dev logos render');
}

function testNormalize() {
  const r = A.normalizeAppsResponse({
    configured: true,
    apps: [
      { slug: 'gmail', name: 'Gmail', logo: 'https://logos.composio.dev/api/gmail', status: 'connected' },
      { slug: 'gmail', name: 'dup' },
      { name: 'no slug' },
      null,
      { slug: 'google_calendar', status: 'weird' },
    ],
    next_cursor: 'c2',
  });
  assert.strictEqual(r.configured, true);
  assert.deepStrictEqual(r.apps.map((a) => a.slug), ['gmail', 'google_calendar']);
  assert.strictEqual(r.apps[1].name, 'Google Calendar', 'name falls back to the slug in words');
  assert.strictEqual(r.apps[1].status, 'disconnected');
  assert.strictEqual(r.nextCursor, 'c2');
  assert.strictEqual(A.normalizeAppsResponse({ configured: false, apps: [] }).configured, false);
  assert.strictEqual(A.normalizeAppsResponse({}).configured, false, 'no list → hidden');
  assert.strictEqual(A.normalizeAppsResponse(null).configured, false);
  assert.strictEqual(A.normalizeAppsResponse({ apps: [], next_cursor: null }).nextCursor, null);
  pass('normalizeAppsResponse');
}

function testMergeAndPaths() {
  const a = [{ slug: 'gmail', status: 'disconnected' }, { slug: 'slack', status: 'disconnected' }];
  const b = [{ slug: 'slack', status: 'connected' }, { slug: 'notion', status: 'disconnected' }];
  const m = A.mergeApps(a, b);
  assert.deepStrictEqual(m.map((x) => x.slug), ['gmail', 'slack', 'notion']);
  assert.strictEqual(m[1].status, 'connected', 'newer data wins, place kept');
  const r = A.replaceApp(a, { slug: 'gmail', status: 'connected' });
  assert.strictEqual(r[0].status, 'connected');
  assert.strictEqual(a[0].status, 'disconnected', 'replaceApp does not mutate');

  assert.strictEqual(A.appsPath({}), '/connectors/apps?limit=50');
  assert.strictEqual(A.appsPath({ search: '  google cal ', cursor: 'a/b' }), '/connectors/apps?search=google%20cal&cursor=a%2Fb&limit=50');
  assert.strictEqual(A.appPath('gmail'), '/connectors/apps/gmail');
  assert.strictEqual(A.appPath('a b', 'connect'), '/connectors/apps/a%20b/connect');
  assert.strictEqual(A.appsPath({ limit: 100 }), '/connectors/apps?limit=100');

  const seen = {};
  const p1 = A.freshApps(seen, [{ slug: 'gmail' }, { slug: 'slack' }, { slug: 'gmail' }, null, {}]);
  assert.deepStrictEqual(p1.map((x) => x.slug), ['gmail', 'slack'], 'de-duped within a page');
  const p2 = A.freshApps(seen, [{ slug: 'slack' }, { slug: 'notion' }]);
  assert.deepStrictEqual(p2.map((x) => x.slug), ['notion'], 'an app already on screen is not appended again');

  const parts = A.partitionApps([
    { slug: 'a', status: 'connected' }, { slug: 'b', status: 'disconnected' }, { slug: 'c', status: 'pending' },
    { slug: 'd', status: 'expired' }, { slug: 'e', status: 'failed' },
  ]);
  assert.deepStrictEqual(parts.yours.map((x) => x.slug), ['a', 'c', 'd'], 'Your apps: connected / pending / expired');
  assert.deepStrictEqual(parts.all.map((x) => x.slug), ['b', 'e']);
  pass('mergeApps / replaceApp / paths / freshApps / partitionApps');
}

function testKeyApps() {
  const signIn = A.normalizeApp({ slug: 'gmail', name: 'Gmail', connect: 'sign_in', connect_hint: null,
    description: '  Read and\n send   mail ', category: 'email' });
  assert.strictEqual(signIn.connect, 'sign_in');
  assert.strictEqual(A.needsKey(signIn), false);
  assert.strictEqual(A.keyHint(signIn), null, 'sign-in apps get no hint');
  assert.strictEqual(signIn.description, 'Read and send mail');
  assert.strictEqual(signIn.category, 'email');
  assert.strictEqual(A.normalizeApp({ slug: 'x', description: 'a'.repeat(300) }).description.length, 200);
  assert.strictEqual(A.normalizeApp({ slug: 'x' }).connect, 'sign_in', 'missing connect → sign in');

  const key = A.normalizeApp({ slug: 'perplexity', name: 'Perplexity', connect: 'api_key',
    connect_hint: 'You\u2019ll need an API key from Perplexity. You enter it on the connect page; aanya never sees it.',
    key_help_url: 'https://docs.perplexity.ai/keys' });
  assert.strictEqual(A.needsKey(key), true);
  assert.ok(/API key from Perplexity/.test(A.keyHint(key)), 'server hint used verbatim');
  assert.strictEqual(key.key_help_url, 'https://docs.perplexity.ai/keys');
  const bare = A.normalizeApp({ slug: 'acme', name: 'Acme', connect: 'api_key', key_help_url: 'javascript:alert(1)' });
  assert.ok(/API key from Acme/.test(A.keyHint(bare)) && /never sees it/.test(A.keyHint(bare)), 'fallback hint');
  assert.strictEqual(bare.key_help_url, null, 'only https help links');
  assert.strictEqual(A.normalizeApp({ slug: 'y', key_help_url: 'http://x.y' }).key_help_url, null);

  assert.strictEqual(A.normalizeKind('api_key'), 'api_key');
  assert.strictEqual(A.normalizeKind('sign_in'), 'sign_in');
  assert.strictEqual(A.normalizeKind('bogus'), '');
  assert.strictEqual(A.appsPath({ kind: 'api_key' }), '/connectors/apps?kind=api_key&limit=50');
  assert.strictEqual(A.appsPath({ kind: 'bogus' }), '/connectors/apps?limit=50', 'unknown kind never sent');
  assert.strictEqual(A.appsPath({ search: 'p', kind: 'sign_in', cursor: '50' }), '/connectors/apps?search=p&kind=sign_in&cursor=50&limit=50');
  pass('api-key apps: label / hint / help link / kind filter');
}

function testLatest() {
  const l = A.createLatest();
  const t1 = l.next();
  const t2 = l.next();
  assert.strictEqual(l.isLatest(t1), false, 'a stale search answer is ignored');
  assert.strictEqual(l.isLatest(t2), true);
  pass('createLatest drops stale answers');
}

// Fake clock + timers; fetchStatus answers from a script.
function harness(answers, opts = {}) {
  let t = 0;
  let queue = [];
  const events = [];
  let calls = 0;
  const setT = (fn, ms) => { const h = { fn, at: t + ms }; queue.push(h); return h; };
  const clearT = (h) => { queue = queue.filter((x) => x !== h); };
  const poller = A.createConnectPoller({
    initialStatus: opts.initialStatus,
    intervalMs: 3000,
    timeoutMs: opts.timeoutMs || 300000,
    setTimeout: setT,
    clearTimeout: clearT,
    now: () => t,
    fetchStatus: () => {
      const a = answers[Math.min(calls, answers.length - 1)];
      calls++;
      return a instanceof Error ? Promise.reject(a) : Promise.resolve(a);
    },
    onChange: (phase, app) => events.push([phase, app && app.status]),
  });
  async function advance(ms) {
    const end = t + ms;
    for (;;) {
      queue.sort((x, y) => x.at - y.at);
      const next = queue[0];
      if (!next || next.at > end) break;
      queue.shift();
      t = next.at;
      next.fn();
      await new Promise((r) => setImmediate(r));
    }
    t = end;
  }
  return { poller, events, advance, calls: () => calls, pending: () => queue.length };
}

async function testPoller() {
  // pending, a network blip, then connected.
  let h = harness([{ status: 'pending' }, new Error('blip'), { status: 'connected' }]);
  h.poller.start();
  assert.deepStrictEqual(h.events, [['waiting', null]]);
  await h.advance(9000);
  assert.deepStrictEqual(h.events, [['waiting', null], ['connected', 'connected']]);
  assert.strictEqual(h.poller.phase(), 'connected');
  assert.strictEqual(h.calls(), 3);
  assert.strictEqual(h.pending(), 0, 'no timer left after finishing');
  await h.advance(30000);
  assert.strictEqual(h.calls(), 3, 'stops polling once connected');

  // never finishes → timeout after 5 minutes (~100 polls), then nothing more.
  h = harness([{ status: 'pending' }]);
  h.poller.start();
  await h.advance(300000);
  assert.strictEqual(h.poller.phase(), 'timeout');
  assert.ok(h.calls() >= 98 && h.calls() <= 100, 'polled every 3 s: ' + h.calls());
  const n = h.calls();
  await h.advance(60000);
  assert.strictEqual(h.calls(), n);

  // cancel stops it.
  h = harness([{ status: 'pending' }]);
  h.poller.start();
  await h.advance(3000);
  h.poller.cancel();
  assert.strictEqual(h.poller.phase(), 'cancelled');
  await h.advance(30000);
  assert.strictEqual(h.calls(), 1);
  assert.deepStrictEqual(h.events[h.events.length - 1], ['cancelled', null]);

  // a fresh failure is final…
  h = harness([{ status: 'failed' }]);
  h.poller.start();
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'failed');

  // …but Reconnect of an already-failed app keeps waiting through the old 'failed'.
  h = harness([{ status: 'failed' }, { status: 'failed' }, { status: 'connected' }], { initialStatus: 'failed' });
  h.poller.start();
  await h.advance(9000);
  assert.strictEqual(h.poller.phase(), 'connected');

  // start() twice does not double-poll.
  h = harness([{ status: 'pending' }]);
  h.poller.start();
  h.poller.start();
  await h.advance(3000);
  assert.strictEqual(h.calls(), 1);
  h.poller.cancel();
  pass('connect poller: connected / timeout / cancel / failed / reconnect');
}

function testWindowing() {
  const W = A.WINDOW;
  // Chunks cover every slug once, in order, none larger than the chunk size.
  const slugs = Array.from({ length: 1518 }, (_, i) => `a${i}`);
  const chunks = A.chunkSlugs(slugs, W.chunkSize);
  assert.strictEqual(chunks.length, Math.ceil(1518 / W.chunkSize));
  assert.ok(chunks.every((c) => c.length >= 1 && c.length <= W.chunkSize));
  assert.deepStrictEqual([].concat(...chunks), slugs);
  assert.deepStrictEqual(A.chunkSlugs([], 30), []);
  // A chunk is kept while one of its cards is mid-flow, confirming, busy or focused.
  const ctx = { flows: { a: { phase: 'idle' }, b: { phase: 'waiting' } }, confirm: null, busy: {}, focused: null };
  assert.strictEqual(A.chunkPinned(['a'], ctx), false);
  assert.strictEqual(A.chunkPinned(['a', 'b'], ctx), true);
  assert.strictEqual(A.chunkPinned(['c'], { confirm: 'c' }), true);
  assert.strictEqual(A.chunkPinned(['c'], { busy: { c: 'connect' } }), true);
  assert.strictEqual(A.chunkPinned(['c'], { focused: 'c' }), true);
  assert.strictEqual(A.chunkPinned(['c'], {}), false);
  // A blank chunk's height: rows x measured row height + gaps; a first guess before any measure.
  assert.strictEqual(A.estimateHeight(30, 3, 120, 12), 10 * 120 + 9 * 12);
  assert.strictEqual(A.estimateHeight(31, 3, 120, 12), 11 * 120 + 10 * 12);
  assert.strictEqual(A.estimateHeight(30, 0, 0, 12), 30 * W.estCardPx + 29 * 12);
  assert.strictEqual(A.estimateHeight(0, 3, 120, 12), 0);
  // The page holds at most the chunks within the margin either side of the view:
  // even a tall view keeps the card count well under the full list.
  const viewPx = 1200;
  const rowsInWindow = Math.ceil((viewPx + 2 * W.keepMarginPx) / W.estCardPx) + 2;
  assert.ok(rowsInWindow * 3 < 1518 / 4, `window too large: ${rowsInWindow * 3} cards`);
  pass('windowing: chunks, pinned chunks, blank heights');
}

(async () => {
  testStatus();
  testWindowing();
  testLogo();
  testNormalize();
  testMergeAndPaths();
  testLatest();
  testKeyApps();
  await testPoller();
  console.log('test-connectors-apps: all passed');
})().catch((e) => { console.error(e); process.exit(1); });
