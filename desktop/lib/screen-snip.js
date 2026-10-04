'use strict';

/**
 * Screen-snip fast path (voice only).
 *
 * "aanya, what is this" while pointing at the screen: ONE screenshot of the
 * display under the pointer, annotated with the cursor movement, goes to the
 * brain as `screen_snip`. No OCR, no accessibility text, no window
 * enumeration, no card. The whole build is a single probe batch
 * (trail_end, frontmost, snip) so it stays well under a second.
 *
 * Nothing is written to disk by this module (the probe unlinks its capture
 * temp file before returning). Settings live in SNIP_DEFAULTS and the env.
 */

const SNIP_VERSION = 1;
const MODES = ['crop', 'full', 'full+crop'];
const ANNOTATIONS = ['trail', 'box', 'trail+box', 'none'];
const FORMATS = ['jpeg', 'png'];

// The one place the defaults live. Env overrides:
//   AANYA_SCREEN_MODE=snip|card   AANYA_SNIP_MODE=crop|full|full+crop
//   AANYA_SNIP_ANNOTATION=trail|box|trail+box|none
//   AANYA_SNIP_LONG_EDGE=<px>     AANYA_SNIP_FORMAT=jpeg|png
//   AANYA_SNIP_QUALITY=<1-100>    AANYA_SNIP_CROP_PAD_PT=<points>
const SNIP_DEFAULTS = Object.freeze({
  screenMode: 'snip',
  // Benchmarked (12 realistic screens x 8 formats x 9 models): a crop around the
  // marked spot WITH the cursor trail drawn on it scored best (1.92/2, target
  // identified 12/12) while using fewer image tokens than the full screen;
  // unannotated snips and two-image sends were worse or costlier.
  mode: 'crop',
  annotation: 'trail',
  longEdge: 1568,
  format: 'jpeg',
  quality: 85,
  cropPadPt: 120,
});

function pick(value, allowed, fallback) {
  const v = String(value == null ? '' : value).trim().toLowerCase();
  return allowed.includes(v) ? v : fallback;
}

function num(value, fallback, lo, hi) {
  const n = Number(value);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(hi, Math.max(lo, Math.round(n)));
}

function resolveSettings(env = process.env) {
  const e = env || {};
  return {
    screenMode: pick(e.AANYA_SCREEN_MODE, ['snip', 'card'], SNIP_DEFAULTS.screenMode),
    mode: pick(e.AANYA_SNIP_MODE, MODES, SNIP_DEFAULTS.mode),
    annotation: pick(e.AANYA_SNIP_ANNOTATION, ANNOTATIONS, SNIP_DEFAULTS.annotation),
    longEdge: num(e.AANYA_SNIP_LONG_EDGE, SNIP_DEFAULTS.longEdge, 256, 4096),
    format: pick(e.AANYA_SNIP_FORMAT, FORMATS, SNIP_DEFAULTS.format),
    quality: num(e.AANYA_SNIP_QUALITY, SNIP_DEFAULTS.quality, 30, 100),
    cropPadPt: num(e.AANYA_SNIP_CROP_PAD_PT, SNIP_DEFAULTS.cropPadPt, 10, 600),
  };
}

function snipEnabled(env = process.env) {
  return resolveSettings(env).screenMode === 'snip';
}

/**
 * @param {object} deps
 * @param {Function} deps.probe        async (request) => response
 * @param {Function} deps.inputs       (transcript) => { gate, pointer, samples }
 */
function createScreenSnip(deps = {}) {
  const probe = deps.probe;
  const inputs = deps.inputs;
  const env = deps.env || process.env;
  const now = deps.now || (() => Date.now());
  let held = null;

  function zero() {
    if (held) {
      held.image_b64 = null;
      held.crop_b64 = null;
    }
    held = null;
  }

  /** The `screen_snip` body, or null (not about the screen / any failure). */
  async function build(transcript) {
    const settings = resolveSettings(env);
    if (settings.screenMode !== 'snip' || typeof probe !== 'function' || typeof inputs !== 'function') {
      return null;
    }
    try {
      const t0 = now();
      const { gate, pointer, samples } = inputs(transcript);
      if (!gate || gate.screen_related !== true) return null;
      const res = await probe({
        op: 'batch',
        ops: [
          // Overlay down BEFORE the capture so it is never in the image.
          { op: 'trail_end' },
          { op: 'frontmost' },
          {
            op: 'snip',
            samples: Array.isArray(samples) ? samples : [],
            annotation: settings.annotation,
            mode: settings.mode,
            long_edge: settings.longEdge,
            format: settings.format,
            quality: settings.quality,
            crop_pad_pt: settings.cropPadPt,
          },
        ],
      });
      const results = res && Array.isArray(res.results) ? res.results : null;
      if (!results || results.length < 3) return null;
      const front = results[1] || {};
      const snip = results[2] || {};
      if (snip.error || typeof snip.image_b64 !== 'string' || !snip.image_b64) return null;

      // Report the mode that actually happened: a crop that fell back to the
      // whole screen must not be described to the model as a close-up.
      let mode = settings.mode;
      if (mode !== 'full' && !snip.cropped) mode = 'full';

      const last = Array.isArray(samples) && samples.length ? samples[samples.length - 1] : null;
      const body = {
        v: SNIP_VERSION,
        kind: 'screen_snip',
        mime: snip.mime || 'image/jpeg',
        image_b64: snip.image_b64,
        mode,
        annotation: settings.annotation,
        display: snip.display || null,
        pointer: {
          x: last ? last.x : null,
          y: last ? last.y : null,
          trail_bbox: (pointer && pointer.trail_bbox) || null,
        },
        app: typeof front.app === 'string' ? front.app : null,
        ms: { build: now() - t0, ...(snip.ms || {}) },
      };
      if (mode === 'full+crop' && typeof snip.crop_b64 === 'string' && snip.crop_b64) {
        body.crop_b64 = snip.crop_b64;
      }
      held = body;
      return body;
    } catch {
      return null;
    }
  }

  return { build, discard: zero, get held() { return held; } };
}

module.exports = {
  SNIP_VERSION,
  SNIP_DEFAULTS,
  MODES,
  ANNOTATIONS,
  resolveSettings,
  snipEnabled,
  createScreenSnip,
};
