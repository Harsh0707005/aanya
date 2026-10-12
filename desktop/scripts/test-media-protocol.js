'use strict';
// aanya-media:// proxy: token added, Range passed through, only real file ids,
// download headers dropped. Run: node scripts/test-media-protocol.js
const assert = require('assert');
const { createMediaHandler, mediaUrl } = require('../lib/media-protocol');

const ID = 'a'.repeat(32);
let seen = null;
let authFailed = 0;
const handle = createMediaHandler({
  baseUrl: () => 'http://brain.test',
  token: () => 'tok123',
  onAuthFailed: () => { authFailed += 1; },
  fetchImpl: async (url, opts) => {
    seen = { url, headers: opts.headers };
    if (url.endsWith('b'.repeat(32))) return new Response('no', { status: 401 });
    return new Response('PART', {
      status: 206,
      headers: {
        'content-type': 'video/mp4', 'content-range': 'bytes 0-3/100', 'accept-ranges': 'bytes',
        'content-disposition': 'attachment; filename="x.mp4"', 'set-cookie': 'a=b',
      },
    });
  },
});

(async () => {
  const res = await handle(new Request(`aanya-media://file/${ID}`, { headers: { range: 'bytes=0-3' } }));
  assert.strictEqual(seen.url, `http://brain.test/files/${ID}`);
  assert.strictEqual(seen.headers.Authorization, 'Bearer tok123');
  assert.strictEqual(seen.headers.Range, 'bytes=0-3');
  assert.strictEqual(res.status, 206);
  assert.strictEqual(res.headers.get('content-range'), 'bytes 0-3/100');
  assert.strictEqual(res.headers.get('content-disposition'), null);
  assert.strictEqual(res.headers.get('set-cookie'), null);
  assert.strictEqual(await res.text(), 'PART');

  seen = null;
  for (const bad of ['aanya-media://file/../etc', 'aanya-media://file/xyz', `aanya-media://other/${ID}`]) {
    const r = await handle(new Request(bad));
    assert.strictEqual(r.status, 404, bad);
  }
  assert.strictEqual(seen, null, 'bad ids never reach the brain');

  const r401 = await handle(new Request(`aanya-media://file/${'b'.repeat(32)}`));
  assert.strictEqual(r401.status, 401);
  assert.strictEqual(authFailed, 1);

  assert.strictEqual(mediaUrl(ID), `aanya-media://file/${ID}`);
  assert.strictEqual(mediaUrl('nope'), '');
  console.log('media-protocol: all checks passed');
})().catch((e) => { console.error(e); process.exit(1); });
