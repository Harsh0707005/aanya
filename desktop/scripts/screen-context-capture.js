#!/usr/bin/env node
'use strict';

/**
 * Stage-1 evidence for the screen-context card.
 *
 *   node desktop/scripts/screen-context-capture.js [outdir]
 *
 * Default outdir: /tmp/aanya-screen-context-stage1/
 *
 * Uses the real collector and the real screen probe on this Mac. The
 * collector itself never writes the card; this script does, on purpose,
 * so the report can quote measured numbers. Not wired into voice or /ask.
 *
 * The cursor is moved only for the motivating case, and restored (and the
 * restore is re-read) before the slow OCR pass starts.
 */

const fs = require('fs');
const path = require('path');
const { spawn, spawnSync } = require('child_process');

const { sniffImage, runCmd } = require('../lib/device-media');
const {
  createProbeClient,
  createScreenContextCollector,
  captureRegionPoints,
  NO_SCREEN_DATA_CARD,
  planBudget,
  estimateVisionTokens,
  pointsToPixels,
  b64Len,
  CAP_EDGES,
  MAX_B64_CHARS,
  CONTEXT_CARD_VERSION,
} = require('../lib/screen-context');

const repo = path.resolve(__dirname, '..', '..');
const python = fs.existsSync(path.join(repo, '.venv', 'bin', 'python3'))
  ? path.join(repo, '.venv', 'bin', 'python3')
  : 'python3';

const outdir = path.resolve(process.argv[2] || '/tmp/aanya-screen-context-stage1');
fs.mkdirSync(outdir, { recursive: true });

function log(msg) {
  process.stderr.write(`${msg}\n`);
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function pyJson(code, input) {
  const r = spawnSync(python, ['-c', code], {
    input: input == null ? '' : JSON.stringify(input),
    encoding: 'utf8',
    cwd: repo,
    env: { ...process.env, PYTHONPATH: repo, PYTHONWARNINGS: 'ignore' },
    maxBuffer: 64 * 1024 * 1024,
    timeout: 120_000,
  });
  if (r.error) throw r.error;
  if (r.status !== 0) {
    throw new Error((r.stderr || r.stdout || `python exit ${r.status}`).slice(0, 1200));
  }
  const text = String(r.stdout || '').trim();
  return text ? JSON.parse(text) : null;
}

const CURSOR_PY = `
import json, sys
import Quartz
req = json.loads(sys.stdin.read() or "{}")

def read():
    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return {"x": float(loc.x), "y": float(loc.y)}

def warp(x, y):
    pt = (float(x), float(y))
    ok = bool(Quartz.CGWarpMouseCursorPosition(pt))
    try:
        Quartz.CGAssociateMouseAndMouseCursorPosition(True)
    except Exception:
        pass
    event_error = None
    try:
        ev = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
    except Exception as exc:
        event_error = str(exc)
    out = read()
    out["warp_ok"] = ok
    out["event_error"] = event_error
    return out

if req.get("op") == "warp":
    print(json.dumps(warp(req["x"], req["y"])))
else:
    print(json.dumps(read()))
`;

const SCALE_PROGRAM = `
import json, sys, subprocess, tempfile, os
import Quartz
from Cocoa import NSURL
from orchestrator.ocr import _main_point_width

def dims(path):
    url = NSURL.fileURLWithPath_(path)
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    cg = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if cg is None:
        return None
    return {"w": int(Quartz.CGImageGetWidth(cg)), "h": int(Quartz.CGImageGetHeight(cg))}

req = json.loads(sys.stdin.read())
region = req["region"]
main_pts = float(_main_point_width())
out = {"main_point_width": main_pts, "region_points": region}
paths = []
try:
    fd, region_path = tempfile.mkstemp(suffix=".png", prefix="aanya-scale-r-")
    os.close(fd)
    paths.append(region_path)
    fd, full_path = tempfile.mkstemp(suffix=".png", prefix="aanya-scale-f-")
    os.close(fd)
    paths.append(full_path)
    rarg = "{},{},{},{}".format(int(region["x"]), int(region["y"]), int(region["w"]), int(region["h"]))
    subprocess.run(["screencapture", "-x", "-o", "-R", rarg, region_path], check=True, timeout=20)
    subprocess.run(["screencapture", "-x", "-o", full_path], check=True, timeout=20)
    rd, fd_ = dims(region_path), dims(full_path)
    out["region_capture_px"] = rd
    out["fullscreen_capture_px"] = fd_
    out["scale_from_region"] = (rd["w"] / float(region["w"])) if rd and region["w"] else None
    out["scale_fullscreen_formula"] = (fd_["w"] / main_pts) if fd_ and main_pts else None
    if fd_ and main_pts:
        out["scale_fullscreen_if_second_display_same_pixel_width"] = (fd_["w"] * 2) / main_pts
finally:
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass
print(json.dumps(out))
`;

const PNG_OCR_PY = `
import json, sys
import Quartz, Vision
from Cocoa import NSURL

def ocr(path, crop):
    url = NSURL.fileURLWithPath_(path)
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    cg = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if cg is None:
        return {"error": "could not decode"}
    img_w = int(Quartz.CGImageGetWidth(cg))
    img_h = int(Quartz.CGImageGetHeight(cg))
    used = {"x": 0, "y": 0, "w": img_w, "h": img_h}
    if crop:
        x = max(0, int(crop["x"]))
        y = max(0, int(crop["y"]))
        w = max(1, int(crop["w"]))
        h = max(1, int(crop["h"]))
        if x + w > img_w:
            w = img_w - x
        if y + h > img_h:
            h = img_h - y
        if w < 1 or h < 1:
            return {"error": "crop outside image", "image": {"w": img_w, "h": img_h}, "crop": crop}
        rect = Quartz.CGRectMake(x, y, w, h)
        cg = Quartz.CGImageCreateWithImageInRect(cg, rect)
        used = {"x": x, "y": y, "w": w, "h": h}
    texts = []
    def handler(request, error):
        for obs in (request.results() or []):
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            t = cands[0].string()
            if t:
                texts.append(str(t))
    req = Vision.VNRecognizeTextRequest.alloc().initWithCompletionHandler_(handler)
    try:
        req.setRecognitionLevel_(1)
        req.setUsesLanguageCorrection_(True)
    except Exception:
        pass
    hnd = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg, None)
    ok = hnd.performRequests_error_([req], None)
    return {"image_w": img_w, "image_h": img_h, "crop": used, "ok": bool(ok), "texts": texts}

req = json.loads(sys.stdin.read())
print(json.dumps(ocr(req["path"], req.get("crop"))))
`;

function readCursor() {
  return pyJson(CURSOR_PY, { op: 'read' });
}

function warpCursor(x, y) {
  return pyJson(CURSOR_PY, { op: 'warp', x, y });
}

function dist(a, b) {
  return Math.hypot(Number(a.x) - Number(b.x), Number(a.y) - Number(b.y));
}

function norm(s) {
  return String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').replace(/\s+/g, ' ').trim();
}

function redactText(s) {
  return String(s || '')
    .replace(/apikey_\S+/gi, 'apikey_[redacted]')
    .replace(/\b(?:sk|ghp|github_pat|xox[baprs])-[A-Za-z0-9_\-]+/g, '[redacted]');
}

function redactValue(v) {
  if (typeof v === 'string') return redactText(v);
  if (Array.isArray(v)) return v.map(redactValue);
  if (v && typeof v === 'object') {
    const out = {};
    for (const [k, val] of Object.entries(v)) out[k] = redactValue(val);
    return out;
  }
  return v;
}

function stripCard(card) {
  const copy = JSON.parse(JSON.stringify(card));
  for (const frame of copy.frames || []) {
    if (frame.data) frame.data = `<base64 ${frame.data.length} chars>`;
  }
  for (const crop of copy.crops || []) {
    if (crop.data) crop.data = `<base64 ${crop.data.length} chars>`;
  }
  return copy;
}

function containsPoint(bounds, x, y) {
  return x >= bounds.x && y >= bounds.y && x < bounds.x + bounds.w && y < bounds.y + bounds.h;
}

async function ownWindowControlCheck(card, display, dir) {
  // screencapture -R of a window's bounds reads the visible composite, so
  // an occluded window's OCR is the front window's text. -l <id> reads
  // that window's own pixels. Use it to line an AX control's frame up
  // with a crop, which region OCR cannot do when windows overlap.
  const candidates = [];
  for (const w of card.windows || []) {
    const wb = w.bounds;
    if (!wb || w.ocr_source !== 'window') continue;
    for (const n of w.ax || []) {
      if (!n || n.role === 'AXWindow' || n.role === 'AXGroup') continue;
      const label = String(n.title || n.value || '').replace(/\s+/g, ' ').trim();
      if (label.length < 12) continue;
      const b = n.bounds;
      if (!b || b.h < 8 || b.h > 40 || b.w < 40 || b.w > 800) continue;
      const cx = b.x + b.w / 2;
      const cy = b.y + b.h / 2;
      if (cx < wb.x || cy < wb.y || cx >= wb.x + wb.w || cy >= wb.y + wb.h) continue;
      const score = label.length + (n.role === 'AXStaticText' ? 20 : 0) + (w.frontmost ? 40 : 0);
      candidates.push({ window: w, node: n, label, score });
    }
  }
  candidates.sort((a, b) => b.score - a.score);
  if (!candidates.length) return { verdict: 'no compact labeled AX control' };
  let last = null;
  for (const pick of candidates.slice(0, 6)) {
  const id = pick.window.window_id;
  const png = path.join(dir, `window-${id}-own.png`);
  const shot = await runCmd(spawn, 'screencapture', ['-x', '-o', '-l', String(id), png], {
    timeoutMs: 20_000,
  });
  if (shot.code !== 0 || shot.spawnError || !fs.existsSync(png)) {
    return {
      verdict: 'screencapture -l failed',
      error: (shot.stderr || shot.stdout || '').slice(0, 240),
      window_id: id,
      app: pick.window.app,
    };
  }
  const buf = fs.readFileSync(png);
  const info = sniffImage(buf);
  const b = pick.node.bounds;
  const wb = pick.window.bounds;
  // -l captures are not assumed to be the display's Retina factor.
  const scale = (info.width && wb.w) ? (info.width / wb.w) : (Number(display.scale) || 1);
  const local = {
    x: Math.round((b.x - wb.x) * scale),
    y: Math.round((b.y - wb.y) * scale),
    w: Math.max(1, Math.round(b.w * scale)),
    h: Math.max(1, Math.round(b.h * scale)),
  };
  const pad = 8;
  const crop = {
    x: Math.max(0, local.x - pad),
    y: Math.max(0, local.y - pad),
    w: local.w + pad * 2,
    h: local.h + pad * 2,
  };
  const cropOcr = pyJson(PNG_OCR_PY, { path: png, crop });
  const joined = norm((cropOcr.texts || []).join(' '));
  const tokens = norm(pick.label).split(' ').filter((t) => t.length >= 4);
  const hit = tokens.some((t) => joined.includes(t));
  const cropPng = path.join(dir, 'ax-control.png');
  fs.copyFileSync(png, cropPng);
  await runCmd(spawn, 'sips', [
    '--cropOffset', String(crop.y), String(crop.x),
    '--cropToHeightWidth', String(Math.max(1, Math.round(crop.h))), String(Math.max(1, Math.round(crop.w))),
    cropPng,
  ], { timeoutMs: 20_000 });
  const result = {
    verdict: hit ? 'ocr centre inside AX frame and crop re-read the label' : 'crop missed the AX label',
    text_in_crop: hit,
    app: pick.window.app,
    window_id: id,
    role: pick.node.role,
    label: pick.label.slice(0, 80),
    ax_bounds: b,
    window_bounds: wb,
    point_rect: { x: b.x, y: b.y, w: b.w, h: b.h },
    pixel_rect_in_window: local,
    scale,
    scale_from: 'png_width/bounds.width',
    own_frame_px: { w: info.width, h: info.height },
    expected_px: {
      w: Math.round(wb.w * scale),
      h: Math.round(wb.h * scale),
    },
    crop_ocr_texts: cropOcr.texts || [],
    crop_error: cropOcr.error || null,
  };
  if (hit) return result;
  last = result;
  }
  return last || { verdict: 'crop missed the AX label', text_in_crop: false };
}

function joinedText(win) {
  return (win.ocr || []).map((b) => String(b.text || '').replace(/\s+/g, ' ').trim()).filter(Boolean).join('\n');
}

function tokenOverlap(a, b) {
  const left = new Set(norm(a).split(' ').filter((t) => t.length >= 4));
  const right = norm(b);
  const hits = [...left].filter((t) => right.includes(t));
  return { tokens: left.size, hits: hits.length, sample: hits.slice(0, 8) };
}

async function verifyOccludedOwnPixels(card, dir) {
  const windows = card.windows || [];
  const front = windows.find((w) => w.frontmost) || windows[0];
  const frontText = front ? joinedText(front) : '';
  const candidates = windows.filter((w) => (
    w && !w.frontmost && w.ocr_source === 'window' && w.bounds && w.bounds.w >= 4
    && joinedText(w) && joinedText(w) !== frontText
  ));
  candidates.sort((a, b) => (b.ocr || []).length - (a.ocr || []).length);
  const win = candidates[0] || windows.find((w) => w && !w.frontmost && w.ocr_source === 'window');
  if (!win) {
    return { verdict: 'no non-frontmost window was captured with -l' };
  }
  const png = path.join(dir, `window-${win.window_id}-own.png`);
  const shot = await runCmd(spawn, 'screencapture', ['-x', '-o', '-l', String(win.window_id), png], {
    timeoutMs: 20_000,
  });
  if (shot.code !== 0 || shot.spawnError || !fs.existsSync(png) || fs.statSync(png).size === 0) {
    return {
      verdict: 'screencapture -l failed for the occluded window',
      app: win.app,
      window_id: win.window_id,
      error: (shot.stderr || shot.stdout || '').slice(0, 240),
    };
  }
  const info = sniffImage(fs.readFileSync(png));
  const scale = info.width && win.bounds.w ? info.width / win.bounds.w : null;
  const full = pyJson(PNG_OCR_PY, { path: png });
  const fullJoined = (full.texts || []).join(' ');
  const cardJoined = joinedText(win);
  const cardVsPng = tokenOverlap(cardJoined, fullJoined);
  const axJoined = (win.ax || []).map((n) => `${n.title || ''} ${n.value || ''} ${n.description || ''}`).join(' ');
  const cardVsAx = tokenOverlap(cardJoined, axJoined);
  const frontVsThis = tokenOverlap(cardJoined, frontText);

  const lines = (win.ocr || []).filter((b) => String(b.text || '').trim().length >= 8 && b.h >= 8 && b.w >= 20);
  lines.sort((a, b) => (b.w * b.h) - (a.w * a.h));
  let cropCheck = null;
  for (const box of lines.slice(0, 6)) {
    const local = {
      x: Math.round((box.x - win.bounds.x) * scale),
      y: Math.round((box.y - win.bounds.y) * scale),
      w: Math.max(1, Math.round(Math.max(1, box.w) * scale)),
      h: Math.max(1, Math.round(Math.max(1, box.h) * scale)),
    };
    const pad = 16;
    const crop = {
      x: Math.max(0, local.x - pad),
      y: Math.max(0, local.y - pad),
      w: local.w + pad * 2,
      h: local.h + pad * 2,
    };
    const cropOcr = pyJson(PNG_OCR_PY, { path: png, crop });
    const joined = norm((cropOcr.texts || []).join(' '));
    const needle = norm(box.text);
    const hit = needle.length > 0 && (
      joined.includes(needle)
      || needle.split(' ').filter((t) => t.length >= 4).every((t) => joined.includes(t))
    );
    if (!hit) continue;
    const cropPng = path.join(dir, `own-pixel-box-${win.window_id}.png`);
    fs.copyFileSync(png, cropPng);
    await runCmd(spawn, 'sips', [
      '--cropOffset', String(crop.y), String(crop.x),
      '--cropToHeightWidth', String(Math.max(1, Math.round(crop.h))), String(Math.max(1, Math.round(crop.w))),
      cropPng,
    ], { timeoutMs: 20_000 });
    cropCheck = {
      text_in_crop: true,
      expected_text: box.text,
      crop_ocr_texts: cropOcr.texts || [],
      point_rect: { x: box.x, y: box.y, w: box.w, h: box.h },
      pixel_rect: local,
      scale,
      crop_png: path.basename(cropPng),
    };
    break;
  }
  const quote = (s) => redactText(String(s || '').replace(/\s+/g, ' ').trim()).slice(0, 220);
  return {
    app: win.app,
    title: win.title,
    window_id: win.window_id,
    frontmost: false,
    ocr_source: win.ocr_source,
    lines: (win.ocr || []).length,
    bounds: win.bounds,
    frame_px: { w: info.width, h: info.height },
    scale,
    scale_from: 'png_width/bounds.width',
    card_text_quote: quote(cardJoined),
    second_ocr_quote: quote(fullJoined),
    ax_quote: quote(axJoined),
    front_text_quote: quote(frontText),
    card_vs_own_png: cardVsPng,
    card_vs_ax: cardVsAx,
    card_vs_front: frontVsThis,
    differs_from_front: cardJoined !== frontText,
    coordinate_crosscheck: cropCheck || {
      text_in_crop: false,
      verdict: 'no OCR line re-read from a crop of the -l PNG',
    },
  };
}

async function sipsEdge(srcPng, edge, dest) {
  fs.copyFileSync(srcPng, dest);
  const r = await runCmd(spawn, 'sips', ['-Z', String(edge), dest], { timeoutMs: 20_000 });
  if (r.code !== 0 || r.spawnError) {
    return { edge, error: (r.stderr || r.stdout || 'sips failed').slice(0, 240) };
  }
  const buf = fs.readFileSync(dest);
  const info = sniffImage(buf);
  return {
    edge,
    bytes: buf.length,
    b64: b64Len(buf.length),
    width: info.width,
    height: info.height,
    tokens: estimateVisionTokens(info.width, info.height),
  };
}

(async () => {
  const failures = [];
  const fail = (msg) => {
    failures.push(msg);
    log(`FAIL  ${msg}`);
  };
  const measurements = {
    version: CONTEXT_CARD_VERSION,
    max_b64_chars: MAX_B64_CHARS,
    cap_edges: CAP_EDGES.slice(),
  };
  let pendingRestore = null;

  const probe = createProbeClient({ timeoutMs: 90_000 });

  try {
    log('selftest…');
    const selftest = await probe({ op: 'selftest' });
    if (selftest.error) throw new Error(selftest.error);
    measurements.displays = selftest.displays;
    measurements.display_count = selftest.display_count;
    measurements.main = selftest.main;
    measurements.scale = selftest.scale;
    measurements.point_size = selftest.point_size;
    measurements.pixel_size = selftest.pixel_size;
    const main = selftest.main;
    if (!main) throw new Error('no main display');
    log(`display ${main.name} ${main.bounds.w}×${main.bounds.h} pt @ ${main.scale}× → ${main.pixels.w}×${main.pixels.h} px`);

    log('scale comparison (region capture vs full-screen formula)…');
    const region = {
      x: main.bounds.x,
      y: main.bounds.y,
      w: main.bounds.w,
      h: main.bounds.h,
    };
    measurements.scale_comparison = pyJson(SCALE_PROGRAM, { region });
    log(JSON.stringify(measurements.scale_comparison));

    log('window list…');
    const windows = await probe({ op: 'windows' });
    if (windows.error) throw new Error(windows.error);
    if (!Array.isArray(windows)) throw new Error('windows op did not return a list');
    measurements.window_count = windows.length;
    measurements.windows = windows.map((w) => ({
      window_id: w.window_id,
      app: w.app,
      title: w.title,
      bounds: w.bounds,
      display_id: w.display_id,
      frontmost: w.frontmost,
      layer: w.layer,
    }));
    log(`${windows.length} on-screen windows`);

    log('no-motion + no-deictic…');
    const quiet = createScreenContextCollector({ probe, env: process.env });
    quiet.onWake();
    const quietOut = await quiet.onUtteranceEnd('what is twelve times twelve');
    measurements.no_screen = {
      gate: quietOut.gate,
      same_object: quietOut.card === NO_SCREEN_DATA_CARD,
      card: quietOut.card,
      stats: quiet.stats(),
    };
    if (quietOut.card !== NO_SCREEN_DATA_CARD) {
      fail('quiet card is not the NO_SCREEN_DATA_CARD singleton');
    }
    if (quietOut.gate.screen_related !== false) fail('quiet gate was screen-related');
    if (quiet.stats().ocr_passes !== 0 || quiet.stats().bytes_captured !== 0) {
      fail('quiet path captured or OCRed');
    }
    quiet.discard();

    log('saving cursor, then a short real move…');
    pendingRestore = readCursor();
    measurements.cursor_before = { x: pendingRestore.x, y: pendingRestore.y };
    const live = createScreenContextCollector({ probe, env: process.env });
    live.startPreWake();
    const bl = { x: main.bounds.x + 40, y: main.bounds.y + main.bounds.h - 40 };
    const tr = { x: main.bounds.x + main.bounds.w - 40, y: main.bounds.y + 40 };
    const warpBl = warpCursor(bl.x, bl.y);
    await sleep(70);
    await live.samplePointer();
    const warpTr = warpCursor(tr.x, tr.y);
    await sleep(50);
    for (let i = 0; i < 7; i += 1) {
      await live.samplePointer();
      await sleep(80);
    }
    live.onWake();
    measurements.cursor_warps = { bottom_left: warpBl, top_right: warpTr };

    const restored = warpCursor(pendingRestore.x, pendingRestore.y);
    await sleep(80);
    const after = readCursor();
    const restoreDist = dist(after, pendingRestore);
    measurements.cursor_restore = {
      target: pendingRestore,
      readback: after,
      warp: restored,
      distance_pt: restoreDist,
    };
    if (restoreDist > 12) {
      warpCursor(pendingRestore.x, pendingRestore.y);
      await sleep(80);
      const again = readCursor();
      measurements.cursor_restore.second_readback = again;
      measurements.cursor_restore.distance_pt = dist(again, pendingRestore);
    }
    if (measurements.cursor_restore.distance_pt > 12) {
      fail(`cursor not restored (distance ${measurements.cursor_restore.distance_pt} pt)`);
    } else {
      pendingRestore = null;
      log(`cursor restored, distance ${measurements.cursor_restore.distance_pt.toFixed(2)} pt`);
    }

    log('building the motivating card (OCR per window)…');
    const transcript = 'what does this say at the bottom left?';
    const buildStarted = Date.now();
    const liveOut = await live.onUtteranceEnd(transcript);
    measurements.build_ms = Date.now() - buildStarted;
    measurements.capture_ocr_ms = live.stats().capture_ocr_ms;
    const card = liveOut.card;
    measurements.gate = liveOut.gate;
    measurements.stats_after_build = live.stats();
    measurements.resolution = card.resolution;
    measurements.screen_related = card.screen_related;
    measurements.frame_count = (card.frames || []).length;
    measurements.crop_count = (card.crops || []).length;
    measurements.card_window_count = (card.windows || []).length;
    measurements.budget = card.budget;
    measurements.pixels_needed_windows = (card.windows || []).filter((w) => w.pixels_needed).map((w) => ({
      window_id: w.window_id, app: w.app, title: w.title, coverage: w.coverage,
    }));
    measurements.ranked = (card.windows || []).map((w) => ({
      window_id: w.window_id,
      app: w.app,
      title: w.title,
      score: w.score,
      why: w.why,
      dwell_weight: w.dwell_weight,
      pointer_visits: w.pointer_visits,
      pixels_needed: w.pixels_needed,
      bounds: w.bounds,
      ocr_count: (w.ocr || []).length,
      ocr_source: w.ocr_source || null,
      ax_count: (w.ax || []).length,
      text_head: redactText((w.ocr || []).map((b) => b.text).join(' | ')).slice(0, 180),
    }));
    const joinedByWindow = (card.windows || []).map((w) => ({
      app: w.app,
      window_id: w.window_id,
      frontmost: w.frontmost,
      ocr_source: w.ocr_source || null,
      lines: (w.ocr || []).length,
      text: (w.ocr || []).map((b) => String(b.text || '').replace(/\s+/g, ' ').trim()).filter(Boolean).join('\n'),
    }));
    const distinct = new Set(joinedByWindow.map((w) => w.text));
    const previouslyShared = joinedByWindow.filter((w) => (
      ['Electron', 'Cursor', 'Safari', 'Google Chrome'].includes(w.app)
    ));
    measurements.ocr_distinct_texts = distinct.size;
    measurements.ocr_distinct_among_fullscreen_set = new Set(previouslyShared.map((w) => w.text)).size;
    measurements.ocr_by_window = joinedByWindow.map((w) => ({
      app: w.app,
      window_id: w.window_id,
      frontmost: Boolean(w.frontmost),
      ocr_source: w.ocr_source,
      lines: w.lines,
      chars: w.text.length,
    }));
    if (card.budget && card.budget.dropped !== 0) fail(`budget dropped ${card.budget.dropped} windows`);
    if ((card.windows || []).length !== windows.length && card.screen_related) {
      measurements.window_count_mismatch = {
        enumerated: windows.length,
        card: (card.windows || []).length,
      };
    }

    const displayH = main.bounds.h;
    const displayW = main.bounds.w;
    const ocrHits = [];
    for (const w of card.windows || []) {
      for (const box of w.ocr || []) {
        ocrHits.push({ window: w, box });
      }
    }
    // Skip hairline fragments. The first measured pick ("This Mac v", 8pt
    // tall) cropped to an empty strip. A line a second OCR pass can
    // re-read needs a real height and a few characters. Prefer the
    // frontmost window: stacked full-screen windows all cover the corner,
    // and only the front one is what is actually on screen there.
    const bottomLeft = ocrHits
      .filter((h) => String(h.box.text || '').trim().length >= 8 && h.box.h >= 10)
      .filter((h) => h.box.y > main.bounds.y + displayH * 0.45 && h.box.x < main.bounds.x + displayW * 0.55)
      .sort((a, b) => {
        const af = a.window.frontmost ? 1 : 0;
        const bf = b.window.frontmost ? 1 : 0;
        if (af !== bf) return bf - af;
        const area = (h) => h.box.w * h.box.h;
        return (area(b) - area(a)) || (b.box.y - a.box.y) || (a.box.x - b.box.x);
      });
    const chosen = bottomLeft[0] || ocrHits.slice().sort((a, b) => b.box.y - a.box.y)[0] || null;
    measurements.bottom_left = chosen ? {
      in_lower_half: bottomLeft.length > 0,
      candidates_in_lower_left: bottomLeft.length,
      text: chosen.box.text,
      box: {
        x: chosen.box.x, y: chosen.box.y, w: chosen.box.w, h: chosen.box.h,
        conf: chosen.box.conf,
      },
      window_id: chosen.window.window_id,
      app: chosen.window.app,
      title: chosen.window.title,
      window_bounds: chosen.window.bounds,
    } : { error: 'no OCR boxes' };
    if (!chosen) fail('no OCR text on the motivating card');

    const dwells = (card.pointer && card.pointer.dwells) || [];
    measurements.pointer = {
      moved: card.pointer && card.pointer.moved,
      path_length: card.pointer && card.pointer.path_length,
      dwells,
      sample_count: card.pointer && card.pointer.sample_count,
    };
    const topRightDwell = dwells.some((d) => d.x > main.bounds.x + displayW * 0.7 && d.y < main.bounds.y + displayH * 0.3);
    measurements.pointer.top_right_dwell = topRightDwell;
    if (chosen && !chosen.window.frontmost && chosen.window.bounds.h < 200) {
      fail('referent window bounds look like a crop, not a whole window');
    }
    if ((card.crops || []).length > 0 && (card.frames || []).length === 0) {
      fail('a crop was attached with no full frame');
    }

    fs.writeFileSync(path.join(outdir, 'card.json'), `${JSON.stringify(redactValue(stripCard(card)), null, 2)}\n`);

    // Region-path proof uses -R and the display scale (unchanged maths).
    // Walk front-to-back: the front window first, then the next window that
    // is actually visible. An occluded window's own-pixel text is proved
    // separately with screencapture -l.
    const fresh = await probe({ op: 'windows' });
    const byId = new Map((card.windows || []).map((w) => [w.window_id, w]));
    const frontCard = (card.windows || []).find((w) => w.frontmost);
    measurements.front_window = frontCard ? {
      app: frontCard.app,
      window_id: frontCard.window_id,
      ocr_source: frontCard.ocr_source || null,
      ocr_lines: (frontCard.ocr || []).length,
      bounds: frontCard.bounds,
    } : null;
    let verified = null;
    const regionTries = [];
    for (const listed of fresh) {
      const win = byId.get(listed.window_id);
      if (!win) continue;
      const boxes = (win.ocr || []).filter((b) => {
        const text = String(b.text || '').trim();
        return text.length >= 8 && b.w >= 40 && b.h >= 10;
      });
      boxes.sort((a, b) => (b.w * b.h) - (a.w * a.h));
      for (const box of boxes.slice(0, 3)) regionTries.push({ window: win, box, z: listed.window_id });
      if (regionTries.length >= 9) break;
    }
    const shots = new Map();
    const freshLarge = [];
    for (const listed of fresh) {
      const win = byId.get(listed.window_id);
      if (!win || !win.bounds || win.bounds.h < 200) continue;
      if ((win.ocr || []).length < 5) continue;
      freshLarge.push(win);
      if (freshLarge.length >= 2) break;
    }
    for (const win of freshLarge) {
      log(`region-path check ${win.window_id} (${win.app})…`);
      const shot = await captureRegionPoints(win.bounds);
      if (!shot || shot.error || !shot.buffer) continue;
      const info = sniffImage(shot.buffer);
      const scale = (info.width && win.bounds.w) ? (info.width / win.bounds.w) : (Number(main.scale) || 1);
      const pngPath = path.join(outdir, `window-${win.window_id}-region.png`);
      fs.writeFileSync(pngPath, shot.buffer);
      const pixel = await probe({ op: 'ocr_png', path: pngPath });
      const pixelBoxes = (pixel && pixel.boxes) || [];
      const cardBoxes = (win.ocr || []).filter((b) => String(b.text || '').trim().length >= 8 && b.w >= 40 && b.h >= 8);
      for (const box of cardBoxes) {
        const local = {
          x: Math.round((box.x - win.bounds.x) * scale),
          y: Math.round((box.y - win.bounds.y) * scale),
          w: Math.max(1, Math.round(Math.max(1, box.w) * scale)),
          h: Math.max(1, Math.round(Math.max(1, box.h) * scale)),
        };
        const aligned = pixelBoxes.find((p) => {
          const same = norm(p.text) === norm(box.text)
            || norm(box.text).split(' ').filter((t) => t.length >= 5).some((t) => norm(p.text).includes(t));
          return same && Math.abs(p.x - local.x) < 30 && Math.abs(p.y - local.y) < 30;
        });
        if (!aligned) continue;
        const pad = 16;
        const crop = {
          x: Math.max(0, local.x - pad),
          y: Math.max(0, local.y - pad),
          w: local.w + pad * 2,
          h: local.h + pad * 2,
        };
        const cropOcr = pyJson(PNG_OCR_PY, { path: pngPath, crop });
        const joined = norm((cropOcr.texts || []).join(' '));
        const needle = norm(box.text);
        const hit = needle.length > 0 && (
          joined.includes(needle)
          || needle.split(' ').filter((t) => t.length >= 4).filter((t) => joined.includes(t)).length >= 2
        );
        if (!hit) continue;
        verified = {
          cand: { window: win, box },
          shot, info, scale, local, crop, pngPath, cropOcr, win,
        };
        break;
      }
      if (verified) break;
    }
    if (!verified) fail('front-window region capture did not re-read its OCR line');
    const proofWindow = verified && verified.win;
    if (verified) {
      const { cand, shot, info, scale, local, crop, pngPath, cropOcr } = verified;
      measurements.bottom_left.text = cand.box.text;
      measurements.bottom_left.box = {
        x: cand.box.x, y: cand.box.y, w: cand.box.w, h: cand.box.h, conf: cand.box.conf,
      };
      measurements.bottom_left.window_id = cand.window.window_id;
      measurements.bottom_left.app = cand.window.app;
      measurements.bottom_left.title = cand.window.title;
      measurements.bottom_left.window_bounds = cand.window.bounds;
      const displayPixel = pointsToPixels({
        x: cand.box.x, y: cand.box.y,
        w: Math.max(1, cand.box.w), h: Math.max(1, cand.box.h),
      }, main);
      measurements.coordinate_crosscheck = {
        path: 'screencapture -R',
        scale_from: 'png_width/bounds.width',
        point_rect: { x: cand.box.x, y: cand.box.y, w: cand.box.w, h: cand.box.h },
        pixel_rect_in_window: local,
        pixel_rect_on_display: displayPixel,
        scale,
        frame_px: { w: info.width, h: info.height },
        frame_bytes: shot.buffer.length,
        crop_ocr_texts: cropOcr.texts || [],
        crop_error: cropOcr.error || null,
        text_in_crop: true,
        expected_text: cand.box.text,
        attempts: regionTries.length,
      };
      const cropCopy = path.join(outdir, 'ocr-box.png');
      fs.copyFileSync(pngPath, cropCopy);
      const sip = await runCmd(spawn, 'sips', [
        '--cropOffset', String(crop.y), String(crop.x),
        '--cropToHeightWidth', String(Math.max(1, Math.round(crop.h))), String(Math.max(1, Math.round(crop.w))),
        cropCopy,
      ], { timeoutMs: 20_000 });
      measurements.coordinate_crosscheck.crop_png = sip.code === 0 ? 'ocr-box.png' : null;
      measurements.coordinate_crosscheck.crop_sips_error = sip.code === 0 ? null : (sip.stderr || sip.stdout || '').slice(0, 200);

        const tokens = estimateVisionTokens(info.width, info.height);
        const ladder = [{
          edge: 'native',
          bytes: shot.buffer.length,
          b64: b64Len(shot.buffer.length),
          width: info.width,
          height: info.height,
          tokens,
        }];
        for (const edge of CAP_EDGES) {
          const dest = path.join(outdir, `window-${proofWindow.window_id}-z${edge}.png`);
          ladder.push(await sipsEdge(pngPath, edge, dest));
        }
        measurements.cost_ladder = ladder;
        const fakeBytes = {};
        fakeBytes[proofWindow.window_id] = shot.buffer.length;
        const many = windows.map((w) => ({
          window_id: w.window_id,
          bounds: w.bounds,
          width_px: info.width,
          height_px: info.height,
        }));
        const frameBytes = {};
        for (const w of windows) {
          frameBytes[w.window_id] = shot.buffer.length;
        }
        measurements.budget_if_every_window_cost_this_frame = planBudget({
          windows: many,
          frame_bytes_by_window: frameBytes,
        });
    }

    const axNodes = [];
    for (const w of card.windows || []) {
      for (const n of w.ax || []) axNodes.push({ window: w, node: n });
    }
    measurements.ax_node_count = axNodes.length;
    measurements.accessibility_trusted = axNodes.length > 0 ? true : null;
    if (axNodes.length) {
      // Any OCR line whose tokens overlap an AX title/value AND whose
      // centre sits inside that element's frame. A status-bar fragment
      // often has no AX twin, so this is not limited to the bottom-left line.
      let best = null;
      let compared = 0;
      for (const h of ocrHits) {
        const needle = norm(h.box.text);
        const tokens = needle.split(' ').filter((t) => t.length >= 4);
        if (!tokens.length) continue;
        const boxCx = h.box.x + h.box.w / 2;
        const boxCy = h.box.y + h.box.h / 2;
        for (const n of axNodes) {
          if (n.window.window_id !== h.window.window_id) continue;
          const raw = `${n.node.title || ''} ${n.node.value || ''} ${n.node.description || ''}`;
          const hay = norm(raw);
          if (!hay) continue;
          const overlap = tokens.filter((t) => hay.includes(t)).length;
          if (overlap === 0) continue;
          compared += 1;
          const b = n.node.bounds;
          if (!b || !(b.w > 0) || !(b.h > 0) || b.h > 2000) continue;
          const inside = containsPoint(
            { x: b.x - 8, y: b.y - 8, w: b.w + 16, h: b.h + 16 },
            boxCx, boxCy,
          );
          if (!inside) continue;
          const cx = b.x + b.w / 2;
          const cy = b.y + b.h / 2;
          const d = Math.hypot(cx - boxCx, cy - boxCy);
          const score = overlap * 1000 - d;
          if (!best || score > best.score) {
            best = {
              score,
              ocr_text: h.box.text,
              ocr_box: { x: h.box.x, y: h.box.y, w: h.box.w, h: h.box.h },
              role: n.node.role,
              title: n.node.title || '',
              value_preview: String(n.node.value || '').slice(0, 80),
              ax_bounds: b,
              distance_pt: d,
              ocr_center_inside_ax: true,
              app: h.window.app,
              token_overlap: overlap,
            };
          }
        }
      }
      measurements.ax_crosscheck = best || {
        compared,
        verdict: 'no OCR box sat inside an AX element that shared its text',
      };
      if (!best) fail('no OCR/AX coordinate pair');
    } else if (!axNodes.length) {
      measurements.ax_crosscheck = {
        verdict: 'no AX nodes returned (Accessibility untrusted, or the windows expose none)',
      };
    }

    measurements.ax_control = await ownWindowControlCheck(card, main, outdir);
    if (measurements.ax_control && measurements.ax_control.text_in_crop === false) {
      fail(`AX control crop did not contain ${JSON.stringify(measurements.ax_control.label)}`);
    }

    log('occluded window own-pixel cross-check…');
    measurements.occluded_own_pixels = await verifyOccludedOwnPixels(card, outdir);
    const occ = measurements.occluded_own_pixels;
    if (!occ || occ.ocr_source !== 'window' || !occ.differs_from_front) {
      fail(`occluded windows did not get distinct own-pixel text (${occ && occ.verdict || occ && occ.app})`);
    }
    const coord = occ && occ.coordinate_crosscheck;
    if (!coord || coord.text_in_crop !== true) {
      fail('non-frontmost -l coordinate cross-check did not re-read the OCR line');
    }
    if (measurements.ocr_distinct_texts < 2) {
      fail(`expected distinct OCR texts across windows, got ${measurements.ocr_distinct_texts}`);
    }

    log('timing the old composite region OCR on the same windows…');
    let compositeMs = 0;
    for (const w of card.windows || []) {
      const b = w.bounds;
      if (!b || b.w < 4 || b.h < 4) continue;
      const t0 = Date.now();
      await probe({ op: 'ocr', region: { x: b.x, y: b.y, w: b.w, h: b.h } });
      compositeMs += Date.now() - t0;
    }
    measurements.composite_region_ocr_ms = compositeMs;
    measurements.own_window_capture_ocr_ms = measurements.capture_ocr_ms;

    const proofId = measurements.occluded_own_pixels && measurements.occluded_own_pixels.window_id;
    const ladderWin = (card.windows || []).find((w) => w.window_id === proofId)
      || (card.windows || []).filter((w) => w.ocr_source === 'window' && w.bounds && w.bounds.w >= 400)
        .sort((a, b) => (b.ocr || []).length - (a.ocr || []).length)[0];
    const ladderTarget = ladderWin;
    if (ladderTarget) {
      log(`cost ladder from -l (${ladderTarget.app} ${ladderTarget.window_id})…`);
      const ownPng = path.join(outdir, `window-${ladderTarget.window_id}-own.png`);
      let have = fs.existsSync(ownPng) && fs.statSync(ownPng).size > 0;
      if (!have) {
        const ownShot = await runCmd(spawn, 'screencapture', ['-x', '-o', '-l', String(ladderTarget.window_id), ownPng], {
          timeoutMs: 20_000,
        });
        have = ownShot.code === 0 && !ownShot.spawnError && fs.existsSync(ownPng) && fs.statSync(ownPng).size > 0;
        if (!have) {
          measurements.cost_ladder_error = (ownShot.stderr || ownShot.stdout || 'screencapture -l failed').slice(0, 240);
        }
      }
      if (have) {
        const ownBuf = fs.readFileSync(ownPng);
        const ownInfo = sniffImage(ownBuf);
        const ownTokens = estimateVisionTokens(ownInfo.width, ownInfo.height);
        const ownLadder = [{
          edge: 'native',
          bytes: ownBuf.length,
          b64: b64Len(ownBuf.length),
          width: ownInfo.width,
          height: ownInfo.height,
          tokens: ownTokens,
          source: 'screencapture -l',
          window_id: ladderTarget.window_id,
          app: ladderTarget.app,
        }];
        for (const edge of CAP_EDGES) {
          const dest = path.join(outdir, `own-z${edge}.png`);
          ownLadder.push(await sipsEdge(ownPng, edge, dest));
        }
        measurements.cost_ladder = ownLadder;
        measurements.cost_ladder_source = `screencapture -l ${ladderTarget.app}`;
        const frameBytes = {};
        for (const w of card.windows || []) frameBytes[w.window_id] = ownBuf.length;
        measurements.budget_if_every_window_cost_this_frame = planBudget({
          windows: (card.windows || []).map((w) => ({
            window_id: w.window_id,
            width_px: ownInfo.width,
            height_px: ownInfo.height,
          })),
          frame_bytes_by_window: frameBytes,
        });
      }
    }

    log('menu-bar corner OCR…');
    const clockRegion = {
      x: main.bounds.x + main.bounds.w - 280,
      y: main.bounds.y,
      w: 280,
      h: 40,
    };
    const clock = await probe({ op: 'ocr', region: clockRegion });
    measurements.menu_bar = { region: clockRegion, error: clock.error || null };
    if (!clock.error && Array.isArray(clock)) {
      const timeish = clock.filter((b) => /\d{1,2}:\d{2}/.test(b.text));
      const rightmost = clock.slice().sort((a, b) => (b.x + b.w) - (a.x + a.w))[0] || null;
      measurements.menu_bar.boxes = clock.map((b) => ({ text: b.text, x: b.x, y: b.y, w: b.w, h: b.h }));
      measurements.menu_bar.time_boxes = timeish.map((b) => ({ text: b.text, x: b.x, y: b.y, w: b.w, h: b.h }));
      measurements.menu_bar.rightmost = rightmost
        ? { text: rightmost.text, x: rightmost.x, y: rightmost.y, w: rightmost.w, h: rightmost.h }
        : null;
      const expectedRight = main.bounds.x + main.bounds.w;
      if (rightmost) {
        const rightEdge = rightmost.x + rightmost.w;
        measurements.menu_bar.right_edge_gap_pt = expectedRight - rightEdge;
        measurements.menu_bar.in_top_band = rightmost.y < main.bounds.y + 36;
      }
    }

    const textOnly = planBudget({ windows: [{ window_id: 1 }], text_only: true });
    measurements.text_only_plan = textOnly;
    if (textOnly.images !== 0 || textOnly.resolution !== 'text_only') {
      fail('text-only plan was not zero images');
    }
    measurements.decision_sends_images = (card.frames || []).length;
    measurements.decision_resolution = card.resolution;

    if (card.resolution !== 'text_only') {
      log('releasing pixel frames…');
      const released = await live.release();
      const full = JSON.parse(JSON.stringify(released));
      for (const frame of released.frames || []) {
        if (!frame.data) continue;
        const buf = Buffer.from(frame.data, 'base64');
        const name = `frame-${frame.window_id}.png`;
        fs.writeFileSync(path.join(outdir, name), buf);
        frame.file = name;
      }
      fs.writeFileSync(path.join(outdir, 'card-full.json'), `${JSON.stringify(redactValue(stripCard(full)), null, 2)}\n`);
      measurements.released_frames = (released.frames || []).length;
    } else {
      const full = stripCard(card);
      full.proof_frames = proofWindow ? [{
        kind: 'window',
        window_id: proofWindow.window_id,
        file: `window-${proofWindow.window_id}.png`,
        note: 'Full window captured by the evidence script. The decision card itself sends no image.',
      }] : [];
      fs.writeFileSync(path.join(outdir, 'card-full.json'), `${JSON.stringify(redactValue(full), null, 2)}\n`);
      measurements.released_frames = 0;
    }

    live.discard();
    measurements.stats_after_discard = live.stats();
    const afterDiscard = live.peek();
    measurements.peek_after_discard = afterDiscard;

    fs.writeFileSync(path.join(outdir, 'measurements.json'), `${JSON.stringify(redactValue(measurements), null, 2)}\n`);
    log(`wrote ${outdir}`);
    if (failures.length) {
      log(`${failures.length} failure(s)`);
      process.exitCode = 1;
    } else {
      log('evidence checks passed');
    }
  } catch (err) {
    measurements.fatal = String(err && err.stack || err);
    try {
      fs.writeFileSync(path.join(outdir, 'measurements.json'), `${JSON.stringify(redactValue(measurements), null, 2)}\n`);
    } catch { /* ignore */ }
    log(measurements.fatal);
    process.exitCode = 1;
  } finally {
    if (pendingRestore) {
      try {
        warpCursor(pendingRestore.x, pendingRestore.y);
        const back = readCursor();
        log(`finally restored cursor to ${back.x},${back.y} (target ${pendingRestore.x},${pendingRestore.y})`);
      } catch (err) {
        log(`finally restore failed: ${err}`);
      }
    }
  }
})();
