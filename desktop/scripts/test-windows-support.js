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
const browser = require('../lib/device-browser');
const winMedia = require('../lib/device-win-media');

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
  for (const gone of ['mac_notification', ...link.WIN_HELPER_CAPABILITIES]) {
    assert.ok(!bare.includes(gone), `${gone} not advertised without the helper`);
  }
  assert.ok(bare.includes('run_shell') && bare.includes('terminal'), 'shell tools advertised');
  assert.ok(bare.includes('family:browser'), 'Playwright browser advertised (cross-platform)');
  assert.ok(bare.includes('browser_vision'), 'browser screenshots are read on Windows too (device-win-media)');
  assert.ok(bare.includes('family:coding'), 'coding advertised when a CLI is present');

  // With the helper (Phases 2+3): screen, images and desktop_control too.
  const full = link.defaultCapabilities({
    env: {}, platform: 'win32', localAvailable: () => false, codingAvailable: () => false, winDesktopAvailable: () => true,
  });
  for (const has of link.WIN_HELPER_CAPABILITIES) assert.ok(full.includes(has), `${has} advertised with the helper`);
  assert.ok(!full.includes('mac_notification'), 'mac_notification never advertised on Windows');
  assert.ok(!full.includes('family:coding'), 'no coding CLI → family:coding dropped');

  // macOS keeps everything (gated bits aside) — byte-identical to before.
  const mac = link.defaultCapabilities({ env: {}, platform: 'darwin', localAvailable: () => true, codingAvailable: () => true });
  assert.ok(mac.includes('screen_capture') && mac.includes('desktop_control') && mac.includes('mac_notification') && mac.includes('browser_vision'), 'macOS unchanged');
  pass('defaultCapabilities: Windows advertises shell/browser/coding, plus screen+desktop_control with the helper; macOS unchanged');
}


// ── browser: Windows finds Chrome/Edge, launches it directly, manages it via PowerShell ──
const WIN_ENV = {
  Path: 'C:\\Windows\\System32;C:\\Users\\T\\AppData\\Local\\Programs\\Tools',
  ProgramFiles: 'C:\\Program Files',
  'ProgramFiles(x86)': 'C:\\Program Files (x86)',
  LOCALAPPDATA: 'C:\\Users\\T\\AppData\\Local',
  APPDATA: 'C:\\Users\\T\\AppData\\Roaming',
};
const CHROME = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';

function testWindowsBrowserLookup() {
  const cands = browser.windowsBrowserCandidates(WIN_ENV);
  assert.strictEqual(cands[0], CHROME, 'Chrome in Program Files is tried first');
  assert.ok(cands.indexOf(CHROME) < cands.indexOf(EDGE), 'every Chrome location before Edge');
  assert.ok(cands.includes('C:\\Users\\T\\AppData\\Local\\Google\\Chrome\\Application\\chrome.exe'), 'per-user Chrome install probed');
  assert.ok(cands.every((c) => /\.exe$/.test(c)), 'only executables');

  // Chrome missing, Edge present → Edge (every Windows 10/11 PC has it).
  assert.strictEqual(browser.findWindowsBrowser({ env: WIN_ENV, existsSync: (p) => p === EDGE }), EDGE);
  // Both present → Chrome.
  assert.strictEqual(browser.findWindowsBrowser({ env: WIN_ENV, existsSync: (p) => p === EDGE || p === CHROME }), CHROME);
  // Nothing installed → null, never a guess.
  assert.strictEqual(browser.findWindowsBrowser({ env: WIN_ENV, existsSync: () => false }), null);
  // AANYA_BROWSER_APP: a full path wins; a command name is looked up on the Windows PATH (.exe added).
  const brave = 'D:\\Apps\\brave.exe';
  assert.strictEqual(browser.findWindowsBrowser({ env: { ...WIN_ENV, AANYA_BROWSER_APP: brave }, existsSync: (p) => p === brave || p === CHROME }), brave);
  const onPath = 'C:\\Users\\T\\AppData\\Local\\Programs\\Tools\\thorium.exe';
  assert.strictEqual(browser.findWindowsBrowser({ env: { ...WIN_ENV, AANYA_BROWSER_APP: 'thorium' }, existsSync: (p) => p === onPath || p === CHROME }), onPath);
  // The Mac default name is not a Windows command: ignored, Chrome found normally.
  assert.strictEqual(browser.findWindowsBrowser({ env: { ...WIN_ENV, AANYA_BROWSER_APP: 'Google Chrome' }, existsSync: (p) => p === CHROME }), CHROME);
  assert.strictEqual(browser.whichWindows('powershell', { env: WIN_ENV, existsSync: (p) => p === 'C:\\Windows\\System32\\powershell.exe' }), 'C:\\Windows\\System32\\powershell.exe');
  pass('browser (win32): Chrome → Edge → Brave/Chromium/Vivaldi under the install roots; AANYA_BROWSER_APP as a path or a PATH command');
}

function testWindowsBrowserArgv() {
  const cfg = browser.browserConfig({ env: WIN_ENV, homedir: 'C:\\Users\\T' });
  const profile = cfg.profileDir;
  assert.ok(/\.aanya[\\/]chrome-profile$/.test(profile), profile);
  assert.deepStrictEqual(browser.buildWindowsLaunchArgs(cfg, { env: WIN_ENV }), [
    '--remote-debugging-port=9222', `--user-data-dir=${profile}`, '--no-first-run', '--no-default-browser-check', 'about:blank',
  ], 'same Chrome flags as the Mac/Linux launch (own profile + CDP port)');

  const kill = browser.buildWindowsKillArgv(cfg);
  assert.strictEqual(kill[0], '-NoProfile');
  assert.ok(kill.includes('-NonInteractive') && kill.includes('-Command'), 'non-interactive PowerShell');
  const killScript = kill[kill.length - 1];
  assert.ok(killScript.includes(`.Contains('--user-data-dir=${profile}')`), 'matches OUR profile dir exactly (never the user\'s own browser)');
  assert.ok(/Stop-Process -Id \$_\.ProcessId -Force/.test(killScript));
  assert.ok(!/-like/.test(killScript), 'no wildcard matching (a path could contain [ or ?)');

  const pid = browser.buildWindowsPidArgv(cfg)[kill.length - 1];
  assert.ok(pid.includes(`.Contains('--user-data-dir=${profile}')`) && pid.includes("Contains('--type=')") && /ProcessId/.test(pid), 'main process only, not a --type= helper');

  assert.strictEqual(browser.buildWindowsActivateArgv(0), null);
  assert.strictEqual(browser.buildWindowsActivateArgv('abc'), null);
  assert.ok(/AppActivate\(4242\)/.test(browser.buildWindowsActivateArgv(4242).pop()));
  assert.strictEqual(browser.psQuote("it's"), "'it''s'", 'single quotes doubled for PowerShell literals');
  pass('browser (win32): launch flags, PowerShell kill/pid scripts keyed on our --user-data-dir, AppActivate argv');
}

async function testWindowsBrowserEnsure() {
  // 1. No browser installed → an honest error naming what was looked for; nothing spawned.
  let spawn = fakeSpawn(() => ({}));
  let tools = browser.createBrowserTools({
    spawn, env: WIN_ENV, platform: 'win32', homedir: 'C:\\Users\\T', existsSync: () => false,
    httpGet: async () => ({ status: 0, error: 'down' }), sleep: async () => {},
  });
  let r = await tools.browser_ensure({}, { timeoutS: 5 });
  assert.ok(!r.ok && /no Chromium-family browser found on this PC/.test(r.error) && /Microsoft Edge/.test(r.error) && /AANYA_BROWSER_APP/.test(r.error), r.error);
  assert.strictEqual(spawn.calls.length, 0, 'nothing launched');
  r = await tools.open_for_user({});
  assert.ok(!r.ok && /No Chrome, Edge or Chromium/.test(r.error), r.error);

  // 2. Edge installed, CDP never comes up → Edge is launched directly (detached, hidden console), then a clear error.
  spawn = fakeSpawn(() => ({}));
  tools = browser.createBrowserTools({
    spawn, env: WIN_ENV, platform: 'win32', homedir: 'C:\\Users\\T', existsSync: (p) => p === EDGE,
    httpGet: async () => ({ status: 0, error: 'down' }), sleep: async () => {},
  });
  r = await tools.browser_ensure({}, { timeoutS: 5 });
  assert.ok(!r.ok && /launched msedge\.exe but .* never answered/.test(r.error), r.error);
  const launch = spawn.calls.find((c) => c.cmd === EDGE);
  assert.ok(launch, 'the browser exe itself is spawned (no `open`, no shell)');
  assert.strictEqual(launch.args[0], '--remote-debugging-port=9222');
  assert.ok(launch.args.some((a) => a.startsWith('--user-data-dir=') && /\.aanya[\\/]chrome-profile$/.test(a)), 'own profile');
  assert.strictEqual(launch.options.detached, true);
  assert.strictEqual(launch.options.windowsHide, true);
  assert.ok(!spawn.calls.some((c) => c.cmd === 'open' || c.cmd === 'pkill' || c.cmd === 'pgrep' || c.cmd === 'osascript'), 'no Mac commands on Windows');

  // 3. relaunch=true kills only our instance through PowerShell before launching again.
  spawn = fakeSpawn(() => ({}));
  tools = browser.createBrowserTools({
    spawn, env: WIN_ENV, platform: 'win32', homedir: 'C:\\Users\\T', existsSync: (p) => p === CHROME,
    httpGet: async () => ({ status: 0, error: 'down' }), sleep: async () => {},
  });
  r = await tools.browser_ensure({ relaunch: true }, { timeoutS: 5 });
  assert.ok(!r.ok && /launched chrome\.exe/.test(r.error), r.error);
  const ps = spawn.calls.find((c) => c.cmd === 'powershell.exe');
  assert.ok(ps, 'PowerShell used for the kill');
  assert.ok(ps.args[ps.args.length - 1].includes('Stop-Process') && ps.args[ps.args.length - 1].includes('--user-data-dir='), 'kills by our profile dir');
  assert.ok(spawn.calls.indexOf(ps) < spawn.calls.indexOf(spawn.calls.find((c) => c.cmd === CHROME)), 'kill before relaunch');
  pass('browser (win32): honest error with no browser; direct detached launch of Edge/Chrome; PowerShell kill on relaunch; no Mac commands');
}

async function testWindowsBrowserReadFile() {
  // A 1x1 PNG as Playwright would write it under ~/.aanya/browser.
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64');
  const base = 'C:\\Users\\T\\.aanya\\browser';
  const files = { [`${base}\\page.png`]: png };
  const fsp = {
    stat: async (p) => { if (!files[p]) throw new Error('ENOENT'); return { isFile: () => true, size: files[p].length }; },
    readFile: async (p) => files[p],
  };
  // With the helper: the image op is used (downscaling lives there).
  let helperCalls = [];
  let helper = { call: async (op, args) => { helperCalls.push({ op, args }); return { ok: true, png_b64: 'AAAA', width: 1, height: 1, orig_width: 1, orig_height: 1 }; } };
  let tools = winMedia.createWinMediaTools({ helper, homedir: 'C:\\Users\\T', env: WIN_ENV, fsp });
  let r = await tools.browser_read_file({ filename: 'page.png' });
  assert.ok(r.ok, JSON.stringify(r));
  assert.strictEqual(helperCalls[0].op, 'image');
  assert.strictEqual(helperCalls[0].args.path, `${base}\\page.png`);
  assert.strictEqual(r.payload.images[0].data, 'AAAA');
  assert.strictEqual(r.payload.meta.platform, 'win32');
  assert.ok(/Browser file page\.png/.test(r.payload.text));

  // Without a working helper: the PNG bytes go as they are, dimensions sniffed.
  helper = { call: async () => { throw new Error('helper not available'); } };
  tools = winMedia.createWinMediaTools({ helper, homedir: 'C:\\Users\\T', env: WIN_ENV, fsp });
  r = await tools.browser_read_file({ filename: 'page.png' });
  assert.ok(r.ok, JSON.stringify(r));
  assert.strictEqual(r.payload.images[0].mime, 'image/png');
  assert.strictEqual(r.payload.images[0].data, png.toString('base64'));
  assert.strictEqual(r.payload.images[0].width, 1);

  // Confinement: nothing outside ~/.aanya/browser, however the path is written.
  for (const bad of ['..\\..\\Desktop\\secret.png', 'C:\\Users\\T\\Desktop\\x.png', '~/Desktop/x.png']) {
    const e = await tools.browser_read_file({ filename: bad });
    assert.ok(!e.ok && /outside/.test(e.error), `${bad}: ${e.error}`);
  }
  const miss = await tools.browser_read_file({ filename: 'nope.png' });
  assert.ok(!miss.ok && /no such file/.test(miss.error));
  pass('browser_read_file (win32): helper image op when present, raw PNG otherwise, confined to ~/.aanya/browser');
}

(async () => {
  testChildEnv();
  testShellSpec();
  testResolveBinWindows();
  await testCodingRunWindows();
  testCapabilitiesWindows();
  testWindowsBrowserLookup();
  testWindowsBrowserArgv();
  await testWindowsBrowserEnsure();
  await testWindowsBrowserReadFile();
  console.log(`\n${passed} tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
