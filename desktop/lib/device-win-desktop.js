'use strict';

/**
 * Windows desktop_control — the device-side twin of the macOS tool
 * (orchestrator/tools/desktop_control.py), same action names and arguments,
 * so the brain's one `desktop_control` tool drives a Windows PC too.
 *
 * HYBRID, ACCESSIBILITY-FIRST (the same shape as the Mac tool):
 *   1. UI Automation (read_ui_tree / find_element / click_element /
 *      type_into_element / key_combo) — exact, cheap, no vision. AX role
 *      names from the Mac prompt ('AXButton') are accepted and mapped to UIA.
 *   2. On-device OCR (find_text / click_text, Windows.Media.Ocr) — precise
 *      text boxes, no vision model.
 *   3. Vision fallback — look_at_screen / look_at_window / look_at_region and
 *      click_where_vision_says. The device has no vision model, so these
 *      return the SCREENSHOT in the payload and the brain
 *      (device_exec.execute_desktop_control) runs the vision step, exactly
 *      like screen_capture already works; for click_where_vision_says the
 *      brain turns vision's normalized point into a click_at here.
 *
 * Payload: {text, is_error} like the Mac; plus {images, meta} for a look_at_*,
 * plus {vision_request} for click_where_vision_says. Nothing here needs the
 * aanya repo or Python — the helper is built-in Windows components, so a
 * downloaded app has it.
 */

const os = require('os');

const ACTIONS = Object.freeze([
  'permission_status', 'list_apps', 'list_windows', 'get_frontmost_app', 'activate_app', 'launch_app',
  'read_ui_tree', 'find_element', 'click_element', 'type_into_element', 'key_combo', 'press_keyboard_shortcut',
  'move_mouse', 'click_at', 'type_text', 'scroll',
  'look_at_screen', 'look_at_window', 'look_at_region', 'click_where_vision_says', 'find_text', 'click_text',
]);

// Shortcuts that log out / lock / kill unless the user explicitly confirmed.
const DANGEROUS_COMBOS = Object.freeze(['win+l', 'ctrl+alt+delete', 'ctrl+alt+del', 'alt+f4', 'ctrl+shift+escape', 'ctrl+shift+esc']);

const json = (o) => JSON.stringify(o);
const text = (t, extra = {}) => ({ ok: true, payload: { text: String(t), is_error: false, ...extra } });
const errText = (t) => ({ ok: true, payload: { text: String(t).startsWith('error') || String(t).startsWith('unsupported') ? String(t) : `error: ${t}`, is_error: true } });

/** Normalise a key combo for the danger check: 'cmd' is Ctrl on Windows. */
function normCombo(keys) {
  return String(keys || '').toLowerCase().split('+').map((k) => k.trim())
    .map((k) => ({ cmd: 'ctrl', command: 'ctrl', control: 'ctrl', opt: 'alt', option: 'alt', super: 'win', meta: 'win', return: 'enter', esc: 'escape' }[k] || k))
    .filter(Boolean).join('+');
}

function createWinDesktopControl(opts = {}) {
  const helper = opts.helper;
  if (!helper || typeof helper.call !== 'function') throw new Error('createWinDesktopControl needs a helper client');
  const hostname = opts.hostname || os.hostname();
  const now = opts.now || (() => new Date());

  const call = (op, args, timeoutS) => helper.call(op, args, { timeoutS });
  const fromHelper = (r, shape) => (r.ok ? text(json(shape(r))) : errText(r.error || 'error: the Windows desktop helper failed'));

  /** Screenshot (full or a window's rect) as a device-media style image entry. */
  async function shot(region, timeoutS) {
    const r = await call('screen_capture', { region, max_edge: 1568 }, timeoutS);
    if (!r.ok) return { error: r.error || 'error: screen capture failed' };
    return {
      image: { mime: 'image/png', data: r.png_b64, label: region ? 'window' : 'full-screen', width: r.width, height: r.height },
      screen: r.screen, captured: r.captured, downscaled: r.downscaled,
    };
  }

  async function frontContext() {
    const r = await call('frontmost', {}, 5);
    if (!r.ok || !r.app) return '';
    return `Frontmost app: ${r.app.name}${r.app.title ? ` — window "${r.app.title}"` : ''}`;
  }

  function meta(extra = {}) {
    return { host: hostname, platform: 'win32', captured_at: now().toISOString(), ...extra };
  }

  async function ocrMatches(needle) {
    const r = await call('ocr', {}, 60);
    if (!r.ok) return { error: r.error };
    const q = String(needle || '').trim().toLowerCase();
    const words = Array.isArray(r.words) ? r.words : [];
    // Match on the line text first (multi-word labels), then single words.
    const seen = new Set();
    const matches = [];
    for (const w of words) {
      const line = String(w.line || '').toLowerCase();
      const word = String(w.text || '').toLowerCase();
      if (!q) continue;
      if (word.includes(q) || line.includes(q)) {
        const key = `${w.cx},${w.cy}`;
        if (seen.has(key)) continue;
        seen.add(key);
        matches.push(w);
      }
    }
    return { matches, words };
  }

  async function desktop_control(args = {}, ctx = {}) {
    const action = String(args.action || '').trim().toLowerCase();
    if (!ACTIONS.includes(action)) {
      return errText(`error: unknown action '${args.action}'. Valid actions: ${ACTIONS.join(', ')}.`);
    }
    const dry = args.dry_run === true;
    const t = Math.max(5, Number(ctx.timeoutS) || 60);

    switch (action) {
      case 'permission_status':
        return text(json({ platform: 'win32', accessibility: 'granted', screen_recording: 'granted',
          note: 'Windows needs no Accessibility or Screen Recording permission for UI Automation, input or screenshots.' }));

      case 'list_apps':
        return fromHelper(await call('list_apps', {}, t), (r) => ({ count: (r.apps || []).length, apps: r.apps || [] }));

      case 'list_windows':
        return fromHelper(await call('list_windows', { app_name: args.app_name }, t), (r) => ({ count: (r.windows || []).length, windows: r.windows || [] }));

      case 'get_frontmost_app':
        return fromHelper(await call('frontmost', {}, t), (r) => r.app);

      case 'activate_app': {
        if (!args.app_name) return errText('error: app_name is required.');
        if (dry) return text(`dry run: would bring ${args.app_name} to the front; nothing was done.`);
        return fromHelper(await call('activate', { app_name: args.app_name, window_title: args.window_title }, t), (r) => ({ ok: true, action: 'activated', app: r.activated, pid: r.pid, title: r.title }));
      }

      case 'launch_app': {
        if (!args.app_name) return errText('error: app_name is required.');
        if (dry) return text(`dry run: would launch ${args.app_name} in the background; nothing was done.`);
        return fromHelper(await call('launch', { app_name: args.app_name }, t), (r) => (r.already_running
          ? { ok: true, action: 'already running (left in the background)', app: r.app, pid: r.pid }
          : { ok: true, action: 'launched', app: r.app, pid: r.pid, ...(r.note ? { note: r.note } : {}) }));
      }

      case 'read_ui_tree':
        return fromHelper(await call('ui_tree', {
          app_name: args.app_name, window_title: args.window_title,
          max_depth: args.max_depth, max_items: args.max_items,
        }, t), (r) => ({ app: r.app, pid: r.pid, count: r.count, truncated: r.truncated, elements: r.elements, ...(args.window_title ? { window_title: args.window_title } : {}) }));

      case 'find_element':
        return fromHelper(await call('find', {
          app_name: args.app_name, window_title: args.window_title, role: args.role, title: args.title,
          description: args.description, element_id: args.element_id, index: args.index,
        }, t), (r) => { const { id: _i, ok: _o, ...rest } = r; return { id: _i, ...rest }; });

      case 'click_element': {
        if (dry) return text(`dry run: would click the element matching ${json({ role: args.role, title: args.title, description: args.description, element_id: args.element_id })}; nothing was done.`);
        const r = await call('click_element', {
          app_name: args.app_name, window_title: args.window_title, role: args.role, title: args.title,
          description: args.description, element_id: args.element_id, index: args.index,
          button: args.button, clicks: args.clicks, silent: args.silent, activate: args.activate,
        }, t);
        if (!r.ok) return errText(r.error);
        const { id: _id, ok: _ok, ok2: _o2, ...rest } = r;
        return text(json({ ok: true, ...rest, id: _id }));
      }

      case 'type_into_element': {
        if (args.text == null) return errText('error: text is required.');
        if (dry) return text(`dry run: would type ${String(args.text).length} chars into the element matching ${json({ role: args.role, title: args.title, element_id: args.element_id })}; nothing was done.`);
        const r = await call('type_into', {
          app_name: args.app_name, window_title: args.window_title, role: args.role, title: args.title,
          description: args.description, element_id: args.element_id, index: args.index,
          text: String(args.text), silent: args.silent, activate: args.activate,
        }, t);
        if (!r.ok) return errText(r.error);
        const { id: _id, ok: _ok, ...rest } = r;
        return text(json({ ok: true, ...rest, id: _id }));
      }

      case 'key_combo':
      case 'press_keyboard_shortcut': {
        if (!args.keys) return errText("error: keys is required (e.g. 'ctrl+s', 'alt+tab', 'enter').");
        const combo = normCombo(args.keys);
        if (DANGEROUS_COMBOS.includes(combo) && args.confirm !== true) {
          return errText(`refused: '${args.keys}' can close, lock or kill something — pass confirm=true if the user explicitly asked for it.`);
        }
        if (dry) return text(`dry run: would press ${args.keys}${args.app_name ? ` in ${args.app_name}` : ''}; nothing was done.`);
        return fromHelper(await call('key_combo', { keys: args.keys, app_name: args.app_name }, t), (r) => ({ ok: true, pressed: r.pressed, note: 'cmd was sent as Ctrl (Windows).' }));
      }

      case 'move_mouse':
        if (args.x == null || args.y == null) return errText('error: x and y are required.');
        if (dry) return text(`dry run: would move the mouse to (${args.x}, ${args.y}); nothing was done.`);
        return fromHelper(await call('move_mouse', { x: args.x, y: args.y }, t), (r) => ({ ok: true, moved_to: r.moved_to }));

      case 'click_at':
        if (args.x == null || args.y == null) return errText('error: x and y are required.');
        if (dry) return text(`dry run: would ${args.button || 'left'}-click at (${args.x}, ${args.y}); nothing was done.`);
        return fromHelper(await call('click_at', { x: args.x, y: args.y, button: args.button, clicks: args.clicks }, t), (r) => ({ ok: true, clicked_at: r.clicked_at, button: r.button }));

      case 'type_text':
        if (args.text == null) return errText('error: text is required.');
        if (dry) return text(`dry run: would type ${String(args.text).length} chars; nothing was done.`);
        return fromHelper(await call('type_text', { text: String(args.text) }, t), (r) => ({ ok: true, typed_chars: r.typed_chars }));

      case 'scroll':
        if (dry) return text(`dry run: would scroll ${args.delta_y ?? 3} lines; nothing was done.`);
        return fromHelper(await call('scroll', { x: args.x, y: args.y, delta_y: args.delta_y, clicks: args.clicks }, t), (r) => ({ ok: true, scrolled: r.scrolled, times: r.times }));

      // ---- vision: the device ships pixels, the brain looks ----
      case 'look_at_screen':
      case 'look_at_region': {
        const s = await shot(null, t);
        if (s.error) return errText(s.error);
        const note = action === 'look_at_region' && String(args.region || 'full') !== 'full'
          ? 'Windows has no drag-to-select capture; the full screen was captured. ' : '';
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            meta: meta({ context: await frontContext(), question: args.question || '', note, downscaled: s.downscaled, screen: s.screen }),
          },
        };
      }

      case 'look_at_window': {
        const lw = await call('list_windows', { app_name: args.app_name }, t);
        if (!lw.ok) return errText(lw.error);
        let wins = lw.windows || [];
        if (args.window_id != null) wins = wins.filter((w) => Number(w.hwnd) === Number(args.window_id));
        if (args.window_title) { const wt = String(args.window_title).toLowerCase(); wins = wins.filter((w) => String(w.title || '').toLowerCase().includes(wt)); }
        const win = wins[0];
        if (!win) return errText(`error: no window matching ${json({ app_name: args.app_name, window_id: args.window_id, window_title: args.window_title })}.`);
        if (win.minimized) return errText(`error: the window "${win.title}" is minimized, so there is nothing on screen to capture. Activate it first.`);
        if (!(win.w > 0 && win.h > 0)) return errText('error: that window has no on-screen area to capture.');
        const s = await shot({ x: win.x, y: win.y, w: win.w, h: win.h }, t);
        if (s.error) return errText(s.error);
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            meta: meta({ context: `Captured window "${win.title}" of app ${win.app} (its on-screen area; other windows overlapping it may show).`, question: args.question || '', screen: s.screen }),
          },
        };
      }

      case 'click_where_vision_says': {
        if (!args.description) return errText('error: description is required (e.g. "the blue \'Sign in\' button near the top right").');
        const s = await shot(null, t);
        if (s.error) return errText(s.error);
        // The brain locates the target on this screenshot and then calls
        // desktop_control(click_at, x, y) back here with pixel coordinates.
        return {
          ok: true,
          payload: {
            text: '', is_error: false, images: [s.image],
            vision_request: { kind: 'click', description: String(args.description), dry_run: dry, button: 'left', clicks: 1 },
            meta: meta({ context: await frontContext(), screen: s.screen, captured: s.captured }),
          },
        };
      }

      case 'find_text': {
        if (!args.text) return errText('error: text is required.');
        const m = await ocrMatches(args.text);
        if (m.error) return errText(m.error);
        if (!m.matches.length) {
          const nearby = [...new Set(m.words.map((w) => String(w.text).slice(0, 24)))].sort().slice(0, 20).join(', ');
          return errText(`error: no on-screen text matching '${args.text}'. Text currently visible includes: ${nearby || '(none)'}.`);
        }
        return text(json({ query: args.text, count: m.matches.length, matches: m.matches.slice(0, 12).map((b) => ({ text: b.text, line: b.line, center: [b.cx, b.cy], box: [b.x, b.y, b.w, b.h] })) }));
      }

      case 'click_text': {
        if (!args.text) return errText('error: text is required.');
        const m = await ocrMatches(args.text);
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
        const r = await call('click_at', { x: b.cx, y: b.cy, button, clicks: n }, t);
        if (!r.ok) return errText(r.error);
        return text(`ok: ${button}-clicked ${where} (OCR-precise)`);
      }

      default:
        return errText(`error: action '${action}' is not implemented on Windows yet.`);
    }
  }

  return { desktop_control };
}

/**
 * The Windows stand-in for device-local's `local_tool` (which runs the repo's
 * Python on a Mac). The brain sends desktop_control as
 * local_tool {name:"desktop_control", arguments}; here it goes to the helper.
 */
function createWinLocalTools(opts = {}) {
  const desktop = createWinDesktopControl(opts);
  async function local_tool(args = {}, ctx = {}) {
    const name = typeof args.name === 'string' ? args.name.trim() : '';
    if (name !== 'desktop_control') {
      return { ok: false, error: `error: local tool '${name || '?'}' is not available on Windows` };
    }
    const inner = args.arguments && typeof args.arguments === 'object' ? args.arguments : {};
    return desktop.desktop_control(inner, { timeoutS: args.timeout || ctx.timeoutS });
  }
  return { local_tool };
}

module.exports = { createWinDesktopControl, createWinLocalTools, ACTIONS, DANGEROUS_COMBOS, normCombo };
