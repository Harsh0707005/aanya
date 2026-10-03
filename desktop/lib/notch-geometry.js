'use strict';

/**
 * Notch band geometry — ported from orchestrator/hud/notch/geometry.py.
 * Measured ground truth for MacBook Air M2 (Mac14,2). Pure JS, no Electron.
 *
 * Electron screen coords use TOP-LEFT origin (y=0 at screen top). The window
 * sits at y=0 and grows downward — unlike AppKit's bottom-left frames.
 */

const NOTCH_X0 = 646;
const NOTCH_W = 179;
const NOTCH_WIDE_W = 321;
const BAND_H = 32;
const SCREEN_H = 956;
const NOTCH_X1 = 825;
const NOTCH_CENTER_X = 735.5;

const CONTENT_H_COMPACT = 14;
const CONTENT_H_EXPANDED = 62;
const H_COLLAPSED = 32;
const H_COMPACT = 46;
const H_EXPANDED = 94;

const BOTTOM_RADIUS = 14;

const _LEVEL_FS = 32768;
const _LEVEL_DB_FLOOR = -60;
const _LEVEL_DB_CEIL = -12;

/**
 * Electron screen-coord bounds for a notch window of the given height.
 * y is ALWAYS 0 (top of screen); the window grows downward.
 * `width` defaults to the hardware notch (179) and is centred on it, so a
 * wider canvas stays aligned with the physical notch.
 */
function windowBounds(display, height, width) {
  void display;
  const h = Math.max(0, Number(height) || 0);
  const w = width == null ? NOTCH_W : Number(width);
  return {
    x: Math.round(NOTCH_CENTER_X - w / 2),
    y: 0,
    width: w,
    height: h,
  };
}

/**
 * Detect whether `display` has a hardware notch. Never throws.
 * @returns {{notched:boolean, x?:number, width?:number, bandH?:number, reason?:string}}
 */
function notchRect(display) {
  try {
    if (!display || typeof display !== 'object') {
      return { notched: false, reason: 'no display' };
    }
    const bounds = display.bounds || {};
    const bw = Number(bounds.width);
    const bh = Number(bounds.height);
    if (Number.isFinite(bw) && Number.isFinite(bh)
        && Math.abs(bw - 1470) <= 1 && Math.abs(bh - 956) <= 1) {
      return {
        notched: true,
        x: NOTCH_X0,
        width: NOTCH_W,
        bandH: BAND_H,
      };
    }
    const workArea = display.workArea || {};
    const workY = Number(workArea.y);
    const boundsY = Number(bounds.y);
    const inset = (Number.isFinite(workY) && Number.isFinite(boundsY))
      ? (workY - boundsY)
      : 0;
    if (display.internal === true && inset >= 30) {
      const width = Math.round(bw * (179 / 1470));
      const x = Math.round((bw - width) / 2);
      return {
        notched: true,
        x,
        width,
        bandH: inset,
      };
    }
    return {
      notched: false,
      reason: inset > 0
        ? 'display not internal or inset below threshold'
        : 'no notch inset on display',
    };
  } catch (err) {
    return {
      notched: false,
      reason: err && err.message ? err.message : 'notchRect failed',
    };
  }
}

function heights() {
  return {
    collapsed: H_COLLAPSED,
    compact: H_COMPACT,
    expanded: H_EXPANDED,
  };
}

/**
 * Map published utterance RMS (int16 scale) to a [0, 1] meter level.
 * Exact port of surface.py rms_to_level.
 */
function rmsToLevel(rms) {
  const value = Math.max(0, Number(rms) || 0);
  if (value <= 0) return 0;
  const db = 20 * Math.log10(value / _LEVEL_FS);
  const span = _LEVEL_DB_CEIL - _LEVEL_DB_FLOOR;
  if (span <= 0) return 0;
  const n = (db - _LEVEL_DB_FLOOR) / span;
  return Math.max(0, Math.min(1, n));
}

module.exports = {
  NOTCH_X0,
  NOTCH_W,
  NOTCH_WIDE_W,
  BAND_H,
  SCREEN_H,
  NOTCH_X1,
  NOTCH_CENTER_X,
  CONTENT_H_COMPACT,
  CONTENT_H_EXPANDED,
  H_COLLAPSED,
  H_COMPACT,
  H_EXPANDED,
  BOTTOM_RADIUS,
  windowBounds,
  notchRect,
  heights,
  rmsToLevel,
};
