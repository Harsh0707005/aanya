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
  assert.strictEqual(C.MAX_WORDS, 8);
  assert.strictEqual(C.MAX_CHARS, 40);
  assert.strictEqual(C.ELLIPSIS, '\u2026');
  assert.strictEqual(C.LOW_VOLUME_THRESHOLD, 30);
  assert.ok(C.LOW_VOLUME_THRESHOLD > 0 && C.LOW_VOLUME_THRESHOLD < 100);
  pass('constants documented and in range (max 8 words / 40 chars, low <= 30)');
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

function testBrainProvidedDisplayPassesThroughOrIsCapped() {
  // A short, already-fitting label from the brain survives unchanged — this
  // is exactly what notch.js hands to summarize() when a display field is
  // present on the 'answer' payload.
  assert.strictEqual(C.summarize('Server healthy'), 'Server healthy');
  assert.strictEqual(C.summarize('3 unread'), '3 unread');
  assert.strictEqual(C.summarize('Done'), 'Done');
  // A brain-provided label that ignored the budget still gets capped here —
  // notch.js always re-runs it through summarize() as a backstop.
  const long = C.summarize('Deploy finished with every health check passing cleanly');
  assert.ok(long.length <= C.MAX_CHARS, `<= ${C.MAX_CHARS} chars, got ${long.length}: ${long}`);
  assert.ok(words(long) <= C.MAX_WORDS, `<= ${C.MAX_WORDS} words: ${long}`);
  pass('summarize: a brain-provided display label passes through or is capped, same as any other text');
}

function testUnsanitisedDisplayPayloadNeverOverflowsOrDoubleEllipsises() {
  const samples = [
    'The deployment finished successfully and every single health check passed including the database cache and background worker pool',
    '**Deploy** succeeded — [see details](https://example.com/run/12345) for the full report',
    'Supercalifragilisticexpialidociousandthensomemorelettershereokreallylong',
  ];
  for (const s of samples) {
    const out = C.summarize(s);
    assert.ok(out.length <= C.MAX_CHARS, `"${s.slice(0, 24)}..." -> ${out.length} chars: "${out}"`);
    assert.ok((out.match(/…/g) || []).length <= 1, `at most one ellipsis: "${out}"`);
    assert.equal(out.split('\n').length, 1, 'single line');
    // Never a mid-word clip: whatever precedes a trailing ellipsis is a
    // clean word boundary (no trailing partial token glued to it), and the
    // ellipsis itself is never left dangling with nothing before it beyond
    // the cap already tested.
    if (out.endsWith('…')) {
      const body = out.slice(0, -1);
      assert.strictEqual(body, body.trimEnd(), `no trailing space before ellipsis: "${out}"`);
    }
  }
  pass('summarize: a long/unsanitised display payload never overflows and never double-ellipsises');
}

function testWordCapAloneNeverClipsMidWord() {
  // Regression: a body that fits MAX_WORDS but overflows MAX_CHARS used to
  // skip the word-drop loop (gated on `truncated`) and fall straight to the
  // hard slice() backstop, clipping mid-word. It must now drop whole words
  // first, and a body that already fits must never be ellipsised at all.
  // Six words, 48 chars: fits the word cap, overflows the character cap, so
  // whole words drop until the ellipsis fits. Must not clip mid-word.
  assert.strictEqual(
    C.summarize('The deployment finished successfully and cleanly'),
    'The deployment finished successfully…'
  );
  assert.strictEqual(C.summarize('The server is healthy.'), 'The server is healthy.');
  assert.ok(!C.summarize('The server is healthy.').includes('…'), 'already fits: never ellipsised');

  const samples = [
    'The deployment finished successfully',
    'Deploy finished with every health check passing cleanly',
    'The migration completed and every table was verified against the backup',
    'Your flight has been rebooked for tomorrow morning at nine fifteen',
    'The background task failed while installing the graphics driver',
  ];
  for (const s of samples) {
    const out = C.summarize(s);
    assert.ok(out.length <= C.MAX_CHARS, `"${s}" -> "${out}" (${out.length} chars)`);
    if (out.endsWith('…')) {
      const body = out.slice(0, -1);
      const lastToken = body.length ? body.split(' ').slice(-1)[0] : '';
      const sourceTokens = s.split(' ');
      assert.ok(sourceTokens.includes(lastToken),
        `token before ellipsis must be a whole source word: "${out}" from "${s}"`);
    }
  }
  pass('summarize: word-cap-only overflow drops whole words, never clips mid-word; already-fitting text is kept verbatim');
}

function testFriendlyErrors() {
  const F = C.friendlyError;
  const all = [
    F('transcribe', new Error('/transcribe 500: Traceback (most recent call last) …')),
    F('ask', new Error('/ask/stream 502: <html>Bad Gateway</html>')),
    F('ask', Object.assign(new Error('not signed in (brain returned 401)'), { code: 'AUTH' })),
    F('ask', Object.assign(new TypeError('fetch failed'), { cause: { code: 'ENOTFOUND' } })),
    F('ask', Object.assign(new Error('This operation was aborted'), { name: 'AbortError' })),
    F('speak', 500),
    F('speak', new Error('socket hang up')),
    F('speak'),
    F('ask', new Error('/ask 429: slow down')),
    F('ask', 403),
  ];
  for (const t of all) {
    assert.ok(t && t.length <= C.MAX_CHARS, `fits the notch: "${t}"`);
    assert.ok(!/\/(transcribe|ask|speak)|\b[1-5]\d\d\b|fetch failed|Error|Traceback|html/i.test(t),
      `no paths, codes or exception text: "${t}"`);
  }
  assert.strictEqual(F('ask', { code: 'AUTH' }), C.ERROR_TEXT.signedOut);
  assert.strictEqual(F('ask', 403), C.ERROR_TEXT.signedOut);
  assert.strictEqual(F('ask', new Error('/ask 429: x')), C.ERROR_TEXT.busy);
  assert.strictEqual(F('ask', new TypeError('fetch failed')), C.ERROR_TEXT.offline);
  assert.strictEqual(F('ask', { name: 'AbortError' }), C.ERROR_TEXT.timeout);
  assert.strictEqual(F('transcribe', new Error('/transcribe 500: boom')), C.ERROR_TEXT.transcribe);
  assert.strictEqual(F('speak', 500), C.ERROR_TEXT.speak);
  assert.strictEqual(F('ask', new Error('brain error')), C.ERROR_TEXT.ask);
  // A model provider's own 403 (out of credits) is not a sign-out.
  const credits = new Error("Error code: 403 - {'code': 'permission-denied', 'error': 'Your team has either used all available credits or reached its monthly spending limit.'}");
  assert.strictEqual(F('ask', credits), C.ERROR_TEXT.model);
  assert.strictEqual(F('ask', new Error("Error code: 403 - {'error': 'forbidden'}")), C.ERROR_TEXT.ask);
  assert.strictEqual(F('ask', new Error('brain returned 401')), C.ERROR_TEXT.signedOut);
  pass('friendlyError: every voice failure becomes a short plain line, never a status code or stack');
}

testConstants();
testFriendlyErrors();
testEmptyish();
testLongAnswerIsShortSingleLine();
testNeverExceedsBudgetForAnyInput();
testShortAnswerKeptWhole();
testMarkupAndMarkers();
testSentenceSplittingEdgeCases();
testVolumeUnknown();
testVolumeThresholds();
testVolumeCombining();
testBrainProvidedDisplayPassesThroughOrIsCapped();
testUnsanitisedDisplayPayloadNeverOverflowsOrDoubleEllipsises();
testWordCapAloneNeverClipsMidWord();
console.log(`\n${passed} passed`);
