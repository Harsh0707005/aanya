#!/usr/bin/env node
'use strict';

/**
 * Bundles the per-version walkthroughs into the desktop app at build time.
 *
 * Source of truth: website/data/release-notes.json — the same file that
 * carries the website's per-version changelog. A version's tour lives in its
 * own entry as `walkthrough: { title, steps: [...] }`, so the version, the
 * release notes and the walkthrough cannot drift apart. A version that
 * deliberately gets no tour says `"walkthrough": "none"`.
 *
 * Output: desktop/lib/walkthroughs.json, required by desktop/main.js and
 * handed to the renderer over IPC. Bundled with the app (electron-builder
 * includes lib/**), never fetched from a server.
 *
 * Run: npm run build:walkthroughs  (also runs automatically before
 * `npm start` and `npm run build:mac` via the pre* hooks in package.json)
 *      node scripts/build-walkthroughs.js --strict   # fail if the notes file is missing
 */

const fs = require('fs');
const path = require('path');

const DESKTOP_DIR = path.join(__dirname, '..');
const REPO_ROOT = path.join(DESKTOP_DIR, '..');
const NOTES_PATH = path.join(REPO_ROOT, 'website', 'data', 'release-notes.json');
const OUT_PATH = path.join(DESKTOP_DIR, 'lib', 'walkthroughs.json');

// The only demonstrations the renderer knows how to stage. A step may name one
// of these; anything else is a typo that would silently do nothing.
const DEMOS = ['attachments'];
const PLACEMENTS = ['auto', 'center'];
const MAX_STEPS = 12;

function compareVersionsDesc(a, b) {
  const pa = String(a).split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b).split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const d = (pb[i] || 0) - (pa[i] || 0);
    if (d !== 0) return d;
  }
  return 0;
}

function validateStep(version, step, i, errors) {
  const where = `${version} step ${i + 1}`;
  if (!step || typeof step !== 'object') {
    errors.push(`${where}: not an object`);
    return null;
  }
  for (const field of ['id', 'title', 'body']) {
    if (typeof step[field] !== 'string' || !step[field].trim()) {
      errors.push(`${where}: missing ${field}`);
    }
  }
  const out = {
    id: String(step.id || '').trim(),
    title: String(step.title || '').trim(),
    body: String(step.body || '').trim(),
    target: null,
    placement: 'auto',
    demo: null,
  };
  if (step.target !== undefined && step.target !== null && step.target !== '') {
    const t = String(step.target).trim();
    if (!(t.startsWith('#') || t.startsWith('.'))) {
      errors.push(`${where}: target must be a css id/class selector, got "${t}"`);
    }
    out.target = t;
  }
  if (step.placement !== undefined && step.placement !== null) {
    const p = String(step.placement).trim();
    if (!PLACEMENTS.includes(p)) errors.push(`${where}: placement must be one of ${PLACEMENTS.join(', ')}`);
    out.placement = PLACEMENTS.includes(p) ? p : 'auto';
  }
  if (!out.target) out.placement = 'center';
  if (step.demo !== undefined && step.demo !== null && step.demo !== '') {
    const d = String(step.demo).trim();
    if (!DEMOS.includes(d)) errors.push(`${where}: unknown demo "${d}" (known: ${DEMOS.join(', ')})`);
    out.demo = DEMOS.includes(d) ? d : null;
  }
  return out;
}

function build() {
  const raw = JSON.parse(fs.readFileSync(NOTES_PATH, 'utf8'));
  const versions = (raw && raw.versions) || {};
  const errors = [];
  const out = {};
  let count = 0;

  for (const version of Object.keys(versions).sort(compareVersionsDesc)) {
    const entry = versions[version] || {};
    const wt = entry.walkthrough;
    if (wt === undefined || wt === null || wt === 'none') continue;
    if (typeof wt !== 'object' || Array.isArray(wt)) {
      errors.push(`${version}: walkthrough must be an object or "none"`);
      continue;
    }
    const steps = Array.isArray(wt.steps) ? wt.steps : null;
    if (!steps || steps.length === 0) {
      errors.push(`${version}: walkthrough has no steps`);
      continue;
    }
    if (steps.length > MAX_STEPS) {
      errors.push(`${version}: ${steps.length} steps — a first-run tour should stay at ${MAX_STEPS} or fewer`);
    }
    const clean = [];
    const seenIds = new Set();
    steps.forEach((s, i) => {
      const step = validateStep(version, s, i, errors);
      if (!step) return;
      if (seenIds.has(step.id)) errors.push(`${version}: duplicate step id "${step.id}"`);
      seenIds.add(step.id);
      clean.push(step);
    });
    out[version] = {
      title: typeof wt.title === 'string' && wt.title.trim() ? wt.title.trim() : `what's new in ${version}`,
      steps: clean,
    };
    count += 1;
  }

  const data = {
    schema: 1,
    generatedFrom: 'website/data/release-notes.json',
    versions: out,
  };
  return { data, count, errors };
}

function main() {
  const strict = process.argv.includes('--strict');

  if (!fs.existsSync(NOTES_PATH)) {
    // A checkout without the website tree still builds — it just ships no
    // walkthroughs, and every version degrades to "nothing to show" (which the
    // app already handles). --strict makes that a hard error instead.
    if (strict) {
      console.error(`build-walkthroughs: missing ${NOTES_PATH}`);
      process.exit(1);
    }
    console.warn(`build-walkthroughs: ${NOTES_PATH} not found — keeping the existing lib/walkthroughs.json`);
    process.exit(0);
  }

  let result;
  try {
    result = build();
  } catch (err) {
    console.error(`build-walkthroughs: could not read release notes — ${err && err.message}`);
    process.exit(1);
  }

  if (result.errors.length) {
    console.error('build-walkthroughs: invalid walkthrough data');
    for (const e of result.errors) console.error(`  - ${e}`);
    process.exit(1);
  }

  const body = `${JSON.stringify(result.data, null, 2)}\n`;
  const existing = fs.existsSync(OUT_PATH) ? fs.readFileSync(OUT_PATH, 'utf8') : null;
  if (existing !== body) {
    fs.writeFileSync(OUT_PATH, body);
    console.log(`build-walkthroughs: wrote lib/walkthroughs.json (${result.count} version${result.count === 1 ? '' : 's'})`);
  } else {
    console.log(`build-walkthroughs: lib/walkthroughs.json already up to date (${result.count} version${result.count === 1 ? '' : 's'})`);
  }
}

if (require.main === module) main();

module.exports = { build, buildVersionList: () => build().data, DESKTOP_DIR, NOTES_PATH, OUT_PATH, DEMOS };
