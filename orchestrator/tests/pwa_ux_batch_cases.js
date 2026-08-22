// Hermetic Node checks for the batch of PWA UX fixes:
// live task completion landing on the ack bubble, thoughts collapsed by
// default, message timestamps / date-pill helpers, PDF preview markers.
'use strict';

const path = require('path');
const fs = require('fs');

const WEB = path.join(__dirname, '../../web');
const chat = require(path.join(WEB, 'lib-cjs/chat.js'));

const thoughtsSrc = fs.readFileSync(path.join(WEB, 'src/components/ThoughtsPanel.tsx'), 'utf8');
const messageSrc = fs.readFileSync(path.join(WEB, 'src/components/Message.tsx'), 'utf8');
const chatSrc = fs.readFileSync(path.join(WEB, 'src/components/Chat.tsx'), 'utf8');
const formatSrc = fs.readFileSync(path.join(WEB, 'src/lib/format.ts'), 'utf8');
const appSrc = fs.readFileSync(path.join(WEB, 'src/components/App.tsx'), 'utf8');
const css = fs.readFileSync(path.join(WEB, 'src/app/globals.css'), 'utf8');
const layoutSrc = fs.readFileSync(path.join(WEB, 'src/app/layout.tsx'), 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) console.log('  ok  ' + name);
  else { failed += 1; console.error('  FAIL  ' + name); }
}

const RAW_ECHO =
  'Started background task t1: "check email". It is running now in the '
  + "background. Tell the user briefly that you've started it; do NOT "
  + 'report a result yet — you\'ll be notified when it finishes.';

console.log('# stripDispatchAck pins taskId');
{
  const { ack, taskId } = chat.stripDispatchAck(RAW_ECHO);
  check(taskId === 't1', 'returns taskId t1 from echo');
  check(ack && /t1/.test(ack), 'ack still names the task');
}

console.log('# live task done replaces ack bubble');
{
  let msgs = chat.chatReducer([], { type: 'add_pending_aanya', id: 'a1' });
  msgs = chat.chatReducer(msgs, { type: 'answer', id: 'a1', text: RAW_ECHO });
  check(msgs[0].thoughts.taskIds.includes('t1'), 'answer pins t1 onto thoughts.taskIds');
  check(/Started background task t1/.test(msgs[0].text), 'bubble shows friendly placeholder');
  msgs = chat.chatReducer(msgs, {
    type: 'task_event',
    event: { task_id: 't1', status: 'done', result: '3 unread on primary.' },
  });
  check(msgs[0].text === '3 unread on primary.', 'done event replaces bubble with result');
  check(msgs[0].taskStatuses.t1 === 'done', 'taskStatuses marks done');
  check(msgs[0].thoughts.live === false, 'thoughts collapse after done');
}

console.log('# hydrate carries created_at + task activity');
{
  const rows = chat.hydrateExchangeToMessages({
    query: 'check email',
    response: RAW_ECHO,
    outcome: '3 unread.',
    created_at: '2026-08-22T07:13:00Z',
    activity: [],
    tasks: [{
      id: 't1', status: 'done',
      activity: [{ text: 'using gmail integration...', task_id: 't1' }],
    }],
  }, 0);
  const user = rows.find((m) => m.role === 'user');
  const aanya = rows.find((m) => m.role === 'aanya');
  check(user.createdAt === '2026-08-22T07:13:00Z', 'user message keeps createdAt');
  check(aanya.createdAt === '2026-08-22T07:13:00Z', 'aanya message keeps createdAt');
  check(
    (aanya.thoughts.steps || []).some((s) => /gmail/i.test(s.raw)),
    'hydrated thoughts include persisted task activity',
  );
}

console.log('# ThoughtsPanel collapsed by default');
{
  check(/useState\(\!\!thoughts\.live\)/.test(thoughtsSrc) || /useState\(!!thoughts\.live\)/.test(thoughtsSrc),
    'ThoughtsPanel opens only when live');
  check(/grid-template-rows/.test(css) && /\.thoughts\.open \.thoughts-panel/.test(css),
    'CSS animates thoughts open/close via grid-template-rows');
}

console.log('# timestamps + date pill + attachment modal');
{
  check(/formatMessageTime/.test(formatSrc), 'formatMessageTime helper exists');
  check(/formatDatePill/.test(formatSrc), 'formatDatePill helper exists');
  check(/isPdfAttachment/.test(formatSrc), 'isPdfAttachment helper exists');
  check(/msg-time/.test(messageSrc) && /formatMessageTime/.test(messageSrc),
    'Message.tsx renders user timestamp');
  check(/date-pill/.test(chatSrc) && /formatDatePill/.test(chatSrc),
    'Chat.tsx renders date pill');
  check(/AttachmentModal/.test(messageSrc), 'Message opens AttachmentModal');
  check(/att-modal-scrim/.test(css), 'attachment modal styles present');
}

console.log('# WS snapshot / refresh wiring');
{
  check(/applySnapshot/.test(appSrc), 'App applies WS snapshot');
  check(/activity_backfill/.test(appSrc), 'App consumes activity_backfill');
  check(/sw\.js\?v=33/.test(appSrc), 'service worker bumped to v33');
  check(/aanya-shell-version.: .33/.test(layoutSrc) || /"aanya-shell-version": "33"/.test(layoutSrc),
    'shell version meta is 33');
}

if (failed) {
  console.error('\n' + failed + ' failure(s)');
  process.exit(1);
}
console.log('\nall ok');
