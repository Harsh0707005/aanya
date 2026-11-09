'use strict';

/**
 * Linux support — the additive cross-platform branches. Every platform seam
 * is injected, so these run on the Mac CI box and assert the Linux paths
 * without a Linux machine (what cannot be faked — xdotool against a real X
 * server, the PipeWire portal — is the smoke test in docs/LINUX.md).
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { EventEmitter } = require('events');

const media = require('../lib/device-media');
const bridge = require('../lib/device-bridge');
const link = require('../lib/device-link');
const local = require('../lib/device-local');
const x11 = require('../lib/linux/x11');
const screenLib = require('../lib/linux/screen');
const { createLinuxMediaTools } = require('../lib/device-linux-media');
const { createLinuxDesktopControl, linuxDesktopAvailable, NO_TREE } = require('../lib/device-linux-desktop');
const { createX11EventLog } = require('../lib/linux/x11-event-log');
const { createElectronRecorder } = require('../lib/linux/learn-recorder');
const { createElectronEyes } = require('../lib/linux/electron-eyes');
const { createLearnMode } = require('../lib/learn-mode');
const browser = require('../lib/device-browser');
const updater = require('../lib/updater');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-linux-test-'));

// A real PNG, so sniffImage sees a genuine image (8x8 so a crop of ≥4px fits).
function makePng(w, h) {
  const zlib = require('zlib');
  const crc = (buf) => { let c = ~0; for (const b of buf) { c ^= b; for (let k = 0; k < 8; k += 1) c = (c >>> 1) ^ (0xEDB88320 & -(c & 1)); } return (~c) >>> 0; };
  const chunk = (type, data) => { const len = Buffer.alloc(4); len.writeUInt32BE(data.length); const td = Buffer.concat([Buffer.from(type), data]); const c = Buffer.alloc(4); c.writeUInt32BE(crc(td)); return Buffer.concat([len, td, c]); };
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr[8] = 8; ihdr[9] = 2; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
  const raw = Buffer.alloc((w * 3 + 1) * h, 0x80); for (let y = 0; y < h; y += 1) raw[y * (w * 3 + 1)] = 0;
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]), chunk('IHDR', ihdr), chunk('IDAT', zlib.deflateSync(raw)), chunk('IEND', Buffer.alloc(0))]);
}
const PNG_2x2 = makePng(8, 8);

/** spawn fake: handler(cmd, args) → {stdout, stderr, code}; records calls. */
function fakeSpawn(handler) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    calls.push({ cmd, args: [...(args || [])], options });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    child.unref = () => {};
    child.pid = 77;
    Promise.resolve().then(() => {
      const r = handler ? (handler(cmd, [...(args || [])], options) || {}) : {};
      if (r.stdout) child.stdout.emit('data', r.stdout);
      if (r.stderr) child.stderr.emit('data', r.stderr);
      child.emit('close', r.code == null ? 0 : r.code);
    });
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

const fakeImageOps = {
  async normalize(buf) { return { buf: PNG_2x2, info: media.sniffImage(PNG_2x2) }; },
  async resize(buf) { return PNG_2x2; },
  async crop(buf) { return PNG_2x2; },
};

// ── childEnv: Linux gets ~/.local/bin, npm-global, snap/flatpak; no Homebrew ──
function testChildEnv() {
  const e = media.childEnv({ PATH: '/usr/bin', HOME: '/home/t' }, 'linux');
  assert.ok(e.PATH.includes('/home/t/.local/bin') && e.PATH.includes('/snap/bin') && e.PATH.includes('/var/lib/flatpak/exports/bin'));
  assert.ok(!e.PATH.includes('/opt/homebrew'), 'no Homebrew dirs on Linux');
  const mac = media.childEnv({ PATH: '/usr/bin' }, 'darwin');
  assert.ok(mac.PATH.includes('/opt/homebrew/bin') && !mac.PATH.includes('/snap/bin'), 'macOS unchanged');
  const sh = bridge.shellSpawnSpec('ls -la', 'linux');
  assert.strictEqual(sh.file, '/bin/sh');
  assert.deepStrictEqual(sh.args, ['-c', 'ls -la']);
  pass('childEnv (linux): user bin dirs + snap/flatpak; shell is /bin/sh -c');
}

// ── x11 parsers ──────────────────────────────────────────────────────────────
function testX11Parsers() {
  assert.strictEqual(x11.sessionType({ XDG_SESSION_TYPE: 'wayland' }), 'wayland');
  assert.strictEqual(x11.sessionType({ DISPLAY: ':0' }), 'x11');
  assert.strictEqual(x11.sessionType({}), 'none');
  assert.strictEqual(x11.parseActiveWindowId('_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007'), '0x3a00007');
  assert.strictEqual(x11.parseActiveWindowId('_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0'), null);
  const xp = x11.parseXprop('WM_CLASS(STRING) = "google-chrome", "Google-chrome"\n_NET_WM_NAME(UTF8_STRING) = "Inbox - Chrome"\n_NET_WM_PID(CARDINAL) = 42');
  assert.deepStrictEqual(xp, { wmClass: ['google-chrome', 'Google-chrome'], title: 'Inbox - Chrome', pid: 42 });
  assert.strictEqual(x11.appNameFromClass(xp.wmClass), 'Google Chrome');
  const p = new x11.XinputParser();
  const evs = p.feed('EVENT type 15 (RawButtonPress)\n    device: 2 (10)\n    detail: 1\n    valuators:\n          0: 12.00 (1.00)\nEVENT type 13 (RawKeyPress)\n    device: 3 (9)\n    de');
  assert.deepStrictEqual(evs, [{ kind: 'button', press: true, detail: 1 }], 'a torn block waits for its detail line');
  assert.deepStrictEqual(p.feed('tail: 38\n'), [{ kind: 'key', press: true, detail: 38 }]);
  assert.deepStrictEqual(x11.parseXmodmap('keycode  38 = a A a A ae AE\nkeycode  36 = Return NoSymbol Return').get(36), ['Return', 'NoSymbol', 'Return']);
  assert.strictEqual(x11.keysymToText('space'), ' ');
  assert.strictEqual(x11.keysymToText('Return'), null);
  assert.strictEqual(x11.keysymToText('U20AC'), '€');
  assert.strictEqual(x11.xdotoolKey('cmd+shift+s'), 'ctrl+shift+s');
  assert.strictEqual(x11.xdotoolKey('enter'), 'Return');
  assert.strictEqual(x11.xdotoolKey('option+f5'), 'alt+F5');
  assert.strictEqual(x11.normCombo('win+l'), 'super+l');
  assert.deepStrictEqual(x11.parseMouseLocation('X=640\nY=480\nSCREEN=0\nWINDOW=1234\n'), { x: 640, y: 480, screen: 0, window: 1234 });
  assert.deepStrictEqual(x11.parseDisplayGeometry('1920 1080\n'), { width: 1920, height: 1080 });
  const entries = [
    { id: 'google-chrome.desktop', entry: x11.parseDesktopEntry('[Desktop Entry]\nName=Google Chrome\nExec=/usr/bin/google-chrome-stable %U\nType=Application') },
    { id: 'chrome-remote.desktop', entry: x11.parseDesktopEntry('[Desktop Entry]\nName=Chrome Remote Desktop\nExec=crd\nType=Application\nNoDisplay=true') },
  ];
  assert.strictEqual(x11.pickDesktopEntry(entries, 'google chrome').id, 'google-chrome.desktop');
  assert.strictEqual(x11.pickDesktopEntry(entries, 'chrome').id, 'google-chrome.desktop', 'the visible app beats a hidden one on a partial match');
  assert.strictEqual(entries[0].entry.exec, '/usr/bin/google-chrome-stable', '%U stripped');
  assert.deepStrictEqual(x11.splitExec('/usr/bin/x --flag "a b"'), ['/usr/bin/x', '--flag', 'a b']);
  const words = x11.parseTesseractTsv('level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t1\t1\t1\t1\t10\t20\t30\t10\t95\tSign\n5\t1\t1\t1\t1\t2\t45\t20\t20\t10\t95\tin\n5\t1\t1\t1\t2\t1\t0\t0\t5\t5\t-1\t\n', { scaleX: 2, scaleY: 2 });
  assert.strictEqual(words.length, 2);
  assert.deepStrictEqual([words[0].line, words[0].cx, words[0].cy], ['Sign in', 50, 50]);
  pass('x11 parsers: session, xprop, xinput stream, xmodmap, keysyms, xdotool keys, mouse, geometry, .desktop, tesseract');
}

// ── capabilities ─────────────────────────────────────────────────────────────
function testCapabilities() {
  const noDesktop = link.defaultCapabilities({ env: {}, platform: 'linux', codingAvailable: () => true, linuxDesktopAvailable: () => false });
  for (const c of ['run_shell', 'terminal', 'family:browser', 'family:coding', 'screen_capture', 'view_image', 'image_locate', 'browser_vision']) {
    assert.ok(noDesktop.includes(c), `${c} advertised on Linux`);
  }
  assert.ok(!noDesktop.includes('mac_notification'), 'no osascript on Linux');
  assert.ok(!noDesktop.includes('desktop_control'), 'desktop_control needs X11 + xdotool');
  const withDesktop = link.defaultCapabilities({ env: {}, platform: 'linux', codingAvailable: () => false, linuxDesktopAvailable: () => true });
  assert.ok(withDesktop.includes('desktop_control') && !withDesktop.includes('family:coding'));
  // the availability probe itself: X11 + xdotool on PATH
  assert.strictEqual(linuxDesktopAvailable({ platform: 'linux', env: { XDG_SESSION_TYPE: 'x11', PATH: '/usr/bin' }, existsSync: (p) => p === '/usr/bin/xdotool' }), true);
  assert.strictEqual(linuxDesktopAvailable({ platform: 'linux', env: { XDG_SESSION_TYPE: 'wayland', PATH: '/usr/bin' }, existsSync: () => true }), false, 'not on Wayland');
  assert.strictEqual(linuxDesktopAvailable({ platform: 'darwin', env: { XDG_SESSION_TYPE: 'x11' }, existsSync: () => true }), false);
  // macOS and Windows unchanged
  const mac = link.defaultCapabilities({ env: {}, platform: 'darwin', localAvailable: () => true, codingAvailable: () => true });
  assert.ok(mac.includes('mac_notification') && mac.includes('desktop_control'));
  const win = link.defaultCapabilities({ env: {}, platform: 'win32', localAvailable: () => false, codingAvailable: () => false, winDesktopAvailable: () => false });
  assert.ok(win.includes('browser_vision') && !win.includes('screen_capture'), 'Windows reads browser files itself; screen needs the helper');
  assert.strictEqual(local.learnRecorderAvailable({ platform: 'linux', existsSync: () => false, env: {}, homedir: '/home/t' }), true, 'learn mode records through Electron on Linux');
  assert.strictEqual(local.learnRecorderAvailable({ platform: 'win32', existsSync: () => true, env: {}, homedir: 'C:\\u' }), false);
  pass('defaultCapabilities (linux): shell/browser/coding/screen/images, browser_vision kept, desktop_control only with X11+xdotool; learn mode available');
}

// ── media tools with injected capture + image ops ────────────────────────────
async function testMediaTools() {
  const spawn = fakeSpawn((cmd, args) => {
    if (cmd.endsWith('xdotool') && args[0] === 'getdisplaygeometry') return { stdout: '2560 1440\n' };
    if (cmd.endsWith('xdotool') && args[0] === 'getactivewindow') return { stdout: '1234\n' };
    if (cmd.endsWith('xdotool') && args[0] === 'getwindowname') return { stdout: 'Inbox - Chrome\n' };
    if (cmd.endsWith('xdotool') && args[0] === 'getwindowpid') return { stdout: '42\n' };
    if (cmd === 'ps') return { stdout: 'chrome\n' };
    return {};
  });
  let captures = 0;
  const tools = createLinuxMediaTools({
    spawn, env: { DISPLAY: ':0' }, hostname: 'box', homedir: tmp(), tmpdir: tmp(), imageOps: fakeImageOps,
    which: (c) => (c === 'xdotool' ? '/usr/bin/xdotool' : null),
    capture: async ({ interactive }) => { captures += 1; return { buf: PNG_2x2, width: 8, height: 8, screen: { width: 2560, height: 1440 }, note: interactive ? 'no region here. ' : '' }; },
  });
  const r = await tools.screen_capture({}, { timeoutS: 30 });
  assert.ok(r.ok, JSON.stringify(r));
  assert.strictEqual(r.payload.images[0].mime, 'image/png');
  assert.strictEqual(r.payload.images[0].label, 'full-screen');
  assert.strictEqual(r.payload.meta.platform, 'linux');
  assert.deepStrictEqual(r.payload.meta.screen, { width: 2560, height: 1440 }, 'display size travels with the shot for vision clicks');
  assert.ok(/Frontmost app: chrome/.test(r.payload.meta.context) && /Inbox - Chrome/.test(r.payload.meta.context), r.payload.meta.context);
  assert.strictEqual(captures, 1);
  const reg = await tools.screen_capture({ region: 'region' }, {});
  assert.ok(reg.ok && /no region here/.test(reg.payload.text), 'a capture without drag-select says so instead of failing');

  // view_image reads a real PNG; a crop goes through imageOps.crop
  const home = tmp();
  fs.writeFileSync(path.join(home, 'shot.png'), PNG_2x2);
  const v = await tools.view_image({ path: path.join(home, 'shot.png') });
  assert.ok(v.ok && v.payload.images[0].width === 8 && v.payload.images[0].path === path.join(home, 'shot.png'), JSON.stringify(v));
  const c = await tools.view_image({ path: path.join(home, 'shot.png'), region: [0, 0, 4, 4] });
  assert.ok(c.ok && /^crop /.test(c.payload.images[0].label), JSON.stringify(c));
  const missing = await tools.view_image({ path: path.join(home, 'nope.png') });
  assert.ok(!missing.ok && /no such file/.test(missing.error));
  // browser_read_file stays inside ~/.aanya/browser
  const esc = await tools.browser_read_file({ filename: '../../etc/passwd' });
  assert.ok(!esc.ok && /outside/.test(esc.error));
  // a desktop-control shot carries screen + captured
  const s = await tools.shot({});
  assert.deepStrictEqual(s.captured, { x: 0, y: 0, width: 2560, height: 1440 });
  pass('createLinuxMediaTools: screen_capture payload (+screen size, front context), region fallback, view_image + crop, path guard');
}

// ── CLI screenshot fallback picks the first installed tool ───────────────────
async function testCliCapture() {
  const fsp = { ...fs.promises };
  const spawn = fakeSpawn((cmd, args) => {
    const file = args[args.length - 1];
    if (cmd === '/usr/bin/scrot') { fs.writeFileSync(file, PNG_2x2); return { code: 0 }; }
    return { code: 1 };
  });
  const r = await screenLib.captureScreenCli({ spawn, env: { DISPLAY: ':0' }, fsp, tmpdir: tmp(), session: 'x11', whichImpl: (c) => (c === 'scrot' ? '/usr/bin/scrot' : null) });
  assert.ok(r.buf && r.tool === 'scrot', JSON.stringify(r));
  assert.ok(spawn.calls.every((c) => c.cmd !== 'maim'), 'maim not on PATH → skipped without spawning');
  const none = await screenLib.captureScreenCli({ spawn, env: {}, fsp, tmpdir: tmp(), session: 'wayland', whichImpl: () => null });
  assert.ok(/no screenshot tool/.test(none.error) && /grim/.test(none.error));
  assert.deepStrictEqual(screenLib.captureTools('wayland').map((t) => t.cmd), ['grim', 'gnome-screenshot', 'spectacle']);
  pass('CLI screenshot fallback: first installed tool wins; a clear install hint when none');
}

// ── desktop_control over xdotool ─────────────────────────────────────────────
async function testDesktopControl() {
  const home = tmp();
  const apps = path.join(home, '.local', 'share', 'applications');
  fs.mkdirSync(apps, { recursive: true });
  fs.writeFileSync(path.join(apps, 'org.gnome.TextEditor.desktop'), '[Desktop Entry]\nName=Text Editor\nExec=gnome-text-editor %U\nType=Application\n');
  const spawn = fakeSpawn((cmd, args) => {
    if (cmd === '/usr/bin/wmctrl') return { stdout: '0x03a00007  0 42  google-chrome.Google-chrome  box  Inbox - Chrome\n0x03c00009  0 43  code.Code  box  main.js - VS Code\n' };
    if (cmd.endsWith('xdotool') && args[0] === 'getactivewindow') return { stdout: '60817415\n' };
    if (cmd.endsWith('xdotool')) return { stdout: '' };
    if (cmd === '/usr/bin/gio') return { code: 0 };
    return {};
  });
  const mediaTools = {
    shot: async () => ({ image: { mime: 'image/png', data: PNG_2x2.toString('base64'), label: 'full-screen', width: 8, height: 8 }, screen: { width: 2560, height: 1440 }, captured: { x: 0, y: 0, width: 2560, height: 1440 }, downscaled: true, note: '' }),
    frontContext: async () => 'Frontmost app: Chrome',
  };
  const which = (c) => ({ xdotool: '/usr/bin/xdotool', wmctrl: '/usr/bin/wmctrl', gio: '/usr/bin/gio' }[c] || null);
  const dc = createLinuxDesktopControl({ media: mediaTools, spawn, env: { DISPLAY: ':0', XDG_SESSION_TYPE: 'x11', XDG_DATA_DIRS: '/nonexistent' }, homedir: home, which, hostname: 'box' });
  const run = (args) => dc.desktop_control(args, { timeoutS: 30 });

  const lw = JSON.parse((await run({ action: 'list_windows', app_name: 'chrome' })).payload.text);
  assert.deepStrictEqual([lw.count, lw.windows[0].app, lw.windows[0].title], [1, 'Google Chrome', 'Inbox - Chrome']);
  const fm = JSON.parse((await run({ action: 'get_frontmost_app' })).payload.text);
  assert.strictEqual(fm.name, 'Google Chrome', 'active window id (decimal) matched against wmctrl (hex)');

  const click = await run({ action: 'click_at', x: 100.4, y: 200, button: 'right' });
  assert.ok(!click.payload.is_error, click.payload.text);
  const argv = spawn.calls.find((c) => c.args[0] === 'mousemove' && c.args.includes('click')).args;
  assert.deepStrictEqual(argv, ['mousemove', '100', '200', 'click', '--repeat', '1', '--delay', '60', '3']);

  const key = await run({ action: 'key_combo', keys: 'cmd+s' });
  assert.ok(/ctrl\+s/.test(key.payload.text) && /cmd was sent as Ctrl/.test(key.payload.text));
  const danger = await run({ action: 'key_combo', keys: 'alt+f4' });
  assert.ok(danger.payload.is_error && /refused/.test(danger.payload.text), 'alt+f4 needs confirm=true');
  const dry = await run({ action: 'type_text', text: 'hello', dry_run: true });
  assert.ok(/dry run/.test(dry.payload.text) && !spawn.calls.some((c) => c.args[0] === 'type'));

  const tree = await run({ action: 'read_ui_tree', app_name: 'chrome' });
  assert.ok(tree.payload.is_error && tree.payload.text === NO_TREE, 'no accessibility tree: says so, names OCR/vision');

  const vis = await run({ action: 'click_where_vision_says', description: 'the Send button' });
  assert.ok(vis.ok && vis.payload.vision_request.kind === 'click' && vis.payload.images.length === 1);
  assert.deepStrictEqual(vis.payload.meta.screen, { width: 2560, height: 1440 });
  assert.strictEqual(vis.payload.meta.platform, 'linux');

  const launch = await run({ action: 'launch_app', app_name: 'text editor' });
  const l = JSON.parse(launch.payload.text);
  assert.strictEqual(l.app, 'Text Editor');
  const gio = spawn.calls.find((c) => c.cmd === '/usr/bin/gio');
  assert.ok(gio && gio.args[0] === 'launch' && gio.args[1].endsWith('org.gnome.TextEditor.desktop') && gio.options.detached);
  const already = JSON.parse((await run({ action: 'launch_app', app_name: 'code' })).payload.text);
  assert.ok(/already running/.test(already.action));
  const nope = await run({ action: 'launch_app', app_name: 'definitely-not-installed' });
  assert.ok(nope.payload.is_error && /no application named/.test(nope.payload.text));

  const ocr = await run({ action: 'click_text', text: 'Send' });
  assert.ok(ocr.payload.is_error && /tesseract/.test(ocr.payload.text), 'OCR names its dependency when missing');
  const perm = JSON.parse((await run({ action: 'permission_status' })).payload.text);
  assert.deepStrictEqual([perm.session, perm.input, perm.ui_tree], ['x11', 'xdotool', 'unsupported']);
  pass('desktop_control (linux): windows via wmctrl, xdotool click/key/type, danger guard, dry runs, no-tree honesty, vision payload, .desktop launch');
}

// ── X11 event log → the Mac recorder's events.jsonl shape ────────────────────
async function testEventLog() {
  const lines = [];
  let t = 1000;
  const spawn = fakeSpawn((cmd, args) => {
    if (cmd === '/usr/bin/xmodmap') return { stdout: 'keycode  38 = a A a A\nkeycode  36 = Return NoSymbol Return\nkeycode  50 = Shift_L NoSymbol Shift_L\nkeycode  37 = Control_L NoSymbol Control_L\nkeycode  39 = s S s S\nkeycode  65 = space NoSymbol space\n' };
    if (cmd === '/usr/bin/xprop' && args[0] === '-root') return { stdout: '_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007\n' };
    if (cmd === '/usr/bin/xprop' && args[0] === '-id' && args[1] === '0x3a00007') return { stdout: 'WM_CLASS(STRING) = "google-chrome", "Google-chrome"\n_NET_WM_NAME(UTF8_STRING) = "Inbox - Google Chrome"\n_NET_WM_PID(CARDINAL) = 42\n' };
    if (cmd === '/usr/bin/xprop' && args[0] === '-id' && args[1] === '0x4') return { stdout: 'WM_CLASS(STRING) = "firefox", "Firefox"\n_NET_WM_NAME(UTF8_STRING) = "Sign in to Bank - Firefox"\n' };
    if (cmd === '/usr/bin/xdotool') return { stdout: 'X=300\nY=400\nSCREEN=0\nWINDOW=1\n' };
    return {}; // -spy / test-xi2 stay open (never close in this fake: emitted close is harmless)
  });
  const which = (c) => ({ xmodmap: '/usr/bin/xmodmap', xprop: '/usr/bin/xprop', xinput: '/usr/bin/xinput', xdotool: '/usr/bin/xdotool' }[c] || null);
  const elog = createX11EventLog({
    spawn, env: {}, which, now: () => t, t0: 1000, writeLine: (o) => lines.push(o),
    httpGet: async () => JSON.stringify([{ type: 'page', title: 'Inbox', url: 'https://mail.example.test/inbox' }]),
    timers: { setTimeout: () => null, clearTimeout: () => {} },
  });
  const perms = await elog.start();
  assert.deepStrictEqual(perms, { event_tap: true, window_watch: true });
  await sleep(10);
  assert.deepStrictEqual(lines.map((l) => l.type), ['start', 'app', 'window', 'url'], JSON.stringify(lines));
  assert.deepStrictEqual(lines[1], { type: 'app', t_ms: 0, bundle_id: 'google-chrome', name: 'Google Chrome' });
  assert.strictEqual(lines[3].url, 'https://mail.example.test/inbox', 'the automation Chrome\'s URL comes from CDP by matching the title');

  // type "as", press Return → typed run then key; a click flushes with its position
  t = 2500;
  elog._feedXinput('EVENT type 13 (RawKeyPress)\n    detail: 38\nEVENT type 14 (RawKeyRelease)\n    detail: 38\nEVENT type 13 (RawKeyPress)\n    detail: 50\nEVENT type 13 (RawKeyPress)\n    detail: 39\nEVENT type 14 (RawKeyRelease)\n    detail: 39\nEVENT type 14 (RawKeyRelease)\n    detail: 50\nEVENT type 13 (RawKeyPress)\n    detail: 36\n');
  const typed = lines.find((l) => l.type === 'typed');
  assert.deepStrictEqual([typed.text, typed.secure, typed.end, typed.t_ms], ['aS', false, 'return', 1500], JSON.stringify(typed));
  assert.ok(lines.some((l) => l.type === 'key' && l.key === 'return'));
  // ctrl+s is a shortcut, not text
  elog._feedXinput('EVENT type 13 (RawKeyPress)\n    detail: 37\nEVENT type 13 (RawKeyPress)\n    detail: 39\nEVENT type 14 (RawKeyRelease)\n    detail: 39\nEVENT type 14 (RawKeyRelease)\n    detail: 37\n');
  assert.ok(lines.some((l) => l.type === 'shortcut' && l.keys === 'ctrl+s'), JSON.stringify(lines.slice(-3)));
  elog._feedXinput('EVENT type 15 (RawButtonPress)\n    detail: 1\n');
  await sleep(10);
  const click = lines.find((l) => l.type === 'click');
  assert.deepStrictEqual([click.x, click.y, click.button, click.app], [300, 400, 'left', 'Google Chrome']);
  // a sign-in window redacts what is typed there
  await elog._onActiveWindow('0x4');
  elog._feedXinput('EVENT type 13 (RawKeyPress)\n    detail: 38\nEVENT type 13 (RawKeyPress)\n    detail: 36\n');
  const secret = lines.filter((l) => l.type === 'typed').pop();
  assert.deepStrictEqual([secret.text, secret.secure, secret.length], ['<redacted>', true, 1]);
  elog.stop();
  assert.strictEqual(lines[lines.length - 1].type, 'stop');
  assert.ok(elog.count() > 5);
  pass('X11 event log: app/window/url, typed runs with shift, Return/shortcut flushes, click positions, sign-in redaction, stop');
}

// ── the in-app recorder: fake Electron, real files ───────────────────────────
function fakeElectron() {
  const ipc = new EventEmitter();
  ipc.handle = () => {};
  const wins = [];
  class Win extends EventEmitter {
    constructor(o) {
      super();
      this.opts = o; this.destroyed = false; const self = this;
      this.webContents = Object.assign(new EventEmitter(), { id: 7, send: (ch, data) => { self.sent.push([ch, data]); self.onSend(ch, data); } });
      this.sent = []; this.onSend = () => {};
      wins.push(this);
    }
    isDestroyed() { return this.destroyed; }
    destroy() { this.destroyed = true; this.emit('closed'); }
    loadFile() { setImmediate(() => this.webContents.emit('did-finish-load')); return Promise.resolve(); }
  }
  const handlers = {};
  const ses = { defaultSession: { setDisplayMediaRequestHandler: (fn) => { handlers.display = fn; } } };
  const desktopCapturer = { getSources: async () => [{ id: 'screen:0', name: 'Screen 1', thumbnail: { isEmpty: () => false, getSize: () => ({ width: 8, height: 8 }), toPNG: () => PNG_2x2 } }] };
  return { ipc, Win, wins, ses, desktopCapturer, handlers };
}

async function testElectronRecorder() {
  const el = fakeElectron();
  const dir = tmp();
  const spawn = fakeSpawn(() => ({}));
  const rec = createElectronRecorder({
    BrowserWindow: el.Win, ipcMain: el.ipc, desktopCapturer: el.desktopCapturer, session: el.ses, desktopDir: path.join(__dirname, '..'),
    spawn, env: { XDG_SESSION_TYPE: 'wayland' }, log: () => {},
    eventLogFactory: ({ writeLine }) => ({ start: () => { writeLine({ type: 'start', t_ms: 0 }); return { event_tap: false }; }, stop: () => writeLine({ type: 'stop', t_ms: 9 }), count: () => 2 }),
  });
  const startP = rec.start({ dir, fps: 2, maxEdge: 1440, maxSeconds: 60 });
  await sleep(5);
  const win = el.wins[0];
  assert.ok(win, 'a hidden window was created');
  assert.strictEqual(win.opts.show, false);
  assert.ok(win.opts.webPreferences.preload.endsWith('learn-recorder-preload.js'));
  const startMsg = win.sent.find((s) => s[0] === 'learnrec:start');
  assert.deepStrictEqual(startMsg[1], { fps: 2, maxEdge: 1440, maxSeconds: 60 });
  const sender = { sender: { id: 7 } };
  el.ipc.emit('learnrec:ready', sender, { ok: true, mic: 'granted', width: 1440, height: 900 });
  const ready = await startP;
  assert.strictEqual(ready.event, 'ready', JSON.stringify(ready));
  assert.deepStrictEqual([ready.permissions.screen_recording, ready.permissions.microphone, ready.permissions.event_tap, ready.permissions.session], [true, 'granted', false, 'wayland']);
  assert.ok(ready.warnings.some((w) => /Wayland/.test(w)), 'Wayland: says clicks are not captured');
  // the display handler answers getDisplayMedia with the first screen
  assert.ok(el.handlers.display, 'display media handler installed');
  await new Promise((r) => el.handlers.display({}, (v) => { assert.strictEqual(v.video.id, 'screen:0'); r(); }));
  // chunks land in screen.webm; a stop waits for 'stopped'
  el.ipc.emit('learnrec:chunk', sender, Buffer.from('abc'));
  el.ipc.emit('learnrec:chunk', { sender: { id: 99 } }, Buffer.from('ZZZ'));
  el.ipc.emit('learnrec:chunk', sender, Buffer.from('def'));
  win.onSend = (ch) => { if (ch === 'learnrec:stop') setImmediate(() => el.ipc.emit('learnrec:stopped', sender, { duration_ms: 4200 })); };
  const stopped = await rec.stop();
  assert.deepStrictEqual([stopped.event, stopped.duration_ms, stopped.events], ['stopped', 4200, 2]);
  assert.strictEqual(fs.readFileSync(path.join(dir, 'screen.webm'), 'utf8'), 'abcdef', 'only our window\'s chunks');
  assert.strictEqual(fs.readFileSync(path.join(dir, 'events.jsonl'), 'utf8'), '{"type":"start","t_ms":0}\n{"type":"stop","t_ms":9}\n');
  assert.ok(win.destroyed, 'hidden window torn down');
  pass('Electron recorder: hidden window + display handler, ready → permissions/warnings, chunk stream to screen.webm, stop');

  // a screen-share refusal is a clear failure, not a hang
  const el2 = fakeElectron();
  const rec2 = createElectronRecorder({ BrowserWindow: el2.Win, ipcMain: el2.ipc, desktopCapturer: el2.desktopCapturer, session: el2.ses, desktopDir: path.join(__dirname, '..'), spawn, env: {}, log: () => {} });
  const p2 = rec2.start({ dir: tmp() });
  await sleep(5);
  el2.ipc.emit('learnrec:error', { sender: { id: 7 } }, 'screen: NotAllowedError: Permission denied');
  const r2 = await p2;
  assert.strictEqual(r2.event, 'error');
  assert.ok(/not allowed/i.test(r2.plain) && /Permission denied/.test(r2.detail), JSON.stringify(r2));
  pass('Electron recorder: a refused screen share fails with plain words and the raw reason');
}

// ── the controller uploads a webm from the Linux recorder ────────────────────
async function testLearnModeWithRecorderObject() {
  const dir = tmp();
  const calls = [];
  const recorder = {
    ensure: async () => {},
    start: async ({ dir: d }) => {
      fs.writeFileSync(path.join(d, 'events.jsonl'), '{"type":"start","t_ms":0}\n');
      fs.writeFileSync(path.join(d, 'screen.webm'), Buffer.from('webm'));
      return { event: 'ready', permissions: { screen_recording: true, microphone: 'granted', event_tap: false }, warnings: ['On Wayland your clicks and typing can\u2019t be captured, so say what you do as you do it.'] };
    },
    stop: async () => ({ event: 'stopped', duration_ms: 3000, events: 1 }),
    dispose: () => {},
  };
  const fetchImpl = async (url, init = {}) => {
    calls.push({ url, init });
    if (url.endsWith('/learn/sessions') && init.method === 'POST') return { ok: true, status: 200, json: async () => ({ id: 5, status: 'processing' }) };
    return { ok: true, status: 200, json: async () => ({ id: 5, status: 'learned', title: 'T', summary: 'S' }) };
  };
  const lm = createLearnMode({ recorder, platform: 'linux', dataDir: dir, fetchImpl, getAuth: () => ({ baseUrl: 'http://brain.test', token: 'tok' }), pollMs: 5, log: () => {} });
  const r = await lm.start({ topic: 'portal' });
  assert.ok(r.ok && /Wayland/.test(r.text), r.text);
  await lm.stop();
  for (let i = 0; i < 50 && lm.status().phase !== 'learned'; i += 1) await sleep(10);
  assert.strictEqual(lm.status().phase, 'learned');
  const up = calls.find((c) => c.init.method === 'POST');
  const video = up.init.body.get('video');
  assert.strictEqual(video.type, 'video/webm', 'the webm is uploaded with its real type');
  assert.strictEqual(video.name, 'screen.webm');
  assert.strictEqual(JSON.parse(up.init.body.get('meta')).platform, process.platform);
  const noAuth = createLearnMode({ recorder, platform: 'linux', dataDir: tmp(), fetchImpl, getAuth: () => ({}), log: () => {} });
  await noAuth.start({}); await noAuth.stop();
  for (let i = 0; i < 50 && noAuth.status().phase !== 'failed'; i += 1) await sleep(10);
  assert.ok(/kept on this computer/.test(noAuth.status().error), noAuth.status().error);
  pass('learn-mode with the Linux recorder: Wayland warning surfaced, screen.webm uploaded as video/webm, wording says "computer"');
}

// ── Electron eyes: capture at physical size, image ops via nativeImage ───────
async function testElectronEyes() {
  const made = [];
  const img = (w, h) => ({ isEmpty: () => false, getSize: () => ({ width: w, height: h }), toPNG: () => PNG_2x2, resize: (o) => { made.push(['resize', o]); return img(o.width, o.height); }, crop: (r) => { made.push(['crop', r]); return img(r.width, r.height); } });
  const eyes = createElectronEyes({
    desktopCapturer: { getSources: async (o) => { made.push(['sources', o]); return [{ thumbnail: img(o.thumbnailSize.width, o.thumbnailSize.height) }]; } },
    screen: { getPrimaryDisplay: () => ({ size: { width: 1280, height: 720 }, scaleFactor: 2 }) },
    nativeImage: { createFromBuffer: () => img(2560, 1440) },
  });
  const c = await eyes.capture({});
  assert.deepStrictEqual(c.screen, { width: 2560, height: 1440 });
  assert.deepStrictEqual(made[0][1].thumbnailSize, { width: 2560, height: 1440 }, 'asks for the physical pixel size, not a preview');
  assert.ok(Buffer.isBuffer(c.buf));
  await eyes.imageOps.resize(PNG_2x2, 1568);
  assert.deepStrictEqual(made.pop(), ['resize', { width: 1568, height: 882, quality: 'good' }]);
  await eyes.imageOps.crop(PNG_2x2, { x: 1, y: 2, w: 10, h: 20 });
  assert.deepStrictEqual(made.pop(), ['crop', { x: 1, y: 2, width: 10, height: 20 }]);
  pass('Electron eyes: desktopCapturer at physical size + nativeImage resize/crop');
}

// ── browser: Linux launch args + honest errors without a browser ─────────────
async function testBrowserLinux() {
  const cfg = browser.browserConfig({ env: {}, homedir: '/home/t' });
  const args = browser.buildLinuxLaunchArgs(cfg, { env: {} });
  assert.deepStrictEqual(args, ['--remote-debugging-port=9222', '--user-data-dir=/home/t/.aanya/chrome-profile', '--no-first-run', '--no-default-browser-check', 'about:blank']);
  assert.strictEqual(browser.findLinuxBrowser({ env: {}, which: (c) => (c === 'chromium' ? '/usr/bin/chromium' : null) }), '/usr/bin/chromium');
  assert.strictEqual(browser.findLinuxBrowser({ env: { AANYA_BROWSER_APP: 'brave-browser' }, which: (c) => (c === 'brave-browser' ? '/opt/brave/brave-browser' : (c === 'chromium' ? '/usr/bin/chromium' : null)) }), '/opt/brave/brave-browser', 'the configured command wins');
  assert.strictEqual(browser.findLinuxBrowser({ env: {}, which: () => null }), null);
  const tools = browser.createBrowserTools({ spawn: fakeSpawn(() => ({})), env: {}, platform: 'linux', homedir: '/home/t', httpGet: async () => ({ status: 0, error: 'down' }), which: () => null, sleep: async () => {} });
  const e = await tools.browser_ensure({}, { timeoutS: 5 });
  assert.ok(!e.ok && /no Chromium-family browser found/.test(e.error) && /AANYA_BROWSER_APP/.test(e.error), e.error);
  const o = await tools.open_for_user({});
  assert.ok(!o.ok && /No Chrome, Edge or Chromium was found/.test(o.error), o.error);
  pass('browser (linux): direct Chrome flags, browser lookup incl. AANYA_BROWSER_APP, clear errors with nothing installed');
}

// ── updater: per-platform manifests; AppImage self-replace ───────────────────
async function testUpdaterLinux() {
  assert.strictEqual(updater.feedUrlFor('https://x/desktop/latest.json', 'linux'), 'https://x/desktop/latest-linux.json');
  assert.strictEqual(updater.feedUrlFor('https://x/desktop/latest.json', 'win32'), 'https://x/desktop/latest-win.json');
  assert.strictEqual(updater.feedUrlFor('https://x/desktop/latest.json', 'darwin'), 'https://x/desktop/latest.json');
  const lin = { version: '1.0.50', appimage_url: 'https://x/a.AppImage', sha256: 'a'.repeat(64), size_bytes: 10, released_at: '2026-10-23T00:00:00Z' };
  const v = updater.validateManifest(lin, 'linux');
  assert.ok(v.ok && v.manifest.url === 'https://x/a.AppImage' && v.manifest.appimage_url === 'https://x/a.AppImage', JSON.stringify(v));
  assert.strictEqual(updater.validateManifest(lin, 'darwin').ok, false, 'a Linux manifest is not a Mac one');
  assert.ok(updater.validateManifest({ ...lin, exe_url: 'https://x/s.exe', min_windows: '10' }, 'win32').ok);

  // install: replace the running AppImage, start the new one
  const dir = tmp();
  const appImage = path.join(dir, 'aanya.AppImage');
  fs.writeFileSync(appImage, 'OLD');
  const staged = path.join(dir, 'new.AppImage');
  fs.writeFileSync(staged, 'NEW');
  const spawned = [];
  const u = updater.createUpdater({
    isPackaged: true, currentVersion: '1.0.1', exePath: appImage, userDataDir: dir, feedUrl: 'https://x/latest.json', platform: 'linux', appImagePath: appImage,
    spawnImpl: (cmd, args, o) => { spawned.push([cmd, args, o]); return { unref() {} }; }, fetchImpl: null, log: () => {},
  });
  // reach 'ready' the way download() does for non-mac: stagedInstallerPath + phase
  u._internal.forceReady({ manifest: v.manifest });
  assert.strictEqual(u.install().ok, false, 'no staged installer → not_ready');
  // emulate a verified download: the test seam has no setter, so go through download() with a fake fetch instead
  const u2 = updater.createUpdater({
    isPackaged: true, currentVersion: '1.0.1', exePath: appImage, userDataDir: dir, feedUrl: 'https://x/latest.json', platform: 'linux', appImagePath: appImage,
    spawnImpl: (cmd, args, o) => { spawned.push([cmd, args, o]); return { unref() {} }; }, log: () => {},
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => JSON.stringify({ ...lin, sha256: require('crypto').createHash('sha256').update('NEW').digest('hex'), size_bytes: 3 }) }),
  });
  // put the "download" in place under the name download() will look for, so no network is touched
  fs.mkdirSync(path.join(dir, 'updates'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'updates', 'aanya-desktop-1.0.50-x86_64.AppImage'), 'NEW');
  await u2.check({ manual: true });
  for (let i = 0; i < 100 && u2.getState().phase !== 'ready'; i += 1) await sleep(5);
  assert.strictEqual(u2.getState().phase, 'ready', JSON.stringify(u2.getState()));
  assert.ok(/Restart to install/.test(u2.getState().message));
  assert.strictEqual(u2.applyOnQuit(), false, 'Linux installs only when asked');
  const r = u2.install({ relaunch: true });
  assert.ok(r.ok, JSON.stringify(r));
  assert.strictEqual(fs.readFileSync(appImage, 'utf8'), 'NEW', 'the AppImage was replaced in place');
  assert.ok((fs.statSync(appImage).mode & 0o111) !== 0, 'and is executable');
  assert.strictEqual(spawned[0][0], appImage);
  assert.ok(!('APPIMAGE' in spawned[0][2].env), 'the new process does not inherit the old AppImage env');
  // not running from an AppImage: say where the file is instead of failing silently
  const u3 = updater.createUpdater({ isPackaged: true, currentVersion: '1.0.1', exePath: appImage, userDataDir: tmp(), feedUrl: 'https://x/latest.json', platform: 'linux', appImagePath: null, spawnImpl: () => ({ unref() {} }), fetchImpl: null, log: () => {} });
  assert.strictEqual(u3.install().reason, 'not_ready');
  pass('updater (linux): per-platform manifest, verified AppImage → ready → in-place replace + relaunch; applyOnQuit off');
}

(async () => {
  try {
    testChildEnv();
    testX11Parsers();
    testCapabilities();
    await testMediaTools();
    await testCliCapture();
    await testDesktopControl();
    await testEventLog();
    await testElectronRecorder();
    await testLearnModeWithRecorderObject();
    await testElectronEyes();
    await testBrowserLinux();
    await testUpdaterLinux();
    console.log(`\n${passed} tests passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
