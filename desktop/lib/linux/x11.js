'use strict';

/**
 * Pure Linux desktop helpers: what the X11 / freedesktop tools print, parsed;
 * and what to ask them. Nothing here spawns a process, so every function is
 * unit-testable from the Mac CI box with captured output.
 *
 *   sessionType(env)          'x11' | 'wayland' | 'none'
 *   parseActiveWindowId()     xprop -root _NET_ACTIVE_WINDOW → '0x3a00007'
 *   parseXprop()              xprop -id … → {wmClass, title, pid}
 *   parseWmctrl()             wmctrl -lpx → windows
 *   XinputParser              streaming parser for `xinput test-xi2 --root`
 *   parseXmodmap()            xmodmap -pke → keycode → keysyms
 *   keysymToText()            'a' → 'a', 'space' → ' ', 'Return' → null
 *   parseMouseLocation()      xdotool getmouselocation --shell
 *   parseDisplayGeometry()    xdotool getdisplaygeometry
 *   parseTesseractTsv()       tesseract … tsv → word boxes
 *   xdotoolKey()              'cmd+s' → 'ctrl+s' (xdotool spelling)
 *   parseDesktopEntry()       a .desktop file → {name, exec, noDisplay, ...}
 *   pickDesktopEntry()        the best .desktop match for an app name
 */

/** Which display server owns the session. Wayland means no X11 input/props. */
function sessionType(env = process.env) {
  const t = String(env.XDG_SESSION_TYPE || '').trim().toLowerCase();
  if (t === 'wayland') return 'wayland';
  if (t === 'x11') return 'x11';
  if (env.WAYLAND_DISPLAY) return 'wayland';
  if (env.DISPLAY) return 'x11';
  return 'none';
}

/** `_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007` → '0x3a00007' (null when none). */
function parseActiveWindowId(text) {
  const m = /window id # (0x[0-9a-fA-F]+)/.exec(String(text || ''));
  if (!m) return null;
  return m[1] === '0x0' ? null : m[1];
}

/**
 * xprop -id <wid> WM_CLASS _NET_WM_NAME WM_NAME _NET_WM_PID →
 * { wmClass: ['google-chrome', 'Google-chrome'], title, pid }.
 */
function parseXprop(text) {
  const out = { wmClass: [], title: '', pid: null };
  for (const raw of String(text || '').split('\n')) {
    const line = raw.trim();
    let m;
    if ((m = /^WM_CLASS\(STRING\) = (.+)$/.exec(line))) {
      out.wmClass = [...m[1].matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((x) => x[1]);
    } else if ((m = /^_NET_WM_NAME\(UTF8_STRING\) = "((?:[^"\\]|\\.)*)"$/.exec(line))) {
      out.title = unescapeXprop(m[1]);
    } else if (!out.title && (m = /^WM_NAME\((?:STRING|UTF8_STRING|COMPOUND_TEXT)\) = "((?:[^"\\]|\\.)*)"$/.exec(line))) {
      out.title = unescapeXprop(m[1]);
    } else if ((m = /^_NET_WM_PID\(CARDINAL\) = (\d+)$/.exec(line))) {
      out.pid = Number(m[1]);
    }
  }
  return out;
}

function unescapeXprop(s) {
  return String(s).replace(/\\(["\\])/g, '$1').replace(/\\n/g, '\n');
}

/**
 * wmctrl -lpx: `0x03a00007  0 12345  google-chrome.Google-chrome  host  Title words`
 * → [{id, desktop, pid, wmClass, host, title}]. Sticky windows have desktop -1.
 */
function parseWmctrl(text) {
  const out = [];
  for (const raw of String(text || '').split('\n')) {
    const m = /^(0x[0-9a-fA-F]+)\s+(-?\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s*(.*)$/.exec(raw.trimEnd());
    if (!m) continue;
    out.push({ id: m[1], desktop: Number(m[2]), pid: Number(m[3]), wmClass: m[4], host: m[5], title: m[6] || '' });
  }
  return out;
}

// xinput test-xi2 event type numbers (XI2 raw events on the root window).
const XI_RAW = Object.freeze({ 13: 'RawKeyPress', 14: 'RawKeyRelease', 15: 'RawButtonPress', 16: 'RawButtonRelease', 17: 'RawMotion' });

/**
 * Streaming parser for `xinput test-xi2 --root`, which prints blocks like
 *     EVENT type 15 (RawButtonPress)
 *         device: 2 (10)
 *         detail: 1
 *         valuators: …
 * feed(chunk) returns the completed events seen so far: {kind:'key'|'button',
 * press:boolean, detail:number}. Motion events are dropped (they are noise for
 * a demonstration log; a click asks xdotool where the pointer is).
 */
class XinputParser {
  constructor() { this.buf = ''; this.cur = null; }

  feed(chunk) {
    this.buf += String(chunk);
    const events = [];
    let i;
    while ((i = this.buf.indexOf('\n')) >= 0) {
      const line = this.buf.slice(0, i);
      this.buf = this.buf.slice(i + 1);
      let m;
      if ((m = /^EVENT type (\d+) \((\w+)\)/.exec(line))) {
        this.cur = { type: Number(m[1]), name: XI_RAW[Number(m[1])] || m[2], detail: null };
      } else if (this.cur && (m = /^\s+detail:\s*(\d+)/.exec(line))) {
        this.cur.detail = Number(m[1]);
        const ev = this.cur;
        this.cur = null;
        if (ev.name === 'RawKeyPress' || ev.name === 'RawKeyRelease') {
          events.push({ kind: 'key', press: ev.name === 'RawKeyPress', detail: ev.detail });
        } else if (ev.name === 'RawButtonPress' || ev.name === 'RawButtonRelease') {
          events.push({ kind: 'button', press: ev.name === 'RawButtonPress', detail: ev.detail });
        }
      }
    }
    return events;
  }
}

/** xmodmap -pke: `keycode  38 = a A a A ae AE` → Map(38 → ['a','A','a','A','ae','AE']). */
function parseXmodmap(text) {
  const map = new Map();
  for (const raw of String(text || '').split('\n')) {
    const m = /^keycode\s+(\d+)\s*=\s*(.*)$/.exec(raw.trim());
    if (!m) continue;
    const syms = m[2].trim() ? m[2].trim().split(/\s+/) : [];
    map.set(Number(m[1]), syms);
  }
  return map;
}

const KEYSYM_TEXT = Object.freeze({
  space: ' ', period: '.', comma: ',', minus: '-', plus: '+', equal: '=', slash: '/', backslash: '\\',
  semicolon: ';', colon: ':', apostrophe: "'", quotedbl: '"', grave: '`', asciitilde: '~', exclam: '!',
  at: '@', numbersign: '#', dollar: '$', percent: '%', asciicircum: '^', ampersand: '&', asterisk: '*',
  parenleft: '(', parenright: ')', underscore: '_', bracketleft: '[', bracketright: ']', braceleft: '{',
  braceright: '}', less: '<', greater: '>', question: '?', bar: '|',
  KP_0: '0', KP_1: '1', KP_2: '2', KP_3: '3', KP_4: '4', KP_5: '5', KP_6: '6', KP_7: '7', KP_8: '8', KP_9: '9',
  KP_Decimal: '.', KP_Add: '+', KP_Subtract: '-', KP_Multiply: '*', KP_Divide: '/',
});
const MODIFIER_KEYSYMS = new Set([
  'Shift_L', 'Shift_R', 'Control_L', 'Control_R', 'Alt_L', 'Alt_R', 'Meta_L', 'Meta_R',
  'Super_L', 'Super_R', 'Hyper_L', 'Hyper_R', 'ISO_Level3_Shift', 'Mode_switch', 'Caps_Lock', 'Num_Lock',
]);

/** Modifier name for a keysym ('Control_L' → 'ctrl'), or null for a plain key. */
function modifierOf(sym) {
  if (!MODIFIER_KEYSYMS.has(sym)) return null;
  if (sym.startsWith('Shift')) return 'shift';
  if (sym.startsWith('Control')) return 'ctrl';
  if (sym.startsWith('Alt') || sym.startsWith('Meta')) return 'alt';
  if (sym.startsWith('Super') || sym.startsWith('Hyper')) return 'super';
  return 'lock';
}

/**
 * The text a keysym produces, or null for a non-printing key. `shift` picks
 * the second keysym of a keycode's list; a single-character keysym (`a`, `A`,
 * `1`, `é`) is itself. Unicode keysyms print as U+XXXX.
 */
function keysymToText(sym) {
  if (!sym) return null;
  if (sym.length === 1) return sym;
  if (Object.prototype.hasOwnProperty.call(KEYSYM_TEXT, sym)) return KEYSYM_TEXT[sym];
  const u = /^U\+?([0-9a-fA-F]{4,6})$/.exec(sym);
  if (u) return String.fromCodePoint(parseInt(u[1], 16));
  return null;
}

/** Keys that end a typed run (the Mac recorder logs them as "key" events). */
const FLUSH_KEYSYMS = Object.freeze({ Return: 'return', KP_Enter: 'return', Tab: 'tab', Escape: 'escape' });

/** xdotool getmouselocation --shell → {x, y, screen, window}. */
function parseMouseLocation(text) {
  const out = {};
  for (const line of String(text || '').split('\n')) {
    const m = /^(X|Y|SCREEN|WINDOW)=(\d+)/.exec(line.trim());
    if (m) out[m[1].toLowerCase()] = Number(m[2]);
  }
  return Number.isFinite(out.x) && Number.isFinite(out.y) ? out : null;
}

/** xdotool getdisplaygeometry → "1920 1080" → {width, height}. */
function parseDisplayGeometry(text) {
  const m = /^(\d+)\s+(\d+)/.exec(String(text || '').trim());
  return m ? { width: Number(m[1]), height: Number(m[2]) } : null;
}

/**
 * tesseract <img> - tsv → words with pixel boxes (level 5 rows), each with the
 * text of its line, in the same shape the Windows OCR path returns:
 * {text, line, x, y, w, h, cx, cy}. Coordinates are in the image's pixels;
 * callers scale by (screen / captured) when the capture was downscaled.
 */
function parseTesseractTsv(text, { scaleX = 1, scaleY = 1, offsetX = 0, offsetY = 0 } = {}) {
  const rows = String(text || '').split('\n').map((l) => l.split('\t'));
  const header = rows.shift() || [];
  const col = (name) => header.indexOf(name);
  const ci = { level: col('level'), block: col('block_num'), par: col('par_num'), line: col('line_num'),
    left: col('left'), top: col('top'), width: col('width'), height: col('height'), conf: col('conf'), text: col('text') };
  if (ci.level < 0 || ci.text < 0) return [];
  const words = [];
  for (const r of rows) {
    if (r.length <= ci.text || Number(r[ci.level]) !== 5) continue;
    const t = String(r[ci.text] || '').trim();
    if (!t || Number(r[ci.conf]) < 0) continue;
    const x = Number(r[ci.left]); const y = Number(r[ci.top]); const w = Number(r[ci.width]); const h = Number(r[ci.height]);
    words.push({ text: t, lineKey: `${r[ci.block]}.${r[ci.par]}.${r[ci.line]}`, x, y, w, h });
  }
  const lines = new Map();
  for (const w of words) lines.set(w.lineKey, [...(lines.get(w.lineKey) || []), w.text]);
  return words.map((w) => {
    const x = Math.round(offsetX + w.x * scaleX); const y = Math.round(offsetY + w.y * scaleY);
    const ww = Math.round(w.w * scaleX); const hh = Math.round(w.h * scaleY);
    return { text: w.text, line: lines.get(w.lineKey).join(' '), x, y, w: ww, h: hh, cx: Math.round(x + ww / 2), cy: Math.round(y + hh / 2) };
  });
}

// xdotool spellings. 'cmd' means Ctrl on a PC keyboard, like the Windows port.
const XDO_MODS = Object.freeze({ cmd: 'ctrl', command: 'ctrl', control: 'ctrl', ctrl: 'ctrl', opt: 'alt', option: 'alt', alt: 'alt', shift: 'shift', win: 'super', meta: 'super', super: 'super' });
const XDO_KEYS = Object.freeze({
  return: 'Return', enter: 'Return', esc: 'Escape', escape: 'Escape', tab: 'Tab', space: 'space', backspace: 'BackSpace', delete: 'Delete',
  del: 'Delete', up: 'Up', down: 'Down', left: 'Left', right: 'Right', home: 'Home', end: 'End', pageup: 'Prior', pagedown: 'Next',
  insert: 'Insert', printscreen: 'Print', menu: 'Menu', capslock: 'Caps_Lock',
});

/** 'cmd+shift+s' → 'ctrl+shift+s'; 'enter' → 'Return'; 'f5' → 'F5'. */
function xdotoolKey(combo) {
  const parts = String(combo || '').split('+').map((k) => k.trim()).filter(Boolean);
  if (!parts.length) return '';
  const mods = []; let key = '';
  for (const p of parts) {
    const low = p.toLowerCase();
    if (XDO_MODS[low]) { if (!mods.includes(XDO_MODS[low])) mods.push(XDO_MODS[low]); continue; }
    if (XDO_KEYS[low]) key = XDO_KEYS[low];
    else if (/^f\d{1,2}$/.test(low)) key = low.toUpperCase();
    else key = p.length === 1 ? p : p;
  }
  if (!key) key = mods.pop() === 'super' ? 'super' : (mods.length ? mods.pop() : '');
  return [...mods, key].filter(Boolean).join('+');
}

/** The combo in the danger-check spelling: modifiers normalised, lowercase. */
function normCombo(combo) {
  return xdotoolKey(combo).toLowerCase().replace(/\bprior\b/, 'pageup').replace(/\bnext\b/, 'pagedown');
}

// Shortcuts that log out / lock / kill unless the user explicitly confirmed.
const DANGEROUS_COMBOS = Object.freeze(['super+l', 'ctrl+alt+l', 'ctrl+alt+delete', 'ctrl+alt+backspace', 'alt+f4', 'ctrl+alt+t+q']);

/**
 * A freedesktop .desktop file's [Desktop Entry] → {name, genericName, exec,
 * noDisplay, hidden, type, startupWMClass, icon}. Exec has its %-codes removed.
 */
function parseDesktopEntry(text) {
  const out = { name: '', genericName: '', exec: '', noDisplay: false, hidden: false, type: '', startupWMClass: '', icon: '', keywords: '' };
  let inEntry = false;
  for (const raw of String(text || '').split('\n')) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    if (line.startsWith('[')) { inEntry = line === '[Desktop Entry]'; continue; }
    if (!inEntry) continue;
    const eq = line.indexOf('=');
    if (eq < 0) continue;
    const k = line.slice(0, eq).trim(); const v = line.slice(eq + 1).trim();
    if (k === 'Name') out.name = v;
    else if (k === 'GenericName') out.genericName = v;
    else if (k === 'Exec') out.exec = v.replace(/\s%[a-zA-Z]/g, '').trim();
    else if (k === 'NoDisplay') out.noDisplay = v.toLowerCase() === 'true';
    else if (k === 'Hidden') out.hidden = v.toLowerCase() === 'true';
    else if (k === 'Type') out.type = v;
    else if (k === 'StartupWMClass') out.startupWMClass = v;
    else if (k === 'Icon') out.icon = v;
    else if (k === 'Keywords') out.keywords = v;
  }
  return out;
}

const _fold = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '');

/**
 * Pick the application matching `name` from parsed entries [{id, path, entry}]:
 * exact Name, then id, then a Name/StartupWMClass/Exec containing the query.
 * Only Type=Application entries that are not hidden.
 */
function pickDesktopEntry(entries, name) {
  const q = _fold(name);
  if (!q) return null;
  const apps = (entries || []).filter((e) => e && e.entry && e.entry.type === 'Application' && !e.entry.hidden && e.entry.exec);
  const score = (e) => {
    const n = _fold(e.entry.name); const id = _fold(String(e.id || '').replace(/\.desktop$/, ''));
    const cls = _fold(e.entry.startupWMClass); const exe = _fold((e.entry.exec.split(/\s+/)[0] || '').split('/').pop());
    const hidden = e.entry.noDisplay; // launchable but not in menus (helpers, "remote desktop" shims)
    if (n === q) return hidden ? 7 : 9;
    if (id === q || cls === q || exe === q) return hidden ? 6 : 8;
    const wordStart = String(e.entry.name || '').toLowerCase().split(/[^a-z0-9]+/).some((w) => w && w === q);
    if (wordStart) return hidden ? 3 : 6;      // "chrome" → "Google Chrome"
    if (n.startsWith(q)) return hidden ? 2 : 5;
    if (n.includes(q) || id.includes(q) || _fold(e.entry.genericName).includes(q) || _fold(e.entry.keywords).includes(q)) return hidden ? 1 : 3;
    return 0;
  };
  let best = null; let bestScore = 0;
  for (const e of apps) { const s = score(e); if (s > bestScore) { best = e; bestScore = s; } }
  return best;
}

/** Split an Exec= line into argv (double/single quotes honoured, \\ escapes). */
function splitExec(exec) {
  const out = []; let cur = ''; let q = null; let has = false;
  const s = String(exec || '');
  for (let i = 0; i < s.length; i += 1) {
    const c = s[i];
    if (q) {
      if (c === q) q = null;
      else if (c === '\\' && q === '"' && i + 1 < s.length) { cur += s[i + 1]; i += 1; }
      else cur += c;
    } else if (c === '"' || c === "'") { q = c; has = true; }
    else if (/\s/.test(c)) { if (has || cur) { out.push(cur); cur = ''; has = false; } }
    else if (c === '\\' && i + 1 < s.length) { cur += s[i + 1]; i += 1; }
    else cur += c;
  }
  if (has || cur) out.push(cur);
  return out;
}

/** The app name xprop/wmctrl give (WM_CLASS class part), made presentable. */
function appNameFromClass(wmClass) {
  const raw = Array.isArray(wmClass) ? (wmClass[1] || wmClass[0] || '') : String(wmClass || '').split('.').pop();
  const s = String(raw || '').replace(/[-_]+/g, ' ').trim();
  return s ? s.replace(/\b\w/g, (c) => c.toUpperCase()) : '';
}

module.exports = {
  sessionType, parseActiveWindowId, parseXprop, parseWmctrl, XinputParser, parseXmodmap, keysymToText, modifierOf,
  FLUSH_KEYSYMS, parseMouseLocation, parseDisplayGeometry, parseTesseractTsv, xdotoolKey, normCombo, DANGEROUS_COMBOS,
  parseDesktopEntry, pickDesktopEntry, splitExec, appNameFromClass, XI_RAW,
};
