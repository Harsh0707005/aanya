'use strict';

/**
 * Unit tests for desktop/lib/attachments.js — plain node + assert, no deps.
 * Covers the pure logic behind drag-and-drop / picker attachments: file
 * filtering (zero-byte / size-cap), type→icon mapping, size formatting, and
 * upload-error humanisation. The renderer (desktop/renderer/app.js) mirrors
 * this module's staging/icon logic inline (it has no module system under
 * contextIsolation), so this is the one place it's actually unit-tested.
 *
 * Run: node desktop/scripts/test-attachments.js
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const attachments = require('../lib/attachments');
const {
  UPLOAD_MAX_BYTES,
  ATTACH_FILE_EXTENSIONS,
  formatFileSize,
  looksLikeImageName,
  looksLikePdfName,
  attachmentIconKind,
  isStageableSize,
  isOversized,
  describeUploadErrorBody,
  humanizeUploadError,
} = attachments;

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function assertFormatFileSize() {
  assert.strictEqual(formatFileSize(0), '0 B');
  assert.strictEqual(formatFileSize(512), '512 B');
  assert.strictEqual(formatFileSize(1024), '1.0 KB');
  assert.strictEqual(formatFileSize(1536), '1.5 KB');
  assert.strictEqual(formatFileSize(1024 * 1024), '1.0 MB');
  assert.strictEqual(formatFileSize(1024 * 1024 * 3.5), '3.5 MB');
  // Non-numeric / missing input degrades to 0 B rather than throwing —
  // callers pass this straight from network-derived metadata.
  assert.strictEqual(formatFileSize(undefined), '0 B');
  assert.strictEqual(formatFileSize(null), '0 B');
  pass('formatFileSize: bytes/KB/MB thresholds and bad input');
}

function assertIconMapping() {
  const cases = [
    ['photo.png', 'image'],
    ['photo.JPEG', 'image'],
    ['scan.pdf', 'pdf'],
    ['archive.zip', 'archive'],
    ['backup.tar.gz', 'archive'],
    ['main.py', 'code'],
    ['App.tsx', 'code'],
    ['notes.md', 'text'],
    ['readme.txt', 'text'],
    ['data.bin', 'generic'],
    ['no-extension', 'generic'],
    ['', 'generic'],
  ];
  for (const [name, expected] of cases) {
    assert.strictEqual(attachmentIconKind(name), expected, `attachmentIconKind(${JSON.stringify(name)})`);
  }
  assert.strictEqual(looksLikeImageName('a.WEBP'), true);
  assert.strictEqual(looksLikePdfName('a.pdf'), true);
  assert.strictEqual(looksLikePdfName('a.pdfx'), false);
  pass('attachmentIconKind: image/pdf/archive/code/text/generic mapping');
}

function assertSizeFiltering() {
  assert.strictEqual(isStageableSize(0), false, 'zero-byte entries are not stageable (silent filter)');
  assert.strictEqual(isStageableSize(-1), false);
  assert.strictEqual(isStageableSize(1), true);
  assert.strictEqual(isOversized(UPLOAD_MAX_BYTES), false, 'exactly at the cap is allowed');
  assert.strictEqual(isOversized(UPLOAD_MAX_BYTES + 1), true, 'one byte over the cap is rejected');
  assert.strictEqual(UPLOAD_MAX_BYTES, 100 * 1024 * 1024, 'cap must match orchestrator/attachments.py');
  assert.ok(Array.isArray(ATTACH_FILE_EXTENSIONS) && ATTACH_FILE_EXTENSIONS.length > 10);
  assert.ok(ATTACH_FILE_EXTENSIONS.every((ext) => !ext.startsWith('.')), 'dialog filters take bare extensions');
  pass('isStageableSize / isOversized: zero-byte and 100MB cap boundaries');
}

function assertDescribeErrorBody() {
  assert.strictEqual(
    describeUploadErrorBody(JSON.stringify({ detail: 'empty file upload' }), 400),
    'empty file upload',
  );
  assert.strictEqual(
    describeUploadErrorBody(JSON.stringify({ detail: [{ loc: ['body', 'file'], msg: 'Field required' }] }), 422),
    'body.file: Field required',
  );
  assert.strictEqual(describeUploadErrorBody('not json at all', 500), 'not json at all');
  assert.strictEqual(describeUploadErrorBody('', 503), 'HTTP 503');
  assert.strictEqual(describeUploadErrorBody(JSON.stringify({}), 500), 'HTTP 500');
  pass('describeUploadErrorBody: string detail, validation-error list, non-JSON, empty');
}

function assertHumanizeUploadError() {
  assert.strictEqual(humanizeUploadError('body.file: Field required', false), 'File upload failed');
  assert.strictEqual(humanizeUploadError('body.file: Field required', true), 'Image upload failed');
  assert.strictEqual(humanizeUploadError('value_error: too long', false), 'File upload failed');
  assert.strictEqual(humanizeUploadError('', false), 'File upload failed');
  assert.strictEqual(humanizeUploadError('file too large (max 25 MB)', false), 'file too large (max 25 MB)');
  assert.strictEqual(humanizeUploadError('empty upload', false), 'empty upload');
  assert.strictEqual(humanizeUploadError('x'.repeat(250), false), 'File upload failed', 'overlong raw text falls back');
  pass('humanizeUploadError: FastAPI validation noise mapped, real messages pass through');
}

/**
 * The send guard lives in the renderer (no module system there), so rather
 * than keep a second copy that could drift, load the real evaluateSend()
 * straight out of desktop/renderer/app.js — everything between the
 * <send-guard> markers — and run it in an isolated vm context.
 */
function loadRendererEvaluateSend() {
  const src = fs.readFileSync(path.join(__dirname, '..', 'renderer', 'app.js'), 'utf8');
  const m = src.match(/\/\/ <send-guard>[\s\S]*?\n([\s\S]*?)\n\s*\/\/ <\/send-guard>/);
  assert.ok(m, 'send-guard markers not found in renderer/app.js');
  const ctx = vm.createContext({});
  vm.runInContext(`${m[1]}\nthis.evaluateSend = evaluateSend;`, ctx);
  return ctx.evaluateSend;
}

function assertSendGuard() {
  const evaluateSend = loadRendererEvaluateSend();
  const good = { name: 'a.txt', meta: { id: 'm1' }, uploading: false, error: null };
  const good2 = { name: 'b.png', meta: { id: 'm2' }, uploading: false, error: null };
  const big = { name: 'huge.bin', meta: null, uploading: false, error: 'File too large — max 25 MB.' };
  const busy = { name: 'slow.zip', meta: null, uploading: true, error: null };

  // text + good attachment -> sends, carrying only the meta
  let r = evaluateSend('hello', [good]);
  assert.strictEqual(r.ok, true);
  assert.deepStrictEqual(r.attachmentMeta, [{ id: 'm1' }]);

  // empty text + good attachment -> sends (caller substitutes "(attached files)")
  r = evaluateSend('', [good, good2]);
  assert.strictEqual(r.ok, true);
  assert.deepStrictEqual(r.attachmentMeta, [{ id: 'm1' }, { id: 'm2' }]);

  // text only, nothing staged -> sends with no attachments
  r = evaluateSend('hi', []);
  assert.strictEqual(r.ok, true);
  assert.deepStrictEqual(r.attachmentMeta, []);

  // THE REGRESSION: empty text + ONLY an errored attachment -> blocked with a
  // visible message (previously a silent no-op)
  r = evaluateSend('', [big]);
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.reason, 'failed');
  assert.ok(r.message && r.message.includes('huge.bin'), 'toast names the failed file');

  // text + errored attachment -> blocked with a visible message, never sent
  r = evaluateSend('please read this', [big]);
  assert.strictEqual(r.ok, false);
  assert.ok(r.message);

  // good + errored -> still blocked: the errored one is never dropped silently
  r = evaluateSend('x', [good, big]);
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.reason, 'failed');

  // still uploading -> "wait" toast, with or without text
  for (const text of ['', 'go']) {
    r = evaluateSend(text, [busy]);
    assert.strictEqual(r.ok, false);
    assert.strictEqual(r.reason, 'uploading');
    assert.ok(/wait/i.test(r.message));
  }
  r = evaluateSend('', [good, busy]);
  assert.strictEqual(r.reason, 'uploading');

  // A chip that is neither uploading, errored, nor has meta is not sendable
  // and must not vanish silently either.
  r = evaluateSend('', [{ name: 'odd.txt', meta: null, uploading: false, error: null }]);
  assert.strictEqual(r.ok, false);
  assert.ok(r.message);

  // Walkthrough preview chips are not attachments at all: they never arm a
  // send, and they never block one. (desktop/renderer/app.js wtStageDemo)
  const demo = { name: 'field-notes.md', meta: null, uploading: false, error: null, demo: true };
  r = evaluateSend('', [demo]);
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.reason, 'empty', 'a lone demo chip is not something to send');

  r = evaluateSend('hello', [demo, good]);
  assert.strictEqual(r.ok, true, 'a demo chip must never block a real send');
  assert.deepStrictEqual(r.attachmentMeta, [{ id: 'm1' }], 'a demo chip is never uploaded');

  r = evaluateSend('', [busy, demo]);
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.reason, 'uploading', 'demo chips are not mistaken for a stalled upload');

  // Genuinely nothing to send -> blocked, silently (the send button is
  // disabled in this state, so there is nothing to explain).
  for (const staged of [[], undefined]) {
    r = evaluateSend('', staged);
    assert.strictEqual(r.ok, false);
    assert.strictEqual(r.reason, 'empty');
    assert.strictEqual(r.message, '');
  }
  pass('send guard (loaded from renderer/app.js): sendable set, blocked cases always carry a message');
}

try {
  assertFormatFileSize();
  assertIconMapping();
  assertSizeFiltering();
  assertDescribeErrorBody();
  assertHumanizeUploadError();
  assertSendGuard();
  console.log(`\n${passed} passed`);
  process.exit(0);
} catch (err) {
  console.error('FAIL', err && err.message ? err.message : err);
  process.exit(1);
}
