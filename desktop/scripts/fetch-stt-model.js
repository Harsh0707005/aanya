#!/usr/bin/env node
'use strict';

/**
 * Fetch the on-device speech model (Moonshine base, 8-bit) into
 * resources/stt/, where electron-builder picks it up for Windows and Linux
 * builds and where a dev run looks for it (lib/stt-moonshine.js).
 *
 * The files come from a pinned revision and are checked against pinned
 * sha256 sums, so a build never ships a model that was not the one tested.
 * Already-correct files are left alone, so this is cheap to re-run.
 *
 *   node scripts/fetch-stt-model.js
 */

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const REV = 'b1e9b6aae3c3c7298f10c3798393fdf38e8fbbad';
const BASE = `https://huggingface.co/onnx-community/moonshine-base-ONNX/resolve/${REV}`;
const FILES = [
  { from: 'config.json', to: 'config.json', sha256: 'fab7241d1e9fc6c2370c4c6dfb5da79bb54d67ed9ab6b507ac51d29d2abe01d1' },
  { from: 'tokenizer.json', to: 'tokenizer.json', sha256: '7b913404bdd039af4756783218af4440bc07fb7d6d8258d677e34f95b3ec416f' },
  { from: 'onnx/encoder_model_quantized.onnx', to: 'encoder.onnx', sha256: '1dd9ab0a7f987113d30affcba5a068d11c8f90fa0223caa3e491ade431ad9751' },
  { from: 'onnx/decoder_model_merged_quantized.onnx', to: 'decoder.onnx', sha256: 'cc9f3cd6698a369c6008b41aa60aa3fb3322e7f03c9bdf19d8e6b7200afca4f3' },
];
const OUT = path.join(__dirname, '..', 'resources', 'stt');

function sha256(file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

async function fetchOne(f) {
  const dest = path.join(OUT, f.to);
  if (fs.existsSync(dest) && sha256(dest) === f.sha256) {
    console.log(`  ok       ${f.to}`);
    return;
  }
  let lastErr;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const res = await fetch(`${BASE}/${f.from}`, { redirect: 'follow' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const buf = Buffer.from(await res.arrayBuffer());
      const got = crypto.createHash('sha256').update(buf).digest('hex');
      if (got !== f.sha256) throw new Error(`sha256 mismatch for ${f.from}: ${got}`);
      fs.writeFileSync(`${dest}.part`, buf);
      fs.renameSync(`${dest}.part`, dest);
      console.log(`  fetched  ${f.to} (${(buf.length / 1e6).toFixed(1)} MB)`);
      return;
    } catch (err) {
      lastErr = err;
      console.log(`  retry ${attempt}/3 for ${f.to}: ${err.message}`);
    }
  }
  throw lastErr;
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  console.log(`speech model -> ${OUT}`);
  for (const f of FILES) await fetchOne(f);
})().catch((err) => {
  console.error(`fetch-stt-model failed: ${err.message}`);
  process.exit(1);
});
