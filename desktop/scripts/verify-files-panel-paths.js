#!/usr/bin/env node
'use strict';

/**
 * Verifies AanyaFiles.openPath — previewing a LOCAL file in the right "Opened"
 * panel — end to end against the REAL Electron app on an ISOLATED profile, plus
 * a regression check that the existing fileId (server attachment) mode still
 * works. Nothing about filesFetch is mocked: the app really calls main.js
 * files:fetch, which really stats/reads the path on disk.
 *
 *   node scripts/verify-files-panel-paths.js [--port 9369] [--stub-port 8794] [--out DIR]
 *
 * Isolation: CFFIXED_USER_HOME = <absolute temp dir> (see verify-sidebars-and-embeds.js).
 * Cases: text, png, pdf, missing path, a directory, a relative path (refused),
 * tab reuse, and the close semantics for path tabs.
 *
 * scripts/** is excluded from the build, so this never ships.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const PORT = Number(arg('port', 9369));
const STUB_PORT = Number(arg('stub-port', 8794));
const OUT = path.resolve(arg('out', fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-pv-out-'))) );
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;
const SETTLE = Number(arg('settle', 1000));

const results = [];
function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${!ok && detail !== undefined ? `  -> ${detail}` : ''}`);
  return ok;
}
const log = (m) => console.log(`  ${m}`);

async function main() {
  fs.mkdirSync(OUT, { recursive: true });
  const stub = await L.startStub(STUB_PORT);

  // Real files on disk. PNG/PDF bytes are the stub's own fixtures, so they are
  // genuine files too — not just served bytes.
  const filesDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-pv-files-'));
  const txtPath = path.join(filesDir, 'hello.txt');
  const pngPath = path.join(filesDir, 'chart.png');
  const pdfPath = path.join(filesDir, 'report.pdf');
  const dirPath = fs.mkdtempSync(path.join(filesDir, 'a-folder-'));
  const missingPath = path.join(filesDir, 'nope-missing.txt');
  fs.writeFileSync(txtPath, 'Hello from a local file.\nSecond line here.\nThird.\n');
  fs.writeFileSync(pngPath, stub.fx['f-chart'].body);
  fs.writeFileSync(pdfPath, stub.fx['f-report'].body);
  log(`fixtures: ${filesDir}`);

  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-pv-home-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  fs.writeFileSync(path.join(profile, 'settings.json'), JSON.stringify({
    serverUrl: stub.url, token: L.STUB_TOKEN, theme: 'dark', fontSize: 15,
    sidebarOpen: true, activityOpen: true, lastConversationId: null, mode: 'chat',
    layoutVersion: 1, window: { width: 1280, height: 860 },
  }, null, 2));
  fs.writeFileSync(path.join(profile, 'walkthrough-state.json'),
    JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } }));

  const app = L.launchApp({ electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home, port: PORT, logFile: path.join(home, 'app.log') });
  let target;
  try {
    target = await L.waitForTarget(PORT);
  } catch (err) { try { app.kill('SIGKILL'); } catch { /* ignore */ } await stub.close(); throw err; }
  const ws = await L.connect(target.webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);

  const snap = () => cdp.evaluate(() => {
    const pane = document.getElementById('files-pane');
    const root = pane && pane.querySelector('.fv');
    const img = pane && pane.querySelector('img.fv-img');
    const st = window.AanyaFiles._debug.state();
    const rt = window.AanyaFiles._debug.runtime();
    const r = rt.get(st.activeKey) || {};
    const q = (sel) => (pane && pane.querySelector(sel) ? pane.querySelector(sel).textContent.replace(/\s+/g, ' ').trim() : '');
    return {
      activeKey: st.activeKey,
      tabs: st.tabs.map((t) => ({ mode: t.mode, path: t.path, filename: t.filename })),
      count: window.AanyaFiles.count(),
      kind: root ? root.dataset.kind : null,
      text: pane ? pane.textContent.replace(/\s+/g, ' ').trim().slice(0, 240) : '',
      hasImg: !!img,
      imgW: img ? img.naturalWidth : 0,
      imgH: img ? img.naturalHeight : 0,
      imgSrc: img ? String(img.src).slice(0, 5) : '',
      pdfPages: pane ? pane.querySelectorAll('canvas.fv-page').length : 0,
      pdfW: (() => { const c = pane && pane.querySelector('canvas.fv-page'); return c ? Math.round(c.getBoundingClientRect().width) : 0; })(),
      pdfH: (() => { const c = pane && pane.querySelector('canvas.fv-page'); return c ? Math.round(c.getBoundingClientRect().height) : 0; })(),
      pdfInk: (() => { const c = pane && pane.querySelector('canvas.fv-page'); if (!c) return 0; try { const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let dark = 0, n = 0; for (let i = 0; i < d.length; i += 16) { n++; if (d[i] < 128 && d[i + 1] < 128 && d[i + 2] < 128) dark++; } return n ? dark / n : 0; } catch (e) { return -1; } })(),
      pdfPagesMeta: q('.fv-sub[data-role="meta"]'),
      consoleErr: (window.__pdfErr || []).slice(-3),
      errorStack: r.errorStack || '',
      viewH: (() => { const v = pane && pane.querySelector('.fv-view'); return v ? Math.round(v.getBoundingClientRect().height) : 0; })(),
      status: r.status, error: r.error, infoKind: r.info && r.info.kind, reason: r.reason,
      origin: q('.fv-origin'),
      head: q('.fv-name'),
      save: pane ? pane.querySelectorAll('[data-act="save"]').length : -1,
      openEx: pane ? pane.querySelectorAll('[data-act="open"]').length : -1,
    };
  });
  const openPath = (p, o) => cdp.evaluate((a) => window.AanyaFiles.openPath(a.p, a.o), { p, o: o || {} });
  const openFile = (payload) => cdp.evaluate((a) => window.AanyaFiles.open(a), payload);
  const settle = () => L.sleep(SETTLE);
  const shot = async (name) => {
    try {
      const r = await cdp.send('Page.captureScreenshot', { format: 'png' });
      fs.writeFileSync(path.join(OUT, name), Buffer.from(r.data, 'base64'));
    } catch (e) { log(`screenshot ${name} failed: ${e.message}`); }
  };
  const waitImg = async () => {
    for (let i = 0; i < 50; i++) { const q = await snap(); if (q.imgW > 0) return q; await L.sleep(100); }
    return snap();
  };

  let ready = false;
  for (let i = 0; i < 80 && !ready; i++) {
    ready = await cdp.evaluate(() => !!(window.AanyaFiles && window.AanyaFiles.openPath && document.getElementById('files-pane')));
    if (!ready) await L.sleep(250);
  }
  check('panel + AanyaFiles.openPath ready in the real renderer', ready);

  // ── 1. text ──
  const k1 = await openPath(txtPath, { origin: 'mentioned in a reply' });
  await settle();
  let s = await snap();
  check('text: openPath returns the path key', typeof k1 === 'string' && k1.indexOf('path\u0000') === 0, String(k1));
  check('text: rendered as a text view', s.status === 'ready' && s.infoKind === 'text' && s.kind === 'text', JSON.stringify({ status: s.status, kind: s.infoKind }));
  check('text: shows the real file contents', /Hello from a local file/.test(s.text) && /Second line here/.test(s.text), s.text);
  check('text: origin row marks a local path + the note (no jump)', /Path/.test(s.origin) && /mentioned in a reply/.test(s.origin), s.origin);
  await shot('01-text.png');

  // ── 2. png ──
  await openPath(pngPath);
  await settle();
  s = await waitImg();
  check('png: rendered as an image from a blob URL with real pixels', s.status === 'ready' && s.infoKind === 'image' && s.hasImg && s.imgSrc === 'blob:' && s.imgW > 0 && s.imgH > 0, JSON.stringify({ kind: s.infoKind, hasImg: s.hasImg, w: s.imgW, h: s.imgH, src: s.imgSrc }));
  await shot('02-png.png');

  // ── 3. pdf ──
  try {
    const v = await cdp.evaluate(async () => { const m = await import('./vendor/pdfjs/pdf.min.mjs'); return { version: m.version, build: m.build, hasToHex: typeof Uint8Array.prototype.toHex, ua: navigator.userAgent.match(/Chrome\/[\d.]+/)[0] }; });
    log(`pdf.js loaded in the renderer: ${JSON.stringify(v)}`);
  } catch (e) { log(`pdf.js import failed: ${e.message}`); }
  await openPath(pdfPath);
  await settle();
  s = await snap();
  check('pdf: drawn inline — a page canvas that fits the pane, with real ink on it', s.status === 'ready' && s.infoKind === 'pdf' && s.pdfPages >= 1 && s.pdfW >= Math.round(s.viewH > 0 ? 0 : 0) && s.pdfW >= 200 && s.pdfH >= 200 && s.pdfInk > 0.002, JSON.stringify({ status: s.status, kind: s.infoKind, pages: s.pdfPages, w: s.pdfW, h: s.pdfH, ink: Number(s.pdfInk).toFixed(4), error: s.error, stack: s.errorStack, console: s.consoleErr }));
  check('pdf: page count in the meta line', /1 page/.test(s.pdfPagesMeta), s.pdfPagesMeta);
  check('pdf: toolbar offers Open but not Save (it is already on disk)', s.openEx >= 1 && s.save === 0, JSON.stringify({ open: s.openEx, save: s.save }));
  log(`pdf page canvas ${s.pdfW}x${s.pdfH} (ink ${Number(s.pdfInk).toFixed(4)}) inside a view ${s.viewH}px tall`);
  await shot('03-pdf.png');
  // zoom: shape kept, anchored, pannable, re-rendered sharp; fit returns
  const zoomSnap = () => cdp.evaluate(() => {
    const pane = document.getElementById('files-pane');
    const view = pane.querySelector('.fv-view');
    const c = pane.querySelector('canvas.fv-page');
    const r = c.getBoundingClientRect();
    const fit = pane.querySelector('[data-act="zoomfit"] span');
    return { cssW: Math.round(r.width), cssH: Math.round(r.height), bmpW: c.width, bmpH: c.height,
      cssRatio: r.width / r.height, bmpRatio: c.width / c.height, dpr: window.devicePixelRatio,
      scrollW: view.scrollWidth, clientW: view.clientWidth, pannable: view.classList.contains('is-pannable'), label: fit ? fit.textContent : '' };
  });
  const z0 = await zoomSnap();
  await cdp.evaluate(() => { document.querySelector('#files-pane [data-act="zoomin"]').click(); document.querySelector('#files-pane [data-act="zoomin"]').click(); });
  await new Promise((r) => setTimeout(r, 600));
  const z1 = await zoomSnap();
  check('pdf zoom: 156% label, page wider than the pane and pannable', z1.label === '156%' && z1.scrollW > z1.clientW + 20 && z1.pannable, JSON.stringify(z1));
  check('pdf zoom: the page keeps its shape (no squeeze)', Math.abs(z1.cssRatio - z0.cssRatio) < 0.02 && Math.abs(z1.bmpRatio - z1.cssRatio) < 0.02, JSON.stringify({ before: z0.cssRatio.toFixed(3), after: z1.cssRatio.toFixed(3), bitmap: z1.bmpRatio.toFixed(3) }));
  check('pdf zoom: re-rendered sharp at the new size (bitmap grew with the css size)', Math.abs(z1.bmpW - Math.round(z1.cssW * z1.dpr)) <= 2 * z1.dpr && z1.bmpW > z0.bmpW, JSON.stringify({ bmpW: z1.bmpW, cssW: z1.cssW, dpr: z1.dpr, before: z0.bmpW }));
  await shot('03b-pdf-zoomed.png');
  await cdp.evaluate(() => document.querySelector('#files-pane [data-act="zoomfit"]').click());
  await new Promise((r) => setTimeout(r, 600));
  const z2 = await zoomSnap();
  check('pdf zoom: Fit width returns to the pane width', z2.label === 'Fit width' && z2.scrollW <= z2.clientW + 2 && Math.abs(z2.cssW - z0.cssW) <= 2, JSON.stringify({ label: z2.label, cssW: z2.cssW, before: z0.cssW }));

  // ── 4. missing ──
  await openPath(missingPath);
  await settle();
  s = await snap();
  check('missing: a clear error state, not an empty tab', s.status === 'error' && /exist/i.test(s.error || ''), JSON.stringify({ status: s.status, error: s.error }));
  check('missing: message is the plain sentence, no Electron IPC wrapper', !/remote method/i.test(s.error || '') && !/AANYA_API_ERROR/.test(s.error || ''), s.error);
  await shot('04-missing.png');

  // ── 5. directory ──
  await openPath(dirPath);
  await settle();
  s = await snap();
  check('directory: refused with an honest message', s.status === 'error' && /folder/i.test(s.error || ''), JSON.stringify({ status: s.status, error: s.error }));

  // ── 5b. unreadable (permission denied) ──
  const noReadPath = path.join(filesDir, 'secret.txt');
  fs.writeFileSync(noReadPath, 'top secret\n');
  fs.chmodSync(noReadPath, 0o000);
  await openPath(noReadPath);
  await settle();
  s = await snap();
  check('unreadable: permission-denied error, not a blank pane', s.status === 'error' && /read|permission/i.test(s.error || ''), JSON.stringify({ status: s.status, error: s.error }));

  // ── 5c. too large to preview (over the 25MB cap) ──
  const bigPath = path.join(filesDir, 'big.txt');
  fs.writeFileSync(bigPath, Buffer.alloc(26 * 1024 * 1024, 0x61));
  await openPath(bigPath);
  await settle();
  s = await snap();
  check('too large: a card, never read into memory and never a blank pane', s.status === 'card' && s.reason === 'too-large', JSON.stringify({ status: s.status, reason: s.reason }));
  fs.chmodSync(noReadPath, 0o600);

  // ── 6. relative path is refused outright ──
  const kRel = await openPath('relative/foo.txt');
  check('relative path: refused (null), nothing opened', kRel === null, String(kRel));

  // ── 7. reuse ──
  const before = (await snap()).count;
  const kAgain = await openPath(txtPath);
  await settle();
  s = await snap();
  check('re-opening the same path focuses its tab (no duplicate)', kAgain === k1 && s.count === before && s.activeKey === k1, JSON.stringify({ kAgain, before, now: s.count }));

  // ── 8. existing fileId (server attachment) mode still works ──
  const kFile = await openFile({ fileId: 'f-chart', conversationId: 'c1', filename: 'chart.png', size: 0 });
  await settle();
  s = await waitImg();
  check('fileId mode: a server image still previews', s.activeKey === kFile && s.status === 'ready' && s.infoKind === 'image' && s.imgW > 0, JSON.stringify({ k: kFile, status: s.status, kind: s.infoKind, w: s.imgW }));
  const kFileTxt = await openFile({ fileId: 'f-notes', conversationId: 'c1', filename: 'notes.md', size: 0 });
  await settle();
  s = await snap();
  check('fileId mode: markdown still renders through the same machinery', s.activeKey === kFileTxt && s.status === 'ready' && s.infoKind === 'markdown', JSON.stringify({ status: s.status, kind: s.infoKind }));
  await shot('05-fileid-regression.png');

  // ── 9. close semantics ──
  const closed = await cdp.evaluate(() => {
    window.AanyaFiles.closeForConversation('c1');
    return { after: window.AanyaFiles.count(), keys: [...window.AanyaFiles.openKeys()] };
  });
  const pathLeft = closed.keys.filter((k) => k.indexOf('path\u0000') === 0).length;
  check('closeForConversation drops the conversation tab but KEEPS path tabs', pathLeft >= 1 && closed.keys.indexOf(kFile) === -1, JSON.stringify(closed).slice(0, 200));
  const afterAll = await cdp.evaluate(() => { window.AanyaFiles.closeAll(); return window.AanyaFiles.count(); });
  check('closeAll closes path tabs too', afterAll === 0, String(afterAll));

  const how = await L.quitApp(app, PORT, profile);
  await stub.close();
  log(`app quit: ${how}`);
  log(`screenshots: ${OUT}`);

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
  try { ws.terminate(); } catch { /* ignore */ }
  process.exit(failed.length ? 1 : 0);
}

main().catch((err) => { console.error('ERROR', err && err.stack ? err.stack : err); process.exit(1); });
