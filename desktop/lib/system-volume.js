'use strict';

/**
 * Read macOS system output volume / mute via osascript.
 * Never throws; never hangs (short timeout).
 *
 * Every voice event carries the volume, and level events alone fire many
 * times a second, so this must not turn into an osascript per call. A reading
 * is reused for CACHE_MS; once it is older than that, the caller still gets the
 * last reading straight away and ONE refresh runs in the background
 * (stale-while-revalidate). Only the very first call waits on osascript.
 * Net effect while voice is on: at most one osascript every ~10 seconds.
 */

const { spawn } = require('child_process');

const CACHE_MS = 10_000;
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
  const cached = { system_volume: _cache.system_volume, volume_muted: !!_cache.volume_muted };
  if (now - _cache.at < CACHE_MS) return cached;
  if (_cache.at > 0) {
    // Stale: answer now, refresh behind the caller's back.
    _refresh();
    return cached;
  }
  return _refresh();
}

function _refresh() {
  if (_inflight) return _inflight;
  _inflight = _runner().then((v) => {
    _cache = { at: Date.now(), ...v };
    _inflight = null;
    return { system_volume: v.system_volume, volume_muted: !!v.volume_muted };
  }).catch(() => {
    _cache = { at: Date.now(), system_volume: null, volume_muted: false };
    _inflight = null;
    return { system_volume: null, volume_muted: false };
  });
  return _inflight;
}

let _runner = _runOsascript;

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

/** Test helper — replace osascript and/or reset the cache. */
function _setRunnerForTest(fn) {
  _runner = typeof fn === 'function' ? fn : _runOsascript;
  _cache = { at: 0, system_volume: null, volume_muted: false };
  _inflight = null;
}

/** Test helper — age the cache by ms. */
function _ageCacheForTest(ms) {
  _cache = { ..._cache, at: _cache.at - ms };
}

module.exports = {
  getSystemVolume,
  lastKnown,
  _parse,
  _setCacheForTest,
  _setRunnerForTest,
  _ageCacheForTest,
  CACHE_MS,
};
