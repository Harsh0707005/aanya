'use strict';

/**
 * Read macOS system output volume / mute via osascript.
 * Cached ~1s; never throws; never hangs (short timeout).
 */

const { spawn } = require('child_process');

const CACHE_MS = 1000;
const TIMEOUT_MS = 400;

let _cache = { at: 0, system_volume: null, volume_muted: false };
let _inflight = null;

function _parse(stdout) {
  // "output volume:50, input volume:100, alert volume:100, output muted:false"
  const text = String(stdout || '');
  let system_volume = null;
  let volume_muted = false;
  const vol = text.match(/output volume:\s*(-?\d+)/i);
  if (vol) {
    const n = Number(vol[1]);
    if (Number.isFinite(n)) system_volume = Math.max(0, Math.min(100, Math.round(n)));
  }
  const mut = text.match(/output muted:\s*(true|false)/i);
  if (mut) volume_muted = mut[1].toLowerCase() === 'true';
  return { system_volume, volume_muted };
}

function _runOsascript() {
  return new Promise((resolve) => {
    let settled = false;
    let stdout = '';
    let child;
    try {
      child = spawn('osascript', ['-e', 'get volume settings'], {
        stdio: ['ignore', 'pipe', 'ignore'],
      });
    } catch {
      resolve({ system_volume: null, volume_muted: false });
      return;
    }
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { child.kill('SIGKILL'); } catch { /* ignore */ }
      resolve({ system_volume: null, volume_muted: false });
    }, TIMEOUT_MS);
    child.stdout.on('data', (buf) => { stdout += buf.toString('utf8'); });
    child.on('error', () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ system_volume: null, volume_muted: false });
    });
    child.on('close', () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        resolve(_parse(stdout));
      } catch {
        resolve({ system_volume: null, volume_muted: false });
      }
    });
  });
}

/**
 * @returns {Promise<{system_volume: number|null, volume_muted: boolean}>}
 */
async function getSystemVolume() {
  const now = Date.now();
  if (now - _cache.at < CACHE_MS) {
    return { system_volume: _cache.system_volume, volume_muted: _cache.volume_muted };
  }
  if (_inflight) return _inflight;
  _inflight = _runOsascript().then((v) => {
    _cache = { at: Date.now(), ...v };
    _inflight = null;
    return { system_volume: v.system_volume, volume_muted: !!v.volume_muted };
  }).catch(() => {
    _inflight = null;
    return { system_volume: null, volume_muted: false };
  });
  return _inflight;
}

/** Sync snapshot of the last known values (may be stale / null). */
function lastKnown() {
  return { system_volume: _cache.system_volume, volume_muted: !!_cache.volume_muted };
}

/** Test helper — inject a cached reading. */
function _setCacheForTest(v) {
  _cache = {
    at: Date.now(),
    system_volume: v && v.system_volume != null ? v.system_volume : null,
    volume_muted: !!(v && v.volume_muted),
  };
}

module.exports = { getSystemVolume, lastKnown, _parse, _setCacheForTest };
