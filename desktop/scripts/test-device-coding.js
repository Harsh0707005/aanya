'use strict';

/**
 * device-coding: running cursor_agent / claude_code on the user's own Mac over
 * the device link. Pure helpers (bin resolution, workspace, argv, availability)
 * plus dispatch through a fake spawn — no real CLI is ever run.
 */

const assert = require('assert');
const path = require('path');
const { EventEmitter } = require('events');

const coding = require('../lib/device-coding');
const link = require('../lib/device-link');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }

const HOME = '/Users/tester';

/** A spawn stub: `handler(cmd,args,opts)` returns {stdout?,stderr?,code?,enoent?}. */
function fakeSpawn(handler) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    calls.push({ cmd, args: [...args], options });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    child.pid = 99;
    Promise.resolve().then(() => {
      const r = handler(cmd, [...args], options) || {};
      if (r.enoent) {
        const e = new Error(`spawn ${cmd} ENOENT`);
        e.code = 'ENOENT';
        child.emit('error', e);
        return;
      }
      if (r.stdout) child.stdout.emit('data', r.stdout);
      if (r.stderr) child.stderr.emit('data', r.stderr);
      child.emit('close', r.code == null ? 0 : r.code);
    });
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

// ── bin resolution ─────────────────────────────────────────────────────────
function testResolveBin() {
  const home = HOME;
  const localBin = path.join(home, '.local', 'bin', 'cursor-agent');
  // candidate dir match
  let bin = coding.resolveCodingBin('cursor-agent', {
    env: { PATH: '/usr/bin' },
    homedir: home,
    existsSync: (p) => p === localBin,
  });
  assert.strictEqual(bin, localBin, 'found in ~/.local/bin');

  // env override wins when it exists
  bin = coding.resolveCodingBin('cursor-agent', {
    env: { AANYA_CURSOR_AGENT: '/custom/cursor-agent', PATH: '' },
    homedir: home,
    existsSync: (p) => p === '/custom/cursor-agent',
  });
  assert.strictEqual(bin, '/custom/cursor-agent', 'env override honoured');

  // env override that does NOT exist → null (do not silently fall through)
  bin = coding.resolveCodingBin('cursor-agent', {
    env: { AANYA_CLAUDE_CLI: '/nope' },
    homedir: home,
    existsSync: () => false,
  });
  assert.strictEqual(bin, null, 'nothing installed → null');

  // a PATH dir is searched too
  bin = coding.resolveCodingBin('claude', {
    env: { PATH: '/weird/dir' },
    homedir: home,
    existsSync: (p) => p === '/weird/dir/claude',
  });
  assert.strictEqual(bin, '/weird/dir/claude', 'PATH dir searched');
  pass('resolveCodingBin: env override, ~/.local/bin, PATH, and null when absent');
}

// ── availability gate ───────────────────────────────────────────────────────
function testAvailability() {
  const env = { PATH: '' };
  const has = (name) => ({
    homedir: HOME, env, existsSync: (p) => p.endsWith(`/${name}`),
  });
  assert.ok(coding.codingToolsAvailable(has('cursor-agent')), 'cursor-agent present → available');
  assert.ok(coding.codingToolsAvailable(has('claude')), 'claude present → available');
  assert.ok(!coding.codingToolsAvailable({ homedir: HOME, env, existsSync: () => false }), 'neither → unavailable');

  // family:coding is dropped from advertised capabilities when no CLI is here…
  const without = link.defaultCapabilities({ env, codingAvailable: () => false });
  assert.ok(!without.includes('family:coding'), 'no CLI → family:coding not advertised');
  // …and present when one is.
  const withIt = link.defaultCapabilities({ env, codingAvailable: () => true, localAvailable: () => false });
  assert.ok(withIt.includes('family:coding'), 'CLI present → family:coding advertised');
  pass('codingToolsAvailable gates the family:coding capability');
}

// ── workspace resolution ─────────────────────────────────────────────────────
function testWorkspace() {
  const existsSync = (p) => p === '/Users/tester/proj';
  assert.deepStrictEqual(coding.resolveWorkspace('', { homedir: HOME, existsSync: () => true }), { dir: HOME }, 'empty → home');
  assert.deepStrictEqual(coding.resolveWorkspace('~', { homedir: HOME, existsSync: () => true }), { dir: HOME }, '~ → home');
  assert.deepStrictEqual(coding.resolveWorkspace('~/proj', { homedir: HOME, existsSync }), { dir: '/Users/tester/proj' }, '~/proj expanded');
  // leftover shell syntax → home, not an error
  assert.deepStrictEqual(coding.resolveWorkspace('/Users/$(whoami)/x', { homedir: HOME, existsSync: () => false }), { dir: HOME }, 'shell syntax → home');
  // a clean path that does not exist on this Mac → error, never a silent wrong dir
  const r = coding.resolveWorkspace('/Users/tester/missing', { homedir: HOME, existsSync: () => false });
  assert.ok(r.error && r.error.includes('does not exist on this Mac'), 'missing dir → error');
  pass('resolveWorkspace: ~ expansion, shell-syntax guard, missing-dir error');
}

// ── argv mirrors the brain ───────────────────────────────────────────────────
function testArgv() {
  assert.deepStrictEqual(
    coding.cursorArgv('do X'),
    ['-p', 'do X', '--output-format', 'text', '--trust', '--force'],
    'cursor argv',
  );
  assert.deepStrictEqual(
    coding.cursorArgv('do X', { resume: 'chat-9' }),
    ['-p', 'do X', '--output-format', 'text', '--trust', '--force', '--resume', 'chat-9'],
    'cursor argv + resume',
  );
  assert.deepStrictEqual(
    coding.claudeArgv('fix Y', { model: 'sonnet', effort: 'high' }),
    ['-p', 'fix Y', '--model', 'sonnet', '--output-format', 'text', '--dangerously-skip-permissions', '--effort', 'high'],
    'claude argv + model/effort',
  );
  pass('cursorArgv / claudeArgv mirror the brain, with autonomy flags');
}

// ── dispatch through a fake spawn ────────────────────────────────────────────
async function testRun() {
  const spawn = fakeSpawn((cmd, args) => {
    assert.strictEqual(cmd, '/Users/tester/.local/bin/cursor-agent');
    assert.ok(args.includes('-p') && args.includes('the task'));
    return { stdout: 'Done: edited 2 files.\n', code: 0 };
  });
  const tools = coding.createCodingTools({
    spawn,
    env: { PATH: '' },
    homedir: HOME,
    existsSync: (p) => p === '/Users/tester/.local/bin/cursor-agent' || p === '/Users/tester/proj',
  });
  let r = await tools.cursor_agent({ prompt: 'the task', workspace: '~/proj' }, { timeoutS: 30 });
  assert.ok(r.ok && r.payload.text === 'Done: edited 2 files.' && r.payload.is_error === false, JSON.stringify(r));
  assert.strictEqual(spawn.calls[0].options.cwd, '/Users/tester/proj', 'ran in the workspace');

  // missing prompt
  r = await tools.cursor_agent({}, {});
  assert.ok(!r.ok && r.error.includes("'prompt' is required"));

  // CLI not installed → clear, actionable error (never a crash)
  const none = coding.createCodingTools({ spawn, env: { PATH: '' }, homedir: HOME, existsSync: () => false });
  r = await none.cursor_agent({ prompt: 'x' }, {});
  assert.ok(!r.ok && r.error.includes('cursor-agent') && r.error.includes('not installed'), r.error);

  // non-zero exit surfaces stderr
  const boom = coding.createCodingTools({
    spawn: fakeSpawn(() => ({ stderr: 'auth required', code: 2 })),
    env: { PATH: '' }, homedir: HOME, existsSync: (p) => p.endsWith('/claude'),
  });
  r = await boom.claude_code({ prompt: 'x' }, { timeoutS: 5 });
  assert.ok(!r.ok && r.error.includes('exited 2') && r.error.includes('auth required'), r.error);
  pass('createCodingTools: runs in workspace, reports missing CLI + non-zero exit, never throws');
}

// ── dispatch reaches codingImpl through executeCall ──────────────────────────
async function testExecuteCallRoutesToCoding() {
  const seen = [];
  const codingImpl = {
    cursor_agent: async (args, o) => { seen.push(['cursor_agent', args, o]); return { ok: true, payload: { text: 'ok', is_error: false } }; },
    claude_code: async (args, o) => { seen.push(['claude_code', args, o]); return { ok: true, payload: { text: 'ok2', is_error: false } }; },
  };
  const deps = { capabilities: link.CAPABILITIES, codingImpl };
  let res = await link.executeCall(
    { id: 'c1', tool: 'cursor_agent', args: { prompt: 'p' }, timeout_s: 3600 }, deps,
  );
  assert.deepStrictEqual(res, { type: 'result', id: 'c1', ok: true, payload: { text: 'ok', is_error: false } });
  assert.strictEqual(seen[0][0], 'cursor_agent');
  assert.strictEqual(seen[0][2].timeoutS, 3600, 'the long coding budget reaches the impl');

  res = await link.executeCall({ id: 'c2', tool: 'claude_code', args: { prompt: 'p' }, timeout_s: 3600 }, deps);
  assert.ok(res.ok && res.payload.text === 'ok2');

  // gated: a device NOT advertising family:coding rejects the call
  res = await link.executeCall(
    { id: 'c3', tool: 'cursor_agent', args: { prompt: 'p' } },
    { capabilities: link.CAPABILITIES.filter((c) => c !== 'family:coding'), codingImpl },
  );
  assert.ok(!res.ok && res.error.includes('not supported'), 'no family:coding → rejected');
  pass('executeCall routes cursor_agent/claude_code to codingImpl with the long budget, gated by family:coding');
}

(async () => {
  testResolveBin();
  testAvailability();
  testWorkspace();
  testArgv();
  await testRun();
  await testExecuteCallRoutesToCoding();
  console.log(`\n${passed} tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
