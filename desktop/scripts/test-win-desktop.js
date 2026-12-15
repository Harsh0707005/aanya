'use strict';

/**
 * Windows computer-use (Phases 2+3): the persistent helper protocol, the
 * media payload shape, every desktop_control action's mapping onto helper
 * ops (UIA first, OCR, vision payloads), and the device-link wiring. All
 * seams are faked; no PowerShell runs. The .ps1 itself needs a Windows box.
 */

const assert = require('assert');
const { EventEmitter } = require('events');

const { createHelperClient, winHelperAvailable, powershellArgv, resolveHelperCommand, EXE_NAME } = require('../lib/win/helper-client');
const { createWinMediaTools } = require('../lib/device-win-media');
const { createWinDesktopControl, createWinLocalTools, ACTIONS, normCombo } = require('../lib/device-win-desktop');
const link = require('../lib/device-link');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }

// A fake PowerShell child: answers each JSON request line via `answer(req)`.
function fakeHelperSpawn(answer, { dieAfter = Infinity } = {}) {
  const children = [];
  const spawn = (cmd, args, options) => {
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.killed = false;
    child.kill = () => { child.killed = true; setImmediate(() => child.emit('close', 0)); };
    let n = 0;
    child.stdin = {
      on() {},
      write(line) {
        const req = JSON.parse(line);
        n += 1;
        if (n > dieAfter) { setImmediate(() => child.emit('close', 1)); return true; }
        const res = answer(req);
        if (res === null) return true; // never answers (timeout test)
        setImmediate(() => child.stdout.emit('data', JSON.stringify({ id: req.id, ...res }) + '\n'));
        return true;
      },
    };
    children.push({ cmd, args, options, child });
    return child;
  };
  spawn.children = children;
  return spawn;
}

const PNG = 'iVBORw0KGgo='; // any base64

// ── which helper runs: compiled UIA3 exe first, PowerShell fallback ──────────
function testHelperCommand() {
  const R = 'C:\\app\\resources';
  const exe = `${R}\\win-helper\\${EXE_NAME}`.replace(/\//g, '\\');
  const isExe = (p) => String(p).replace(/\//g, '\\').endsWith(`win-helper\\${EXE_NAME}`);
  // exe present → preferred, run directly (no powershell in front)
  let c = resolveHelperCommand({ platform: 'win32', env: {}, resourcesDir: R, scriptPath: 'S.ps1', existsSync: (p) => isExe(p) || p === 'S.ps1' });
  assert.strictEqual(c.engine, 'exe');
  assert.ok(isExe(c.file), c.file);
  assert.deepStrictEqual(c.args, []);
  // no exe → PowerShell script
  c = resolveHelperCommand({ platform: 'win32', env: {}, resourcesDir: R, scriptPath: 'S.ps1', existsSync: (p) => p === 'S.ps1' });
  assert.strictEqual(c.engine, 'powershell');
  assert.strictEqual(c.file, 'powershell.exe');
  assert.deepStrictEqual(c.args.slice(-2), ['-File', 'S.ps1']);
  // forced to the script even when the exe exists (debugging)
  c = resolveHelperCommand({ platform: 'win32', env: { AANYA_WIN_HELPER: 'powershell' }, resourcesDir: R, scriptPath: 'S.ps1', existsSync: () => true });
  assert.strictEqual(c.engine, 'powershell');
  // forced to the exe with none present → null (no silent fallback)
  c = resolveHelperCommand({ platform: 'win32', env: { AANYA_WIN_HELPER: 'exe' }, resourcesDir: R, scriptPath: 'S.ps1', existsSync: (p) => p === 'S.ps1' });
  assert.strictEqual(c, null);
  // neither present → null, and winHelperAvailable agrees
  assert.strictEqual(resolveHelperCommand({ platform: 'win32', env: {}, resourcesDir: R, scriptPath: 'S.ps1', existsSync: () => false }), null);
  assert.ok(!winHelperAvailable({ platform: 'win32', resourcesDir: R, scriptPath: 'S.ps1', env: {}, existsSync: () => false }));
  assert.ok(winHelperAvailable({ platform: 'win32', resourcesDir: R, scriptPath: 'S.ps1', env: {}, existsSync: (p) => isExe(p) }), 'exe alone is enough');
  pass('helper command: compiled UIA3 exe preferred, PowerShell script as fallback, env override, honest null');
  assert.strictEqual(exe.length > 0, true);
}

// ── helper-client protocol ───────────────────────────────────────────────────
async function testHelperClient() {
  assert.ok(!winHelperAvailable({ platform: 'darwin' }), 'never available off Windows');
  assert.ok(winHelperAvailable({ platform: 'win32', existsSync: () => true }), 'available on win32 with the script');
  assert.deepStrictEqual(powershellArgv('X.ps1').slice(0, 4), ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass']);

  const spawn = fakeHelperSpawn((req) => ({ ok: true, echo: req.op, got: req.args }));
  const h = createHelperClient({ spawn, env: {} });
  const r1 = await h.call('ping', {}, { timeoutS: 2 });
  assert.ok(r1.ok && r1.echo === 'ping', JSON.stringify(r1));
  const r2 = await h.call('find', { title: 'OK' }, { timeoutS: 2 });
  assert.deepStrictEqual(r2.got, { title: 'OK' });
  assert.strictEqual(spawn.children.length, 1, 'one persistent process for both calls');
  assert.ok(/powershell/i.test(spawn.children[0].cmd));
  assert.strictEqual(spawn.children[0].options.windowsHide, true);

  // Serialised: two overlapping calls both answer, in order.
  const [a, b] = await Promise.all([h.call('a', {}, { timeoutS: 2 }), h.call('b', {}, { timeoutS: 2 })]);
  assert.ok(a.echo === 'a' && b.echo === 'b');
  pass('helper-client: one persistent PowerShell process, JSON-lines, serialised calls');

  // Timeout recycles the process; the next call starts a fresh one.
  const slow = fakeHelperSpawn(() => null);
  const h2 = createHelperClient({ spawn: slow, env: {} });
  const t = await h2.call('screen_capture', {}, { timeoutS: 1 });
  assert.ok(!t.ok && /did not answer/.test(t.error), t.error);
  assert.ok(slow.children[0].child.killed, 'wedged helper was killed');
  pass('helper-client: a wedged op times out cleanly and recycles the process');

  // Death fails pending calls; the client restarts on the next call.
  const flaky = fakeHelperSpawn((req) => ({ ok: true, echo: req.op }), { dieAfter: 1 });
  const h3 = createHelperClient({ spawn: flaky, env: {} });
  assert.ok((await h3.call('one', {}, { timeoutS: 2 })).ok);
  const dead = await h3.call('two', {}, { timeoutS: 2 });
  assert.ok(!dead.ok && /exited/.test(dead.error), dead.error);
  const again = await h3.call('three', {}, { timeoutS: 2 });
  assert.ok(again.ok && again.echo === 'three', 'restarted after death');
  assert.strictEqual(flaky.children.length, 2);
  pass('helper-client: a dead helper fails its pending call and is restarted next time');
}

// A fake helper object (what the media/desktop modules consume).
function fakeHelper(table) {
  const calls = [];
  return {
    calls,
    async call(op, args) {
      calls.push({ op, args });
      const fn = table[op];
      if (!fn) return { ok: false, error: `error: unknown op '${op}'` };
      return fn(args);
    },
  };
}

const SCREEN = { x: 0, y: 0, width: 1920, height: 1080 };
const capture = (a) => ({ ok: true, png_b64: PNG, width: 1568, height: 882, downscaled: true, screen: SCREEN, captured: { x: 0, y: 0, width: 1920, height: 1080 } });

// ── media payload shape ──────────────────────────────────────────────────────
async function testMedia() {
  const helper = fakeHelper({
    screen_capture: capture,
    frontmost: () => ({ ok: true, app: { name: 'notepad', title: 'Untitled - Notepad', pid: 4 } }),
    image: (a) => ({ ok: true, png_b64: PNG, width: 800, height: 600, downscaled: false, orig_width: 800, orig_height: 600 }),
  });
  const media = createWinMediaTools({ helper, hostname: 'PC', homedir: 'C:\\Users\\T', env: {}, now: () => new Date('2026-10-23T00:00:00Z') });

  const sc = await media.screen_capture({ region: 'full' }, { timeoutS: 30 });
  assert.ok(sc.ok, JSON.stringify(sc));
  const p = sc.payload;
  assert.deepStrictEqual(Object.keys(p).sort(), ['images', 'meta', 'text']);
  assert.strictEqual(p.images[0].mime, 'image/png');
  assert.strictEqual(p.images[0].data, PNG);
  assert.strictEqual(p.images[0].label, 'full-screen');
  assert.strictEqual(p.images[0].width, 1568);
  assert.strictEqual(p.meta.platform, 'win32');
  assert.strictEqual(p.meta.downscaled, true);
  assert.ok(p.meta.context.includes('notepad'), p.meta.context);
  assert.strictEqual(helper.calls[0].args.max_edge, 1568, 'screen capped at SCREEN_MAX_EDGE');

  const reg = await media.screen_capture({ region: 'region' }, {});
  assert.ok(reg.ok && /no drag-to-select/.test(reg.payload.text), 'region request degrades to full with a note');

  const vi = await media.view_image({ path: 'C:\\pics\\a.png' }, {});
  assert.ok(vi.ok && vi.payload.images[0].path === 'C:\\pics\\a.png' && vi.payload.images[0].label === 'a.png');
  const vid = await media.view_image({ path: 'C:\\v.mp4', at_seconds: [3] }, {});
  assert.ok(!vid.ok && /video frames/.test(vid.error));

  const loc = await media.image_locate({ path: 'C:\\pics\\a.png' }, {});
  assert.ok(loc.ok);
  assert.strictEqual(helper.calls[helper.calls.length - 1].args.max_edge, 0, 'image_locate asks for full resolution');
  pass('win media: screen_capture / view_image / image_locate produce the device-media payload shape');
}

// ── desktop_control action mapping ───────────────────────────────────────────
async function testDesktopControl() {
  const helper = fakeHelper({
    frontmost: () => ({ ok: true, app: { name: 'notepad', pid: 4, title: 'Untitled', hwnd: 99 } }),
    list_apps: () => ({ ok: true, apps: [{ name: 'notepad', pid: 4, title: 'Untitled' }] }),
    list_windows: (a) => ({ ok: true, windows: [{ app: 'notepad', pid: 4, title: 'Untitled - Notepad', hwnd: 99, x: 10, y: 20, w: 800, h: 600, minimized: false }] }),
    activate: (a) => ({ ok: true, activated: 'notepad', pid: 4, title: 'Untitled' }),
    launch: (a) => ({ ok: true, launched: true, app: a.app_name, pid: 7 }),
    ui_tree: (a) => ({ ok: true, app: 'notepad', pid: 4, count: 2, truncated: false, elements: [{ id: '0', role: 'Window', title: 'Untitled' }, { id: '0.1', role: 'Edit', value: 'hi' }] }),
    find: (a) => ({ ok: true, id: '0.1', role: 'Button', title: 'Save', position: [10, 10], size: [50, 20], actions: ['Invoke'], app: 'notepad' }),
    click_element: (a) => ({ ok: true, clicked: 'Save', id: '0.1', app: 'notepad', method: 'uia:Invoke' }),
    type_into: (a) => ({ ok: true, typed_chars: a.text.length, into: 'Edit', id: '0.1', app: 'notepad', method: 'uia:SetValue' }),
    key_combo: (a) => ({ ok: true, pressed: a.keys }),
    move_mouse: (a) => ({ ok: true, moved_to: [a.x, a.y] }),
    click_at: (a) => ({ ok: true, clicked_at: [a.x, a.y], button: a.button || 'left' }),
    type_text: (a) => ({ ok: true, typed_chars: a.text.length }),
    scroll: (a) => ({ ok: true, scrolled: a.delta_y, times: a.clicks || 1 }),
    screen_capture: capture,
    ocr: () => ({ ok: true, screen: SCREEN, words: [
      { text: 'File', line: 'File Edit View', x: 10, y: 5, w: 30, h: 14, cx: 25, cy: 12 },
      { text: 'Save', line: 'Save As', x: 100, y: 200, w: 40, h: 14, cx: 120, cy: 207 },
      { text: 'Save', line: 'Save Copy', x: 300, y: 200, w: 40, h: 14, cx: 320, cy: 207 },
    ] }),
  });
  const dc = createWinDesktopControl({ helper, hostname: 'PC', now: () => new Date('2026-10-23T00:00:00Z') });
  const run = (args) => dc.desktop_control(args, { timeoutS: 30 });
  const last = () => helper.calls[helper.calls.length - 1];
  const txt = (r) => JSON.parse(r.payload.text);

  assert.deepStrictEqual([...ACTIONS].length, 22, 'all 22 brain actions are known');

  let r = await run({ action: 'bogus' });
  assert.ok(r.payload.is_error && /unknown action/.test(r.payload.text));

  r = await run({ action: 'permission_status' });
  assert.ok(!r.payload.is_error && txt(r).accessibility === 'granted', 'no permissions needed on Windows');

  r = await run({ action: 'read_ui_tree', app_name: 'notepad', max_depth: 22 });
  assert.strictEqual(last().op, 'ui_tree');
  assert.strictEqual(last().args.max_depth, 22);
  assert.strictEqual(txt(r).elements.length, 2);

  r = await run({ action: 'find_element', role: 'AXButton', title: 'Save' });
  assert.strictEqual(last().op, 'find');
  assert.strictEqual(last().args.role, 'AXButton', 'AX role names pass through (the helper maps them to UIA)');
  assert.strictEqual(txt(r).id, '0.1');

  r = await run({ action: 'click_element', title: 'Save' });
  assert.strictEqual(last().op, 'click_element');
  assert.deepStrictEqual(txt(r), { ok: true, clicked: 'Save', app: 'notepad', method: 'uia:Invoke', id: '0.1' }, 'UIA Invoke first, no mouse');

  const before = helper.calls.length;
  r = await run({ action: 'click_element', title: 'Save', dry_run: true });
  assert.strictEqual(helper.calls.length, before, 'dry_run calls nothing');
  assert.ok(/dry run/.test(r.payload.text));

  r = await run({ action: 'type_into_element', element_id: '0.1', text: 'hello', silent: true });
  assert.strictEqual(last().op, 'type_into');
  assert.strictEqual(txt(r).method, 'uia:SetValue');

  // key_combo: cmd is Ctrl; dangerous combos need confirm.
  assert.strictEqual(normCombo('Cmd+Shift+P'), 'ctrl+shift+p');
  r = await run({ action: 'key_combo', keys: 'alt+f4' });
  assert.ok(r.payload.is_error && /refused/.test(r.payload.text));
  r = await run({ action: 'press_keyboard_shortcut', keys: 'alt+f4', confirm: true });
  assert.ok(!r.payload.is_error && txt(r).pressed === 'alt+f4');
  r = await run({ action: 'key_combo', keys: 'cmd+s' });
  assert.ok(/Ctrl/.test(txt(r).note));

  r = await run({ action: 'click_at', x: 40, y: 50, button: 'right', clicks: 2 });
  assert.deepStrictEqual(last().args, { x: 40, y: 50, button: 'right', clicks: 2 });
  r = await run({ action: 'scroll', delta_y: -3, x: 1, y: 2 });
  assert.strictEqual(txt(r).scrolled, -3);
  r = await run({ action: 'move_mouse', x: 1 });
  assert.ok(r.payload.is_error, 'x and y required');
  pass('desktop_control: UIA-first actions map onto the helper (ui_tree/find/click/type/keys/mouse), dry_run, danger guard, cmd→Ctrl');

  // Vision actions ship pixels for the brain.
  r = await run({ action: 'look_at_screen', question: 'what app is open?' });
  assert.ok(!r.payload.is_error && r.payload.images.length === 1 && r.payload.images[0].data === PNG);
  assert.strictEqual(r.payload.meta.question, 'what app is open?');
  assert.deepStrictEqual(r.payload.meta.screen, SCREEN);
  assert.ok(r.payload.meta.context.includes('notepad'));

  r = await run({ action: 'look_at_region', region: 'region', question: 'q' });
  assert.ok(/no drag-to-select/.test(r.payload.meta.note));

  r = await run({ action: 'look_at_window', app_name: 'notepad', window_title: 'untitled', question: 'q' });
  assert.ok(r.payload.images.length === 1);
  assert.deepStrictEqual(last().args.region, { x: 10, y: 20, w: 800, h: 600 }, 'captures the window rect');
  assert.ok(/Captured window "Untitled - Notepad"/.test(r.payload.meta.context));

  r = await run({ action: 'click_where_vision_says', description: 'the Save button' });
  assert.ok(r.payload.images.length === 1 && r.payload.vision_request.kind === 'click');
  assert.strictEqual(r.payload.vision_request.description, 'the Save button');
  assert.deepStrictEqual(r.payload.meta.screen, SCREEN);
  assert.ok(!helper.calls.some((c) => c.op === 'click_at' && c.args.x === undefined), 'no click yet — the brain locates first');
  pass('desktop_control: look_at_* return the screenshot for brain vision; click_where_vision_says returns a vision_request');

  // OCR: precise text boxes, click the centre, occurrence picks among matches.
  r = await run({ action: 'find_text', text: 'save' });
  assert.strictEqual(last().op, 'ocr');
  assert.strictEqual(txt(r).count, 2);
  assert.deepStrictEqual(txt(r).matches[0].center, [120, 207]);
  const n0 = helper.calls.length;
  r = await run({ action: 'click_text', text: 'save', occurrence: 1 });
  assert.strictEqual(last().op, 'click_at');
  assert.deepStrictEqual(last().args, { x: 320, y: 207, button: 'left', clicks: 1 });
  assert.ok(/OCR-precise/.test(r.payload.text));
  assert.strictEqual(helper.calls.length, n0 + 2, 'ocr then click_at');
  r = await run({ action: 'click_text', text: 'nonexistent' });
  assert.ok(r.payload.is_error && /Visible text includes/.test(r.payload.text) && /File/.test(r.payload.text));
  r = await run({ action: 'click_text', text: 'save', occurrence: 5 });
  assert.ok(r.payload.is_error && /out of range/.test(r.payload.text));
  pass('desktop_control: find_text / click_text use on-device OCR boxes (no vision model), occurrence + out-of-range handled');

  // Windows list/activate/launch.
  r = await run({ action: 'list_windows', app_name: 'notepad' });
  assert.strictEqual(txt(r).count, 1);
  r = await run({ action: 'activate_app', app_name: 'notepad' });
  assert.strictEqual(txt(r).action, 'activated');
  r = await run({ action: 'launch_app', app_name: 'calc' });
  assert.strictEqual(txt(r).action, 'launched');
  r = await run({ action: 'get_frontmost_app' });
  assert.strictEqual(txt(r).name, 'notepad');
  pass('desktop_control: list/activate/launch/frontmost');
}

// ── local_tool routing + device-link wiring ──────────────────────────────────
async function testWiring() {
  const helper = fakeHelper({ frontmost: () => ({ ok: true, app: { name: 'x', pid: 1, title: 't' } }) });
  const local = createWinLocalTools({ helper });
  let r = await local.local_tool({ name: 'desktop_control', arguments: { action: 'get_frontmost_app' } }, { timeoutS: 10 });
  assert.ok(r.ok && JSON.parse(r.payload.text).name === 'x');
  r = await local.local_tool({ name: 'something_else', arguments: {} }, {});
  assert.ok(!r.ok && /not available on Windows/.test(r.error));

  // Through executeCall on a Windows-shaped device: the vision payload survives.
  const helper2 = fakeHelper({ screen_capture: capture, frontmost: () => ({ ok: true, app: { name: 'x', pid: 1, title: 't' } }) });
  const localImpl = createWinLocalTools({ helper: helper2 });
  const mediaImpl = createWinMediaTools({ helper: helper2, hostname: 'PC', homedir: 'C:\\U', env: {} });
  const caps = link.defaultCapabilities({ env: {}, platform: 'win32', localAvailable: () => false, codingAvailable: () => false, winDesktopAvailable: () => true });
  assert.ok(caps.includes('desktop_control') && caps.includes('screen_capture'));
  const deps = { capabilities: caps, localImpl, mediaImpl };

  let res = await link.executeCall({ id: 'd1', tool: 'local_tool', args: { name: 'desktop_control', arguments: { action: 'look_at_screen', question: 'q' } }, timeout_s: 30 }, deps);
  assert.ok(res.ok && res.payload.images.length === 1 && res.payload.meta.question === 'q', JSON.stringify(res).slice(0, 200));

  res = await link.executeCall({ id: 's1', tool: 'screen_capture', args: { region: 'full' }, timeout_s: 30 }, deps);
  assert.ok(res.ok && res.payload.images[0].label === 'full-screen');

  // A media wire tool the Windows impl lacks is refused, not crashed.
  res = await link.executeCall({ id: 'b1', tool: 'browser_read_file', args: { path: 'x' } }, { ...deps, mediaImpl: { ...mediaImpl, browser_read_file: undefined }, capabilities: [...caps, 'family:browser'] });
  assert.ok(!res.ok && /not supported/.test(res.error));
  pass('wiring: local_tool(desktop_control) → Windows impl; screen_capture via helper; missing media tool refused cleanly');
}

(async () => {
  testHelperCommand();
  await testHelperClient();
  await testMedia();
  await testDesktopControl();
  await testWiring();
  console.log(`\n${passed} tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
