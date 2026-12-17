// A stand-in for aanya's server, enough to use a chat on an emulator. No real
// account, no real data. Used by .github/workflows/mobile-android-check.yml.
const http = require('http');
const user = { id: 'u1', email: 'sam@example.test', display_name: 'Sam', status: 'active' };
const chats = new Map();
const LONG = ['Here is a plan for the week.', '', '- **Monday**: long walk and an early night', '- **Tuesday**: groceries, then cook for two days', '- **Wednesday**: call the bank', '',
  ...Array.from({ length: 8 }, (_, i) => `Paragraph ${i + 1}. ` + 'This is ordinary text that runs over several lines on a phone. '.repeat(3) + '\n')].join('\n');
// A chat with plenty in it already, as people have.
chats.set('old', Array.from({ length: 14 }, (_, i) => ({ id: 100 + i, query: `Earlier question ${i + 1}`, response: LONG, created_at: new Date(Date.now() - (20 - i) * 3600e3).toISOString() })));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

http.createServer(async (req, res) => {
  let body = '';
  for await (const c of req) body += c;
  const path = req.url.split('?')[0];
  console.log(req.method, req.url);
  const json = (o) => { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify(o)); };
  if (path === '/auth/whoami') return json({ user });
  if (path === '/conversations' && req.method === 'POST') {
    const id = `c${chats.size + 1}`;
    chats.set(id, []);
    return json({ id, title: 'Chat' });
  }
  if (path === '/conversations') return json({ conversations: [...chats.keys()].map((id) => ({ id, title: `Chat ${id}`, updated_at: new Date().toISOString() })) });
  const m = /^\/conversations\/([^/]+)\/messages$/.exec(path);
  if (m) return json({ messages: chats.get(m[1]) || [], processing: false, has_more: false });
  if (path === '/ask/stream') {
    const ask = JSON.parse(body);
    const text = /long/i.test(ask.text) ? LONG : `You said: ${ask.text}`;
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const send = (o) => res.write(`data: ${JSON.stringify(o)}\n\n`);
    await wait(1200);
    send({ type: 'reply_start' });
    for (const part of text.match(/[\s\S]{1,60}/g)) { send({ type: 'reply_delta', text: part }); await wait(40); }
    const list = chats.get(ask.conversation_id) || [];
    list.push({ id: Date.now() % 1e9, query: ask.text, response: text, created_at: new Date().toISOString() });
    chats.set(ask.conversation_id, list);
    send({ type: 'answer', answer: text });
    if (/later/i.test(ask.text)) {
      // A helper whose long result comes in after the reply.
      send({ type: 'task', task_id: 't1', status: 'started', title: 'Look it up' });
      await wait(6000);
      send({ type: 'task', task_id: 't1', status: 'done', result: LONG });
      Object.assign(list[list.length - 1], { outcome: LONG, outcome_at: new Date().toISOString() });
    }
    await wait(1500);
    send({ type: 'done' });
    return res.end();
  }
  json({});
}).listen(8099, () => console.log('mock server on 8099'));
