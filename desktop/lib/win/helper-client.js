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
const EXE_NAME = 'AanyaWinHelper.exe';
const DEFAULT_TIMEOUT_S = 60;
// A helper that produced nothing for this long on a call is assumed wedged.
const MAX_LINE_BYTES = 64 * 1024 * 1024; // screenshots ride in base64

/**
 * Where the compiled helper (desktop/win-helper, built by `npm run
 * build:win-helper` / the release workflow) lives: the app's resources dir
 * when packaged (shipped as the `win-helper` extraResource), else
 * desktop/resources/win-helper in a checkout.
 */
function defaultResourcesDir({ baseDir = __dirname } = {}) {
  try {
    // eslint-disable-next-line global-require
    const { app } = require('electron');
    if (app && typeof app.isPackaged === 'boolean' && app.isPackaged && process.resourcesPath) {
      return process.resourcesPath;
    }
  } catch { /* not inside Electron (tests, scripts) */ }
  return path.join(baseDir, '..', '..', 'resources');
}

function helperExePath({ resourcesDir } = {}) {
  return path.join(resourcesDir || defaultResourcesDir(), 'win-helper', EXE_NAME);
}

/**
 * Which helper to run. The compiled FlaUI/UIA3 exe is preferred whenever it
 * is present (richer trees for Office/WinUI/Chromium, cache requests, faster);
 * the PowerShell script is the no-build fallback. AANYA_WIN_HELPER=powershell
 * forces the script (debugging); =exe refuses to fall back.
 */
function resolveHelperCommand({
  platform = process.platform, env = process.env, existsSync = fs.existsSync,
  scriptPath = SCRIPT_PATH, resourcesDir, powershell = 'powershell.exe',
} = {}) {
  const force = String(env.AANYA_WIN_HELPER || '').trim().toLowerCase();
  const exe = helperExePath({ resourcesDir });
  const haveExe = force !== 'powershell' && existsSync(exe);
  if (haveExe) return { file: exe, args: [], engine: 'exe' };
  if (force === 'exe') return null;
  if (existsSync(scriptPath)) return { file: powershell, args: powershellArgv(scriptPath), engine: 'powershell' };
  return null;
}

/**
 * Can the Windows helper run here? Windows PowerShell 5.1 ships with every
 * Windows 10/11, so on win32 this is "is the script (or the compiled exe)
 * present". Never true off Windows — both use Windows-only .NET assemblies.
 */
function winHelperAvailable({ platform = process.platform, existsSync = fs.existsSync, scriptPath = SCRIPT_PATH, resourcesDir, env = process.env } = {}) {
  if (platform !== 'win32') return false;
  return resolveHelperCommand({ platform, env, existsSync, scriptPath, resourcesDir }) !== null;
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
  const existsSync = opts.existsSync || fs.existsSync;
  const log = typeof opts.log === 'function' ? opts.log : () => {};
  const commandOpts = {
    platform: opts.platform || process.platform, env, existsSync, scriptPath,
    resourcesDir: opts.resourcesDir, powershell: opts.powershell || 'powershell.exe',
  };
  let engine = null;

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
    const cmd = resolveHelperCommand(commandOpts);
    if (!cmd) throw new Error('no Windows desktop helper is available (neither the compiled helper nor the PowerShell script was found)');
    engine = cmd.engine;
    let c;
    try {
      c = spawn(cmd.file, cmd.args, {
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
    /** 'exe' (compiled FlaUI/UIA3) or 'powershell' once started; null before. */
    engine: () => engine,
    scriptPath,
  };
}

module.exports = {
  createHelperClient,
  winHelperAvailable,
  resolveHelperCommand,
  helperExePath,
  defaultResourcesDir,
  powershellArgv,
  SCRIPT_PATH,
  EXE_NAME,
  DEFAULT_TIMEOUT_S,
};
