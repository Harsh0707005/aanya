// Hermetic Node checks for stripDispatchAck + hydrateExchangeToMessages
// routing of start_task tool chatter into thoughts (not the chat bubble).
// No browser, no network.
'use strict';

const path = require('path');
const fs = require('fs');

const WEB = path.join(__dirname, '../../web');
const chat = require(path.join(WEB, 'lib-cjs/chat.js'));

const src = fs.readFileSync(path.join(WEB, 'src/lib/chat.ts'), 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

const RAW_ECHO =
  'Started background task t1: "check email". It is running now in the '
  + "background. Tell the user briefly that you've started it; do NOT "
  + 'report a result yet — you\'ll be notified when it finishes.';

console.log('# stripDispatchAck');
{
  const { clean, ack, taskId } = chat.stripDispatchAck(RAW_ECHO);
  check(ack === 'started background task t1 — check email', 'returns ack thought line');
  check(taskId === 't1', 'returns taskId from echo');
  check(!/Tell the user briefly/i.test(clean), 'strips instruction tail');
  check(!/It is running now in the background/i.test(clean), 'strips running-in-background echo');
  check(clean === '', 'pure echo cleans to empty');

  const again = chat.stripDispatchAck(clean);
  check(again.ack === null && again.clean === '', 'idempotent on already-stripped text');

  const normal = chat.stripDispatchAck('Paris is the capital of France.');
  check(normal.ack === null && normal.clean === 'Paris is the capital of France.', 'leaves normal text untouched');

  const withTail = chat.stripDispatchAck(RAW_ECHO + " I've started that, will report when done.");
  check(withTail.ack !== null, 'ack found when trailing model text present');
  check(/I've started that, will report when done\./.test(withTail.clean), 'keeps trailing model text');
}

console.log('# hydrateExchangeToMessages — outcome + ack in response');
{
  const rows = chat.hydrateExchangeToMessages({
    query: 'check email',
    response: RAW_ECHO,
    outcome: '3 unread on primary.',
    activity: [],
    tasks: [{ id: 't1', title: 'check email', status: 'done' }],
  }, 0);
  const aanya = rows.find((m) => m.role === 'aanya');
  check(!!aanya, 'produces aanya message');
  check(aanya.text === '3 unread on primary.', 'bubble shows outcome, not ack');
  const thoughtRaws = (aanya.thoughts?.steps || []).map((s) => s.raw);
  check(
    thoughtRaws.some((r) => /started background task t1/i.test(r)),
    'thoughts contain the ack line',
  );
}

console.log('# hydrateExchangeToMessages — no outcome + raw ack');
{
  const rows = chat.hydrateExchangeToMessages({
    query: 'check email',
    response: RAW_ECHO,
    activity: [],
    tasks: [{ id: 't1', title: 'check email', status: 'started' }],
  }, 1);
  const aanya = rows.find((m) => m.role === 'aanya');
  check(!!aanya, 'produces aanya message');
  check(
    aanya.text === 'Started background task t1 — check email (running in the background).',
    'bubble shows friendly placeholder',
  );
  check(!/Tell the user briefly/i.test(aanya.text), 'placeholder is not raw tool echo');
  const thoughtRaws = (aanya.thoughts?.steps || []).map((s) => s.raw);
  check(
    thoughtRaws.some((r) => /started background task t1/i.test(r)),
    'thoughts contain the ack line',
  );
}

console.log('# source structure');
check(src.includes('stripDispatchAck'), 'chat.ts exports/defines stripDispatchAck');
check(src.includes('friendlyDispatchPlaceholder') || src.includes('running in the background'), 'placeholder path present');

if (failed) {
  console.error(`\n${failed} task-ack checks FAILED`);
  process.exit(1);
}
console.log('\nall task-ack checks passed');
