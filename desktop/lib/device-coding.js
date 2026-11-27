'use strict';

/**
 * cursor_agent / claude_code — run a coding agent on THE USER'S OWN MAC for
 * the app-native device link.
 *
 * When aanya's brain runs on a shared server, the "coding helper" must act on
 * the user's machine, not the server's. The brain's own cursor_agent.py /
 * claude_code.py handlers run LOCALLY only when the brain is the Mac; when the
 * brain is remote, device_routing sends the tool here (family="coding") and
 * THIS module runs the real `cursor-agent` / `claude` CLI on the Mac and ships
 * the final text back.
 *
 *   args:    {prompt, workspace?, model?, effort?, resume_session?}
 *   payload: {"text": "<the agent's final answer>", "is_error": bool}
 *
 * The invocation mirrors the brain's own (orchestrator/tools/cursor_agent.py
 * and claude_code.py), with `--output-format text` instead of stream-json —
 * the device link carries one result, not a live progress stream, so there is
 * nothing to parse incrementally. The autonomy flags are identical
 * (cursor-agent: --trust --force; claude: --dangerously-skip-permissions), so
 * the agent runs with no further confirmation, same as on the owner's own Mac.
 *
 * Handlers return `{ ok: true, payload }` / `{ ok: false, error }` and never
 * throw. Nothing here is logged (a coding run can touch private source).
 */

const { deviceWord } = require('./device-word');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn } = require('child_process');

const { childEnv } = require('./device-media');

// A coding run is minutes, not seconds; the brain passes timeout_s (3600). This
// is only the fallback when a frame somehow arrives without one.
const DEFAULT_TIMEOUT_S = 3600;
const STDOUT_CAP = 16 * 1024 * 1024;
const STDERR_CAP = 256 * 1024;

// Where the CLIs are usually installed. A Finder/Explorer-launched app has a
// bare PATH, so we probe explicit dirs as well as whatever PATH the (augmented)
// env has. Windows: the npm global prefix (%APPDATA%\npm) and per-user Programs.
function _candidateDirs(env, homedir, platform) {
  if (platform === 'win32') {
    const sep = ';';
    const pathKey = Object.keys(env || {}).find((k) => k.toLowerCase() === 'path') || 'PATH';
    const fromPath = String((env && env[pathKey]) || '').split(sep).filter(Boolean);
    const appdata = (env && env.APPDATA) || '';
    const localapp = (env && env.LOCALAPPDATA) || '';
    return [
      appdata ? path.win32.join(appdata, 'npm') : '',
      localapp ? path.win32.join(localapp, 'Programs') : '',
      ...fromPath,
    ].filter(Boolean);
  }
  const fromPath = String((env && env.PATH) || '').split(':').filter(Boolean);
  return [
    path.join(homedir, '.local', 'bin'),
    '/opt/homebrew/bin',
    '/usr/local/bin',
    '/usr/bin',
    ...fromPath,
  ];
}

const _ENV_OVERRIDE = Object.freeze({
  'cursor-agent': 'AANYA_CURSOR_AGENT',
  claude: 'AANYA_CLAUDE_CLI',
});

// On Windows a CLI is a .cmd/.exe/.bat, not a bare name; try the shims npm and
// the installers produce, in order. POSIX: just the bare name.
function _binNames(name, platform) {
  return platform === 'win32'
    ? [`${name}.cmd`, `${name}.exe`, `${name}.bat`, name]
    : [name];
}

/**
 * Absolute path to a coding CLI on this machine, or null. Checks an env
 * override first (AANYA_CURSOR_AGENT / AANYA_CLAUDE_CLI), then the usual
 * install dirs, trying the platform's executable extensions. Every seam is
 * injectable so tests never touch the real filesystem.
 */
function resolveCodingBin(name, { env = process.env, existsSync = fs.existsSync, homedir = os.homedir(), platform = process.platform } = {}) {
  const override = String((env && env[_ENV_OVERRIDE[name]]) || '').trim();
  if (override) return existsSync(override) ? override : null;
  const join = platform === 'win32' ? path.win32.join : path.join;
  const seen = new Set();
  for (const dir of _candidateDirs(childEnv(env, platform), homedir, platform)) {
    if (!dir || seen.has(dir)) continue;
    seen.add(dir);
    for (const binName of _binNames(name, platform)) {
      const p = join(dir, binName);
      if (existsSync(p)) return p;
    }
  }
  return null;
}

/**
 * Does THIS Mac have at least one coding CLI? Used to decide whether to
 * advertise `family:coding` on the device link at all — a Mac with neither
 * cursor-agent nor claude installed must not claim it can run a coding agent.
 */
function codingToolsAvailable(opts = {}) {
  return !!(resolveCodingBin('cursor-agent', opts) || resolveCodingBin('claude', opts));
}

/**
 * Resolve the workspace directory for a run. Expands `~`, mirrors the brain's
 * bogus-workspace guard (unresolved shell syntax → home), and requires a
 * named directory to actually exist on this Mac (a path that exists on the
 * server tells us nothing about the Mac) rather than silently running
 * somewhere else.
 */
function resolveWorkspace(ws, { homedir = os.homedir(), existsSync = fs.existsSync } = {}) {
  let w = String(ws == null ? '' : ws).trim();
  if (!w) return { dir: homedir };
  if (w === '~') return { dir: homedir };
  if (w.startsWith('~/')) w = path.join(homedir, w.slice(2));
  if (/[`$]/.test(w)) return { dir: homedir }; // leftover $(...) / $VAR / backtick → "this machine"
  if (!existsSync(w)) {
    return { error: `error: workspace '${w}' does not exist on this ${deviceWord()} — nothing was run.` };
  }
  return { dir: w };
}

/** argv for `cursor-agent`, mirroring orchestrator/tools/cursor_agent.py. */
function cursorArgv(prompt, { resume } = {}) {
  return [
    '-p', prompt,
    '--output-format', 'text',
    '--trust', '--force',
    ...(resume ? ['--resume', String(resume)] : []),
  ];
}

/** argv for `claude`, mirroring orchestrator/tools/claude_code.py. */
function claudeArgv(prompt, { model, effort, resume } = {}) {
  return [
    '-p', prompt,
    ...(model ? ['--model', String(model)] : []),
    '--output-format', 'text',
    '--dangerously-skip-permissions',
    ...(effort ? ['--effort', String(effort)] : []),
    ...(resume ? ['--resume', String(resume)] : []),
  ];
}

/**
 * @param {{ spawn?, env?, existsSync?, homedir? }} opts — every seam injectable.
 */
function createCodingTools(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const env = opts.env || process.env;
  const existsSync = opts.existsSync || fs.existsSync;
  const homedir = opts.homedir || os.homedir();
  const platform = opts.platform || process.platform;
  const fail = (error) => ({ ok: false, error });

  function _run(label, bin, argv, cwd, timeoutS) {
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
      // On Windows the CLI is usually a .cmd shim, which recent Node refuses to
      // spawn directly (EINVAL). Front it with cmd.exe so the shim runs AND Node
      // still quotes every arg (incl. a prompt with spaces/quotes) — never
      // shell:true, which would leave the prompt unquoted.
      let file = bin;
      let args = argv;
      if (platform === 'win32') {
        const comspec = env.ComSpec || env.COMSPEC || 'cmd.exe';
        file = comspec;
        args = ['/d', '/s', '/c', bin, ...argv];
      }
      try {
        child = spawn(file, args, {
          cwd,
          env: childEnv(env, platform),
          stdio: ['ignore', 'pipe', 'pipe'],
          ...(platform === 'win32' ? { windowsHide: true } : {}),
        });
      } catch (err) {
        done(fail(`error: could not start ${label}: ${(err && err.message) || err}`));
        return;
      }
      timer = setTimeout(() => {
        try { child.kill('SIGKILL'); } catch { /* ignore */ }
        done(fail(`error: ${label} timed out after ${timeoutS}s — nothing was returned.`));
      }, Math.max(1, timeoutS) * 1000);
      if (child.stdout) child.stdout.on('data', (c) => { if (stdout.length < STDOUT_CAP) stdout += String(c); });
      if (child.stderr) child.stderr.on('data', (c) => { if (stderr.length < STDERR_CAP) stderr += String(c); });
      child.on('error', (err) => {
        done(fail(err && err.code === 'ENOENT'
          ? `error: ${label} was not found on this computer`
          : `error: could not start ${label}: ${(err && err.message) || err}`));
      });
      child.on('close', (code) => {
        const text = stdout.trim();
        if (code === 0) {
          done({ ok: true, payload: { text: text || `(${label} produced no output)`, is_error: false } });
          return;
        }
        const detail = (stderr.trim() || text || `exit code ${code}`).slice(0, 2000);
        done(fail(`error: ${label} exited ${code}: ${detail}`));
      });
    });
  }

  function _timeout(o) {
    let t = Number(o && o.timeoutS);
    if (!Number.isFinite(t) || t < 1) t = DEFAULT_TIMEOUT_S;
    return t;
  }

  async function cursor_agent(args = {}, callOpts = {}) {
    const prompt = String(args.prompt || '').trim();
    if (!prompt) return fail("error: 'prompt' is required");
    const bin = resolveCodingBin('cursor-agent', { env, existsSync, homedir, platform });
    if (!bin) {
      return fail('error: Cursor\'s command-line agent (cursor-agent) is not installed on this '
        + 'computer. Install it from Cursor (Cursor menu → Install "cursor-agent" command), then retry.');
    }
    const ws = resolveWorkspace(args.workspace, { homedir, existsSync });
    if (ws.error) return fail(ws.error);
    return _run('cursor-agent', bin, cursorArgv(prompt, { resume: args.resume_session }), ws.dir, _timeout(callOpts));
  }

  async function claude_code(args = {}, callOpts = {}) {
    const prompt = String(args.prompt || '').trim();
    if (!prompt) return fail("error: 'prompt' is required");
    const bin = resolveCodingBin('claude', { env, existsSync, homedir, platform });
    if (!bin) {
      return fail('error: Claude Code (the `claude` command) is not installed on this computer. '
        + 'Install it from https://claude.com/claude-code, then retry.');
    }
    const ws = resolveWorkspace(args.workspace, { homedir, existsSync });
    if (ws.error) return fail(ws.error);
    const argv = claudeArgv(prompt, { model: args.model, effort: args.effort, resume: args.resume_session });
    return _run('claude', bin, argv, ws.dir, _timeout(callOpts));
  }

  return { cursor_agent, claude_code };
}

module.exports = {
  createCodingTools,
  codingToolsAvailable,
  resolveCodingBin,
  resolveWorkspace,
  cursorArgv,
  claudeArgv,
  DEFAULT_TIMEOUT_S,
};
