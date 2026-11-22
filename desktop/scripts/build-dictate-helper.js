#!/usr/bin/env node
'use strict';

/**
 * Build the macOS dictation helper (native/dictate) into
 * resources/dictate/aanya_dictate so the DMG ships it.
 *
 * It needs the macOS 26 SDK. When the default toolchain is older, any
 * installed Xcode 26 is tried. A build that cannot be made is NOT a release
 * failure: the folder is still created (electron-builder copies it), and an
 * app without the helper transcribes through the server instead.
 */

const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const OUT_DIR = path.join(__dirname, '..', 'resources', 'dictate');
const OUT = path.join(OUT_DIR, 'aanya_dictate');
const SCRIPT = path.join(__dirname, '..', 'native', 'dictate', 'build.sh');

fs.mkdirSync(OUT_DIR, { recursive: true });
if (process.platform !== 'darwin') {
  console.log('dictate helper: not macOS, skipped');
  process.exit(0);
}

function attempt(developerDir) {
  const env = { ...process.env };
  if (developerDir) env.DEVELOPER_DIR = developerDir;
  const r = spawnSync('sh', [SCRIPT, OUT], { env, encoding: 'utf8' });
  if (r.status === 0 && fs.existsSync(OUT)) return true;
  const tail = `${r.stdout || ''}${r.stderr || ''}`.trim().split('\n').slice(-3).join(' | ');
  console.log(`dictate helper: build failed${developerDir ? ` with ${developerDir}` : ''}: ${tail}`);
  return false;
}

let ok = attempt('');
if (!ok) {
  let xcodes = [];
  try {
    xcodes = fs.readdirSync('/Applications')
      .filter((n) => /^Xcode[_-]?26.*\.app$/.test(n))
      .sort()
      .reverse();
  } catch { /* ignore */ }
  for (const x of xcodes) {
    ok = attempt(`/Applications/${x}/Contents/Developer`);
    if (ok) break;
  }
}
if (!ok) {
  try { fs.rmSync(OUT, { force: true }); } catch { /* ignore */ }
  fs.writeFileSync(path.join(OUT_DIR, 'README.txt'),
    'The dictation helper could not be built for this release (needs the macOS 26 SDK).\n'
    + 'Dictation uses the server for transcription.\n');
  console.log('dictate helper: NOT built; this build transcribes dictation through the server');
} else {
  try { fs.rmSync(path.join(OUT_DIR, 'README.txt'), { force: true }); } catch { /* ignore */ }
  console.log(`dictate helper: built ${OUT}`);
}
