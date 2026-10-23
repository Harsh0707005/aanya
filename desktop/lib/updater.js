'use strict';

/**
 * Custom desktop updater for unsigned / non-notarized macOS builds.
 *
 * Electron's autoUpdater / Squirrel.Mac and electron-updater do NOT work
 * without code signing — this module downloads a published DMG, verifies
 * sha256 + size, then ASYNC-stages a replacement .app (hdiutil+ditto) while
 * the UI stays responsive. Apply (install / quit) only writes a detached
 * shell helper and returns immediately — never mounts or copies on the
 * main process.
 *
 * PURE NODE: never imports the Electron module. Electron-specific values
 * (isPackaged, version, exe path, userData) are injected by main.js.
 */

const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const https = require('https');
const path = require('path');
const { spawn: defaultSpawn, execFile: defaultExecFile } = require('child_process');
const { URL } = require('url');

const CHECK_TIMEOUT_MS = 10_000;
const INITIAL_CHECK_DELAY_MS = 5_000;
// Idle cadence: a running app polls the (tiny) feed every few minutes so a
// release lands within minutes, not hours. Consecutive failures back off
// exponentially so an outage / offline laptop never turns into a stampede.
const CHECK_INTERVAL_MS = 3 * 60 * 1000;
const MAX_BACKOFF_MS = 30 * 60 * 1000;
// notifyActive() (window focus / wake / unlock) never checks more often than this.
const ACTIVE_CHECK_MIN_GAP_MS = 45 * 1000;
const PROGRESS_THROTTLE_MS = 100;
const MAX_REDIRECTS = 8;

// ── Pure helpers (sync, no I/O except verifyChecksum) ───────────

/**
 * Parse a semver-ish string into components.
 * Accepts: 1.2.3 | 1.2 | v1.2.3 | 1.2.3-beta.1
 */
function parseVersion(str) {
  const raw = str == null ? '' : String(str).trim();
  const m = raw.match(/^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$/);
  if (!m) {
    return { major: 0, minor: 0, patch: 0, prerelease: null, valid: false, raw };
  }
  return {
    major: Number(m[1]),
    minor: Number(m[2] || 0),
    patch: Number(m[3] || 0),
    prerelease: m[4] || null,
    valid: true,
    raw,
  };
}

/**
 * Numeric segment-wise comparison. Missing segments count as 0.
 * Prerelease sorts BELOW its release (1.0.0-rc.1 < 1.0.0).
 * Invalid sides fall back to localeCompare of the raw strings (never throws).
 * @returns {-1|0|1}
 */
function compareVersions(a, b) {
  const pa = typeof a === 'object' && a && 'valid' in a ? a : parseVersion(a);
  const pb = typeof b === 'object' && b && 'valid' in b ? b : parseVersion(b);

  if (!pa.valid || !pb.valid) {
    // Deterministic fallback: lexicographic on the original raw strings.
    const sa = pa.raw != null ? String(pa.raw) : String(a == null ? '' : a);
    const sb = pb.raw != null ? String(pb.raw) : String(b == null ? '' : b);
    if (sa < sb) return -1;
    if (sa > sb) return 1;
    return 0;
  }

  if (pa.major !== pb.major) return pa.major < pb.major ? -1 : 1;
  if (pa.minor !== pb.minor) return pa.minor < pb.minor ? -1 : 1;
  if (pa.patch !== pb.patch) return pa.patch < pb.patch ? -1 : 1;

  // Both equal on numeric parts — prerelease sorts below release.
  if (pa.prerelease && !pb.prerelease) return -1;
  if (!pa.prerelease && pb.prerelease) return 1;
  if (pa.prerelease && pb.prerelease) {
    if (pa.prerelease < pb.prerelease) return -1;
    if (pa.prerelease > pb.prerelease) return 1;
  }
  return 0;
}

function isUpgrade(currentVersion, latestVersion) {
  return compareVersions(latestVersion, currentVersion) > 0;
}

const SHA256_RE = /^[0-9a-fA-F]{64}$/;

// Each platform's release job writes its own manifest (desktop/latest.json,
// latest-win.json, latest-linux.json) with its own URL key. The updater reads
// the one for the platform it runs on; `url` is the normalised download link.
const PLATFORM_FEEDS = Object.freeze({
  darwin: { file: 'latest.json', urlKey: 'dmg_url', minKey: 'min_macos', ext: 'dmg' },
  win32: { file: 'latest-win.json', urlKey: 'exe_url', minKey: 'min_windows', ext: 'exe' },
  linux: { file: 'latest-linux.json', urlKey: 'appimage_url', minKey: 'min_glibc', ext: 'AppImage' },
});

/** The manifest URL for a platform, given the macOS one (…/desktop/latest.json). */
function feedUrlFor(baseFeedUrl, platform = process.platform) {
  const f = PLATFORM_FEEDS[platform] || PLATFORM_FEEDS.darwin;
  return String(baseFeedUrl || '').replace(/latest\.json$/, f.file);
}

/**
 * @returns {{ ok: true, manifest: object } | { ok: false, reason: string }}
 */
function validateManifest(obj, platform = 'darwin') {
  const feed = PLATFORM_FEEDS[platform] || PLATFORM_FEEDS.darwin;
  if (!obj || typeof obj !== 'object') return { ok: false, reason: 'not_object' };
  if (typeof obj.version !== 'string' || !obj.version.trim()) {
    return { ok: false, reason: 'missing_version' };
  }
  if (!parseVersion(obj.version).valid) return { ok: false, reason: 'bad_version' };
  const url = obj[feed.urlKey];
  if (typeof url !== 'string' || !url.startsWith('https://')) {
    return { ok: false, reason: `bad_${feed.urlKey}` };
  }
  if (typeof obj.sha256 !== 'string' || !SHA256_RE.test(obj.sha256.trim())) {
    return { ok: false, reason: 'bad_sha256' };
  }
  if (typeof obj.size_bytes !== 'number' || !Number.isFinite(obj.size_bytes) || obj.size_bytes <= 0) {
    return { ok: false, reason: 'bad_size' };
  }
  if (typeof obj.released_at !== 'string' || !obj.released_at) {
    return { ok: false, reason: 'missing_released_at' };
  }
  if (platform === 'darwin' && (typeof obj.min_macos !== 'string' || !obj.min_macos)) {
    return { ok: false, reason: 'missing_min_macos' };
  }
  return {
    ok: true,
    manifest: {
      version: obj.version.trim(),
      url,
      [feed.urlKey]: url,
      sha256: obj.sha256.trim().toLowerCase(),
      size_bytes: obj.size_bytes,
      released_at: obj.released_at,
      ...(obj[feed.minKey] != null ? { [feed.minKey]: obj[feed.minKey] } : {}),
    },
  };
}

/** Walk up until a path segment ends with `.app`. */
function resolveBundlePath(exePath) {
  if (!exePath || typeof exePath !== 'string') return null;
  let cur = path.resolve(exePath);
  // Include the path itself in case it's already the .app
  for (let i = 0; i < 12; i += 1) {
    if (cur.endsWith('.app')) return cur;
    const parent = path.dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }
  return null;
}

/**
 * Streaming sha256 via createReadStream. Missing file → ok:false, never throws.
 * Returns a Promise so the hash can stream without loading the whole file.
 * @returns {Promise<{ ok: boolean, actual: string, expected: string }>}
 */
function verifyChecksum(filePath, expectedSha256) {
  const expected = String(expectedSha256 || '').trim().toLowerCase();
  return new Promise((resolve) => {
    try {
      if (!filePath || !fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
        resolve({ ok: false, actual: '', expected });
        return;
      }
      const hash = crypto.createHash('sha256');
      const stream = fs.createReadStream(filePath);
      stream.on('data', (chunk) => hash.update(chunk));
      stream.on('error', () => resolve({ ok: false, actual: '', expected }));
      stream.on('end', () => {
        const actual = hash.digest('hex');
        resolve({ ok: actual === expected, actual, expected });
      });
    } catch {
      resolve({ ok: false, actual: '', expected });
    }
  });
}

/** Human byte string — SI (1000-based), one decimal for KB+. */
function formatBytes(n) {
  const num = Number(n);
  if (!Number.isFinite(num) || num < 0) return '0 B';
  if (num < 1000) return `${Math.round(num)} B`;
  if (num < 1000 * 1000) return `${(num / 1000).toFixed(1)} KB`;
  if (num < 1000 * 1000 * 1000) return `${(num / (1000 * 1000)).toFixed(1)} MB`;
  return `${(num / (1000 * 1000 * 1000)).toFixed(1)} GB`;
}

/**
 * Delay before the next quiet check. 0 consecutive failures → baseMs; each
 * further failure doubles it (3m → 6m → 12m → 24m …), capped at maxMs.
 * Pure — bad input falls back to the defaults, never throws.
 */
function computeCheckDelay({ failures = 0, baseMs = CHECK_INTERVAL_MS, maxMs = MAX_BACKOFF_MS } = {}) {
  const base = Number.isFinite(baseMs) && baseMs > 0 ? baseMs : CHECK_INTERVAL_MS;
  const max = Number.isFinite(maxMs) && maxMs > 0 ? Math.max(maxMs, base) : Math.max(MAX_BACKOFF_MS, base);
  const n = Number.isFinite(failures) && failures > 0 ? Math.min(Math.floor(failures), 30) : 0;
  return Math.min(max, base * 2 ** n);
}

// ── HTTP download (redirect-following, streaming) ──────────────

function _downloadToFile(urlStr, destPath, { onProgress, signal, httpsImpl = https, httpImpl = http } = {}) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (err, result) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve(result);
    };

    const follow = (url, redirectsLeft) => {
      if (signal && signal.aborted) {
        finish(new Error('aborted'));
        return;
      }
      let parsed;
      try {
        parsed = new URL(url);
      } catch (e) {
        finish(e);
        return;
      }
      const lib = parsed.protocol === 'http:' ? httpImpl : httpsImpl;
      const req = lib.get(url, { timeout: 60_000 }, (res) => {
        const status = res.statusCode || 0;
        if (status >= 300 && status < 400 && res.headers.location) {
          res.resume();
          if (redirectsLeft <= 0) {
            finish(new Error('too many redirects'));
            return;
          }
          const next = new URL(res.headers.location, url).href;
          follow(next, redirectsLeft - 1);
          return;
        }
        if (status !== 200) {
          res.resume();
          finish(new Error(`download failed (${status})`));
          return;
        }
        const total = Number(res.headers['content-length']) || 0;
        const partPath = destPath + '.part';
        let received = 0;
        let lastEmit = 0;
        let lastBytes = 0;
        let lastTick = Date.now();
        let bytesPerSec = 0;
        let streamErr = null;

        let out;
        try {
          out = fs.createWriteStream(partPath);
        } catch (e) {
          res.resume();
          finish(e);
          return;
        }

        res.on('data', (chunk) => {
          received += chunk.length;
          const now = Date.now();
          if (now - lastTick >= 250) {
            bytesPerSec = ((received - lastBytes) / (now - lastTick)) * 1000;
            lastBytes = received;
            lastTick = now;
          }
          if (typeof onProgress === 'function' && now - lastEmit >= PROGRESS_THROTTLE_MS) {
            lastEmit = now;
            const percent = total > 0 ? Math.min(100, (received / total) * 100) : 0;
            onProgress({ received, total, percent, bytesPerSec });
          }
        });

        res.pipe(out);

        out.on('error', (e) => {
          streamErr = e;
          try { res.destroy(); } catch { /* ignore */ }
        });
        res.on('error', (e) => {
          streamErr = e;
        });
        out.on('finish', () => {
          if (streamErr) {
            try { fs.unlinkSync(partPath); } catch { /* ignore */ }
            finish(streamErr);
            return;
          }
          try {
            fs.renameSync(partPath, destPath);
            if (typeof onProgress === 'function') {
              onProgress({
                received,
                total: total || received,
                percent: 100,
                bytesPerSec,
              });
            }
            finish(null, { path: destPath, received });
          } catch (e) {
            try { fs.unlinkSync(partPath); } catch { /* ignore */ }
            finish(e);
          }
        });
      });

      req.on('error', (e) => finish(e));
      req.on('timeout', () => {
        req.destroy();
        finish(new Error('download timed out'));
      });
      if (signal) {
        const onAbort = () => {
          req.destroy();
          finish(new Error('aborted'));
        };
        if (signal.aborted) onAbort();
        else signal.addEventListener('abort', onAbort, { once: true });
      }
    };

    follow(urlStr, MAX_REDIRECTS);
  });
}

// ── Detached swap helper (written at apply time — must be executable) ──

function _helperScriptBody() {
  // Written to <userDataDir>/updates/apply-<stamp>.sh — NOT inside
  // stagingRoot, because the helper deletes stagingRoot at the end while
  // /bin/sh may still be reading the script file.
  return `#!/bin/sh
# aanya update swap helper — args: pid target staged backup relaunch stagingRoot logFile
set -u
cd /
PID="$1"
TARGET="$2"
STAGED="$3"
BACKUP="$4"
RELAUNCH="$5"
STAGING_ROOT="$6"
LOGFILE="$7"

OPEN_CMD="\${AANYA_UPDATE_OPEN_CMD:-open}"

log() {
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "")
  echo "$ts $*" >> "$LOGFILE" 2>/dev/null || true
}

# The user clicked "Restart & install" and the app quit. Whatever went wrong,
# they must not be left with no aanya running: put the existing app back up.
relaunch_existing() {
  if [ "$RELAUNCH" = "1" ] && [ -d "$TARGET" ]; then
    $OPEN_CMD "$TARGET" 2>/dev/null || log "warning: relaunch of existing app failed"
    log "relaunched existing version after failed update"
  fi
}

if [ ! -d "$TARGET" ] || [ ! -d "$STAGED" ]; then
  log "error: TARGET or STAGED missing — aborting without changes"
  relaunch_existing
  exit 2
fi

log "waiting for pid $PID to exit"
i=0
while [ "$PID" != "none" ] && kill -0 "$PID" 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -ge 600 ]; then
    log "error: pid still alive after 120s — aborting without changes"
    # The app is still running, so there is nothing to relaunch.
    exit 3
  fi
  sleep 0.2
done
log "app process exited"

mkdir -p "$BACKUP" || { log "error: mkdir backup failed"; relaunch_existing; exit 4; }

if ! mv "$TARGET" "$BACKUP/aanya.app"; then
  log "error: failed to move TARGET to backup — existing install untouched"
  relaunch_existing
  exit 5
fi
log "backed up existing app"

if ! mv "$STAGED" "$TARGET"; then
  log "error: failed to move staged app into place — restoring backup"
  if [ ! -e "$TARGET" ]; then
    mv "$BACKUP/aanya.app" "$TARGET" 2>/dev/null || log "error: restore also failed"
  fi
  relaunch_existing
  exit 6
fi
log "swap complete"

# Quarantine strip is safe: sha256 was verified against the published
# manifest before install (see updater.js staging path).
xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true
log "cleared quarantine attributes"

if [ "$RELAUNCH" = "1" ]; then
  $OPEN_CMD "$TARGET" 2>/dev/null || log "warning: open failed"
  log "relaunched"
fi

sleep 2
rm -rf "$BACKUP" "$STAGING_ROOT" 2>/dev/null || true
log "cleaned staging and backup"
exit 0
`;
}

/**
 * Is the running app somewhere an update can't replace it? Opened straight
 * from the downloaded disk image (/Volumes/…), or run from the read-only
 * random copy macOS makes of an app that was never moved out of Downloads
 * (App Translocation). Returns 'dmg' | 'translocated' | null.
 */
function installLocationProblem(bundlePath) {
  const p = String(bundlePath || '');
  if (!p) return null;
  if (p.startsWith('/Volumes/')) return 'dmg';
  if (p.includes('/AppTranslocation/')) return 'translocated';
  return null;
}

const MOVE_TO_APPLICATIONS_MESSAGE = 'Move aanya to your Applications folder, then try again.';

// ── createUpdater ──────────────────────────────────────────────

function createUpdater(deps) {
  const {
    isPackaged,
    currentVersion,
    exePath,
    userDataDir,
    feedUrl,
    fetchImpl = typeof fetch === 'function' ? fetch.bind(globalThis) : null,
    spawnImpl = defaultSpawn,
    execFileImpl = defaultExecFile,
    now = () => Date.now(),
    log = () => {},
    timers = { setTimeout, clearTimeout },
    platform = process.platform,
    // Linux: the running AppImage (set by the AppImage runtime); null when the
    // app was extracted or run from a checkout, in which case we can't self-replace.
    appImagePath = process.env.APPIMAGE || null,
  } = deps || {};

  const note = typeof log === 'function' ? log : () => {};
  const isMac = platform === 'darwin';
  let stagedInstallerPath = null; // Linux/Windows: the verified AppImage / installer

  let phase = isPackaged ? 'idle' : 'disabled';
  let latestVersion = null;
  let progress = null;
  let message = null;
  let error = null;
  let manifest = null;
  let stagedDmgPath = null;
  let selfPid = process.pid; // overridable by tests via _internal.forceReady
  let stagedAppPath = null;
  let stagingRoot = null;
  let backupDir = null;
  let bundlePathCached = null;
  let lastError = null;
  let installInProgress = false;
  let checking = false;
  let downloading = false;
  let staging = false;
  let startTimer = null;
  let loopTimer = null;        // the ONE scheduler for recurring checks (idle cadence + failure backoff)
  let started = false;
  let failures = 0;            // consecutive failed checks / downloads
  let lastCheckStartedAt = 0;
  const listeners = new Set();

  function statusObject() {
    return {
      phase,
      currentVersion: String(currentVersion || ''),
      latestVersion,
      progress: progress ? { ...progress } : null,
      message,
      error,
      supported: !!isPackaged,
    };
  }

  function emit() {
    const st = statusObject();
    for (const cb of listeners) {
      try { cb(st); } catch (e) { note('updater listener error: ' + (e && e.message)); }
    }
  }

  function setState(patch) {
    if (patch.phase !== undefined) phase = patch.phase;
    if (patch.latestVersion !== undefined) latestVersion = patch.latestVersion;
    if (patch.progress !== undefined) progress = patch.progress;
    if (patch.message !== undefined) message = patch.message;
    if (patch.error !== undefined) error = patch.error;
    emit();
  }

  function updatesDir() {
    return path.join(userDataDir, 'updates');
  }

  function ensureUpdatesDir() {
    fs.mkdirSync(updatesDir(), { recursive: true });
  }

  /**
   * (Re)arm the single recurring-check timer. Always clears the previous one
   * first, so however many code paths call this there is exactly one timer.
   * No-op until start() (tests / unpackaged builds never leak a timer).
   */
  function scheduleNext() {
    if (!started) return;
    if (loopTimer) { timers.clearTimeout(loopTimer); loopTimer = null; }
    const delay = computeCheckDelay({ failures });
    loopTimer = timers.setTimeout(async () => {
      loopTimer = null;
      try { await check({ manual: false }); } catch { /* never throws out of a timer */ }
      // check() re-arms after a real check; this covers its quiet short-circuits.
      scheduleNext();
    }, delay);
    if (loopTimer && typeof loopTimer.unref === 'function') loopTimer.unref();
  }

  function noteFailure() {
    failures += 1;
    scheduleNext();
  }

  /**
   * Promisified execFile — used for staging (hdiutil/ditto/plutil/xattr).
   * Always async; never a synchronous child_process call on this path.
   */
  function _execAsync(cmd, args, opts) {
    const options = {
      encoding: 'utf8',
      timeout: (opts && opts.timeout) || 120_000,
      maxBuffer: 4 * 1024 * 1024,
      ...(opts || {}),
    };
    return new Promise((resolve, reject) => {
      execFileImpl(cmd, args, options, (err, stdout) => {
        if (err) reject(err);
        else resolve(stdout == null ? '' : String(stdout));
      });
    });
  }

  function _cleanupStaleStagingDirs(parentDir) {
    try {
      const names = fs.readdirSync(parentDir);
      for (const name of names) {
        if (!name.startsWith('.aanya-update-')) continue;
        try {
          fs.rmSync(path.join(parentDir, name), { recursive: true, force: true });
        } catch { /* ignore */ }
      }
    } catch { /* ignore */ }
  }

  function _clearStagedState() {
    stagedAppPath = null;
    stagingRoot = null;
    backupDir = null;
    bundlePathCached = null;
  }

  async function fetchManifest() {
    if (!fetchImpl) throw new Error('no fetch');
    const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = setTimeout(() => {
      try { if (ac) ac.abort(); } catch { /* ignore */ }
    }, CHECK_TIMEOUT_MS);
    try {
      const res = await fetchImpl(feedUrl, {
        cache: 'no-store',
        signal: ac ? ac.signal : undefined,
        headers: { Accept: 'application/json' },
      });
      if (!res || !res.ok) {
        const status = res && res.status;
        throw new Error(status ? `feed ${status}` : 'feed unreachable');
      }
      const text = await res.text();
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch {
        throw new Error('malformed feed');
      }
      const v = validateManifest(parsed, platform);
      if (!v.ok) throw new Error(v.reason || 'invalid manifest');
      return v.manifest;
    } finally {
      clearTimeout(timer);
    }
  }

  async function check({ manual = false } = {}) {
    if (!isPackaged) {
      setState({
        phase: 'disabled',
        message: "You're up to date.",
        error: null,
        progress: null,
      });
      return statusObject();
    }
    if (checking || downloading || staging || installInProgress) {
      return statusObject();
    }
    // Don't interrupt an already-ready / in-flight update with a quiet re-check
    // unless the user asked manually (they may want to refresh).
    if (!manual && (phase === 'ready' || phase === 'downloading' || phase === 'verifying' || phase === 'installing' || phase === 'available')) {
      return statusObject();
    }

    checking = true;
    lastCheckStartedAt = now();
    const prevPhase = phase;
    setState({
      phase: 'checking',
      message: 'Checking for updates…',
      error: null,
      progress: null,
    });

    try {
      const m = await fetchManifest();
      manifest = m;
      lastError = null;
      failures = 0;
      if (!isUpgrade(currentVersion, m.version)) {
        setState({
          phase: 'up-to-date',
          latestVersion: m.version,
          message: "You're up to date.",
          error: null,
          progress: null,
        });
        return statusObject();
      }
      setState({
        phase: 'available',
        latestVersion: m.version,
        message: `Version ${m.version} is available.`,
        error: null,
        progress: null,
      });
      // Auto-start download — user never has to kick it off.
      checking = false;
      download().catch((e) => note('auto-download: ' + (e && e.message)));
      return statusObject();
    } catch (e) {
      lastError = (e && e.message) || 'check failed';
      note('update check failed: ' + lastError);
      failures += 1;
      if (manual) {
        setState({
          phase: 'failed',
          message: "Couldn't check for updates. We'll try again later.",
          error: "Couldn't check for updates. We'll try again later.",
          progress: null,
        });
      } else {
        // Stay quiet — restore prior quiet phase (or idle).
        const quiet = (prevPhase === 'checking' || prevPhase === 'failed')
          ? 'idle'
          : (prevPhase || 'idle');
        setState({
          phase: quiet === 'available' || quiet === 'downloading' || quiet === 'verifying' || quiet === 'ready'
            ? quiet
            : 'idle',
          message: null,
          error: null,
          progress: null,
        });
      }
      return statusObject();
    } finally {
      checking = false;
      scheduleNext();
    }
  }

  /**
   * Async staging: mount DMG, ditto .app beside the install, sanity-check
   * version. Surfaced to the renderer as phase `verifying` (no new public
   * phase). On failure keeps the verified DMG so a retry can re-stage
   * without re-downloading.
   */
  async function stageVerifiedDmg() {
    if (!isPackaged || !manifest || !stagedDmgPath) return;
    if (staging || installInProgress) return;
    if (phase === 'ready' && stagedAppPath && fs.existsSync(stagedAppPath)) {
      return;
    }

    staging = true;
    setState({
      phase: 'verifying',
      message: 'Verifying download…',
      progress: null,
      error: null,
    });

    let localStagingRoot = null;
    let localMountPoint = null;

    try {
      if (!fs.existsSync(stagedDmgPath)) {
        throw new Error('dmg_missing');
      }

      const bundlePath = resolveBundlePath(exePath);
      if (!bundlePath) {
        throw new Error('no_bundle');
      }
      if (installLocationProblem(bundlePath)) {
        throw Object.assign(new Error('not_installed'), { userMessage: MOVE_TO_APPLICATIONS_MESSAGE });
      }

      const parentDir = path.dirname(bundlePath);
      _cleanupStaleStagingDirs(parentDir);

      const stamp = String(now());
      localStagingRoot = path.join(parentDir, `.aanya-update-${stamp}`);
      localMountPoint = path.join(localStagingRoot, 'mnt');
      const localStagedApp = path.join(localStagingRoot, 'aanya.app');
      const localBackupDir = path.join(localStagingRoot, 'backup');

      fs.mkdirSync(localMountPoint, { recursive: true });

      // Best-effort detach of any leftover mount at this path.
      try {
        await _execAsync('hdiutil', ['detach', localMountPoint, '-force'], { timeout: 30_000 });
      } catch { /* ignore */ }

      await _execAsync('hdiutil', [
        'attach', stagedDmgPath,
        '-nobrowse', '-readonly',
        '-mountpoint', localMountPoint,
      ], { timeout: 120_000 });

      const dmgApp = path.join(localMountPoint, 'aanya.app');
      if (!fs.existsSync(dmgApp)) {
        try {
          await _execAsync('hdiutil', ['detach', localMountPoint, '-force'], { timeout: 30_000 });
        } catch { /* ignore */ }
        throw new Error('dmg_no_app');
      }

      await _execAsync('ditto', [dmgApp, localStagedApp], { timeout: 240_000 });

      try {
        await _execAsync('hdiutil', ['detach', localMountPoint, '-force'], { timeout: 60_000 });
      } catch (e) {
        note('hdiutil detach: ' + (e && e.message));
      }
      localMountPoint = null;

      // Sanity-check staged Info.plist version BEFORE touching the install.
      let stagedVer = '';
      try {
        stagedVer = String(await _execAsync('plutil', [
          '-extract', 'CFBundleShortVersionString', 'raw',
          '-o', '-',
          path.join(localStagedApp, 'Contents', 'Info.plist'),
        ], { timeout: 15_000 })).trim();
      } catch {
        stagedVer = '';
      }
      if (stagedVer !== manifest.version) {
        note(`staged version mismatch: got ${stagedVer}, want ${manifest.version}`);
        throw new Error('version_mismatch');
      }

      // Strip quarantine on the staged tree (defense in depth). The helper
      // also strips it on the final target after a successful swap. Safe —
      // sha256 was verified against the published manifest before staging.
      try {
        await _execAsync('xattr', ['-dr', 'com.apple.quarantine', localStagedApp], {
          timeout: 30_000,
        });
      } catch { /* ignore */ }

      stagedAppPath = localStagedApp;
      stagingRoot = localStagingRoot;
      backupDir = localBackupDir;
      bundlePathCached = bundlePath;
      localStagingRoot = null; // ownership transferred — don't clean up on success

      setState({
        phase: 'ready',
        message: 'Update ready to install.',
        progress: null,
        error: null,
      });
    } catch (e) {
      note('staging failed: ' + (e && e.message));
      if (localMountPoint) {
        try {
          await _execAsync('hdiutil', ['detach', localMountPoint, '-force'], { timeout: 30_000 });
        } catch { /* ignore */ }
      }
      if (localStagingRoot) {
        try { fs.rmSync(localStagingRoot, { recursive: true, force: true }); } catch { /* ignore */ }
      }
      _clearStagedState();
      // Keep stagedDmgPath — retry can re-stage without re-downloading.
      // A read-only location (the disk image, a translocated copy) is the one
      // failure the user can fix themselves — say how.
      const readOnly = e && e.code === 'EROFS';
      const calm = (e && e.userMessage) || (readOnly ? MOVE_TO_APPLICATIONS_MESSAGE
        : "Couldn't prepare the update. Your current version is unchanged.");
      setState({
        phase: 'failed',
        message: calm,
        error: calm,
        progress: null,
      });
      noteFailure();
    } finally {
      staging = false;
    }
  }

  async function download() {
    if (!isPackaged || !manifest) {
      return statusObject();
    }
    if (downloading || staging || installInProgress) return statusObject();
    // Already fully staged — nothing to do.
    if (phase === 'ready' && stagedAppPath && fs.existsSync(stagedAppPath)) {
      return statusObject();
    }
    if (phase === 'ready' && stagedInstallerPath && fs.existsSync(stagedInstallerPath)) {
      return statusObject();
    }
    downloading = true;

    const version = manifest.version;
    const destName = isMac ? `aanya-desktop-${version}-arm64.dmg`
      : (platform === 'win32' ? `aanya-desktop-${version}-x64-setup.exe` : `aanya-desktop-${version}-x86_64.AppImage`);
    let destPath;
    let verified = false;
    try {
      ensureUpdatesDir();
      destPath = path.join(updatesDir(), destName);
    } catch (e) {
      downloading = false;
      setState({
        phase: 'failed',
        message: "Couldn't save the update.",
        error: "Couldn't save the update.",
        progress: null,
      });
      return statusObject();
    }

    // Reuse an already-downloaded matching file (incl. after a staging failure).
    if (fs.existsSync(destPath)) {
      try {
        const st = fs.statSync(destPath);
        if (st.size === manifest.size_bytes) {
          setState({
            phase: 'verifying',
            message: 'Verifying download…',
            progress: null,
            error: null,
          });
          const check = await verifyChecksum(destPath, manifest.sha256);
          if (check.ok) {
            stagedDmgPath = destPath;
            verified = true;
          } else {
            try { fs.unlinkSync(destPath); } catch { /* ignore */ }
          }
        } else {
          try { fs.unlinkSync(destPath); } catch { /* ignore */ }
        }
      } catch { /* fall through to fresh download */ }
    }

    if (!verified) {
      const attemptOnce = async () => {
        setState({
          phase: 'downloading',
          message: 'Downloading update…',
          error: null,
          progress: { received: 0, total: manifest.size_bytes, percent: 0, bytesPerSec: 0 },
        });
        await _downloadToFile(manifest.url || manifest.dmg_url, destPath, {
          onProgress: (p) => {
            const total = p.total || manifest.size_bytes;
            setState({
              phase: 'downloading',
              progress: {
                received: p.received,
                total,
                percent: total > 0 ? Math.min(100, (p.received / total) * 100) : p.percent,
                bytesPerSec: p.bytesPerSec || 0,
              },
              message: 'Downloading update…',
            });
          },
        });

        setState({
          phase: 'verifying',
          message: 'Verifying download…',
          progress: null,
          error: null,
        });

        let sizeOk = false;
        try {
          sizeOk = fs.statSync(destPath).size === manifest.size_bytes;
        } catch {
          sizeOk = false;
        }
        const sum = await verifyChecksum(destPath, manifest.sha256);
        if (!sizeOk || !sum.ok) {
          try { fs.unlinkSync(destPath); } catch { /* ignore */ }
          throw new Error('verify_failed');
        }
        stagedDmgPath = destPath;
      };

      try {
        try {
          await attemptOnce();
          verified = true;
        } catch (first) {
          note('download attempt 1 failed: ' + (first && first.message));
          try { if (destPath && fs.existsSync(destPath)) fs.unlinkSync(destPath); } catch { /* ignore */ }
          try { if (destPath && fs.existsSync(destPath + '.part')) fs.unlinkSync(destPath + '.part'); } catch { /* ignore */ }
          // One automatic retry, never loop.
          await attemptOnce();
          verified = true;
        }
      } catch (e) {
        note('download failed: ' + (e && e.message));
        try { if (destPath && fs.existsSync(destPath)) fs.unlinkSync(destPath); } catch { /* ignore */ }
        try { if (destPath && fs.existsSync(destPath + '.part')) fs.unlinkSync(destPath + '.part'); } catch { /* ignore */ }
        const calm = e && e.message === 'verify_failed'
          ? "The download didn't look right. Nothing was installed."
          : "Couldn't download the update. We'll try again later.";
        setState({
          phase: 'failed',
          message: calm,
          error: calm,
          progress: null,
        });
        noteFailure();
        verified = false;
      }
    }

    downloading = false;

    // Staging is the heavy work — async, non-blocking for the UI. Stays on
    // phase `verifying` until the staged .app is ready (or fails calmly).
    // Linux/Windows have nothing to stage: the verified file IS the installer.
    if (verified) {
      if (isMac) await stageVerifiedDmg();
      else {
        stagedInstallerPath = stagedDmgPath;
        setState({ phase: 'ready', message: `Version ${manifest.version} is ready. Restart to install it.`, error: null, progress: null });
      }
    }
    return statusObject();
  }

  /**
   * Linux: replace the running AppImage in place (write beside it, chmod,
   * rename over — the mounted old file stays valid until we exit), then start
   * the new one detached. Windows: run the NSIS installer silently; it
   * relaunches the app itself (--force-run). The caller quits afterwards.
   */
  function _installFile({ relaunch }) {
    if (!stagedInstallerPath || !fs.existsSync(stagedInstallerPath)) return { ok: false, reason: 'not_ready' };
    try {
      if (platform === 'win32') {
        const child = spawnImpl(stagedInstallerPath, ['/S', ...(relaunch ? ['--force-run'] : [])], { detached: true, stdio: 'ignore', windowsHide: true });
        if (child && typeof child.unref === 'function') child.unref();
        return { ok: true };
      }
      if (!appImagePath || !fs.existsSync(appImagePath)) {
        note('install: not running from an AppImage; cannot self-replace');
        return { ok: false, reason: 'not_appimage' };
      }
      const tmp = `${appImagePath}.new`;
      fs.copyFileSync(stagedInstallerPath, tmp);
      fs.chmodSync(tmp, 0o755);
      fs.renameSync(tmp, appImagePath);
      try { fs.unlinkSync(stagedInstallerPath); } catch { /* ignore */ }
      if (relaunch) {
        // The AppImage runtime sets APPIMAGE/APPDIR/OWD for the running app;
        // a fresh launch must not inherit them.
        const env = { ...process.env };
        for (const k of ['APPIMAGE', 'APPDIR', 'OWD', 'ARGV0']) delete env[k];
        const child = spawnImpl(appImagePath, [], { detached: true, stdio: 'ignore', env });
        if (child && typeof child.unref === 'function') child.unref();
      }
      return { ok: true };
    } catch (e) {
      note('install file failed: ' + (e && e.message));
      return { ok: false, reason: 'install_failed' };
    }
  }

  /**
   * Fast apply: staged .app already exists. Write helper + spawn detached.
   * No hdiutil, no ditto, no slow work — must not hang quit or the UI.
   */
  function _prepareSwap({ relaunch }) {
    // Deliberately NOT gated on `phase === 'ready'`: install() flips the
    // phase to 'installing' before calling us, so such a guard made every
    // install self-reject (found by end-to-end test, fixed). Readiness is
    // the caller's precondition; the real requirement is a staged .app.
    if (!stagedAppPath || !stagingRoot || !backupDir || !bundlePathCached) {
      return { ok: false, reason: 'not_ready' };
    }
    if (!fs.existsSync(stagedAppPath)) {
      return { ok: false, reason: 'not_ready' };
    }

    const stamp = String(now());
    const helperPath = path.join(updatesDir(), `apply-${stamp}.sh`);
    const logFile = path.join(updatesDir(), 'apply.log');

    try {
      ensureUpdatesDir();
      fs.writeFileSync(helperPath, _helperScriptBody(), { mode: 0o755 });
      try { fs.chmodSync(helperPath, 0o755); } catch { /* ignore */ }

      const relaunchFlag = relaunch ? '1' : '0';
      const args = [
        helperPath,
        String(selfPid),
        bundlePathCached,
        stagedAppPath,
        backupDir,
        relaunchFlag,
        stagingRoot,
        logFile,
      ];
      const child = spawnImpl('/bin/sh', args, {
        detached: true,
        stdio: 'ignore',
        env: process.env,
      });
      if (child && typeof child.unref === 'function') child.unref();

      return { ok: true };
    } catch (e) {
      note('prepareSwap failed: ' + (e && e.message));
      return { ok: false, reason: 'prepare_failed' };
    }
  }

  function install({ relaunch = true } = {}) {
    if (!isPackaged) {
      return { ok: false, reason: 'disabled' };
    }
    const staged = isMac ? stagedAppPath : stagedInstallerPath;
    if (phase !== 'ready' || !staged || !fs.existsSync(staged)) {
      return { ok: false, reason: 'not_ready' };
    }
    if (installInProgress) {
      return { ok: false, reason: 'busy' };
    }
    installInProgress = true;
    setState({
      phase: 'installing',
      message: 'Restarting to finish the update…',
      error: null,
      progress: null,
    });
    try {
      const result = isMac ? _prepareSwap({ relaunch: !!relaunch }) : _installFile({ relaunch: !!relaunch });
      if (!result.ok) {
        installInProgress = false;
        const calm = result.reason === 'not_appimage'
          ? `The update was downloaded to ${stagedInstallerPath}. aanya isn't running from an AppImage, so open that file to use the new version.`
          : "Couldn't prepare the update. Your current version is unchanged.";
        setState({
          phase: 'failed',
          message: calm,
          error: calm,
        });
        return result;
      }
      return { ok: true };
    } catch (e) {
      installInProgress = false;
      note('install error: ' + (e && e.message));
      const calm = "Couldn't prepare the update. Your current version is unchanged.";
      setState({ phase: 'failed', message: calm, error: calm });
      return { ok: false, reason: 'error' };
    }
  }

  function applyOnQuit() {
    try {
      if (!isPackaged) return false;
      if (!isMac) return false; // Linux/Windows install only when asked (Restart & install)
      if (phase !== 'ready') return false;
      if (installInProgress) return false;
      if (!stagedAppPath || !manifest) return false;
      if (!fs.existsSync(stagedAppPath)) return false;
      installInProgress = true;
      const result = _prepareSwap({ relaunch: false });
      if (!result.ok) {
        installInProgress = false;
        return false;
      }
      phase = 'installing';
      return true;
    } catch (e) {
      note('applyOnQuit: ' + (e && e.message));
      return false;
    }
  }

  function start() {
    if (!isPackaged) return;
    stop();
    startTimer = setTimeout(() => {
      startTimer = null;
      check({ manual: false }).catch(() => {});
    }, INITIAL_CHECK_DELAY_MS);
    started = true;
    scheduleNext();
  }

  function stop() {
    started = false;
    if (startTimer) { clearTimeout(startTimer); startTimer = null; }
    if (loopTimer) { timers.clearTimeout(loopTimer); loopTimer = null; }
  }

  /**
   * The user is (probably) looking at the app right now — window focused,
   * Mac woke from sleep, screen unlocked. Run a quiet check, but at most once
   * per ACTIVE_CHECK_MIN_GAP_MS so focus flapping can't hammer the feed.
   * check() keeps its own guards (not packaged, already checking, update
   * already found / downloading / ready). Never throws; never installs.
   */
  function notifyActive() {
    try {
      if (!isPackaged) return;
      if (lastCheckStartedAt && now() - lastCheckStartedAt < ACTIVE_CHECK_MIN_GAP_MS) return;
      check({ manual: false }).catch(() => {});
    } catch { /* best-effort */ }
  }

  function getState() {
    return statusObject();
  }

  function onStatus(cb) {
    if (typeof cb !== 'function') return () => {};
    listeners.add(cb);
    return () => listeners.delete(cb);
  }

  return {
    getState,
    check,
    download,
    install,
    applyOnQuit,
    start,
    stop,
    notifyActive,
    onStatus,
    // Exported for tests / introspection — not used by renderer.
    _internal: {
      getManifest: () => manifest,
      getStagedDmgPath: () => stagedDmgPath,
      getStagedInstallerPath: () => stagedInstallerPath,
      getStagedAppPath: () => stagedAppPath,
      getLastError: () => lastError,
      getFailureCount: () => failures,
      forceReady: (opts) => {
        // TEST SEAM — drives the updater to the post-staging 'ready' state
        // without a real DMG so the apply/swap path is testable off-device.
        const o = opts || {};
        if (o.manifest) manifest = o.manifest;
        stagedAppPath = o.stagedAppPath || null;
        stagingRoot = o.stagingRoot || null;
        backupDir = o.backupDir || null;
        bundlePathCached = o.bundlePath || null;
        if (o.pid) selfPid = o.pid;
        installInProgress = false;
        phase = 'ready';
        return statusObject();
      },
    },
  };
}

module.exports = {
  parseVersion,
  compareVersions,
  isUpgrade,
  validateManifest,
  feedUrlFor,
  PLATFORM_FEEDS,
  resolveBundlePath,
  verifyChecksum,
  formatBytes,
  computeCheckDelay,
  createUpdater,
  installLocationProblem,
  MOVE_TO_APPLICATIONS_MESSAGE,
  CHECK_INTERVAL_MS,
  MAX_BACKOFF_MS,
  ACTIVE_CHECK_MIN_GAP_MS,
  // test seam
  _downloadToFile,
  _helperScriptBody,
};
