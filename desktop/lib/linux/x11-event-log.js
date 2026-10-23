'use strict';

/**
 * The Linux half of the teach-mode event log: what the user did while
 * demonstrating, as the same JSON lines the Mac recorder writes
 * (orchestrator/learn/recorder/main.swift), so the brain's pipeline
 * (timeline.py, privacy.py, ground.py) needs no Linux branch:
 *
 *   {"type":"start","t_ms":0}
 *   {"type":"app","t_ms":…,"bundle_id":"google-chrome","name":"Google Chrome"}
 *   {"type":"window","t_ms":…,"title":"Inbox - Chrome","bundle_id":"google-chrome"}
 *   {"type":"url","t_ms":…,"url":"https://…","title":"…","bundle_id":"…"}  (automation Chrome only)
 *   {"type":"click","t_ms":…,"x":..,"y":..,"button":"left","app":"…","window":"…"}
 *   {"type":"typed","t_ms":…,"text":"…","secure":false,"field":"","end":"click|return|…","length":n}
 *   {"type":"key","t_ms":…,"key":"return|tab|escape"}
 *   {"type":"shortcut","t_ms":…,"keys":"ctrl+s"}
 *   {"type":"warning","t_ms":…,"what":"…"}
 *   {"type":"stop","t_ms":…}
 *
 * Sources, X11 only (none of this exists on Wayland without compositor help):
 *   xprop -spy -root _NET_ACTIVE_WINDOW   → app / window changes
 *   xinput test-xi2 --root                → raw key + button events
 *   xmodmap -pke (once)                   → keycode → keysym, for typed text
 *   xdotool getmouselocation              → where a click landed
 *   http://127.0.0.1:9222/json            → the URL when the active window is
 *                                           aanya's own automation Chrome
 *
 * Privacy: X11 has no "secure field" signal, so a typed run is redacted here
 * when the active window title looks like a sign-in / password prompt; the
 * brain redacts again (OTP-shaped runs, high-entropy tokens, secret-looking
 * field names) before anything is stored. Narrated passwords are the user's
 * call — the docs say not to.
 *
 * Every seam is injectable: tests drive it with fake spawns and a fixed clock.
 */

const http = require('http');
const x11 = require('./x11');

const TYPED_IDLE_MS = 1500;      // a pause this long ends a typed run
const TYPED_MAX = 500;           // like the Mac recorder: text runs are capped
const SECURE_TITLE_RE = /password|passcode|sign in|log ?in|login|2fa|two-factor|verification|authenticat|otp|pin\b/i;

function createX11EventLog({
  spawn, env = process.env, writeLine, now = () => Date.now(), t0 = now(), httpGet = defaultHttpGet,
  cdpUrl = 'http://127.0.0.1:9222', which = require('./screen').which, log = () => {}, timers = { setTimeout, clearTimeout },
} = {}) {
  const t = () => Math.max(0, Math.round(now() - t0));
  const emit = (type, data = {}) => { try { writeLine({ type, t_ms: t(), ...data }); } catch { /* ignore */ } };
  const bins = {
    xprop: which('xprop', { env }), xinput: which('xinput', { env }), xmodmap: which('xmodmap', { env }), xdotool: which('xdotool', { env }),
  };
  const children = [];
  let keymap = new Map();
  const mods = new Set();
  let active = { id: null, app: '', bundle_id: '', title: '' };
  let typed = { text: '', field: '', startedAt: 0, timer: null, secure: false };
  let eventCount = 0;
  let stopped = false;
  const count = () => eventCount;
  const write = (type, data) => { eventCount += 1; emit(type, data); };

  function spawnTool(bin, args, onStdout) {
    let p;
    try { p = spawn(bin, args, { env, stdio: ['ignore', 'pipe', 'pipe'] }); } catch (err) { log(`${bin}: ${err.message || err}`); return null; }
    children.push(p);
    if (p.stdout) p.stdout.on('data', (d) => { if (!stopped) onStdout(String(d)); });
    if (p.stderr) p.stderr.on('data', () => {});
    p.on('error', (e) => log(`${bin}: ${e.message || e}`));
    return p;
  }

  // ---- typed text --------------------------------------------------------
  function flushTyped(reason) {
    if (typed.timer) { timers.clearTimeout(typed.timer); typed.timer = null; }
    if (!typed.text) return;
    const text = typed.text; typed.text = '';
    if (typed.secure) write('typed', { text: '<redacted>', length: text.length, secure: true, field: typed.field, end: reason });
    else write('typed', { text: text.slice(0, TYPED_MAX), length: text.length, secure: false, field: typed.field, end: reason });
    typed.field = '';
  }
  function addTyped(ch) {
    if (!typed.text) { typed.secure = SECURE_TITLE_RE.test(active.title || ''); typed.field = typed.secure ? 'password?' : ''; }
    typed.text += ch;
    if (typed.timer) timers.clearTimeout(typed.timer);
    typed.timer = timers.setTimeout(() => flushTyped('pause'), TYPED_IDLE_MS);
  }

  // ---- keys & buttons -------------------------------------------------------
  const xi = new x11.XinputParser();
  function onKey({ press, detail }) {
    const syms = keymap.get(detail) || [];
    const base = syms[0] || '';
    const mod = x11.modifierOf(base);
    if (mod) { if (press) mods.add(mod); else mods.delete(mod); return; }
    if (!press) return;
    const held = [...mods].filter((m) => m !== 'shift' && m !== 'lock');
    if (held.length) {
      flushTyped('shortcut');
      const keyName = x11.keysymToText(base) || base || `key${detail}`;
      write('shortcut', { keys: [...held, keyName.toLowerCase()].join('+') });
      return;
    }
    if (x11.FLUSH_KEYSYMS[base]) { flushTyped(x11.FLUSH_KEYSYMS[base]); write('key', { key: x11.FLUSH_KEYSYMS[base] }); return; }
    if (base === 'BackSpace') { if (typed.text) typed.text = typed.text.slice(0, -1); return; }
    const sym = mods.has('shift') && syms[1] ? syms[1] : base;
    const ch = x11.keysymToText(sym);
    if (ch) addTyped(ch);
  }
  async function onButton({ press, detail }) {
    if (!press || detail > 3) return; // 4/5 are the scroll wheel
    flushTyped('click');
    let pos = null;
    if (bins.xdotool) {
      try {
        const out = await collect(spawn(bins.xdotool, ['getmouselocation', '--shell'], { env, stdio: ['ignore', 'pipe', 'ignore'] }));
        pos = x11.parseMouseLocation(out);
      } catch { pos = null; }
    }
    write('click', { x: pos ? pos.x : null, y: pos ? pos.y : null, button: detail === 3 ? 'right' : (detail === 2 ? 'middle' : 'left'), app: active.app, window: active.title });
  }

  // ---- active window -------------------------------------------------------
  async function onActiveWindow(id) {
    if (!id || id === active.id || !bins.xprop) return;
    let info;
    try { info = x11.parseXprop(await collect(spawn(bins.xprop, ['-id', id, 'WM_CLASS', '_NET_WM_NAME', 'WM_NAME', '_NET_WM_PID'], { env, stdio: ['ignore', 'pipe', 'ignore'] }))); } catch { return; }
    const bundle = (info.wmClass[0] || info.wmClass[1] || '').toLowerCase();
    const app = x11.appNameFromClass(info.wmClass) || info.title;
    if (!bundle && !info.title) return;
    flushTyped('focus');
    const appChanged = bundle !== active.bundle_id;
    active = { id, app, bundle_id: bundle, title: info.title || '' };
    if (appChanged) write('app', { bundle_id: bundle, name: app });
    write('window', { title: active.title.slice(0, 200), bundle_id: bundle });
    if (/chrome|chromium|brave|edge|vivaldi/.test(bundle)) await noteUrl();
  }

  /** URL of the active tab when the window belongs to aanya's own Chrome (CDP on). */
  async function noteUrl() {
    try {
      const body = await httpGet(`${cdpUrl}/json`, 1500);
      const pages = JSON.parse(body || '[]');
      const title = active.title.replace(/ [-–] (Google Chrome|Chromium|Brave|Microsoft Edge|Vivaldi).*$/, '').trim();
      const page = (Array.isArray(pages) ? pages : []).find((p) => p && p.type === 'page' && p.url && String(p.title || '').trim() === title);
      if (page) write('url', { url: page.url, title: String(page.title || '').slice(0, 200), bundle_id: active.bundle_id });
    } catch { /* not our browser, or no CDP: the window title is what we know */ }
  }

  let xpropBuf = '';
  let xinputStarted = false;

  async function start() {
    emit('start', {});
    if (!bins.xprop || !bins.xinput) {
      write('warning', { what: 'no_x11_input_tools', missing: [!bins.xprop && 'xprop', !bins.xinput && 'xinput'].filter(Boolean) });
      return { event_tap: false, window_watch: !!bins.xprop };
    }
    if (bins.xmodmap) {
      try { keymap = x11.parseXmodmap(await collect(spawn(bins.xmodmap, ['-pke'], { env, stdio: ['ignore', 'pipe', 'ignore'] }))); } catch { keymap = new Map(); }
    }
    // the window in front right now
    try { await onActiveWindow(x11.parseActiveWindowId(await collect(spawn(bins.xprop, ['-root', '_NET_ACTIVE_WINDOW'], { env, stdio: ['ignore', 'pipe', 'ignore'] })))); } catch { /* ignore */ }
    spawnTool(bins.xprop, ['-spy', '-root', '_NET_ACTIVE_WINDOW'], (chunk) => {
      xpropBuf += chunk;
      let i;
      while ((i = xpropBuf.indexOf('\n')) >= 0) {
        const line = xpropBuf.slice(0, i); xpropBuf = xpropBuf.slice(i + 1);
        const id = x11.parseActiveWindowId(line);
        if (id) onActiveWindow(id).catch(() => {});
      }
    });
    const p = spawnTool(bins.xinput, ['test-xi2', '--root'], (chunk) => {
      for (const ev of xi.feed(chunk)) {
        if (ev.kind === 'key') onKey(ev);
        else onButton(ev).catch(() => {});
      }
    });
    xinputStarted = !!p;
    return { event_tap: xinputStarted, window_watch: true };
  }

  function stop() {
    stopped = true;
    flushTyped('stop');
    emit('stop', {});
    for (const c of children) { try { c.kill('SIGTERM'); } catch { /* ignore */ } }
    children.length = 0;
  }

  return { start, stop, count, _state: () => ({ active, mods: [...mods], typed: typed.text }), _feedXinput: (chunk) => xi.feed(chunk).forEach((ev) => (ev.kind === 'key' ? onKey(ev) : onButton(ev))) , _onActiveWindow: onActiveWindow, _setKeymap: (m) => { keymap = m; } };
}

function collect(child) {
  return new Promise((resolve, reject) => {
    let out = '';
    if (!child || !child.stdout) { resolve(''); return; }
    child.stdout.on('data', (d) => { out += String(d); });
    child.on('error', reject);
    child.on('close', () => resolve(out));
  });
}

function defaultHttpGet(url, timeoutMs) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, { timeout: timeoutMs }, (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (d) => { body += d; });
      res.on('end', () => resolve(body));
    });
    req.on('timeout', () => { req.destroy(new Error('timeout')); });
    req.on('error', reject);
  });
}

module.exports = { createX11EventLog, SECURE_TITLE_RE, TYPED_IDLE_MS };
