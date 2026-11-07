'use strict';

/**
 * device-files: moving files between this computer and the person's
 * workspace on the server, over the device link. Fake fs + fake fetch; no
 * real file or network is touched.
 */

const assert = require('assert');
const path = require('path');

const files = require('../lib/device-files');
const link = require('../lib/device-link');

let passed = 0;
function pass(name) { passed += 1; console.log(`PASS  ${name}`); }

const HOME = '/Users/tester';

function fakeFs(initial = {}) {
  const store = new Map(Object.entries(initial).map(([k, v]) => [k, Buffer.from(v)]));
  const dirs = new Set([HOME, path.join(HOME, 'Downloads'), path.join(HOME, 'Desktop')]);
  const existsSync = (p) => store.has(p) || dirs.has(p);
  return {
    store, dirs, existsSync,
    promises: {
      stat: async (p) => {
        if (store.has(p)) return { isFile: () => true, isDirectory: () => false, size: store.get(p).length };
        if (dirs.has(p)) return { isFile: () => false, isDirectory: () => true, size: 0 };
        const e = new Error('ENOENT'); e.code = 'ENOENT'; throw e;
      },
      readFile: async (p) => { if (!store.has(p)) throw new Error('ENOENT'); return store.get(p); },
      writeFile: async (p, buf) => { store.set(p, Buffer.from(buf)); },
      mkdir: async (p) => { dirs.add(p); },
    },
  };
}

function fakeFetch(handler) {
  const calls = [];
  const f = async (url, init = {}) => {
    calls.push({ url, init });
    const r = handler(url, init);
    return {
      ok: r.status === 200, status: r.status,
      json: async () => r.json,
      arrayBuffer: async () => (r.body ? Buffer.from(r.body) : Buffer.alloc(0)),
    };
  };
  f.calls = calls;
  return f;
}

async function testFetchInline() {
  const fs = fakeFs({ [path.join(HOME, 'Desktop', 'report.pdf')]: 'PDFDATA' });
  const fetchImpl = fakeFetch(() => ({ status: 500 }));
  const t = files.createFileTools({ fsImpl: fs, homedir: HOME, fetchImpl, getServerUrl: () => 'https://s', getToken: () => 'tok' });
  const r = await t.fetch_file({ path: '~/Desktop/report.pdf' });
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.payload.name, 'report.pdf');
  assert.strictEqual(Buffer.from(r.payload.b64, 'base64').toString(), 'PDFDATA');
  assert.strictEqual(r.payload.size, 7);
  assert.strictEqual(fetchImpl.calls.length, 0, 'a small file never touches the network');
  pass('fetch_file returns a small file inline as base64');
}

async function testFetchLargeUploads() {
  const big = 'x'.repeat(50);
  const fs = fakeFs({ [path.join(HOME, 'big.bin')]: big });
  const fetchImpl = fakeFetch((url, init) => {
    assert.ok(url.endsWith('/upload'));
    assert.strictEqual(init.headers.Authorization, 'Bearer tok');
    assert.ok(init.body instanceof FormData);
    return { status: 200, json: { id: 'a'.repeat(32), filename: 'big.bin' } };
  });
  const t = files.createFileTools({ fsImpl: fs, homedir: HOME, fetchImpl, getServerUrl: () => 'https://s/', getToken: () => 'tok' });
  const r = await t.fetch_file({ path: '~/big.bin', inline_limit: 10 });
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.payload.upload_id, 'a'.repeat(32));
  assert.strictEqual(r.payload.b64, undefined);
  assert.strictEqual(fetchImpl.calls[0].url, 'https://s/upload');
  pass('fetch_file uploads a large file through the app\'s own POST /upload');
}

async function testFetchRefusals() {
  const fs = fakeFs({ [path.join(HOME, 'huge.bin')]: 'y'.repeat(30) });
  const t = files.createFileTools({ fsImpl: fs, homedir: HOME, fetchImpl: fakeFetch(() => ({ status: 500 })) });
  let r = await t.fetch_file({ path: '~/nope.txt' });
  assert.strictEqual(r.ok, false); assert.ok(r.error.includes('no such file'));
  r = await t.fetch_file({ path: '~/Desktop' });
  assert.strictEqual(r.ok, false); assert.ok(r.error.includes('not a file'));
  r = await t.fetch_file({ path: '~/huge.bin', max_bytes: 10 });
  assert.strictEqual(r.ok, false); assert.ok(r.error.includes('limit'));
  r = await t.fetch_file({});
  assert.strictEqual(r.ok, false);
  pass('fetch_file refuses a missing path, a folder, an oversized file');
}

async function testSaveFile() {
  const fs = fakeFs({ [path.join(HOME, 'Downloads', 'summary.md')]: 'old' });
  const fetchImpl = fakeFetch((url, init) => {
    assert.strictEqual(url, 'https://s/files/' + 'b'.repeat(32));
    assert.strictEqual(init.headers.Authorization, 'Bearer tok');
    return { status: 200, body: '# new' };
  });
  const t = files.createFileTools({ fsImpl: fs, homedir: HOME, fetchImpl, getServerUrl: () => 'https://s', getToken: () => 'tok' });
  // default destination: ~/Downloads, never overwriting
  let r = await t.save_file({ file_id: 'b'.repeat(32), filename: 'summary.md' });
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.payload.saved_path, path.join(HOME, 'Downloads', 'summary-2.md'));
  assert.strictEqual(fs.store.get(r.payload.saved_path).toString(), '# new');
  assert.strictEqual(fs.store.get(path.join(HOME, 'Downloads', 'summary.md')).toString(), 'old');
  // a folder destination
  r = await t.save_file({ file_id: 'b'.repeat(32), filename: 'summary.md', destination: '~/Desktop' });
  assert.strictEqual(r.payload.saved_path, path.join(HOME, 'Desktop', 'summary.md'));
  // a full path destination
  r = await t.save_file({ file_id: 'b'.repeat(32), filename: 'summary.md', destination: '~/Desktop/final.md' });
  assert.strictEqual(r.payload.saved_path, path.join(HOME, 'Desktop', 'final.md'));
  // bad id / not signed in
  r = await t.save_file({ file_id: 'zzz', filename: 'a' });
  assert.strictEqual(r.ok, false);
  const t2 = files.createFileTools({ fsImpl: fs, homedir: HOME, fetchImpl, getServerUrl: () => 'https://s', getToken: () => '' });
  r = await t2.save_file({ file_id: 'b'.repeat(32), filename: 'a' });
  assert.strictEqual(r.ok, false); assert.ok(r.error.includes('not signed in'));
  pass('save_file downloads with the session token and never overwrites');
}

async function testLinkDispatch() {
  assert.ok(link.CAPABILITIES.includes('fetch_file') && link.CAPABILITIES.includes('save_file'));
  assert.ok(link.isToolSupported('fetch_file', link.CAPABILITIES));
  const seen = [];
  const filesImpl = {
    fetch_file: async (args) => { seen.push(['fetch_file', args]); return { ok: true, payload: { text: 'read', name: 'a', size: 1, b64: 'eA==' } }; },
    save_file: async (args) => { seen.push(['save_file', args]); return { ok: true, payload: { text: 'saved', saved_path: '/x' } }; },
  };
  let frame = await link.executeCall({ id: '1', tool: 'fetch_file', args: { path: '~/a' } }, { filesImpl, capabilities: link.CAPABILITIES });
  assert.strictEqual(frame.ok, true); assert.strictEqual(frame.payload.b64, 'eA==');
  frame = await link.executeCall({ id: '2', tool: 'save_file', args: { file_id: 'c'.repeat(32), filename: 'a' } }, { filesImpl, capabilities: link.CAPABILITIES });
  assert.strictEqual(frame.ok, true); assert.strictEqual(frame.payload.saved_path, '/x');
  assert.deepStrictEqual(seen.map((s) => s[0]), ['fetch_file', 'save_file']);
  frame = await link.executeCall({ id: '3', tool: 'fetch_file', args: {} }, { filesImpl: null, capabilities: link.CAPABILITIES });
  assert.strictEqual(frame.ok, false);
  pass('device link advertises and dispatches fetch_file / save_file');
}

(async () => {
  await testFetchInline();
  await testFetchLargeUploads();
  await testFetchRefusals();
  await testSaveFile();
  await testLinkDispatch();
  console.log(`\n${passed} passed`);
})().catch((err) => { console.error(err); process.exit(1); });
