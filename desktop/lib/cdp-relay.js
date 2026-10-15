'use strict';
/**
 * A relay between Playwright and aanya's Chrome that keeps Chrome in the
 * background. Same design as orchestrator/cdp_relay.py (see its docstring for
 * the measurements).
 *
 * Three DevTools commands bring Chrome to the front and take keyboard focus:
 * Target.createTarget (a new tab, even with background: true),
 * Target.activateTarget and Page.bringToFront (switching tabs). A new tab
 * opened with `newWindow: true, background: true` does not. So new tabs are
 * rewritten to that form and the two "bring forward" commands are answered
 * here without reaching Chrome. Everything else passes through unchanged.
 *
 * AANYA_BROWSER_FOREGROUND=1 turns it off. AANYA_BROWSER_RELAY_PORT picks the
 * port (default 9223; a relay already running there, e.g. the brain's, is reused).
 */

const http = require('http');
const WebSocket = require('ws');

const KEEPS_FOCUS = new Set(['Target.activateTarget', 'Page.bringToFront']);
const MARK = '/aanya-cdp-relay';
const started = new Map(); // upstream -> Promise<endpoint>

function relayEnabled(env = process.env) {
  return String(env.AANYA_BROWSER_FOREGROUND || '').trim() !== '1';
}

function relayPort(env = process.env) {
  const n = Number(env.AANYA_BROWSER_RELAY_PORT || 9223);
  return Number.isInteger(n) && n > 0 ? n : 9223;
}

/** { forward: string|null, reply: string|null } for one client→Chrome message. Pure. */
function rewriteClientMessage(raw) {
  let msg;
  try { msg = JSON.parse(raw); } catch { return { forward: raw, reply: null }; }
  if (!msg || typeof msg !== 'object' || Array.isArray(msg)) return { forward: raw, reply: null };
  if (KEEPS_FOCUS.has(msg.method)) {
    const reply = { id: msg.id, result: {} };
    if (msg.sessionId) reply.sessionId = msg.sessionId;
    return { forward: null, reply: JSON.stringify(reply) };
  }
  if (msg.method === 'Target.createTarget') {
    msg.params = { ...(msg.params || {}), background: true, newWindow: true };
    return { forward: JSON.stringify(msg), reply: null };
  }
  return { forward: raw, reply: null };
}

function get(url, timeoutMs = 5000) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, { agent: false }, (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (d) => { body += d; });
      res.on('end', () => resolve({ status: res.statusCode, body }));
    });
    req.setTimeout(timeoutMs, () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
}

async function isOurRelay(port) {
  try {
    const r = await get(`http://127.0.0.1:${port}${MARK}`, 1000);
    return r.status === 200 && r.body.includes('aanya');
  } catch { return false; }
}

function serve(upstream, port) {
  const up = new URL(upstream);
  const relayHost = `127.0.0.1:${port}`;
  const send = (res, status, body, type = 'application/json') => {
    // Connection: close — Playwright fetches /json/version over keep-alive and
    // would otherwise try to reuse that socket for the WebSocket.
    res.writeHead(status, { 'Content-Type': type, 'Content-Length': Buffer.byteLength(body), Connection: 'close' });
    res.end(body);
  };
  const server = http.createServer(async (req, res) => {
    if (req.url.startsWith(MARK)) return send(res, 200, '{"relay":"aanya"}');
    try {
      const r = await get(`${upstream}${req.url}`);
      let data;
      try { data = JSON.parse(r.body); } catch { return send(res, r.status, r.body, 'text/plain'); }
      const fix = (o) => {
        if (o && typeof o.webSocketDebuggerUrl === 'string') {
          const u = new URL(o.webSocketDebuggerUrl);
          u.host = relayHost;
          o.webSocketDebuggerUrl = u.toString();
        }
        return o;
      };
      send(res, r.status, JSON.stringify(Array.isArray(data) ? data.map(fix) : fix(data)));
    } catch (err) {
      send(res, 502, JSON.stringify({ error: String(err.message || err) }));
    }
  });
  const wss = new WebSocket.Server({ noServer: true, perMessageDeflate: false, maxPayload: 0 });
  server.on('upgrade', (req, socket, head) => {
    wss.handleUpgrade(req, socket, head, (client) => {
      const chrome = new WebSocket(`ws://${up.host}${req.url}`, { perMessageDeflate: false, maxPayload: 0 });
      const pending = [];
      const toChrome = (raw) => {
        if (chrome.readyState === WebSocket.OPEN) chrome.send(raw);
        else pending.push(raw);
      };
      chrome.on('open', () => { for (const m of pending.splice(0)) chrome.send(m); });
      client.on('message', (data, isBinary) => {
        if (isBinary) return toChrome(data);
        const { forward, reply } = rewriteClientMessage(data.toString());
        if (forward !== null) toChrome(forward);
        if (reply !== null && client.readyState === WebSocket.OPEN) client.send(reply);
      });
      chrome.on('message', (data, isBinary) => {
        if (client.readyState === WebSocket.OPEN) client.send(isBinary ? data : data.toString());
      });
      const closeBoth = () => { try { client.close(); } catch {} try { chrome.close(); } catch {} };
      client.on('close', closeBoth); chrome.on('close', closeBoth);
      client.on('error', closeBoth); chrome.on('error', closeBoth);
    });
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => { server.unref(); resolve(`http://${relayHost}`); });
  });
}

/**
 * The endpoint Playwright should use. Starts the relay on first use; falls
 * back to Chrome itself when the relay is off or can't start.
 */
function endpointFor(upstream, { env = process.env } = {}) {
  const base = String(upstream).replace(/\/+$/, '');
  if (!relayEnabled(env)) return Promise.resolve(base);
  if (!started.has(base)) {
    const port = relayPort(env);
    const p = (async () => {
      if (await isOurRelay(port)) return `http://127.0.0.1:${port}`;
      try { return await serve(base, port); } catch {
        return (await isOurRelay(port)) ? `http://127.0.0.1:${port}` : base;
      }
    })();
    started.set(base, p);
  }
  return started.get(base);
}

module.exports = { endpointFor, rewriteClientMessage, relayEnabled, relayPort, KEEPS_FOCUS };
