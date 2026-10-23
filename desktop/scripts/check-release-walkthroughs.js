#!/usr/bin/env node
'use strict';

/**
 * The release-path check: cutting a release means deciding, on purpose,
 * whether it gets a walkthrough.
 *
 * Fails when:
 *   1. lib/walkthroughs.json is out of date with website/data/release-notes.json
 *      (fix: `npm run build:walkthroughs`);
 *   2. a release from `walkthroughsFrom` onwards that is user-visible
 *      (kind: feature | improvement) neither has a walkthrough nor says
 *      `"walkthrough": "none"` — i.e. nobody made the decision;
 *   3. a walkthrough step points at a selector that does not exist in the
 *      renderer markup (a step that would silently spotlight nothing).
 *
 * Run: node desktop/scripts/check-release-walkthroughs.js
 *      npm --prefix desktop run check:release
 * Wired into .github/workflows/desktop-release.yml before the build.
 */

const fs = require('fs');
const path = require('path');

const DESKTOP_DIR = path.join(__dirname, '..');
const REPO_ROOT = path.join(DESKTOP_DIR, '..');
const NOTES_PATH = path.join(REPO_ROOT, 'website', 'data', 'release-notes.json');
const BUNDLE_PATH = path.join(DESKTOP_DIR, 'lib', 'walkthroughs.json');
const INDEX_HTML = path.join(DESKTOP_DIR, 'renderer', 'index.html');

const { build } = require('./build-walkthroughs');

const failures = [];
const notes = [];

function fail(msg) {
  failures.push(msg);
}

function compareVersionsAsc(a, b) {
  const pa = String(a).split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b).split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d !== 0) return d;
  }
  return 0;
}

function main() {
  if (!fs.existsSync(NOTES_PATH)) {
    fail(`missing ${NOTES_PATH}`);
    return;
  }
  if (!fs.existsSync(BUNDLE_PATH)) {
    fail('missing desktop/lib/walkthroughs.json — run `npm run build:walkthroughs`');
    return;
  }

  const raw = JSON.parse(fs.readFileSync(NOTES_PATH, 'utf8'));
  const versions = (raw && raw.versions) || {};
  const from = typeof raw.walkthroughsFrom === 'string' ? raw.walkthroughsFrom : null;

  // 1. bundled data must match the notes
  const { data, errors } = build();
  if (errors.length) {
    for (const e of errors) fail(`walkthrough data: ${e}`);
    return;
  }
  // Compare line-ending-agnostically: a Windows checkout (git autocrlf) hands
  // back the committed file with \r\n, while the regenerated string is \n —
  // the bytes differed on the Windows CI runner while the CONTENT was current,
  // and the macOS runner passed the same check on the same commit.
  const committed = fs.readFileSync(BUNDLE_PATH, 'utf8').replace(/\r\n/g, '\n');
  if (committed !== `${JSON.stringify(data, null, 2)}\n`) {
    fail('desktop/lib/walkthroughs.json is out of date with website/data/release-notes.json — run `npm run build:walkthroughs`');
  }

  // 2. every user-visible release at/after walkthroughsFrom must have decided
  if (!from) {
    fail('website/data/release-notes.json is missing "walkthroughsFrom"');
  } else {
    for (const version of Object.keys(versions)) {
      const entry = versions[version] || {};
      if (compareVersionsAsc(version, from) < 0) continue;
      const wt = entry.walkthrough;
      const decided = typeof wt === 'object' && wt !== null ? 'has' : wt === 'none' ? 'declined' : 'undecided';
      const userVisible = entry.kind === 'feature' || entry.kind === 'improvement';
      if (userVisible && decided === 'undecided') {
        fail(`${version} (${entry.kind}) has no walkthrough and does not say "walkthrough": "none" — decide one way or the other`);
      }
      if (!userVisible && decided === 'has') {
        notes.push(`${version} (${entry.kind}) ships a walkthrough — fine, but a maintenance build normally would not need one`);
      }
      if (decided === 'has') notes.push(`${version}: walkthrough with ${(wt.steps || []).length} steps`);
      if (decided === 'declined') notes.push(`${version}: walkthrough explicitly declined`);
    }
  }

  // 3. every step target must exist in the renderer markup, or be created by
  //    one of the renderer's own scripts (the Monitors, Connectors and Teach
  //    aanya sidebar entries are built by monitors.js / connectors.js /
  //    learn.js, not written into index.html).
  const html = fs.existsSync(INDEX_HTML) ? fs.readFileSync(INDEX_HTML, 'utf8') : '';
  if (!html) fail(`missing ${INDEX_HTML}`);
  const rendererDir = path.dirname(INDEX_HTML);
  const scripts = fs.readdirSync(rendererDir)
    .filter((f) => f.endsWith('.js'))
    .map((f) => fs.readFileSync(path.join(rendererDir, f), 'utf8'))
    .join('\n');
  const esc = (v) => v.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  for (const [version, tour] of Object.entries(data.versions)) {
    for (const step of tour.steps) {
      if (!step.target) continue;
      const name = esc(step.target.slice(1));
      const found = step.target.startsWith('#')
        ? new RegExp(`id="${name}"`).test(html)
          || new RegExp(`\\.id\\s*=\\s*['"]${name}['"]`).test(scripts)
        : new RegExp(`class="[^"]*\\b${name}\\b`).test(html)
          || new RegExp(`className\\s*=\\s*['"][^'"]*\\b${name}\\b`).test(scripts);
      if (!found) fail(`${version} step "${step.id}": target ${step.target} is not in renderer/index.html or created by a renderer script`);
    }
  }

  console.log('release walkthrough check');
  for (const n of notes) console.log(`  · ${n}`);
  if (failures.length) {
    console.error('\nFAILED:');
    for (const f of failures) console.error(`  ✗ ${f}`);
    process.exit(1);
  }
  console.log('  ✓ bundled walkthroughs match the release notes; every user-visible release has decided');
}

main();
