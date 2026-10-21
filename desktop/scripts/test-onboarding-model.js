#!/usr/bin/env node
'use strict';

/**
 * renderer/onboarding-model.js — the decisions behind first-run setup.
 *   node scripts/test-onboarding-model.js
 */

const assert = require('assert');
const M = require('../renderer/onboarding-model');

let passed = 0;
function pass(msg) { passed += 1; console.log(`  ✓ ${msg}`); }

function app(slug, extra) {
  return Object.assign({ slug, name: slug, status: 'disconnected', connect: 'sign_in', no_auth: false }, extra || {});
}

function testStepsAndInterests() {
  assert.deepStrictEqual(M.STEPS.map((s) => s.id), ['welcome', 'interests', 'apps', 'access', 'how', 'done']);
  assert.strictEqual(M.stepIndex('apps'), 2);
  assert.strictEqual(M.stepIndex('nope'), -1);
  const ids = M.INTERESTS.map((i) => i.id);
  assert.strictEqual(new Set(ids).size, ids.length, 'interest ids are unique');
  for (const it of M.INTERESTS) {
    assert.ok(it.label && it.sub && it.icon, `${it.id} has label/sub/icon`);
    assert.ok(it.prompts.length >= 2, `${it.id} has prompts`);
    assert.ok(it.prompts.some((p) => !p.needs), `${it.id} has a prompt that needs no app`);
  }
  assert.deepStrictEqual(M.normalizeInterests(['code', 'email', 'code', 'bogus', 7]), ['code', 'email'], 'known ids, picked order, no repeats');
  assert.deepStrictEqual(M.normalizeInterests(null), []);
  pass('steps are in order; interests are well-formed; normalizeInterests');
}

function testRankApps() {
  // A catalogue page: popularity order, connected ones first, as the server sends it.
  const catalog = [
    app('gmail', { status: 'connected' }), app('youtube', { status: 'connected' }), app('github'), app('googlecalendar'),
    app('notion'), app('slack'), app('perplexityai', { connect: 'api_key' }), app('linear'), app('jira'),
    app('hubspot'), app('outlook'), app('googledrive'), app('stripe'), app('sentry'), app('weather', { no_auth: true }),
  ];
  // Nothing picked: the defaults, in default order, limited.
  let got = M.rankApps(catalog, [], { limit: 6 }).map((a) => a.slug);
  assert.deepStrictEqual(got, ['gmail', 'googlecalendar', 'slack', 'notion', 'github', 'googledrive']);

  // Coding first: its apps lead, then the defaults fill in; key-based and
  // no-auth apps never appear.
  got = M.rankApps(catalog, ['code'], { limit: 8 }).map((a) => a.slug);
  assert.deepStrictEqual(got.slice(0, 5), ['github', 'linear', 'jira', 'sentry', 'gmail']);
  assert.ok(!got.includes('perplexityai') && !got.includes('weather'));

  // Two interests: first picked wins ties; apps not in the catalogue are skipped.
  got = M.rankApps(catalog, ['customers', 'email'], { limit: 5 }).map((a) => a.slug);
  assert.deepStrictEqual(got, ['hubspot', 'stripe', 'gmail', 'googlecalendar', 'outlook']);

  // A connected app that nobody asked for still shows (ticked) after the wanted ones.
  got = M.rankApps(catalog, ['code'], { limit: 20 }).map((a) => a.slug);
  assert.ok(got.indexOf('youtube') > got.indexOf('linear'));
  assert.deepStrictEqual(M.rankApps(null, ['code']), []);
  pass('rankApps: interests first, then defaults, then popularity; no key/no-auth apps');
}

function testStarterPrompts() {
  // Connected apps pull their prompts forward.
  let got = M.starterPrompts(['email'], ['gmail']);
  assert.strictEqual(got.length, 3);
  assert.strictEqual(got[0].needs, 'gmail');
  assert.ok(got.every((p) => !p.needs || p.needs === 'gmail'), 'never a prompt for an app that is not connected');

  // Outlook connected, not gmail: the Outlook wording, once.
  got = M.starterPrompts(['email'], ['outlook']);
  assert.strictEqual(got.filter((p) => /inbox today/.test(p.text)).length, 1);
  assert.strictEqual(got[0].needs, 'outlook');

  // Nothing picked, nothing connected: three generic, app-free prompts.
  got = M.starterPrompts([], []);
  assert.strictEqual(got.length, 3);
  assert.ok(got.every((p) => !p.needs));
  assert.strictEqual(got[0].text, 'What can you do for me?');

  // Picked interests with nothing connected: their app-free prompts, in order.
  got = M.starterPrompts(['mac', 'routine'], []);
  assert.deepStrictEqual(got.map((p) => p.text), [
    'What’s taking up the most space in my Downloads folder?',
    'Open the apps I use every morning',
    'Tidy my Desktop into folders by file type',
  ]);
  assert.strictEqual(new Set(got.map((p) => p.text)).size, 3, 'no repeats');
  pass('starterPrompts: connected apps first, never an unconnected one, generic fallback');
}

function testTextHelpers() {
  assert.strictEqual(M.interestsSentence([]), null);
  assert.strictEqual(M.interestsSentence(['email']), 'Mainly wants aanya’s help with: email and calendar.');
  assert.strictEqual(M.interestsSentence(['code', 'email', 'mac']),
    'Mainly wants aanya’s help with: coding and projects, email and calendar and running my mac.');
  assert.strictEqual(M.permissionLabel('granted'), 'Allowed');
  assert.strictEqual(M.permissionLabel('denied'), 'Turned off for aanya');
  assert.strictEqual(M.permissionLabel('not-determined'), 'Not asked yet');
  assert.strictEqual(M.permissionLabel('whatever'), 'Unknown');
  assert.strictEqual(M.firstName({ display_name: 'Harsh Patel' }), 'Harsh');
  assert.strictEqual(M.firstName({ display_name: 'owner', email: 'leo.k@x.com' }), 'Leo');
  assert.strictEqual(M.firstName({ email: 'hello@useorderly.com' }), '');
  assert.strictEqual(M.firstName({ email: '12345@x.com' }), '');
  assert.strictEqual(M.firstName(null), '');
  assert.strictEqual(M.summary({ connectedCount: 0, voiceOn: false }), 'No apps connected yet · voice off');
  assert.strictEqual(M.summary({ connectedCount: 1, voiceOn: true }), '1 app connected · voice on');
  assert.strictEqual(M.summary({ connectedCount: 3, voiceOn: true, screenAllowed: true }), '3 apps connected · voice on · screen allowed');
  pass('interestsSentence, permissionLabel, firstName, summary');
}

try {
  testStepsAndInterests();
  testRankApps();
  testStarterPrompts();
  testTextHelpers();
  console.log(`\n${passed} onboarding-model checks passed`);
} catch (err) {
  console.error('\nFAILED:', err && err.stack ? err.stack : err);
  process.exit(1);
}
