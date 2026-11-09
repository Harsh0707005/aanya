'use strict';

/**
 * Hermetic tests for the Mac-side device tools:
 *   desktop/lib/device-media.js    screen_capture, view_image, image_locate, browser_read_file
 *   desktop/lib/device-browser.js  browser_ensure, browser_mcp, browser_cookies
 *   desktop/lib/device-link.js     capability list + dispatcher gate
 *
 * Plain node + assert. spawn / network / WebSocket are all injected fakes:
 * nothing here captures the real screen, launches Chrome, posts a
 * notification or touches ~/.aanya. File work happens in temp dirs.
 *
 * Run: node scripts/test-device-tools.js   (or `npm run test:device-tools`)
 */

const assert = require('assert');
const { EventEmitter } = require('events');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const zlib = require('zlib');

const media = require('../lib/device-media');
const browser = require('../lib/device-browser');
const link = require('../lib/device-link');
const httpTools = require('../lib/device-http');
const localTools = require('../lib/device-local');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

// ── Fixtures ─────────────────────────────────────────────────────

const CRC_TABLE = (() => {
  const t = [];
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();
function crc32(buf) {
  let r = 0xffffffff;
  for (const x of buf) r = CRC_TABLE[(r ^ x) & 255] ^ (r >>> 8);
  return (r ^ 0xffffffff) >>> 0;
}
function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type), data]);
  const c = Buffer.alloc(4);
  c.writeUInt32BE(crc32(td));
  return Buffer.concat([len, td, c]);
}
/** A real PNG. random=true → incompressible (a big file from few pixels). */
function makePng(w, h, { random = false } = {}) {
  const rowLen = 1 + w * 3;
  const raw = random ? crypto.randomBytes(rowLen * h) : Buffer.alloc(rowLen * h, 0x7f);
  for (let y = 0; y < h; y += 1) raw[y * rowLen] = 0; // filter byte
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0);
  ihdr.writeUInt32BE(h, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: random ? 0 : 6 })),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}
/** Just enough JPEG to carry a SOF0 header. */
function makeJpegHeader(w, h) {
  const sof = Buffer.alloc(19);
  sof[0] = 0xff; sof[1] = 0xc0; sof.writeUInt16BE(17, 2); sof[4] = 8;
  sof.writeUInt16BE(h, 5); sof.writeUInt16BE(w, 7);
  return Buffer.concat([Buffer.from([0xff, 0xd8]), sof, Buffer.from([0xff, 0xd9])]);
}

function tmpDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeEnv() {
  const home = tmpDir('aanya-test-home-');
  const tmp = tmpDir('aanya-test-tmp-');
  fs.mkdirSync(path.join(home, '.aanya', 'browser'), { recursive: true });
  return {
    home,
    tmp,
    leftovers: () => fs.readdirSync(tmp),
    cleanup() {
      fs.rmSync(home, { recursive: true, force: true });
      fs.rmSync(tmp, { recursive: true, force: true });
    },
  };
}

/** One-shot fake child (screencapture / sips / ffmpeg / osascript / open / pkill). */
function fakeSpawn(handler) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    calls.push({ cmd, args: [...args], options });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.stdin = { write() {}, end() {} };
    child.kill = () => {};
    child.unref = () => {};
    child.pid = 4242;
    Promise.resolve().then(async () => {
      let r;
      try {
        r = (await handler(cmd, [...args], options)) || {};
      } catch (err) {
        child.emit('error', err);
        return;
      }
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

/** sips behaviour shared by the tests: -Z resize, convert, crop. */
function sipsFake(state = {}) {
  return (args) => {
    if (state.fail) return { code: 1, stderr: 'Error: sips refused' };
    if (args[0] === '-Z') {
      const edge = Number(args[1]);
      const file = args[2];
      const cur = media.sniffImage(fs.readFileSync(file));
      const scale = Math.min(1, edge / Math.max(cur.width, cur.height));
      fs.writeFileSync(file, makePng(Math.max(1, Math.round(cur.width * scale)), Math.max(1, Math.round(cur.height * scale))));
      return { code: 0 };
    }
    if (args[0] === '-s' && args[1] === 'format') {
      fs.writeFileSync(args[args.indexOf('--out') + 1], makePng(20, 10));
      return { code: 0 };
    }
    if (args[0] === '--cropOffset') {
      const h = Number(args[4]);
      const w = Number(args[5]);
      state.cropArgs = args;
      fs.writeFileSync(args[args.indexOf('--out') + 1], makePng(w, h));
      return { code: 0 };
    }
    return { code: 1, stderr: 'unexpected sips call' };
  };
}

function mediaTools(env, handler, extra = {}) {
  const spawn = fakeSpawn(handler);
  const tools = media.createMediaTools({
    spawn,
    platform: 'darwin',
    hostname: 'TestMac',
    homedir: env.home,
    tmpdir: env.tmp,
    env: { PATH: '/usr/bin' },
    now: () => new Date('2026-09-24T10:00:00.000Z'),
    ...extra,
  });
  return { tools, spawn };
}

function b64Total(payload) {
  return payload.images.reduce((n, im) => n + im.data.length, 0);
}

// ── 1. Pure helpers ──────────────────────────────────────────────

function testCapabilities() {
  const { CAPABILITIES } = link;
  for (const c of [
    'run_shell', 'terminal', 'mac_notification', 'screen_capture', 'view_image',
    'image_locate', 'browser_vision', 'desktop_control', 'family:browser',
    'family:coding', 'fetch_file', 'save_file',
  ]) {
    assert.ok(CAPABILITIES.includes(c), `advertises ${c}`);
  }
  assert.strictEqual(CAPABILITIES.length, 12, 'the base set incl. family:browser + family:coding + file transfer');
  const hello = link.buildHelloFrame({ deviceId: 'd1', name: 'M', platform: 'darwin' });
  assert.deepStrictEqual(hello.capabilities, [...CAPABILITIES]);
  pass('capabilities: base set incl. family:browser + family:coding, in hello');
}

function testGate() {
  const { isToolSupported, CAPABILITIES } = link;
  for (const t of ['browser_mcp', 'browser_ensure', 'browser_cookies', 'browser_read_file']) {
    assert.ok(isToolSupported(t, CAPABILITIES), `${t} carried by family:browser`);
  }
  for (const t of ['run_shell', 'terminal', 'mac_notification', 'screen_capture', 'view_image', 'image_locate']) {
    assert.ok(isToolSupported(t, CAPABILITIES), `${t} accepted`);
  }
  // coding agents carried by family:coding; not without it
  for (const t of ['cursor_agent', 'claude_code']) {
    assert.ok(isToolSupported(t, CAPABILITIES), `${t} carried by family:coding`);
    assert.ok(!isToolSupported(t, CAPABILITIES.filter((c) => c !== 'family:coding')), `${t} needs family:coding`);
  }
  // advertised strings that are NOT wire tools, and unknown names: rejected
  for (const t of ['desktop_control', 'browser_vision', 'family:browser', 'browser_navigate',
    'read_file', 'rm_rf', '', undefined]) {
    assert.ok(!isToolSupported(t, CAPABILITIES), `${String(t)} rejected`);
  }
  // without the family capability the browser tools are not carried
  const noFamily = CAPABILITIES.filter((c) => c !== 'family:browser');
  assert.ok(!isToolSupported('browser_mcp', noFamily));
  assert.ok(!isToolSupported('browser_ensure', noFamily));
  // browser_read_file is also carried by browser_vision alone
  assert.ok(isToolSupported('browser_read_file', ['browser_vision']));
  assert.ok(!isToolSupported('browser_mcp', ['browser_vision']));
  pass('gate: family:browser carries browser tools; unknown / advertised-only names rejected');
}

function testRegionAndSeconds() {
  assert.deepStrictEqual(media.parseRegion([10, 20, 110, 70], 200, 100), { box: [10, 20, 110, 70] });
  assert.deepStrictEqual(media.parseRegion([0.25, 0.5, 0.75, 1], 200, 100), { box: [50, 50, 150, 100] });
  // clamped to the image, reversed corners normalised
  assert.deepStrictEqual(media.parseRegion([150, 90, -20, 10], 200, 100), { box: [0, 10, 150, 90] });
  assert.deepStrictEqual(media.parseRegion([0, 0, 500, 500], 200, 100), { box: [0, 0, 200, 100] });
  for (const bad of [null, [1, 2, 3], 'x', [0, 0, 'a', 5], [10, 10, 12, 12], [300, 300, 400, 400]]) {
    const r = media.parseRegion(bad, 200, 100);
    assert.ok(r.error && r.error.startsWith('error:'), `bad region ${JSON.stringify(bad)}`);
  }
  assert.deepStrictEqual(media.parseAtSeconds(undefined), { times: null });
  assert.deepStrictEqual(media.parseAtSeconds(3.5), { times: [3.5] });
  assert.deepStrictEqual(media.parseAtSeconds([1, '2', 3]), { times: [1, 2, 3] });
  assert.strictEqual(media.parseAtSeconds([0, 1, 2, 3, 4, 5, 6, 7, 8]).error, 'error: at most 8 frames per call');
  for (const bad of [[], -1, 'abc', [1, NaN], true]) {
    assert.ok(media.parseAtSeconds(bad).error, `bad at_seconds ${JSON.stringify(bad)}`);
  }
  pass('arg parsing: region (pixels/fractions/clamp/reject) and at_seconds (number/list/cap)');
}

function testSniffAndContext() {
  const png = media.sniffImage(makePng(30, 20));
  assert.deepStrictEqual([png.kind, png.mime, png.width, png.height], ['png', 'image/png', 30, 20]);
  const jpg = media.sniffImage(makeJpegHeader(640, 480));
  assert.deepStrictEqual([jpg.kind, jpg.mime, jpg.width, jpg.height], ['jpeg', 'image/jpeg', 640, 480]);
  assert.strictEqual(media.sniffImage(Buffer.from('hello world, not an image at all')).kind, 'other');
  assert.strictEqual(media.b64Len(3), 4);
  assert.strictEqual(media.b64Len(4), 8);
  assert.strictEqual(
    media.formatContext({ app: 'Google Chrome', url: 'https://x.io/a', title: 'X' }),
    'Frontmost app: Google Chrome; Page URL: https://x.io/a; Window/tab title: X',
  );
  assert.strictEqual(media.formatContext({ app: 'Finder' }), 'Frontmost app: Finder');
  assert.strictEqual(media.formatContext({}), "(couldn't determine the frontmost app)");
  pass('sniffImage (png/jpeg dims), b64Len, formatContext shape');
}

function testCookieRule() {
  const m = browser.cookieDomainMatches;
  assert.ok(m('www.linkedin.com', '.linkedin.com'));
  assert.ok(m('www.linkedin.com', 'www.linkedin.com'));
  assert.ok(m('linkedin.com', 'linkedin.com'));
  assert.ok(!m('notlinkedin.com', 'linkedin.com'), 'suffix must be on a label boundary');
  assert.ok(!m('linkedin.com', 'www.linkedin.com'), 'parent host does not get a child-domain cookie');
  assert.ok(!m('evil.com', ''));
  const picked = browser.pickCookies('https://www.linkedin.com/feed', [
    { name: 'li_at', value: 'SECRET1', domain: '.linkedin.com' },
    { name: 'JSESSIONID', value: '"ajax:1"', domain: '.www.linkedin.com' },
    { name: 'other', value: 'nope', domain: '.example.com' },
  ]);
  assert.deepStrictEqual(picked, { li_at: 'SECRET1', JSESSIONID: '"ajax:1"' });
  assert.strictEqual(browser.normalizeHost('HTTPS://Www.X.io:8443/p?q'), 'www.x.io');
  assert.strictEqual(browser.normalizeHost('a.b.c/path'), 'a.b.c');
  pass('cookie domain-matching rule + host normalisation');
}

function testBrowserPure() {
  const cfg = browser.browserConfig({ env: {}, homedir: '/Users/t' });
  assert.deepStrictEqual(
    [cfg.app, cfg.profileDir, cfg.cdp, cfg.port, cfg.outputDir],
    ['Google Chrome', '/Users/t/.aanya/chrome-profile', 'http://127.0.0.1:9222', 9222, '/Users/t/.aanya/browser'],
  );
  const cfg2 = browser.browserConfig({
    env: { AANYA_BROWSER_APP: 'Brave Browser', AANYA_BROWSER_PROFILE: '~/p', AANYA_BROWSER_CDP: 'http://127.0.0.1:9333/' },
    homedir: '/Users/t',
  });
  assert.deepStrictEqual([cfg2.app, cfg2.profileDir, cfg2.cdp, cfg2.port], ['Brave Browser', '/Users/t/p', 'http://127.0.0.1:9333', 9333]);
  assert.deepStrictEqual(browser.buildLaunchArgs(cfg), [
    '-g', '-na', 'Google Chrome', '--args', '--remote-debugging-port=9222',
    '--user-data-dir=/Users/t/.aanya/chrome-profile', '--no-first-run',
    '--no-default-browser-check', 'about:blank',
  ]);
  assert.deepStrictEqual(browser.buildKillArgs(cfg), ['-f', '--', '--user-data-dir=/Users/t/.aanya/chrome-profile']);
  assert.deepStrictEqual(browser.buildMcpArgs(cfg), [
    '-y', '@playwright/mcp@0.0.79', '--cdp-endpoint', 'http://127.0.0.1:9222',
    '--image-responses', 'omit', '--output-dir', '/Users/t/.aanya/browser',
    '--timeout-action', '15000', '--timeout-navigation', '45000',
  ]);
  assert.deepStrictEqual(
    browser.formatMcpResult({ content: [{ type: 'text', text: 'a' }, { type: 'image', data: 'zzz' }, { type: 'text', text: 'b' }], isError: true }),
    { text: 'a\n[image omitted]\nb', is_error: true },
  );
  const big = browser.formatMcpResult({ content: [{ type: 'text', text: 'x'.repeat(browser.MAX_TEXT_CHARS + 50) }] });
  assert.ok(big.text.length < browser.MAX_TEXT_CHARS + 100 && big.text.includes('[truncated 50 chars]'));
  assert.strictEqual(browser.checkMcpToolName('browser_snapshot'), null);
  for (const bad of ['browser_run_code_unsafe', 'run_shell', 'browser_', '../browser_x', undefined, 'Browser_x']) {
    assert.ok(browser.checkMcpToolName(bad), `refuse ${String(bad)}`);
  }
  pass('browser pure parts: config/env, launch+kill+mcp argv, result formatting, tool-name allowlist');
}

// ── 2. media handlers ────────────────────────────────────────────

async function testScreenCaptureFull() {
  const env = makeEnv();
  try {
    const sips = sipsFake();
    const { tools, spawn } = mediaTools(env, (cmd, args) => {
      if (cmd === 'screencapture') {
        fs.writeFileSync(args[args.length - 1], makePng(2940, 1912));
        return { code: 0 };
      }
      if (cmd === 'sips') return sips(args);
      if (cmd === 'osascript') {
        const script = args[1];
        if (script.includes('System Events" to get name')) return { stdout: 'Google Chrome\n' };
        if (script.includes('URL of active tab')) return { stdout: 'https://example.com/x\n' };
        if (script.includes('title of active tab')) return { stdout: 'Example\n' };
      }
      return { code: 1 };
    });
    const r = await tools.screen_capture({}, { timeoutS: 60 });
    assert.strictEqual(r.ok, true, JSON.stringify(r).slice(0, 200));
    const p = r.payload;
    assert.strictEqual(p.images.length, 1);
    const im = p.images[0];
    assert.strictEqual(im.mime, 'image/png');
    assert.strictEqual(im.label, 'full-screen');
    assert.ok(Math.max(im.width, im.height) <= 1568, `downscaled to <=1568 (got ${im.width}x${im.height})`);
    assert.strictEqual(im.width, Math.round(2940 * 1568 / 2940));
    const bytes = Buffer.from(im.data, 'base64');
    assert.deepStrictEqual([media.sniffImage(bytes).width, media.sniffImage(bytes).height], [im.width, im.height]);
    assert.ok(!im.data.startsWith('data:'));
    assert.strictEqual(p.meta.host, 'TestMac');
    assert.strictEqual(p.meta.platform, 'darwin');
    assert.strictEqual(p.meta.captured_at, '2026-09-24T10:00:00.000Z');
    assert.strictEqual(p.meta.downscaled, true);
    assert.strictEqual(
      p.meta.context,
      'Frontmost app: Google Chrome; Page URL: https://example.com/x; Window/tab title: Example',
    );
    const sc = spawn.calls.find((c) => c.cmd === 'screencapture');
    assert.deepStrictEqual(sc.args.slice(0, 3), ['-x', '-t', 'png']);
    assert.ok(!sc.args.includes('-p'), '-p would make screencapture ignore the output file');
    assert.ok(!sc.args.includes('-i'));
    assert.deepStrictEqual(env.leftovers(), [], 'temp files cleaned up');
    pass('screen_capture full: one png <=1568px, real dims, meta+context, temp file removed');
  } finally {
    env.cleanup();
  }
}

async function testScreenCaptureRegionAndErrors() {
  const env = makeEnv();
  try {
    // region: interactive flag + dismissed → exact cancelled string
    let { tools, spawn } = mediaTools(env, () => ({ code: 0 }));
    let r = await tools.screen_capture({ region: 'region' }, {});
    assert.deepStrictEqual(r, { ok: false, error: 'cancelled: no region was selected (screen capture was dismissed).' });
    assert.deepStrictEqual(spawn.calls[0].args.slice(0, 4), ['-i', '-x', '-t', 'png']);
    assert.deepStrictEqual(env.leftovers(), []);

    // region: selection made
    ({ tools } = mediaTools(env, (cmd, args) => {
      if (cmd === 'screencapture') fs.writeFileSync(args[args.length - 1], makePng(300, 200));
      return { code: 0 };
    }));
    r = await tools.screen_capture({ region: 'region' }, {});
    assert.strictEqual(r.ok, true);
    assert.strictEqual(r.payload.images[0].label, 'selected-region');
    assert.strictEqual(r.payload.images[0].width, 300);
    assert.strictEqual(r.payload.meta.downscaled, false);
    assert.strictEqual(r.payload.meta.context, "(couldn't determine the frontmost app)", 'context lookup failure never fails the capture');

    // permission denied
    for (const stderr of ['screencapture: not authorized to capture', 'could not create image from display']) {
      ({ tools } = mediaTools(env, () => ({ code: 1, stderr })));
      r = await tools.screen_capture({}, {});
      assert.strictEqual(r.ok, false);
      assert.ok(r.error.startsWith("error: couldn't capture the screen — macOS needs Screen Recording permission."));
      assert.ok(r.error.includes('System Settings > Privacy & Security > Screen Recording'));
    }

    // macOS says Screen Recording is off: refused up front — screencapture
    // never runs (on recent macOS it would return just the wallpaper).
    for (const status of ['denied', 'restricted']) {
      ({ tools } = mediaTools(env, () => { throw new Error('must not spawn'); }, { screenAccessStatus: () => status }));
      r = await tools.screen_capture({}, {});
      assert.strictEqual(r.ok, false);
      assert.ok(r.error.includes('The user must allow Screen Recording for aanya'));
      assert.ok(r.error.includes('System Settings > Privacy & Security > Screen Recording'));
    }

    // non-mac degrades to a loud error, never a throw
    ({ tools } = mediaTools(env, () => { throw new Error('must not spawn'); }, { platform: 'linux' }));
    r = await tools.screen_capture({}, {});
    assert.strictEqual(r.ok, false);
    assert.ok(r.error.startsWith('error:') && r.error.includes('macOS'));

    // screencapture missing entirely
    ({ tools } = mediaTools(env, () => ({ enoent: true })));
    r = await tools.screen_capture({}, {});
    assert.ok(r.ok === false && r.error.startsWith('error:'));
    pass('screen_capture: region flags, cancelled string, permission error, non-mac, missing binary');
  } finally {
    env.cleanup();
  }
}

async function testViewImageBasics() {
  const env = makeEnv();
  try {
    const { tools } = mediaTools(env, () => ({ code: 1 }));
    let r = await tools.view_image({ path: path.join(env.home, 'nope.png') });
    assert.deepStrictEqual(r, { ok: false, error: `error: no such file: ${path.join(env.home, 'nope.png')}` });
    r = await tools.view_image({});
    assert.ok(!r.ok && r.error.startsWith('error:'));
    r = await tools.view_image({ path: env.home });
    assert.ok(!r.ok && r.error.startsWith('error: not a file'));

    const png = path.join(env.home, 'pic.png');
    fs.writeFileSync(png, makePng(64, 32));
    const before = fs.readFileSync(png);
    r = await tools.view_image({ path: png, question: 'what?' });
    assert.strictEqual(r.ok, true);
    const im = r.payload.images[0];
    assert.deepStrictEqual([im.mime, im.label, im.width, im.height, im.path], ['image/png', 'pic.png', 64, 32, png]);
    assert.strictEqual(r.payload.meta.downscaled, false);
    assert.ok(r.payload.meta.context.includes('pic.png'));
    assert.deepStrictEqual(fs.readFileSync(png), before, 'the original file is never modified');

    // ~ expansion
    r = await tools.view_image({ path: '~/nope.png' });
    assert.deepStrictEqual(r, { ok: false, error: `error: no such file: ${path.join(env.home, 'nope.png')}` });
    r = await tools.view_image({ path: '~/pic.png' });
    assert.strictEqual(r.ok, true, '~ resolves against the (test) home dir');
    pass('view_image: missing file / bad path errors, png round trip with path+label, original untouched, ~ expansion');
  } finally {
    env.cleanup();
  }
}

async function testViewImageConvertAndCrop() {
  const env = makeEnv();
  try {
    // non-png/jpeg (e.g. HEIC) → sips converts to PNG
    const state = {};
    const sips = sipsFake(state);
    let { tools, spawn } = mediaTools(env, (cmd, args) => (cmd === 'sips' ? sips(args) : { code: 1 }));
    const heic = path.join(env.home, 'shot.heic');
    fs.writeFileSync(heic, Buffer.from('not-really-heic-bytes-but-not-png-either'));
    let r = await tools.view_image({ path: heic });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(r.payload.images[0].mime, 'image/png');
    assert.deepStrictEqual(spawn.calls[0].args.slice(0, 3), ['-s', 'format', 'png']);

    // sips refuses → loud error, no contents leaked
    ({ tools } = mediaTools(env, (cmd) => (cmd === 'sips' ? { code: 1, stderr: 'Error: cannot decode' } : { code: 1 })));
    r = await tools.view_image({ path: heic });
    assert.strictEqual(r.ok, false);
    assert.ok(r.error.startsWith('error: could not read shot.heic as an image'));
    assert.ok(!r.error.includes('not-really-heic'));

    // region crop: pixels and fractions, sips arg order Y,X then H,W
    const png = path.join(env.home, 'big.png');
    fs.writeFileSync(png, makePng(200, 100));
    const cropState = {};
    ({ tools, spawn } = mediaTools(env, (cmd, args) => (cmd === 'sips' ? sipsFake(cropState)(args) : { code: 1 })));
    r = await tools.view_image({ path: png, region: [100, 50, 140, 80] });
    assert.strictEqual(r.ok, true);
    assert.deepStrictEqual(cropState.cropArgs.slice(0, 6), ['--cropOffset', '50', '100', '--cropToHeightWidth', '30', '40']);
    const im = r.payload.images[0];
    assert.strictEqual(im.label, 'crop 100,50-140,80');
    assert.deepStrictEqual([im.width, im.height], [40, 30]);
    assert.strictEqual(im.path, png);
    r = await tools.view_image({ path: png, region: [0.5, 0.5, 1, 1] });
    assert.deepStrictEqual(cropState.cropArgs.slice(0, 6), ['--cropOffset', '50', '100', '--cropToHeightWidth', '50', '100']);
    assert.strictEqual(r.payload.images[0].label, 'crop 100,50-200,100');

    // bad region → error; sips can't crop → full image + note
    r = await tools.view_image({ path: png, region: [1, 2, 3] });
    assert.ok(!r.ok && r.error.startsWith('error:'));
    ({ tools } = mediaTools(env, (cmd, args) => (cmd === 'sips' && args[0] === '--cropOffset' ? { code: 1, stderr: 'no' } : { code: 1 })));
    r = await tools.view_image({ path: png, region: [10, 10, 100, 90] });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(r.payload.text, 'note: could not crop on this Mac; showing the full image');
    assert.deepStrictEqual([r.payload.images[0].width, r.payload.images[0].height], [200, 100]);
    assert.deepStrictEqual(env.leftovers(), []);
    pass('view_image: convert-to-png, sips crop arg order (Y,X then H,W), fractions, crop fallback note');
  } finally {
    env.cleanup();
  }
}

async function testViewImageVideo() {
  const env = makeEnv();
  try {
    const video = path.join(env.home, 'clip.mp4');
    fs.writeFileSync(video, Buffer.from('fake video'));

    // ffmpeg missing
    let { tools } = mediaTools(env, () => ({ enoent: true }));
    let r = await tools.view_image({ path: video, at_seconds: 3 });
    assert.deepStrictEqual(r, { ok: false, error: 'error: ffmpeg is not installed on this Mac, cannot extract video frames' });

    // >8 frames
    r = await tools.view_image({ path: video, at_seconds: [0, 1, 2, 3, 4, 5, 6, 7, 8] });
    assert.deepStrictEqual(r, { ok: false, error: 'error: at most 8 frames per call' });

    // frames: argv shape + one image per timestamp + label + text list
    let spawn;
    ({ tools, spawn } = mediaTools(env, (cmd, args) => {
      if (cmd === 'ffmpeg') {
        fs.writeFileSync(args[args.length - 1], makePng(160, 90));
        return { code: 0 };
      }
      return { code: 1 };
    }));
    r = await tools.view_image({ path: video, at_seconds: [1, 2.5] });
    assert.strictEqual(r.ok, true);
    assert.deepStrictEqual(r.payload.images.map((i) => i.label), ['frame at 1s', 'frame at 2.5s']);
    assert.ok(r.payload.text.includes('frame at 1s') && r.payload.text.includes('frame at 2.5s'));
    const f0 = spawn.calls[0];
    assert.strictEqual(f0.cmd, 'ffmpeg');
    assert.deepStrictEqual(f0.args.slice(0, 6), ['-loglevel', 'error', '-ss', '1', '-i', video]);
    assert.deepStrictEqual(f0.args.slice(6, 9), ['-frames:v', '1', '-y']);

    // a video with no at_seconds defaults to the first frame
    r = await tools.view_image({ path: video });
    assert.strictEqual(r.payload.images.length, 1);
    assert.strictEqual(r.payload.images[0].label, 'frame at 0s');

    // region on a video is refused loudly, not silently ignored
    r = await tools.view_image({ path: video, at_seconds: 1, region: [0, 0, 1, 1] });
    assert.ok(!r.ok && r.error.includes('region'));

    // frame past the end → error naming it
    ({ tools } = mediaTools(env, () => ({ code: 0 })));
    r = await tools.view_image({ path: video, at_seconds: 999 });
    assert.ok(!r.ok && r.error.startsWith('error: no frames could be extracted'));
    pass('view_image video: ffmpeg argv, per-timestamp images, ffmpeg-missing, 8-frame cap, default frame');
  } finally {
    env.cleanup();
  }
}

async function testSizeCap() {
  const env = makeEnv();
  try {
    // ~6.3MB incompressible png → ~8.4M base64: over the cap → downscaled
    const bigPng = path.join(env.home, 'huge.png');
    fs.writeFileSync(bigPng, makePng(1500, 1400, { random: true }));
    assert.ok(media.b64Len(fs.statSync(bigPng).size) > media.MAX_B64_CHARS, 'fixture is genuinely over the cap');

    const sips = sipsFake();
    const edges = [];
    let { tools } = mediaTools(env, (cmd, args) => {
      if (cmd === 'sips') {
        if (args[0] === '-Z') edges.push(Number(args[1]));
        return sips(args);
      }
      return { code: 1 };
    });
    let r = await tools.image_locate({ path: bigPng });
    assert.strictEqual(r.ok, true);
    assert.ok(b64Total(r.payload) < media.MAX_B64_CHARS);
    assert.strictEqual(r.payload.meta.downscaled, true);
    assert.strictEqual(edges[0], 2048 > 1500 ? 1024 : 2048, 'ladder skips steps that cannot reduce pixels');
    assert.ok(r.payload.images[0].width < 1500);

    // an image already under the cap is returned FULL RESOLUTION by image_locate
    const okPng = path.join(env.home, 'fine.png');
    fs.writeFileSync(okPng, makePng(3000, 2000));
    edges.length = 0;
    r = await tools.image_locate({ path: okPng });
    assert.deepStrictEqual([r.payload.images[0].width, r.payload.images[0].height], [3000, 2000]);
    assert.strictEqual(r.payload.meta.downscaled, false);
    assert.deepStrictEqual(edges, [], 'no downscale below the cap');
    assert.ok(r.payload.meta.context.includes('fine.png') && r.payload.meta.context.includes('3000x2000'));

    // cannot shrink → refuse, never return an oversize payload
    ({ tools } = mediaTools(env, (cmd) => (cmd === 'sips' ? { code: 1, stderr: 'nope' } : { code: 1 })));
    r = await tools.image_locate({ path: bigPng });
    assert.strictEqual(r.ok, false);
    assert.ok(r.error.startsWith('error:'));

    // several frames share ONE 8M budget
    const video = path.join(env.home, 'v.mov');
    fs.writeFileSync(video, Buffer.from('v'));
    ({ tools } = mediaTools(env, (cmd, args) => {
      if (cmd === 'ffmpeg') {
        fs.writeFileSync(args[args.length - 1], makePng(1300, 1300, { random: true }));
        return { code: 0 };
      }
      if (cmd === 'sips') return sips(args);
      return { code: 1 };
    }));
    r = await tools.view_image({ path: video, at_seconds: [1, 2] });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(r.payload.images.length, 2);
    assert.ok(b64Total(r.payload) < media.MAX_B64_CHARS, `total ${b64Total(r.payload)}`);
    assert.strictEqual(r.payload.meta.downscaled, true);
    pass('size cap: 8M base64 across the whole payload, downscale ladder, full-res when it fits, refuse when it cannot');
  } finally {
    env.cleanup();
  }
}

async function testImageLocateBasics() {
  const env = makeEnv();
  try {
    const { tools } = mediaTools(env, () => ({ code: 1 }));
    let r = await tools.image_locate({ path: path.join(env.home, 'missing.png') });
    assert.ok(!r.ok && r.error.startsWith('error: no such file:'));
    const vid = path.join(env.home, 'a.mp4');
    fs.writeFileSync(vid, 'x');
    r = await tools.image_locate({ path: vid });
    assert.ok(!r.ok && r.error.includes('video'));
    // region is not applied
    const png = path.join(env.home, 'p.png');
    fs.writeFileSync(png, makePng(50, 40));
    r = await tools.image_locate({ path: png, region: [0, 0, 0.1, 0.1] });
    assert.deepStrictEqual([r.payload.images[0].width, r.payload.images[0].height], [50, 40]);
    pass('image_locate: missing/video errors, region ignored, full image');
  } finally {
    env.cleanup();
  }
}

async function testBrowserReadFile() {
  const env = makeEnv();
  try {
    const { tools } = mediaTools(env, () => ({ code: 1 }));
    const dir = path.join(env.home, '.aanya', 'browser');
    fs.writeFileSync(path.join(dir, 'shot.png'), makePng(80, 60));

    // bare filename and absolute path both work
    let r = await tools.browser_read_file({ filename: 'shot.png' });
    assert.strictEqual(r.ok, true);
    assert.deepStrictEqual([r.payload.images[0].label, r.payload.images[0].width], ['shot.png', 80]);
    r = await tools.browser_read_file({ filename: path.join(dir, 'shot.png') });
    assert.strictEqual(r.ok, true);

    // the path guard
    const outside = { ok: false, error: 'error: path outside ~/.aanya/browser' };
    assert.deepStrictEqual(await tools.browser_read_file({ filename: '/etc/passwd' }), outside);
    assert.deepStrictEqual(await tools.browser_read_file({ filename: '../../secret.png' }), outside);
    assert.deepStrictEqual(await tools.browser_read_file({ filename: path.join(dir, '..', 'chrome-profile', 'x') }), outside);
    assert.deepStrictEqual(await tools.browser_read_file({ filename: path.join(env.home, '.aanya', 'browserx', 'a.png') }), outside);
    assert.deepStrictEqual(await tools.browser_read_file({ filename: '~/.ssh/id_rsa' }), outside);

    // a symlink inside the directory must not smuggle a read out
    const secret = path.join(env.home, 'secret.png');
    fs.writeFileSync(secret, makePng(8, 8));
    fs.symlinkSync(secret, path.join(dir, 'link.png'));
    assert.deepStrictEqual(await tools.browser_read_file({ filename: 'link.png' }), outside);

    // missing / not an image / empty arg
    r = await tools.browser_read_file({ filename: 'gone.png' });
    assert.deepStrictEqual(r, { ok: false, error: `error: no such file: ${path.join(dir, 'gone.png')}` });
    fs.writeFileSync(path.join(dir, 'page.yml'), '- heading "secret contents"');
    r = await tools.browser_read_file({ filename: 'page.yml' });
    assert.ok(!r.ok && r.error === 'error: not an image file: page.yml');
    assert.ok(!r.error.includes('secret contents'));
    r = await tools.browser_read_file({});
    assert.ok(!r.ok && r.error.startsWith('error:'));
    pass('browser_read_file: confined to ~/.aanya/browser (abs, .., prefix-sibling, symlink, ~), missing/non-image errors');
  } finally {
    env.cleanup();
  }
}

// ── 3. browser handlers ──────────────────────────────────────────

/**
 * Fake `npx @playwright/mcp` process speaking newline-delimited JSON-RPC.
 * Splits every reply across two data events to exercise line buffering.
 */
function fakeMcpSpawn(state = {}) {
  state.spawns = [];
  state.received = [];
  const spawn = (cmd, args, options) => {
    state.spawns.push({ cmd, args: [...args], options });
    if (state.enoent) {
      const child = new EventEmitter();
      child.stdout = new EventEmitter();
      child.stderr = new EventEmitter();
      child.stdin = { write() {}, end() {} };
      child.kill = () => {};
      setImmediate(() => {
        const e = new Error('spawn npx ENOENT');
        e.code = 'ENOENT';
        child.emit('error', e);
      });
      return child;
    }
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.killed = false;
    child.kill = () => { child.killed = true; setImmediate(() => child.emit('close', null)); };
    const reply = (obj) => {
      const line = `${JSON.stringify(obj)}\n`;
      const mid = Math.floor(line.length / 2);
      setImmediate(() => {
        child.stdout.emit('data', line.slice(0, mid));
        child.stdout.emit('data', line.slice(mid));
      });
    };
    child.stdin = {
      write(text) {
        for (const line of String(text).split('\n').filter(Boolean)) {
          const msg = JSON.parse(line);
          state.received.push(msg);
          if (msg.method === 'initialize') {
            reply({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', capabilities: {}, serverInfo: { name: 'fake' } } });
          } else if (msg.method === 'tools/list') {
            reply({ jsonrpc: '2.0', id: msg.id, result: { tools: [{ name: 'browser_snapshot' }] } });
          } else if (msg.method === 'tools/call') {
            if (state.dieOnCall) {
              state.dieOnCall = false;
              setImmediate(() => { child.stderr.emit('data', 'boom stack'); child.emit('close', 1); });
            } else if (state.hang) {
              // never reply
            } else if (state.rpcError) {
              reply({ jsonrpc: '2.0', id: msg.id, error: { code: -32602, message: 'invalid arguments: target is required' } });
            } else {
              reply({ jsonrpc: '2.0', id: msg.id, result: {
                content: [{ type: 'text', text: `did ${msg.params.name}` }],
                isError: Boolean(state.isError),
              } });
            }
          }
        }
      },
      end() {},
    };
    return child;
  };
  return spawn;
}

function browserTools(env, { mcp = {}, spawnFor, httpGet, ...rest } = {}) {
  const mcpSpawn = fakeMcpSpawn(mcp);
  const cmds = [];
  const spawn = (cmd, args, options) => {
    if (cmd === 'npx') return mcpSpawn(cmd, args, options);
    cmds.push({ cmd, args: [...args], options });
    return fakeSpawn((c, a) => (spawnFor ? spawnFor(c, a) : { code: 0 }))(cmd, args, options);
  };
  const tools = browser.createBrowserTools({
    spawn,
    env: { PATH: '/usr/bin' },
    homedir: env.home,
    platform: 'darwin',
    httpGet: httpGet || (async () => ({ status: 200, body: '{"webSocketDebuggerUrl":"ws://x/y"}' })),
    sleep: async () => {},
    version: '9.9.9',
    ...rest,
  });
  return { tools, mcp, cmds };
}

async function testBrowserBridgeRunsBundledOnElectronNode() {
  // A Mac without Node.js must still get the browser tools: the bridge ships in
  // the app and runs on Electron's own Node, with no `npx -y <package>` prefix.
  assert.strictEqual(browser.bundledBridge({ electron: undefined }), null, 'plain node keeps npx');
  const real = browser.bundledBridge({ execPath: '/fake/Electron', electron: '37.0.0' });
  assert.ok(real && real.command === '/fake/Electron', 'bundled bridge found in node_modules');
  assert.ok(real.prefix[0].endsWith(path.join('@playwright', 'mcp', 'cli.js')));
  assert.deepStrictEqual(real.env, { ELECTRON_RUN_AS_NODE: '1' });

  const env = makeEnv();
  try {
    const mcp = {};
    const mcpSpawn = fakeMcpSpawn(mcp);
    const tools = browser.createBrowserTools({
      spawn: (cmd, args, options) => mcpSpawn(cmd, args, options),
      env: { PATH: '/usr/bin' },
      homedir: env.home,
      platform: 'darwin',
      httpGet: async () => ({ status: 200, body: '{"webSocketDebuggerUrl":"ws://x/y"}' }),
      sleep: async () => {},
      version: '9.9.9',
      bundled: { command: '/fake/Electron', prefix: ['/app/cli.js'], env: { ELECTRON_RUN_AS_NODE: '1' } },
    });
    const r = await tools.browser_mcp({ name: 'browser_navigate', arguments: { url: 'https://example.com' } }, { timeoutS: 30 });
    assert.strictEqual(r.ok, true);
    const sp = mcp.spawns[0];
    assert.strictEqual(sp.cmd, '/fake/Electron');
    assert.deepStrictEqual(sp.args, ['/app/cli.js', ...browser.buildMcpArgs(tools._config).slice(2)]);
    assert.ok(!sp.args.includes('-y'), 'no npx install step');
    assert.strictEqual(sp.options.env.ELECTRON_RUN_AS_NODE, '1');
  } finally {
    env.cleanup();
  }
  console.log('PASS  browser bridge runs bundled on Electron Node');
}

async function testBrowserGivesFocusBack() {
  // Playwright brings Chrome forward on a new/selected tab; aanya must hand
  // focus straight back to the app the user was working in.
  const env = makeEnv();
  try {
    const mcp = {};
    const mcpSpawn = fakeMcpSpawn(mcp);
    // Frontmost pid as read before and after each call: the user's app (501),
    // then Chrome (777) after it stole focus during the tool call.
    const reads = [501, 777];
    let front = 501;
    const ran = [];
    const spawn = (cmd, args, options) => {
      if (cmd === 'npx') return mcpSpawn(cmd, args, options);
      ran.push([cmd, ...args]);
      return fakeSpawn((c, a) => {
        if (c === 'lsappinfo' && a[0] === 'front') return { code: 0, stdout: 'ASN:0x0-0x1:\n' };
        if (c === 'lsappinfo') { front = reads.length ? reads.shift() : front; return { code: 0, stdout: `"pid"=${front}\n` }; }
        if (c === 'osascript') { front = 501; return { code: 0, stdout: 'ok\n' }; }
        if (c === 'ps') {
          const pid = Number(a[a.length - 1]);
          return { code: 0, stdout: pid === 777
            ? `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=${path.join(env.home, '.aanya', 'chrome-profile')}\n`
            : '/Applications/Safari.app/Contents/MacOS/Safari\n' };
        }
        return { code: 0 };
      })(cmd, args, options);
    };
    const tools = browser.createBrowserTools({
      spawn, env: { PATH: '/usr/bin' }, homedir: env.home, platform: 'darwin',
      httpGet: async () => ({ status: 200, body: '{"webSocketDebuggerUrl":"ws://x/y"}' }),
      sleep: async () => {}, version: '9.9.9', keepFocus: true,
    });
    const r = await tools.browser_mcp({ name: 'browser_tabs', arguments: { action: 'new' } }, { timeoutS: 30 });
    assert.strictEqual(r.ok, true);
    const osa = ran.find((c) => c[0] === 'osascript');
    assert.ok(osa, 'focus was handed back');
    assert.ok(osa.join(' ').includes('runningApplicationWithProcessIdentifier(501)'), 'to the app the user was in');
    assert.strictEqual(front, 501);

    // Nothing changed hands: no activation at all.
    ran.length = 0;
    const r2 = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r2.ok, true);
    // (the fake bridge is already started, so focus stays put this time)
    assert.ok(!ran.some((c) => c[0] === 'osascript'), 'no needless activation');

    // The user switched to another app (900, not aanya's browser) while the
    // step ran: that switch is theirs and must not be undone.
    ran.length = 0;
    reads.push(501, 900);
    const r3 = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r3.ok, true);
    assert.ok(!ran.some((c) => c[0] === 'osascript'), 'a switch the user made is left alone');
  } finally {
    env.cleanup();
  }
  assert.strictEqual(browser.activatePidScript('1; rm -rf /'), null, 'pid must be an integer');
  console.log('PASS  browser hands focus back to the user\'s app');
}

async function testBrowserMcp() {
  const env = makeEnv();
  try {
    const { tools, mcp } = browserTools(env);
    let r = await tools.browser_mcp({ name: 'browser_navigate', arguments: { url: 'https://example.com' } }, { timeoutS: 30 });
    assert.deepStrictEqual(r, { ok: true, payload: { text: 'did browser_navigate', is_error: false } });

    // spawn shape + handshake
    assert.strictEqual(mcp.spawns.length, 1);
    const sp = mcp.spawns[0];
    assert.strictEqual(sp.cmd, 'npx');
    assert.deepStrictEqual(sp.args, browser.buildMcpArgs(tools._config));
    assert.strictEqual(sp.options.cwd, env.home);
    assert.ok(sp.options.env.PATH.includes('/opt/homebrew/bin'), 'GUI-launched app still finds brew node');
    assert.ok(fs.existsSync(path.join(env.home, '.aanya', 'browser')));
    const init = mcp.received.find((m) => m.method === 'initialize');
    assert.strictEqual(init.jsonrpc, '2.0');
    assert.strictEqual(init.params.protocolVersion, '2024-11-05');
    assert.deepStrictEqual(init.params.clientInfo, { name: 'aanya-desktop', version: '9.9.9' });
    assert.ok(mcp.received.some((m) => m.method === 'notifications/initialized' && m.id === undefined));
    const call = mcp.received.find((m) => m.method === 'tools/call');
    assert.deepStrictEqual(call.params, { name: 'browser_navigate', arguments: { url: 'https://example.com' } });

    // second call reuses the same child; missing arguments → {}
    r = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(mcp.spawns.length, 1);
    assert.deepStrictEqual(mcp.received.filter((m) => m.method === 'tools/call')[1].params.arguments, {});

    // guard
    for (const bad of [{ name: 'browser_run_code_unsafe' }, { name: 'run_shell' }, {}, { name: 'browser_x', arguments: [1] }]) {
      r = await tools.browser_mcp(bad, {});
      assert.ok(!r.ok && r.error.startsWith('error:'), JSON.stringify(bad));
    }
    assert.strictEqual(mcp.received.filter((m) => m.method === 'tools/call').length, 2, 'refused calls never reach the bridge');

    // tool-level error → is_error true, still ok:true
    mcp.isError = true;
    r = await tools.browser_mcp({ name: 'browser_click', arguments: { target: 'e1' } }, { timeoutS: 30 });
    assert.deepStrictEqual(r, { ok: true, payload: { text: 'did browser_click', is_error: true } });
    mcp.isError = false;

    // protocol error → ok:false
    mcp.rpcError = true;
    r = await tools.browser_mcp({ name: 'browser_click', arguments: {} }, { timeoutS: 30 });
    assert.deepStrictEqual(r, { ok: false, error: 'error: invalid arguments: target is required' });
    mcp.rpcError = false;
    tools.shutdown();
    pass('browser_mcp: spawn argv/cwd/PATH, initialize handshake, verbatim forward, reuse, guard, is_error vs protocol error');
  } finally {
    env.cleanup();
  }
}

async function testBrowserMcpFailureModes() {
  const env = makeEnv();
  try {
    // npx missing
    let { tools } = browserTools(env, { mcp: { enoent: true } });
    let r = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r.ok, false);
    assert.ok(r.error.startsWith('error:') && r.error.includes('browser tools could not start'));
    // The message steers aanya away from asking the user to install anything.
    assert.ok(r.error.includes('do not ask them to install'));
    assert.ok(!/brew install/.test(r.error));

    // the bridge dies mid-call: that call fails (never silently replayed), the NEXT call restarts it
    let mcp;
    ({ tools, mcp } = browserTools(env));
    r = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r.ok, true);
    mcp.dieOnCall = true;
    r = await tools.browser_mcp({ name: 'browser_click', arguments: { target: 'e2' } }, { timeoutS: 30 });
    assert.strictEqual(r.ok, false);
    assert.ok(r.error.includes('exited') && r.error.includes('restart'));
    assert.strictEqual(mcp.received.filter((m) => m.method === 'tools/call' && m.params.name === 'browser_click').length, 1, 'not replayed');
    r = await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(mcp.spawns.length, 2, 'restarted lazily');
    tools.shutdown();

    // a hung call times out with its own error rather than hanging the link
    ({ tools, mcp } = browserTools(env));
    await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    mcp.hang = true;
    const t0 = Date.now();
    r = await tools.browser_mcp({ name: 'browser_wait_for', arguments: { time: 60 } }, { timeoutS: 1 });
    assert.ok(!r.ok && r.error.includes('timed out'));
    assert.ok(Date.now() - t0 < 4000);
    tools.shutdown();
    pass('browser_mcp failures: npx missing, mid-call death (no replay, lazy restart), per-call timeout');
  } finally {
    env.cleanup();
  }
}

async function testBrowserEnsure() {
  const env = makeEnv();
  try {
    // already reachable: no launch, bridge comes up
    let { tools, mcp, cmds } = browserTools(env);
    let r = await tools.browser_ensure({}, { timeoutS: 60 });
    assert.strictEqual(r.ok, true);
    assert.strictEqual(
      r.payload.text,
      `connected: automation browser reachable at http://127.0.0.1:9222 (own profile at ${env.home}/.aanya/chrome-profile — logins made in that window persist).`,
    );
    assert.strictEqual(r.payload.is_error, false);
    assert.strictEqual(cmds.filter((c) => c.cmd === 'open').length, 0, 'user\'s Chrome untouched, nothing launched');
    assert.ok(mcp.received.some((m) => m.method === 'tools/list'), 'tools/list round-trip confirmed');
    tools.shutdown();

    // not reachable → launch (detached `open -na`), then poll until up
    let probes = 0;
    ({ tools, cmds } = browserTools(env, {
      httpGet: async () => {
        probes += 1;
        return probes >= 4 ? { status: 200, body: '{}' } : { error: 'ECONNREFUSED' };
      },
    }));
    r = await tools.browser_ensure({}, { timeoutS: 60 });
    assert.strictEqual(r.ok, true, JSON.stringify(r));
    const open = cmds.find((c) => c.cmd === 'open');
    assert.deepStrictEqual(open.args, browser.buildLaunchArgs(tools._config));
    assert.strictEqual(open.options.detached, true);
    assert.strictEqual(open.options.stdio, 'ignore');
    tools.shutdown();

    // never comes up → clear error naming the fix
    ({ tools } = browserTools(env, { httpGet: async () => ({ error: 'ECONNREFUSED' }), sleep: async () => { await new Promise((x) => setTimeout(x, 30)); } }));
    // shrink the wait so the test is quick: patch Date.now progression by using a tiny fake clock
    const realNow = Date.now;
    let fake = realNow();
    Date.now = () => { fake += 5000; return fake; };
    try {
      r = await tools.browser_ensure({}, { timeoutS: 60 });
    } finally {
      Date.now = realNow;
    }
    assert.ok(!r.ok && r.error.startsWith('error: launched Google Chrome') && r.error.includes('relaunch=true'));

    // Linux without a Chromium-family browser on the PATH: says what to install, never launches
    ({ tools, cmds } = browserTools(env, { platform: 'linux', which: () => null, httpGet: async () => ({ error: 'ECONNREFUSED' }) }));
    r = await tools.browser_ensure({}, { timeoutS: 60 });
    assert.ok(!r.ok && r.error.startsWith('error:') && r.error.includes('no Chromium-family browser'), r.error);
    // any other platform: never tries to launch
    ({ tools, cmds } = browserTools(env, { platform: 'freebsd', httpGet: async () => ({ error: 'ECONNREFUSED' }) }));
    r = await tools.browser_ensure({}, { timeoutS: 60 });
    assert.ok(!r.ok && r.error.startsWith('error:') && r.error.includes('macOS, Windows and Linux'), r.error);
    assert.strictEqual(cmds.filter((c) => c.cmd === 'open').length, 0);
    pass('browser_ensure: reachable / launch+poll / never-up error / non-mac, exact success text');
  } finally {
    env.cleanup();
  }
}

async function testBrowserEnsureRelaunch() {
  const env = makeEnv();
  try {
    let killed = false;
    let cmds = [];
    const built = browserTools(env, {
      spawnFor: (c) => { if (c === 'pkill') killed = true; return { code: 0 }; },
      // the browser is "down" between the kill and the relaunch
      httpGet: async () => (killed && !cmds.some((c) => c.cmd === 'open')
        ? { error: 'down' }
        : { status: 200, body: '{}' }),
    });
    const { tools, mcp } = built;
    cmds = built.cmds;
    // prime the bridge so relaunch must restart it
    await tools.browser_mcp({ name: 'browser_snapshot' }, { timeoutS: 30 });
    assert.strictEqual(mcp.spawns.length, 1);
    const r = await tools.browser_ensure({ relaunch: true }, { timeoutS: 60 });
    assert.strictEqual(r.ok, true, JSON.stringify(r));
    const kill = cmds.find((c) => c.cmd === 'pkill');
    assert.deepStrictEqual(kill.args, ['-f', '--', `--user-data-dir=${env.home}/.aanya/chrome-profile`]);
    assert.ok(cmds.some((c) => c.cmd === 'open'), 'relaunched after killing');
    assert.ok(cmds.findIndex((c) => c.cmd === 'pkill') < cmds.findIndex((c) => c.cmd === 'open'));
    assert.strictEqual(mcp.spawns.length, 2, 'MCP bridge restarted (its CDP connection died with the browser)');
    tools.shutdown();
    pass('browser_ensure relaunch: pkill scoped to our --user-data-dir, then relaunch + fresh bridge');
  } finally {
    env.cleanup();
  }
}

function fakeCookieWs(cookiesReply, { failOpen = false, errorReply = false } = {}) {
  const sent = [];
  const factory = (url) => {
    sent.push({ url });
    const ws = new EventEmitter();
    ws.close = () => {};
    ws.send = (text) => {
      const msg = JSON.parse(text);
      sent.push(msg);
      setImmediate(() => ws.emit('message', JSON.stringify(
        errorReply ? { id: msg.id, error: { message: 'nope' } } : { id: msg.id, result: { cookies: cookiesReply } },
      )));
    };
    setImmediate(() => (failOpen ? ws.emit('error', new Error('refused')) : ws.emit('open')));
    return ws;
  };
  factory.sent = sent;
  return factory;
}

async function testBrowserCookies() {
  const env = makeEnv();
  try {
    const all = [
      { name: 'li_at', value: 'S3CRET-AUTH', domain: '.linkedin.com', httpOnly: true },
      { name: 'JSESSIONID', value: '"ajax:99"', domain: '.www.linkedin.com' },
      { name: 'tracker', value: 'x', domain: '.other.com' },
    ];
    const wsFactory = fakeCookieWs(all);
    let { tools } = browserTools(env, {
      wsFactory,
      httpGet: async () => ({ status: 200, body: JSON.stringify({ webSocketDebuggerUrl: 'ws://127.0.0.1:9222/devtools/browser/abc' }) }),
    });
    let r = await tools.browser_cookies({ host: 'www.linkedin.com' });
    assert.deepStrictEqual(r, { ok: true, payload: { cookies: { li_at: 'S3CRET-AUTH', JSESSIONID: '"ajax:99"' } } });
    assert.strictEqual(wsFactory.sent[0].url, 'ws://127.0.0.1:9222/devtools/browser/abc');
    assert.deepStrictEqual(wsFactory.sent[1], { id: 1, method: 'Network.getAllCookies' });

    // browser not reachable → {} (not an error)
    ({ tools } = browserTools(env, { httpGet: async () => ({ error: 'ECONNREFUSED' }) }));
    r = await tools.browser_cookies({ host: 'www.linkedin.com' });
    assert.deepStrictEqual(r, { ok: true, payload: { cookies: {} } });

    // websocket failure / CDP error → {}
    for (const f of [fakeCookieWs([], { failOpen: true }), fakeCookieWs([], { errorReply: true })]) {
      ({ tools } = browserTools(env, {
        wsFactory: f,
        httpGet: async () => ({ status: 200, body: '{"webSocketDebuggerUrl":"ws://x/y"}' }),
      }));
      r = await tools.browser_cookies({ host: 'www.linkedin.com' });
      assert.deepStrictEqual(r, { ok: true, payload: { cookies: {} } });
    }

    // no host → error (with no cookie material in it)
    r = await tools.browser_cookies({});
    assert.ok(!r.ok && r.error.startsWith('error:'));
    pass('browser_cookies: CDP Network.getAllCookies incl. httpOnly, domain rule, {} on any failure');
  } finally {
    env.cleanup();
  }
}

// ── 4. Dispatcher integration ────────────────────────────────────

async function testExecuteCall() {
  const seen = [];
  const mk = (name) => async (args, ctx) => { seen.push([name, args, ctx]); return { ok: true, payload: { text: `ran ${name}`, is_error: false } }; };
  const mediaImpl = {
    screen_capture: mk('screen_capture'),
    view_image: mk('view_image'),
    image_locate: mk('image_locate'),
    browser_read_file: mk('browser_read_file'),
  };
  const browserImpl = {
    browser_ensure: mk('browser_ensure'),
    browser_mcp: mk('browser_mcp'),
    browser_cookies: async () => ({ ok: false, error: 'error: boom' }),
    shutdown() {},
  };
  for (const tool of ['screen_capture', 'view_image', 'image_locate', 'browser_read_file', 'browser_ensure', 'browser_mcp']) {
    const res = await link.executeCall(
      { id: `id-${tool}`, tool, args: { a: 1 }, timeout_s: 33 },
      { mediaImpl, browserImpl },
    );
    assert.deepStrictEqual(res, { type: 'result', id: `id-${tool}`, ok: true, payload: { text: `ran ${tool}`, is_error: false } });
  }
  assert.deepStrictEqual(seen[0], ['screen_capture', { a: 1 }, { timeoutS: 33 }], 'frame timeout_s reaches the handler');

  // handler failure → ok:false with the error string, never a silent fallback
  let res = await link.executeCall({ id: 'c1', tool: 'browser_cookies', args: {} }, { mediaImpl, browserImpl });
  assert.deepStrictEqual(res, { type: 'result', id: 'c1', ok: false, error: 'error: boom' });

  // unknown / advertised-only / un-carried tools keep the original refusal
  for (const tool of ['nope', 'desktop_control', 'browser_vision', 'family:browser', 'browser_navigate', 'contacts_integration']) {
    res = await link.executeCall({ id: 'u', tool, args: {} }, { mediaImpl, browserImpl });
    assert.deepStrictEqual(res, { type: 'result', id: 'u', ok: false, error: `tool '${tool}' is not supported by this device` });
  }
  res = await link.executeCall({ id: 'u2', tool: 'browser_mcp', args: {} }, { mediaImpl, browserImpl, capabilities: ['run_shell'] });
  assert.strictEqual(res.ok, false);
  assert.ok(res.error.includes('not supported'));

  // a handler that throws still yields a result frame
  res = await link.executeCall(
    { id: 't', tool: 'view_image', args: {} },
    { mediaImpl: { view_image: async () => { throw new Error('kaboom'); } }, browserImpl },
  );
  assert.deepStrictEqual(res, { type: 'result', id: 't', ok: false, error: 'kaboom' });
  pass('executeCall: dispatches all new tools with timeout_s, ok:false passthrough, unknown/advertised-only rejected');
}

async function testLinkShutsBrowserDown() {
  const env = makeEnv();
  try {
    let shut = 0;
    const l = link.createDeviceLink({
      getServerUrl: () => 'https://x.test',
      getToken: () => 't',
      isSignedIn: () => false,
      userDataDir: env.home,
      browserImpl: { shutdown() { shut += 1; } },
      mediaImpl: {},
    });
    l.stop();
    l.stopNow();
    assert.strictEqual(shut, 2, 'stop and stopNow both tear the MCP bridge down (no orphan node)');
    const res = await l._internals.executeCall({ id: 'q', tool: 'mac_notification', args: {} });
    assert.strictEqual(res.ok, false);
    pass('createDeviceLink: stop()/stopNow() shut the browser bridge down');
  } finally {
    env.cleanup();
  }
}

// ── 5. http_request ──────────────────────────────────────────────

/** Minimal Response stand-in: status + Headers + text(). */
function fakeResponse(status, headers = {}, body = '') {
  return { status, headers: new Headers(headers), text: async () => body };
}

async function testHttpRequestValidation() {
  let calls = 0;
  const { http_request } = httpTools.createHttpTools({ fetchImpl: async () => { calls += 1; return fakeResponse(200); } });
  for (const bad of [undefined, '', 'ftp://x.io/a', 'x.io/a', '//x.io', 'javascript:alert(1)', 'http://', 42]) {
    const r = await http_request({ method: 'GET', url: bad });
    assert.deepStrictEqual(r, { ok: false, error: "error: 'url' must be a full http(s) URL." }, `url ${String(bad)}`);
  }
  assert.strictEqual(calls, 0, 'an invalid url never reaches fetch');
  let r = await http_request({ method: 'TRACE', url: 'https://x.io/' });
  assert.ok(!r.ok && r.error.startsWith('error: unsupported method'));
  r = await http_request({ method: 'GET', url: 'https://x.io/', body: 'x' });
  assert.ok(!r.ok && r.error.includes('cannot carry a body'));
  assert.strictEqual(calls, 0);
  pass('http_request: rejects non-http(s) urls, unsupported methods, bodies on GET — never calls fetch');
}

async function testHttpRequestSuccess() {
  const seen = [];
  const { http_request } = httpTools.createHttpTools({
    fetchImpl: async (url, init) => {
      seen.push({ url, init });
      return fakeResponse(200, { 'Content-Type': 'application/json', 'X-Trace': 'abc' }, '{"ok":true}');
    },
  });
  const r = await http_request({
    method: 'post',
    url: 'https://api.example.com/v1/x?y=1',
    headers: { Cookie: 'li_at=SECRET', 'X-N': 5, Bad: { a: 1 }, Nul: null },
    body: '{"a":1}',
  });
  assert.deepStrictEqual(r, {
    ok: true,
    payload: { status: 200, headers: { 'content-type': 'application/json', 'x-trace': 'abc' }, body: '{"ok":true}' },
  });
  assert.strictEqual(seen[0].url, 'https://api.example.com/v1/x?y=1');
  assert.strictEqual(seen[0].init.method, 'POST');
  assert.strictEqual(seen[0].init.body, '{"a":1}');
  assert.deepStrictEqual(seen[0].init.headers, { Cookie: 'li_at=SECRET', 'X-N': '5' }, 'only scalar header values are forwarded');
  assert.strictEqual(seen[0].init.redirect, 'manual');
  assert.ok(seen[0].init.signal, 'abortable');
  pass('http_request: method/url/headers/body forwarded, response headers lowercased, redirect=manual');
}

async function testHttpRequestRedirectNotFollowed() {
  const seen = [];
  const { http_request } = httpTools.createHttpTools({
    fetchImpl: async (url, init) => {
      seen.push({ url, init });
      return fakeResponse(302, { Location: 'https://www.example.com/login?next=%2Ffeed' });
    },
  });
  const r = await http_request({ method: 'GET', url: 'https://www.example.com/feed' });
  assert.deepStrictEqual(r, {
    ok: true,
    payload: { status: 302, headers: { location: 'https://www.example.com/login?next=%2Ffeed' }, body: '' },
  });
  assert.strictEqual(seen.length, 1, 'the redirect target is never fetched');
  assert.strictEqual(seen[0].init.redirect, 'manual');
  pass('http_request: 302 returned with its Location header, not followed');
}

async function testHttpRequestTimeout() {
  // A fetch that only settles when aborted — exactly what a hung server does.
  const hung = (url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => {
      const e = new Error('This operation was aborted');
      e.name = 'AbortError';
      reject(e);
    });
  });
  const { http_request } = httpTools.createHttpTools({ fetchImpl: hung });
  const t0 = Date.now();
  let r = await http_request({ method: 'GET', url: 'https://slow.example.com:8443/x', timeout: 0.05 });
  assert.deepStrictEqual(r, { ok: false, error: 'error: request to slow.example.com:8443 timed out after 0.05s' });
  assert.ok(Date.now() - t0 < 2000);

  // the same abort covers a body that never finishes
  const bodyHang = async (url, init) => ({
    status: 200,
    headers: new Headers(),
    text: () => new Promise((resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(new Error('aborted')));
    }),
  });
  const t2 = httpTools.createHttpTools({ fetchImpl: bodyHang });
  r = await t2.http_request({ method: 'GET', url: 'https://x.example.com/', timeout: 0.05 });
  assert.strictEqual(r.ok, false);
  assert.ok(r.error.startsWith('error: request to x.example.com timed out after'));

  // network failure: message + cause, never headers
  const net = httpTools.createHttpTools({
    fetchImpl: async () => {
      const e = new TypeError('fetch failed');
      e.cause = Object.assign(new Error('getaddrinfo ENOTFOUND nope.invalid'), { code: 'ENOTFOUND' });
      throw e;
    },
  });
  r = await net.http_request({ method: 'GET', url: 'https://nope.invalid/', headers: { Cookie: 'li_at=SECRET' } });
  assert.strictEqual(r.ok, false);
  assert.ok(r.error.startsWith('error: request failed: fetch failed'));
  assert.ok(r.error.includes('ENOTFOUND'));
  assert.ok(!r.error.includes('SECRET'), 'no cookie value in an error');
  pass('http_request: timeout aborts (headers or body phase) with the exact message; network failure has no secrets');
}

async function testHttpRequestTruncation() {
  const cap = httpTools.MAX_BODY_CHARS;
  assert.strictEqual(cap, 200000);
  const exact = 'a'.repeat(cap);
  const big = 'b'.repeat(cap + 1234);
  const mk = (body) => httpTools.createHttpTools({ fetchImpl: async () => fakeResponse(200, {}, body) });
  let r = await mk(exact).http_request({ method: 'GET', url: 'https://x.io/' });
  assert.strictEqual(r.payload.body, exact, 'exactly at the cap is not truncated');
  r = await mk(big).http_request({ method: 'GET', url: 'https://x.io/' });
  assert.strictEqual(r.payload.body, `${'b'.repeat(cap)}… (truncated, ${cap + 1234} chars total)`);
  pass('http_request: body truncated at 200,000 chars with the trailing marker');
}

// ── 6. local_tool ────────────────────────────────────────────────

/**
 * Fake `python -m orchestrator.local_tool_exec`: records argv/options and
 * everything written to stdin, then answers per `respond(input)`.
 */
function fakeLocalSpawn(respond) {
  const calls = [];
  const spawn = (cmd, args, options) => {
    const call = { cmd, args: [...args], options, stdin: '', killed: false };
    calls.push(call);
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => { call.killed = true; };
    child.stdin = new EventEmitter();
    child.stdin.write = (t) => { call.stdin += String(t); };
    child.stdin.end = () => {
      Promise.resolve().then(async () => {
        const r = (await respond(JSON.parse(call.stdin), call)) || {};
        if (r.hang) return;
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
    };
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

function testLocalDiscovery() {
  const none = () => false;
  // repo root: env wins, even over a derivable checkout
  assert.strictEqual(
    localTools.resolveRepoRoot({ env: { AANYA_LOCAL_REPO: '/x/repo' }, existsSync: () => true, baseDir: '/a/desktop/lib' }),
    '/x/repo',
  );
  // else derived two levels up from desktop/lib when it holds the module
  const seenPaths = [];
  assert.strictEqual(
    localTools.resolveRepoRoot({
      env: {},
      existsSync: (p) => { seenPaths.push(p); return true; },
      baseDir: '/a/agent/desktop/lib',
    }),
    '/a/agent',
  );
  assert.deepStrictEqual(seenPaths, ['/a/agent/orchestrator/local_tool_exec.py']);
  // else null
  assert.strictEqual(localTools.resolveRepoRoot({ env: {}, existsSync: none, baseDir: '/a/agent/desktop/lib' }), null);
  assert.strictEqual(localTools.resolveRepoRoot({ env: { AANYA_LOCAL_REPO: '  ' }, existsSync: none, baseDir: '/q/desktop/lib' }), null);

  // interpreter: env > repo venv > bare python3
  assert.strictEqual(
    localTools.resolvePython('/r', { env: { AANYA_LOCAL_PYTHON: '/opt/py' }, existsSync: () => true }),
    '/opt/py',
  );
  const checked = [];
  assert.strictEqual(
    localTools.resolvePython('/r', { env: {}, existsSync: (p) => { checked.push(p); return true; } }),
    '/r/.venv/bin/python3',
  );
  assert.deepStrictEqual(checked, ['/r/.venv/bin/python3']);
  assert.strictEqual(localTools.resolvePython('/r', { env: {}, existsSync: none }), 'python3');
  pass('local_tool discovery: repo = env > derived (if it holds local_tool_exec.py) > none; python = env > .venv > python3');
}

async function testLocalToolRun() {
  const spawn = fakeLocalSpawn((input) => ({
    stdout: `${JSON.stringify({ text: `ran ${input.name} ${JSON.stringify(input.arguments)}`, is_error: false })}\n`,
  }));
  const { local_tool } = localTools.createLocalTools({
    spawn,
    env: { AANYA_LOCAL_REPO: '/x/repo', PATH: '/usr/bin', PYTHONPATH: '/somewhere/else' },
    existsSync: (p) => p === '/x/repo/.venv/bin/python3',
  });
  const r = await local_tool({ name: 'desktop_control', arguments: { action: 'list_apps' } });
  assert.deepStrictEqual(r, { ok: true, payload: { text: 'ran desktop_control {"action":"list_apps"}', is_error: false } });
  const c = spawn.calls[0];
  assert.strictEqual(c.cmd, '/x/repo/.venv/bin/python3');
  assert.deepStrictEqual(c.args, ['-m', 'orchestrator.local_tool_exec']);
  assert.strictEqual(c.options.cwd, '/x/repo');
  assert.strictEqual(c.options.env.PYTHONPATH, '/x/repo');
  assert.strictEqual(c.options.env.PYTHONUNBUFFERED, '1');
  const pathDirs = c.options.env.PATH.split(':');
  assert.ok(pathDirs.includes('/opt/homebrew/bin') && pathDirs.includes('/usr/local/bin'));
  assert.deepStrictEqual(JSON.parse(c.stdin), { name: 'desktop_control', arguments: { action: 'list_apps' } });

  // missing arguments → {}; is_error passes through; interpreter from env wins
  const spawn2 = fakeLocalSpawn(() => ({ stdout: '{"text":"boom","is_error":true}' }));
  const t2 = localTools.createLocalTools({ spawn: spawn2, env: { AANYA_LOCAL_REPO: '/x/repo', AANYA_LOCAL_PYTHON: '/opt/py' }, existsSync: () => true });
  const r2 = await t2.local_tool({ name: 'desktop_control' });
  assert.deepStrictEqual(r2, { ok: true, payload: { text: 'boom', is_error: true } });
  assert.strictEqual(spawn2.calls[0].cmd, '/opt/py');
  assert.deepStrictEqual(JSON.parse(spawn2.calls[0].stdin), { name: 'desktop_control', arguments: {} });

  // no repo → exact error, nothing spawned
  const spawn3 = fakeLocalSpawn(() => { throw new Error('must not spawn'); });
  const t3 = localTools.createLocalTools({ spawn: spawn3, env: {}, existsSync: () => false });
  assert.deepStrictEqual(await t3.local_tool({ name: 'desktop_control' }), {
    ok: false,
    error: 'error: cannot locate the aanya repo on this Mac (set AANYA_LOCAL_REPO)',
  });
  assert.strictEqual(spawn3.calls.length, 0);

  // bad args
  assert.ok(!(await t3.local_tool({})).ok);
  assert.ok(!(await t2.local_tool({ name: 'x', arguments: [1] })).ok);
  pass('local_tool: argv/cwd/env/stdin shape, missing-args default, is_error passthrough, no-repo error');
}

async function testLocalToolFailures() {
  const mk = (respond, extra = {}) => localTools.createLocalTools({
    spawn: fakeLocalSpawn(respond),
    env: { AANYA_LOCAL_REPO: '/x/repo' },
    existsSync: () => false,
    ...extra,
  });

  // non-zero exit: first 400 chars of stderr (stderr preferred over stdout)
  let r = await mk(() => ({ code: 2, stderr: `Traceback…${'e'.repeat(1000)}`, stdout: 'ignored' })).local_tool({ name: 'desktop_control' });
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.error, `error: local tool 'desktop_control' failed: ${`Traceback…${'e'.repeat(1000)}`.slice(0, 400)}`);
  // non-zero exit with only stdout
  r = await mk(() => ({ code: 1, stdout: 'only stdout' })).local_tool({ name: 'desktop_control' });
  assert.strictEqual(r.error, "error: local tool 'desktop_control' failed: only stdout");

  // exit 0 but stdout is not JSON / lacks text / not an object
  for (const stdout of ['not json at all', '{"is_error":false}', '[1,2]', '"str"', '']) {
    r = await mk(() => ({ code: 0, stdout })).local_tool({ name: 'desktop_control' });
    assert.strictEqual(r.ok, false, `stdout ${JSON.stringify(stdout)}`);
    assert.ok(r.error.startsWith("error: local tool 'desktop_control' failed:"));
    assert.ok(r.error.length <= "error: local tool 'desktop_control' failed: ".length + 400);
  }

  // interpreter missing
  r = await mk(() => ({ enoent: true })).local_tool({ name: 'desktop_control' });
  assert.ok(!r.ok && r.error.startsWith("error: local tool 'desktop_control' failed:") && r.error.includes('not found'));

  // timeout: child is killed, exact message, no hang
  const t = mk(() => ({ hang: true }));
  const t0 = Date.now();
  r = await t.local_tool({ name: 'desktop_control', timeout: 1 });
  assert.deepStrictEqual(r, { ok: false, error: "error: local tool 'desktop_control' timed out after 1s" });
  assert.ok(Date.now() - t0 < 4000);
  pass('local_tool failures: non-zero exit (400-char stderr/stdout), bad stdout shapes, missing python, timeout kill');
}

async function testLocalToolDispatch() {
  const localSeen = [];
  const localImpl = {
    local_tool: async (args, ctx) => {
      localSeen.push([args, ctx]);
      return { ok: true, payload: { text: `local ${args.name}`, is_error: false } };
    },
  };
  const httpSeen = [];
  const httpImpl = {
    http_request: async (args, ctx) => {
      httpSeen.push([args, ctx]);
      return { ok: true, payload: { status: 204, headers: {}, body: '' } };
    },
  };
  const deps = { localImpl, httpImpl, mediaImpl: {}, browserImpl: {} };

  // the server's desktop_control call arrives as local_tool {name:'desktop_control'}
  let res = await link.executeCall(
    { id: 'l1', tool: 'local_tool', args: { name: 'desktop_control', arguments: { action: 'click' } }, timeout_s: 40 },
    deps,
  );
  assert.deepStrictEqual(res, { type: 'result', id: 'l1', ok: true, payload: { text: 'local desktop_control', is_error: false } });
  assert.deepStrictEqual(localSeen[0], [{ name: 'desktop_control', arguments: { action: 'click' } }, { timeoutS: 40 }]);

  // other python tools are not runnable through local_tool, and need the capability
  for (const name of ['run_shell', 'create_tool', 'read_file', '']) {
    res = await link.executeCall({ id: 'l2', tool: 'local_tool', args: { name } }, deps);
    assert.deepStrictEqual(res, { type: 'result', id: 'l2', ok: false, error: `local tool '${name || '?'}' is not supported by this device` });
  }
  res = await link.executeCall(
    { id: 'l3', tool: 'local_tool', args: { name: 'desktop_control' } },
    { ...deps, capabilities: link.CAPABILITIES.filter((c) => c !== 'desktop_control') },
  );
  assert.ok(!res.ok && res.error.includes('not supported'), 'without the desktop_control capability local_tool is not carried');
  assert.strictEqual(localSeen.length, 1);

  // the wire tool called desktop_control does not exist (server translates it)
  res = await link.executeCall({ id: 'l4', tool: 'desktop_control', args: {} }, deps);
  assert.deepStrictEqual(res, { type: 'result', id: 'l4', ok: false, error: "tool 'desktop_control' is not supported by this device" });

  // http_request dispatch + gate (carried by family:browser)
  res = await link.executeCall({ id: 'h1', tool: 'http_request', args: { method: 'GET', url: 'https://x.io/' }, timeout_s: 9 }, deps);
  assert.deepStrictEqual(res, { type: 'result', id: 'h1', ok: true, payload: { status: 204, headers: {}, body: '' } });
  assert.deepStrictEqual(httpSeen[0], [{ method: 'GET', url: 'https://x.io/' }, { timeoutS: 9 }]);
  res = await link.executeCall(
    { id: 'h2', tool: 'http_request', args: {} },
    { ...deps, capabilities: link.CAPABILITIES.filter((c) => c !== 'family:browser') },
  );
  assert.ok(!res.ok && res.error.includes('not supported'));
  assert.strictEqual(httpSeen.length, 1);

  // both wire tools are implemented and gated
  assert.ok(link.IMPLEMENTED_TOOLS.includes('http_request') && link.IMPLEMENTED_TOOLS.includes('local_tool'));
  assert.ok(link.isToolSupported('http_request', link.CAPABILITIES));
  assert.ok(link.isToolSupported('local_tool', link.CAPABILITIES));
  assert.ok(!link.isToolSupported('local_tool', ['run_shell']));
  pass('executeCall: local_tool(desktop_control) + http_request dispatch, capability gating, no free-for-all local tools');
}

function testAdvertisedCapabilitiesAreImplemented() {
  // Honesty: every advertised capability must be backed by something real.
  const backing = {
    run_shell: 'run_shell',
    terminal: 'terminal',
    mac_notification: 'mac_notification',
    screen_capture: 'screen_capture',
    view_image: 'view_image',
    image_locate: 'image_locate',
    browser_vision: 'browser_read_file',
    desktop_control: 'local_tool',
    'family:browser': 'browser_mcp',
    'family:coding': 'cursor_agent',
    fetch_file: 'fetch_file',
    save_file: 'save_file',
  };
  assert.deepStrictEqual([...link.CAPABILITIES].sort(), Object.keys(backing).sort(), 'no unbacked / unlisted capability');
  for (const cap of link.CAPABILITIES) {
    const wire = backing[cap];
    assert.ok(link.IMPLEMENTED_TOOLS.includes(wire), `${cap} -> ${wire} is implemented`);
    assert.ok(link.isToolSupported(wire, [cap]), `${cap} actually carries ${wire}`);
  }
  pass('every advertised capability maps to an implemented wire tool that it actually carries');
}

// ── Run ──────────────────────────────────────────────────────────

async function testOpenBrowserForUser() {
  // Not running: launched in the FOREGROUND (no -g) on aanya's own profile.
  const env = makeEnv();
  try {
    let up = false;
    const cmds = [];
    const tools = browser.createBrowserTools({
      spawn: fakeSpawn((c, a) => {
        cmds.push([c, ...a]);
        if (c === 'open') up = true;
        if (c === 'pgrep') return { code: 0, stdout: '111\n222\n' };
        if (c === 'ps') return { code: 0, stdout: a.includes('111') ? `Chrome --type=renderer` : `Chrome --user-data-dir=x` };
        return { code: 0 };
      }),
      env: { PATH: '/usr/bin' },
      homedir: env.home,
      platform: 'darwin',
      httpGet: async () => (up ? { status: 200, body: '{}' } : { error: 'down' }),
      sleep: async () => {},
      fetch: async () => { throw new Error('should not be called when launching'); },
    });
    const res = await tools.open_for_user({});
    assert.ok(res.ok, JSON.stringify(res));
    const open = cmds.find((c) => c[0] === 'open');
    assert.ok(!open.includes('-g'), 'comes to the front');
    assert.ok(open.some((a) => a.startsWith('--user-data-dir=') && a.endsWith(path.join('.aanya', 'chrome-profile'))));
    const osa = cmds.find((c) => c[0] === 'osascript');
    assert.ok(osa && osa[osa.length - 1].includes('(222)'), 'activates the main process, not a helper');
  } finally { env.cleanup && env.cleanup(); }

  // Already running: opens a tab over the debugging port, no second launch.
  const env2 = makeEnv();
  try {
    const cmds = [];
    const puts = [];
    const tools = browser.createBrowserTools({
      spawn: fakeSpawn((c, a) => { cmds.push([c, ...a]); return { code: 0, stdout: c === 'pgrep' ? '' : '' }; }),
      env: { PATH: '/usr/bin' },
      homedir: env2.home,
      platform: 'darwin',
      httpGet: async () => ({ status: 200, body: '{}' }),
      sleep: async () => {},
      fetch: async (url, o) => { puts.push([url, o.method]); return { ok: true }; },
    });
    const res = await tools.open_for_user({ url: 'https://linkedin.com' });
    assert.ok(res.ok);
    assert.ok(!cmds.some((c) => c[0] === 'open'), 'no second launch');
    assert.deepStrictEqual(puts, [['http://127.0.0.1:9222/json/new?https%3A%2F%2Flinkedin.com', 'PUT']]);
  } finally { env2.cleanup && env2.cleanup(); }

  const off = browser.createBrowserTools({ platform: 'linux', spawn: fakeSpawn(() => ({ code: 0 })) });
  assert.strictEqual((await off.open_for_user()).ok, false);
  pass('open_for_user: launches aanya’s profile in front, or opens a tab in the running one');
}

(async () => {
  testCapabilities();
  testGate();
  testRegionAndSeconds();
  testSniffAndContext();
  testCookieRule();
  testBrowserPure();
  await testScreenCaptureFull();
  await testScreenCaptureRegionAndErrors();
  await testViewImageBasics();
  await testViewImageConvertAndCrop();
  await testViewImageVideo();
  await testSizeCap();
  await testImageLocateBasics();
  await testBrowserReadFile();
  await testBrowserMcp();
  await testBrowserMcpFailureModes();
  await testBrowserEnsure();
  await testBrowserEnsureRelaunch();
  await testBrowserCookies();
  await testExecuteCall();
  await testLinkShutsBrowserDown();
  await testHttpRequestValidation();
  await testHttpRequestSuccess();
  await testHttpRequestRedirectNotFollowed();
  await testHttpRequestTimeout();
  await testHttpRequestTruncation();
  testLocalDiscovery();
  await testLocalToolRun();
  await testLocalToolFailures();
  await testLocalToolDispatch();
  testAdvertisedCapabilitiesAreImplemented();
  await testBrowserBridgeRunsBundledOnElectronNode();
  await testBrowserGivesFocusBack();
  await testOpenBrowserForUser();
  console.log(`\n${passed} tests passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
