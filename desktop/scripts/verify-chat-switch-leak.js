#!/usr/bin/env node
'use strict';
// Drives the real app on an isolated profile against a running dev server:
// three long chats started back to back, then constant switching (existing
// chats and a blank new chat) while they finish. Fails if a chat on screen
// ever shows another chat's text. Uses real model calls; deletes its chats.
const fs = require('fs'); const os = require('os'); const path = require('path');
const L = require('./lib-verify');
const D = path.join(__dirname, '..');
const SERVER = process.argv[2] || 'http://127.0.0.1:8010';
const PORT = 9351;
const token = /^AANYA_API_TOKEN=(.*)$/m.exec(fs.readFileSync(path.join(D, '..', '.env'), 'utf8'))[1].trim().replace(/^["']|["']$/g, '');
const ELECTRON = path.join(D, 'node_modules/electron/dist/Electron.app/Contents/MacOS/Electron');
const V = require('../package.json').version;
const MARKS = ['ALPHAZ', 'BRAVOZ', 'CHARLIEZ', 'DELTAZ'];
(async () => {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-leak-')));
  const prof = path.join(home, 'Library/Application Support/aanya-dev'); fs.mkdirSync(prof, { recursive: true });
  fs.writeFileSync(path.join(prof, 'settings.json'), JSON.stringify({ serverUrl: SERVER, token, theme: 'dark', fontSize: 15, sidebarOpen: true, activityOpen: false, lastConversationId: null, mode: 'chat', layoutVersion: 1, voiceNotch: false, window: { width: 1300, height: 860 } }));
  fs.writeFileSync(path.join(prof, 'walkthrough-state.json'), JSON.stringify({ schema: 1, previousVersion: V, seen: { [V]: 'completed' } }));
  fs.writeFileSync(path.join(prof, 'onboarding-state.json'), JSON.stringify({ schema: 1, users: { legacy: { status: 'completed' } } }));
  const child = L.launchApp({ electronBin: ELECTRON, desktopDir: D, home, port: PORT, logFile: path.join(home, 'app.log') });
  const ws = await L.connect((await L.waitForTarget(PORT)).webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);
  await cdp.send('Runtime.enable'); await cdp.send('Page.enable');
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  for (let i = 0; i < 100; i++) { if (await cdp.evaluate(() => !!document.querySelector('#app:not([hidden])'))) break; await L.sleep(250); }
  const created = [];
  const send = (text) => cdp.evaluate((t) => { const i = document.querySelector('#composer-input'); i.value = t; i.dispatchEvent(new Event('input', { bubbles: true })); document.querySelector('#btn-send').click(); }, text);
  for (const m of MARKS.slice(0, 3)) {
    await cdp.evaluate(() => document.querySelector('#btn-new-chat').click());
    await L.sleep(500);
    await send(`${m}: do not use any tools. ${m === 'CHARLIEZ' ? 'Start a background task (start_task) that counts the files in my Desktop folder, then tell me when it is done.' : `Begin your reply with the word ${m}-REPLY, then write ten long numbered paragraphs about the history of tea.`}`);
    await L.sleep(3500);
  }
  const leaks = []; const log = [];
  const sample = async (why) => {
    const s = await cdp.evaluate((marks) => {
      const cur = document.querySelector('.convo-item.active .ci-title');
      const title = cur ? cur.textContent : '(none)';
      const txt = [...document.querySelectorAll('#messages-inner .exchange')].map((e) => e.textContent).join('\n');
      const own = marks.find((m) => title.startsWith(m)) || null;
      const foreign = marks.filter((m) => m !== own && txt.includes(m)); if (!own && /Restoring GTA5/.test(title) && /items sit at the top level/.test(txt)) foreign.push('helper-result-leak');
      return { title, own, foreign, exchanges: document.querySelectorAll('#messages-inner .exchange').length, empty: !!document.querySelector('#messages-inner .empty-state') };
    }, MARKS);
    log.push({ why, ...s });
    if (s.foreign.length) leaks.push({ why, ...s });
    if (s.title === '(none)' && s.exchanges) leaks.push({ why, ...s, note: 'new chat shows messages' });
  };
  const t0 = Date.now(); let step = 0;
  while (Date.now() - t0 < 150000) {
    const pick = step++ % 5;
    if (step === 7) { await cdp.evaluate(() => document.querySelector('#btn-new-chat').click()); await L.sleep(400); await send('DELTAZ: no tools. Begin with DELTAZ-REPLY then write eight paragraphs about coffee.'); await L.sleep(1500); }
    if (pick === 4) await cdp.evaluate(() => { const r = [...document.querySelectorAll('.convo-item')].find((x) => x.textContent.includes('Restoring GTA5')); if (r) r.click(); });
    else if (pick === 3) await cdp.evaluate(() => document.querySelector('#btn-new-chat').click());
    else await cdp.evaluate((m) => { const r = [...document.querySelectorAll('.convo-item')].find((x) => x.textContent.includes(m)); if (r) r.click(); }, MARKS[pick]);
    for (let k = 0; k < 6; k++) { await L.sleep(450); await sample(`switch${step}-${pick}`); }
  }
  console.log('samples', log.length, 'leaks', leaks.length);
  console.log(JSON.stringify(leaks.slice(0, 5), null, 1));
  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync('/tmp/leaktest/final.png', Buffer.from(shot.data, 'base64'));
  // cleanup: delete our chats
  const ids = await cdp.evaluate((marks) => [...document.querySelectorAll('.convo-item')].filter((r) => marks.some((m) => r.textContent.includes(m))).map((r) => r.dataset.id), MARKS);
  for (const id of ids) await fetch(`${SERVER}/conversations/${id}`, { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } }).catch(() => {});
  await L.quitApp(child, PORT, prof);
  process.exit(leaks.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(2); });
