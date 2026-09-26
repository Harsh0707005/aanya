#!/usr/bin/env node
'use strict';

/**
 * Unit tests for voiceNotch persistence in desktop/lib/settings.js.
 * Run: node desktop/scripts/test-notch-settings.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const settingsLib = require('../lib/settings');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function tmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-notch-settings-'));
}

function testDefault() {
  assert.strictEqual(settingsLib.DEFAULTS.voiceNotch, false);
  pass('DEFAULTS.voiceNotch === false');
}

function testRoundTrip() {
  const dir = tmpDir();
  try {
    let s = settingsLib.load(dir);
    assert.strictEqual(s.voiceNotch, false, 'fresh load defaults to false');

    s.voiceNotch = true;
    s.token = 'secret-token-value';
    settingsLib.save(dir, s);

    const loaded = settingsLib.load(dir);
    assert.strictEqual(loaded.voiceNotch, true);
    assert.strictEqual(loaded.token, 'secret-token-value');

    loaded.voiceNotch = false;
    settingsLib.save(dir, loaded);
    const again = settingsLib.load(dir);
    assert.strictEqual(again.voiceNotch, false);
    pass('load/save round-trips voiceNotch true and false');
  } finally {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
  }
}

function testMaskNeverLeaksToken() {
  const masked = settingsLib.maskForRenderer({
    ...settingsLib.DEFAULTS,
    voiceNotch: true,
    token: 'abcd1234secret',
  });
  assert.strictEqual(masked.voiceNotch, true);
  assert.strictEqual(masked.token, undefined);
  assert.ok(!Object.prototype.hasOwnProperty.call(masked, 'token'));
  assert.strictEqual(masked.tokenSet, true);
  assert.strictEqual(masked.tokenHint, 'cret');
  const json = JSON.stringify(masked);
  assert.ok(!json.includes('abcd1234secret'), 'raw token must not appear in masked JSON');
  pass('maskForRenderer never leaks token; voiceNotch survives');
}

testDefault();
testRoundTrip();
testMaskNeverLeaksToken();
console.log(`\n${passed} passed`);
