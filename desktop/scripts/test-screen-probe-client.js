#!/usr/bin/env node
'use strict';

/**
 * The reused screen-probe client: one child, line-delimited ops, close()
 * reaps it. The child here is a tiny line echo, not the real probe.
 * Run: node desktop/scripts/test-screen-probe-client.js
 */

const assert = require('assert');
const cp = require('child_process');
const { createProbeClient, createScreenContextCollector } = require('../lib/screen-context');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

const ECHO = `
let buf = '';
process.stdin.on('data', (c) => {
  buf += c;
  let i;
  while ((i = buf.indexOf('\\n')) >= 0) {
    const line = buf.slice(0, i);
    buf = buf.slice(i + 1);
    let req = {};
    try { req = JSON.parse(line); } catch (err) {
      process.stdout.write(JSON.stringify({ error: String(err) }) + '\\n');
      continue;
    }
    if (req.op === 'hang') return;
    process.stdout.write(JSON.stringify({ echo: req.op, n: req.n }) + '\\n');
  }
});
process.stdin.on('end', () => process.exit(0));
`;

function echoSpawn() {
  return cp.spawn(process.execPath, ['-e', ECHO], { stdio: ['pipe', 'pipe', 'pipe'] });
}

async function testOneChildManyOpsThenClose() {
  let launches = 0;
  const pids = [];
  const probe = createProbeClient({
    spawn() {
      launches += 1;
      const child = echoSpawn();
      pids.push(child.pid);
      return child;
    },
    timeoutMs: 2000,
  });
  const a = await probe({ op: 'displays', n: 1 });
  const b = await probe({ op: 'windows', n: 2 });
  assert.deepStrictEqual(a, { echo: 'displays', n: 1 });
  assert.deepStrictEqual(b, { echo: 'windows', n: 2 });
  assert.strictEqual(launches, 1);
  const pid = pids[0];
  const exited = new Promise((resolve) => {
    // The spawn wrapper didn't keep the child. Poll the pid.
    const timer = setInterval(() => {
      try {
        process.kill(pid, 0);
      } catch {
        clearInterval(timer);
        resolve('gone');
      }
    }, 50);
    setTimeout(() => { clearInterval(timer); resolve('still-alive'); }, 3000);
  });
  probe.close();
  probe.close();
  assert.strictEqual(await exited, 'gone');
  const c = await probe({ op: 'cursor', n: 3 });
  assert.deepStrictEqual(c, { echo: 'cursor', n: 3 });
  assert.strictEqual(launches, 2);
  probe.close();
  pass('one child serves many ops; close reaps it; the next op starts a new child');
}

async function testCloseAbandonsAnInFlightOp() {
  const probe = createProbeClient({
    spawn() { return echoSpawn(); },
    timeoutMs: 2000,
    killGraceMs: 200,
  });
  const hung = probe({ op: 'hang' });
  await new Promise((r) => setTimeout(r, 50));
  probe.close();
  const value = await hung;
  assert.ok(value && value.error);
  pass('close resolves an in-flight op and does not hang');
}

function testDiscardClosesTheProbe() {
  let closed = 0;
  const probe = async () => ({ x: 1, y: 2, display_id: 1 });
  probe.close = () => { closed += 1; };
  const collector = createScreenContextCollector({
    probe,
    now: () => 1_000,
  });
  collector.discard();
  collector.discard();
  assert.strictEqual(closed, 2);
  collector.closeProbe();
  assert.strictEqual(closed, 3);
  pass('collector discard and closeProbe reap the probe');
}

(async () => {
  await testOneChildManyOpsThenClose();
  await testCloseAbandonsAnInFlightOp();
  testDiscardClosesTheProbe();
  console.log(`\n${passed} passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
