'use strict';

/**
 * Linux desktop_control — the device-side twin of the macOS tool
 * (orchestrator/tools/desktop_control.py) and the Windows helper
 * (device-win-desktop.js): same action names and arguments, so the brain's
 * one `desktop_control` tool drives a Linux desktop too.
 *
 * What Linux offers, honestly:
 *   - X11 sessions: xdotool for input (click/type/key/scroll/move), window
 *     listing and activation (wmctrl, else xdotool + xprop), app launching from
 *     .desktop entries, OCR via tesseract when installed, and the brain's
 *     vision for everything else (look_at_* ship the screenshot; the brain
 *     turns a located fraction into click_at here, exactly as on Windows).
 *   - No accessibility tree: there is no cheap, universal UI tree on Linux
 *     (AT-SPI needs per-toolkit support and a Python stack), so
 *     read_ui_tree / find_element / click_element / type_into_element report
 *     "unsupported" with the OCR/vision route named, instead of pretending.
 *   - Wayland sessions: no global input or window queries without compositor
 *     help, so desktop_control is NOT advertised there (device-link gates on
 *     linuxDesktopAvailable); screen_capture still works through the portal.
 *
 * Payload: {text, is_error} like the Mac; plus {images, meta} for a look_at_*,
 * plus {vision_request} for click_where_vision_says.
 */

const os = require('os');
const fs = require('fs');
const path = require('path');
const { runCmd, childEnv } = require('./device-media');
const x11 = require('./linux/x11');
const { which } = require('./linux/screen');

const ACTIONS = Object.freeze([
  'permission_status', 'list_apps', 'list_windows', 'get_frontmost_app', 'activate_app', 'launch_app',
  'read_ui_tree', 'find_element', 'click_element', 'type_into_element', 'key_combo', 'press_keyboard_shortcut',
  'move_mouse', 'click_at', 'type_text', 'scroll',
  'look_at_screen', 'look_at_window', 'look_at_region', 'click_where_vision_says', 'find_text', 'click_text',
]);

const NO_TREE = 'unsupported: Linux has no universal accessibility tree. Use find_text/click_text (on-screen text, OCR) or look_at_screen/click_where_vision_says instead.';

const json = (o) => JSON.stringify(o);
const text = (t, extra = {}) => ({ ok: true, payload: { text: String(t), is_error: false, ...extra } });
const errText = (t) => ({ ok: true, payload: { text: /^(error|unsupported|refused)/.test(String(t)) ? String(t) : `error: ${t}`, is_error: true } });
const firstLine = (s) => String(s || '').split('\n')[0].trim();

const DESKTOP_DIRS = (env, homedir) => [
  path.join(homedir, '.local', 'share', 'applications'),
  ...String(env.XDG_DATA_DIRS || '/usr/local/share:/usr/share').split(':').filter(Boolean).map((d) => path.join(d, 'applications')),
  '/var/lib/flatpak/exports/share/applications', path.join(homedir, '.local', 'share', 'flatpak', 'exports', 'share', 'applications'),
  '/var/lib/snapd/desktop/applications',
];

/** Is desktop control usable here? X11 session with xdotool on the PATH. */
function linuxDesktopAvailable({ env = process.env, existsSync = fs.existsSync, platform = process.platform } = {}) {
  if (platform !== 'linux') return false;
  if (x11.sessionType(env) !== 'x11') return false;
  return which('xdotool', { env, existsSync }) !== null;
}

function createLinuxDesktopControl(opts = {}) {
  const media = opts.media;
  if (!media || typeof media.shot !== 'function') throw new Error('createLinuxDesktopControl needs the Linux media tools');
  const spawn = opts.spawn || require('child_process').spawn;
  const env = opts.env || process.env;
  const homedir = opts.homedir || os.homedir();
  const hostname = opts.hostname || os.hostname();
  const now = opts.now || (() => new Date());
  const fsImpl = opts.fsImpl || fs;
  const whichImpl = opts.which || ((cmd) => which(cmd, { env, existsSync: fsImpl.existsSync }));
  const cenv = childEnv(env, 'linux');
  const run = (cmd, args, timeoutS) => runCmd(spawn, cmd, args, { env: cenv, timeoutMs: Math.max(1, timeoutS || 30) * 1000 });

  const xd = () => whichImpl('xdotool');
  const xdo = async (args, t) => {
    const bin = xd();
    if (!bin) return { code: 127, stdout: '', stderr: 'xdotool is not installed (sudo apt install xdotool)' };
    return run(bin, args, t);
  };
  const failed = (r, what) => errText(`error: ${what} failed: ${firstLine(r.stderr || r.stdout) || `exit ${r.code}`}`);

  function meta(extra = {}) {
    return { host: hostname, platform: 'linux', captured_at: now().toISOString(), ...extra };
  }

  // ---- windows & apps ---------------------------------------------------

  /** Every visible top-level window: {id, pid, app, wmClass, title}. */
  async function listWindows(t) {
    const wm = whichImpl('wmctrl');
    if (wm) {
      const r = await run(wm, ['-lpx'], t);
      if (r.code === 0) {
        return x11.parseWmctrl(r.stdout).map((w) => ({ id: w.id, pid: w.pid, app: x11.appNameFromClass(w.wmClass), wmClass: w.wmClass, title: w.title, desktop: w.desktop }));
      }
    }
    const s = await xdo(['search', '--onlyvisible', '--name', '.'], t);
    if (s.code !== 0) return [];
    const ids = String(s.stdout || '').split(/\s+/).filter((x) => /^\d+$/.test(x));
    const out = [];
    const xp = whichImpl('xprop');
    for (const id of ids.slice(0, 60)) {
      let title = ''; let pid = null; let wmClass = '';
      if (xp) {
        const p = await run(xp, ['-id', id, 'WM_CLASS', '_NET_WM_NAME', 'WM_NAME', '_NET_WM_PID'], t);
        const parsed = x11.parseXprop(p.stdout);
        title = parsed.title; pid = parsed.pid; wmClass = parsed.wmClass.join('.');
        if (!wmClass) continue; // not an application window
      } else {
        const n = await xdo(['getwindowname', id], t); title = firstLine(n.stdout);
      }
      out.push({ id, pid, app: x11.appNameFromClass(wmClass) || title, wmClass, title });
    }
    return out;
  }

  const matchesApp = (w, appName) => {
    const q = String(appName || '').toLowerCase().replace(/[^a-z0-9]+/g, '');
    if (!q) return true;
    const hay = `${w.app} ${w.wmClass} ${w.title}`.toLowerCase().replace(/[^a-z0-9]+/g, '');
    return hay.includes(q);
  };

  async function windowGeometry(id, t) {
    const r = await xdo(['getwindowgeometry', '--shell', id], t);
    if (r.code !== 0) return null;
    const g = {};
    for (const line of String(r.stdout).split('\n')) { const m = /^(X|Y|WIDTH|HEIGHT)=(-?\d+)/.exec(line.trim()); if (m) g[m[1].toLowerCase()] = Number(m[2]); }
    return Number.isFinite(g.width) ? { x: g.x, y: g.y, w: g.width, h: g.height } : null;
  }

  async function frontmost(t) {
    const w = await xdo(['getactivewindow'], t);
    const id = firstLine(w.stdout);
    if (w.code !== 0 || !id) return null;
    const wins = await listWindows(t);
    const hit = wins.find((x) => String(Number(x.id)) === String(Number(id)));
    if (hit) return hit;
    const n = await xdo(['getwindowname', id], t);
    return { id, app: '', title: firstLine(n.stdout), pid: null };
  }

  /** All .desktop entries this user can launch: [{id, path, entry}]. Cached for the process. */
  let entriesCache = null;
  function desktopEntries() {
    if (entriesCache) return entriesCache;
    const out = []; const seen = new Set();
    for (const dir of DESKTOP_DIRS(env, homedir)) {
      let names = [];
      try { names = fsImpl.readdirSync(dir); } catch { continue; }
      for (const n of names) {
        if (!n.endsWith('.desktop') || seen.has(n)) continue;
        seen.add(n);
        try { out.push({ id: n, path: path.join(dir, n), entry: x11.parseDesktopEntry(fsImpl.readFileSync(path.join(dir, n), 'utf8')) }); } catch { /* skip */ }
      }
    }
    entriesCache = out;
    return out;
  }

  // ---- OCR ------------------------------------------------------------

  async function ocrWords(t) {
    const tess = whichImpl('tesseract');
    if (!tess) return { error: 'error: find_text/click_text need tesseract (sudo apt install tesseract-ocr). Use look_at_screen / click_where_vision_says instead.' };
    const s = await media.shot({ maxEdge: 4096 });
    if (s.error) return { error: s.error };
    const dir = fsImpl.mkdtempSync(path.join(os.tmpdir(), 'aanya-ocr-'));
    try {
      const img = path.join(dir, 'shot.png');
      fsImpl.writeFileSync(img, Buffer.from(s.image.data, 'base64'));
      const r = await run(tess, [img, '-', '--psm', '11', 'tsv'], t);
      if (r.code !== 0) return { error: `error: OCR failed: ${firstLine(r.stderr) || 'tesseract exited ' + r.code}` };
      const sx = s.screen && s.image.width ? s.screen.width / s.image.width : 1;
      const sy = s.screen && s.image.height ? s.screen.height / s.image.height : 1;
      return { words: x11.parseTesseractTsv(r.stdout, { scaleX: sx, scaleY: sy }) };
    } finally {
      try { fsImpl.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
    }
  }

  async function ocrMatches(needle, t) {
    const r = await ocrWords(t);
    if (r.error) return r;
    const q = String(needle || '').trim().toLowerCase();
    const seen = new Set(); const matches = [];
    for (const w of r.words) {
      if (!q) continue;
      if (String(w.text).toLowerCase().includes(q) || String(w.line).toLowerCase().includes(q)) {
        const key = `${w.cx},${w.cy}`;
        if (seen.has(key)) continue;
        seen.add(key); matches.push(w);
      }
    }
    return { matches, words: r.words };
  }

  // ---- the tool -------------------------------------------------------

  async function desktop_control(args = {}, ctx = {}) {
    const action = String(args.action || '').trim().toLowerCase();
    if (!ACTIONS.includes(action)) return errText(`error: unknown action '${args.action}'. Valid actions: ${ACTIONS.join(', ')}.`);
    const dry = args.dry_run === true;
    const t = Math.max(5, Number(ctx.timeoutS) || 60);

    switch (action) {
      case 'permission_status': {
        const session = x11.sessionType(env);
        return text(json({
          platform: 'linux', session, accessibility: 'n/a', screen_recording: 'granted',
          input: xd() ? 'xdotool' : 'missing', ocr: whichImpl('tesseract') ? 'tesseract' : 'missing', ui_tree: 'unsupported',
          note: session === 'wayland'
            ? 'Wayland session: global input and window queries are not available; only screenshots work.'
            : 'X11 session: input and window control through xdotool; text targets via OCR; no accessibility tree.',
        }));
      }

      case 'list_apps': {
        const wins = await listWindows(t);
        const apps = new Map();
        for (const w of wins) { const k = w.app || w.wmClass || w.title; if (!apps.has(k)) apps.set(k, { name: k, pid: w.pid, windows: 0 }); apps.get(k).windows += 1; }
        return text(json({ count: apps.size, apps: [...apps.values()] }));
      }

      case 'list_windows': {
        const wins = (await listWindows(t)).filter((w) => matchesApp(w, args.app_name));
        return text(json({ count: wins.length, windows: wins.map((w) => ({ id: w.id, app: w.app, title: w.title, pid: w.pid })) }));
      }

      case 'get_frontmost_app': {
        const f = await frontmost(t);
        if (!f) return errText('error: could not read the active window (is this an X11 session with xdotool installed?).');
        return text(json({ name: f.app, pid: f.pid, title: f.title, window_id: f.id }));
      }

      case 'activate_app': {
        if (!args.app_name) return errText('error: app_name is required.');
        let wins = (await listWindows(t)).filter((w) => matchesApp(w, args.app_name));
        if (args.window_title) { const wt = String(args.window_title).toLowerCase(); wins = wins.filter((w) => String(w.title).toLowerCase().includes(wt)); }
        if (!wins.length) return errText(`error: no window of '${args.app_name}' is open. Use launch_app first.`);
        if (dry) return text(`dry run: would bring ${args.app_name} ("${wins[0].title}") to the front; nothing was done.`);
        const r = await xdo(['windowactivate', '--sync', String(wins[0].id)], t);
        if (r.code !== 0) return failed(r, 'windowactivate');
        return text(json({ ok: true, action: 'activated', app: wins[0].app, pid: wins[0].pid, title: wins[0].title }));
      }

      case 'launch_app': {
        if (!args.app_name) return errText('error: app_name is required.');
        const open = (await listWindows(t)).find((w) => matchesApp(w, args.app_name));
        if (open) return text(json({ ok: true, action: 'already running (left in the background)', app: open.app, pid: open.pid }));
        const e = x11.pickDesktopEntry(desktopEntries(), args.app_name);
        const bin = e ? null : whichImpl(String(args.app_name).trim().toLowerCase());
        if (!e && !bin) return errText(`error: no application named '${args.app_name}' is installed (no .desktop entry or command by that name).`);
        if (dry) return text(`dry run: would launch ${e ? e.entry.name : bin} in the background; nothing was done.`);
        const gio = whichImpl('gio');
        let child;
        try {
          if (e && gio) child = spawn(gio, ['launch', e.path], { detached: true, stdio: 'ignore', env: cenv });
          else {
            const argv = e ? x11.splitExec(e.entry.exec) : [bin];
            child = spawn(argv[0], argv.slice(1), { detached: true, stdio: 'ignore', env: cenv });
          }
          if (child && typeof child.on === 'function') child.on('error', () => {});
          if (child && typeof child.unref === 'function') child.unref();
        } catch (err) {
          return errText(`error: could not launch ${args.app_name}: ${(err && err.message) || err}`);
        }
        return text(json({ ok: true, action: 'launched', app: e ? e.entry.name : path.basename(bin), note: 'launched in the background; it may take a moment to open a window.' }));
      }

      case 'read_ui_tree':
      case 'find_element':
      case 'click_element':
      case 'type_into_element':
        return errText(NO_TREE);

      case 'key_combo':
      case 'press_keyboard_shortcut': {
        if (!args.keys) return errText("error: keys is required (e.g. 'ctrl+s', 'alt+tab', 'enter').");
        const combo = x11.normCombo(args.keys);
        if (x11.DANGEROUS_COMBOS.includes(combo) && args.confirm !== true) {
          return errText(`refused: '${args.keys}' can close, lock or kill something — pass confirm=true if the user explicitly asked for it.`);
        }
        if (dry) return text(`dry run: would press ${args.keys}${args.app_name ? ` in ${args.app_name}` : ''}; nothing was done.`);
        if (args.app_name) {
          const w = (await listWindows(t)).find((x) => matchesApp(x, args.app_name));
          if (w) await xdo(['windowactivate', '--sync', String(w.id)], t);
        }
        const r = await xdo(['key', '--clearmodifiers', x11.xdotoolKey(args.keys)], t);
        if (r.code !== 0) return failed(r, 'key press');
        return text(json({ ok: true, pressed: x11.xdotoolKey(args.keys), note: 'cmd was sent as Ctrl (Linux).' }));
      }

      case 'move_mouse': {
        if (args.x == null || args.y == null) return errText('error: x and y are required.');
        if (dry) return text(`dry run: would move the mouse to (${args.x}, ${args.y}); nothing was done.`);
        const r = await xdo(['mousemove', String(Math.round(args.x)), String(Math.round(args.y))], t);
        if (r.code !== 0) return failed(r, 'mousemove');
        return text(json({ ok: true, moved_to: [Math.round(args.x), Math.round(args.y)] }));
      }

      case 'click_at': {
        if (args.x == null || args.y == null) return errText('error: x and y are required.');
        const button = String(args.button || 'left').toLowerCase();
        const btn = { left: '1', middle: '2', right: '3' }[button];
        if (!btn) return errText(`error: button must be left, middle or right, got '${args.button}'.`);
        const n = Math.max(1, Math.min(3, Number(args.clicks || 1)));
        if (dry) return text(`dry run: would ${button}-click at (${args.x}, ${args.y}); nothing was done.`);
        const r = await xdo(['mousemove', String(Math.round(args.x)), String(Math.round(args.y)), 'click', '--repeat', String(n), '--delay', '60', btn], t);
        if (r.code !== 0) return failed(r, 'click');
        return text(json({ ok: true, clicked_at: [Math.round(args.x), Math.round(args.y)], button, clicks: n }));
      }

      case 'type_text': {
        if (args.text == null) return errText('error: text is required.');
        if (dry) return text(`dry run: would type ${String(args.text).length} chars; nothing was done.`);
        const r = await xdo(['type', '--clearmodifiers', '--delay', '12', '--', String(args.text)], t);
        if (r.code !== 0) return failed(r, 'type');
        return text(json({ ok: true, typed_chars: String(args.text).length }));
      }

      case 'scroll': {
        const lines = Number(args.delta_y ?? args.clicks ?? 3);
        const n = Math.max(1, Math.min(50, Math.abs(Math.round(lines)) || 3));
        if (dry) return text(`dry run: would scroll ${lines} lines; nothing was done.`);
        const argv = [];
        if (args.x != null && args.y != null) argv.push('mousemove', String(Math.round(args.x)), String(Math.round(args.y)));
        argv.push('click', '--repeat', String(n), '--delay', '30', lines < 0 ? '4' : '5');
        const r = await xdo(argv, t);
        if (r.code !== 0) return failed(r, 'scroll');
        return text(json({ ok: true, scrolled: lines < 0 ? 'up' : 'down', times: n }));
      }

      case 'look_at_screen':
      case 'look_at_region': {
        const interactive = action === 'look_at_region' && String(args.region || 'full') !== 'full';
        const s = await media.shot({ interactive, timeoutMs: t * 1000 });
        if (s.error) return errText(s.error);
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            meta: meta({ context: await media.frontContext(), question: args.question || '', note: s.note || '', downscaled: s.downscaled, screen: s.screen, captured: s.captured }),
          },
        };
      }

      case 'look_at_window': {
        let wins = (await listWindows(t)).filter((w) => matchesApp(w, args.app_name));
        if (args.window_id != null) wins = wins.filter((w) => String(Number(w.id)) === String(Number(args.window_id)));
        if (args.window_title) { const wt = String(args.window_title).toLowerCase(); wins = wins.filter((w) => String(w.title || '').toLowerCase().includes(wt)); }
        const win = wins[0];
        if (!win) return errText(`error: no window matching ${json({ app_name: args.app_name, window_id: args.window_id, window_title: args.window_title })}.`);
        await xdo(['windowactivate', '--sync', String(win.id)], t);
        const g = await windowGeometry(String(win.id), t);
        const s = await media.shot({ timeoutMs: t * 1000 });
        if (s.error) return errText(s.error);
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            meta: meta({
              context: `Captured the screen with window "${win.title}" of ${win.app} in front${g ? ` (it occupies x=${g.x}, y=${g.y}, ${g.w}x${g.h} of the screen)` : ''}.`,
              question: args.question || '', screen: s.screen, captured: s.captured,
            }),
          },
        };
      }

      case 'click_where_vision_says': {
        if (!args.description) return errText('error: description is required (e.g. "the blue \'Sign in\' button near the top right").');
        const s = await media.shot({ timeoutMs: t * 1000 });
        if (s.error) return errText(s.error);
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            vision_request: { kind: 'click', description: String(args.description), dry_run: dry, button: 'left', clicks: 1 },
            meta: meta({ context: await media.frontContext(), screen: s.screen, captured: s.captured }),
          },
        };
      }

      case 'find_text': {
        if (!args.text) return errText('error: text is required.');
        const m = await ocrMatches(args.text, t);
        if (m.error) return errText(m.error);
        if (!m.matches.length) {
          const nearby = [...new Set(m.words.map((w) => String(w.text).slice(0, 24)))].sort().slice(0, 20).join(', ');
          return errText(`error: no on-screen text matching '${args.text}'. Text currently visible includes: ${nearby || '(none)'}.`);
        }
        return text(json({ query: args.text, count: m.matches.length, matches: m.matches.slice(0, 12).map((b) => ({ text: b.text, line: b.line, center: [b.cx, b.cy], box: [b.x, b.y, b.w, b.h] })) }));
      }

      case 'click_text': {
        if (!args.text) return errText('error: text is required.');
        const m = await ocrMatches(args.text, t);
        if (m.error) return errText(m.error);
        if (!m.matches.length) {
          const nearby = [...new Set(m.words.map((w) => String(w.text).slice(0, 24)))].sort().slice(0, 20).join(', ');
          return errText(`error: no on-screen text matching '${args.text}' to click. Visible text includes: ${nearby || '(none)'}. Try find_text, or look_at_screen.`);
        }
        const idx = Math.max(0, Number(args.occurrence || 0));
        if (idx >= m.matches.length) return errText(`error: only ${m.matches.length} match(es) for '${args.text}'; occurrence ${idx} is out of range.`);
        const b = m.matches[idx];
        const button = String(args.button || 'left').toLowerCase();
        if (!['left', 'right'].includes(button)) return errText(`error: button must be 'left' or 'right', got '${args.button}'.`);
        const n = Math.max(1, Number(args.clicks || 1));
        const where = `'${String(b.text).slice(0, 40)}' at (${b.cx}, ${b.cy})`;
        if (dry) return text(`dry run: would ${button}-click ${where}${m.matches.length > 1 ? ` (${m.matches.length} matches; clicking #${idx})` : ''}; nothing was done.`);
        const r = await xdo(['mousemove', String(b.cx), String(b.cy), 'click', '--repeat', String(n), '--delay', '60', button === 'right' ? '3' : '1'], t);
        if (r.code !== 0) return failed(r, 'click');
        return text(`ok: ${button}-clicked ${where} (OCR-precise)`);
      }

      default:
        return errText(`error: action '${action}' is not implemented on Linux yet.`);
    }
  }

  return { desktop_control, _listWindows: listWindows, _desktopEntries: desktopEntries };
}

/** The Linux stand-in for device-local's `local_tool` (desktop_control only). */
function createLinuxLocalTools(opts = {}) {
  const desktop = createLinuxDesktopControl(opts);
  async function local_tool(args = {}, ctx = {}) {
    const name = typeof args.name === 'string' ? args.name.trim() : '';
    if (name !== 'desktop_control') return { ok: false, error: `error: local tool '${name || '?'}' is not available on Linux` };
    const inner = args.arguments && typeof args.arguments === 'object' ? args.arguments : {};
    return desktop.desktop_control(inner, { timeoutS: args.timeout || ctx.timeoutS });
  }
  return { local_tool, _desktop: desktop };
}

module.exports = { createLinuxDesktopControl, createLinuxLocalTools, linuxDesktopAvailable, ACTIONS, NO_TREE };
