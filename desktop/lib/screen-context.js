'use strict';

/**
 * Device-side screen-context collector (stage 1). Voice mode is the only
 * caller, via desktop/lib/screen-turn.js. Text mode and /ask do not
 * construct a collector. Nothing here runs unless a caller does.
 *
 * Aanya should read the screen the way a person does: cheap peripheral
 * awareness, one targeted look, and no screen data at all when the
 * utterance never pointed at the screen. The unit of transmission is a
 * context card (version CONTEXT_CARD_VERSION). Wire format:
 * docs/screen-context-card.md.
 *
 * Coordinate space
 *   Global screen points, top-left origin — the same space Electron
 *   `screen.getCursorScreenPoint()`, CGWindow bounds, AX frames, and
 *   `screencapture -R` share. Secondary displays have non-zero origins
 *   and may be negative. `screencapture -R` takes POINTS and writes a
 *   PNG at the display backing scale (2 on this Mac's Retina panel).
 *   Pixel crops are `pointsToPixels`. OCR is per window, never a full-screen
 *   `ocr_screen(None)` (that path divides by the main display's point width).
 *
 *   Each window is captured with `screencapture -x -o -l <window_id>` so
 *   the pixels belong to that window even when it is occluded. `-o` is
 *   required: without it macOS pads the PNG with the window's drop shadow
 *   and the pixel↔point map breaks. Scale for an own-window capture is
 *   `png_width / bounds.width`, per image, not the display Retina factor.
 *   If `-l` fails, the file is empty, or the window id is unusable, that
 *   one window falls back to `-R` of its bounds (the visible composite)
 *   and the card continues. `ocr_source` / `pixels_source` are `"window"`
 *   or `"composite"`. `"composite"` means the text may belong to whatever
 *   is on top there.
 *
 * Relevance gate (asymmetric)
 *   Screen context is attached only when the transcript has a deictic
 *   word OR the pointer actually moved during the capture window (which
 *   includes a few seconds of pre-wake buffer — people line the cursor up
 *   before they say "aanya"). No motion and no deixis → NO_SCREEN_DATA_CARD,
 *   byte-for-byte the "transcript only" case. A stationary cursor is not
 *   motion, even if the samples form a dwell: `pointer_dwelled` is only
 *   true when `moved` is also true, so a dwell implies motion.
 *
 *   Deixis is recall-biased. Any listed word counts, including "this" /
 *   "that" used grammatically. A false positive only spends a local OCR
 *   pass; a false negative drops the feature. Phrases ("on screen",
 *   "this page") are matched first and consume their span so "this page"
 *   is one match, not also a bare "this".
 *
 * What a positive card carries
 *   Every on-screen window, ranked, with OCR boxes, the AX element map,
 *   and the pointer path. Pixels are the fallback. When OCR/AX text is
 *   enough, resolution is `text_only` and frames is empty — no image bytes.
 *   A crop is never the only image: crops are added only on top of full
 *   window frames, and only for a click or a dwell-plus-deictic.
 *
 * Budget
 *   No window cap. If the base64 of the full frames would exceed
 *   MAX_B64_CHARS (from device-media.js, the one size constant), walk
 *   CAP_EDGES and downscale. Never drop a window to fit. If even 512px
 *   cannot fit, say so (`fits: false`).
 *
 * Privacy — two discard points, both in this file
 *   #1 `onUtteranceEnd` early return when `assessRelevance` is false.
 *      That branch does not enumerate windows, capture, or OCR.
 *      Search: "DISCARD POINT #1".
 *   #2 `discard()`. Zero-fills every held frame Buffer and drops the card
 *      and the pre-wake ring. The brain calls this when it decides the
 *      turn was not screen-related. Search: "DISCARD POINT #2".
 *   The card is built in memory. This module never writes it to disk.
 *   `screencapture` / `sips` need a temp file; it is unlinked before the
 *   function that created it returns. `release()` is the only call that
 *   produces uploadable base64, and stage 1 has no caller that uploads.
 *
 * Dwell weight
 *   A dwell is a run of samples whose positions stay within
 *   `dwell_radius_px` of the running centroid for at least `dwell_min_ms`.
 *   weight = min(1, duration_ms / (DWELL_SATURATE_MULT * dwell_min_ms))
 *   with DWELL_SATURATE_MULT = 4.
 *   At exactly dwell_min_ms, weight is 0.25. At 4× dwell_min_ms and above,
 *   weight is 1. Shorter runs are not dwells.
 *
 * Rank weights (additive, highest precedence first)
 *   named_per_token  1000  each lowercase alphanumeric token (length ≥ 3,
 *                          not a stopword) shared by the transcript and the
 *                          window's app name or title. Token overlap after
 *                          normalisation — not substring match, so "ios"
 *                          does not hit "cadsynq".
 *   visited           400  any pointer sample inside the window
 *   dwell             300  multiplied by that window's dwell weight (0..1)
 *   frontmost         120
 *   recency_max        80  half-life recency_half_life_ms (120s) on
 *                          focused_at; focused_at is a synthetic ordering
 *                          key from the probe, not a wall clock
 *   Tie-break: larger window area, then smaller window_id. Every window
 *   is returned — ranking never drops one.
 *
 * Vision-token estimate (`estimateVisionTokens`)
 *   OpenAI high-detail assumption: resize so the long edge is ≤ 2048,
 *   then 85 + 170 * ceil(w/512) * ceil(h/512). `patch_tokens` is
 *   ceil(w/28) * ceil(h/28) on that same resized image (a cheap patch
 *   bound for comparison, not a bill).
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn } = require('child_process');

const {
  b64Len, CAP_EDGES, MAX_B64_CHARS, childEnv, runCmd, sniffImage,
} = require('./device-media');
const { resolveRepoRoot, resolvePython } = require('./device-local');

const CONTEXT_CARD_VERSION = 1;

const DEICTIC_PHRASES = Object.freeze([
  Object.freeze({ source: '\\bon[\\s-]+screen\\b', label: 'on screen' }),
  Object.freeze({ source: '\\bthis\\s+page\\b', label: 'this page' }),
]);
// Longer words first is unnecessary (we use \b) but keeps the list the spec named.
const DEICTIC_WORDS = Object.freeze([
  'these', 'those', 'this', 'that', 'here', 'there',
  'look', 'see', 'click', 'select',
]);

const MOVE_THRESHOLD_PT = 8;
const DWELL_RADIUS_PX = 24;
const DWELL_MIN_MS = 400;
const DWELL_SATURATE_MULT = 4;
// Shared with orchestrator/screen_trail.py. A closed gesture that comes
// back near its start and encloses a real area is the region the user means.
const ENCLOSE_CLOSE_PT = 40;
const ENCLOSE_MIN_PATH_PT = 100;
const ENCLOSE_MIN_AREA = 1800;
const ENCLOSE_MIN_POINTS = 8;
const ENCLOSE_MAX_VERTS = 64;
const CROP_PAD_PT = 24;
const CROP_MIN_W = 160;
const CROP_MIN_H = 120;
const PRE_WAKE_MS = 3000;
const SAMPLE_CAP = 480;

// Held frames are the PNG buffers already captured for OCR, kept only so a
// later release() can base64 them without a second screencapture.
//
// Bound, and why this size: at most one buffer per window (plus at most one
// dwell crop). MAX_HELD_BYTES is 64 MiB. A full-window Retina PNG on this
// Mac is on the order of 1 MiB compressed, so 64 MiB is ~60 of those — well
// above the ~7 windows stage 1 measured — while still a hard ceiling if a
// display configuration is much larger. Pressure is resolved by walking
// CAP_EDGES and downscaling in place. A window is never removed from the
// card to save RAM; if the smallest edge still does not fit, every window
// stays listed (same rule as the upload budget's over_budget).
//
// HELD_TTL_MS (120s): samplePointer() is the armed sampler tick. Anything
// still held past the TTL is zero-filled. That covers a wake word followed
// by no command, and a turn whose discard() never ran.
const MAX_HELD_BYTES = 64 * 1024 * 1024;
const HELD_TTL_MS = 120_000;

const RANK_WEIGHTS = Object.freeze({
  named_per_token: 1000,
  visited: 400,
  dwell: 300,
  frontmost: 120,
  recency_max: 80,
  recency_half_life_ms: 120_000,
});

// Below both of these, the window is treated as not readable from text,
// so the whole frame is the evidence. Either one is enough to skip pixels.
const TEXT_ENOUGH_CHARS = 40;
const TEXT_ENOUGH_AX = 3;
// A pointer-sized region inside an otherwise text-dense window. Below this
// many characters the region itself has no readable text.
const TEXT_ENOUGH_LOCAL = 12;
const VISUAL_TASK_PATTERNS = [
  /\bcolou?r/, /\b(red|orange|yellow|green|blue|purple|pink|brown|grey|gray|black|white)\b/,
  /\b(image|photo|picture|thumbnail|screenshot|icon|logo|graphic|chart|graph|diagram|map|illustration|spinner|progress bar)\b/,
  /\b(look like|looks like|describe|what does it look like)\b/,
  /\b(highlighted|tick|ticked|check mark|checkmark|selected|greyed|grayed)\b/,
  /\b(layout|design|styling|font|bold|italic|underlined|strikethrough)\b/,
];

function taskNeedsPixels(transcript) {
  const t = String(transcript || '').toLowerCase();
  return VISUAL_TASK_PATTERNS.some((re) => re.test(t));
}

const STOPWORDS = new Set([
  'the', 'a', 'an', 'of', 'to', 'and', 'in', 'on', 'for', 'my', 'is', 'it',
  'this', 'that', 'what', 'with', 'from', 'your', 'you', 'are', 'was', 'how',
  'does', 'say', 'at', 'left', 'right', 'bottom', 'top', 'screen', 'page',
  'look', 'see', 'click', 'select', 'here', 'there', 'these', 'those',
  'please', 'can', 'me', 'do', 'did', 'about', 'just', 'have', 'has', 'its',
  'not', 'but', 'or', 'if', 'we', 'be', 'as', 'by', 'so', 'up', 'out',
]);

const ZERO_BUDGET = Object.freeze({
  max_b64_chars: 0,
  total_b64_chars: 0,
  images: 0,
  dropped: 0,
  fits: true,
  edge: null,
  degrade_steps: Object.freeze([]),
});

/** The transcript-only card. Frozen singleton — callers can compare with ===. */
const NO_SCREEN_DATA_CARD = Object.freeze({
  v: CONTEXT_CARD_VERSION,
  kind: 'screen_context',
  screen_related: false,
  resolution: 'none',
  windows: Object.freeze([]),
  frames: Object.freeze([]),
  crops: Object.freeze([]),
  budget: ZERO_BUDGET,
});

// ── Pure helpers ─────────────────────────────────────────────────

function isDeictic(transcript) {
  const text = String(transcript == null ? '' : transcript);
  const lower = text.toLowerCase();
  const consumed = [];
  const matches = [];
  for (const phrase of DEICTIC_PHRASES) {
    const re = new RegExp(phrase.source, 'gi');
    let m;
    while ((m = re.exec(lower))) {
      matches.push(phrase.label);
      consumed.push([m.index, m.index + m[0].length]);
      if (m.index === re.lastIndex) re.lastIndex += 1;
    }
  }
  for (const word of DEICTIC_WORDS) {
    const re = new RegExp(`\\b${word}\\b`, 'gi');
    let m;
    while ((m = re.exec(lower))) {
      const start = m.index;
      const end = start + m[0].length;
      const inside = consumed.some(([a, b]) => start >= a && end <= b);
      if (!inside) matches.push(word);
    }
  }
  const uniq = [];
  for (const hit of matches) if (!uniq.includes(hit)) uniq.push(hit);
  return { deictic: uniq.length > 0, matches: uniq };
}

function _dist(a, b) {
  return Math.hypot(a.x - b.x, a.y - b.y);
}

/**
 * Pointer samples are `{x, y, t_ms, display_id}` in SCREEN POINTS.
 * `t_ms` may be negative (pre-wake, relative to the wake instant).
 * `window_ms` keeps samples with t_ms >= (latest - window_ms); omit it
 * to keep every sample. This function does not read the clock.
 */
function analyzePointerPath(samples, opts = {}) {
  const dwellRadius = opts.dwell_radius_px != null ? opts.dwell_radius_px : DWELL_RADIUS_PX;
  const dwellMin = opts.dwell_min_ms != null ? opts.dwell_min_ms : DWELL_MIN_MS;
  const saturateMult = opts.dwell_saturate_mult != null
    ? opts.dwell_saturate_mult : DWELL_SATURATE_MULT;
  const moveThreshold = opts.move_threshold_pt != null
    ? opts.move_threshold_pt : MOVE_THRESHOLD_PT;

  let pts = (Array.isArray(samples) ? samples : []).map((s) => ({
    x: Number(s && s.x),
    y: Number(s && s.y),
    t_ms: Number(s && s.t_ms),
    display_id: s && s.display_id != null ? s.display_id : null,
    click: Boolean(s && s.click),
  })).filter((s) => Number.isFinite(s.x) && Number.isFinite(s.y) && Number.isFinite(s.t_ms));
  pts.sort((a, b) => a.t_ms - b.t_ms);
  if (opts.window_ms != null && pts.length) {
    const tmax = pts[pts.length - 1].t_ms;
    const minT = tmax - Number(opts.window_ms);
    pts = pts.filter((s) => s.t_ms >= minT);
  }

  let path = 0;
  let maxSpeed = 0;
  for (let i = 1; i < pts.length; i += 1) {
    const d = _dist(pts[i], pts[i - 1]);
    path += d;
    const dt = (pts[i].t_ms - pts[i - 1].t_ms) / 1000;
    if (dt > 0) maxSpeed = Math.max(maxSpeed, d / dt);
  }
  const moved = path > moveThreshold && pts.length >= 2;

  const dwells = [];
  let i = 0;
  while (i < pts.length) {
    let j = i;
    let sx = pts[i].x;
    let sy = pts[i].y;
    let n = 1;
    while (j + 1 < pts.length) {
      const next = pts[j + 1];
      const cx = sx / n;
      const cy = sy / n;
      if (Math.hypot(next.x - cx, next.y - cy) > dwellRadius) break;
      j += 1;
      sx += next.x;
      sy += next.y;
      n += 1;
    }
    const dur = pts[j].t_ms - pts[i].t_ms;
    if (dur >= dwellMin && n >= 2) {
      // weight = min(1, duration / (4 * dwell_min)). See the file header.
      const weight = Math.min(1, dur / (saturateMult * dwellMin));
      dwells.push({
        x: sx / n,
        y: sy / n,
        ms: dur,
        weight,
        display_id: pts[i].display_id,
      });
      i = j + 1;
    } else {
      i += 1;
    }
  }

  const visited = dwells.map((d) => ({
    x: d.x, y: d.y, display_id: d.display_id, ms: d.ms,
  }));
  if (moved && visited.length === 0 && pts.length) {
    const last = pts[pts.length - 1];
    visited.push(
      { x: pts[0].x, y: pts[0].y, display_id: pts[0].display_id, ms: 0 },
      { x: last.x, y: last.y, display_id: last.display_id, ms: 0 },
    );
  }
  const clicks = pts.reduce((n, s) => n + (s.click ? 1 : 0), 0);

  return {
    moved,
    path_length: path,
    sample_count: pts.length,
    max_speed_pt_per_s: maxSpeed,
    dwells,
    visited,
    clicks,
    trail_bbox: trailBBox(pts),
    enclosure: detectEnclosure(pts),
  };
}

function trailBBox(pts) {
  if (!pts || !pts.length) return null;
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const p of pts) {
    if (p.x < minX) minX = p.x;
    if (p.y < minY) minY = p.y;
    if (p.x > maxX) maxX = p.x;
    if (p.y > maxY) maxY = p.y;
  }
  return { x: minX, y: minY, w: maxX - minX, h: maxY - minY };
}

function _shoelace(pts) {
  let area = 0;
  for (let i = 0; i < pts.length; i += 1) {
    const a = pts[i];
    const b = pts[(i + 1) % pts.length];
    area += a.x * b.y - b.x * a.y;
  }
  return Math.abs(area) / 2;
}

function _pathLength(pts) {
  let total = 0;
  for (let i = 1; i < pts.length; i += 1) total += _dist(pts[i], pts[i - 1]);
  return total;
}

function detectEnclosure(pts) {
  try {
    if (!pts || pts.length < ENCLOSE_MIN_POINTS) return null;
    let best = null;
    const n = pts.length;
    for (let j = 0; j < n; j += 1) {
      for (let i = 0; i < j; i += 1) {
        if ((j - i + 1) < ENCLOSE_MIN_POINTS) continue;
        if (_dist(pts[i], pts[j]) > ENCLOSE_CLOSE_PT) continue;
        const loop = pts.slice(i, j + 1);
        if (_pathLength(loop) < ENCLOSE_MIN_PATH_PT) continue;
        const area = _shoelace(loop);
        if (area < ENCLOSE_MIN_AREA) continue;
        if (!best || area > best.area) best = { area, loop };
      }
    }
    if (!best) return null;
    const loop = best.loop;
    let simple = loop;
    if (loop.length > ENCLOSE_MAX_VERTS) {
      const step = (loop.length - 1) / (ENCLOSE_MAX_VERTS - 1);
      const seen = new Set();
      simple = [];
      for (let k = 0; k < ENCLOSE_MAX_VERTS; k += 1) {
        let idx = Math.round(k * step);
        idx = Math.max(0, Math.min(loop.length - 1, idx));
        if (seen.has(idx)) continue;
        seen.add(idx);
        simple.push(loop[idx]);
      }
      const last = loop[loop.length - 1];
      if (simple[simple.length - 1] !== last) simple.push(last);
    }
    return simple.map((p) => ({ x: p.x, y: p.y }));
  } catch {
    return null;
  }
}

/**
 * Crop rect in screen points. The trail's bounding box when there is one
 * (padded, and at least 160×120), otherwise today's dwell rectangle.
 */
function pointerCardFields(pointer) {
  const path = {
    moved: pointer.moved,
    path_length: pointer.path_length,
    sample_count: pointer.sample_count,
    max_speed_pt_per_s: pointer.max_speed_pt_per_s,
    dwells: pointer.dwells,
    visited: pointer.visited,
    clicks: pointer.clicks,
    // Relative to wake (t0). Negative t_ms is the pre-wake tail.
    samples: pointer.samples || [],
  };
  // Absent, not null, when the path has no box or no closed gesture.
  if (pointer.enclosure) path.enclosure = pointer.enclosure;
  if (pointer.trail_bbox) path.trail_bbox = pointer.trail_bbox;
  return path;
}

function cropRectForPointer(pointer) {
  if (!pointer) return null;
  const box = pointer.trail_bbox;
  if (box && [box.x, box.y, box.w, box.h].every((n) => Number.isFinite(Number(n)))) {
    const cx = Number(box.x) + Number(box.w) / 2;
    const cy = Number(box.y) + Number(box.h) / 2;
    let w = Number(box.w) + 2 * CROP_PAD_PT;
    let h = Number(box.h) + 2 * CROP_PAD_PT;
    if (w < CROP_MIN_W) w = CROP_MIN_W;
    if (h < CROP_MIN_H) h = CROP_MIN_H;
    return { x: cx - w / 2, y: cy - h / 2, w, h };
  }
  const dwell = (pointer.dwells || [])[0];
  if (dwell && Number.isFinite(Number(dwell.x)) && Number.isFinite(Number(dwell.y))) {
    return { x: dwell.x - 80, y: dwell.y - 60, w: 160, h: 120 };
  }
  return null;
}

function assessRelevance({ transcript, pointer } = {}) {
  const deixis = isDeictic(transcript);
  const pointer_moved = Boolean(pointer && pointer.moved);
  const dwells = (pointer && pointer.dwells) || [];
  // A dwell only counts once the pointer has actually travelled.
  // Otherwise a cursor that never moved would open the gate on every utterance.
  const pointer_dwelled = pointer_moved && dwells.length > 0;
  const dwell_weight = pointer_dwelled
    ? dwells.reduce((m, d) => Math.max(m, d.weight || 0), 0)
    : 0;
  const screen_related = deixis.deictic || pointer_moved;
  let reason = 'none';
  if (deixis.deictic && pointer_moved) reason = 'deictic+pointer_motion';
  else if (deixis.deictic) reason = 'deictic';
  else if (pointer_moved) reason = 'pointer_motion';
  return {
    screen_related,
    deictic: deixis.deictic,
    pointer_moved,
    pointer_dwelled,
    dwell_weight,
    reason,
    matches: deixis.matches,
  };
}

function pointInBounds(pt, bounds) {
  if (!pt || !bounds) return false;
  const x = Number(pt.x);
  const y = Number(pt.y);
  const bx = Number(bounds.x);
  const by = Number(bounds.y);
  const bw = Number(bounds.w);
  const bh = Number(bounds.h);
  if (![x, y, bx, by, bw, bh].every(Number.isFinite)) return false;
  // Half-open on the right and bottom, matching display_id_for_point.
  return x >= bx && y >= by && x < bx + bw && y < by + bh;
}

function displayForPoint(pt, displays) {
  const hits = (displays || []).filter((d) => d && pointInBounds(pt, d.bounds));
  if (!hits.length) return null;
  hits.sort((a, b) => {
    const aa = Number(a.bounds.w) * Number(a.bounds.h);
    const ba = Number(b.bounds.w) * Number(b.bounds.h);
    if (aa !== ba) return aa - ba;
    return String(a.id).localeCompare(String(b.id));
  });
  return hits[0];
}

function toDisplayLocal(pt, display) {
  const b = display.bounds;
  return { x: Number(pt.x) - Number(b.x), y: Number(pt.y) - Number(b.y) };
}

function toGlobal(local, display) {
  const b = display.bounds;
  return { x: Number(local.x) + Number(b.x), y: Number(local.y) + Number(b.y) };
}

function rectToDisplayLocal(rect, display) {
  const b = display.bounds;
  return {
    x: Number(rect.x) - Number(b.x),
    y: Number(rect.y) - Number(b.y),
    w: Number(rect.w),
    h: Number(rect.h),
  };
}

function pointsToPixels(rect, display) {
  const scale = Number(display && display.scale) || 1;
  const local = rectToDisplayLocal(rect, display);
  return {
    x: Math.round(local.x * scale),
    y: Math.round(local.y * scale),
    w: Math.round(local.w * scale),
    h: Math.round(local.h * scale),
    scale,
  };
}

function tokensOf(text) {
  const parts = String(text || '').toLowerCase().split(/[^a-z0-9]+/);
  const out = [];
  for (const t of parts) {
    if (t.length < 3 || STOPWORDS.has(t)) continue;
    if (!out.includes(t)) out.push(t);
  }
  return out;
}

function _area(win) {
  const b = (win && win.bounds) || {};
  return Math.max(0, Number(b.w || 0) * Number(b.h || 0));
}

function _recency(focusedAt, now) {
  if (focusedAt == null || now == null) return 0;
  const age = Math.max(0, Number(now) - Number(focusedAt));
  if (!Number.isFinite(age)) return 0;
  return RANK_WEIGHTS.recency_max
    * Math.pow(0.5, age / RANK_WEIGHTS.recency_half_life_ms);
}

/**
 * Rank every window. Never drops one. `pointer` is an analyzePointerPath
 * result plus the raw `samples` used to count visits (the result's dwells
 * carry the dwell signal; pass samples on `pointer.samples` or as
 * `opts.samples`).
 */
function rankCandidates(windows, opts = {}) {
  const transcript = opts.transcript || '';
  const pointer = opts.pointer || {};
  const samples = opts.samples || pointer.samples || [];
  const now = opts.now;
  const queryTokens = tokensOf(transcript);
  const dwells = pointer.dwells || [];

  const ranked = (windows || []).map((win) => {
    const why = [];
    let score = 0;
    const nameTokens = tokensOf(`${win.app || ''} ${win.title || ''}`);
    const named = queryTokens.filter((t) => nameTokens.includes(t));
    if (named.length) {
      score += RANK_WEIGHTS.named_per_token * named.length;
      why.push(`named:${named.join('+')}`);
    }
    let visits = 0;
    for (const s of samples) {
      if (pointInBounds(s, win.bounds)) visits += 1;
    }
    if (visits > 0) {
      score += RANK_WEIGHTS.visited;
      why.push('visited');
    }
    let dwellWeight = 0;
    for (const d of dwells) {
      if (pointInBounds(d, win.bounds)) dwellWeight = Math.max(dwellWeight, d.weight || 0);
    }
    if (dwellWeight > 0) {
      score += RANK_WEIGHTS.dwell * dwellWeight;
      why.push('dwell');
    }
    if (win.frontmost) {
      score += RANK_WEIGHTS.frontmost;
      why.push('frontmost');
    }
    const rec = _recency(win.focused_at, now);
    if (rec > 0) {
      score += rec;
      why.push('recent');
    }
    return {
      ...win,
      score,
      why,
      dwell_weight: dwellWeight,
      pointer_visits: visits,
    };
  });

  ranked.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    const aa = _area(a);
    const ba = _area(b);
    if (ba !== aa) return ba - aa;
    return Number(a.window_id) - Number(b.window_id);
  });
  return ranked;
}

function _bytesAtEdge(nativeBytes, width, height, edge) {
  const native = Math.max(0, Number(nativeBytes) || 0);
  const long = Math.max(Number(width) || 0, Number(height) || 0);
  if (!edge || long <= 0 || long <= edge) return native;
  const s = edge / long;
  return Math.max(1, Math.ceil(native * s * s));
}

/**
 * Size plan. Never drops a window (`dropped` is always 0).
 * `text_only` → resolution `text_only`, images 0, no ladder.
 * Otherwise try native bytes, then each CAP_EDGES step, and stop at the
 * first step whose summed per-image base64 fits. If none fit, the result
 * is the smallest edge with `fits: false` and every window still listed.
 *
 * Base64 is the sum of each image's own encoding (padding included),
 * which is what a payload of N images actually costs.
 */
function planBudget({
  windows, max_b64_chars, edges, frame_bytes_by_window, text_only,
} = {}) {
  const list = Array.isArray(windows) ? windows : [];
  const cap = max_b64_chars != null ? max_b64_chars : MAX_B64_CHARS;
  const ladder = Array.isArray(edges) && edges.length ? edges : CAP_EDGES.slice();
  const bytesOf = frame_bytes_by_window || {};

  if (text_only) {
    return {
      resolution: 'text_only',
      windows: list.map((w) => ({ ...w, edge: null, bytes: 0, b64: 0 })),
      images: 0,
      degrade_steps: [],
      dropped: 0,
      total_b64_chars: 0,
      fits: true,
      max_b64_chars: cap,
      edge: null,
    };
  }

  const measure = (edge) => {
    let totalB64 = 0;
    const per = list.map((w) => {
      const id = w.window_id;
      const native = bytesOf[id] != null ? bytesOf[id] : (w.bytes || 0);
      const width = w.width_px != null ? w.width_px : 0;
      const height = w.height_px != null ? w.height_px : 0;
      const bytes = _bytesAtEdge(native, width, height, edge);
      const b64 = b64Len(bytes);
      totalB64 += b64;
      const long = Math.max(width, height);
      const used = !edge || long <= 0 || long <= edge ? (long || null) : edge;
      return { window_id: id, edge: used, bytes, b64 };
    });
    return { total_b64_chars: totalB64, per, fits: totalB64 <= cap };
  };

  const steps = [];
  const native = measure(null);
  steps.push({
    native: true, edge: null, total_b64_chars: native.total_b64_chars, fits: native.fits,
  });
  if (native.fits || list.length === 0) {
    return {
      resolution: 'native',
      windows: list.map((w, i) => ({ ...w, ...native.per[i] })),
      images: list.length,
      degrade_steps: steps,
      dropped: 0,
      total_b64_chars: native.total_b64_chars,
      fits: true,
      max_b64_chars: cap,
      edge: null,
    };
  }

  let chosen = null;
  for (const edge of ladder) {
    const m = measure(edge);
    steps.push({ edge, total_b64_chars: m.total_b64_chars, fits: m.fits });
    chosen = { edge, ...m };
    if (m.fits) break;
  }
  const fits = Boolean(chosen && chosen.fits);
  return {
    resolution: fits ? 'downscaled' : 'over_budget',
    windows: list.map((w, i) => ({ ...w, ...chosen.per[i] })),
    images: list.length,
    degrade_steps: steps,
    dropped: 0,
    total_b64_chars: chosen.total_b64_chars,
    fits,
    max_b64_chars: cap,
    edge: chosen.edge,
  };
}

function estimateVisionTokens(width, height) {
  let w = Math.max(0, Number(width) || 0);
  let h = Math.max(0, Number(height) || 0);
  const long = Math.max(w, h);
  if (long > 2048) {
    const s = 2048 / long;
    w *= s;
    h *= s;
  }
  const tiles = Math.ceil(w / 512) * Math.ceil(h / 512);
  return {
    width: w,
    height: h,
    openai_tokens: 85 + 170 * tiles,
    patch_tokens: Math.ceil(w / 28) * Math.ceil(h / 28),
    tiles_512: tiles,
  };
}

function _boxCenter(box) {
  if (!box) return null;
  const cx = Number(box.cx);
  const cy = Number(box.cy);
  if (Number.isFinite(cx) && Number.isFinite(cy)) return { x: cx, y: cy };
  const x = Number(box.x);
  const y = Number(box.y);
  const w = Number(box.w);
  const h = Number(box.h);
  if (![x, y, w, h].every(Number.isFinite)) return null;
  return { x: x + w / 2, y: y + h / 2 };
}

function _axCenter(node) {
  const b = node && node.bounds;
  if (!b) return null;
  const x = Number(b.x);
  const y = Number(b.y);
  const w = Number(b.w);
  const h = Number(b.h);
  if (![x, y, w, h].every(Number.isFinite)) return null;
  return { x: x + w / 2, y: y + h / 2 };
}

function _intersectBounds(a, b) {
  if (!a || !b) return null;
  const ax = Number(a.x);
  const ay = Number(a.y);
  const aw = Number(a.w);
  const ah = Number(a.h);
  const bx = Number(b.x);
  const by = Number(b.y);
  const bw = Number(b.w);
  const bh = Number(b.h);
  if (![ax, ay, aw, ah, bx, by, bw, bh].every(Number.isFinite)) return null;
  const x0 = Math.max(ax, bx);
  const y0 = Math.max(ay, by);
  const x1 = Math.min(ax + aw, bx + bw);
  const y1 = Math.min(ay + ah, by + bh);
  if (!(x1 > x0) || !(y1 > y0)) return null;
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}

function coverageFor(ocr, ax, bounds, opts = {}) {
  const boxes = Array.isArray(ocr) ? ocr : [];
  const nodes = Array.isArray(ax) ? ax : [];
  const ocrChars = boxes.reduce((n, b) => n + String((b && b.text) || '').trim().length, 0);
  const axLabeled = nodes.filter((n) => n && (n.title || n.value || n.description)).length;
  const area = Math.max(1, Number(bounds && bounds.w || 0) * Number(bounds && bounds.h || 0));
  const ocrArea = boxes.reduce(
    (n, b) => n + Math.max(0, Number(b && b.w) || 0) * Math.max(0, Number(b && b.h) || 0),
    0,
  );
  const taskPixels = Boolean(opts && opts.taskPixels);
  let localOcrChars = 0;
  let localAreaRatio = 0;
  let localAxLabeled = 0;
  let localPixelsNeeded = false;
  const pointerPoints = Array.isArray(opts && opts.pointerPoints) ? opts.pointerPoints : [];
  const pts = pointerPoints
    .map((p) => ({ x: Number(p && p.x), y: Number(p && p.y) }))
    .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
  // Whole-window coverage misses a chart (or a hand-drawn canvas label)
  // sitting in a text-dense page. The pointer's own bbox (expanded 40pt,
  // clipped to the window) is that region. A stationary hover is exactly
  // ONE dwell point, so the region can't be gated on having several
  // points — one point still defines a region once expanded. And because
  // a pointer-sized region is inherently a tiny fraction of a full window,
  // the discriminator can't be "the region is big enough" (that rejects
  // the case where the user pointed right at the thing); it has to be
  // "there's no text or labelled AX node at the pointer" on a window that
  // otherwise looks readable. Only the upper bound is kept, so a region
  // that's effectively the whole window still doesn't count as "local".
  if (pts.length >= 1 && bounds) {
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const p of pts) {
      minX = Math.min(minX, p.x);
      minY = Math.min(minY, p.y);
      maxX = Math.max(maxX, p.x);
      maxY = Math.max(maxY, p.y);
    }
    const expanded = { x: minX - 40, y: minY - 40, w: (maxX - minX) + 80, h: (maxY - minY) + 80 };
    const region = _intersectBounds(expanded, bounds);
    const windowArea = Math.max(0, Number(bounds.w) || 0) * Math.max(0, Number(bounds.h) || 0);
    if (region && windowArea > 0) {
      localAreaRatio = (region.w * region.h) / windowArea;
      localOcrChars = boxes.reduce((n, b) => {
        const c = _boxCenter(b);
        if (!c || !pointInBounds(c, region)) return n;
        return n + String((b && b.text) || '').trim().length;
      }, 0);
      localAxLabeled = nodes.filter((n) => {
        if (!n || !(n.title || n.value || n.description)) return false;
        const c = _axCenter(n);
        return Boolean(c && pointInBounds(c, region));
      }).length;
      // Nothing about the pointer's own region may disqualify it. Not its
      // size — a fast SWEEP is a region too, and a sweep wider than the
      // window simply means the user dragged across the whole thing. And
      // not a labelled AX node inside it — an image with alt text, or a
      // titled element, is a *name* for the thing, never a description of
      // what it looks like. What is left is the genuinely cheap case: the
      // pointed-at region already carries plenty of readable text AND the
      // window as a whole is text-dense, so the text really is the answer.
      localPixelsNeeded = localOcrChars < TEXT_ENOUGH_LOCAL
        && ocrChars >= TEXT_ENOUGH_CHARS;
    }
  }
  // `pointed` is set by the collector for the window the pointer is
  // actually on, on a turn the gate opened (a deictic word, or real pointer
  // motion). On a pointing turn the frame is not optional: the on-screen
  // text is supporting context, never a substitute for seeing the pixels
  // the user pointed at. Every other window keeps the cheap text test.
  const pixelsNeeded = Boolean(opts && opts.pointed)
    || (ocrChars < TEXT_ENOUGH_CHARS && axLabeled < TEXT_ENOUGH_AX)
    || taskPixels
    || localPixelsNeeded;
  return {
    ocr_chars: ocrChars,
    ax_nodes: nodes.length,
    ax_labeled: axLabeled,
    ocr_area_ratio: Math.min(1, ocrArea / area),
    pixels_needed: pixelsNeeded,
    local_ocr_chars: localOcrChars,
    local_area_ratio: localAreaRatio,
    local_ax_labeled: localAxLabeled,
    pointed: Boolean(opts && opts.pointed),
    task_pixels: taskPixels,
  };
}

function _rectsIntersect(a, b) {
  if (!a || !b) return false;
  return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
}

/**
 * Pure card assembly. `capture.frames` is metadata the collector already
 * decided to hold; this function does not read pixels. When the budget
 * says text_only, frames and crops are empty regardless of `capture`.
 */
function buildCard({ gate, windows, displays, cursor, pointer_path, capture, budget, now } = {}) {
  if (!gate || gate.screen_related !== true) return NO_SCREEN_DATA_CARD;
  const resolution = (budget && budget.resolution) || 'text_only';
  const textOnly = resolution === 'text_only';
  const frames = textOnly ? [] : ((capture && capture.frames) || []);
  // Every card that reaches here is a pointing turn (the collector returns
  // the frozen transcript-only card for anything else), so the close-up of
  // the trailed region rides along on all of them.
  const allowCrops = !textOnly
    && Boolean(gate.deictic || gate.pointer_moved || (pointer_path && pointer_path.clicks > 0));
  // A crop is additive. No full frames → no crops, even if the pointer dwelled.
  const crops = allowCrops && frames.length > 0 ? ((capture && capture.crops) || []) : [];
  return {
    v: CONTEXT_CARD_VERSION,
    kind: 'screen_context',
    screen_related: true,
    resolution,
    reason: gate.reason,
    captured_at_ms: now != null ? now : null,
    displays: displays || [],
    cursor: cursor || null,
    pointer: pointer_path || null,
    windows: windows || [],
    frames,
    crops,
    budget: budget || ZERO_BUDGET,
  };
}

// ── Probe client (one child per turn, line-delimited JSON) ────────
//
// Lazily spawns `python -m orchestrator.screen_probe` once and reuses it.
// Each call writes one JSON line and reads one JSON line. `close()` ends
// stdin so the child exits on EOF; a grace SIGKILL reaps it if it is stuck
// inside an op. The child is unref'd so a forgotten close cannot pin the
// process, and the probe's own idle/parent watch is the backstop.

function createProbeClient(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const env = opts.env || process.env;
  const existsSync = opts.existsSync || fs.existsSync;
  const baseDir = opts.baseDir || __dirname;
  const timeoutMs = opts.timeoutMs || 30_000;
  // A burned Retina PNG is several MB of base64 on one JSON line. 8MB
  // truncated that line and corrupted the response.
  const stdoutCap = opts.stdoutCap || 32 * 1024 * 1024;
  const killGraceMs = opts.killGraceMs != null ? opts.killGraceMs : 1500;

  let child = null;
  let buf = '';
  let waiter = null;
  let chain = Promise.resolve();
  let generation = 0;

  function failWaiter(value) {
    const w = waiter;
    waiter = null;
    if (w) w(value);
  }

  function killChild(c) {
    if (!c) return;
    try { if (c.stdin) c.stdin.end(); } catch { /* already closed */ }
    const timer = setTimeout(() => {
      try { c.kill('SIGKILL'); } catch { /* already gone */ }
    }, killGraceMs);
    if (typeof timer.unref === 'function') timer.unref();
    const clear = () => { clearTimeout(timer); };
    if (typeof c.once === 'function') c.once('exit', clear);
    else if (typeof c.on === 'function') c.on('exit', clear);
  }

  function dropChild(reason) {
    const c = child;
    child = null;
    buf = '';
    generation += 1;
    failWaiter(reason || { error: 'error: screen probe exited' });
    if (c) {
      try { c.kill('SIGKILL'); } catch { /* ignore */ }
    }
  }

  function onStdout(spawned, gen, chunk) {
    if (child !== spawned || gen !== generation) return;
    buf += String(chunk);
    if (buf.length > stdoutCap) buf = buf.slice(buf.length - stdoutCap);
    if (!waiter) return;
    const nl = buf.indexOf('\n');
    if (nl < 0) return;
    const line = buf.slice(0, nl);
    buf = buf.slice(nl + 1);
    let obj = null;
    try { obj = JSON.parse(line); } catch { obj = null; }
    const w = waiter;
    waiter = null;
    if (obj == null || typeof obj !== 'object') {
      w({ error: `error: screen probe unparsable output: ${line.slice(0, 400)}` });
    } else {
      w(obj);
    }
  }

  function ensureChild() {
    if (child && child.exitCode == null && child.signalCode == null && !child.killed) {
      return child;
    }
    child = null;
    buf = '';
    const repo = resolveRepoRoot({ env, existsSync, baseDir });
    if (!repo) {
      const err = new Error('error: cannot locate the aanya repo (set AANYA_LOCAL_REPO)');
      throw err;
    }
    const python = resolvePython(repo, { env, existsSync });
    const gen = generation;
    const spawned = spawn(python, ['-m', 'orchestrator.screen_probe'], {
      cwd: repo,
      env: {
        ...childEnv(env),
        PYTHONPATH: repo,
        PYTHONUNBUFFERED: '1',
        PYTHONWARNINGS: 'ignore',
      },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    if (typeof spawned.unref === 'function') spawned.unref();
    child = spawned;
    if (spawned.stdin && typeof spawned.stdin.on === 'function') {
      spawned.stdin.on('error', () => {});
    }
    if (spawned.stdout && typeof spawned.stdout.on === 'function') {
      spawned.stdout.on('data', (chunk) => onStdout(spawned, gen, chunk));
    }
    if (spawned.stderr && typeof spawned.stderr.on === 'function') {
      // Drain so a chatty framework cannot fill the pipe and stall the op.
      spawned.stderr.on('data', () => {});
    }
    if (typeof spawned.on === 'function') {
      spawned.on('error', (err) => {
        if (child !== spawned) return;
        child = null;
        buf = '';
        generation += 1;
        failWaiter({ error: `error: screen probe failed: ${(err && err.message) || err}` });
      });
      spawned.on('close', (code, signal) => {
        if (child !== spawned) return;
        child = null;
        buf = '';
        generation += 1;
        const why = code == null ? 'failed' : `exit ${code}`;
        failWaiter({
          error: `error: screen probe ${why}${signal ? ` (${signal})` : ''}`,
        });
      });
    }
    return spawned;
  }

  function roundTrip(request) {
    return new Promise((resolve) => {
      let settled = false;
      let timer = null;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        if (waiter === finish) waiter = null;
        resolve(value);
      };
      let spawned;
      try {
        spawned = ensureChild();
      } catch (err) {
        const msg = (err && err.message) || String(err);
        finish({ error: msg.startsWith('error:') ? msg : `error: could not start screen probe: ${msg}` });
        return;
      }
      waiter = finish;
      timer = setTimeout(() => {
        dropChild({ error: `error: screen probe timed out after ${timeoutMs}ms` });
        finish({ error: `error: screen probe timed out after ${timeoutMs}ms` });
      }, timeoutMs);
      if (typeof timer.unref === 'function') timer.unref();
      if (!spawned.stdin || typeof spawned.stdin.write !== 'function') {
        dropChild({ error: 'error: screen probe has no stdin' });
        finish({ error: 'error: screen probe has no stdin' });
        return;
      }
      try {
        const line = `${JSON.stringify(request == null ? {} : request)}\n`;
        spawned.stdin.write(line);
      } catch (err) {
        const error = { error: `error: screen probe failed: ${(err && err.message) || err}` };
        dropChild(error);
        finish(error);
      }
    });
  }

  function probe(request) {
    const run = chain.then(() => roundTrip(request), () => roundTrip(request));
    chain = run.then(() => {}, () => {});
    return run;
  }

  function close() {
    const c = child;
    child = null;
    buf = '';
    generation += 1;
    failWaiter({ error: 'error: screen probe closed' });
    killChild(c);
  }

  probe.close = close;
  return probe;
}

function _asFn(value, fallback) {
  if (typeof value === 'function') return value;
  if (value != null) return async () => value;
  return fallback;
}

function _capturePath(opts) {
  const tmp = opts.tmpdir || os.tmpdir();
  return path.join(tmp, `aanya-sc-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.png`);
}

function _unlinkQuiet(file) {
  if (!file) return;
  try { fs.unlinkSync(file); } catch { /* already gone */ }
}

/**
 * Run screencapture and leave the PNG on disk. The caller unlinks it
 * after OCR (the probe reads the path). An empty file, a non-image, or
 * a non-zero exit is an error — the caller falls back or degrades.
 */
async function _captureScreencapture(args, opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const file = _capturePath(opts);
  const r = await runCmd(spawn, 'screencapture', [...args, file], {
    timeoutMs: opts.timeoutMs || 20_000,
    env: opts.env,
  });
  if (r.spawnError || r.code !== 0 || !fs.existsSync(file)) {
    const why = (r.stderr || r.stdout || (r.spawnError && r.spawnError.message) || 'screencapture failed').trim();
    _unlinkQuiet(file);
    return { error: `error: ${why.slice(0, 300)}` };
  }
  let buffer;
  try {
    buffer = fs.readFileSync(file);
  } catch (err) {
    _unlinkQuiet(file);
    return { error: `error: ${(err && err.message) || err}` };
  }
  if (!buffer || buffer.length === 0) {
    _unlinkQuiet(file);
    return { error: 'error: empty capture' };
  }
  const info = sniffImage(buffer);
  if (!info.width || !info.height) {
    _unlinkQuiet(file);
    return { error: 'error: capture was not a usable image' };
  }
  return { buffer, path: file, width_px: info.width, height_px: info.height };
}

/**
 * Scale of one capture: PNG pixel width divided by the window's point
 * width. Used for `-l` captures so a 1× display or a derated capture
 * still maps. Not the display's backing scale.
 */
function captureScale(widthPx, pointW) {
  const px = Number(widthPx);
  const w = Number(pointW);
  if (!Number.isFinite(px) || px <= 0 || !Number.isFinite(w) || w <= 0) return null;
  return px / w;
}

/**
 * Map OCR boxes in image pixels (top-left) onto global screen points.
 * One truncation, after dividing by `scale`, matching the region OCR
 * path (`origin + pixel / (png_width / point_width)`).
 */
function pixelBoxesToGlobal(boxes, bounds, scale) {
  const s = Number(scale);
  if (!Number.isFinite(s) || s <= 0) return [];
  const ox = Number(bounds && bounds.x) || 0;
  const oy = Number(bounds && bounds.y) || 0;
  const out = [];
  for (const b of boxes || []) {
    if (!b || b.text == null || b.text === '') continue;
    const x = ox + (Number(b.x) || 0) / s;
    const y = oy + (Number(b.y) || 0) / s;
    const w = (Number(b.w) || 0) / s;
    const h = (Number(b.h) || 0) / s;
    out.push({
      text: String(b.text),
      x: Math.trunc(x),
      y: Math.trunc(y),
      w: Math.trunc(w),
      h: Math.trunc(h),
      cx: Math.trunc(x + w / 2),
      cy: Math.trunc(y + h / 2),
      conf: b.conf,
    });
  }
  return out;
}

function _usableWindowId(windowId) {
  const id = Number(windowId);
  return Number.isFinite(id) && id > 0 ? Math.trunc(id) : null;
}

// A `-l` capture is this window's pixels only when both axes share one
// scale in a normal display range. A short chrome window that comes back
// as a full-page image would otherwise be labeled `window` and carry
// another view's text.
function captureMatchesBounds(widthPx, heightPx, bounds) {
  const w = Number(bounds && bounds.w);
  const h = Number(bounds && bounds.h);
  const px = Number(widthPx);
  const py = Number(heightPx);
  if (![w, h, px, py].every((n) => Number.isFinite(n) && n > 0)) return false;
  const sx = px / w;
  const sy = py / h;
  if (sx < 0.5 || sx > 4 || sy < 0.5 || sy > 4) return false;
  const ratio = sx / sy;
  return ratio > 0.9 && ratio < 1.1;
}

/**
 * Capture one global-point rect to a PNG Buffer (`screencapture -R`).
 * screencapture requires a path; the file is unlinked before this returns.
 * The card itself is never written. Region maths are unchanged: the PNG
 * is the visible composite of that rectangle.
 */
async function captureRegionPoints(rect, opts = {}) {
  const arg = [
    Math.round(Number(rect.x) || 0),
    Math.round(Number(rect.y) || 0),
    Math.max(1, Math.round(Number(rect.w) || 0)),
    Math.max(1, Math.round(Number(rect.h) || 0)),
  ].join(',');
  const shot = await _captureScreencapture(['-x', '-o', '-R', arg], opts);
  _unlinkQuiet(shot.path);
  if (shot.error) return { error: shot.error };
  return { buffer: shot.buffer, width_px: shot.width_px, height_px: shot.height_px };
}

/**
 * Own-window pixels via `screencapture -x -o -l <id>`, else `-R` of the
 * window bounds. OCR boxes come back in global points. `ocr_source` is
 * `"window"` or `"composite"`. A failure of both captures returns no
 * source and an error; it does not throw.
 */
async function readWindowPixels(win, opts = {}) {
  const bounds = (win && win.bounds) || { x: 0, y: 0, w: 0, h: 0 };
  const ocrImage = opts.ocrImage || (opts.probe
    ? async (info) => opts.probe({ op: 'ocr_png', path: info.path })
    : async () => ({ error: 'error: no ocr seam' }));
  const id = _usableWindowId(win && win.window_id);
  let shot = null;
  let source = null;
  let ownError = null;
  if (id != null) {
    const own = await _captureScreencapture(['-x', '-o', '-l', String(id)], opts);
    if (own.buffer && captureMatchesBounds(own.width_px, own.height_px, bounds)) {
      shot = own;
      source = 'window';
    } else if (own.buffer) {
      _unlinkQuiet(own.path);
      ownError = 'error: window capture did not match the window bounds';
    } else {
      ownError = own.error || 'error: window capture failed';
    }
  } else {
    ownError = 'error: no window id';
  }
  if (!shot) {
    const arg = [
      Math.round(Number(bounds.x) || 0),
      Math.round(Number(bounds.y) || 0),
      Math.max(1, Math.round(Number(bounds.w) || 0)),
      Math.max(1, Math.round(Number(bounds.h) || 0)),
    ].join(',');
    const region = await _captureScreencapture(['-x', '-o', '-R', arg], opts);
    if (region.buffer) {
      shot = region;
      source = 'composite';
    } else {
      return {
        boxes: [],
        ocr_source: null,
        error: `${ownError || 'error: window capture failed'}; ${region.error || 'region capture failed'}`,
        buffer: null,
      };
    }
  }
  let ocrRes;
  try {
    ocrRes = await ocrImage({
      path: shot.path,
      source,
      bounds,
      width_px: shot.width_px,
      height_px: shot.height_px,
    });
  } catch (err) {
    ocrRes = { error: String((err && err.message) || err) };
  } finally {
    _unlinkQuiet(shot.path);
  }
  if (!ocrRes || ocrRes.error) {
    return {
      boxes: [],
      ocr_source: source,
      error: String((ocrRes && ocrRes.error) || 'error: ocr failed'),
      buffer: shot.buffer,
      width_px: shot.width_px,
      height_px: shot.height_px,
    };
  }
  const widthPx = Number(ocrRes.width_px) || shot.width_px;
  const heightPx = Number(ocrRes.height_px) || shot.height_px;
  // Own-window captures must not assume the display Retina factor.
  // The region fallback uses the same png/point ratio the existing
  // region OCR path uses (image width ÷ the rectangle's point width).
  const scale = captureScale(widthPx, bounds.w);
  const boxes = pixelBoxesToGlobal(ocrRes.boxes || [], bounds, scale);
  return {
    boxes,
    ocr_source: source,
    error: null,
    buffer: shot.buffer,
    width_px: widthPx,
    height_px: heightPx,
    scale,
  };
}

async function downscalePng(buf, edge, opts = {}) {
  if (!edge || !Buffer.isBuffer(buf)) return buf;
  const info = sniffImage(buf);
  const long = Math.max(info.width || 0, info.height || 0);
  if (long && long <= edge) return buf;
  const spawn = opts.spawn || defaultSpawn;
  const dir = fs.mkdtempSync(path.join(opts.tmpdir || os.tmpdir(), 'aanya-sc-'));
  const file = path.join(dir, 'frame.png');
  try {
    fs.writeFileSync(file, buf);
    const r = await runCmd(spawn, 'sips', ['-Z', String(edge), file], { timeoutMs: 20_000 });
    if (r.spawnError || r.code !== 0) return buf;
    return fs.readFileSync(file);
  } finally {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
  }
}

// ── Collector ────────────────────────────────────────────────────

/**
 * @param {{
 *   probe?, ocrImage?, capture?, listWindows?, displays?, cursor?, ax?,
 *   now?, timer?, env?, spawn?, preWakeMs?, sampleCap?,
 * }} opts  every seam is injectable. Tests never touch the real screen.
 *
 * Lifecycle:
 *   startPreWake()            begin the in-memory ring
 *   samplePointer()           append one cursor sample
 *   onWake()                  T0; keep the pre-wake tail (default 3000ms)
 *   onUtteranceEnd(transcript) gate, then (only if related) enumerate + OCR
 *   peek()                    annotations, no bytes
 *   release()                 the only base64 producer (every held buffer)
 *   release(windowIds)        same, restricted to those window ids
 *   discard()                 zero-fill and drop  (DISCARD POINT #2)
 *   stats()
 */
function createScreenContextCollector(opts = {}) {
  const now = opts.now || (() => Date.now());
  const probe = opts.probe || null;
  const listWindows = _asFn(
    opts.listWindows,
    probe ? () => probe({ op: 'windows' }) : async () => [],
  );
  const displaysFn = _asFn(
    opts.displays,
    probe ? () => probe({ op: 'displays' }) : async () => [],
  );
  const cursorFn = _asFn(
    opts.cursor,
    probe ? () => probe({ op: 'cursor' }) : async () => null,
  );
  const axFn = opts.ax || (probe
    ? async (pid) => probe({ op: 'ax', pid, depth: 4 })
    : async () => []);
  const capture = opts.capture || ((rect) => captureRegionPoints(rect, opts));
  const readOpts = {
    spawn: opts.spawn,
    tmpdir: opts.tmpdir,
    env: opts.env,
    timeoutMs: opts.timeoutMs,
    probe,
    ocrImage: opts.ocrImage,
  };
  const preWakeMs = opts.preWakeMs != null ? opts.preWakeMs : PRE_WAKE_MS;
  const sampleCap = opts.sampleCap != null ? opts.sampleCap : SAMPLE_CAP;
  const maxHeldBytes = opts.maxHeldBytes != null ? opts.maxHeldBytes : MAX_HELD_BYTES;
  const heldTtlMs = opts.heldTtlMs != null ? opts.heldTtlMs : HELD_TTL_MS;

  const state = {
    samples: [],
    recording: false,
    t0: null,
    card: null,
    buffers: [],
    heldAt: null,
    stats: {
      windows_seen: 0,
      ocr_passes: 0,
      bytes_captured: 0,
      capture_ocr_ms: 0,
      discards: 0,
    },
  };

  function zeroBuffers(list) {
    for (const held of list) {
      if (held && held.buffer && Buffer.isBuffer(held.buffer)) held.buffer.fill(0);
      if (held) held.buffer = null;
    }
  }

  function expireHeld() {
    if (state.heldAt == null) return;
    if (now() - state.heldAt < heldTtlMs) return;
    zeroBuffers(state.buffers);
    state.buffers = [];
    state.heldAt = null;
    // The metadata card described pixels that no longer exist.
    state.card = null;
  }

  function heldBytes(list) {
    let total = 0;
    for (const h of list) {
      if (h && Buffer.isBuffer(h.buffer)) total += h.buffer.length;
    }
    return total;
  }

  // One buffer per window_id (last wins; earlier copies are zero-filled),
  // at most one crop, then downscale along CAP_EDGES until under
  // maxHeldBytes. Never drops a window that still has a buffer.
  async function enforceHeldBound(held) {
    const byId = new Map();
    const crops = [];
    for (const h of held) {
      if (!h || !Buffer.isBuffer(h.buffer)) continue;
      if (h.kind === 'crop' || h.window_id == null) {
        crops.push(h);
        continue;
      }
      const prev = byId.get(h.window_id);
      if (prev && prev !== h) {
        if (Buffer.isBuffer(prev.buffer)) prev.buffer.fill(0);
        prev.buffer = null;
      }
      byId.set(h.window_id, h);
    }
    while (crops.length > 1) {
      const old = crops.shift();
      if (old && Buffer.isBuffer(old.buffer)) old.buffer.fill(0);
      if (old) old.buffer = null;
    }
    const next = [...byId.values(), ...crops];
    if (heldBytes(next) > maxHeldBytes) {
      for (const edge of CAP_EDGES) {
        for (const h of next) {
          if (!Buffer.isBuffer(h.buffer)) continue;
          const scaled = await downscalePng(h.buffer, edge, opts);
          if (scaled && scaled !== h.buffer && Buffer.isBuffer(scaled)) {
            h.buffer.fill(0);
            h.buffer = scaled;
            const info = sniffImage(scaled);
            if (info.width) h.width = info.width;
            if (info.height) h.height = info.height;
          }
        }
        if (heldBytes(next) <= maxHeldBytes) break;
      }
    }
    return next.filter((h) => h && Buffer.isBuffer(h.buffer));
  }

  function samplePointer() {
    expireHeld();
    return Promise.resolve(cursorFn()).then((c) => {
      if (!c || c.error) return null;
      const sample = {
        x: Number(c.x),
        y: Number(c.y),
        t_ms: now(),
        display_id: c.display_id != null ? c.display_id : null,
        click: Boolean(c.click),
      };
      if (!Number.isFinite(sample.x) || !Number.isFinite(sample.y)) return null;
      state.samples.push(sample);
      while (state.samples.length > sampleCap) state.samples.shift();
      return sample;
    });
  }

  function fireProbe(op, extra) {
    // Fire-and-forget. No probe, or a probe that throws, must not escape.
    if (!probe) return;
    try {
      Promise.resolve(probe({ op, ...(extra || {}) })).catch(() => {});
    } catch { /* never throw */ }
  }

  function trailBegin() {
    fireProbe('trail_begin');
  }

  function trailWake() {
    fireProbe('trail_wake', state.t0 != null ? { t0: state.t0 } : {});
  }

  function trailEnd() {
    fireProbe('trail_end');
  }

  async function burnTrailPng(buf, bounds, width, height, scale, displayId, relSamples) {
    if (!probe || !buf || !relSamples || !relSamples.length) return buf;
    try {
      const res = await probe({
        op: 'burn',
        png_b64: Buffer.isBuffer(buf) ? buf.toString('base64') : null,
        bounds,
        width_px: width,
        height_px: height,
        scale: scale != null ? scale : null,
        display_id: displayId != null ? displayId : null,
        samples: relSamples,
      });
      if (!res || res.error || res.unchanged !== false || !res.png_b64) return buf;
      const next = Buffer.from(String(res.png_b64), 'base64');
      return next.length ? next : buf;
    } catch {
      return buf;
    }
  }

  function startPreWake() {
    state.recording = true;
    state.samples = [];
    state.t0 = null;
    return { recording: true };
  }

  function onWake() {
    state.t0 = now();
    // The annotation starts with the speech, never before it. Only the last
    // pre-wake position survives, re-timed to the wake, as a fallback mark
    // for a user who parked the cursor on the target and then spoke.
    const pre = state.samples.filter((s) => s.t_ms < state.t0);
    const last = pre.length ? pre[pre.length - 1] : null;
    state.samples = last ? [{ ...last, t_ms: state.t0, click: false }] : [];
    return { t0: state.t0, samples: state.samples.length };
  }

  function relativeSamples() {
    const t0 = state.t0 != null ? state.t0 : now();
    return state.samples.map((s) => ({ ...s, t_ms: s.t_ms - t0 }));
  }

  /**
   * Side-effect-free gate for the screen-snip path: the pointer path and the
   * relevance verdict, with no capture, no enumeration, no OCR.
   */
  function snipInputs(transcript) {
    const samples = relativeSamples();
    const pointer = analyzePointerPath(samples, {});
    pointer.samples = samples;
    const gate = assessRelevance({ transcript, pointer });
    return { gate, pointer, samples };
  }

  async function onUtteranceEnd(transcript) {
    const samples = relativeSamples();
    const pointer = analyzePointerPath(samples, {});
    pointer.samples = samples;
    const gate = assessRelevance({ transcript, pointer });

    if (!gate.screen_related) {
      // DISCARD POINT #1 — onUtteranceEnd(), this branch.
      // assessRelevance said the utterance is not about the screen
      // (no deictic word, no pointer motion). Return the frozen
      // transcript-only card. Do not enumerate, capture, or OCR.
      // The brain never receives pixels it did not ask for, because
      // none were taken. discard() is DISCARD POINT #2, for a card
      // that WAS built and then rejected.
      zeroBuffers(state.buffers);
      state.card = null;
      state.buffers = [];
      state.heldAt = null;
      state.stats.discards += 1;
      return { gate, card: NO_SCREEN_DATA_CARD };
    }

    const displays = await displaysFn();
    const displayList = Array.isArray(displays) ? displays : [];
    let rawWindows = await listWindows();
    if (rawWindows && rawWindows.error) rawWindows = [];
    const windowsIn = Array.isArray(rawWindows) ? rawWindows : [];
    state.stats.windows_seen += windowsIn.length;
    let cursor = await cursorFn();
    if (cursor && cursor.error) cursor = null;

    const ranked = rankCandidates(windowsIn, {
      transcript,
      pointer,
      samples,
      now: now(),
    });

    const axCache = new Map();
    async function axFor(pid) {
      if (pid == null) return [];
      if (axCache.has(pid)) return axCache.get(pid);
      let nodes = [];
      try {
        const res = await axFn(pid);
        if (Array.isArray(res)) nodes = res;
        else nodes = []; // {trusted:false} or {error} — degrade, don't fail the card
      } catch {
        nodes = [];
      }
      axCache.set(pid, nodes);
      return nodes;
    }

    const annotated = [];
    const shots = [];
    let captureOcrMs = 0;
    const pointerPoints = (pointer.dwells && pointer.dwells.length)
      ? pointer.dwells
      : samples.map((s) => ({ x: s.x, y: s.y }));
    const taskPixels = taskNeedsPixels(transcript);
    // Which window is the pointer actually on? On a pointing turn that
    // window's frame is not optional, so it is forced to pixels below —
    // regardless of how much text its own OCR found. With no pointer
    // evidence at all (a deictic word and a stationary cursor nowhere near
    // a dwell) it falls back to the top-ranked window, which is the one the
    // rest of the pipeline would have answered from anyway.
    const pointing = Boolean(gate.deictic || gate.pointer_moved);
    const pointerWindowIds = new Set();
    for (const win of ranked) {
      if (!win.bounds) continue;
      if (pointerPoints.some((p) => pointInBounds(p, win.bounds))) {
        pointerWindowIds.add(win.window_id);
      }
    }
    if (!pointerWindowIds.size && ranked.length) pointerWindowIds.add(ranked[0].window_id);
    for (const win of ranked) {
      const bounds = win.bounds || { x: 0, y: 0, w: 0, h: 0 };
      let boxes = [];
      let ocrError = null;
      let ocrSource = null;
      let shot = null;
      // Per window, never a full-screen capture. Own pixels via -l;
      // one window's failure falls back or degrades and the loop continues.
      if (bounds.w >= 4 && bounds.h >= 4) {
        state.stats.ocr_passes += 1;
        const started = now();
        try {
          const res = await readWindowPixels(win, readOpts);
          boxes = res.boxes || [];
          ocrError = res.error || null;
          ocrSource = res.ocr_source || null;
          if (res.buffer) {
            shot = {
              buffer: res.buffer,
              source: res.ocr_source,
              width_px: res.width_px,
              height_px: res.height_px,
              scale: res.scale,
            };
          }
        } catch (err) {
          ocrError = String((err && err.message) || err);
        }
        captureOcrMs += Math.max(0, now() - started);
      }
      const axAll = await axFor(win.pid);
      const ax = axAll.filter((n) => n && n.bounds && _rectsIntersect(n.bounds, bounds));
      const coverage = coverageFor(boxes, ax, bounds, {
        pointerPoints,
        taskPixels,
        pointed: pointing && pointerWindowIds.has(win.window_id),
      });
      annotated.push({
        ...win,
        ocr: boxes,
        ocr_error: ocrError,
        ocr_source: ocrSource,
        ax,
        pixels_needed: coverage.pixels_needed,
        coverage: {
          ocr_chars: coverage.ocr_chars,
          ax_nodes: coverage.ax_nodes,
          ax_labeled: coverage.ax_labeled,
          ocr_area_ratio: coverage.ocr_area_ratio,
        },
      });
      shots.push(shot);
    }
    state.stats.capture_ocr_ms += captureOcrMs;

    const anyPixels = annotated.some((w) => w.pixels_needed);
    const displayById = new Map(displayList.map((d) => [d.id, d]));
    const held = [];
    const frameMeta = [];
    const byteMap = {};
    const planWindows = [];

    if (anyPixels) {
      for (let i = 0; i < annotated.length; i += 1) {
        const win = annotated[i];
        const shot = shots[i];
        let buf = shot && shot.buffer ? shot.buffer : null;
        if (!buf) continue;
        const info = sniffImage(buf);
        let width = shot.width_px || info.width || 0;
        let height = shot.height_px || info.height || 0;
        // Region fallback only: if the PNG could not be measured, the
        // existing path estimates pixels from the display backing scale.
        // An own-window capture never invents that factor.
        if (shot.source === 'composite' && (!width || !height)) {
          const display = displayById.get(win.display_id) || displayList[0] || { scale: 1 };
          const scale = Number(display.scale) || 1;
          width = width || Math.round((win.bounds.w || 0) * scale);
          height = height || Math.round((win.bounds.h || 0) * scale);
        }
        buf = await burnTrailPng(buf, win.bounds, width, height, shot.scale, win.display_id, samples);
        const burned = sniffImage(buf);
        if (burned.width) width = burned.width;
        if (burned.height) height = burned.height;
        state.stats.bytes_captured += buf.length;
        held.push({
          window_id: win.window_id, buffer: buf, width, height, mime: 'image/png',
          kind: 'window',
          pixels_source: shot.source,
        });
        byteMap[win.window_id] = buf.length;
        planWindows.push({
          window_id: win.window_id, width_px: width, height_px: height,
        });
        frameMeta.push({
          window_id: win.window_id,
          mime: 'image/png',
          width,
          height,
          bytes: buf.length,
          kind: 'window',
          pixels_source: shot.source,
        });
      }
    } else {
      for (const shot of shots) {
        if (shot && Buffer.isBuffer(shot.buffer)) shot.buffer.fill(0);
      }
    }

    const budget = planBudget({
      windows: anyPixels ? planWindows : annotated.map((w) => ({ window_id: w.window_id })),
      max_b64_chars: MAX_B64_CHARS,
      edges: CAP_EDGES,
      frame_bytes_by_window: byteMap,
      text_only: !anyPixels,
    });

    // Crops are computed only as an addition to full frames. The rect is
    // the trail's bounding box when there is one, otherwise the first dwell.
    const cropMeta = [];
    // The close-up is of the TRAILED region, so it needs a trail: a deictic
    // turn with a pointer that never moved gets the frame but has no region
    // to crop. A click counts too (the pointer was placed on purpose).
    const wantCrop = anyPixels && (gate.pointer_moved || pointer.clicks > 0);
    if (wantCrop && held.length) {
      const cropRect = cropRectForPointer(pointer);
      if (cropRect) {
        const shot = await capture(cropRect);
        if (shot && shot.buffer) {
          const sniffed = sniffImage(shot.buffer);
          let cropBuf = await burnTrailPng(
            shot.buffer, cropRect, sniffed.width || 0, sniffed.height || 0, null, null, samples,
          );
          const info = sniffImage(cropBuf);
          state.stats.bytes_captured += cropBuf.length;
          held.push({
            window_id: null,
            buffer: cropBuf,
            width: info.width || 0,
            height: info.height || 0,
            mime: 'image/png',
            kind: 'crop',
          });
          cropMeta.push({
            kind: 'crop',
            mime: 'image/png',
            width: info.width || 0,
            height: info.height || 0,
            bytes: cropBuf.length,
            bounds: cropRect,
            additive: true,
            pixels_source: 'composite',
          });
        }
      }
    }

    const bounded = await enforceHeldBound(held);
    for (const h of bounded) {
      if (!Buffer.isBuffer(h.buffer)) continue;
      if (h.kind === 'crop') {
        if (cropMeta[0]) {
          cropMeta[0].bytes = h.buffer.length;
          cropMeta[0].width = h.width;
          cropMeta[0].height = h.height;
        }
        continue;
      }
      const meta = frameMeta.find((f) => f.window_id === h.window_id);
      if (meta) {
        meta.bytes = h.buffer.length;
        meta.width = h.width;
        meta.height = h.height;
      }
    }

    const card = buildCard({
      gate,
      windows: annotated,
      displays: displayList,
      cursor,
      pointer_path: pointerCardFields(pointer),
      capture: { frames: frameMeta, crops: cropMeta },
      budget,
      now: now(),
    });
    state.card = card;
    state.buffers = bounded;
    state.heldAt = bounded.length ? now() : null;
    return { gate, card: peek() };
  }

  function peek() {
    if (!state.card) return null;
    // Annotations and frame metadata only. Buffers stay on the collector.
    return {
      ...state.card,
      frames: (state.card.frames || []).map((f) => ({
        window_id: f.window_id,
        mime: f.mime,
        width: f.width,
        height: f.height,
        bytes: f.bytes,
        kind: f.kind || 'window',
        pixels_source: f.pixels_source || null,
      })),
      crops: (state.card.crops || []).map((c) => ({ ...c })),
    };
  }

  function releaseFilter(windowIds) {
    // null = no filter (encode everything held). An array, including an
    // empty one, restricts to those window ids. Crops have no window id
    // and are included only on the unfiltered call.
    if (windowIds == null) return null;
    const list = Array.isArray(windowIds) ? windowIds : [windowIds];
    const set = new Set();
    for (const id of list) {
      const n = Number(id);
      if (Number.isFinite(n)) set.add(n);
    }
    return set;
  }

  function heldSelected(held, filter) {
    if (!filter) return true;
    if (!held || held.kind === 'crop' || held.window_id == null) return false;
    return filter.has(Number(held.window_id));
  }

  async function release(windowIds) {
    if (!state.card) return NO_SCREEN_DATA_CARD;
    if (state.card.resolution === 'text_only' || state.card.resolution === 'none') {
      return peek();
    }
    const filter = releaseFilter(windowIds);
    const edge = state.card.budget && state.card.budget.edge;
    const frames = [];
    const crops = [];
    for (const held of state.buffers) {
      if (!heldSelected(held, filter)) continue;
      let buf = held.buffer;
      if (!Buffer.isBuffer(buf)) continue;
      if (held.kind !== 'crop' && edge) buf = await downscalePng(buf, edge, opts);
      const info = sniffImage(buf);
      const entry = {
        window_id: held.window_id,
        mime: 'image/png',
        width: info.width || held.width,
        height: info.height || held.height,
        bytes: buf.length,
        kind: held.kind || 'window',
        pixels_source: held.pixels_source || (held.kind === 'crop' ? 'composite' : null),
        data: buf.toString('base64'),
      };
      if (held.kind === 'crop') crops.push(entry);
      else frames.push(entry);
    }
    return { ...peek(), frames, crops, resolution: state.card.resolution };
  }

  function closeProbe() {
    // Reap the reused probe child. Idempotent: close() on an already-closed
    // client is a no-op, and a probe injected by tests may not have close.
    if (probe && typeof probe.close === 'function') {
      try { probe.close(); } catch { /* already gone */ }
    }
  }

  function discard() {
    // DISCARD POINT #2 — discard().
    // The brain decided this card was not screen-related (or the turn
    // ended). Zero-fill every frame Buffer still held, then drop the card
    // and the pre-wake ring. Also reap the probe child so an abandoned
    // turn cannot leave it running. Idempotent: a second call finds
    // nothing to zero and does not throw. Nothing was written to disk
    // by the collector.
    closeProbe();
    const had = state.buffers.length > 0 || state.samples.length > 0 || state.card != null;
    zeroBuffers(state.buffers);
    state.buffers = [];
    state.heldAt = null;
    state.card = null;
    state.samples = [];
    state.recording = false;
    state.t0 = null;
    if (had) state.stats.discards += 1;
  }

  function heldBuffers() {
    // The live Buffer objects, not copies. Inspection for the RAM proof
    // (zero-fill is visible on these references). Not an upload path.
    return state.buffers
      .map((h) => (h && Buffer.isBuffer(h.buffer) ? h.buffer : null))
      .filter(Boolean);
  }

  function stats() {
    return {
      samples_held: state.samples.length,
      windows_seen: state.stats.windows_seen,
      ocr_passes: state.stats.ocr_passes,
      bytes_captured: state.stats.bytes_captured,
      capture_ocr_ms: state.stats.capture_ocr_ms,
      discards: state.stats.discards,
      buffers_held: heldBuffers().length,
      bytes_held: heldBytes(state.buffers),
    };
  }

  return {
    startPreWake,
    samplePointer,
    onWake,
    trailBegin,
    trailWake,
    trailEnd,
    snipInputs,
    onUtteranceEnd,
    peek,
    release,
    discard,
    closeProbe,
    stats,
    heldBuffers,
  };
}

module.exports = {
  CONTEXT_CARD_VERSION,
  DEICTIC_WORDS,
  DEICTIC_PHRASES,
  MOVE_THRESHOLD_PT,
  DWELL_RADIUS_PX,
  DWELL_MIN_MS,
  DWELL_SATURATE_MULT,
  PRE_WAKE_MS,
  SAMPLE_CAP,
  MAX_HELD_BYTES,
  HELD_TTL_MS,
  RANK_WEIGHTS,
  TEXT_ENOUGH_CHARS,
  TEXT_ENOUGH_AX,
  TEXT_ENOUGH_LOCAL,
  taskNeedsPixels,
  NO_SCREEN_DATA_CARD,
  ZERO_BUDGET,
  isDeictic,
  analyzePointerPath,
  cropRectForPointer,
  detectEnclosure,
  assessRelevance,
  pointInBounds,
  displayForPoint,
  toDisplayLocal,
  toGlobal,
  rectToDisplayLocal,
  pointsToPixels,
  rankCandidates,
  planBudget,
  estimateVisionTokens,
  coverageFor,
  buildCard,
  createProbeClient,
  createScreenContextCollector,
  captureRegionPoints,
  captureScale,
  captureMatchesBounds,
  pixelBoxesToGlobal,
  readWindowPixels,
  b64Len,
  CAP_EDGES,
  MAX_B64_CHARS,
};
