'use strict';

/**
 * Linux "eyes" for the device link — screen_capture / view_image /
 * image_locate / browser_read_file — producing the SAME payload shape as
 * device-media.js (the macOS implementation) so the brain's device_exec
 * executors work unchanged:
 *
 *   {"images":[{"mime","data"(base64),"label","width","height","path"?}],
 *    "text":"…", "meta":{"host","platform","captured_at","downscaled","context",
 *                        "screen"?: {width,height}}}
 *
 * Pixels and image ops come through two injectable seams, because Linux has
 * no screencapture/sips equivalent that is present everywhere:
 *   capture({interactive}) → {buf, width?, height?, screen?, note?} | {error}
 *       main.js hands in Electron's desktopCapturer (X11 and Wayland/PipeWire);
 *       otherwise the CLI tools in lib/linux/screen.js are tried.
 *   imageOps {normalize, resize, crop}
 *       main.js hands in nativeImage; otherwise ImageMagick.
 * `meta.screen` carries the display's pixel size so the brain can turn a
 * vision-located fraction into a click (desktop control reuses `shot()`).
 */

const os = require('os');
const path = require('path');
const fs = require('fs');
const media = require('./device-media');
const { captureScreenCli, createCliImageOps, which } = require('./linux/screen');
const { sessionType, parseDisplayGeometry } = require('./linux/x11');

const {
  runCmd, childEnv, sniffImage, parseRegion, parseAtSeconds, formatContext, pathInside, expandPath, b64Len,
  MAX_B64_CHARS, SCREEN_MAX_EDGE, CAP_EDGES, VIDEO_EXT,
} = media;

const firstLine = (s) => String(s || '').split('\n')[0].trim();

function createLinuxMediaTools(opts = {}) {
  const spawn = opts.spawn || require('child_process').spawn;
  const fsp = opts.fsp || fs.promises;
  const env = opts.env || process.env;
  const hostname = opts.hostname || os.hostname();
  const homedir = opts.homedir || os.homedir();
  const tmpdir = opts.tmpdir || os.tmpdir();
  const now = opts.now || (() => new Date());
  const whichImpl = opts.which || ((cmd) => which(cmd, { env }));
  const session = opts.session || sessionType(env);
  const cenv = childEnv(env, 'linux');
  const run = (cmd, args, o) => runCmd(spawn, cmd, args, { env: cenv, ...o });
  const fail = (error) => ({ ok: false, error });
  const imageOps = opts.imageOps || createCliImageOps({ spawn, env, fsp, tmpdir, whichImpl: (c) => whichImpl(c) });
  const capture = opts.capture
    || (({ interactive }) => captureScreenCli({ spawn, env, fsp, tmpdir, interactive, session, whichImpl: (c) => whichImpl(c) }));

  async function statOrNull(p) { try { return await fsp.stat(p); } catch { return null; } }

  /** The X display's pixel size (xdotool), or null (Wayland / no xdotool). */
  async function displaySize() {
    const xd = whichImpl('xdotool');
    if (!xd) return null;
    const r = await run(xd, ['getdisplaygeometry'], { timeoutMs: 3000 });
    return r.code === 0 ? parseDisplayGeometry(r.stdout) : null;
  }

  /** Best-effort "Frontmost app: … — window …" line. Never throws. */
  async function frontContext() {
    try {
      const xd = whichImpl('xdotool');
      if (!xd || session === 'wayland') return formatContext({});
      const w = await run(xd, ['getactivewindow'], { timeoutMs: 3000 });
      const wid = String(w.stdout || '').trim();
      if (w.code !== 0 || !wid) return formatContext({});
      const t = await run(xd, ['getwindowname', wid], { timeoutMs: 3000 });
      const p = await run(xd, ['getwindowpid', wid], { timeoutMs: 3000 });
      let app = '';
      const pid = String(p.stdout || '').trim();
      if (p.code === 0 && /^\d+$/.test(pid)) {
        const c = await run('ps', ['-o', 'comm=', '-p', pid], { timeoutMs: 3000 });
        app = firstLine(c.stdout);
      }
      return formatContext({ app, title: firstLine(t.stdout) });
    } catch { return formatContext({}); }
  }

  /**
   * Make a buffer sendable: PNG/JPEG, ≤ maxEdge if given, ≤ capChars of base64.
   * → {buf, info, downscaled} | {error}
   */
  async function finalize(buf, { maxEdge = null, capChars = MAX_B64_CHARS - 1, name = 'image' } = {}) {
    let info = sniffImage(buf);
    let downscaled = false;
    try {
      if (info.kind === 'other' || !info.width) {
        const n = await imageOps.normalize(buf);
        buf = n.buf; info = n.info;
      }
      const resize = async (edge) => { buf = await imageOps.resize(buf, edge); info = sniffImage(buf); downscaled = true; };
      if (maxEdge && Math.max(info.width, info.height) > maxEdge) await resize(maxEdge);
      for (const edge of CAP_EDGES) {
        if (b64Len(buf.length) <= capChars) break;
        if (Math.max(info.width, info.height) <= edge) continue;
        await resize(edge);
      }
    } catch (err) {
      return { error: `error: could not read ${name} as an image: ${(err && err.message) || err}` };
    }
    if (b64Len(buf.length) > capChars) {
      return { error: `error: ${name} is too large to send (${b64Len(buf.length)} base64 chars, limit ${capChars}) even after downscaling` };
    }
    return { buf, info, downscaled };
  }

  const entry = ({ buf, info }, label, srcPath) => {
    const e = { mime: info.mime, data: buf.toString('base64'), label, width: info.width, height: info.height };
    if (srcPath) e.path = srcPath;
    return e;
  };
  const payload = (images, { text, context, downscaled, screen }) => ({
    images,
    text: text || '',
    meta: {
      host: hostname, platform: 'linux', captured_at: now().toISOString(), downscaled: Boolean(downscaled), context: context || '',
      ...(screen ? { screen } : {}),
    },
  });

  /**
   * One screenshot for the desktop-control module too: the image entry plus
   * `screen` (display pixel size) and `captured` (the image's own size) so a
   * vision-located fraction maps back to display pixels.
   */
  async function shot({ interactive = false, maxEdge = SCREEN_MAX_EDGE, timeoutMs } = {}) {
    let r;
    try { r = await capture({ interactive, timeoutMs }); } catch (err) { return { error: `error: screen capture failed: ${(err && err.message) || err}` }; }
    if (!r || r.error) {
      if (r && r.error === 'cancelled') return { error: 'error: the user cancelled the region selection.' };
      return { error: (r && r.error) || 'error: screen capture produced no image' };
    }
    const raw = sniffImage(r.buf);
    const fin = await finalize(r.buf, { maxEdge, name: 'the screenshot' });
    if (fin.error) return fin;
    const screen = r.screen || (await displaySize()) || (raw.width ? { width: raw.width, height: raw.height } : null);
    return {
      image: entry(fin, interactive ? 'selected-region' : 'full-screen'),
      screen, captured: screen && !interactive ? { x: 0, y: 0, width: screen.width, height: screen.height } : null,
      downscaled: fin.downscaled, note: r.note || '',
    };
  }

  // ── screen_capture ──
  async function screen_capture(args = {}, ctx = {}) {
    const regionArg = String(args.region || 'full').trim().toLowerCase();
    const interactive = ['region', 'interactive', 'selection', 'part', 'area'].includes(regionArg);
    const timeoutMs = interactive ? Math.max(30, Number(ctx.timeoutS) || 120) * 1000 : 30_000;
    const s = await shot({ interactive, timeoutMs });
    if (s.error) return fail(s.error);
    const context = await frontContext();
    return {
      ok: true,
      payload: payload([s.image], {
        text: `${s.note || ''}${interactive && !s.note ? 'Screenshot of the region the user selected.' : 'Screenshot of the full screen.'}`,
        context, downscaled: s.downscaled, screen: s.screen,
      }),
    };
  }

  async function locateFile(rawPath) {
    if (typeof rawPath !== 'string' || !rawPath.trim()) return { error: "error: 'path' is required" };
    const abs = expandPath(rawPath, { homedir, env });
    const st = await statOrNull(abs);
    if (!st) return { error: `error: no such file: ${abs}` };
    if (!st.isFile()) return { error: `error: not a file: ${abs}` };
    return { abs, st, name: path.basename(abs), ext: path.extname(abs).toLowerCase() };
  }

  // ── view_image ──
  async function view_image(args = {}) {
    try {
      const at = parseAtSeconds(args.at_seconds);
      if (at.error) return fail(at.error);
      const f = await locateFile(args.path);
      if (f.error) return fail(f.error);
      const isVideo = VIDEO_EXT.has(f.ext) || at.times !== null;
      if (isVideo) return await viewFrames(f, at.times || [0], args.region);
      return await viewStill(f, args.region);
    } catch (err) {
      return fail(`error: view_image failed: ${(err && err.message) || err}`);
    }
  }

  async function viewStill(f, region) {
    const raw = await fsp.readFile(f.abs);
    let label = f.name;
    let context = `An image file on disk: ${f.name} (${f.st.size} bytes).`;
    let text = '';
    if (region !== undefined && region !== null) {
      const base = await finalize(raw, { name: f.name, capChars: Infinity });
      if (base.error) return fail(base.error);
      const parsed = parseRegion(region, base.info.width, base.info.height);
      if (parsed.error) return fail(parsed.error);
      const [x0, y0, x1, y1] = parsed.box;
      try {
        const cropped = await imageOps.crop(base.buf, { x: x0, y: y0, w: x1 - x0, h: y1 - y0 });
        label = `crop ${x0},${y0}-${x1},${y1}`;
        text = `crop [${x0}, ${y0}, ${x1}, ${y1}] of a ${base.info.width}x${base.info.height} image`;
        context = `A ${text} from the file ${f.name}.`;
        const fin = await finalize(cropped, { name: f.name });
        if (fin.error) return fail(fin.error);
        return { ok: true, payload: payload([entry(fin, label, f.abs)], { text, context, downscaled: fin.downscaled }) };
      } catch {
        text = 'note: could not crop on this computer; showing the full image';
      }
    }
    const fin = await finalize(raw, { name: f.name });
    if (fin.error) return fail(fin.error);
    return { ok: true, payload: payload([entry(fin, label, f.abs)], { text, context, downscaled: fin.downscaled }) };
  }

  async function viewFrames(f, times, region) {
    if (region !== undefined && region !== null) return fail('error: region is only supported for image files, not video frames');
    const ff = whichImpl('ffmpeg');
    if (!ff) return fail('error: ffmpeg is not installed on this computer, cannot extract video frames');
    const dir = await fsp.mkdtemp(path.join(tmpdir, 'aanya-media-'));
    try {
      const capChars = Math.floor((MAX_B64_CHARS - 1) / times.length);
      const images = []; const notes = []; let downscaled = false;
      for (let i = 0; i < times.length; i += 1) {
        const t = times[i];
        const out = path.join(dir, `frame-${i}.png`);
        const r = await run(ff, ['-loglevel', 'error', '-ss', String(t), '-i', f.abs, '-frames:v', '1', '-y', out], { timeoutMs: 120_000 });
        const st = r.spawnError || r.code !== 0 ? null : await statOrNull(out);
        if (!st || st.size === 0) { notes.push(`frame at ${t}s: could not extract (${firstLine(r.stderr) || 'past the end of the video?'})`); continue; }
        const fin = await finalize(await fsp.readFile(out), { capChars, name: `frame at ${t}s` });
        if (fin.error) { notes.push(`frame at ${t}s: ${fin.error.replace(/^error:\s*/, '')}`); continue; }
        downscaled = downscaled || fin.downscaled;
        images.push(entry(fin, `frame at ${t}s`, f.abs));
      }
      if (!images.length) return fail(`error: no frames could be extracted from ${f.name}${notes.length ? ` — ${notes.join('; ')}` : ''}`);
      const got = images.map((im) => im.label).join('; ');
      return {
        ok: true,
        payload: payload(images, {
          text: `Extracted ${images.length} frame(s) from ${f.name}: ${got}.${notes.length ? ` Not extracted: ${notes.join('; ')}.` : ''}`,
          context: `Frames extracted from the video file ${f.name} (${f.st.size} bytes).`, downscaled,
        }),
      };
    } finally {
      try { await fsp.rm(dir, { recursive: true, force: true }); } catch { /* ignore */ }
    }
  }

  // ── image_locate ──
  async function image_locate(args = {}) {
    try {
      const f = await locateFile(args.path);
      if (f.error) return fail(f.error);
      if (VIDEO_EXT.has(f.ext)) return fail('error: image_locate needs an image file, not a video');
      const fin = await finalize(await fsp.readFile(f.abs), { name: f.name });
      if (fin.error) return fail(fin.error);
      return {
        ok: true,
        payload: payload([entry(fin, f.name, f.abs)], {
          text: `${f.name}: ${fin.info.width}x${fin.info.height}`,
          context: `Image file: ${f.name} (${f.st.size} bytes, ${fin.info.width}x${fin.info.height}px).`, downscaled: fin.downscaled,
        }),
      };
    } catch (err) {
      return fail(`error: image_locate failed: ${(err && err.message) || err}`);
    }
  }

  // ── browser_read_file (Playwright's screenshots under ~/.aanya/browser) ──
  async function browser_read_file(args = {}) {
    try {
      const filename = args.filename;
      if (typeof filename !== 'string' || !filename.trim()) return fail("error: 'filename' is required");
      const base = path.resolve(homedir, '.aanya', 'browser');
      const raw = filename.trim();
      const expanded = raw === '~' || raw.startsWith('~/') ? path.join(homedir, raw.slice(1)) : raw;
      const target = path.isAbsolute(expanded) ? path.resolve(expanded) : path.resolve(base, expanded);
      if (!pathInside(base, target)) return fail('error: path outside ~/.aanya/browser');
      const st = await statOrNull(target);
      if (!st) return fail(`error: no such file: ${target}`);
      if (!st.isFile()) return fail(`error: not a file: ${target}`);
      let realBase = base;
      try { realBase = await fsp.realpath(base); } catch { /* fine */ }
      const realTarget = await fsp.realpath(target);
      if (!pathInside(realBase, realTarget)) return fail('error: path outside ~/.aanya/browser');
      const name = path.basename(target);
      const buf = await fsp.readFile(realTarget);
      if (sniffImage(buf).kind === 'other') return fail(`error: not an image file: ${name}`);
      const fin = await finalize(buf, { name });
      if (fin.error) return fail(fin.error);
      return {
        ok: true,
        payload: payload([entry(fin, name, target)], {
          text: `Browser file ${name}.`, context: `File written by this computer's browser automation: ${name} (${st.size} bytes).`, downscaled: fin.downscaled,
        }),
      };
    } catch (err) {
      return fail(`error: browser_read_file failed: ${(err && err.message) || err}`);
    }
  }

  return { screen_capture, view_image, image_locate, browser_read_file, shot, frontContext, displaySize, finalize };
}

module.exports = { createLinuxMediaTools };
