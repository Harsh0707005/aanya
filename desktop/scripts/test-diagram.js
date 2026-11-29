'use strict';
// Drawings in the chat: parsing, drawing and the markdown fence hook.
const assert = require('assert');
global.window = global;
const D = require('../renderer/diagram.js');
require('../renderer/markdown.js');
const M = global.AanyaMarkdown;

let n = 0;
function t(name, fn) { fn(); n++; console.log('ok -', name); }
const esc = (s) => M.escapeHtml(s);

t('flow: shapes, labels, chains and colours parse', () => {
  const g = D._parseFlow('graph LR\nA[Start] --> B{Ready?}\nB -- yes --> C(Go)\nB -->|no| D((Wait)):::red\nC --> E[(Store)]');
  assert.strictEqual(g.dir, 'LR');
  assert.strictEqual(g.nodes.get('B').shape, 'diamond');
  assert.strictEqual(g.nodes.get('C').shape, 'round');
  assert.strictEqual(g.nodes.get('D').shape, 'circle');
  assert.strictEqual(g.nodes.get('D').color, 8);
  assert.strictEqual(g.nodes.get('E').shape, 'db');
  assert.deepStrictEqual(g.edges.map((e) => e.label), ['', 'yes', 'no', '']);
});

t('flow: a chain and a state diagram read as expected', () => {
  const g = D._parseFlow('A --> B --> C');
  assert.strictEqual(g.edges.length, 2);
  const s = D._parseFlow('stateDiagram-v2\n[*] --> Idle\nIdle --> Busy: start\nBusy --> [*]');
  assert.ok(s.state);
  assert.ok(s.nodes.has('__start') && s.nodes.has('__end'));
  assert.strictEqual(s.edges[1].label, 'start');
});

t('flow: draws, including a loop back and a skipped layer', () => {
  const html = D.render('flow', esc('A[Plan] --> B[Build]\nB --> C{Pass?}\nC -- no --> B\nC -- yes --> D[Ship]\nA --> D'));
  assert.ok(html.includes('<svg'));
  assert.ok(html.includes('Plan') && html.includes('Ship'));
  assert.ok(!/NaN|undefined/.test(html));
});

t('flow: a self loop and a lone node still draw', () => {
  assert.ok(D.render('flow', esc('A --> A')).includes('<svg'));
  assert.ok(D.render('flow', esc('A[Only]')).includes('Only'));
});

t('flow: text is escaped, never markup', () => {
  const html = D.render('flow', esc('A["<img src=x onerror=alert(1)>"] --> B'));
  assert.ok(!html.includes('<img'));
});

t('sequence: parses mermaid and plain arrows', () => {
  const html = D.render('sequence', esc('participant U as User\nU -> S: ask\nS --> U: answer\nNote over U,S: done'));
  assert.ok(html.includes('User') && html.includes('answer') && html.includes('done'));
  assert.ok(D.render('mermaid', esc('sequenceDiagram\nA->>B: hi\nB-->>A: yo')).includes('<svg'));
});

t('chart: bar, line, pie and donut draw', () => {
  const bar = D.render('chart', esc('type: bar\ntitle: Sales\nQ1: 12\nQ2: 18\nQ3: 9'));
  assert.ok(bar.includes('dg-bar') && bar.includes('Sales'));
  const multi = D.render('chart', esc('type: line\nlabels: Jan, Feb, Mar\nseries A: 1, 2, 3\nseries B: 3, 2, 1'));
  assert.ok(multi.includes('dg-lineplot'));
  assert.ok(D.render('chart', esc('type: pie\nA: 30\nB: 70')).includes('dg-slice'));
  assert.ok(D.render('chart', esc('type: donut\nA: 30\nB: 70')).includes('total'));
  assert.ok(D.render('mermaid', esc('pie title Pets\n"Dogs" : 4\n"Cats" : 2')).includes('Pets'));
});

t('chart: numbers with units and bad data are handled', () => {
  assert.ok(D.render('chart', esc('type: hbar\nunit: $\nA: $1,200\nB: $800')).includes('dg-bar'));
  assert.strictEqual(D.render('chart', esc('type: bar\nnothing here')), null);
});

t('unparseable input falls back (null), unknown language is ignored', () => {
  assert.strictEqual(D.render('flow', ''), null);
  assert.strictEqual(D.render('python', 'x'), null);
  assert.strictEqual(D.render('mermaid', esc('journey\n a')), null);
});

t('markdown: a diagram fence becomes a drawing, a broken one stays code', () => {
  const ok = M.renderMarkdownLite('Here:\n```flow\nA --> B\n```\nDone');
  assert.ok(ok.includes('dg-wrap') && !ok.includes('md-code-wrap'));
  const bad = M.renderMarkdownLite('```flow\n\n```');
  assert.ok(bad.includes('md-code-wrap'));
  const plain = M.renderMarkdownLite('```js\nA --> B\n```');
  assert.ok(plain.includes('md-code-wrap') && !plain.includes('dg-wrap'));
});

t('markdown: an unfinished diagram fence shows a placeholder while it streams', () => {
  const half = M.renderMarkdownLite('```flow\nA --> B\nB --');
  assert.ok(half.includes('dg-pending'));
});

t('a big graph stays within limits and draws without NaN', () => {
  const lines = [];
  for (let i = 0; i < 30; i++) lines.push(`N${i} --> N${(i * 7 + 3) % 30}\nN${i} --> N${(i + 1) % 30}`);
  const html = D.render('flow', esc(lines.join('\n')));
  assert.ok(html.includes('<svg') && !/NaN/.test(html));
});

const S = require('../renderer/diagram-stream.js');
const FLOW = '```flow\nA --> B\n```';

t('stream: text is held at a drawing still being made', () => {
  const text = 'Before.\n```draw\nflow\nsteps\n```\nAfter the drawing.';
  const r = S.apply(text, {});
  assert.strictEqual(r.waiting, 0);
  assert.ok(r.text.includes('Before.') && !r.text.includes('After the drawing'));
});

t('stream: a ready drawing takes its marker place and the text carries on', () => {
  const text = 'Before.\n```draw\nflow\nsteps\n```\nAfter.';
  const r = S.apply(text, { 0: { md: FLOW } });
  assert.strictEqual(r.waiting, -1);
  assert.ok(r.text.includes('```flow') && r.text.includes('After.') && !r.text.includes('```draw'));
});

t('stream: two drawings wait one after the other; a failed one is dropped', () => {
  const text = 'a\n```draw\nflow\none\n```\nb\n```draw\nchart\ntwo\n```\nc';
  assert.strictEqual(S.apply(text, { 0: { md: FLOW } }).waiting, 1);
  const r = S.apply(text, { 0: { md: FLOW }, 1: { failed: true } });
  assert.strictEqual(r.waiting, -1);
  assert.ok(r.text.includes('c') && !r.text.includes('chart'));
});

t('stream: a drawing still arriving (no closing fence) is left as text', () => {
  const r = S.apply('x\n```draw\nflow\nhalf', {});
  assert.strictEqual(r.waiting, -1);
  assert.ok(r.text.endsWith('half'));
});

t('stream: reveal never stops inside a drawing', () => {
  const text = 'Hi.\n```flow\nA --> B\n```\nDone.';
  const a = text.indexOf('```flow');
  assert.strictEqual(S.atomicEnd(text, a + 5), a + '```flow\nA --> B\n```'.length);
  assert.strictEqual(S.atomicEnd(text, 2), 2);
});

t('markdown: a draw block shows a placeholder', () => {
  const h = M.renderMarkdownLite('```draw\nsequence\nwho talks\n```');
  assert.ok(h.includes('dg-pending') && h.includes('sequence diagram'));
});

t('a long left-to-right chain runs down instead of off the side, and nothing falls outside the frame', () => {
  const chain = 'flowchart LR\n' + Array.from({ length: 8 }, (_, i) => `N${i}[Step ${i}] -- label ${i} --> N${i + 1}[Step ${i + 1}]`).join('\n')
    + '\nS[(Shared)] -.-> N1\nS -.-> N5';
  const html = D.render('flow', esc(chain));
  const vb = /viewBox="0 0 (\d+) (\d+)"/.exec(html);
  const W = +vb[1]; const H = +vb[2];
  assert.ok(H > W, `taller than wide: ${W}x${H}`);
  const nums = [...html.matchAll(/ (?:x|cx)="(-?[\d.]+)"/g)].map((m) => +m[1]);
  assert.ok(nums.every((x) => x >= 0 && x <= W), 'every x inside the frame');
  const ys = [...html.matchAll(/ (?:y|cy)="(-?[\d.]+)"/g)].map((m) => +m[1]);
  assert.ok(ys.every((y) => y >= 0 && y <= H), 'every y inside the frame');
  const paths = [...html.matchAll(/<path class="dg-edge[^"]*" d="([^"]+)"/g)].flatMap((m) => m[1].match(/-?\d+(?:\.\d+)?/g).map(Number));
  assert.ok(paths.every((v) => v >= -1 && v <= Math.max(W, H) + 1), 'every edge point inside the frame');
});

t('a drawing carries a signature so repaints leave a zoomed one alone', () => {
  const a = D.render('flow', esc('A --> B'));
  const b = D.render('flow', esc('A --> B'));
  const c = D.render('flow', esc('A --> C'));
  const sg = (h) => /data-sig="([^"]+)"/.exec(h)[1];
  assert.strictEqual(sg(a), sg(b));
  assert.notStrictEqual(sg(a), sg(c));
});

t('braces written as numeric entities draw as braces', () => {
  for (const src of ['A["&#123;q0&#125; start"] --> B', 'A["&amp;#123;q0&amp;#125; start"] --> B']) {
    const html = D.render('flow', esc(src));
    assert.ok(html.includes('{q0}'), 'brace text present');
    assert.ok(!html.includes('#123'), 'no raw entity');
  }
});

console.log(`\n${n} passed`);
