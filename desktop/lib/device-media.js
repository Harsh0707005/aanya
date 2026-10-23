'use strict';

/**
 * Image acquisition for the app-native device link.
 *
 * aanya's brain runs on a remote server; the pixels live on the user's Mac.
 * These handlers run ON THE MAC, grab or read an image, and hand the raw
 * bytes back as an IMAGE payload — the brain (where the vision model lives)
 * does the actual looking:
 *
 *   {"images":[{"mime","data"(base64, no data: prefix),"label","width","height","path"?}],
 *    "text":"…", "meta":{"host","platform","captured_at","downscaled","context"}}
 *
 * Tools: screen_capture, view_image, image_locate, browser_read_file.
 *
 * Every handler returns `{ ok: true, payload }` or `{ ok: false, error }`
 * (never throws); device-link.js wraps that in the result frame. Failures
 * start with "error:" — except a dismissed interactive selection, which is
 * "cancelled: …". Errors never contain file contents.
 *
 * SIZE RULE: the base64 across ALL images in one payload stays under
 * MAX_B64_CHARS (8,000,000). Over the cap we downscale with `sips`
 * (long edge 2048, then 1568, …) and set meta.downscaled=true; if it still
 * cannot fit we fail loudly rather than return an oversize payload.
 *
 * The original file is NEVER modified: sips runs on a private temp copy.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn } = require('child_process');

const MAX_B64_CHARS = 8_000_000;
const MAX_FRAMES = 8;
const SCREEN_MAX_EDGE = 1568;
// Ladder of long-edge sizes tried (in order) when a payload is over the cap.
const CAP_EDGES = Object.freeze([2048, 1568, 1024, 768, 512]);

const VIDEO_EXT = new Set([
  '.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v', '.mpg', '.mpeg', '.gifv',
]);

const CHROMIUM_APPS = new Set([
  'Google Chrome', 'Brave Browser', 'Microsoft Edge', 'Arc', 'Chromium',
  'Vivaldi', 'Opera',
]);

const PERMISSION_ERROR =
  "error: couldn't capture the screen — macOS needs Screen Recording "
  + 'permission. The user must allow Screen Recording for aanya: System '
  + 'Settings > Privacy & Security > Screen Recording, turn on aanya, then '
  + 'quit and reopen aanya and try again. Tell the user exactly this.';
const CANCELLED_ERROR =
  'cancelled: no region was selected (screen capture was dismissed).';
const NOT_MAC_ERROR = (what) =>
  `error: ${what} is only available on macOS (this device is not a Mac).`;

// ── Pure helpers (exported for unit tests) ───────────────────────

/** Length of the base64 encoding of n bytes. */
function b64Len(nBytes) {
  return 4 * Math.ceil(nBytes / 3);
}

/**
 * Child-process env with the usual Homebrew locations appended. An app
 * launched from Finder gets a bare PATH (/usr/bin:/bin:…), which would hide
 * ffmpeg / npx installed via Homebrew.
 */
function childEnv(env, platform = process.platform) {
  const base = env || process.env;
  if (platform === 'win32') {
    // Windows: PATH uses ';', and the CLIs we shell out to (npx, cursor-agent,
    // claude) live under the npm global prefix and per-user Programs dir. PATH
    // on Windows is case-insensitive but the key may be `Path`.
    const key = Object.keys(base).find((k) => k.toLowerCase() === 'path') || 'PATH';
    const appdata = base.APPDATA || '';
    const localapp = base.LOCALAPPDATA || '';
    const extra = [
      appdata ? `${appdata}\\npm` : '',
      localapp ? `${localapp}\\Microsoft\\WindowsApps` : '',
      localapp ? `${localapp}\\Programs` : '',
    ].filter(Boolean);
    const have = String(base[key] || '').split(';').filter(Boolean);
    const merged = have.slice();
    for (const d of extra) if (!merged.includes(d)) merged.push(d);
    return { ...base, [key]: merged.join(';') };
  }
  // Linux: a desktop-launched AppImage inherits the session's PATH, which can
  // miss per-user npm/pip installs (cursor-agent, claude) and snap/flatpak
  // shims; macOS: the Homebrew prefixes a Finder-launched app never sees.
  const home = base.HOME || '';
  const extra = platform === 'linux'
    ? [
      home ? `${home}/.local/bin` : '',
      home ? `${home}/.npm-global/bin` : '',
      '/usr/local/bin', '/usr/bin', '/bin', '/snap/bin', '/var/lib/flatpak/exports/bin',
    ].filter(Boolean)
    : ['/opt/homebrew/bin', '/opt/homebrew/sbin', '/usr/local/bin'];
  const have = String(base.PATH || '').split(':').filter(Boolean);
  const merged = have.slice();
  for (const d of extra) if (!merged.includes(d)) merged.push(d);
  return { ...base, PATH: merged.join(':') };
}

/**
 * Identify PNG / JPEG by magic bytes and read the pixel size from the
 * header. Anything else is kind:'other' (converted with sips before use).
 * width/height are 0 when they cannot be parsed.
 */
function sniffImage(buf) {
  const b = Buffer.isBuffer(buf) ? buf : Buffer.from(buf || []);
  if (
    b.length >= 24
    && b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4e && b[3] === 0x47
    && b[4] === 0x0d && b[5] === 0x0a && b[6] === 0x1a && b[7] === 0x0a
  ) {
    return {
      kind: 'png',
      mime: 'image/png',
      width: b.readUInt32BE(16),
      height: b.readUInt32BE(20),
    };
  }
  if (b.length >= 4 && b[0] === 0xff && b[1] === 0xd8) {
    let width = 0;
    let height = 0;
    let i = 2;
    while (i + 9 < b.length) {
      if (b[i] !== 0xff) { i += 1; continue; }
      const marker = b[i + 1];
      if (marker === 0xff) { i += 1; continue; } // fill byte
      if (marker === 0xd8 || (marker >= 0xd0 && marker <= 0xd7) || marker === 0x01) {
        i += 2; // standalone markers carry no length
        continue;
      }
      const isSof = marker >= 0xc0 && marker <= 0xcf
        && marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc;
      if (isSof) {
        height = b.readUInt16BE(i + 5);
        width = b.readUInt16BE(i + 7);
        break;
      }
      i += 2 + b.readUInt16BE(i + 2);
    }
    return { kind: 'jpeg', mime: 'image/jpeg', width, height };
  }
  return { kind: 'other', mime: '', width: 0, height: 0 };
}

/**
 * [x0,y0,x1,y1] in pixels, or four fractions 0-1 of the image size (ALL
 * four in [0,1] ⇒ fractions — same rule as the Python view_image tool).
 * Returns {box:[x0,y0,x1,y1]} clamped to the image, or {error}.
 */
function parseRegion(region, width, height) {
  if (!Array.isArray(region) || region.length !== 4) {
    return { error: 'error: region must be four numbers [x0, y0, x1, y1]' };
  }
  const vals = region.map((v) => Number(v));
  if (vals.some((v) => !Number.isFinite(v))) {
    return { error: 'error: region must be four numbers [x0, y0, x1, y1]' };
  }
  let v = vals;
  if (v.every((n) => n >= 0 && n <= 1)) {
    v = [v[0] * width, v[1] * height, v[2] * width, v[3] * height];
  }
  const r = v.map((n) => Math.round(n));
  const x0 = Math.max(0, Math.min(r[0], r[2]));
  const x1 = Math.min(width, Math.max(r[0], r[2]));
  const y0 = Math.max(0, Math.min(r[1], r[3]));
  const y1 = Math.min(height, Math.max(r[1], r[3]));
  if (x1 - x0 < 4 || y1 - y0 < 4) {
    return {
      error: `error: region ${JSON.stringify(region)} is empty or outside `
        + `the image (${width}x${height})`,
    };
  }
  return { box: [x0, y0, x1, y1] };
}

/**
 * at_seconds: a number or a list of up to MAX_FRAMES numbers.
 * Returns {times:[…]} or {error}. undefined/null ⇒ {times:null}.
 */
function parseAtSeconds(value) {
  if (value === undefined || value === null) return { times: null };
  const list = Array.isArray(value) ? value : [value];
  if (list.length === 0) {
    return { error: 'error: at_seconds must be a number or a non-empty list of numbers' };
  }
  const times = [];
  for (const item of list) {
    if (typeof item === 'boolean' || item === '' || item === null) {
      return { error: 'error: at_seconds must be a number or a list of numbers' };
    }
    const t = Number(item);
    if (!Number.isFinite(t) || t < 0) {
      return { error: 'error: at_seconds must be a number or a list of numbers (>= 0)' };
    }
    times.push(t);
  }
  if (times.length > MAX_FRAMES) {
    return { error: `error: at most ${MAX_FRAMES} frames per call` };
  }
  return { times };
}

/** "Frontmost app: X; Page URL: Y; Window/tab title: Z" (parts omitted if unknown). */
function formatContext({ app, url, title } = {}) {
  if (!app) return "(couldn't determine the frontmost app)";
  const parts = [`Frontmost app: ${app}`];
  if (url) parts.push(`Page URL: ${url}`);
  if (title) parts.push(`Window/tab title: ${title}`);
  return parts.join('; ');
}

/** True when `child` is `base` or lives under it (both already resolved). */
function pathInside(base, child) {
  const rel = path.relative(base, child);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

/** ~ and $VAR expansion, then absolute. */
function expandPath(p, { homedir, env } = {}) {
  let s = String(p == null ? '' : p).trim();
  const home = homedir || os.homedir();
  if (s === '~' || s.startsWith('~/')) s = path.join(home, s.slice(1));
  const e = env || process.env;
  s = s.replace(/\$\{(\w+)\}|\$(\w+)/g, (m, a, b) => {
    const v = e[a || b];
    return v == null ? m : v;
  });
  return path.resolve(s);
}

/**
 * Run a command; never throws. Resolves
 * {code, stdout, stderr, timedOut?, spawnError?}. Output is capped (these are
 * diagnostics, never payload bytes).
 */
function runCmd(spawn, cmd, args, { timeoutMs = 60_000, env, cwd } = {}) {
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
    try {
      child = spawn(cmd, args, {
        stdio: ['ignore', 'pipe', 'pipe'],
        env: env || childEnv(process.env),
        cwd,
      });
    } catch (err) {
      resolve({ code: -1, stdout, stderr, spawnError: err });
      return;
    }
    timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch { /* ignore */ }
      done({ code: -1, stdout, stderr, timedOut: true });
    }, timeoutMs);
    const CAP = 65536;
    if (child.stdout) {
      child.stdout.on('data', (c) => { if (stdout.length < CAP) stdout += String(c); });
    }
    if (child.stderr) {
      child.stderr.on('data', (c) => { if (stderr.length < CAP) stderr += String(c); });
    }
    child.on('error', (err) => done({ code: -1, stdout, stderr, spawnError: err }));
    child.on('close', (code) => done({
      code: typeof code === 'number' ? code : -1,
      stdout,
      stderr,
    }));
  });
}

function firstLine(s) {
  return String(s || '').split('\n').map((l) => l.trim()).find(Boolean) || '';
}

// ── Handlers ─────────────────────────────────────────────────────

/**
 * macOS Screen Recording permission for this app, from the main process:
 * 'granted' | 'denied' | 'restricted' | 'not-determined' | 'unknown'.
 * Outside Electron (unit tests, plain node) there is no answer: 'unknown'.
 */
function defaultScreenAccessStatus() {
  try {
    const sp = require('electron').systemPreferences;
    if (sp && typeof sp === 'object' && typeof sp.getMediaAccessStatus === 'function') {
      return String(sp.getMediaAccessStatus('screen') || 'unknown');
    }
  } catch { /* not in Electron */ }
  return 'unknown';
}

/**
 * @param {{
 *   spawn?, fsp?, platform?, hostname?, homedir?, tmpdir?, env?, now?: () => Date,
 *   screenAccessStatus?: () => string,
 * }} opts  every seam is injectable so tests never touch the real screen.
 */
function createMediaTools(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const fsp = opts.fsp || fs.promises;
  const platform = opts.platform || process.platform;
  const hostname = opts.hostname || os.hostname();
  const homedir = opts.homedir || os.homedir();
  const tmpdir = opts.tmpdir || os.tmpdir();
  const env = opts.env || process.env;
  const now = opts.now || (() => new Date());
  const screenAccessStatus = typeof opts.screenAccessStatus === 'function'
    ? opts.screenAccessStatus
    : defaultScreenAccessStatus;
  const cenv = childEnv(env);

  const run = (cmd, args, o) => runCmd(spawn, cmd, args, { env: cenv, ...o });
  const fail = (error) => ({ ok: false, error });
  const isMac = () => platform === 'darwin';

  async function withTemp(fn) {
    const dir = await fsp.mkdtemp(path.join(tmpdir, 'aanya-media-'));
    try {
      return await fn(dir);
    } finally {
      try { await fsp.rm(dir, { recursive: true, force: true }); } catch { /* ignore */ }
    }
  }

  async function statOrNull(p) {
    try { return await fsp.stat(p); } catch { return null; }
  }

  async function osa(script) {
    const r = await run('osascript', ['-e', script], { timeoutMs: 4000 });
    if (r.code !== 0) return '';
    return String(r.stdout || '').trim();
  }

  /** Best-effort description of the frontmost thing on the Mac. Never throws. */
  async function frontContext() {
    try {
      const app = await osa(
        'tell application "System Events" to get name of first application '
        + 'process whose frontmost is true',
      );
      if (!app) return formatContext({});
      let url = '';
      let title = '';
      if (app === 'Safari') {
        url = await osa('tell application "Safari" to get URL of current tab of front window');
        title = await osa('tell application "Safari" to get name of current tab of front window');
      } else if (CHROMIUM_APPS.has(app)) {
        url = await osa(`tell application "${app}" to get URL of active tab of front window`);
        title = await osa(`tell application "${app}" to get title of active tab of front window`);
      }
      if (!title) {
        title = await osa(
          'tell application "System Events" to tell (first application process '
          + 'whose frontmost is true) to get title of front window',
        );
      }
      return formatContext({ app, url, title });
    } catch {
      return formatContext({});
    }
  }

  /**
   * Take the image at `file` (a temp file WE own) to something sendable:
   * PNG/JPEG, ≤ maxEdge if given, and ≤ capChars of base64.
   * → {buf, info, downscaled} | {error}
   */
  async function finalizeImage(file, { maxEdge = null, capChars = MAX_B64_CHARS - 1, name = 'image' } = {}) {
    let buf = await fsp.readFile(file);
    let info = sniffImage(buf);
    let downscaled = false;

    if (info.kind === 'other') {
      if (!isMac()) return { error: NOT_MAC_ERROR('image conversion') };
      const out = `${file}.converted.png`;
      const r = await run('sips', ['-s', 'format', 'png', file, '--out', out]);
      if (r.spawnError || r.code !== 0) {
        return {
          error: `error: could not read ${name} as an image: `
            + `${firstLine(r.stderr || r.stdout) || 'sips refused it'}`,
        };
      }
      buf = await fsp.readFile(out);
      info = sniffImage(buf);
      await fsp.copyFile(out, file);
      if (info.kind === 'other') {
        return { error: `error: could not read ${name} as an image` };
      }
    }

    const resize = async (edge) => {
      const r = await run('sips', ['-Z', String(edge), file]);
      if (r.spawnError || r.code !== 0) {
        return `error: could not downscale ${name}: ${firstLine(r.stderr || r.stdout) || 'sips failed'}`;
      }
      buf = await fsp.readFile(file);
      info = sniffImage(buf);
      downscaled = true;
      return null;
    };

    if (maxEdge && (!info.width || Math.max(info.width, info.height) > maxEdge)) {
      if (!isMac()) return { error: NOT_MAC_ERROR('image downscaling') };
      const e = await resize(maxEdge);
      if (e) return { error: e };
    }

    for (const edge of CAP_EDGES) {
      if (b64Len(buf.length) <= capChars) break;
      const cur = Math.max(info.width, info.height);
      if (cur && cur <= edge) continue; // no pixel reduction possible at this step
      if (!isMac()) break;
      const e = await resize(edge);
      if (e) return { error: e };
    }
    if (b64Len(buf.length) > capChars) {
      return {
        error: `error: ${name} is too large to send (${b64Len(buf.length)} base64 `
          + `chars, limit ${capChars}) even after downscaling`,
      };
    }
    return { buf, info, downscaled };
  }

  function entry({ buf, info }, label, srcPath) {
    const e = {
      mime: info.mime,
      data: buf.toString('base64'),
      label,
      width: info.width,
      height: info.height,
    };
    if (srcPath) e.path = srcPath;
    return e;
  }

  function payload(images, { text, context, downscaled }) {
    return {
      images,
      text: text || '',
      meta: {
        host: hostname,
        platform,
        captured_at: now().toISOString(),
        downscaled: Boolean(downscaled),
        context: context || '',
      },
    };
  }

  // ── screen_capture ──
  async function screen_capture(args = {}, ctx = {}) {
    if (!isMac()) return fail(NOT_MAC_ERROR('screen capture'));
    // Ask macOS first. Without permission, recent macOS versions don't fail
    // screencapture — they hand back a picture of just the wallpaper, which
    // the brain would then describe as if it were the user's screen.
    let access = 'unknown';
    try { access = String(screenAccessStatus() || 'unknown'); } catch { access = 'unknown'; }
    if (access === 'denied' || access === 'restricted') return fail(PERMISSION_ERROR);
    const regionArg = String(args.region || 'full').trim().toLowerCase();
    const interactive = ['region', 'interactive', 'selection', 'part', 'area'].includes(regionArg);
    // The interactive crosshair waits on a human; a plain capture is instant.
    const timeoutMs = interactive
      ? Math.max(30, Number(ctx.timeoutS) || 120) * 1000
      : 30_000;
    try {
      return await withTemp(async (dir) => {
        const file = path.join(dir, 'capture.png');
        // NOTE: deliberately NOT `-p` — per screencapture(1), -p makes it
        // "ignore the files argument", so nothing would land in our temp file.
        const argv = interactive
          ? ['-i', '-x', '-t', 'png', file]
          : ['-x', '-t', 'png', file];
        const r = await run('screencapture', argv, { timeoutMs });
        if (r.spawnError) {
          return fail(`error: could not run screencapture: ${r.spawnError.message || r.spawnError}`);
        }
        if (r.timedOut) return fail('error: screen capture timed out.');
        const denied = /not authorized|could not create image/i.test(`${r.stderr}\n${r.stdout}`);
        if (denied) return fail(PERMISSION_ERROR);
        const st = await statOrNull(file);
        if (!st || st.size === 0) {
          if (interactive) return fail(CANCELLED_ERROR);
          return fail(
            `error: screen capture produced no image${
              r.stderr ? `: ${firstLine(r.stderr)}` : ''}`,
          );
        }
        const fin = await finalizeImage(file, { maxEdge: SCREEN_MAX_EDGE, name: 'the screenshot' });
        if (fin.error) return fail(fin.error);
        const context = await frontContext();
        const label = interactive ? 'selected-region' : 'full-screen';
        return {
          ok: true,
          payload: payload([entry(fin, label)], {
            text: interactive ? 'Screenshot of the region the user selected.' : 'Screenshot of the full screen.',
            context,
            downscaled: fin.downscaled,
          }),
        };
      });
    } catch (err) {
      return fail(`error: screen capture failed: ${(err && err.message) || err}`);
    }
  }

  // ── shared file read for view_image / image_locate ──
  async function locateFile(rawPath) {
    if (typeof rawPath !== 'string' || !rawPath.trim()) {
      return { error: "error: 'path' is required" };
    }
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
    return withTemp(async (dir) => {
      const work = path.join(dir, `input${f.ext || '.bin'}`);
      await fsp.copyFile(f.abs, work);
      let note = '';
      let label = f.name;
      let context = `An image file on disk: ${f.name} (${f.st.size} bytes).`;
      let text = '';

      if (region !== undefined && region !== null) {
        // Cropping needs to know the pixel size, so normalise to PNG/JPEG first.
        const base = await finalizeImage(work, { name: f.name, capChars: Infinity });
        if (base.error) return fail(base.error);
        const parsed = parseRegion(region, base.info.width, base.info.height);
        if (parsed.error) return fail(parsed.error);
        const [x0, y0, x1, y1] = parsed.box;
        const cropped = path.join(dir, `crop${base.info.kind === 'jpeg' ? '.jpg' : '.png'}`);
        // sips: --cropOffset takes Y then X; -c/--cropToHeightWidth takes H then W.
        const r = await run('sips', [
          '--cropOffset', String(y0), String(x0),
          '--cropToHeightWidth', String(y1 - y0), String(x1 - x0),
          work, '--out', cropped,
        ]);
        const st = (r.code === 0 && !r.spawnError) ? await statOrNull(cropped) : null;
        if (st && st.size > 0) {
          label = `crop ${x0},${y0}-${x1},${y1}`;
          text = `crop [${x0}, ${y0}, ${x1}, ${y1}] of a ${base.info.width}x${base.info.height} image`;
          context = `A ${text} from the file ${f.name}.`;
          const fin = await finalizeImage(cropped, { name: f.name });
          if (fin.error) return fail(fin.error);
          return { ok: true, payload: payload([entry(fin, label, f.abs)], { text, context, downscaled: fin.downscaled }) };
        }
        note = 'note: could not crop on this Mac; showing the full image';
      }

      const fin = await finalizeImage(work, { name: f.name });
      if (fin.error) return fail(fin.error);
      return {
        ok: true,
        payload: payload([entry(fin, label, f.abs)], {
          text: note || text,
          context,
          downscaled: fin.downscaled,
        }),
      };
    });
  }

  async function viewFrames(f, times, region) {
    if (region !== undefined && region !== null) {
      return fail('error: region is only supported for image files, not video frames');
    }
    return withTemp(async (dir) => {
      const capChars = Math.floor((MAX_B64_CHARS - 1) / times.length);
      const images = [];
      const notes = [];
      let downscaled = false;
      for (let i = 0; i < times.length; i += 1) {
        const t = times[i];
        const out = path.join(dir, `frame-${i}.png`);
        const r = await run('ffmpeg', [
          '-loglevel', 'error', '-ss', String(t), '-i', f.abs,
          '-frames:v', '1', '-y', out,
        ], { timeoutMs: 120_000 });
        if (r.spawnError && r.spawnError.code === 'ENOENT') {
          return fail('error: ffmpeg is not installed on this Mac, cannot extract video frames');
        }
        const st = r.spawnError || r.code !== 0 ? null : await statOrNull(out);
        if (!st || st.size === 0) {
          notes.push(`frame at ${t}s: could not extract (${firstLine(r.stderr) || 'past the end of the video?'})`);
          continue;
        }
        const fin = await finalizeImage(out, { capChars, name: `frame at ${t}s` });
        if (fin.error) {
          notes.push(`frame at ${t}s: ${fin.error.replace(/^error:\s*/, '')}`);
          continue;
        }
        downscaled = downscaled || fin.downscaled;
        images.push(entry(fin, `frame at ${t}s`, f.abs));
      }
      if (images.length === 0) {
        return fail(`error: no frames could be extracted from ${f.name}${notes.length ? ` — ${notes.join('; ')}` : ''}`);
      }
      const got = images.map((im) => im.label).join('; ');
      const text = `Extracted ${images.length} frame(s) from ${f.name}: ${got}.${notes.length ? ` Not extracted: ${notes.join('; ')}.` : ''}`;
      return {
        ok: true,
        payload: payload(images, {
          text,
          context: `Frames extracted from the video file ${f.name} (${f.st.size} bytes).`,
          downscaled,
        }),
      };
    });
  }

  // ── image_locate ──
  async function image_locate(args = {}) {
    try {
      const f = await locateFile(args.path);
      if (f.error) return fail(f.error);
      if (VIDEO_EXT.has(f.ext)) {
        return fail('error: image_locate needs an image file, not a video');
      }
      return await withTemp(async (dir) => {
        const work = path.join(dir, `input${f.ext || '.bin'}`);
        await fsp.copyFile(f.abs, work);
        // Full resolution: only downscale if the 8MB cap forces it.
        const fin = await finalizeImage(work, { name: f.name });
        if (fin.error) return fail(fin.error);
        return {
          ok: true,
          payload: payload([entry(fin, f.name, f.abs)], {
            text: `${f.name}: ${fin.info.width}x${fin.info.height}`,
            context: `Image file: ${f.name} (${f.st.size} bytes, ${fin.info.width}x${fin.info.height}px).`,
            downscaled: fin.downscaled,
          }),
        };
      });
    } catch (err) {
      return fail(`error: image_locate failed: ${(err && err.message) || err}`);
    }
  }

  // ── browser_read_file ──
  async function browser_read_file(args = {}) {
    try {
      const filename = args.filename;
      if (typeof filename !== 'string' || !filename.trim()) {
        return fail("error: 'filename' is required");
      }
      const base = path.resolve(homedir, '.aanya', 'browser');
      const raw = filename.trim();
      const expanded = raw === '~' || raw.startsWith('~/')
        ? path.join(homedir, raw.slice(1))
        : raw;
      const target = path.isAbsolute(expanded)
        ? path.resolve(expanded)
        : path.resolve(base, expanded);
      if (!pathInside(base, target)) {
        return fail('error: path outside ~/.aanya/browser');
      }
      const st = await statOrNull(target);
      if (!st) return fail(`error: no such file: ${target}`);
      if (!st.isFile()) return fail(`error: not a file: ${target}`);
      // Symlinks must not smuggle a read out of the directory.
      let realBase = base;
      try { realBase = await fsp.realpath(base); } catch { /* base itself missing is fine */ }
      const realTarget = await fsp.realpath(target);
      if (!pathInside(realBase, realTarget)) {
        return fail('error: path outside ~/.aanya/browser');
      }
      const name = path.basename(target);
      return await withTemp(async (dir) => {
        const work = path.join(dir, `input${path.extname(target) || '.bin'}`);
        await fsp.copyFile(realTarget, work);
        const sniff = sniffImage(await fsp.readFile(work));
        if (sniff.kind === 'other') {
          return fail(`error: not an image file: ${name}`);
        }
        const fin = await finalizeImage(work, { name });
        if (fin.error) return fail(fin.error);
        return {
          ok: true,
          payload: payload([entry(fin, name, target)], {
            text: `Browser file ${name}.`,
            context: `File written by the Mac's browser automation: ${name} (${st.size} bytes).`,
            downscaled: fin.downscaled,
          }),
        };
      });
    } catch (err) {
      return fail(`error: browser_read_file failed: ${(err && err.message) || err}`);
    }
  }

  return { screen_capture, view_image, image_locate, browser_read_file };
}

module.exports = {
  createMediaTools,
  runCmd,
  childEnv,
  sniffImage,
  parseRegion,
  parseAtSeconds,
  formatContext,
  pathInside,
  expandPath,
  b64Len,
  MAX_B64_CHARS,
  MAX_FRAMES,
  SCREEN_MAX_EDGE,
  CAP_EDGES,
  VIDEO_EXT,
  CHROMIUM_APPS,
  PERMISSION_ERROR,
  defaultScreenAccessStatus,
  CANCELLED_ERROR,
};
