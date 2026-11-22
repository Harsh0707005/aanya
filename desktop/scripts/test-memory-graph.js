#!/usr/bin/env node
'use strict';
// The memory map's pure parts: layout, label picking, dot size.
const assert = require('assert');
const G = require('../renderer/memory-graph.js');

let n = 0;
function test(name, fn) { fn(); n++; console.log('  ok  ' + name); }

function sample(count) {
  const nodes = [], edges = [];
  for (let i = 0; i < count; i++) nodes.push({ id: i + 1, name: 'n' + i, facts: i % 7, links: i % 5 });
  for (let i = 1; i < count; i++) edges.push({ source: i + 1, target: 1 + Math.floor(i / 3), labels: ['x'] });
  return { nodes, edges };
}
function settle(layout, max) { let i = 0; while (!layout.settled() && i < max) { layout.step(); i++; } return i; }

test('layout settles and no two dots overlap', () => {
  const s = sample(120);
  const L = G.createLayout(s.nodes, s.edges);
  const steps = settle(L, 3000);
  assert.ok(L.settled(), 'did not settle in 3000 steps');
  assert.ok(steps > 0);
  let overlaps = 0;
  for (let i = 0; i < L.nodes.length; i++) for (let j = i + 1; j < L.nodes.length; j++) {
    const a = L.nodes[i], b = L.nodes[j];
    if (Math.hypot(a.x - b.x, a.y - b.y) < a.r + b.r - 1) overlaps++;
  }
  assert.strictEqual(overlaps, 0);
  L.nodes.forEach((p) => assert.ok(Number.isFinite(p.x) && Number.isFinite(p.y)));
});

test('same input gives the same picture', () => {
  const a = G.createLayout(sample(40).nodes, sample(40).edges);
  const b = G.createLayout(sample(40).nodes, sample(40).edges);
  settle(a, 3000); settle(b, 3000);
  a.nodes.forEach((p, i) => { assert.strictEqual(p.x, b.nodes[i].x); assert.strictEqual(p.y, b.nodes[i].y); });
});

test('things that are linked gather together', () => {
  // Two groups of 12, each fully tied to its own centre, with one tie between the centres.
  const nodes = [], edges = [];
  for (let i = 1; i <= 24; i++) nodes.push({ id: i, name: 'n' + i, facts: 1, links: 1 });
  for (let i = 2; i <= 12; i++) edges.push({ source: 1, target: i });
  for (let i = 14; i <= 24; i++) edges.push({ source: 13, target: i });
  edges.push({ source: 1, target: 13 });
  const L = G.createLayout(nodes, edges); settle(L, 3000);
  const d = (a, b) => Math.hypot(L.byId[a].x - L.byId[b].x, L.byId[a].y - L.byId[b].y);
  let own = 0, other = 0;
  for (let i = 2; i <= 12; i++) { own += d(i, 1); other += d(i, 13); }
  assert.ok(own < other, `own centre ${own.toFixed(0)} should be nearer than the other ${other.toFixed(0)}`);
});

test('an edge to a dot that is not there is ignored', () => {
  const L = G.createLayout([{ id: 1, name: 'a' }, { id: 2, name: 'b' }], [{ source: 1, target: 99 }, { source: 1, target: 2 }]);
  assert.strictEqual(L.links.length, 1);
});

test('dot size grows with what is known and stays in range', () => {
  const small = G.radiusFor({ facts: 0, links: 0 }, 100), big = G.radiusFor({ facts: 90, links: 5 }, 100);
  assert.ok(small < big);
  assert.ok(small >= 4 && big <= 22);
  assert.ok(G.radiusFor({ facts: 9999, links: 9999 }, 10) <= 22);
});

test('labels never overlap; the more important one wins', () => {
  const items = [
    { id: 1, x: 100, y: 100, r: 6, w: 80, priority: 5 },
    { id: 2, x: 110, y: 104, r: 6, w: 80, priority: 50 },
    { id: 3, x: 400, y: 100, r: 6, w: 80, priority: 1 },
  ];
  assert.deepStrictEqual(G.pickLabels(items, 14).slice().sort(), [2, 3]);
});

console.log(`memory map: ${n} checks passed`);
