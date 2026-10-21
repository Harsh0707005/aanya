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
  check(app.isTerminal('interrupted') === true, 'interrupted is terminal');
  check(app.isTerminal('running') === false, 'running is not terminal');
  check(app.isTerminal('queued') === false, 'queued is not terminal');
}

console.log('# formatDispatchDigest — live multi-worker status text');
{
  check(app.formatDispatchDigest([]) === '', 'empty list → empty');
  check(
    app.formatDispatchDigest([{ id: 't1', title: 'one', status: 'done', result: '42' }]) === '42',
    'single done → raw result',
  );
  // Developer mode keeps the original wording (counts, raw status, raw error).
  const DEV = { dev: true };
  const progress = app.formatDispatchDigest([
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'started' },
    { id: 't3', title: 'gamma', status: 'queued' },
  ], DEV);
  check(progress.includes('2 running, 1 finished (of 3).'), 'dev: progress header counts');
  check(progress.includes('✓ **alpha** — done'), 'dev: progress lists finished');
  check(progress.includes('… **beta** — started'), 'dev: progress lists running');
  const final = app.formatDispatchDigest([
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'failed', error: 'nope' },
  ], DEV);
  check(final.includes('**alpha** — done'), 'dev: final consolidates done');
  check(final.includes('**beta** — failed: nope'), 'dev: final consolidates failed');
  check(!final.includes('running,'), 'dev: final has no progress header');
}

console.log('# formatDispatchDigest — default (plain) wording');
{
  const progress = app.formatDispatchDigest([
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'started', current_step: 'using tool: web_search(query=x)' },
    { id: 't3', title: 'gamma', status: 'queued' },
  ]);
  // While helpers are still going, the work log above the reply shows who is
  // doing what; the reply itself keeps aanya's own words (no digest yet).
  check(progress === '', 'plain: no digest while helpers are still working (the work log carries it)');
  const allDone = app.formatDispatchDigest([
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'done', result: 'ok B' },
  ]);
  check(allDone.includes('All 2 are finished.'), 'plain: finished digest says all are finished');
  check(allDone.includes('**alpha** — Done') && allDone.includes('ok A'), 'plain: finished item and its result');
  check(allDone.includes('**beta** — Done') && allDone.includes('ok B'), 'plain: every finished item is listed');
  const final = app.formatDispatchDigest([
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'failed', error: 'ECONNREFUSED 127.0.0.1' },
    { id: 't3', title: 'delta', status: 'interrupted' },
    { id: 't4', title: 'eps', status: 'cancelled' },
  ]);
  check(final.includes('**beta** — Didn’t finish'), 'plain: failed reads as Didn’t finish');
  check(final.includes('**delta** — Didn’t finish'), 'plain: interrupted reads as Didn’t finish');
  check(final.includes('**eps** — Stopped'), 'plain: cancelled reads as Stopped');
  for (const banned of ['ECONNREFUSED', 'worker', 't2', 'failed', 'interrupted', 'running', 'queued', 'process restarted']) {
    check(!(progress + final).includes(banned), `plain digest never says "${banned}"`);
  }
  check(
    app.formatDispatchDigest([{ id: 't9', title: 'one', status: 'failed', error: 'Traceback boom' }]) ===
      '**one** didn’t finish. You can ask me to try it again.',
    'plain: a single failed item, no raw error',
  );
  check(app.taskChipLabel({ id: 't3', title: 'Check mail', status: 'running' }) === 'Check mail — Working…',
    'plain chip label: no id, plain status');
  check(app.taskChipLabel({ id: 't3', title: 'Check mail', status: 'failed' }) === 'Check mail — Didn’t finish',
    'plain chip label: failed');
}

console.log('# dispatchAnswerText — stale ack dropped once the work is done');
{
  const DEV = { dev: true };
  const ack = "I've started that in the background — two streams running, I'll come back with the findings.";
  // While work is in flight, her reply stays with the live status under it.
  const running = app.dispatchAnswerText(ack, [
    { id: 't1', title: 'alpha', status: 'done', result: 'ok A' },
    { id: 't2', title: 'beta', status: 'started' },
  ], DEV);
  check(running.startsWith(ack), 'running: keeps aanya’s reply at the top');
  check(running.includes('running,'), 'running: shows the live progress digest under it');

  // Once every task is terminal, the results ARE the answer — the transient
  // "two streams running, I'll come back" ack is gone, not glued above them.
  const done = app.dispatchAnswerText(ack, [
    { id: 't1', title: 'alpha', status: 'done', result: 'The full alpha write-up.' },
    { id: 't2', title: 'beta', status: 'done', result: 'The full beta write-up.' },
  ], DEV);
  check(!done.includes('two streams running'), 'done: drops the stale dispatch ack');
  check(!done.includes("I'll come back"), 'done: drops the report-back promise');
  check(done.includes('alpha') && done.includes('beta'), 'done: still shows every result');

  // A monitor/scheduled task never counts: with only that present, the reply
  // is returned untouched (no spurious "done" collapse).
  const onlyMonitor = app.dispatchAnswerText('Noted.', [
    { id: 't1', title: 'inbox watch', status: 'done', result: 'x', source_kind: 'schedule' },
  ], DEV);
  check(onlyMonitor === 'Noted.', 'a monitor-only turn keeps the plain reply');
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
  src.includes('_restoreLiveExchanges'),
  'reopening a conversation re-binds any still-live stream to the freshly-rendered DOM instead of a detached node',
);
check(
  src.includes('taskOwners'),
  'task ownership is tracked explicitly (conversation identity), not inferred from whatever is on screen',
);
check(
  src.includes('syncProcessingLabel'),
  'header "aanya is working" is re-derived via syncProcessingLabel (not only on terminal+result)',
);
check(
  src.includes('reconcileProcessing'),
  'a missed terminal WS event is healed by reconcileProcessing against GET /tasks',
);
check(
  src.includes('formatDispatchDigest'),
  'multi-worker turns rewrite the assistant answer via formatDispatchDigest',
);
check(
  !/isTerminal\(ev\.status\)\s*&&\s*ev\.result/.test(src),
  'processing label is no longer gated on terminal+result only',
);

if (failed) {
  console.error(`\n${failed} desktop conversation-routing checks FAILED`);
  process.exit(1);
}
console.log('\nall desktop conversation-routing checks passed');
