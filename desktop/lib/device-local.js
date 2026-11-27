'use strict';

/**
 * local_tool — run the Mac's OWN Python implementation of an orchestrator
 * tool, on the Mac, for the app-native device link.
 *
 *   args:    {name, arguments?, timeout?}
 *   payload: {"text": "<the tool's result string>", "is_error": bool}
 *
 * The child is `<python> -m orchestrator.local_tool_exec` with cwd = the repo
 * root; the JSON {"name","arguments"} goes to its STDIN and ONE JSON object
 * comes back on STDOUT. This is how desktop_control (macOS Accessibility
 * control of native apps) runs from a remote brain.
 *
 * Handlers return `{ ok: true, payload }` / `{ ok: false, error }` and never
 * throw. The tool's result (it may contain the user's screen or contacts) is
 * never logged here.
 */

const { deviceWord } = require('./device-word');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn } = require('child_process');

const { childEnv } = require('./device-media');

const DEFAULT_TIMEOUT_S = 120;
const STDOUT_CAP = 16 * 1024 * 1024;
const STDERR_CAP = 64 * 1024;
const MODULE_FILE = path.join('orchestrator', 'local_tool_exec.py');

const REPO_ERROR =
  `error: cannot locate the aanya repo on this ${deviceWord()} (set AANYA_LOCAL_REPO)`;

/**
 * Repo root, in order: env AANYA_LOCAL_REPO; else two levels up from
 * desktop/lib/ if that directory holds orchestrator/local_tool_exec.py; else
 * null. `existsSync` is injectable.
 */
function resolveRepoRoot({ env = process.env, existsSync = fs.existsSync, baseDir = __dirname } = {}) {
  const fromEnv = String(env.AANYA_LOCAL_REPO || '').trim();
  if (fromEnv) return fromEnv;
  const derived = path.resolve(baseDir, '..', '..');
  return existsSync(path.join(derived, MODULE_FILE)) ? derived : null;
}

/**
 * Interpreter, in order: env AANYA_LOCAL_PYTHON; <repo>/.venv/bin/python3 if
 * it exists; else plain `python3` (found on PATH at spawn time).
 */
function resolvePython(repoRoot, { env = process.env, existsSync = fs.existsSync } = {}) {
  const fromEnv = String(env.AANYA_LOCAL_PYTHON || '').trim();
  if (fromEnv) return fromEnv;
  const venv = path.join(repoRoot, '.venv', 'bin', 'python3');
  if (existsSync(venv)) return venv;
  return 'python3';
}

/**
 * Can local_tool work on THIS Mac? It needs the aanya repo checkout (a
 * downloaded app bundle has none). Used to decide whether to advertise
 * desktop_control over the device link at all.
 */
function localToolsAvailable({ env = process.env, existsSync = fs.existsSync, baseDir = __dirname } = {}) {
  const repo = resolveRepoRoot({ env, existsSync, baseDir });
  if (!repo) return false;
  return existsSync(path.join(repo, MODULE_FILE));
}

/**
 * Can learn mode record on THIS Mac? Its recorder is either already built at
 * ~/.aanya/bin/aanya_learn_rec, or buildable from a repo checkout's source.
 */
function learnRecorderAvailable({
  env = process.env, existsSync = fs.existsSync, baseDir = __dirname, homedir = os.homedir(), platform = process.platform,
} = {}) {
  // Linux records through Electron itself (lib/linux/learn-recorder.js): no
  // separate binary to build or install.
  if (platform === 'linux') return true;
  if (platform !== 'darwin') return false;
  if (existsSync(path.join(homedir, '.aanya', 'bin', 'aanya_learn_rec'))) return true;
  const repo = resolveRepoRoot({ env, existsSync, baseDir });
  return !!repo && existsSync(path.join(repo, 'orchestrator', 'learn', 'recorder', 'main.swift'));
}

/**
 * @param {{
 *   spawn?, env?, existsSync?, baseDir?,
 * }} opts every seam is injectable: tests never spawn a real python.
 */
function createLocalTools(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const env = opts.env || process.env;
  const existsSync = opts.existsSync || fs.existsSync;
  const baseDir = opts.baseDir || __dirname;
  const fail = (error) => ({ ok: false, error });

  async function local_tool(args = {}) {
    const name = typeof args.name === 'string' ? args.name.trim() : '';
    if (!name) return fail("error: 'name' is required");
    const toolArgs = args.arguments;
    if (toolArgs !== undefined && toolArgs !== null
      && (typeof toolArgs !== 'object' || Array.isArray(toolArgs))) {
      return fail("error: 'arguments' must be an object");
    }

    const repo = resolveRepoRoot({ env, existsSync, baseDir });
    if (!repo) return fail(REPO_ERROR);
    const python = resolvePython(repo, { env, existsSync });

    let timeoutS = Number(args.timeout);
    if (!Number.isFinite(timeoutS) || timeoutS < 1) timeoutS = DEFAULT_TIMEOUT_S;

    const childEnvVars = { ...childEnv(env), PYTHONPATH: repo, PYTHONUNBUFFERED: '1' };
    const input = JSON.stringify({ name, arguments: toolArgs || {} });

    return new Promise((resolve) => {
      let stdout = '';
      let stderr = '';
      let settled = false;
      let timer = null;
      let child;
      const done = (r) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        resolve(r);
      };
      const failed = (detail) => fail(
        `error: local tool '${name}' failed: ${String(detail || '').slice(0, 400)}`,
      );

      try {
        child = spawn(python, ['-m', 'orchestrator.local_tool_exec'], {
          cwd: repo,
          env: childEnvVars,
          stdio: ['pipe', 'pipe', 'pipe'],
        });
      } catch (err) {
        done(failed(`could not start ${python}: ${(err && err.message) || err}`));
        return;
      }

      timer = setTimeout(() => {
        try { child.kill('SIGKILL'); } catch { /* ignore */ }
        done(fail(`error: local tool '${name}' timed out after ${timeoutS}s`));
      }, timeoutS * 1000);

      if (child.stdout) {
        child.stdout.on('data', (c) => { if (stdout.length < STDOUT_CAP) stdout += String(c); });
      }
      if (child.stderr) {
        child.stderr.on('data', (c) => { if (stderr.length < STDERR_CAP) stderr += String(c); });
      }
      child.on('error', (err) => {
        done(failed(err && err.code === 'ENOENT'
          ? `${python} was not found on this ${deviceWord()}`
          : `could not start ${python}: ${(err && err.message) || err}`));
      });
      child.on('close', (code) => {
        if (code !== 0) {
          done(failed(stderr.trim() || stdout.trim() || `exit code ${code}`));
          return;
        }
        let obj;
        try { obj = JSON.parse(stdout.trim()); } catch { obj = null; }
        if (!obj || typeof obj !== 'object' || Array.isArray(obj) || !('text' in obj)) {
          done(failed(stdout.trim() || stderr.trim() || 'unparsable output'));
          return;
        }
        done({
          ok: true,
          payload: { text: String(obj.text == null ? '' : obj.text), is_error: Boolean(obj.is_error) },
        });
      });

      if (child.stdin) {
        if (typeof child.stdin.on === 'function') child.stdin.on('error', () => {}); // EPIPE if the child died first; close handler reports it
        try {
          child.stdin.write(input);
          child.stdin.end();
        } catch { /* close handler reports the failure */ }
      }
    });
  }

  return { local_tool };
}

module.exports = {
  createLocalTools,
  localToolsAvailable,
  learnRecorderAvailable,
  resolveRepoRoot,
  resolvePython,
  DEFAULT_TIMEOUT_S,
  REPO_ERROR,
};
