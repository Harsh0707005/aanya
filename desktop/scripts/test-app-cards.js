#!/usr/bin/env node
'use strict';

// Pure logic behind app work in the chat: renderer/app-cards.js.
// No DOM, no network.

const assert = require('assert');
const C = require('../renderer/app-cards.js');
const A = require('../renderer/connectors-apps.js');

function pass(msg) { console.log('ok - ' + msg); }

function testParse() {
  assert.deepStrictEqual(C.parseAppLine('using app gmail: Gmail · Send email · Work'),
    { type: 'use', slug: 'gmail', app: 'Gmail', action: 'Send email', account: 'Work' });
  assert.deepStrictEqual(C.parseAppLine('using app google_calendar: Google Calendar · List events'),
    { type: 'use', slug: 'google_calendar', app: 'Google Calendar', action: 'List events', account: null });
  assert.deepStrictEqual(C.parseAppLine('connect app gmail: Gmail · Personal'),
    { type: 'connect', slug: 'gmail', app: 'Gmail', account: 'Personal' });
  assert.deepStrictEqual(C.parseAppLine('connect app notion: Notion'),
    { type: 'connect', slug: 'notion', app: 'Notion', account: null });
  // with the stream's prefixes
  for (const prefix of ['→ ', '  ↳ ', '┃ t1 ', '┃ t12 ↳ ', '\x1b[2m→ \x1b[0m']) {
    const p = C.parseAppLine(prefix + 'using app slack: Slack · Send message');
    assert.ok(p && p.slug === 'slack' && p.action === 'Send message', JSON.stringify(prefix));
  }
  // an account name may itself contain " · "? keep everything after the action
  assert.strictEqual(C.parseAppLine('using app gmail: Gmail · Send · A · B').account, 'A · B');
  // not app lines
  for (const no of ['using tool: run_shell(ls)', 'tool gmail done', 'using app : Gmail', 'connect app bad slug: X', '', null]) {
    assert.strictEqual(C.parseAppLine(no), null, String(no));
  }
  assert.strictEqual(C.parseAppLine('using app GMAIL: Gmail · Send').slug, 'gmail');
  pass('parse both line formats, with and without prefixes');
}

function testDedupe() {
  const reqs = C.collectConnectRequests([
    'connect app gmail: Gmail · Personal',
    { text: '↳ connect app gmail: Gmail · personal' },     // same account, other case
    'connect app gmail: Gmail · Work',
    'using app gmail: Gmail · Send email',
    'connect app notion: Notion',
    { text: 'connect app notion: Notion' },
    { kind: 'tool', name: 'x' },
    null,
  ]);
  assert.deepStrictEqual(reqs.map((r) => C.cardKey(r)), ['gmail|personal', 'gmail|work', 'notion|']);
  assert.strictEqual(reqs[0].account, 'Personal', 'first spelling wins');
  assert.deepStrictEqual(C.collectConnectRequests([]), []);
  assert.deepStrictEqual(C.collectConnectRequests(undefined), []);
  pass('one card per app + account');
}

function testWords() {
  const g = { slug: 'gmail', app: 'Gmail', account: 'Personal' };
  assert.strictEqual(C.cardTitle(g), 'Connect Gmail as Personal?');
  assert.strictEqual(C.cardTitle({ app: 'Gmail' }), 'Connect Gmail?');
  assert.strictEqual(C.cardNeedLine(g), 'aanya needs access to your Gmail for this.');
  assert.strictEqual(C.connectedLine(g), 'Gmail (Personal) is connected');
  assert.strictEqual(C.connectedLine({ app: 'Gmail' }), 'Gmail is connected');
  assert.strictEqual(C.dismissedLine(g), 'Gmail not connected');
  assert.strictEqual(C.continueText(g), 'Connected Gmail, go ahead.');
  assert.strictEqual(C.usePhrase({ app: 'Gmail' }), 'Using Gmail…');
  assert.strictEqual(C.logoUrl('google_calendar'), 'https://logos.composio.dev/api/google_calendar');
  assert.strictEqual(C.logoUrl('../x'), '');
  pass('plain words and logo urls');
}

function testStrip() {
  const L = 'https://connect.composio.dev/link/lk_abc123';
  const cases = [
    [`Please connect Gmail first: [Connect Gmail](${L})`, 'Please connect Gmail first.'],
    [`Open this link: ${L}`, ''],
    [`Sign in here: <${L}>.`, ''],
    [`I need Gmail. Link: ${L}\n\nThen I can send it.`, 'I need Gmail.\n\nThen I can send it.'],
    [`- Gmail: ${L}\n- Notion is ready`, '- Gmail\n- Notion is ready'],
    [`Click [here](${L}) to connect (${L}).`, ''],
    [`Steps:\n1. ${L}\n2. Come back`, 'Steps:\n2. Come back'],
    [`To send it I need your Gmail connected: ${L}\nOnce done, tell me.`, 'To send it I need your Gmail connected.\nOnce done, tell me.'],
    [`Your Gmail isn't connected yet (sign-in link: ${L}). Connect it and I'll send the email.`,
      'Your Gmail isn\'t connected yet. Connect it and I\'ll send the email.'],
  ];
  for (const [inp, want] of cases) assert.strictEqual(C.stripConnectLinks(inp), want, inp);
  // nothing else is touched
  const keep = 'See [the docs](https://example.com/link/x) and https://composio.dev/pricing.';
  assert.strictEqual(C.stripConnectLinks(keep), keep);
  assert.strictEqual(C.stripConnectLinks(''), '');
  assert.ok(!C.stripConnectLinks(`a ${L} b ${L}?x=1 c`).includes('composio'));
  pass('raw Composio connect links are removed and the sentence tidied');
}

function testPlan() {
  const app = A.normalizeApp({ slug: 'gmail', name: 'Gmail', status: 'connected', accounts: [
    { id: 'a1', name: 'Work', status: 'connected' },
    { id: 'a2', name: 'Personal', status: 'expired' },
  ] });
  assert.deepStrictEqual(C.planConnect(app, 'work'), { kind: 'already', accountId: 'a1', name: 'Work' });
  assert.deepStrictEqual(C.planConnect(app, 'Personal'), { kind: 'reconnect', accountId: 'a2', name: 'Personal' });
  assert.deepStrictEqual(C.planConnect(app, 'Side'), { kind: 'new', name: 'Side' });
  assert.deepStrictEqual(C.planConnect(app, null), { kind: 'already' });
  const none = A.normalizeApp({ slug: 'notion', status: 'disconnected' });
  assert.deepStrictEqual(C.planConnect(none, null), { kind: 'first' });
  const unfinished = A.normalizeApp({ slug: 'x', status: 'pending', accounts: [{ id: 'p', name: 'Account 1', status: 'pending' }] });
  assert.deepStrictEqual(C.planConnect(unfinished, null), { kind: 'reconnect', accountId: 'p', name: 'Account 1' });
  assert.deepStrictEqual(C.planBody({ kind: 'reconnect', accountId: 'a2' }), { account_id: 'a2' });
  assert.deepStrictEqual(C.planBody({ kind: 'new', name: 'Side' }), { name: 'Side' });
  assert.deepStrictEqual(C.planBody({ kind: 'first' }), {});
  assert.deepStrictEqual(C.planBody(null), {});
  assert.strictEqual(C.isConnectedFor(app, 'WORK'), true);
  assert.strictEqual(C.isConnectedFor(app, 'Personal'), false);
  assert.strictEqual(C.isConnectedFor(app, null), true);
  assert.strictEqual(C.isConnectedFor(none, null), false);
  assert.strictEqual(C.isConnectedFor(null, null), false);
  pass('which connect call: already / reconnect / new / first');
}

function testStates() {
  const run = (events, from = 'offer') => events.reduce((p, e) => C.next(p, e), from);
  assert.strictEqual(run(['connect', 'open', 'waiting', 'connected']), 'connected');
  assert.strictEqual(run(['connect', 'keyhint', 'open', 'waiting', 'connected']), 'connected');
  assert.strictEqual(run(['connect', 'already']), 'connected');
  assert.strictEqual(run(['connect', 'open', 'waiting', 'timeout', 'retry']), 'checking');
  assert.strictEqual(run(['connect', 'open', 'waiting', 'failed', 'dismiss']), 'dismissed');
  assert.strictEqual(run(['connect', 'open', 'waiting', 'cancel']), 'offer');
  assert.strictEqual(run(['dismiss', 'reopen']), 'offer');
  assert.strictEqual(run(['connect', 'error', 'retry']), 'checking');
  assert.strictEqual(run(['already'], 'dismissed'), 'connected', 'a history check can still find it connected');
  // invalid events change nothing
  assert.strictEqual(C.next('offer', 'connected'), 'offer');
  assert.strictEqual(C.next('connected', 'cancel'), 'connected');
  assert.strictEqual(C.next('nonsense', 'connect'), 'nonsense');
  assert.deepStrictEqual(C.buttonsFor('offer'), ['connect', 'dismiss']);
  assert.deepStrictEqual(C.buttonsFor('waiting'), ['reopen', 'cancel']);
  assert.deepStrictEqual(C.buttonsFor('keyhint'), ['continue', 'cancel']);
  assert.deepStrictEqual(C.buttonsFor('connected'), ['continue-chat']);
  assert.deepStrictEqual(C.buttonsFor('dismissed'), ['reopen']);
  // every phase that can be reached has a button list
  for (const p of Object.keys(C.TRANSITIONS)) assert.ok(Array.isArray(C.buttonsFor(p)), p);
  pass('card state transitions');
}

testParse();
testDedupe();
testWords();
testStrip();
testPlan();
testStates();
console.log('test-app-cards: all passed');
