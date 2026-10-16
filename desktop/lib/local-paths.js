/**
 * File paths named in a chat reply, found on this computer.
 *
 * aanya often writes where she put something ("out/v3.mp4",
 * "~/Desktop/Projects/demo/out"). The chat marks text that looks like a path
 * and asks main whether it exists here; only paths that exist become
 * clickable, and a click shows the item in Finder / Explorer / the file
 * manager.
 *
 * Resolution, in order:
 *   absolute or ~ path        → used as is
 *   relative path             → tried under each hint folder (the folders of
 *                               other paths in the same message, and their
 *                               parents), then under the usual places
 *                               (home, Desktop, Documents, Downloads and the
 *                               folders one and two levels inside them)
 * Several matches: the most recently changed wins.
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');

const MAX_PATH_LEN = 1024;
const SCAN_TTL_MS = 60 * 1000;
const SCAN_CAP = 4000;
// Folder-like bundles: opening one would launch it, so they are only ever
// shown in their parent folder.
const BUNDLE_RE = /\.(app|pkg|mpkg|bundle|framework|plugin|kext|prefPane|appex|xpc)$/i;
const SKIP_DIRS = new Set(['node_modules', '.git', 'Library', '.Trash', 'venv', '.venv', '__pycache__']);

function expandHome(p, home = os.homedir()) {
  if (p === '~') return home;
  if (p.startsWith('~/') || p.startsWith('~\\')) return path.join(home, p.slice(2));
  return p;
}

function isAbsoluteLike(p) {
  return path.isAbsolute(p) || /^[A-Za-z]:[\\/]/.test(p) || p.startsWith('~');
}

function clean(p) {
  let s = String(p == null ? '' : p).trim();
  s = s.replace(/^["'`]+|["'`]+$/g, '');
  // Trailing sentence punctuation is not part of the path.
  s = s.replace(/[.,;:!?)\]]+$/, '');
  return s;
}

function statSafe(p) {
  try { return fs.statSync(p); } catch { return null; }
}

let scanCache = { at: 0, home: '', dirs: [] };

/** The usual places a relative path might live under (cached for a minute). */
function searchRoots(home = os.homedir()) {
  const now = Date.now();
  if (scanCache.home === home && now - scanCache.at < SCAN_TTL_MS) return scanCache.dirs;
  const tops = [home, ...['Desktop', 'Documents', 'Downloads', 'Projects', 'Movies', 'Pictures'].map((d) => path.join(home, d))]
    .filter((d) => { const st = statSafe(d); return st && st.isDirectory(); });
  const dirs = [...tops];
  const seen = new Set(dirs);
  const add = (d) => { if (!seen.has(d) && dirs.length < SCAN_CAP) { seen.add(d); dirs.push(d); } };
  for (const top of tops.slice(1)) {
    let level1 = [];
    try {
      level1 = fs.readdirSync(top, { withFileTypes: true })
        .filter((e) => e.isDirectory() && !e.name.startsWith('.') && !SKIP_DIRS.has(e.name))
        .map((e) => path.join(top, e.name));
    } catch { /* unreadable */ }
    for (const d1 of level1) {
      add(d1);
      try {
        for (const e of fs.readdirSync(d1, { withFileTypes: true })) {
          if (e.isDirectory() && !e.name.startsWith('.') && !SKIP_DIRS.has(e.name)) add(path.join(d1, e.name));
        }
      } catch { /* unreadable */ }
    }
  }
  scanCache = { at: now, home, dirs };
  return dirs;
}

/** Hint folders from paths already found: each one's folder and up to 4 parents. */
function hintDirsFrom(found, home = os.homedir()) {
  const out = [];
  for (const f of found) {
    if (!f) continue;
    const st = statSafe(f);
    let d = st && st.isDirectory() ? f : path.dirname(f);
    for (let i = 0; i < 5 && d && d !== path.dirname(d); i++) {
      if (d === home || d.length < home.length) break;
      if (!out.includes(d)) out.push(d);
      d = path.dirname(d);
    }
  }
  return out;
}

/** One path → an existing absolute path on this computer, or null. */
function resolveOne(raw, { hints = [], home = os.homedir(), roots } = {}) {
  const p = clean(raw);
  if (!p || p.length > MAX_PATH_LEN || p.includes('\u0000') || /^[a-z]+:\/\//i.test(p)) return null;
  if (isAbsoluteLike(p)) {
    const abs = path.resolve(expandHome(p, home));
    return statSafe(abs) ? abs : null;
  }
  const rel = p.replace(/^\.[\\/]/, '');
  if (!rel || rel.startsWith('..')) return null;
  for (const h of hints) {
    const cand = path.join(h, rel);
    if (statSafe(cand)) return cand;
  }
  let best = null;
  let bestTime = -1;
  for (const r of roots || searchRoots(home)) {
    const cand = path.join(r, rel);
    const st = statSafe(cand);
    if (st && st.mtimeMs > bestTime) { best = cand; bestTime = st.mtimeMs; }
  }
  return best;
}

/**
 * Resolve every path of one message. Absolute ones first; their folders then
 * help find the relative ones ("out/stills" next to ".../demo/out/v3.mp4").
 * Returns { [raw]: absolutePath | null }.
 */
function resolveMany(list, { home = os.homedir(), roots } = {}) {
  const items = [...new Set((list || []).map((x) => String(x || '')).filter(Boolean))].slice(0, 100);
  const out = {};
  for (const raw of items) out[raw] = isAbsoluteLike(clean(raw)) ? resolveOne(raw, { home, roots }) : null;
  const found = () => Object.values(out).filter(Boolean);
  // Relative paths: next to what's already found first, then the usual
  // places — longest first, so "demo/out/v3.mp4" anchors "out/stills".
  const pending = items.filter((r) => !out[r]).sort((a, b) => b.length - a.length);
  for (const raw of pending) out[raw] = resolveOne(raw, { hints: hintDirsFrom(found(), home), home, roots: [] });
  for (const raw of pending) {
    if (out[raw]) continue;
    out[raw] = resolveOne(raw, { hints: hintDirsFrom(found(), home), home, roots });
  }
  return out;
}

/** What a click does: a folder opens, anything else is shown in its folder. */
function revealAction(absPath) {
  const st = statSafe(absPath);
  if (!st) return null;
  if (st.isDirectory() && !BUNDLE_RE.test(absPath)) return 'open';
  return 'show';
}

module.exports = { resolveOne, resolveMany, revealAction, hintDirsFrom, searchRoots, _clean: clean };
