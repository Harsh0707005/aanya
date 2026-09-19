// Hermetic Node checks for the desktop Electron client's task/conversation
// routing helpers (desktop/renderer/app.js). No Electron, no browser DOM —
// app.js exposes its pure, DOM-free helpers via a test-only `module.exports`
// escape hatch that is dead code in the real (browser) renderer (see the
// guard right before `init()` at the bottom of that file).
'use strict';

const path = require('path');
const fs = require('fs');

const APP_JS = path.join(__dirname, '../../desktop/renderer/app.js');
const app = require(APP_JS);
const src = fs.readFileSync(APP_JS, 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

console.log('# normalizeTaskId');
{
  check(app.normalizeTaskId('t12') === 't12', 'plain local id passes through lowercase');
  check(app.normalizeTaskId('T7') === 't7', 'lowercases');
  check(app.normalizeTaskId('task:t3:title') === 't3', 'extracts from a longer source string');
  check(app.normalizeTaskId('') === '', 'empty stays empty');
  check(app.normalizeTaskId(null) === '', 'null stays empty');
}

console.log('# isTerminal');
{
  check(app.isTerminal('done') === true, 'done is terminal');
  check(app.isTerminal('failed') === true, 'failed is terminal');
  check(app.isTerminal('cancelled') === true, 'cancelled is terminal');
  check(app.isTerminal('running') === false, 'running is not terminal');
  check(app.isTerminal('queued') === false, 'queued is not terminal');
}

console.log('# taskBelongsElsewhere — the reused-local-id-across-a-restart guard');
{
  // A local task id like "t1" resets to 1 on every server restart, so a
  // brand-new, unrelated task can reuse an id an OLD, already-rendered
  // message still owns under a different title. Attaching the new task's
  // live status/result onto that old message would look exactly like a
  // task "moving" into a conversation it was never dispatched from.
  const staleOwner = { _tasks: new Map([['t1', { title: 'check yesterday email' }]]) };
  check(
    app.taskBelongsElsewhere(staleOwner, 't1', 'restart the game server') === true,
    'a same-id task under a DIFFERENT title is recognized as a foreign/collided task',
  );
  check(
    app.taskBelongsElsewhere(staleOwner, 't1', 'check yesterday email') === false,
    'the SAME title on the same id is treated as the same task (status update, not a collision)',
  );
  check(
    app.taskBelongsElsewhere({ _tasks: new Map() }, 't1', 'anything') === false,
    'a message with no claim on this id at all is never "elsewhere" — free to attach',
  );
  check(
    app.taskBelongsElsewhere({ _tasks: new Map([['t2', { title: 'x' }]]) }, 't1', 'y') === false,
    'a claim on a DIFFERENT task id is irrelevant',
  );
  check(
    app.taskBelongsElsewhere(
      { _tasks: new Map([['t1', { title: '' }]]) },
      't1',
      'first real title',
    ) === false,
    'an empty/placeholder existing title never blocks the first real title from attaching',
  );
  check(app.taskBelongsElsewhere(null, 't1', 'x') === false, 'a null/missing element is never elsewhere');
}

console.log('# source structure — the guards this fix relies on are actually present');
check(src.includes('state.viewToken'), 'app.js tracks a view generation token');
check(
  /if\s*\(\s*state\.viewToken\s*===\s*viewTokenAtSend\s*\)/.test(src),
  'sendMessage() only takes over the visible chat if the view has not moved on since the send started',
);
check(
  src.includes('_reattachLiveStreams'),
  'reopening a conversation re-binds any still-live stream to the freshly-rendered DOM instead of a detached node',
);
check(
  src.includes('taskOwners'),
  'task ownership is tracked explicitly (conversation identity), not inferred from whatever is on screen',
);

if (failed) {
  console.error(`\n${failed} desktop conversation-routing checks FAILED`);
  process.exit(1);
}
console.log('\nall desktop conversation-routing checks passed');
