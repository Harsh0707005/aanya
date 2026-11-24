'use strict';

/**
 * Real-Electron check of the listening recorder: the real hidden window, the
 * real microphone and the computer's real sound, short pieces written to a
 * folder.
 *
 *   npx electron scripts/verify-listen-electron.js <outDir> [seconds] [pieceSeconds]
 *
 * Prints what was captured (which tracks, each piece's size, loudness and
 * whether speech was detected in it). Play something on the computer while it
 * runs to see the system track fill.
 */

const { app, BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences } = require('electron');
const fs = require('fs');
const path = require('path');
const { createListenRecorder } = require('../lib/listen-recorder');

const outDir = path.resolve(process.argv[2] || '.');
const seconds = Number(process.argv[3] || 12);
const pieceS = Number(process.argv[4] || 5);

app.whenReady().then(async () => {
  if (app.dock) app.dock.hide();
  fs.mkdirSync(outDir, { recursive: true });
  const rec = createListenRecorder({ BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences, desktopDir: path.join(__dirname, '..') });
  const pieces = [];
  const peaks = { mic: 0, system: 0 };
  const started = await rec.start({
    minPieceMs: pieceS * 1000, maxPieceMs: pieceS * 1500,
    onPiece: (meta, buf) => {
      const name = `${meta.source}-${String(meta.seq).padStart(5, '0')}.webm`;
      fs.writeFileSync(path.join(outDir, name), buf);
      pieces.push({ ...meta, bytes: buf.length, name });
    },
    onLevel: (l) => { for (const k of Object.keys(l)) peaks[k] = Math.max(peaks[k] || 0, l[k]); },
    onEnded: (i) => console.error('[ended]', JSON.stringify(i)),
  });
  console.error('[started]', JSON.stringify(started));
  if (!started.ok) { console.log(JSON.stringify({ started }, null, 1)); app.exit(1); return; }
  setTimeout(async () => {
    const stopped = await rec.stop();
    console.log(JSON.stringify({ started, stopped, peaks, pieces }, null, 1));
    app.exit(0);
  }, seconds * 1000);
});
