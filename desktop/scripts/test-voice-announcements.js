#!/usr/bin/env node
'use strict';

/**
 * Unit tests for spoken background-task announcements.
 * Run: node desktop/scripts/test-voice-announcements.js
 */

const assert = require('assert');
const {
  formatAnnouncement,
  cleanForSpeech,
  speechForAnswer,
  consolidatedSpeech,
  createTurnBook,
  isTerminalStatus,
} = require('../lib/voice-announcements');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function testMirrorsManager() {
  assert.strictEqual(
    formatAnnouncement('done', { title: 'check mail', result: 'Three unread.' }),
    'Your task, check mail, is done. Three unread.',
  );
  assert.strictEqual(
    formatAnnouncement('done', {
      title: 'deploy',
      result: 'Shipped.',
      rechecked: true,
    }),
    'Your task, deploy, is done. Shipped. I double-checked this one after a review flag.',
  );
  assert.strictEqual(
    formatAnnouncement('done', {
      title: 'deploy',
      result: 'Shipped.',
      review: ['concerns', 'minor', 'the port is still closed'],
    }),
    'Your task, deploy, is done. Shipped. One caveat though — the port is still closed',
  );
  assert.strictEqual(
    formatAnnouncement('failed', { title: 'check mail', error: 'board not found' }),
    'Heads up — the task check mail ran into a problem. board not found',
  );
  assert.strictEqual(
    formatAnnouncement('cancelled', { title: 'check mail' }),
    "Okay, I've cancelled check mail.",
  );
  assert.strictEqual(
    formatAnnouncement('slow', { title: 'check mail' }),
    "Just so you know, check mail is still running — it's taking a while.",
  );
  assert.strictEqual(
    formatAnnouncement('reviewing', { title: 'check mail' }),
    'Now reviewing the work on check mail.',
  );
  assert.strictEqual(
    formatAnnouncement('tool_failed', { title: 'check mail', detail: 'render_integration' }),
    "Quick note on check mail — render integration didn't work, trying a different approach.",
  );
  assert.strictEqual(formatAnnouncement('started', { title: 'x' }), null);
  pass('formatAnnouncement matches manager.py wording');
}

function testCleanForSpeech() {
  const cleaned = cleanForSpeech(
    '**Done.** See `/Users/harshmaster/Desktop/Projects/agent/foo.py` and `t7` and `123e4567-e89b-12d3-a456-426614174000`.',
  );
  assert.ok(!cleaned.includes('**'), cleaned);
  assert.ok(!cleaned.includes('/Users/'), cleaned);
  assert.ok(!cleaned.includes('t7'), cleaned);
  assert.ok(!cleaned.includes('123e4567'), cleaned);
  assert.ok(/Done/.test(cleaned), cleaned);

  const fromJson = cleanForSpeech('{"status":"healthy","note":"serving traffic"}');
  assert.ok(!fromJson.includes('{'), fromJson);
  assert.ok(!fromJson.includes('}'), fromJson);
  assert.ok(fromJson.includes('healthy'), fromJson);
  assert.ok(fromJson.includes('serving traffic'), fromJson);

  const full = cleanForSpeech('The server is healthy and serving traffic on port eighty ten.');
  assert.strictEqual(full, 'The server is healthy and serving traffic on port eighty ten.');
  pass('cleanForSpeech drops markdown, paths, ids, and raw JSON but keeps the full answer');
}

function testSpeechForAnswer() {
  assert.strictEqual(
    speechForAnswer('The server is healthy and serving traffic on port eighty ten.', 'The server is healthy.'),
    'The server is healthy.',
  );
  assert.strictEqual(speechForAnswer('Four.', null), 'Four.');
  assert.strictEqual(speechForAnswer('Four.', ''), 'Four.');
  assert.strictEqual(speechForAnswer('Four.', '   '), 'Four.');
  const long = `detail ${'x'.repeat(2000)}`;
  assert.strictEqual(speechForAnswer(long, null), long);
  assert.ok(speechForAnswer(long, null).length > 600);
  pass('spoken form is preferred; a missing one is the full answer with no character cap');
}

function testConsolidatedOnce() {
  const tasks = [
    { status: 'done', title: 'alpha', result: 'Alpha is ready.' },
    { status: 'failed', title: 'beta', error: 'disk full' },
  ];
  const text = consolidatedSpeech(tasks);
  assert.ok(text.includes('Your task, alpha, is done.'), text);
  assert.ok(text.includes('Alpha is ready.'), text);
  assert.ok(text.includes('Heads up — the task beta ran into a problem.'), text);
  assert.ok(text.includes('disk full'), text);
  assert.strictEqual(consolidatedSpeech([{ status: 'running', title: 'alpha' }]), '');
  assert.ok(isTerminalStatus('canceled'));
  pass('consolidatedSpeech is one summary and only when every task is terminal');
}

function testBookSyncStaysSilent() {
  const book = createTurnBook();
  const turn = book.open('conv-1', 1);
  const closed = book.markStreamClosed(turn);
  assert.strictEqual(closed.action, 'closed');
  assert.strictEqual(closed.sawTask, false);
  const ack = book.markAckQueued(turn);
  assert.strictEqual(ack.action, 'ack');
  assert.notStrictEqual(ack.action, 'complete');
  pass('a synchronous answer never queues a completion');
}

function testBookWaitsForEveryWorker() {
  const book = createTurnBook();
  const turn = book.open('conv-1', 1);
  book.markAckQueued(turn);
  const a = book.note(turn, {
    type: 'task', task_id: 't1', status: 'started', title: 'alpha', conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.strictEqual(a.action, 'working');
  const b = book.note(turn, {
    type: 'task', task_id: 't2', status: 'started', title: 'beta', conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.strictEqual(b.action, 'working');
  const one = book.note(turn, {
    type: 'task', task_id: 't1', status: 'done', title: 'alpha', result: 'Alpha is ready.',
    conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.notStrictEqual(one.action, 'complete');
  const two = book.note(turn, {
    type: 'task', task_id: 't2', status: 'failed', title: 'beta', error: 'disk full',
    conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.strictEqual(two.action, 'complete');
  assert.ok(two.text.includes('Alpha is ready.'), two.text);
  assert.ok(two.text.includes('disk full'), two.text);
  const again = book.note(turn, {
    type: 'task', task_id: 't2', status: 'failed', title: 'beta', error: 'disk full',
    conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.strictEqual(again.action, 'ignore');
  pass('completion fires once, only after every worker is terminal');
}

function testBookWsScopedToConversation() {
  const book = createTurnBook();
  book.open('conv-voice', 1);
  const other = book.noteWs({
    type: 'task', task_id: 't9', status: 'started', title: 'other chat', conversation_id: 'conv-other',
  });
  assert.strictEqual(other.action, 'ignore');
  const mine = book.noteWs({
    type: 'task', task_id: 't3', status: 'started', title: 'check server', conversation_id: 'conv-voice',
  });
  assert.strictEqual(mine.action, 'working');
  const snap = book.noteWs({ type: 'snapshot', tasks: [{ id: 't1', status: 'done' }] });
  assert.strictEqual(snap.action, 'ignore');
  pass('/ws tasks from another conversation and snapshots are ignored');
}

function testFastWorkerDoesNotUpstageAck() {
  const book = createTurnBook();
  const turn = book.open('conv-1', 1);
  book.note(turn, {
    type: 'task', task_id: 't1', status: 'started', title: 'check server', conversation_id: 'conv-1',
  }, { fromStream: true });
  const done = book.note(turn, {
    type: 'task', task_id: 't1', status: 'done', title: 'check server',
    result: 'The server is healthy.', conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.notStrictEqual(done.action, 'complete', 'completion waits until the ack is queued');
  const ack = book.markAckQueued(turn);
  assert.strictEqual(ack.action, 'complete');
  assert.ok(ack.text.includes('The server is healthy.'), ack.text);
  pass('a worker that finishes first does not speak before the acknowledgment is queued');
}

function testSlowOnce() {
  const book = createTurnBook();
  const turn = book.open('conv-1', 1);
  book.markAckQueued(turn);
  const slow = book.note(turn, {
    type: 'task', task_id: 't1', status: 'slow', title: 'check mail', conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.strictEqual(slow.action, 'progress');
  assert.ok(slow.text.includes('still running'), slow.text);
  const again = book.note(turn, {
    type: 'task', task_id: 't1', status: 'slow', title: 'check mail', conversation_id: 'conv-1',
  }, { fromStream: true });
  assert.notStrictEqual(again.action, 'progress');
  pass('a slow notice is spoken once per task');
}

(async () => {
  try {
    testMirrorsManager();
    testCleanForSpeech();
    testSpeechForAnswer();
    testConsolidatedOnce();
    testBookSyncStaysSilent();
    testBookWaitsForEveryWorker();
    testBookWsScopedToConversation();
    testFastWorkerDoesNotUpstageAck();
    testSlowOnce();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err);
    process.exit(1);
  }
})();
