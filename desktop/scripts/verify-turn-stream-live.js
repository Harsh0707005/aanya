#!/usr/bin/env node
'use strict';
// Runs real chat turns against a running aanya server through the app's own
// socket client and turn handler: once normally, once with the socket cut in
// the middle of the reply. Usage:
//   node scripts/verify-turn-stream-live.js --server http://127.0.0.1:8017
const fs = require('fs');
const path = require('path');
const { createWsClient } = require('../lib/wsclient');
const { createTurnStreams } = require('../lib/turn-stream');
const { streamAsk } = require('../lib/sse');

const arg = (n, d) => { const i = process.argv.indexOf(`--${n}`); return i === -1 ? d : process.argv[i + 1]; };
const SERVER = arg('server', 'http://127.0.0.1:8017');
const env = fs.readFileSync(path.join(__dirname, '..', '..', '.env'), 'utf8');
const TOKEN = (/^AANYA_API_TOKEN=(.*)$/m.exec(env) || [])[1].trim().replace(/^["']|["']$/g, '');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let turns;
  let fellBack = 0;
  const states = [];
  const ws = createWsClient({
    getSettings: () => ({ serverUrl: SERVER, token: TOKEN }),
    authState: { status: 'ok' },
    onState: (s) => { states.push(s.state); if (turns) turns.onWsState(s.state); },
    onEvent: (ev) => { if (turns) turns.onWsEvent(ev); },
  });
  turns = createTurnStreams({
    startTurn: async (body) => {
      const res = await fetch(`${SERVER}/ask/start`, { method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${TOKEN}` }, body: JSON.stringify(body) });
      return { ok: res.ok, status: res.status, text: await res.text() };
    },
    sendWs: (m) => ws.send(m),
    wsOpen: () => ws.isOpen(),
    fallback: (a) => { fellBack += 1; return streamAsk({ url: `${SERVER}/ask/stream`, token: TOKEN, body: a.body, signal: a.signal, onEvent: a.onEvent }); },
  });
  ws.connect();
  for (let i = 0; i < 50 && !ws.isOpen(); i++) await sleep(100);
  if (!ws.isOpen()) throw new Error('socket did not open');

  const run = async (label, text, cutAfterFirstDelta) => {
    const got = []; let cut = false; let reply = '';
    const t0 = Date.now(); let first = 0;
    await turns.start({
      requestId: label, conversationId: '', body: { text },
      onEvent: (e) => {
        got.push(e.type);
        if (e.type === 'reply_start') reply = '';
        if (e.type === 'reply_delta') {
          reply += e.text; if (!first) first = Date.now() - t0;
          if (cutAfterFirstDelta && !cut) { cut = true; ws.nudge(); }   // drop the socket mid-reply
        }
        if (e.type === 'answer') got.answer = e.answer;
      },
    });
    const counts = got.reduce((m, k) => { m[k] = (m[k] || 0) + 1; return m; }, {});
    console.log(`${label}: first text ${first} ms, total ${Date.now() - t0} ms, events ${JSON.stringify(counts)}`);
    console.log(`  answer ends: ${JSON.stringify(String(got.answer || '').slice(-60))}`);
    console.log(`  streamed text matches answer start: ${String(got.answer || '').replace(/\s+/g, ' ').startsWith(reply.replace(/\s+/g, ' ').slice(0, 40))}`);
    if (!got.includes('answer') || !got.includes('done')) throw new Error(`${label}: turn did not finish`);
    return { cut };
  };
  await run('normal', 'Count from one to thirty in words, separated by commas. Nothing else.');
  const r = await run('socket-cut', 'Count from one to forty in words, separated by commas. Nothing else.', true);
  console.log(`socket was cut mid-reply: ${r.cut}; states seen: ${[...new Set(states)].join(', ')}; used the HTTP stream: ${fellBack} time(s)`);
  ws.disconnect();
  process.exit(0);
})().catch((e) => { console.error('FAILED', e); process.exit(1); });
