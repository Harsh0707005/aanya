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
  // Logos come through aanya: the server's /connectors/logo/<slug>, or an
  // older server's partner URL mapped by slug. Never a remote URL in the page.
  assert.strictEqual(A.safeLogoUrl('/connectors/logo/gmail'), 'aanya-media://logo/gmail');
  assert.strictEqual(A.safeLogoUrl('https://logos.composio.dev/api/gmail'), 'aanya-media://logo/gmail');
  assert.strictEqual(A.safeLogoUrl('http://logos.composio.dev/api/gmail'), '');
  assert.strictEqual(A.safeLogoUrl('https://logos.composio.dev.evil.com/x'), '');
  assert.strictEqual(A.safeLogoUrl('/connectors/logo/../x'), '');
  assert.strictEqual(A.safeLogoUrl('javascript:alert(1)'), '');
  assert.strictEqual(A.safeLogoUrl(null), '');
  pass('logos load only through aanya');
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
    pick: opts.pick,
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
  assert.strictEqual(A.chunkPinned(['c'], { editing: 'c' }), true, 'renaming an account pins its chunk');
  assert.strictEqual(A.chunkPinned(['c'], { flows: { c: { phase: 'naming' } } }), true, 'naming a new account pins it');
  assert.strictEqual(A.chunkPinned(['c'], { flows: { c: { phase: 'keyhint' } } }), true);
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

function testAccounts() {
  // normalize: oldest first, de-duped by id, unknown status → pending, max default 10.
  const app = A.normalizeApp({
    slug: 'gmail', name: 'Gmail', status: 'connected', max_accounts: 3,
    accounts: [
      { id: 'a1', name: 'Work', status: 'connected' },
      { id: 'a2', name: 'Personal', status: 'expired' },
      { id: 'a1', name: 'dup', status: 'failed' },
      { name: 'no id' },
      { id: 'a3', name: '', status: 'weird' },
    ],
  });
  assert.deepStrictEqual(app.accounts, [
    { id: 'a1', name: 'Work', status: 'connected' },
    { id: 'a2', name: 'Personal', status: 'expired' },
    { id: 'a3', name: 'Account', status: 'pending' },
  ]);
  assert.strictEqual(app.max_accounts, 3);
  assert.strictEqual(A.normalizeApp({ slug: 'x' }).max_accounts, A.MAX_ACCOUNTS);
  assert.deepStrictEqual(A.normalizeApp({ slug: 'x' }).accounts, []);

  // status words for an account row
  assert.strictEqual(A.accountStatusInfo('connected').label, 'Connected');
  assert.strictEqual(A.accountStatusInfo('pending').label, 'Waiting for you');
  assert.strictEqual(A.accountStatusInfo('expired').label, 'Expired');
  assert.strictEqual(A.accountStatusInfo('failed').label, 'Didn\u2019t connect');
  assert.strictEqual(A.accountStatusInfo('nonsense').label, 'Waiting for you');

  // which actions a row gets
  assert.deepStrictEqual(A.accountActions({ status: 'connected' }), ['rename', 'disconnect']);
  for (const st of ['expired', 'failed', 'pending']) {
    assert.deepStrictEqual(A.accountActions({ status: st }), ['rename', 'reconnect', 'disconnect'], st);
  }

  // the app's status is the best of its accounts
  assert.strictEqual(A.bestStatus([{ status: 'failed' }, { status: 'expired' }]), 'expired');
  assert.strictEqual(A.bestStatus([{ status: 'pending' }, { status: 'connected' }]), 'connected');
  assert.strictEqual(A.bestStatus([]), 'disconnected');

  // "Add another account": only with one or more accounts, and below the max
  assert.strictEqual(A.canAddAccount({ accounts: [] }), false);
  assert.strictEqual(A.canAddAccount(app), false, '3 of max 3');
  assert.strictEqual(A.canAddAccount(Object.assign({}, app, { max_accounts: 10 })), true);

  // name validation mirrors the server: 1-40 of letters, numbers, spaces and . @ ' & + - _
  const v = A.validateAccountName;
  assert.deepStrictEqual(v('  Work   Mail ', []), { ok: true, name: 'Work Mail' });
  for (const ok of ["O'Brien & Co.", 'me@work.com', 'Team_2-B+', 'José', '工作', 'a'.repeat(40)]) {
    assert.strictEqual(v(ok, []).ok, true, ok);
  }
  for (const bad of ['', '   ', 'a'.repeat(41), 'bad/name', 'semi;colon', 'tab\there? no', '<b>', 'emoji 😀']) {
    const r = v(bad, []);
    assert.strictEqual(r.ok, false, bad);
    assert.ok(r.error && !/\b(400|409|regex|invalid)\b/i.test(r.error), 'plain sentence: ' + r.error);
  }
  assert.strictEqual(v('work', app.accounts).ok, false, 'taken, case-insensitive');
  assert.ok(/already have an account named Work/.test(v('WORK', app.accounts).error));
  assert.strictEqual(v('Work', app.accounts, 'a1').ok, true, 'a rename may keep its own name');
  assert.strictEqual(v('Personal', app.accounts, 'a1').ok, false, '...but not take another one');

  // picking the polled account out of a refreshed app: id first, then name
  const fresh = A.normalizeApp({ slug: 'gmail', accounts: [
    { id: 'a1', name: 'Work', status: 'connected' }, { id: 'n9', name: 'Side', status: 'pending' }] });
  assert.strictEqual(A.pickAccount(fresh, 'n9', 'Other').id, 'n9');
  assert.strictEqual(A.pickAccount(fresh, 'missing', 'side').id, 'n9', 'falls back to the name');
  assert.strictEqual(A.pickAccount(fresh, 'missing', 'nope'), null);
  assert.strictEqual(A.pickAccount(fresh, null, null), null);
  assert.strictEqual(A.pickAccount({}, 'x', 'y'), null);

  // the POST /connect body
  assert.deepStrictEqual(A.connectBody({ mode: 'first' }), {});
  assert.deepStrictEqual(A.connectBody(null), {});
  assert.deepStrictEqual(A.connectBody({ mode: 'new', name: 'Work' }), { name: 'Work' });
  assert.deepStrictEqual(A.connectBody({ mode: 'reconnect', accountId: 'a2', name: 'Personal' }), { account_id: 'a2' });

  // local updates after disconnect / rename
  const less = A.withoutAccount(app, 'a1');
  assert.deepStrictEqual(less.accounts.map((a) => a.id), ['a2', 'a3']);
  assert.strictEqual(less.status, 'pending');
  assert.strictEqual(A.withoutAccount(less, 'a2').status, 'pending');
  assert.strictEqual(A.withoutAccount(A.withoutAccount(less, 'a2'), 'a3').status, 'disconnected');
  assert.strictEqual(app.accounts.length, 3, 'withoutAccount does not mutate');
  const renamed = A.withAccountName(app, 'a2', 'Home');
  assert.strictEqual(renamed.accounts[1].name, 'Home');
  assert.strictEqual(app.accounts[1].name, 'Personal');

  // the sidebar badge: accounts that are expired or failed, across apps
  assert.strictEqual(A.needsAttention([app, A.normalizeApp({ slug: 'y', accounts: [{ id: 'b', name: 'B', status: 'failed' }] })]), 2);
  assert.strictEqual(A.needsAttention([]), 0);

  assert.strictEqual(A.accountPath('gmail', 'ac 1', 'rename'), '/connectors/apps/gmail/accounts/ac%201/rename');
  pass('accounts: normalize / status words / row actions / name rules / pick / body / badge');
}

async function testAccountPoller() {
  // Adding "Side" next to a connected "Work": the app reads connected the whole
  // time, so the poller must watch the NEW account, not the app.
  const work = { id: 'a1', name: 'Work', status: 'connected' };
  const pick = (app) => A.pickAccount(app, 'n9', 'Side');
  let h = harness([
    { status: 'connected', accounts: [work] },
    { status: 'connected', accounts: [work, { id: 'n9', name: 'Side', status: 'pending' }] },
    { status: 'connected', accounts: [work, { id: 'n9', name: 'Side', status: 'connected' }] },
  ], { initialStatus: 'disconnected', pick });
  h.poller.start();
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'waiting', 'account not there yet → keep waiting');
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'waiting');
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'connected');

  // Reconnecting a failed account keeps waiting through its old 'failed'.
  h = harness([
    { status: 'connected', accounts: [work, { id: 'a2', name: 'P', status: 'failed' }] },
    { status: 'connected', accounts: [work, { id: 'a2', name: 'P', status: 'connected' }] },
  ], { initialStatus: 'failed', pick: (app) => A.pickAccount(app, 'a2', 'P') });
  h.poller.start();
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'waiting');
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'connected');

  // A new account that fails is final.
  h = harness([{ status: 'connected', accounts: [work, { id: 'n9', name: 'Side', status: 'failed' }] }],
    { initialStatus: 'disconnected', pick });
  h.poller.start();
  await h.advance(3000);
  assert.strictEqual(h.poller.phase(), 'failed');
  pass('connect poller watches the account being connected');
}

(async () => {
  testStatus();
  testWindowing();
  testLogo();
  testNormalize();
  testMergeAndPaths();
  testLatest();
  testKeyApps();
  testAccounts();
  await testPoller();
  await testAccountPoller();
  console.log('test-connectors-apps: all passed');
})().catch((e) => { console.error(e); process.exit(1); });
