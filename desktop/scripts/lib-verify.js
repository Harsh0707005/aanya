'use strict';

/**
 * Shared plumbing for the CDP verification scripts that drive the REAL
 * Electron app on an ISOLATED profile (see verify-sidebars-and-embeds.js):
 *   - fixtures: real PNG / PDF / ZIP / text bytes generated in-process
 *   - a small stub aanya server (HTTP + WS) that serves them, so the app's real
 *     IPC -> HTTP -> base64 path is exercised (nothing about filesFetch is mocked)
 *   - launch / quit of the app with CFFIXED_USER_HOME pointing into a temp dir
 *   - a minimal CDP client (Runtime.evaluate, real mouse / key input, screenshots)
 *   - a PNG decoder so palette checks read the actual rendered pixels
 *
 * Not part of the shipped app (scripts/** is excluded from the build).
 */

const { spawn } = require('child_process');
const fs = require('fs');
const http = require('http');
const path = require('path');
const zlib = require('zlib');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ── fixtures ────────────────────────────────────────────────────────────
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();
function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(td));
  return Buffer.concat([len, td, crc]);
}

/** A real w×h RGBA PNG. paint(x, y) -> [r,g,b]. */
function makePng(w, h, paint) {
  const raw = Buffer.alloc((w * 4 + 1) * h);
  for (let y = 0; y < h; y++) {
    const row = y * (w * 4 + 1);
    raw[row] = 0;
    for (let x = 0; x < w; x++) {
      const [r, g, b] = paint(x, y);
      const o = row + 1 + x * 4;
      raw[o] = r; raw[o + 1] = g; raw[o + 2] = b; raw[o + 3] = 255;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0);
  ihdr.writeUInt32BE(h, 4);
  ihdr[8] = 8; ihdr[9] = 6; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk('IHDR', ihdr),
    pngChunk('IDAT', zlib.deflateSync(raw)),
    pngChunk('IEND', Buffer.alloc(0)),
  ]);
}

/** A bar chart: cream field, amber bars, dark axis — visibly "an image", not a flat fill. */
function makeChartPng(w, h, seed) {
  const bars = [0.42, 0.68, 0.55, 0.9, 0.62].map((v, i) => Math.min(0.95, v * (0.8 + ((seed + i) % 3) * 0.12)));
  const bw = Math.floor(w / 9);
  return makePng(w, h, (x, y) => {
    const base = h - 28;
    if (y >= base && y < base + 3) return [46, 40, 30];
    if (x > 24 && y < base) {
      const i = Math.floor((x - 24) / (bw * 1.6));
      const within = (x - 24) % Math.floor(bw * 1.6);
      if (i < bars.length && within < bw) {
        const top = base - Math.floor((base - 24) * bars[i]);
        if (y >= top) return [200 - i * 9, 128 - i * 6, 52 + i * 4];
      }
    }
    // faint grid
    if (y % 50 === 0 && x > 24) return [232, 224, 208];
    return [246, 241, 231];
  });
}

function makePdf() {
  const lines = [
    'BT /F1 26 Tf 72 700 Td (Quarterly report) Tj ET',
    'BT /F1 13 Tf 72 664 Td (Revenue up 12 percent quarter over quarter.) Tj ET',
    'BT /F1 13 Tf 72 644 Td (Three launches shipped; two slipped to Q4.) Tj ET',
    '0.66 0.39 0.12 rg 72 560 90 60 re f',
    '0.83 0.64 0.36 rg 176 560 90 90 re f',
    '0.36 0.45 0.27 rg 280 560 90 40 re f',
  ];
  const stream = lines.join('\n');
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
    `<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
  ];
  let out = '%PDF-1.4\n';
  const offsets = [];
  objs.forEach((o, i) => {
    offsets.push(out.length);
    out += `${i + 1} 0 obj\n${o}\nendobj\n`;
  });
  const xref = out.length;
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n`;
  for (const off of offsets) out += `${String(off).padStart(10, '0')} 00000 n \n`;
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(out, 'latin1');
}

function makeZip(name, content) {
  const data = Buffer.from(content);
  const nm = Buffer.from(name);
  const crc = crc32(data);
  const local = Buffer.alloc(30);
  local.writeUInt32LE(0x04034b50, 0); local.writeUInt16LE(20, 4); local.writeUInt32LE(crc, 14);
  local.writeUInt32LE(data.length, 18); local.writeUInt32LE(data.length, 22); local.writeUInt16LE(nm.length, 26);
  const central = Buffer.alloc(46);
  central.writeUInt32LE(0x02014b50, 0); central.writeUInt16LE(20, 4); central.writeUInt16LE(20, 6);
  central.writeUInt32LE(crc, 16); central.writeUInt32LE(data.length, 20); central.writeUInt32LE(data.length, 24);
  central.writeUInt16LE(nm.length, 28);
  const localPart = Buffer.concat([local, nm, data]);
  const centralPart = Buffer.concat([central, nm]);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0); eocd.writeUInt16LE(1, 8); eocd.writeUInt16LE(1, 10);
  eocd.writeUInt32LE(centralPart.length, 12); eocd.writeUInt32LE(localPart.length, 16);
  return Buffer.concat([localPart, centralPart, eocd]);
}

const NOTES_MD = `# Q3 planning notes

A short **markdown** note with a list, a table and a code block.

## What shipped
- Faster sync for large conversations
- A new *Opened* panel for files
- Resizable sidebars

## Numbers
| Metric | Q2 | Q3 |
| --- | ---: | ---: |
| Active users | 1,204 | 1,391 |
| Median reply (s) | 4.1 | 3.4 |

\`\`\`python
def total(rows):
    return sum(r["amount"] for r in rows)
\`\`\`

See the [roadmap](https://example.com/roadmap) for what is next.
`;

const SERVER_PY = `"""Tiny status server used in the demo."""
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

STARTED = time.time()
LONG_LINE = "${'alpha-beta-gamma-delta '.repeat(14)}"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "uptime": round(time.time() - STARTED, 2)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(port: int = 8080) -> None:
    server = HTTPServer(("127.0.0.1", port), Handler)
    print("listening on", port, LONG_LINE)
    server.serve_forever()


if __name__ == "__main__":
    main()
`;

const DATA_JSON = JSON.stringify({
  report: 'Q3', currency: 'USD',
  rows: [{ region: 'EMEA', amount: 41200 }, { region: 'APAC', amount: 38750 }, { region: 'AMER', amount: 65210 }],
  flags: { audited: true, draft: false },
}, null, 2);

function makeBuildLog() {
  const out = [];
  for (let i = 1; i <= 5200; i++) out.push(`[${String(i).padStart(4, '0')}] step ${i % 17} ok — compiled module-${i % 91}.js in ${(i % 13) + 2} ms`);
  return out.join('\n');
}

function buildFixtures() {
  const f = {};
  const add = (id, filename, type, body, disposition) => {
    f[id] = { id, filename, type, body: Buffer.isBuffer(body) ? body : Buffer.from(body), disposition };
  };
  add('f-chart', 'chart.png', 'image/png', makeChartPng(640, 400, 1), 'inline');
  add('f-mock', 'mockup.png', 'image/png', makeChartPng(520, 520, 2), 'inline');
  add('f-notes', 'notes.md', 'text/markdown', NOTES_MD, 'attachment');
  add('f-report', 'report.pdf', 'application/pdf', makePdf(), 'inline');
  add('f-server', 'server.py', 'text/x-python', SERVER_PY, 'attachment');
  add('f-data', 'data.json', 'application/json', DATA_JSON, 'attachment');
  add('f-zip', 'archive.zip', 'application/zip', makeZip('hello.txt', 'hello'), 'attachment');
  add('f-heic', 'photo.heic', 'image/heic', Buffer.concat([Buffer.from([0, 0, 0, 24]), Buffer.from('ftypheic'), Buffer.alloc(64, 1)]), 'attachment');
  add('f-log', 'build.log', 'text/plain', makeBuildLog(), 'attachment');
  add('f-bin', 'model.bin', 'application/octet-stream', Buffer.from([0, 1, 2, 3, 0, 0, 255, 254]), 'attachment');
  for (let i = 1; i <= 14; i++) {
    const n = String(i).padStart(2, '0');
    add(`f-small-${n}`, `field-notes-${n}.txt`, 'text/plain', `Small file ${n}\n${'lorem ipsum dolor sit amet\n'.repeat(4)}`, 'attachment');
  }
  return f;
}

function meta(f) {
  return { id: f.id, filename: f.filename, content_type: f.type, size: f.body.length };
}

function buildConversations(fx) {
  const iso = (s) => `2026-09-25T${s}:00Z`;
  const c1 = {
    id: 'c-quarterly', title: 'Quarterly report review', updated_at: iso('09:20'), kind: 'conversation',
    messages: [
      {
        id: 'ex-q1', created_at: iso('09:14'),
        query: 'Here is the chart and my planning notes — can you look them over?',
        user_attachments: [meta(fx['f-chart']), meta(fx['f-notes'])],
        response: 'Thanks — I read both. The **chart** shows revenue climbing; I put the numbers into a PDF and a small status script.',
        attachments: [meta(fx['f-report']), meta(fx['f-server'])],
      },
      {
        id: 'ex-q2', created_at: iso('09:20'),
        query: 'And here is the raw data plus a few other files.',
        user_attachments: [meta(fx['f-data']), meta(fx['f-zip']), meta(fx['f-heic']), meta(fx['f-bin'])],
        response: 'Got them. The build log from the last run is attached.',
        attachments: [meta(fx['f-log'])],
      },
    ],
  };
  const c2 = {
    id: 'c-design', title: 'Design review thread', updated_at: iso('08:02'), kind: 'conversation',
    messages: [{
      id: 'ex-d1', created_at: iso('08:02'),
      query: 'Mockup for the new panel attached.',
      user_attachments: [meta(fx['f-mock'])],
      response: 'Looks good — the spacing on the left rail is the only thing I would tweak.',
      attachments: [],
    }],
  };
  const c3 = {
    id: 'c-many', title: 'Fourteen small files', updated_at: iso('07:30'), kind: 'conversation',
    messages: [{
      id: 'ex-m1', created_at: iso('07:30'),
      query: 'Send me all the field notes.',
      user_attachments: [],
      response: 'Here are all fourteen.',
      attachments: Array.from({ length: 14 }, (_, i) => meta(fx[`f-small-${String(i + 1).padStart(2, '0')}`])),
    }],
  };
  return [c1, c2, c3];
}

// ── stub aanya server ───────────────────────────────────────────────────
const STUB_TOKEN = 'stub-token';

// `opts.conversations` lets a verification script serve its own message set
// (defaults to the shared fixtures). `push(ev)` broadcasts a raw /ws event to
// every connected client so a harness can drive the renderer's real ingest path.
function startStub(port, opts = {}) {
  const fx = buildFixtures();
  const convos = opts.conversations || buildConversations(fx);
  const log = [];
  const wss = new WebSocket.Server({ noServer: true });

  const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    const auth = req.headers.authorization === `Bearer ${STUB_TOKEN}`;
    log.push({ method: req.method, path: url.pathname, auth });
    const json = (code, obj) => {
      const b = Buffer.from(JSON.stringify(obj));
      res.writeHead(code, { 'content-type': 'application/json', 'content-length': b.length });
      res.end(b);
    };
    if (url.pathname === '/health') return json(200, { status: 'ok', started_at: '2026-09-25T00:00:00Z', commit: 'stub' });
    if (!auth) return json(401, { detail: 'invalid token' });
    if (url.pathname === '/auth/whoami') {
      return json(200, { user: { id: 'u-verify', email: 'verify@example.com', name: 'Verify Bot', role: 'user' }, session: {} });
    }
    if (url.pathname === '/conversations' && req.method === 'GET') {
      return json(200, {
        conversations: convos.map(({ messages, ...c }) => c), total: convos.length, has_more: false,
      });
    }
    let m = /^\/conversations\/([^/]+)\/messages$/.exec(url.pathname);
    if (m) {
      const c = convos.find((x) => x.id === decodeURIComponent(m[1]));
      return c ? json(200, { messages: c.messages, processing: false }) : json(404, { detail: 'not found' });
    }
    m = /^\/files\/([^/]+)$/.exec(url.pathname);
    if (m) {
      const f = fx[decodeURIComponent(m[1])];
      if (!f) return json(404, { detail: 'file not found' });
      res.writeHead(200, {
        'content-type': f.type,
        'content-length': f.body.length,
        'content-disposition': `${f.disposition}; filename="${f.filename}"`,
      });
      return res.end(f.body);
    }
    if (url.pathname === '/tasks') return json(200, { tasks: [] });
    return json(404, { detail: 'stub: not implemented' });
  });
  const sockets = new Set();
  server.on('connection', (sock) => { sockets.add(sock); sock.on('close', () => sockets.delete(sock)); });
  server.on('upgrade', (req, socket, head) => {
    log.push({ method: 'UPGRADE', path: req.url.split('?')[0], auth: true });
    if (!req.url.startsWith('/ws')) { socket.destroy(); return; }
    wss.handleUpgrade(req, socket, head, (ws) => {
      ws.send(JSON.stringify({ type: 'hello' }));
      ws.send(JSON.stringify({ type: 'snapshot', tasks: [] }));
    });
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => resolve({
      port, fx, convos, log,
      url: `http://127.0.0.1:${port}`,
      clients: () => [...wss.clients],
      push: (ev) => { const m = JSON.stringify(ev); for (const c of wss.clients) c.send(m); },
      // Destroys every open socket (HTTP keep-alive, upgraded WS) so close() can never hang.
      close: () => new Promise((r) => {
        wss.clients.forEach((c) => c.terminate());
        for (const sock of sockets) sock.destroy();
        const t = setTimeout(r, 2000);
        server.close(() => { clearTimeout(t); r(); });
      }),
    }));
  });
}

// ── CDP ─────────────────────────────────────────────────────────────────
function getJson(url) {
  return new Promise((resolve, reject) => {
    http.get(url, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => { try { resolve(JSON.parse(body)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

async function waitForTarget(port, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const list = await getJson(`http://127.0.0.1:${port}/json/list`);
      const page = (list || []).find((t) => t.type === 'page' && t.webSocketDebuggerUrl && /renderer\/index\.html/.test(t.url));
      if (page) return page;
    } catch { /* not up yet */ }
    await sleep(300);
  }
  throw new Error(`no CDP page target on port ${port} after ${timeoutMs}ms`);
}

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl, { perMessageDeflate: false, maxPayload: 256 * 1024 * 1024 });
    ws.on('open', () => resolve(ws));
    ws.on('error', reject);
  });
}

function makeCdp(ws) {
  let id = 0;
  const pending = new Map();
  const listeners = [];
  ws.on('message', (raw) => {
    let msg;
    try { msg = JSON.parse(raw.toString()); } catch { return; }
    if (msg.id === undefined) { listeners.forEach((l) => l(msg)); return; }
    const p = pending.get(msg.id);
    if (!p) return;
    pending.delete(msg.id);
    if (msg.error) p.reject(new Error(`${p.method}: ${JSON.stringify(msg.error)}`));
    else p.resolve(msg.result);
  });
  const send = (method, params) => new Promise((resolve, reject) => {
    id += 1;
    pending.set(id, { resolve, reject, method });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
  /** Evaluate a function (serialised) in the page with one JSON arg; awaits promises. */
  const evaluate = async (fn, arg) => {
    const expression = `(${fn.toString()})(${JSON.stringify(arg === undefined ? null : arg)})`;
    const res = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (res && res.exceptionDetails) {
      throw new Error(`renderer exception: ${JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails)}`);
    }
    return res && res.result ? res.result.value : undefined;
  };
  const mouse = (type, x, y, extra) => send('Input.dispatchMouseEvent', { type, x, y, button: 'left', buttons: type === 'mouseReleased' ? 0 : 1, clickCount: 1, ...(extra || {}) });
  const move = (x, y, extra) => send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'none', buttons: 0, ...(extra || {}) });
  const click = async (x, y, opts) => {
    await move(x, y);
    await mouse('mousePressed', x, y, opts);
    await mouse('mouseReleased', x, y, opts);
  };
  const key = async (k, extra) => {
    const codes = { ArrowLeft: 37, ArrowRight: 39, ArrowUp: 38, ArrowDown: 40, Home: 36, End: 35, Escape: 27, Enter: 13, Delete: 46 };
    const base = { key: k, code: k, windowsVirtualKeyCode: codes[k] || 0, nativeVirtualKeyCode: codes[k] || 0, ...(extra || {}) };
    await send('Input.dispatchKeyEvent', { type: 'rawKeyDown', ...base });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', ...base });
  };
  return { send, evaluate, mouse, move, click, key, on: (l) => listeners.push(l) };
}

// ── app launch ──────────────────────────────────────────────────────────
function launchApp({ electronBin, desktopDir, home, port, logFile }) {
  const logFd = fs.openSync(logFile, 'a');
  const child = spawn(electronBin, [desktopDir, `--remote-debugging-port=${port}`], {
    // ABSOLUTE: a relative CFFIXED_USER_HOME resolves against the app's cwd and
    // the app silently falls back to the REAL profile.
    env: { ...process.env, CFFIXED_USER_HOME: home },
    stdio: ['ignore', logFd, logFd],
    detached: false,
  });
  return child;
}

async function quitApp(child, port, profileDir) {
  let done = false;
  const exited = new Promise((r) => child.once('exit', () => { done = true; r('graceful'); }));
  try {
    const v = await getJson(`http://127.0.0.1:${port}/json/version`);
    const ws = await connect(v.webSocketDebuggerUrl);
    // Fire and forget: the browser closes before it could ever answer.
    ws.send(JSON.stringify({ id: 1, method: 'Browser.close' }));
    setTimeout(() => { try { ws.terminate(); } catch { /* ignore */ } }, 1500);
  } catch { /* fall through to the timeout / signal below */ }
  const r = await Promise.race([exited, sleep(8000).then(() => 'timeout')]);
  let how = r;
  if (r === 'timeout' && !done) {
    // Exact pid we launched — never a pattern kill (a real dev instance is running).
    try { process.kill(child.pid, 'SIGKILL'); } catch { /* gone */ }
    await sleep(600);
    how = 'killed';
  }
  for (const n of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) {
    try { fs.rmSync(path.join(profileDir, n), { force: true }); } catch { /* ignore */ }
  }
  return how;
}

// ── PNG decode + pixel sampling ─────────────────────────────────────────
function decodePng(buf) {
  if (buf.readUInt32BE(0) !== 0x89504e47) throw new Error('not a PNG');
  let off = 8;
  let width = 0; let height = 0; let bitDepth = 0; let colorType = 0;
  const idat = [];
  while (off < buf.length) {
    const len = buf.readUInt32BE(off);
    const type = buf.toString('ascii', off + 4, off + 8);
    const data = buf.subarray(off + 8, off + 8 + len);
    if (type === 'IHDR') { width = data.readUInt32BE(0); height = data.readUInt32BE(4); bitDepth = data[8]; colorType = data[9]; }
    else if (type === 'IDAT') idat.push(data);
    else if (type === 'IEND') break;
    off += 12 + len;
  }
  if (bitDepth !== 8 || (colorType !== 6 && colorType !== 2)) throw new Error(`unsupported PNG (depth ${bitDepth}, type ${colorType})`);
  const bpp = colorType === 6 ? 4 : 3;
  const raw = zlib.inflateSync(Buffer.concat(idat));
  const stride = width * bpp;
  const out = Buffer.alloc(height * stride);
  for (let y = 0; y < height; y++) {
    const f = raw[y * (stride + 1)];
    const src = y * (stride + 1) + 1;
    const dst = y * stride;
    for (let x = 0; x < stride; x++) {
      const a = x >= bpp ? out[dst + x - bpp] : 0;
      const b = y > 0 ? out[dst - stride + x] : 0;
      const c = x >= bpp && y > 0 ? out[dst - stride + x - bpp] : 0;
      let v = raw[src + x];
      if (f === 1) v += a;
      else if (f === 2) v += b;
      else if (f === 3) v += Math.floor((a + b) / 2);
      else if (f === 4) {
        const p = a + b - c;
        const pa = Math.abs(p - a); const pb = Math.abs(p - b); const pc = Math.abs(p - c);
        v += pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
      }
      out[dst + x] = v & 0xff;
    }
  }
  return { width, height, bpp, data: out };
}

function pixel(png, x, y) {
  const i = (Math.max(0, Math.min(png.height - 1, y)) * png.width + Math.max(0, Math.min(png.width - 1, x))) * png.bpp;
  return [png.data[i], png.data[i + 1], png.data[i + 2]];
}

/** Most common colour inside a CSS-px rect (device-pixel aware). The background dominates text/glyphs. */
function dominantColor(png, rect, dpr) {
  const x0 = Math.round(rect.left * dpr); const y0 = Math.round(rect.top * dpr);
  const x1 = Math.round((rect.left + rect.width) * dpr); const y1 = Math.round((rect.top + rect.height) * dpr);
  const counts = new Map();
  const step = 2;
  for (let y = Math.max(0, y0); y < Math.min(png.height, y1); y += step) {
    for (let x = Math.max(0, x0); x < Math.min(png.width, x1); x += step) {
      const [r, g, b] = pixel(png, x, y);
      const k = (r << 16) | (g << 8) | b;
      counts.set(k, (counts.get(k) || 0) + 1);
    }
  }
  let best = 0; let bestN = -1;
  for (const [k, n] of counts) if (n > bestN) { best = k; bestN = n; }
  return [(best >> 16) & 255, (best >> 8) & 255, best & 255];
}

const isWarm = ([r, g, b]) => r > g && g > b;

module.exports = {
  sleep, buildFixtures, buildConversations, startStub, STUB_TOKEN,
  getJson, waitForTarget, connect, makeCdp, launchApp, quitApp,
  decodePng, pixel, dominantColor, isWarm,
};
