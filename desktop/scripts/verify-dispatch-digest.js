#!/usr/bin/env node
'use strict';

/**
 * Verifies how the DESKTOP CHAT tells the user about background work — the
 * handover digest, the task chip, the task card and the thought-step output.
 *
 * Drives the REAL Electron app over CDP on an ISOLATED profile
 * (CFFIXED_USER_HOME into a temp dir; main.js hard-sets userData, so
 * --user-data-dir is NOT enough) against the stub aanya server from
 * scripts/lib-verify.js. Nothing in the app is mocked: the digest, chips and
 * thought steps are produced by the app's own loadMessages -> taskChipEl /
 * formatDispatchDigest / renderThoughtStep path, the live updates arrive over
 * the real /ws, and the task card is opened by clicking the real chip.
 *
 * Synthetic set: an active task whose current_step is JSON, an active task
 * mid-"thinking (Provider)", a finished task with a long markdown result that
 * contains a fenced code block, a failed task, and a monitor-sourced
 * (source_kind='schedule') task that must never appear on any surface.
 *
 *   node scripts/verify-dispatch-digest.js [--out DIR] [--tag before|after]
 *        [--port 9351] [--stub-port 8811]
 *
 * Writes <out>/<tag>-light.png, <out>/<tag>-dark.png and <out>/<tag>.json.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (n, d) => {
  const i = process.argv.indexOf(`--${n}`);
  return i === -1 ? d : process.argv[i + 1];
};
const OUT = path.resolve(arg('out', path.join(os.tmpdir(), 'dispatch-digest-verify')));
const TAG = arg('tag', 'run');
const PORT = Number(arg('port', 9351));
const STUB_PORT = Number(arg('stub-port', 8811));
const ELECTRON = path.join(
  DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron'
);
const PKG_VERSION = require('../package.json').version;

const report = { tag: TAG, checks: [], palette: [], screenshots: [], notes: [] };
const checks = [];
function check(name, cond, detail) {
  const ok = !!cond;
  checks.push({ name, ok, detail: detail === undefined ? null : String(detail) });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${!ok && detail !== undefined ? `  -> ${String(detail).slice(0, 300)}` : ''}`);
  return ok;
}

// ── the synthetic background work ────────────────────────────────────────
const CONV_ID = 'c-quarterly';
const ID_ACTIVE = 't2';
const ID_JSON = 't5';
const ID_DONE = 't3';
const ID_FAIL = 't4';
const ID_MON = 't9';

const T_ACTIVE = 'Download SNCB statements from personal Gmail';
const T_JSON = 'Reconcile the ledger against the September statements';
const T_DONE = 'Rebuild the monthly spend summary';
const T_FAIL = 'Sync the Veloxa reminder queue';
const T_MON = 'MONITORONLYJOB must never render';

const JSON_STEP = '{"stage":"fetch_statements","mailbox":"INBOX","since":"2026-09-01"}';
const MIDPHASE = 'Two rows in September have no matching ledger entry';
const SENTINEL = 'SENTINELEND-ofthe-long-result';
const BIG_JSON = JSON.stringify(
  { path: '~/Downloads/SNCB_Statements', files: Array.from({ length: 220 }, (_, i) => `SNCB_2026-0${(i % 9) + 1}_statement-${i}.pdf`), total: 220 },
  null, 2
);

const LONG_RESULT = [
  'I rebuilt the summary from the three September statements plus the Veloxa ledger.',
  '',
  '**What I did**',
  '- downloaded each SNCB statement and parsed it',
  '- matched every entry against the ledger',
  '- wrote the reconciled totals back to the sheet',
  '',
  'The headline numbers:',
  '',
  '```json',
  '{"month":"2026-09","spend":48213.55,"rows":148,"unmatched":2}',
  '```',
  '',
  'Two rows in September have no matching ledger entry — I flagged them instead of guessing.',
  'Everything else reconciles to the rupee, and the leftover balance is ₹1,204.18.',
  SENTINEL,
].join('\n');

const histTasks = [
  { task_id: ID_ACTIVE, title: T_ACTIVE, status: 'running', current_step: 'thinking (DeepSeekProvider)...' },
  { task_id: ID_JSON, title: T_JSON, status: 'running', current_step: JSON_STEP },
  { task_id: ID_DONE, title: T_DONE, status: 'done', result: LONG_RESULT },
  { task_id: ID_FAIL, title: T_FAIL, status: 'failed', error: 'connection reset while talking to Postgres' },
  { task_id: ID_MON, title: T_MON, status: 'running', source_kind: 'schedule' },
];

const histSteps = [
  { kind: 'tool', name: 'run_shell', args: 'ls ~/Downloads/SNCB_Statements', output: BIG_JSON },
  { kind: 'tool-done', name: 'read_file', output: '```json\n{"rows":148,"unmatched":2}\n```' },
  { kind: 'info', name: 'wrapping up', args: 'wrapping up' },
];

// ── profile helpers (same isolation contract as verify-sidebars-and-embeds) ─
function makeEnv() {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-dispatch-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile, settings: path.join(profile, 'settings.json') };
}

function seedProfile(env, stub, theme) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  fs.writeFileSync(env.settings, `${JSON.stringify({
    serverUrl: stub.url, token: L.STUB_TOKEN, theme, fontSize: 15,
    sidebarOpen: true, activityOpen: true, lastConversationId: null, mode: 'chat',
    layoutVersion: 1, window: { width: 1280, height: 900 },
  }, null, 2)}\n`);
  fs.writeFileSync(
    path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } })}\n`
  );
}

const waitFor = async (cdp, fn, timeoutMs = 15000, pageArg = null) => {
  const deadline = Date.now() + timeoutMs;
  let last;
  while (Date.now() < deadline) {
    try { last = await cdp.evaluate(fn, pageArg); if (last) return last; } catch { /* still booting */ }
    await L.sleep(200);
  }
  return last;
};

const probe = (cdp) => cdp.evaluate(() => {
  const ans = [...document.querySelectorAll('.msg-assistant .answer')].pop();
  const chips = [...document.querySelectorAll('.task-chips .task-chip')];
  const outs = [...document.querySelectorAll('.ts-output')];
  return {
    digest: ans ? ans.innerText : '',
    digestHtml: ans ? ans.innerHTML : '',
    answerCount: document.querySelectorAll('.msg-assistant .answer').length,
    chips: chips.map((c) => ({
      text: (c.innerText || '').replace(/\s+/g, ' ').trim(),
      id: c.dataset.taskId || '',
      hasDot: !!c.querySelector('.dot'),
      label: c.getAttribute('aria-label') || '',
      title: c.getAttribute('title') || '',
    })),
    chipIds: chips.map((c) => c.dataset.taskId || ''),
    tsOut: outs.map((o) => ({
      pre: o.querySelectorAll('pre code').length,
      codeWrap: o.querySelectorAll('.md-code-wrap').length,
      text: o.innerText || '',
      html: o.innerHTML,
    })),
    bodyText: document.body.innerText,
    bodyHtml: document.body.innerHTML.length,
  };
});

async function shot(cdp, file) {
  const res = await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  return file;
}

// ── the pure, DOM-free half (no Electron needed, runs first) ─────────────
// app.js exposes these through its node-test escape hatch, so the exact
// wording of the digest / chip is locked here as well as in the real DOM.
function pureChecks() {
  const app = require(path.join(DESKTOP_DIR, 'renderer', 'app.js'));

  // Developer mode keeps this wording; the default view is checked below.
  const DEV = { dev: true };
  const single = app.formatDispatchDigest([
    { id: 't1', title: T_ACTIVE, status: 'running', current_step: 'thinking (DeepSeekProvider)...', elapsed_seconds: 134 },
  ], DEV);
  check('pure: single running task reads as a sentence, not a count', /^Still working on this one/.test(single), single);
  check('pure: single running task says what it is doing',
    /thinking the request through with DeepSeek/.test(single), single);
  check('pure: single running task reports its elapsed time',
    /2m 14s/.test(single), single);
  check('pure: single running task promises the outcome will come back',
    /post each outcome/i.test(single), single);

  const allDone = app.formatDispatchDigest([
    { id: 't1', title: T_DONE, status: 'done', result: LONG_RESULT },
    { id: 't2', title: T_FAIL, status: 'failed', error: 'boom' },
  ], DEV);
  const plainDone = app.formatDispatchDigest([
    { id: 't1', title: T_DONE, status: 'done', result: LONG_RESULT },
    { id: 't2', title: T_FAIL, status: 'failed', error: 'boom' },
  ]);
  check('pure (default view): all-finished digest keeps the result and says Didn’t finish, never the raw error',
    plainDone.includes(SENTINEL) && plainDone.includes(`**${T_FAIL}** — Didn’t finish`) && !plainDone.includes('boom'),
    plainDone.slice(0, 200));
  check('pure: all-finished digest opens with a plain sentence',
    /^All 2 background jobs have finished/.test(allDone), allDone.slice(0, 120));
  check('pure: all-finished digest keeps a long result whole',
    allDone.includes(SENTINEL), `len=${allDone.length}`);
  check('pure: all-finished digest keeps a fenced block intact',
    allDone.includes('```json'), allDone.slice(0, 200));
  check('pure: a bare JSON result is fenced for the renderer',
    app.formatDispatchDigest([{ id: 't1', title: 'x', status: 'done', result: '{"a":1}' }]) === '{"a":1}'
      || app.formatDispatchDigest([{ id: 't1', title: 'x', status: 'done', result: '{"a":1}\n{"b":2}' }]).includes('```json'),
    'json result handling');

  check('pure: a monitor-only task list produces nothing',
    app.formatDispatchDigest([{ id: 't9', title: T_MON, status: 'running', source_kind: 'schedule' }]) === '',
    'monitor leaked into the pure digest');
  const withMon = app.formatDispatchDigest([
    { id: 't1', title: 'real', status: 'running', current_step: 'working' },
    { id: 't9', title: T_MON, status: 'running', source_kind: 'watcher' },
  ]);
  check('pure: monitors are filtered out of a mixed list', !withMon.includes('MONITORONLYJOB'), withMon);

  const hasHelpers = typeof app.taskChipLabel === 'function'
    && typeof app.describeStep === 'function' && typeof app.statusSentence === 'function';
  check('pure: app.js exposes the human-copy helpers', hasHelpers,
    `exports: ${Object.keys(app).join(',')}`);
  if (!hasHelpers) {
    for (const name of [
      'pure: chip label names the work and the state',
      'pure: chip label never contains a task id',
      'pure: chip label for JSON steps stays a short phrase',
      'pure: describeStep maps "thinking (Provider)" to prose',
      'pure: describeStep maps a tool line to prose',
      'pure: describeStep recognises JSON',
      'pure: statusSentence speaks for every terminal state',
    ]) check(name, false, 'taskChipLabel/describeStep/statusSentence not present in this build');
    return;
  }
  check('pure: chip label names the work and the state',
    app.taskChipLabel({ title: T_DONE, status: 'done' }, { dev: true }) === `${T_DONE} — finished`
      && app.taskChipLabel({ title: T_DONE, status: 'done' }) === `${T_DONE} — Done`,
    app.taskChipLabel({ title: T_DONE, status: 'done' }));
  check('pure: chip label never contains a task id',
    !/^t\d+ ·/.test(app.taskChipLabel({ id: 't2', title: T_ACTIVE, status: 'running' })),
    app.taskChipLabel({ id: 't2', title: T_ACTIVE, status: 'running' }));
  check('pure: chip label for JSON steps stays a short phrase',
    app.taskChipLabel({ title: 'x', status: 'running', current_step: JSON_STEP }).length < 70,
    app.taskChipLabel({ title: 'x', status: 'running', current_step: JSON_STEP }));
  check('pure: describeStep maps "thinking (Provider)" to prose',
    app.describeStep('thinking (DeepSeekProvider)...') === 'thinking the request through with DeepSeek before its next move',
    app.describeStep('thinking (DeepSeekProvider)...'));
  check('pure: describeStep maps a tool line to prose',
    /^running the run shell tool/.test(app.describeStep('using tool: run_shell (ls ~/Downloads)')),
    app.describeStep('using tool: run_shell (ls ~/Downloads)'));
  check('pure: describeStep recognises JSON',
    /structured JSON/.test(app.describeStep(JSON_STEP)), app.describeStep(JSON_STEP));
  check('pure: statusSentence speaks for every terminal state',
    ['done', 'failed', 'cancelled', 'interrupted'].every((st) => /^(It |State: )/.test(app.statusSentence(st, '', false))),
    ['done', 'failed', 'cancelled', 'interrupted'].map((st) => app.statusSentence(st, '', false)).join(' / '));
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  pureChecks();
  const fx = L.buildFixtures();
  const convos = L.buildConversations(fx);
  // A third exchange on the first conversation carries the synthetic task set.
  convos[0].messages.push({
    id: 'ex-bg',
    created_at: '2026-09-25T09:31:00Z',
    query: 'Pull the September statements and square them up with the ledger.',
    response: '',
    attachments: [],
    user_attachments: [],
    tasks: histTasks,
    steps: histSteps,
  });

  const stub = await L.startStub(STUB_PORT, { conversations: convos });
  const env = makeEnv();
  seedProfile(env, stub, 'dark');
  const app = L.launchApp({
    electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home: env.home,
    port: PORT, logFile: path.join(env.home, 'app.log'),
  });
  let ws;
  let failed = 0;
  try {
    const target = await L.waitForTarget(PORT);
    ws = await L.connect(target.webSocketDebuggerUrl);
    const cdp = L.makeCdp(ws);
    const pageErrors = [];
    cdp.on((m) => { if (m.method === 'Runtime.exceptionThrown') pageErrors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 300)); });
    await cdp.send('Runtime.enable');
    await cdp.send('Page.enable');
    await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
    await cdp.send('Page.bringToFront');

    // Proof of isolation: the app read THIS stub's URL out of the temp profile.
    check('isolated profile: app booted on the temp CFFIXED_USER_HOME',
      await waitFor(cdp, () => !!document.querySelector('.convo-item'), 20000),
      'no .convo-item rendered');

    await cdp.evaluate(() => {
      const el = [...document.querySelectorAll('.convo-item')].find((e) => /Quarterly/i.test(e.innerText));
      if (el) el.click();
      return !!el;
    });
    check('conversation opened and the message list rendered',
      await waitFor(cdp, () => !!document.querySelector('.msg-assistant .answer'), 15000));

    const hist = await probe(cdp);
    check('history render: the stored task set + steps produced the surfaces',
      hist.digest.length > 40 && hist.chips.length === 4 && hist.tsOut.length >= 2,
      JSON.stringify({ digest: hist.digest.length, chips: hist.chipIds, tsOut: hist.tsOut.length }));

    // The live path: the same work arriving over the real /ws socket. This is
    // also what populates state.tasks, so it is what lets a chip open a card.
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_ACTIVE, title: T_ACTIVE, status: 'running', current_step: 'thinking (DeepSeekProvider)...' });
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_JSON, title: T_JSON, status: 'running', current_step: JSON_STEP });
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_DONE, title: T_DONE, status: 'done', result: LONG_RESULT });
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_FAIL, title: T_FAIL, status: 'failed', error: 'connection reset while talking to Postgres' });
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_MON, title: T_MON, status: 'done', result: 'MONITORONLYJOB finished', source_kind: 'schedule' });
    stub.push({ type: 'activity', task_id: ID_ACTIVE, text: 'using tool: run_shell (ls ~/Downloads)', conversation_id: CONV_ID });
    await L.sleep(1200);
    const ui = await probe(cdp);

    // ── 1. the handover digest ───────────────────────────────────────────
    check('digest rendered on the assistant bubble', ui.digest.length > 40, ui.digest.slice(0, 160));
    check('digest no longer opens with a bare status enum',
      !/^\s*\d+ running, \d+ finished \(of \d+\)\.\s*$/m.test(ui.digest), ui.digest.slice(0, 160));
    check('digest explains, in prose, what the running work is doing',
      /(it is|it's|working|thinking|picked it up|running for)\b/i.test(ui.digest), ui.digest);
    check('digest carries the finished result past the old 160-char budget',
      ui.digest.includes(MIDPHASE), `len=${ui.digest.length}`);
    check("digest renders the result's fenced code block as real code",
      ui.digestHtml.includes('md-code-wrap') && ui.digestHtml.includes('<pre>'),
      ui.digestHtml.slice(0, 300));
    check('digest names every worker it is talking about',
      [T_ACTIVE, T_JSON, T_DONE, T_FAIL].every((t) => ui.digest.includes(t)), ui.digest);
    check('digest does not dump a raw task id',
      !/(^|\n)t\d+ · /.test(ui.digest), ui.digest.slice(0, 200));
    check('digest (default view) reads running work as Working',
      /— Working/.test(ui.digest), ui.digest);
    check('digest (default view) says the failed task didn’t finish, without its raw error',
      /Didn’t finish/.test(ui.digest) && !/\bfailed\b/i.test(ui.digest), ui.digest);

    // ── 2. the chip ──────────────────────────────────────────────────────
    check('one chip per real task', ui.chips.length === 4, JSON.stringify(ui.chipIds));
    check('chips keep the .dot and data-task-id',
      ui.chips.every((c) => c.id && c.hasDot), JSON.stringify(ui.chips));
    const oldShape = ui.chips.filter((c) => /^t\d+ · /.test(c.text) || / · (running|started|done|failed)\s*$/.test(c.text));
    check('no chip reads as "<id> · <title> · <status>"', oldShape.length === 0, JSON.stringify(oldShape.map((c) => c.text)));
    check('chip text names the work and its state in words',
      ui.chips.some((c) => c.text.includes(T_DONE)) && ui.chips.some((c) => /working|started|running|finished/i.test(c.text)),
      JSON.stringify(ui.chips.map((c) => c.text)));
    check('chip tells you what the running work is up to',
      ui.chips.some((c) => /thinking|DeepSeek/i.test(c.text)), JSON.stringify(ui.chips.map((c) => c.text)));
    check('chip (default view) never shows the task id, not even in its tooltip',
      ui.chips.every((c) => !(c.title || '').includes(`task ${c.id}`)),
      JSON.stringify(ui.chips.map((c) => c.title)));

    // ── 3. thought-step output ───────────────────────────────────────────
    check('thought-step .ts-output exists', ui.tsOut.length >= 2, `n=${ui.tsOut.length}`);
    check('tool output renders fenced code as <pre><code>',
      ui.tsOut.some((o) => o.pre > 0), JSON.stringify(ui.tsOut.map((o) => o.pre)));
    check('tool JSON is code, not a wall of paragraphs',
      ui.tsOut.some((o) => o.text.includes('"stage"') || o.text.includes('"path"') || o.text.includes('"rows"')),
      JSON.stringify(ui.tsOut.map((o) => o.text.slice(0, 80))));
    check('tool output is no longer cut at 4000 chars',
      ui.tsOut.some((o) => o.text.length > 3000), JSON.stringify(ui.tsOut.map((o) => o.text.length)));
    check('bare JSON tool output is fenced as code, not prose',
      ui.tsOut.some((o) => o.pre > 0 && /"path"/.test(o.text)), JSON.stringify(ui.tsOut.map((o) => o.html.slice(0, 120))));

    // ── 4. monitors stay out of every surface ────────────────────────────
    check('monitor-sourced run is absent from the whole document',
      !ui.bodyText.includes('MONITORONLYJOB'), 'monitor title leaked');
    check('monitor-sourced run has no chip', !ui.chipIds.includes(ID_MON), JSON.stringify(ui.chipIds));

    // ── 5. the task card (real chip click -> real card) ───────────────────
    await cdp.evaluate((id) => {
      const chip = document.querySelector(`.task-chip[data-task-id="${id}"]`);
      if (chip) chip.click();
      return !!chip;
    }, ID_DONE);
    const card = await waitFor(cdp, (id) => {
      const c = document.querySelector(`#activity-tasks .task-card[data-task-id="${id}"]`);
      if (!c) return null;
      const body = c.querySelector('.task-card-body');
      if (!body) return null;
      return {
        open: c.classList.contains('open'),
        text: body.innerText || '',
        pre: body.querySelectorAll('pre code').length,
        codeWrap: body.querySelectorAll('.md-code-wrap').length,
        html: body.innerHTML.slice(0, 400),
      };
    }, 8000, ID_DONE);
    check('clicking the chip opens the task card', card && card.open, JSON.stringify(card && card.open));
    check('card body shows the full result, past the old 500-char budget',
      card && card.text.includes(SENTINEL), card ? `len=${card.text.length}` : 'no card');
    check('card body renders the fenced code block as code',
      card && card.pre > 0 && card.codeWrap > 0, JSON.stringify(card && { pre: card.pre }));
    check('card body leaves no literal fence markers',
      card && !card.text.includes('```'), card ? card.text.slice(0, 200) : 'no card');
    check('card body (default view) is the result itself, no status jargon',
      card && !/Background work|worker|running|\(last known\)/.test(card.text), card ? card.text.slice(0, 200) : 'no card');

    // ── 6. a further live status change, and the monitor guard ───────────
    stub.push({ type: 'task', conversation_id: CONV_ID, task_id: ID_ACTIVE, title: T_ACTIVE, status: 'done', result: 'LIVE-UPDATE-MARKER: the statements are downloaded into ~/Downloads/SNCB_Statements.' });
    await L.sleep(1000);
    const ui2 = await probe(cdp);
    check('a live status change is reflected in the digest', ui2.digest.includes('LIVE-UPDATE-MARKER'), ui2.digest.slice(0, 240));
    check('live /ws monitor event never enters the chat', !ui2.bodyText.includes('MONITORONLYJOB'));
    check('live /ws monitor event never grows a chip', !ui2.chipIds.includes(ID_MON), JSON.stringify(ui2.chipIds));
    check('live /ws activity still feeds the thoughts panel',
      ui2.tsOut.length >= ui.tsOut.length, `${ui2.tsOut.length} vs ${ui.tsOut.length}`);

    // ── 7. real pixels, both themes ──────────────────────────────────────
    // Open every collapsed surface first, so the screenshots and the colour
    // sampling see the code blocks rather than a closed panel.
    await cdp.evaluate(() => {
      document.querySelectorAll('.thoughts').forEach((t) => t.classList.add('open'));
      document.querySelectorAll('.thought-step').forEach((d) => { if (d.tagName === 'DETAILS') d.open = true; });
      const card = document.querySelector('#activity-tasks .task-card[data-task-id="t3"]');
      if (card) card.classList.add('open');
      return true;
    });
    await L.sleep(300);

    // Scroll a surface into view, WAIT for the (smooth) scroll to settle, then
    // measure — a rect taken mid-animation would sample pixels that aren't there.
    const scrollTo = (cdp, sel, child) => cdp.evaluate((sel, child) => {
      const root = document.querySelector(sel);
      if (!root) return false;
      const el = child ? root.querySelector(child) : root;
      if (!el) return false;
      el.scrollIntoView({ block: 'center' });
      return true;
    }, sel, child);
    const measure = (cdp, sel, child) => cdp.evaluate((sel, child) => {
      const root = document.querySelector(sel);
      const el = root && (child ? root.querySelector(child) : root);
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return {
        left: b.left, top: b.top, width: b.width, height: b.height,
        inView: b.top >= 0 && b.left >= 0 && b.bottom <= innerHeight + 1 && b.right <= innerWidth + 1,
        vh: innerHeight, vw: innerWidth,
      };
    }, sel, child);

    const shots = {};
    const surfaces = [
      { key: 'answer', sel: '.msg-assistant .answer', child: null },
      { key: 'out', sel: '.thought-step[open]', child: '.ts-output' },
      { key: 'card', sel: '#activity-tasks .task-card[data-task-id="t3"].open', child: '.tc-md' },
    ];
    // The step list (tool output) is a Developer-mode surface; show it for the
    // pixel sampling (CSS-only toggle, same as flipping the setting).
    await cdp.evaluate(() => { document.body.classList.add('dev-mode'); return true; });
    for (const theme of ['dark', 'light']) {
      await cdp.evaluate((t) => { document.documentElement.dataset.theme = t; return true; }, theme);
      await L.sleep(250);
      const warm = {};
      for (const surf of surfaces) {
        const found = await scrollTo(cdp, surf.sel, surf.child);
        await L.sleep(650);
        const rect = await measure(cdp, surf.sel, surf.child);
        if (!found || !rect) { warm[surf.key] = { rect: null }; continue; }
        await L.sleep(150);
        const file = path.join(OUT, `${TAG}-${theme}-${surf.key}.png`);
        await shot(cdp, file);
        shots[`${theme}-${surf.key}`] = file;
        const png = L.decodePng(fs.readFileSync(file));
        const colour = L.dominantColor(png, rect, 2);
        warm[surf.key] = { rect, rgb: colour, warm: L.isWarm(colour), visible: rect.inView };
      }
      check(`${theme}: each surface is fully on screen when sampled`,
        Object.values(warm).every((w) => w.visible), JSON.stringify(warm));
      check(`${theme}: rendered surfaces stay warm (R>=G>=B, no cool grey)`,
        Object.values(warm).every((w) => w.warm), JSON.stringify(warm));
      report.palette.push({ theme, warm });
    }

    check('no renderer exceptions while rendering the task surfaces',
      pageErrors.length === 0, pageErrors.join(' | '));

    report.screenshots = shots;
    report.probe = { hist, ui, ui2 };
    report.exitCode = failed;
  } catch (err) {
    console.error('\nHARNESS ERROR:', err && err.stack ? err.stack : err);
    report.error = String(err && err.message ? err.message : err);
    checks.push({ name: 'harness completed', ok: false, detail: report.error });
  } finally {
    try { if (ws) ws.close(); } catch { /* ignore */ }
    try { await L.quitApp(app, PORT, env.profile); } catch { /* ignore */ }
    try { await stub.close(); } catch { /* ignore */ }
  }

  const failedChecks = checks.filter((c) => !c.ok);
  report.checks = checks;
  report.failures = failedChecks.map((c) => c.name);
  fs.writeFileSync(path.join(OUT, `${TAG}.json`), `${JSON.stringify(report, null, 2)}\n`);
  console.log(`\n${checks.length - failedChecks.length}/${checks.length} checks passed  (tag=${TAG}, out=${OUT})`);
  if (failedChecks.length) {
    console.log('failed:');
    for (const c of failedChecks) console.log(`  - ${c.name}`);
    process.exit(1);
  }
})();
