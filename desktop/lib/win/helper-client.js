'use strict';

/**
 * Client for the persistent Windows desktop helper (aanya-win-helper.ps1).
 *
 * ONE PowerShell process per app lifetime, started lazily on the first call
 * and kept alive, speaking JSON lines: {id, op, args} in, {id, ok, ...} out.
 * This is the efficiency core of Windows computer-use — the UI Automation and
 * Drawing assemblies load once, and each action is a single round trip
 * instead of a ~300ms PowerShell start.
 *
 * Calls are serialised (the helper is single-threaded; the screen, mouse and
 * keyboard are exclusive resources anyway). A helper that dies is restarted
 * on the next call; a call that outlives its timeout fails cleanly and the
 * helper is recycled so a wedged op can't poison later ones.
 *
 * Every seam is injectable (spawn, platform, existsSync, scriptPath) so the
 * protocol is unit-tested with a fake child on the Mac CI box.
 */

const path = require('path');
const fs = require('fs');
const { spawn: defaultSpawn } = require('child_process');

const SCRIPT_PATH = path.join(__dirname, 'aanya-win-helper.ps1');
const DEFAULT_TIMEOUT_S = 60;
// A helper that produced nothing for this long on a call is assumed wedged.
const MAX_LINE_BYTES = 64 * 1024 * 1024; // screenshots ride in base64

/**
 * Can the Windows helper run here? Windows PowerShell 5.1 ships with every
 * Windows 10/11, so on win32 this is "is the script present". Never true off
 * Windows — the script uses Windows-only .NET assemblies.
 */
function winHelperAvailable({ platform = process.platform, existsSync = fs.existsSync, scriptPath = SCRIPT_PATH } = {}) {
  if (platform !== 'win32') return false;
  return existsSync(scriptPath);
}

function powershellArgv(scriptPath) {
  return [
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
    '-File', scriptPath,
  ];
}

function createHelperClient(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const env = opts.env || process.env;
  const scriptPath = opts.scriptPath || SCRIPT_PATH;
  const exe = opts.powershell || 'powershell.exe';
  const log = typeof opts.log === 'function' ? opts.log : () => {};

  let child = null;
  let buffer = '';
  let nextId = 1;
  const pending = new Map(); // id -> {resolve, timer}
  let chain = Promise.resolve();

  function failAll(reason) {
    for (const [, p] of pending) {
      clearTimeout(p.timer);
      p.resolve({ ok: false, error: reason });
    }
    pending.clear();
  }

  function onLine(line) {
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    if (!msg || typeof msg !== 'object') return;
    const p = pending.get(String(msg.id));
    if (!p) return;
    pending.delete(String(msg.id));
    clearTimeout(p.timer);
    p.resolve(msg);
  }

  function start() {
    if (child) return child;
    let c;
    try {
      c = spawn(exe, powershellArgv(scriptPath), {
        env,
        stdio: ['pipe', 'pipe', 'pipe'],
        windowsHide: true,
      });
    } catch (err) {
      throw new Error(`could not start the Windows desktop helper: ${(err && err.message) || err}`);
    }
    child = c;
    buffer = '';
    if (c.stdout) {
      c.stdout.setEncoding && c.stdout.setEncoding('utf8');
      c.stdout.on('data', (chunk) => {
        buffer += String(chunk);
        if (buffer.length > MAX_LINE_BYTES) { buffer = ''; return; }
        let nl;
        while ((nl = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, nl).replace(/\r$/, '');
          buffer = buffer.slice(nl + 1);
          if (line.trim()) onLine(line);
        }
      });
    }
    if (c.stderr) {
      c.stderr.on('data', (d) => { try { log(String(d).trim()); } catch { /* ignore */ } });
    }
    const gone = (why) => {
      if (child === c) child = null;
      failAll(`the Windows desktop helper ${why}`);
    };
    c.on('error', (err) => gone(`could not start: ${(err && err.message) || err}`));
    c.on('close', (code) => gone(`exited (code ${code})`));
    if (c.stdin && typeof c.stdin.on === 'function') c.stdin.on('error', () => {});
    return c;
  }

  function kill() {
    const c = child;
    child = null;
    if (!c) return;
    try { c.kill(); } catch { /* ignore */ }
  }

  /**
   * call(op, args, {timeoutS}) -> the helper's response object ({ok:true,...}
   * or {ok:false,error}). Never throws, never rejects.
   */
  function call(op, args = {}, { timeoutS } = {}) {
    const t = Number.isFinite(Number(timeoutS)) && Number(timeoutS) >= 1 ? Number(timeoutS) : DEFAULT_TIMEOUT_S;
    const run = () => new Promise((resolve) => {
      let c;
      try { c = start(); } catch (err) { resolve({ ok: false, error: `error: ${err.message}` }); return; }
      const id = String(nextId++);
      const timer = setTimeout(() => {
        if (pending.has(id)) {
          pending.delete(id);
          // A wedged op would block every later one — recycle the process.
          kill();
          resolve({ ok: false, error: `error: the Windows desktop helper did not answer '${op}' within ${t}s` });
        }
      }, t * 1000);
      pending.set(id, { resolve, timer });
      try {
        c.stdin.write(JSON.stringify({ id, op, args: args || {} }) + '\n');
      } catch (err) {
        pending.delete(id);
        clearTimeout(timer);
        kill();
        resolve({ ok: false, error: `error: could not reach the Windows desktop helper: ${(err && err.message) || err}` });
      }
    });
    const p = chain.then(run, run);
    chain = p.then(() => undefined, () => undefined);
    return p;
  }

  return {
    call,
    kill,
    isRunning: () => !!child,
    scriptPath,
  };
}

module.exports = {
  createHelperClient,
  winHelperAvailable,
  powershellArgv,
  SCRIPT_PATH,
  DEFAULT_TIMEOUT_S,
};
