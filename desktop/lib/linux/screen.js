'use strict';

/**
 * Linux pixels without Electron: which screenshot tool this desktop has and
 * how to drive it, plus ImageMagick-backed image ops. Both are FALLBACKS — in
 * the app, main.js injects Electron's desktopCapturer (works on X11 and, via
 * the PipeWire portal, on Wayland) and nativeImage (decode / resize / crop with
 * no external program). These exist so the device link still has eyes when
 * the Electron seams are not handed in (tests, a future headless runner).
 *
 * Every function takes its spawn/fs/env so it is testable off-Linux.
 */

const path = require('path');
const { runCmd, childEnv, sniffImage } = require('../device-media');

/** First directory on the (augmented) PATH holding an executable `cmd`, or null. */
function which(cmd, { env = process.env, existsSync = require('fs').existsSync } = {}) {
  const dirs = String(childEnv(env, 'linux').PATH || '').split(':').filter(Boolean);
  for (const d of dirs) {
    const p = path.join(d, cmd);
    try { if (existsSync(p)) return p; } catch { /* ignore */ }
  }
  return null;
}

/**
 * Screenshot programs, most-portable-first for the session type. `full(file)`
 * / `region(file)` give argv; region is null when the tool has no interactive
 * selection. grim's selection needs slurp, so it goes through sh.
 */
function captureTools(session) {
  const gnome = { cmd: 'gnome-screenshot', full: (f) => ['-f', f], region: (f) => ['-a', '-f', f] };
  const spectacle = { cmd: 'spectacle', full: (f) => ['-b', '-n', '-o', f], region: (f) => ['-r', '-b', '-n', '-o', f] };
  const grim = { cmd: 'grim', full: (f) => [f], region: null, regionShell: (f) => `grim -g "$(slurp)" ${JSON.stringify(f)}` };
  const scrot = { cmd: 'scrot', full: (f) => ['-o', f], region: (f) => ['-s', '-o', f] };
  const maim = { cmd: 'maim', full: (f) => [f], region: (f) => ['-s', f] };
  const magick = { cmd: 'import', full: (f) => ['-window', 'root', f], region: (f) => [f] };
  return session === 'wayland'
    ? [grim, gnome, spectacle]
    : [maim, scrot, gnome, spectacle, magick];
}

/**
 * Take a screenshot with the first available CLI tool → {buf, tool} or {error}.
 * `interactive` asks for a drag-to-select region when the tool supports it;
 * `fallbackToFull` (default) captures the whole screen otherwise and says so.
 */
async function captureScreenCli({
  spawn, env = process.env, fsp = require('fs').promises, tmpdir = require('os').tmpdir(), interactive = false,
  session, whichImpl = which, timeoutMs = 30_000,
} = {}) {
  const tools = captureTools(session);
  const dir = await fsp.mkdtemp(path.join(tmpdir, 'aanya-shot-'));
  const file = path.join(dir, 'capture.png');
  const cenv = childEnv(env, 'linux');
  let note = '';
  try {
    for (const t of tools) {
      const bin = whichImpl(t.cmd, { env });
      if (!bin) continue;
      let r;
      if (interactive && (t.region || t.regionShell)) {
        r = t.region
          ? await runCmd(spawn, bin, t.region(file), { env: cenv, timeoutMs })
          : await runCmd(spawn, 'sh', ['-c', t.regionShell(file)], { env: cenv, timeoutMs });
      } else {
        if (interactive) note = `${t.cmd} has no drag-to-select on this desktop; the full screen was captured. `;
        r = await runCmd(spawn, bin, t.full(file), { env: cenv, timeoutMs });
      }
      if (r.spawnError || r.timedOut) continue;
      let st = null;
      try { st = await fsp.stat(file); } catch { st = null; }
      if (!st || st.size === 0) {
        if (interactive && r.code !== 0) return { error: 'cancelled' };
        continue;
      }
      const buf = await fsp.readFile(file);
      return { buf, tool: t.cmd, note };
    }
    return {
      error: 'error: no screenshot tool found. Install one of: gnome-screenshot, spectacle, grim (Wayland), scrot or maim (X11) — '
        + 'or run aanya from its AppImage, which captures the screen itself.',
    };
  } finally {
    try { await fsp.rm(dir, { recursive: true, force: true }); } catch { /* ignore */ }
  }
}

/**
 * ImageMagick-backed image ops in the shape main.js provides from nativeImage:
 *   normalize(buf) → {buf, info}   any decodable image → PNG + size
 *   resize(buf, maxEdge) → buf     longest edge ≤ maxEdge, PNG
 *   crop(buf, {x,y,w,h}) → buf     PNG
 * Each rejects with a plain Error when ImageMagick is missing or refuses.
 */
function createCliImageOps({ spawn, env = process.env, fsp = require('fs').promises, tmpdir = require('os').tmpdir(), whichImpl = which } = {}) {
  const cenv = childEnv(env, 'linux');
  function convertBin() {
    return whichImpl('magick', { env }) || whichImpl('convert', { env });
  }
  async function run(argsBuilder, buf) {
    const bin = convertBin();
    if (!bin) throw new Error('ImageMagick (convert/magick) is not installed, so this image cannot be processed here');
    const dir = await fsp.mkdtemp(path.join(tmpdir, 'aanya-img-'));
    try {
      const inp = path.join(dir, 'in.img'); const out = path.join(dir, 'out.png');
      await fsp.writeFile(inp, buf);
      const r = await runCmd(spawn, bin, argsBuilder(inp, out), { env: cenv, timeoutMs: 60_000 });
      if (r.spawnError || r.code !== 0) throw new Error(String(r.stderr || r.stdout || 'convert failed').split('\n')[0]);
      return await fsp.readFile(out);
    } finally {
      try { await fsp.rm(dir, { recursive: true, force: true }); } catch { /* ignore */ }
    }
  }
  return {
    async normalize(buf) {
      let info = sniffImage(buf);
      if (info.kind !== 'other' && info.width) return { buf, info };
      const png = await run((i, o) => [i, o], buf);
      info = sniffImage(png);
      if (info.kind === 'other') throw new Error('not an image');
      return { buf: png, info };
    },
    resize(buf, maxEdge) { return run((i, o) => [i, '-resize', `${maxEdge}x${maxEdge}>`, o], buf); },
    crop(buf, { x, y, w, h }) { return run((i, o) => [i, '-crop', `${w}x${h}+${x}+${y}`, '+repage', o], buf); },
  };
}

module.exports = { which, captureTools, captureScreenCli, createCliImageOps };
