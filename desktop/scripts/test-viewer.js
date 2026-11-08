#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/viewer.js — which viewer a file gets, safe
 * filenames / open-externally allowlist, data-URL + text decoding, and the
 * open-tabs reducer. Plain node + assert.
 *
 * Run: node desktop/scripts/test-viewer.js
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const V = require('../lib/viewer');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function kind(filename, contentType) {
  return V.resolveViewer({ filename, contentType }).kind;
}

function testKinds() {
  const cases = [
    // [filename, contentType, kind]
    ['photo.png', 'image/png', 'image'],
    ['PHOTO.JPG', '', 'image'],
    ['logo.svg', 'image/svg+xml', 'image'],
    ['anim.gif', 'application/octet-stream', 'image'],
    ['scan.tiff', 'image/tiff', 'card'],
    ['iphone.heic', 'image/heic', 'card'],
    ['report.pdf', 'application/pdf', 'pdf'], // inline through Chromium's PDF viewer (see lib/viewer.js)
    ['REPORT.PDF', '', 'pdf'],
    ['notes.md', 'text/markdown', 'markdown'],
    ['README.markdown', '', 'markdown'],
    ['main.py', 'text/x-python', 'code'],
    ['App.tsx', '', 'code'],
    ['data.json', 'application/json', 'code'],
    ['config.yaml', '', 'code'],
    ['index.html', 'text/html', 'code'], // shown as SOURCE, never rendered
    ['Dockerfile', '', 'code'],
    ['Makefile', '', 'code'],
    ['.gitignore', '', 'code'],
    ['out.log', '', 'text'],
    ['table.csv', 'text/csv', 'text'],
    ['plain.txt', 'text/plain', 'text'],
    ['archive.zip', 'application/zip', 'card'],
    ['deck.pptx', '', 'card'],
    ['sheet.xlsx', '', 'card'],
    ['blob.bin', 'application/octet-stream', 'card'],
    ['mystery', 'application/octet-stream', 'card'],
    ['', '', 'card'],
  ];
  for (const [name, ct, expected] of cases) {
    assert.strictEqual(kind(name, ct), expected, `resolveViewer(${JSON.stringify(name)}, ${JSON.stringify(ct)})`);
  }
  // Extension wins over a misleading content-type; content-type is the fallback.
  assert.strictEqual(kind('x.png', 'text/plain'), 'image');
  assert.strictEqual(kind('noext', 'application/pdf'), 'pdf');
  assert.strictEqual(V.resolveViewer({ filename: 'a.pdf' }).kind, 'pdf');
  assert.strictEqual(V.resolveViewer({ filename: 'a.pdf' }).iconKind, 'pdf', 'still gets the PDF glyph');
  assert.strictEqual(kind('noext', 'text/plain'), 'text');
  assert.strictEqual(kind('noext', 'text/markdown'), 'markdown');
  assert.strictEqual(kind('noext', 'application/json'), 'code');
  assert.strictEqual(kind('noext', 'image/png'), 'image');
  assert.strictEqual(kind('noext', 'image/x-weird'), 'card');
  assert.strictEqual(kind(undefined, undefined), 'card');
  assert.strictEqual(V.resolveViewer().kind, 'card');
  // Content-type parameters are ignored.
  assert.strictEqual(kind('noext', 'text/plain; charset=utf-8'), 'text');
  pass('resolveViewer: every kind, extension-over-mime precedence, mime fallback, junk input');
}

function testLabelsAndIcons() {
  const l = (name, ct) => V.resolveViewer({ filename: name, contentType: ct });
  assert.strictEqual(l('a.png').label, 'PNG image');
  assert.strictEqual(l('a.jpg').label, 'JPEG image');
  assert.strictEqual(l('a.pdf').label, 'PDF document');
  assert.strictEqual(l('a.pdf').kind, 'pdf');
  assert.strictEqual(l('a.py').label, 'Python source');
  assert.strictEqual(l('a.py').language, 'Python');
  assert.strictEqual(l('a.zip').label, 'ZIP archive');
  assert.strictEqual(l('a.zip').iconKind, 'archive');
  assert.strictEqual(l('a.docx').label, 'Word document');
  assert.strictEqual(l('a.png').iconKind, 'image');
  assert.strictEqual(l('a.pdf').iconKind, 'pdf');
  assert.strictEqual(l('a.ts').iconKind, 'code');
  assert.strictEqual(l('a.md').iconKind, 'text');
  assert.strictEqual(l('a.qqq').label, 'QQQ file');
  assert.strictEqual(l('a.heic').reason, 'unsupported-image');
  assert.strictEqual(l('a.zip').reason, 'binary');
  // Every iconKind the viewer can return has a glyph in icons.js.
  const icons = fs.readFileSync(path.join(__dirname, '..', 'renderer', 'icons.js'), 'utf8');
  for (const k of ['fileImage', 'filePdf', 'fileArchive', 'fileCode', 'fileText', 'fileGeneric']) {
    assert.ok(icons.includes(`${k}:`), `icons.js has ${k}`);
  }
  pass('labels, language, iconKind and card reasons');
}

function testIsTextKind() {
  assert.strictEqual(V.isTextKind('text'), true);
  assert.strictEqual(V.isTextKind('code'), true);
  assert.strictEqual(V.isTextKind('markdown'), true);
  for (const k of ['image', 'pdf', 'card', undefined]) assert.strictEqual(V.isTextKind(k), false);
  pass('isTextKind');
}

function testFormatBytes() {
  assert.strictEqual(V.formatBytes(0), '0 B');
  assert.strictEqual(V.formatBytes(1023), '1023 B');
  assert.strictEqual(V.formatBytes(1024), '1.0 KB');
  assert.strictEqual(V.formatBytes(1536), '1.5 KB');
  assert.strictEqual(V.formatBytes(5 * 1024 * 1024), '5.0 MB');
  assert.strictEqual(V.formatBytes(null), '0 B');
  assert.strictEqual(V.formatBytes('abc'), '0 B');
  pass('formatBytes');
}

function testSafeFilename() {
  assert.strictEqual(V.safeFilename('report.pdf'), 'report.pdf');
  assert.strictEqual(V.safeFilename('../../etc/passwd'), 'passwd', 'path segments stripped');
  assert.strictEqual(V.safeFilename('C:\\Users\\x\\evil.exe'), 'evil.exe');
  assert.strictEqual(V.safeFilename('a/b/c.txt'), 'c.txt');
  assert.strictEqual(V.safeFilename('..'), 'file');
  assert.strictEqual(V.safeFilename('...hidden'), 'hidden', 'leading dots dropped');
  assert.strictEqual(V.safeFilename(''), 'file');
  assert.strictEqual(V.safeFilename(undefined), 'file');
  assert.strictEqual(V.safeFilename('  spaced name.txt  '), 'spaced name.txt');
  assert.strictEqual(V.safeFilename('a\u0000b\u001f.txt'), 'ab.txt', 'control chars removed');
  assert.strictEqual(V.safeFilename('we<ir>d:"n|a?m*e.txt'), 'weirdname.txt');
  assert.strictEqual(V.safeFilename('///'), 'file');
  assert.strictEqual(V.safeFilename('', 'x.bin'), 'x.bin', 'custom fallback');
  const long = V.safeFilename('a'.repeat(400) + '.pdf');
  assert.ok(long.length <= 170 && long.endsWith('.pdf'), 'long names are shortened but keep the extension');
  pass('safeFilename: one path segment, no control chars, never empty, bounded');
}

function testOpenExternally() {
  for (const ok of ['a.pdf', 'A.PNG', 'x.jpeg', 'n.txt', 'n.md', 'd.csv', 'r.docx', 's.xlsx', 'p.pptx', 'j.json']) {
    assert.strictEqual(V.canOpenExternally(ok), true, ok);
  }
  // Anything that can run code or script a browser is Save-only.
  for (const bad of [
    'x.sh', 'x.command', 'x.app', 'x.pkg', 'x.dmg', 'x.exe', 'x.bat', 'x.py', 'x.js', 'x.html', 'x.htm',
    'x.svg', 'x.zip', 'x.jar', 'x.scpt', 'x.workflow', 'x.terminal', 'noext', '', 'x.pdf.sh', '.pdf',
  ]) {
    assert.strictEqual(V.canOpenExternally(bad), false, `${bad} must not be opened externally`);
  }
  pass('canOpenExternally: allowlist of passive documents/images only');
}

function testDataUrl() {
  const bytes = Buffer.from('hello world');
  const url = `data:text/plain;base64,${bytes.toString('base64')}`;
  const p = V.parseDataUrl(url);
  assert.strictEqual(p.mime, 'text/plain');
  assert.deepStrictEqual([...V.base64ToBytes(p.base64)], [...bytes]);
  assert.strictEqual(V.parseDataUrl('data:image/png;charset=x;base64,AAAA').mime, 'image/png');
  assert.strictEqual(V.parseDataUrl('data:text/plain,notbase64'), null, 'only base64 data URLs');
  assert.strictEqual(V.parseDataUrl('http://x'), null);
  assert.strictEqual(V.parseDataUrl(undefined), null);
  // A large payload round-trips.
  const big = Buffer.alloc(3 * 1024 * 1024, 7);
  const bp = V.parseDataUrl(`data:application/octet-stream;base64,${big.toString('base64')}`);
  assert.strictEqual(V.base64ToBytes(bp.base64).length, big.length);
  pass('parseDataUrl / base64ToBytes');
}

function testDecodeText() {
  let r = V.decodeTextPreview(new Uint8Array(Buffer.from('line1\nline2\nline3')));
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.text, 'line1\nline2\nline3');
  assert.strictEqual(r.lines, 3);
  assert.strictEqual(r.truncated, false);
  // UTF-8 with BOM: the BOM is dropped; multibyte survives.
  r = V.decodeTextPreview(new Uint8Array(Buffer.from('\ufeffnaïve — 日本語')));
  assert.strictEqual(r.text, 'naïve — 日本語');
  // Empty file: ok, zero lines.
  r = V.decodeTextPreview(new Uint8Array(0));
  assert.deepStrictEqual([r.ok, r.text, r.lines], [true, '', 0]);
  // Binary: NUL byte in the head.
  const bin = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0, 0, 1, 2]);
  assert.deepStrictEqual(V.decodeTextPreview(bin), { ok: false, reason: 'binary' });
  // Binary with no NUL but mostly invalid UTF-8.
  const junk = new Uint8Array(500).map((_, i) => 0x80 + (i % 40));
  assert.deepStrictEqual(V.decodeTextPreview(junk), { ok: false, reason: 'binary' });
  // Too large for the text viewer.
  const huge = new Uint8Array(V.TEXT_PREVIEW_MAX_BYTES + 1).fill(97);
  assert.deepStrictEqual(V.decodeTextPreview(huge), { ok: false, reason: 'too-large' });
  // Long text: full text kept for Copy, shown part truncated.
  const long = new Uint8Array(Buffer.from('x'.repeat(V.TEXT_RENDER_MAX_CHARS + 500)));
  r = V.decodeTextPreview(long);
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.truncated, true);
  assert.strictEqual(r.shown.length, V.TEXT_RENDER_MAX_CHARS);
  assert.strictEqual(r.text.length, V.TEXT_RENDER_MAX_CHARS + 500);
  assert.deepStrictEqual(V.decodeTextPreview(null), { ok: false, reason: 'too-large' });
  pass('decodeTextPreview: BOM, multibyte, empty, binary (NUL / invalid UTF-8), too-large, truncation keeps full text');
}

function item(id, conv, extra) {
  return { fileId: id, conversationId: conv, filename: `${id}.txt`, size: 1, ...(extra || {}) };
}

function testTabsOpenReuse() {
  let s = V.emptyTabs();
  assert.deepStrictEqual(s, { tabs: [], activeKey: null, clock: 0 });
  let r = V.openTab(s, item('a', 'c1'));
  assert.strictEqual(r.created, true);
  assert.strictEqual(r.key, V.tabKey('a', 'c1'));
  s = r.state;
  assert.strictEqual(s.tabs.length, 1);
  assert.strictEqual(s.activeKey, r.key);
  r = V.openTab(s, item('b', 'c1'));
  s = r.state;
  assert.strictEqual(s.tabs.length, 2);
  assert.strictEqual(s.activeKey, V.tabKey('b', 'c1'), 'newly opened tab becomes active');
  // Same file, same conversation -> REUSE (no duplicate), re-activated.
  r = V.openTab(s, item('a', 'c1'));
  assert.strictEqual(r.created, false);
  assert.strictEqual(r.state.tabs.length, 2, 'no duplicate tab');
  assert.strictEqual(r.state.activeKey, V.tabKey('a', 'c1'));
  assert.strictEqual(r.evicted.length, 0);
  // Same file id in a DIFFERENT conversation is a different tab.
  r = V.openTab(r.state, item('a', 'c2'));
  assert.strictEqual(r.created, true);
  assert.strictEqual(r.state.tabs.length, 3);
  // Order is stable: tabs stay in the order they were first opened.
  assert.deepStrictEqual(r.state.tabs.map((t) => t.key), ['a::c1', 'b::c1', 'a::c2']);
  // Pure: the input state was never mutated.
  assert.strictEqual(s.tabs.length, 2);
  // conversationId may be missing without colliding with the string 'undefined'.
  assert.strictEqual(V.tabKey('f', undefined), 'f::');
  assert.strictEqual(V.tabKey('f', null), 'f::');
  pass('openTab: reuse for same file+conversation, distinct per conversation, order stable, pure');
}

function testTabsClose() {
  let s = V.emptyTabs();
  for (const id of ['a', 'b', 'c', 'd']) s = V.openTab(s, item(id, 'c1')).state;
  s = V.activateTab(s, 'b::c1');
  // closing the ACTIVE tab activates its right neighbour
  let r = V.closeTab(s, 'b::c1');
  assert.strictEqual(r.closed.fileId, 'b');
  assert.strictEqual(r.state.activeKey, 'c::c1');
  assert.deepStrictEqual(r.state.tabs.map((t) => t.fileId), ['a', 'c', 'd']);
  // closing the last (active) tab activates its LEFT neighbour
  r = V.closeTab(V.activateTab(r.state, 'd::c1'), 'd::c1');
  assert.strictEqual(r.state.activeKey, 'c::c1');
  // closing an INACTIVE tab keeps the active one
  r = V.closeTab(r.state, 'a::c1');
  assert.strictEqual(r.state.activeKey, 'c::c1');
  // closing the only tab -> nothing active
  r = V.closeTab(r.state, 'c::c1');
  assert.deepStrictEqual([r.state.tabs.length, r.state.activeKey], [0, null]);
  // closing something that isn't there is a no-op
  const noop = V.closeTab(r.state, 'zzz');
  assert.strictEqual(noop.closed, null);
  assert.strictEqual(noop.state, r.state);
  pass('closeTab: right neighbour, else left; inactive close keeps active; empty; unknown key');
}

function testTabsCloseAll() {
  let s = V.emptyTabs();
  for (const id of ['a', 'b', 'c']) s = V.openTab(s, item(id, 'c1')).state;
  const r = V.closeAll(s);
  assert.deepStrictEqual([r.state.tabs.length, r.state.activeKey], [0, null]);
  assert.strictEqual(r.closed.length, 3, 'reports what was closed (so blob URLs can be revoked)');
  assert.strictEqual(V.closeAll(V.emptyTabs()).closed.length, 0);
  pass('closeAll');
}

function testTabsCap() {
  let s = V.emptyTabs();
  const max = 5;
  for (let i = 1; i <= max; i++) s = V.openTab(s, item(`f${i}`, 'c1'), { max }).state;
  // touch f1 so f2 becomes the least recently used
  s = V.activateTab(s, 'f1::c1');
  const r = V.openTab(s, item('f6', 'c1'), { max });
  assert.strictEqual(r.state.tabs.length, max, 'never exceeds the cap');
  assert.deepStrictEqual(r.evicted.map((t) => t.fileId), ['f2'], 'least-recently-used inactive tab evicted');
  assert.strictEqual(r.state.activeKey, 'f6::c1');
  assert.ok(r.state.tabs.some((t) => t.fileId === 'f1'), 'recently used tab survives');
  // The default cap is the documented one.
  assert.strictEqual(V.MAX_TABS, 12);
  let d = V.emptyTabs();
  for (let i = 1; i <= 20; i++) d = V.openTab(d, item(`g${i}`, 'c1')).state;
  assert.strictEqual(d.tabs.length, 12);
  assert.strictEqual(d.activeKey, 'g20::c1', 'the tab being opened is never the one evicted');
  // Re-opening an existing tab at the cap evicts nothing.
  const again = V.openTab(d, item('g20', 'c1'));
  assert.strictEqual(again.evicted.length, 0);
  assert.strictEqual(again.state.tabs.length, 12);
  pass('cap: LRU eviction keeps the strip bounded, never evicts the new/active tab');
}

function testTabsNeighbor() {
  let s = V.emptyTabs();
  for (const id of ['a', 'b', 'c']) s = V.openTab(s, item(id, 'c1')).state;
  assert.strictEqual(V.neighborKey(s, 'a::c1', 1), 'b::c1');
  assert.strictEqual(V.neighborKey(s, 'c::c1', 1), 'a::c1', 'wraps forward');
  assert.strictEqual(V.neighborKey(s, 'a::c1', -1), 'c::c1', 'wraps backward');
  assert.strictEqual(V.neighborKey(V.emptyTabs(), 'x', 1), null);
  pass('neighborKey: wraps both ways, empty -> null');
}

function testTabsCloseForConversation() {
  let s = V.emptyTabs();
  for (const [id, c] of [['a', 'c1'], ['b', 'c2'], ['c', 'c1'], ['d', 'c2']]) s = V.openTab(s, item(id, c)).state;
  s = V.activateTab(s, 'a::c1');
  const r = V.closeForConversation(s, 'c1');
  assert.deepStrictEqual(r.closed.map((t) => t.fileId).sort(), ['a', 'c']);
  assert.deepStrictEqual(r.state.tabs.map((t) => t.fileId), ['b', 'd']);
  assert.ok(r.state.tabs.some((t) => t.key === r.state.activeKey), 'active tab is still a real tab');
  assert.strictEqual(V.closeForConversation(s, 'nope').closed.length, 0);
  pass('closeForConversation: only that conversation’s tabs, active stays valid');
}

function testFileRef() {
  const server = 'https://api.doitaanya.com';
  assert.strictEqual(V.parseFileRef('https://api.doitaanya.com/files/abc123', server), 'abc123');
  assert.strictEqual(V.parseFileRef('/files/abc123', server), 'abc123', 'relative link');
  assert.strictEqual(V.parseFileRef('https://api.doitaanya.com/files/a%20b/', server), 'a b');
  assert.strictEqual(V.parseFileRef('https://evil.example/files/abc123', server), null, 'other origin is never opened as a file');
  assert.strictEqual(V.parseFileRef('https://api.doitaanya.com/other/abc', server), null);
  assert.strictEqual(V.parseFileRef('https://api.doitaanya.com/files/a/b', server), null);
  assert.strictEqual(V.parseFileRef('https://api.doitaanya.com/files/', server), null);
  assert.strictEqual(V.parseFileRef('not a url', ''), null);
  assert.strictEqual(V.parseFileRef(undefined, server), null);
  pass('parseFileRef: this server’s /files/:id only');
}

function testImageMime() {
  assert.strictEqual(V.imageMime('a.svg', ''), 'image/svg+xml');
  assert.strictEqual(V.imageMime('a.JPG', 'image/png'), 'image/jpeg', 'extension wins');
  assert.strictEqual(V.imageMime('noext', 'image/webp'), 'image/webp');
  assert.strictEqual(V.imageMime('noext', 'image/jpg'), 'image/jpeg');
  assert.strictEqual(V.imageMime('noext', 'text/plain'), 'image/png');
  pass('imageMime');
}

function testMimeForName() {
  assert.strictEqual(V.mimeForName('a.txt'), 'text/plain');
  assert.strictEqual(V.mimeForName('A.PDF'), 'application/pdf');
  assert.strictEqual(V.mimeForName('x.png'), 'image/png');
  assert.strictEqual(V.mimeForName('photo.JPEG'), 'image/jpeg');
  assert.strictEqual(V.mimeForName('/tmp/dir/notes.md'), 'text/markdown');
  assert.strictEqual(V.mimeForName('noext'), 'application/octet-stream');
  assert.strictEqual(V.mimeForName(undefined), 'application/octet-stream');
  pass('mimeForName: ext -> mime, path-aware, octet-stream fallback');
}

function testIsAbsolutePath() {
  for (const p of ['/Users/x/a.txt', '/tmp/a', 'C:\\x\\a', 'C:/x/a', '\\\\srv\\share\\a']) {
    assert.ok(V.isAbsolutePath(p), `${p} is absolute`);
  }
  for (const p of ['rel/a', './a', 'a.txt', '', null, undefined, '~', ' ']) {
    assert.ok(!V.isAbsolutePath(p), `${JSON.stringify(p)} is not absolute`);
  }
  pass('isAbsolutePath: POSIX, drive-letter, UNC; rejects relative/empty/blank');
}

function testPathTabKeys() {
  const k = V.pathTabKey('/Users/x/a.txt');
  assert.ok(V.isPathKey(k));
  assert.strictEqual(k, V.pathTabKey('/Users/x/a.txt'), 'stable per path');
  assert.notStrictEqual(k, V.pathTabKey('/Users/x/a.txt '), 'distinct per path');
  // Never collides with a fileId key — even an adversarial one containing '::'.
  assert.ok(!V.isPathKey(V.tabKey('abc', 'c1')));
  assert.ok(!V.isPathKey(V.tabKey('path:/x', 'a::b')));
  assert.ok(!V.isPathKey(''));
  assert.ok(!V.isPathKey(undefined));
  pass('pathTabKey/isPathKey: namespaced, stable, can never equal a fileId key');
}

function testTabsOpenPath() {
  let s = V.emptyTabs();
  let r = V.openPathTab(s, { path: '/tmp/a.txt', filename: 'a.txt' });
  assert.strictEqual(r.created, true);
  assert.strictEqual(r.key, V.pathTabKey('/tmp/a.txt'));
  assert.strictEqual(r.state.tabs[0].mode, 'path');
  assert.strictEqual(r.state.tabs[0].conversationId, '');
  s = r.state;
  // Same path -> reuse; different path -> a new tab.
  r = V.openPathTab(s, { path: '/tmp/a.txt' });
  assert.strictEqual(r.created, false);
  assert.strictEqual(r.state.tabs.length, 1);
  r = V.openPathTab(r.state, { path: '/tmp/b.png', filename: 'b.png' });
  assert.strictEqual(r.created, true);
  assert.strictEqual(r.state.tabs.length, 2);
  // A path tab and a fileId tab coexist without collision.
  r = V.openTab(r.state, item('f1', 'c1'));
  assert.strictEqual(r.state.tabs.length, 3);
  // Closing a CONVERSATION must never close a path tab.
  const closed = V.closeForConversation(r.state, 'c1');
  assert.deepStrictEqual(closed.closed.map((t) => t.fileId), ['f1']);
  assert.strictEqual(closed.state.tabs.length, 2);
  assert.ok(closed.state.tabs.every((t) => t.mode === 'path'), 'path tabs survive closeForConversation');
  // closeAll closes path tabs like any other.
  assert.strictEqual(V.closeAll(closed.state).closed.length, 2);
  // Cap eviction treats path tabs like any other tab.
  let d = V.emptyTabs();
  const max = 3;
  for (let i = 0; i < max; i++) d = V.openPathTab(d, { path: `/tmp/f${i}.txt` }, { max }).state;
  const e = V.openPathTab(d, { path: '/tmp/extra.txt' }, { max });
  assert.strictEqual(e.state.tabs.length, max);
  assert.deepStrictEqual(e.evicted.map((t) => t.path), ['/tmp/f0.txt'], 'LRU path tab evicted');
  pass('openPathTab: reuse per path, coexists with fileId tabs, survives closeForConversation, cap + closeAll');
}

function testRendererUsesTheSameModule() {
  // No second copy of the logic: the renderer loads lib/viewer.js + lib/panel-layout.js directly.
  const html = fs.readFileSync(path.join(__dirname, '..', 'renderer', 'index.html'), 'utf8');
  assert.ok(html.includes('<script src="../lib/viewer.js"></script>'));
  assert.ok(html.includes('<script src="../lib/panel-layout.js"></script>'));
  // Classic <script> tags share ONE global lexical scope: a top-level `const`
  // in two files with the same name throws in the second. Node's per-file
  // module scope hides that, so load every script index.html loads (except
  // office.js / app.js, which need a DOM) into ONE shared context, in order.
  const vm = require('vm');
  const ctx = vm.createContext({ TextDecoder, URL, atob: (s) => Buffer.from(s, 'base64').toString('binary') });
  ctx.window = ctx;
  const srcs = [...html.matchAll(/<script src="([^"]+)"><\/script>/g)].map((m) => m[1]);
  assert.ok(srcs.length >= 6, 'found the script tags');
  const loaded = [];
  for (const src of srcs) {
    if (/(^|\/)(office|app|monitors)\.js$/.test(src)) continue; // these mount a DOM at load
    const file = path.join(__dirname, '..', 'renderer', src);
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: src });
    loaded.push(src);
  }
  for (const name of ['AanyaPanelLayout', 'AanyaViewer', 'Icons', 'AanyaMarkdown', 'AanyaText', 'AanyaFiles', 'AanyaSidebars']) {
    assert.ok(ctx[name], `${name} is defined after loading [${loaded.join(', ')}] into one shared scope`);
  }
  assert.strictEqual(typeof ctx.AanyaText.stripAnsi, 'function');
  assert.strictEqual(ctx.AanyaText.stripAnsi('\x1b[31mx\x1b[0m'), 'x');
  // The CSP is EXACTLY this one: frame-src is blob: ONLY (the files panel's
  // inline PDF viewer; never a remote page), no object-src, no inline script,
  // and the only remote origin is Composio's logo host, for app logos in
  // Connectors (img-src only).
  // aanya-media: is the app's own scheme for images/videos aanya sends back
  // (desktop/lib/media-protocol.js), the only thing <video> may load.
  const csp = html.match(/Content-Security-Policy"\s+content="([^"]+)"/)[1];
  assert.strictEqual(
    csp,
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob: aanya-media: https://logos.composio.dev; media-src aanya-media: blob:; frame-src blob:; font-src 'self'; connect-src 'none'",
    'CSP unchanged',
  );
  pass('renderer loads the same lib modules (UMD), CSP unchanged');
}

try {
  testKinds();
  testLabelsAndIcons();
  testIsTextKind();
  testFormatBytes();
  testSafeFilename();
  testOpenExternally();
  testDataUrl();
  testDecodeText();
  testTabsOpenReuse();
  testTabsClose();
  testTabsCloseAll();
  testTabsCap();
  testTabsNeighbor();
  testTabsCloseForConversation();
  testFileRef();
  testImageMime();
  testMimeForName();
  testIsAbsolutePath();
  testPathTabKeys();
  testTabsOpenPath();
  testRendererUsesTheSameModule();
  console.log(`\n${passed} passed`);
  process.exit(0);
} catch (err) {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
}
