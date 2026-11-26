// node scripts/test-turn-stream.js
'use strict';
const assert = require('assert');
const { createTurnStreams } = require('../lib/turn-stream');

function rig(opts = {}) {
  const sent = []; const timers = []; const out = [];
  let open = opts.open !== false; let clock = 1000;
  const fallbackCalls = [];
  const ts = createTurnStreams({
    startTurn: opts.startTurn || (async () => ({ ok: true, status: 200, text: '{}' })),
    sendWs: (m) => { sent.push(m); return true; },
    wsOpen: () => open,
    fallback: async (a) => { fallbackCalls.push(a); a.onEvent({ type: 'answer', answer: 'via http' }); a.onEvent({ type: 'done' }); },
    now: () => clock,
    setTimer: (fn, ms) => { const t = { fn, ms, dead: false }; timers.push(t); return t; },
    clearTimer: (t) => { if (t) t.dead = true; },
  });
  return {
    ts, sent, timers, out, fallbackCalls,
    setOpen: (v) => { open = v; }, tick: (ms) => { clock += ms; },
    fire: () => { for (const t of timers.splice(0)) if (!t.dead) t.fn(); },
    run: (extra = {}) => ts.start({ requestId: 'r1', conversationId: 'c1', body: { text: 'hi', conversation_id: 'c1' }, onEvent: (e) => out.push(e), ...extra }),
  };
}
const turnIdOf = (r, body) => body.turn_id;
const frame = (turn_id, seq, event) => ({ type: 'turn', turn_id, seq, event });

(async () => {
  // 1. normal turn: events in order, promise resolves at done, start body carries the id
  {
    let body;
    const r = rig({ startTurn: async (b) => { body = b; return { ok: true, status: 200 }; } });
    const p = r.run();
    await Promise.resolve(); await Promise.resolve();
    const id = body.turn_id;
    assert.ok(/^turn-[0-9a-f]{24}$/.test(id) && body.text === 'hi');
    assert.strictEqual(r.ts.onWsEvent({ type: 'task', task_id: 't1' }), false, 'other frames are not ours');
    r.ts.onWsEvent(frame(id, 1, { type: 'reply_delta', text: 'He' }));
    r.ts.onWsEvent(frame(id, 2, { type: 'answer', answer: 'Hello' }));
    r.ts.onWsEvent(frame(id, 2, { type: 'answer', answer: 'Hello' }));   // a repeat is ignored
    r.ts.onWsEvent(frame(id, 3, { type: 'done' }));
    await p;
    assert.deepStrictEqual(r.out.map((e) => e.type), ['reply_delta', 'answer', 'done']);
    assert.strictEqual(r.ts._active(), 0);
    assert.strictEqual(r.fallbackCalls.length, 0);
  }
  // 2. events that beat the start request's own answer are not lost
  {
    let release; let body;
    const r = rig({ startTurn: (b) => { body = b; return new Promise((res) => { release = () => res({ ok: true, status: 200 }); }); } });
    const p = r.run();
    await Promise.resolve();
    r.ts.onWsEvent(frame(body.turn_id, 1, { type: 'answer', answer: 'fast' }));
    r.ts.onWsEvent(frame(body.turn_id, 2, { type: 'done' }));
    release(); await p;
    assert.deepStrictEqual(r.out.map((e) => e.type), ['answer', 'done']);
  }
  // 3. a gap: later events are held, the gap is asked for, order is restored
  {
    let body;
    const r = rig({ startTurn: async (b) => { body = b; return { ok: true, status: 200 }; } });
    const p = r.run(); await Promise.resolve(); await Promise.resolve();
    const id = body.turn_id;
    r.ts.onWsEvent(frame(id, 1, { type: 'reply_delta', text: 'a' }));
    r.ts.onWsEvent(frame(id, 3, { type: 'reply_delta', text: 'c' }));
    assert.deepStrictEqual(r.sent, [{ type: 'turn_resume', turn_id: id, after: 1 }]);
    assert.deepStrictEqual(r.out.map((e) => e.text), ['a']);
    r.ts.onWsEvent(frame(id, 2, { type: 'reply_delta', text: 'b' }));
    assert.deepStrictEqual(r.out.map((e) => e.text), ['a', 'b', 'c']);
    r.ts.onWsEvent(frame(id, 4, { type: 'done' })); await p;
  }
  // 4. socket drops and returns: resume from the last event seen; batches chain
  {
    let body;
    const r = rig({ startTurn: async (b) => { body = b; return { ok: true, status: 200 }; } });
    const p = r.run(); await Promise.resolve(); await Promise.resolve();
    const id = body.turn_id;
    r.ts.onWsEvent(frame(id, 1, { type: 'activity', text: 'x' }));
    r.ts.onWsState('closed');
    assert.strictEqual(r.timers.length, 1, 'gives up only after a long time offline');
    r.ts.onWsState('open');
    assert.deepStrictEqual(r.sent.pop(), { type: 'turn_resume', turn_id: id, after: 1 });
    r.ts.onWsEvent(frame(id, 2, { type: 'answer', answer: 'ok' }));
    r.tick(1000);
    r.ts.onWsEvent({ type: 'turn', turn_id: id, resumed: true, upto: 2, latest: 3, done: true });
    assert.deepStrictEqual(r.sent.pop(), { type: 'turn_resume', turn_id: id, after: 2 }, 'asks for the rest');
    r.ts.onWsEvent(frame(id, 3, { type: 'done' })); await p;
    r.fire();   // the offline timer was cancelled: nothing more is reported
    assert.deepStrictEqual(r.out.map((e) => e.type), ['activity', 'answer', 'done']);
  }
  // 5. offline too long, or the server no longer knows the turn: reported as cut off
  {
    let body;
    const r = rig({ startTurn: async (b) => { body = b; return { ok: true, status: 200 }; } });
    const p = r.run(); await Promise.resolve(); await Promise.resolve();
    r.ts.onWsState('closed'); r.fire(); await p;
    assert.deepStrictEqual(r.out.map((e) => [e.type, e.reason]), [['closed', 'network']]);
    const r2 = rig({ startTurn: async (b) => { body = b; return { ok: true, status: 200 }; } });
    const p2 = r2.run(); await Promise.resolve(); await Promise.resolve();
    r2.ts.onWsEvent({ type: 'turn', turn_id: body.turn_id, gone: true }); await p2;
    assert.strictEqual(r2.out[0].reason, 'network');
  }
  // 6. socket not open, or the route does not exist: the HTTP stream is used
  {
    const r = rig({ open: false }); await r.run();
    assert.strictEqual(r.fallbackCalls.length, 1);
    assert.deepStrictEqual(r.out.map((e) => e.type), ['answer', 'done']);
    let calls = 0;
    const r2 = rig({ startTurn: async () => { calls += 1; return { ok: false, status: 404, text: '' }; } });
    await r2.run(); await r2.run({ requestId: 'r2' });
    assert.strictEqual(r2.fallbackCalls.length, 2);
    assert.strictEqual(calls, 1, 'an old server is not asked again for a while');
    // an ordinary 404 (not a missing route) does not switch the feature off
    let c3 = 0;
    const r3 = rig({ startTurn: async () => { c3 += 1; return { ok: false, status: 404, text: '{"detail":"No such conversation"}' }; } });
    await r3.run(); await r3.run({ requestId: 'r2' });
    assert.strictEqual(c3, 2);
  }
  // 7. refused (429): same two events as the HTTP stream, and no second attempt
  {
    const r = rig({ startTurn: async () => ({ ok: false, status: 429, text: '{"error":"quota_exceeded"}' }) });
    await r.run();
    assert.deepStrictEqual(r.out.map((e) => [e.type, e.status]), [['error', 429], ['closed', undefined]]);
    assert.strictEqual(r.fallbackCalls.length, 0);
  }
  // 8. no answer to the start request: never sent twice; events win if they come
  {
    let body;
    const r = rig({ startTurn: async (b) => { body = b; throw new Error('socket hang up'); } });
    const p = r.run(); await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
    assert.strictEqual(r.fallbackCalls.length, 0, 'not sent again by another route');
    r.ts.onWsEvent(frame(body.turn_id, 1, { type: 'answer', answer: 'it did arrive' }));
    r.fire();   // the wait ends: the turn is alive, so nothing is reported
    r.ts.onWsEvent(frame(body.turn_id, 2, { type: 'done' })); await p;
    assert.deepStrictEqual(r.out.map((e) => e.type), ['answer', 'done']);
    const r2 = rig({ startTurn: async () => { throw new Error('socket hang up'); } });
    const p2 = r2.run(); await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
    r2.fire(); await p2;
    assert.deepStrictEqual(r2.out.map((e) => [e.type, e.reason]), [['closed', 'network']]);
  }
  // 9. abort
  {
    const r = rig(); const p = r.run(); await Promise.resolve(); await Promise.resolve();
    assert.strictEqual(r.ts.abort('r1'), true); await p;
    assert.deepStrictEqual(r.out, [{ type: 'closed', reason: 'abort' }]);
  }
  console.log('turn-stream: 9 cases passed');
})().catch((e) => { console.error(e); process.exit(1); });
