// Hermetic Node checks for PWA attachment upload FormData construction.
// No browser, no network.
//
// Covers the drag-drop / paperclip regression where POST /upload must send
// a multipart field named exactly `file` (FastAPI: UploadFile = File(...)).
// A missing/misnamed field is what surfaces as HTTP 422 "body.file: Field
// required". Also covers humanized upload error text so raw validation
// strings never reach the chat UI.
'use strict';

const path = require('path');
const fs = require('fs');

const APP_PATH = path.join(__dirname, '../../client/app.js');
const SW_PATH = path.join(__dirname, '../../client/sw.js');

const md = require(APP_PATH);
const ui = md.AanyaPwaUI;
const src = fs.readFileSync(APP_PATH, 'utf8');
const sw = fs.readFileSync(SW_PATH, 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

console.log('# AanyaPwaUI upload helpers exported');
check(typeof ui.buildUploadFormData === 'function', 'buildUploadFormData exported');
check(typeof ui.pinDroppedFile === 'function', 'pinDroppedFile exported');
check(typeof ui.humanizeUploadError === 'function', 'humanizeUploadError exported');

console.log('# FormData field name is exactly "file"');
{
  const bytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]); // PNG magic
  const file = new File([bytes], 'drop-shot.png', { type: 'image/png' });
  const form = ui.buildUploadFormData(file);
  const keys = [...form.keys()];
  check(keys.length === 1, 'FormData has exactly one entry');
  check(keys[0] === 'file', 'multipart field name is exactly "file"');
  check(!keys.includes('files'), 'does not use plural "files"');
  check(!keys.includes('attachment'), 'does not use "attachment"');
  check(!keys.includes('upload'), 'does not use "upload" as field name');
  const part = form.get('file');
  check(part != null, 'form.get("file") is present');
  check(typeof Blob !== 'undefined' && part instanceof Blob, 'file part is a Blob/File');
  check(part.size === bytes.length, 'file part carries the original bytes');
  // Filename must land on the part (Content-Disposition) so FastAPI treats
  // it as UploadFile, not a plain form string.
  check(
    typeof part.name === 'string' ? part.name === 'drop-shot.png' : part.size === bytes.length,
    'filename preserved on the File part (Blob fallback still has bytes)',
  );
}

console.log('# Blob without .name still appends as field "file"');
{
  const blob = new Blob(['hello'], { type: 'text/plain' });
  const form = ui.buildUploadFormData(blob);
  check([...form.keys()][0] === 'file', 'Blob upload still uses field name "file"');
  const part = form.get('file');
  check(part != null && part.size === 5, 'Blob part is present with content');
}

console.log('# empty/missing file does not invent a wrong field');
{
  const form = ui.buildUploadFormData(null);
  check([...form.keys()].length === 0, 'null file -> empty FormData (no bogus fields)');
}

console.log('# pinDroppedFile produces a stable File/Blob with same size');
{
  const original = new File([Buffer.from('abcdef')], 'x.bin', { type: 'application/octet-stream' });
  const pinned = ui.pinDroppedFile(original);
  check(!!pinned, 'pinDroppedFile returns a value');
  check(pinned.size === original.size, 'pinned size matches');
  check(
    (pinned.name || 'upload') === 'x.bin' || pinned instanceof Blob,
    'pinned keeps name or is a Blob usable with FormData 3rd-arg filename',
  );
  const form = ui.buildUploadFormData(pinned);
  check([...form.keys()][0] === 'file', 'pinned file still uploads under "file"');
}

console.log('# humanizeUploadError never returns raw validation text');
{
  const img = new File([Buffer.from('x')], 'a.png', { type: 'image/png' });
  const txt = new File([Buffer.from('x')], 'a.txt', { type: 'text/plain' });
  check(
    ui.humanizeUploadError('body.file: Field required', img) === 'Image upload failed',
    'body.file: Field required -> Image upload failed',
  );
  check(
    ui.humanizeUploadError('body: field required', img) === 'Image upload failed',
    'body: field required -> Image upload failed',
  );
  check(
    ui.humanizeUploadError('body.file: Field required', txt) === 'File upload failed',
    'same validation on non-image -> File upload failed',
  );
  check(
    !/body\.file|field required/i.test(ui.humanizeUploadError('body.file: Field required', null)),
    'humanized text contains no raw validation phrasing',
  );
  check(
    ui.humanizeUploadError('network timeout', img) === 'network timeout',
    'non-validation errors pass through',
  );
}

console.log('# app.js wires helpers into the upload/stage paths');
check(src.includes('AanyaPwaUI.buildUploadFormData'), 'upload path calls buildUploadFormData');
check(src.includes('AanyaPwaUI.pinDroppedFile'), 'stageFiles pins via pinDroppedFile');
check(src.includes('AanyaPwaUI.humanizeUploadError'), 'errors go through humanizeUploadError');
check(src.includes("form.append('file'") || src.includes('form.append("file"'),
  'source still documents append("file", ...)');
check(src.includes('filesFromDataTransfer'), 'drag-drop staging path preserved');
check(src.includes('e.stopPropagation()'), 'no-double-stage stopPropagation preserved');

console.log('# service worker still does not intercept non-GET (upload) requests');
{
  const code = sw.replace(/^\s*\/\/.*$/gm, '');
  check(code.includes("event.request.method !== 'GET'"), 'SW guards on method !== GET');
  const guardAt = code.indexOf("event.request.method !== 'GET'");
  const respondAt = code.indexOf('event.respondWith');
  check(guardAt >= 0 && respondAt >= 0 && guardAt < respondAt,
    'method guard precedes respondWith (uploads never re-fetched)');
}

if (failed) {
  console.error(`\n${failed} upload FormData checks FAILED`);
  process.exit(1);
}
console.log('\nall upload FormData checks passed');
