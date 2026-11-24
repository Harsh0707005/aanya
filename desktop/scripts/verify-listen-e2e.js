'use strict';

/**
 * Real end-to-end check of listening: the real recorder and controller in
 * Electron against a running aanya server.
 *
 *   AANYA_E2E_URL=http://127.0.0.1:8019 AANYA_E2E_TOKEN=... \
 *     npx electron scripts/verify-listen-e2e.js [seconds]
 *
 * Listens for the given time (play or say something meanwhile), stops, waits
 * for the notes, and prints the finished conversation.
 */

const { app, BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences } = require('electron');
const os = require('os');
const path = require('path');
const fs = require('fs');
const { createListenRecorder } = require('../lib/listen-recorder');
const { createListenMode } = require('../lib/listen-mode');

const seconds = Number(process.argv[2] || 15);
const baseUrl = process.env.AANYA_E2E_URL;
const token = process.env.AANYA_E2E_TOKEN;

app.on('window-all-closed', () => { /* the recorder window closing must not end the run */ });

app.whenReady().then(async () => {
  if (app.dock) app.dock.hide();
  const rec = createListenRecorder({ BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences, desktopDir: path.join(__dirname, '..') });
  const realStart = rec.start;
  rec.start = (o) => realStart({ ...o, minPieceMs: 6000, maxPieceMs: 9000 });
  const phases = [];
  const ctl = createListenMode({
    recorder: rec, getAuth: () => ({ baseUrl, token }),
    spoolDir: fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-listen-e2e-')),
    onChange: (s) => { if (phases[phases.length - 1] !== s.phase) { phases.push(s.phase); console.error('[phase]', s.phase, s.error || ''); } },
    resumeAfterMs: 3600000,
  });
  const started = await ctl.start({ title: '' });
  console.error('[start]', JSON.stringify(started));
  if (!started.ok) { app.exit(1); return; }
  await new Promise((r) => setTimeout(r, seconds * 1000));
  const stopped = await ctl.stop();
  console.error('[stop]', JSON.stringify(stopped));
  const end = Date.now() + 180000;
  while (Date.now() < end && !['ready', 'failed'].includes(ctl.status().phase)) await new Promise((r) => setTimeout(r, 500));
  const res = await fetch(`${baseUrl}/listen/sessions/${started.id}`, { headers: { Authorization: `Bearer ${token}` } });
  const row = await res.json();
  const audio = await fetch(`${baseUrl}/listen/sessions/${started.id}/audio`, { headers: { Authorization: `Bearer ${token}` } });
  console.log(JSON.stringify({ phases, id: started.id, status: row.status, title: row.title, summary: row.summary,
    notes: row.notes, lines: row.lines, progress: row.progress, has_audio: row.has_audio,
    audio_status: audio.status, audio_bytes: (await audio.arrayBuffer()).byteLength }, null, 1));
  app.exit(0);
});
