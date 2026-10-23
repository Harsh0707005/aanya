'use strict';

/**
 * Windows support — the additive cross-platform branches. Every platform seam
 * is injected, so these run on the Mac CI box and assert the Windows paths
 * without a Windows machine. Mac behaviour is covered by the other suites.
 */

const assert = require('assert');
const { EventEmitter } = require('events');

const media = require('../lib/device-media');
const bridge = require('../lib/device-bridge');
const coding = require('../lib/device-coding');
const link = require('../lib/device-link');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }

function fakeSpawn(handler) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    calls.push({ cmd, args: [...args], options });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    child.pid = 77;
    Promise.resolve().then(() => {
      const r = handler ? (handler(cmd, [...args], options) || {}) : {};
      if (r.stdout) child.stdout.emit('data', r.stdout);
      if (r.stderr) child.stderr.emit('data', r.stderr);
      child.emit('close', r.code == null ? 0 : r.code);
    });
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

// ── childEnv: ';' + npm dir on Windows, ':' + Homebrew on POSIX ──────────────
function testChildEnv() {
  const win = media.childEnv(
    { Path: 'C:\\Windows\\System32', APPDATA: 'C:\\Users\\T\\AppData\\Roaming', LOCALAPPDATA: 'C:\\Users\\T\\AppData\\Local' },
    'win32',
  );
  const path = win.Path || win.PATH;
  assert.ok(path.includes(';'), 'Windows PATH joined with ;');
  assert.ok(path.includes('C:\\Users\\T\\AppData\\Roaming\\npm'), 'npm global dir appended');
  assert.ok(!path.includes('/opt/homebrew'), 'no Homebrew dirs on Windows');

  const mac = media.childEnv({ PATH: '/usr/bin' }, 'darwin');
  assert.ok(mac.PATH.includes('/opt/homebrew/bin') && mac.PATH.includes(':'), 'macOS unchanged');
  pass('childEnv: Windows PATH (; + npm dir), macOS unchanged');
}

// ── shellSpawnSpec: PowerShell on Windows (cmd.exe on request), /bin/sh on POSIX ──
function testShellSpec() {
  // Phase 1: PowerShell is the Windows workhorse and the default shell there.
  const w = bridge.shellSpawnSpec('Get-Process | Select -First 3', 'win32', {});
  assert.strictEqual(w.file, 'powershell.exe');
  assert.deepStrictEqual(w.args.slice(0, 5), ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command']);
  assert.strictEqual(w.args[5], 'Get-Process | Select -First 3');
  assert.strictEqual(w.shell, 'powershell');
  assert.strictEqual(w.win, true);
  assert.strictEqual(w.options.windowsHide, true);

  // AANYA_WIN_SHELL=cmd restores plain cmd.exe.
  const c = bridge.shellSpawnSpec('dir /b', 'win32', { AANYA_WIN_SHELL: 'cmd', ComSpec: 'C:\\Windows\\System32\\cmd.exe' });
  assert.strictEqual(c.file, 'C:\\Windows\\System32\\cmd.exe');
  assert.deepStrictEqual(c.args, ['/d', '/s', '/c', 'dir /b']);
  assert.strictEqual(c.shell, 'cmd');

  const p = bridge.shellSpawnSpec('ls -la', 'darwin');
  assert.strictEqual(p.file, '/bin/sh');
  assert.deepStrictEqual(p.args, ['-c', 'ls -la']);
  assert.strictEqual(p.win, false);
  assert.strictEqual(p.options.detached, true);
  pass('shellSpawnSpec: PowerShell by default on Windows, cmd.exe on request; /bin/sh -c (detached) on macOS');
}

// ── resolveCodingBin on Windows finds the .cmd shim ──────────────────────────
function testResolveBinWindows() {
  const env = { Path: '', APPDATA: 'C:\\Users\\T\\AppData\\Roaming', LOCALAPPDATA: 'C:\\Users\\T\\AppData\\Local' };
  const shim = 'C:\\Users\\T\\AppData\\Roaming\\npm\\cursor-agent.cmd';
  const bin = coding.resolveCodingBin('cursor-agent', {
    env, homedir: 'C:\\Users\\T', platform: 'win32', existsSync: (p) => p === shim,
  });
  assert.strictEqual(bin, shim, 'finds cursor-agent.cmd in %APPDATA%\\npm');
  // .exe is also tried
  const exe = 'C:\\Users\\T\\AppData\\Local\\Programs\\claude.exe';
  const b2 = coding.resolveCodingBin('claude', {
    env, homedir: 'C:\\Users\\T', platform: 'win32', existsSync: (p) => p === exe,
  });
  assert.strictEqual(b2, exe, 'finds claude.exe under Programs');
  pass('resolveCodingBin (win32): .cmd / .exe shims in the npm + Programs dirs');
}

// ── a coding run on Windows fronts the shim with cmd.exe (args stay quoted) ──
async function testCodingRunWindows() {
  const shim = 'C:\\Users\\T\\AppData\\Roaming\\npm\\cursor-agent.cmd';
  const spawn = fakeSpawn((cmd, args) => {
    // Node will quote args itself; here we only assert the shape.
    assert.ok(/cmd\.exe$/i.test(cmd) || cmd.toLowerCase().includes('cmd'), 'spawned via cmd.exe');
    assert.deepStrictEqual(args.slice(0, 4), ['/d', '/s', '/c', shim], 'cmd /d /s /c <shim>');
    assert.ok(args.includes('-p') && args.includes('add a "hindi" option'), 'prompt passed as a discrete arg (not shell-joined)');
    return { stdout: 'done\n', code: 0 };
  });
  const tools = coding.createCodingTools({
    spawn, platform: 'win32', homedir: 'C:\\Users\\T',
    env: { Path: '', APPDATA: 'C:\\Users\\T\\AppData\\Roaming', ComSpec: 'C:\\Windows\\System32\\cmd.exe' },
    existsSync: (p) => p === shim || p === 'C:\\proj',
  });
  const r = await tools.cursor_agent({ prompt: 'add a "hindi" option', workspace: 'C:\\proj' }, { timeoutS: 30 });
  assert.ok(r.ok && r.payload.text === 'done', JSON.stringify(r));
  assert.strictEqual(spawn.calls[0].options.cwd, 'C:\\proj');
  assert.strictEqual(spawn.calls[0].options.windowsHide, true);
  pass('createCodingTools (win32): runs the .cmd via cmd.exe with the prompt as a discrete arg');
}

// ── capabilities: Windows advertises what actually works there ───────────────
function testCapabilitiesWindows() {
  // Without the desktop helper: shell + browser + coding only.
  const bare = link.defaultCapabilities({
    env: {}, platform: 'win32', localAvailable: () => false, codingAvailable: () => true, winDesktopAvailable: () => false,
  });
  for (const gone of [...link.MAC_ONLY_CAPABILITIES, ...link.WIN_HELPER_CAPABILITIES]) {
    assert.ok(!bare.includes(gone), `${gone} not advertised without the helper`);
  }
  assert.ok(bare.includes('run_shell') && bare.includes('terminal'), 'shell tools advertised');
  assert.ok(bare.includes('family:browser'), 'Playwright browser advertised (cross-platform)');
  assert.ok(bare.includes('family:coding'), 'coding advertised when a CLI is present');

  // With the helper (Phases 2+3): screen, images and desktop_control too.
  const full = link.defaultCapabilities({
    env: {}, platform: 'win32', localAvailable: () => false, codingAvailable: () => false, winDesktopAvailable: () => true,
  });
  for (const has of link.WIN_HELPER_CAPABILITIES) assert.ok(full.includes(has), `${has} advertised with the helper`);
  for (const gone of link.MAC_ONLY_CAPABILITIES) assert.ok(!full.includes(gone), `${gone} never advertised on Windows`);
  assert.ok(!full.includes('family:coding'), 'no coding CLI → family:coding dropped');

  // macOS keeps everything (gated bits aside) — byte-identical to before.
  const mac = link.defaultCapabilities({ env: {}, platform: 'darwin', localAvailable: () => true, codingAvailable: () => true });
  assert.ok(mac.includes('screen_capture') && mac.includes('desktop_control') && mac.includes('mac_notification') && mac.includes('browser_vision'), 'macOS unchanged');
  pass('defaultCapabilities: Windows advertises shell/browser/coding, plus screen+desktop_control with the helper; macOS unchanged');
}

(async () => {
  testChildEnv();
  testShellSpec();
  testResolveBinWindows();
  await testCodingRunWindows();
  testCapabilitiesWindows();
  console.log(`\n${passed} tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
