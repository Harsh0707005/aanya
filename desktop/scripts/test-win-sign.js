'use strict';

/**
 * The eSigner sign hook (scripts/win-sign-esigner.js): exact CodeSignTool
 * argv, no-op without secrets, sign-to-temp-then-move, failure → throw,
 * secrets never in logs. The real tool is never run.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { EventEmitter } = require('events');

const hook = require('./win-sign-esigner');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }

const ENV = {
  ESIGNER_USERNAME: 'me@example.test', ESIGNER_PASSWORD: 'P0z9@lxo41', ESIGNER_TOTP_SECRET: 'JBSWY3DPEHPK3PXP',
  ESIGNER_CREDENTIAL_ID: 'cred-1234', ComSpec: 'C:\\Windows\\System32\\cmd.exe',
};

function fakeSpawn(onRun) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    calls.push({ cmd, args: [...args], options });
    const child = new EventEmitter();
    child.stdout = new EventEmitter(); child.stderr = new EventEmitter(); child.kill = () => {};
    setImmediate(() => {
      const r = onRun({ cmd, args, options }) || {};
      if (r.out) child.stdout.emit('data', r.out);
      child.emit('close', r.code == null ? 0 : r.code);
    });
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

function testPure() {
  assert.ok(!hook.shouldSign({}), 'no secrets → do not sign');
  assert.ok(!hook.shouldSign({ ESIGNER_USERNAME: 'u', ESIGNER_PASSWORD: 'p' }), 'missing TOTP → do not sign');
  assert.ok(hook.shouldSign(ENV));
  assert.strictEqual(hook.toolDir({}), null);
  assert.strictEqual(hook.toolDir({ CODE_SIGN_TOOL_PATH: 'C:\\cst' }), 'C:\\cst');
  assert.strictEqual(hook.toolDir({ CODE_SIGN_TOOL_PATH: 'C:\\cst\\CodeSignTool.bat' }).replace(/\//g, '\\'), 'C:\\cst');

  const args = hook.buildArgs({ username: 'u', password: 'p w', totpSecret: 't', credentialId: 'c', inputPath: 'C:\\x\\a.exe', outputDir: 'C:\\o' });
  assert.deepStrictEqual(args, ['sign', '-username=u', '-password=p w', '-totp_secret=t', '-credential_id=c', '-input_file_path=C:\\x\\a.exe', '-output_dir_path=C:\\o'],
    'flags use -name=value with no space (SSL.com contract); values are discrete argv elements, never shell-quoted by us');
  const noCred = hook.buildArgs({ username: 'u', password: 'p', totpSecret: 't', credentialId: null, inputPath: 'a', outputDir: 'o' });
  assert.ok(!noCred.some((a) => a.startsWith('-credential_id')), 'credential_id only when given');

  const red = hook.redact(`user me@example.test pass P0z9@lxo41 otp JBSWY3DPEHPK3PXP ok`, ENV);
  assert.ok(!red.includes('P0z9@lxo41') && !red.includes('JBSWY3DPEHPK3PXP') && !red.includes('me@example.test'), red);
  pass('pure: shouldSign / toolDir / exact CodeSignTool argv / redaction');
}

async function testHookNoops() {
  const saved = { ...process.env };
  for (const k of hook.REQUIRED) delete process.env[k];
  try {
    await hook({ path: '/nonexistent/app.exe' }); // must not throw, must not touch the file
    pass('hook: without secrets it is a no-op (build stays unsigned, nothing thrown)');
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
}

async function testSignFile() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'win-sign-test-'));
  const toolDir = path.join(tmp, 'tool'); fs.mkdirSync(toolDir);
  fs.writeFileSync(path.join(toolDir, hook.BAT_NAME), '@echo off');
  const target = path.join(tmp, 'aanya-desktop-setup.exe');
  fs.writeFileSync(target, 'UNSIGNED');
  const env = { ...ENV, CODE_SIGN_TOOL_PATH: toolDir };
  const logs = [];

  // Success: the tool writes <outputDir>/<basename>; the hook moves it over the input.
  const spawn = fakeSpawn(({ args }) => {
    const outDir = args.find((a) => a.startsWith('-output_dir_path=')).slice('-output_dir_path='.length);
    const input = args.find((a) => a.startsWith('-input_file_path=')).slice('-input_file_path='.length);
    fs.writeFileSync(path.join(outDir, path.basename(input)), 'SIGNED');
    return { out: 'Code signed successfully: ' + input, code: 0 };
  });
  await hook.signFile(target, { env, spawn, log: (m) => logs.push(m), tmpdir: tmp });
  assert.strictEqual(fs.readFileSync(target, 'utf8'), 'SIGNED', 'signed output replaced the original in place');
  const call = spawn.calls[0];
  assert.strictEqual(call.cmd, ENV.ComSpec, 'the .bat is fronted by cmd.exe');
  assert.deepStrictEqual(call.args.slice(0, 4), ['/d', '/s', '/c', path.join(toolDir, hook.BAT_NAME)]);
  assert.ok(call.args.includes('sign') && call.args.includes(`-input_file_path=${target}`));
  assert.ok(call.args.includes('-credential_id=cred-1234'));
  assert.strictEqual(call.options.cwd, toolDir);
  assert.strictEqual(call.options.windowsHide, true);
  assert.ok(logs.every((l) => !l.includes(ENV.ESIGNER_PASSWORD) && !l.includes(ENV.ESIGNER_TOTP_SECRET)), 'no secret in logs');
  pass('signFile: cmd.exe /d /s /c CodeSignTool.bat sign … → output moved over the input; secrets kept out of logs');

  // Failure: non-zero exit → throws with redacted output, original untouched.
  fs.writeFileSync(target, 'UNSIGNED');
  const bad = fakeSpawn(() => ({ out: `Error: invalid otp for ${ENV.ESIGNER_USERNAME} with ${ENV.ESIGNER_TOTP_SECRET}`, code: 1 }));
  let err = null;
  try { await hook.signFile(target, { env, spawn: bad, log: () => {}, tmpdir: tmp }); } catch (e) { err = e; }
  assert.ok(err && /exited 1/.test(err.message) && /invalid otp/.test(err.message), err && err.message);
  assert.ok(!err.message.includes(ENV.ESIGNER_TOTP_SECRET) && !err.message.includes(ENV.ESIGNER_USERNAME), 'error text is redacted');
  assert.strictEqual(fs.readFileSync(target, 'utf8'), 'UNSIGNED', 'a failed signing never alters the original');

  // Exit 0 but no output file → throws (never silently "signed").
  const silent = fakeSpawn(() => ({ out: 'nothing happened', code: 0 }));
  err = null;
  try { await hook.signFile(target, { env, spawn: silent, log: () => {}, tmpdir: tmp }); } catch (e) { err = e; }
  assert.ok(err && /produced no output file/.test(err.message), err && err.message);

  // Missing tool → clear error before anything runs.
  err = null;
  try { await hook.signFile(target, { env: { ...env, CODE_SIGN_TOOL_PATH: path.join(tmp, 'nowhere') }, spawn, log: () => {}, tmpdir: tmp }); } catch (e) { err = e; }
  assert.ok(err && /CodeSignTool\.bat not found/.test(err.message));
  pass('signFile: tool failure / no output / missing tool all throw (build fails loudly), original never touched');

  fs.rmSync(tmp, { recursive: true, force: true });
}

(async () => {
  testPure();
  await testHookNoops();
  await testSignFile();
  console.log(`\n${passed} tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
