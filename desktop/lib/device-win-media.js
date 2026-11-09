'use strict';

/**
 * Windows "eyes" for the device link — screen_capture / view_image /
 * image_locate / browser_read_file — producing the SAME payload shape as device-media.js (the
 * macOS implementation), so the brain's device_exec executors (vision
 * analysis, coarse-to-fine locate) work unchanged:
 *
 *   {"images":[{"mime","data"(base64),"label","width","height","path"?}],
 *    "text":"…", "meta":{"host","platform","captured_at","downscaled","context"}}
 *
 * Pixels come from the persistent PowerShell helper (GDI CopyFromScreen for
 * the screen, System.Drawing for files), already PNG and downscaled there, so
 * this module only shapes payloads. `region: "region"` (the Mac's native
 * drag-to-select crosshair) has no Windows twin — it captures the full screen
 * and says so in the text, rather than failing.
 */

const os = require('os');
const path = require('path');
const fs = require('fs');
const { b64Len, MAX_B64_CHARS, SCREEN_MAX_EDGE, CAP_EDGES, formatContext, sniffImage } = require('./device-media');

/**
 * Windows-aware path expansion (device-media's expandPath is POSIX-shaped and
 * would resolve `C:\x` relative to the cwd): `~` → home, `%VAR%` → env, and a
 * relative path is taken from the home directory. Deterministic on any host so
 * it is unit-testable from the Mac CI box.
 */
function expandWinPath(p, { homedir, env }) {
  let s = String(p == null ? '' : p).trim();
  if (s === '~') return homedir;
  if (s.startsWith('~/') || s.startsWith('~\\')) s = path.win32.join(homedir, s.slice(2));
  s = s.replace(/%([^%]+)%/g, (m, k) => {
    const v = env[k] != null ? env[k] : env[String(k).toUpperCase()];
    return v != null ? String(v) : m;
  });
  if (!path.win32.isAbsolute(s)) s = path.win32.join(homedir, s);
  return s;
}

function createWinMediaTools(opts = {}) {
  const helper = opts.helper;
  if (!helper || typeof helper.call !== 'function') throw new Error('createWinMediaTools needs a helper client');
  const hostname = opts.hostname || os.hostname();
  const homedir = opts.homedir || os.homedir();
  const env = opts.env || process.env;
  const now = opts.now || (() => new Date());
  const fail = (error) => ({ ok: false, error });

  function payload(images, { text, context, downscaled }) {
    return {
      images,
      text: text || '',
      meta: {
        host: hostname,
        platform: 'win32',
        captured_at: now().toISOString(),
        downscaled: Boolean(downscaled),
        context: context || '',
      },
    };
  }

  function entry(res, label, srcPath) {
    const e = { mime: 'image/png', data: res.png_b64, label, width: res.width, height: res.height };
    if (srcPath) e.path = srcPath;
    return e;
  }

  /** Best-effort "what's in front" line, same wording as the Mac via formatContext. */
  async function frontContext() {
    try {
      const r = await helper.call('frontmost', {}, { timeoutS: 5 });
      if (!r.ok || !r.app) return formatContext({});
      return formatContext({ app: r.app.name, title: r.app.title });
    } catch { return formatContext({}); }
  }

  /**
   * Ask the helper for an image, stepping the long edge down the CAP_EDGES
   * ladder until the base64 fits the wire cap (the Mac does the same with sips).
   */
  async function fetchFitting(op, args, maxEdge, timeoutS) {
    let edge = maxEdge || 0;
    let r = await helper.call(op, { ...args, max_edge: edge }, { timeoutS });
    if (!r.ok) return r;
    for (const next of CAP_EDGES) {
      if (b64Len(Buffer.byteLength(r.png_b64 || '', 'utf8')) <= MAX_B64_CHARS - 1 && (r.png_b64 || '').length <= MAX_B64_CHARS - 1) break;
      if (edge && next >= edge) continue;
      edge = next;
      r = await helper.call(op, { ...args, max_edge: edge }, { timeoutS });
      if (!r.ok) return r;
      r.downscaled = true;
    }
    if ((r.png_b64 || '').length > MAX_B64_CHARS - 1) {
      return { ok: false, error: `error: the image is too large to send (${r.png_b64.length} base64 chars, limit ${MAX_B64_CHARS - 1}) even after downscaling` };
    }
    return r;
  }

  async function screen_capture(args = {}, ctx = {}) {
    const regionArg = String(args.region || 'full').trim().toLowerCase();
    const wantedRegion = ['region', 'interactive', 'selection', 'part', 'area'].includes(regionArg);
    const timeoutS = Math.max(10, Number(ctx.timeoutS) || 30);
    const r = await fetchFitting('screen_capture', {}, SCREEN_MAX_EDGE, timeoutS);
    if (!r.ok) return fail(r.error || 'error: screen capture failed');
    const context = await frontContext();
    const text = wantedRegion
      ? 'Screenshot of the full screen (Windows has no drag-to-select capture; the whole screen was captured instead).'
      : 'Screenshot of the full screen.';
    return { ok: true, payload: payload([entry(r, 'full-screen')], { text, context, downscaled: r.downscaled }) };
  }

  /** Still images only: a video frame needs ffmpeg, which Windows lacks by default. */
  async function view_image(args = {}, ctx = {}) {
    if (typeof args.path !== 'string' || !args.path.trim()) return fail("error: 'path' is required");
    if (args.at_seconds != null) return fail('error: video frames are not supported on Windows yet (still images only).');
    const abs = expandWinPath(args.path, { homedir, env });
    const r = await fetchFitting('image', { path: abs }, SCREEN_MAX_EDGE, Math.max(10, Number(ctx.timeoutS) || 60));
    if (!r.ok) return fail(r.error || 'error: could not read the image');
    const name = abs.split(/[\\/]/).pop();
    const context = `Image file ${name} (${r.orig_width}x${r.orig_height}) on the user's Windows PC.`;
    let text = '';
    if (args.region != null) text = 'note: region cropping is not supported on Windows yet; the whole image is shown. ';
    return { ok: true, payload: payload([entry(r, name, abs)], { text, context, downscaled: r.downscaled }) };
  }

  /** Full-resolution pixels for the brain's coarse-to-fine locate. */
  async function image_locate(args = {}, ctx = {}) {
    if (typeof args.path !== 'string' || !args.path.trim()) return fail("error: 'path' is required");
    const abs = expandWinPath(args.path, { homedir, env });
    // Full resolution: only the 8MB wire cap forces a downscale.
    const r = await fetchFitting('image', { path: abs }, 0, Math.max(10, Number(ctx.timeoutS) || 60));
    if (!r.ok) return fail(r.error || 'error: could not read the image');
    const name = abs.split(/[\\/]/).pop();
    return { ok: true, payload: payload([entry(r, name, abs)], { text: '', context: `file ${name}`, downscaled: r.downscaled }) };
  }

  // ── browser_read_file (Playwright's screenshots under ~/.aanya/browser) ──
  // The brain's browser_vision reads the file the browser bridge wrote. Same
  // confinement as the Mac/Linux versions: only files inside that folder. The
  // helper (System.Drawing) downscales when present; without it a PNG/JPEG
  // that already fits the wire cap is sent as it is, so browser_vision works
  // on a PC where the helper script is missing too.
  const fsp = opts.fsp || fs.promises;
  async function browser_read_file(args = {}) {
    try {
      const filename = args.filename;
      if (typeof filename !== 'string' || !filename.trim()) return fail("error: 'filename' is required");
      const base = path.win32.resolve(homedir, '.aanya', 'browser');
      const raw = filename.trim();
      const expanded = raw.startsWith('~') ? expandWinPath(raw, { homedir, env }) : raw;
      const target = path.win32.isAbsolute(expanded) ? path.win32.resolve(expanded) : path.win32.resolve(base, expanded);
      const rel = path.win32.relative(base, target);
      const inside = rel === '' || (!rel.startsWith('..') && !path.win32.isAbsolute(rel));
      if (!inside) return fail('error: path outside ~/.aanya/browser');
      let st;
      try { st = await fsp.stat(target); } catch { return fail(`error: no such file: ${target}`); }
      if (!st.isFile()) return fail(`error: not a file: ${target}`);
      const name = path.win32.basename(target);
      const context = `File written by this computer's browser automation: ${name} (${st.size} bytes).`;
      let r = null;
      try { r = await fetchFitting('image', { path: target }, SCREEN_MAX_EDGE, 60); } catch { r = null; }
      if (r && r.ok) {
        return { ok: true, payload: payload([entry(r, name, target)], { text: `Browser file ${name}.`, context, downscaled: r.downscaled }) };
      }
      // No helper: raw bytes, if they are an image small enough to send.
      const buf = await fsp.readFile(target);
      const info = sniffImage(buf);
      if (info.kind === 'other') return fail(`error: not an image file: ${name}`);
      const data = buf.toString('base64');
      if (data.length > MAX_B64_CHARS - 1) {
        return fail((r && r.error) || `error: the image is too large to send (${data.length} base64 chars, limit ${MAX_B64_CHARS - 1})`);
      }
      const img = { mime: info.kind === 'jpeg' ? 'image/jpeg' : 'image/png', data, label: name, width: info.width, height: info.height, path: target };
      return { ok: true, payload: payload([img], { text: `Browser file ${name}.`, context, downscaled: false }) };
    } catch (err) {
      return fail(`error: browser_read_file failed: ${(err && err.message) || err}`);
    }
  }

  return { screen_capture, view_image, image_locate, browser_read_file };
}

module.exports = { createWinMediaTools, expandWinPath };
