#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/notch-copy.js — the notch's text-shortening and
 * device-volume decision logic.
 * Run: node desktop/scripts/test-notch-copy.js
 */

const assert = require('assert');
const C = require('../lib/notch-copy');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

const LONG_ANSWER = "Your meeting with Raj is at 4pm tomorrow, and it's in the main "
  + "conference room on the fourth floor. I've also added a reminder fifteen minutes "
  + 'before, and I emailed the agenda to everyone on the invite.';

function words(s) {
  return s.split(' ').filter(Boolean).length;
}

function testConstants() {
  assert.strictEqual(C.MAX_WORDS, 6);
  assert.strictEqual(C.MAX_CHARS, 22);
  assert.strictEqual(C.ELLIPSIS, '\u2026');
  assert.strictEqual(C.LOW_VOLUME_THRESHOLD, 30);
  assert.ok(C.LOW_VOLUME_THRESHOLD > 0 && C.LOW_VOLUME_THRESHOLD < 100);
  pass('constants documented and in range (max 6 words / 22 chars, low <= 30)');
}

function testEmptyish() {
  for (const v of ['', '   ', '\n\t ', null, undefined, false, true, {}, [], NaN]) {
    assert.strictEqual(C.summarize(v), '', `summarize(${JSON.stringify(v)}) === ''`);
  }
  assert.strictEqual(C.summarize(0), '0', 'a numeric answer still renders');
  assert.strictEqual(C.summarize(42), '42');
  pass('summarize: empty/whitespace/nullish/junk -> empty string; numbers still render');
}

function testLongAnswerIsShortSingleLine() {
  const out = C.summarize(LONG_ANSWER);
  assert.ok(out.length > 0, 'non-empty');
  assert.ok(out.length <= C.MAX_CHARS, `<= ${C.MAX_CHARS} chars, got ${out.length}: ${out}`);
  assert.ok(words(out) <= C.MAX_WORDS, `<= ${C.MAX_WORDS} words, got ${words(out)}: ${out}`);
  assert.ok(!/\n/.test(out), 'no newline');
  assert.ok(out.endsWith('\u2026'), `ellipsised: ${out}`);
  assert.ok(out.startsWith('Your meeting'), `keeps the leading phrase: ${out}`);
  assert.ok(!out.includes('conference room'), 'drops the tail of a long answer');
  pass(`summarize: long answer -> "${out}" (${out.length} chars, ${words(out)} word(s))`);
}

function testNeverExceedsBudgetForAnyInput() {
  const samples = [
    LONG_ANSWER,
    'Supercalifragilisticexpialidociousandthensomemorelettershereok',
    'a b c d e f g h i j k l m n o p q r s t u v w x y z',
    'Done.',
    'Ok — done, pushed to main already.',
  ];
  for (const s of samples) {
    const out = C.summarize(s);
    assert.ok(out.length <= C.MAX_CHARS, `"${s.slice(0, 20)}..." -> ${out.length} chars`);
    assert.ok(words(out) <= C.MAX_WORDS + 1, 'word cap (an ellipsis never adds a word)');
    assert.equal(out.split('\n').length, 1, 'single line');
  }
  pass('summarize: character/word/single-line budget holds for wide, unbroken and pathological input');
}

function testShortAnswerKeptWhole() {
  assert.strictEqual(C.summarize('Done.'), 'Done.');
  assert.strictEqual(C.summarize('Pushed to main.'), 'Pushed to main.');
  assert.strictEqual(C.summarize('  Two   spaces   collapse '), 'Two spaces collapse');
  // Only the first sentence survives, even when it is short.
  assert.strictEqual(
    C.summarize('Done. I emailed the agenda to everyone on the invite as well.'),
    'Done.'
  );
  pass('summarize: a short answer is kept whole; only the first sentence is used');
}

function testMarkupAndMarkers() {
  assert.strictEqual(C.summarize('**Bold lead** and the rest'), 'Bold lead and the rest');
  assert.strictEqual(C.summarize('## Heading here'), 'Heading here');
  assert.strictEqual(C.summarize('- First bullet item here'), 'First bullet item here');
  assert.strictEqual(C.summarize('1. First numbered item'), 'First numbered item');
  assert.strictEqual(C.summarize('see [the doc](https://example.com) for detail'), 'see the doc for detail');
  assert.strictEqual(C.summarize('`code` then words'), 'code then words');
  pass('summarize: markdown headings/emphasis/links/code/bullets are stripped first');
}

function testSentenceSplittingEdgeCases() {
  // Decimals and abbreviations must not end the phrase early.
  assert.strictEqual(C.summarize('It cost 4.5 lakh total').includes('\u2026'), false);
  assert.strictEqual(C.firstSentence('It cost 4.5 lakh. Then more.'), 'It cost 4.5 lakh.');
  assert.strictEqual(C.firstSentence('Use e.g. this one. And that.'), 'Use e.g. this one.');
  assert.strictEqual(C.firstSentence('no terminator at all here'), 'no terminator at all here');
  pass('firstSentence: decimals and abbreviations do not split early');
}

function testVolumeUnknown() {
  const unknown = C.combineVolume(null, C.readVolume({}));
  assert.deepStrictEqual(unknown, { system_volume: null, volume_muted: null });
  assert.strictEqual(C.volumeState(unknown), 'unknown');
  assert.strictEqual(C.volumeState(null), 'unknown');
  assert.strictEqual(C.volumeState(undefined), 'unknown');
  assert.strictEqual(C.volumeWarning(unknown), null, 'no reading -> NO warning');
  assert.strictEqual(C.volumeWarning(null), null, 'never guess');
  assert.strictEqual(C.volumeWarning({ system_volume: null, volume_muted: null }), null);
  // Garbage readings are unknown, not a warning.
  assert.strictEqual(C.volumeState({ system_volume: 'loud', volume_muted: 'maybe' }), 'unknown');
  pass('volume: absent / null / garbage reading -> unknown, and unknown shows NO warning');
}

function testVolumeThresholds() {
  const at = (v) => C.volumeState({ system_volume: v, volume_muted: false });
  assert.strictEqual(at(0), 'muted');
  assert.strictEqual(at(1), 'low');
  assert.strictEqual(at(29), 'low');
  assert.strictEqual(at(30), 'low', 'threshold is inclusive');
  assert.strictEqual(at(31), 'ok');
  assert.strictEqual(at(100), 'ok');

  const mutedFlag = (v, m) => C.volumeState({ system_volume: v, volume_muted: m });
  assert.strictEqual(mutedFlag(80, true), 'muted', 'muted flag wins over a high number');
  assert.strictEqual(mutedFlag(null, true), 'muted', 'muted flag is trustworthy without a number');
  assert.strictEqual(mutedFlag(null, false), 'unknown', 'false flag + no number is still unknown');

  assert.deepStrictEqual(C.volumeWarning({ system_volume: 12, volume_muted: false }),
    { level: 'low', text: 'volume low \u00b7 turn it up' });
  assert.deepStrictEqual(C.volumeWarning({ system_volume: 0, volume_muted: false }),
    { level: 'muted', text: 'muted \u00b7 turn it up' });
  assert.deepStrictEqual(C.volumeWarning({ system_volume: 55, volume_muted: true }),
    { level: 'muted', text: 'muted \u00b7 turn it up' });
  assert.strictEqual(C.volumeWarning({ system_volume: 60, volume_muted: false }), null);
  pass('volume: 0/muted flag -> muted, 1..30 -> low, >30 -> ok; warning text matches the level');
}

function testVolumeCombining() {
  const first = C.combineVolume(null, C.readVolume({ system_volume: 14, volume_muted: false }));
  assert.deepStrictEqual(first, { system_volume: 14, volume_muted: false });

  // An unrelated relay event (no volume keys) must NOT clear what we know.
  const carried = C.combineVolume(first, C.readVolume({ phase: 'speaking' }));
  assert.deepStrictEqual(carried, { system_volume: 14, volume_muted: false });

  // An explicit null IS new information: stop warning, we no longer know.
  const cleared = C.combineVolume(carried, C.readVolume({ system_volume: null }));
  assert.strictEqual(cleared.system_volume, null);
  assert.strictEqual(C.volumeWarning(cleared), null);

  // Half a reading inherits the other half.
  const half = C.combineVolume(first, C.readVolume({ volume_muted: true }));
  assert.deepStrictEqual(half, { system_volume: 14, volume_muted: true });

  // Readable straight off a relay payload (top level or nested under data).
  assert.deepStrictEqual(C.readVolume({ kind: 'volume', system_volume: 8, volume_muted: false }),
    { system_volume: 8, volume_muted: false });
  assert.deepStrictEqual(C.readVolume({ kind: 'volume', system_volume: 250, volume_muted: false }),
    { system_volume: 100, volume_muted: false }, 'clamped to 0..100');
  assert.deepStrictEqual(C.readVolume('nope'), {});
  pass('volume: combine keeps last known, honours explicit null, clamps 0..100, null-safe');
}

testConstants();
testEmptyish();
testLongAnswerIsShortSingleLine();
testNeverExceedsBudgetForAnyInput();
testShortAnswerKeptWhole();
testMarkupAndMarkers();
testSentenceSplittingEdgeCases();
testVolumeUnknown();
testVolumeThresholds();
testVolumeCombining();
console.log(`\n${passed} passed`);
