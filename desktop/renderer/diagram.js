/**
 * Drawings in the chat: flowcharts, state diagrams, entity maps, sequence
 * diagrams and charts, drawn as SVG from a small text description.
 *
 * Why our own: the window's content policy only lets in scripts and styles
 * from the app itself, so a diagram library from the web cannot load, and a
 * bundled one would draw inline styles the policy blocks. This file builds
 * plain SVG whose colours come from classes in diagram.css, so it follows the
 * light/dark theme with no script running after the fact.
 *
 * render(kind, source) takes the text written inside a code fence and returns
 * an HTML string, or null when it can't be drawn (the chat then shows the text
 * as an ordinary code block, so nothing is lost).
 *
 *   flow      A[Start] --> B{Ready?}      (also accepts mermaid flowchart /
 *             B -- yes --> C(Go)           stateDiagram text)
 *   sequence  A -> B: message             (also accepts sequenceDiagram text)
 *   chart     type: bar | hbar | line | area | pie | donut, then data lines
 *
 * Text arrives HTML-escaped (the markdown renderer escapes before it looks for
 * fences), so it is unescaped on the way in and escaped again on the way out.
 */
(function (root) {
  'use strict';

  const FONT = 13;
  const LINE_H = 18;

  function numericEntities(s) {
    return s.replace(/&#(x[0-9a-f]+|\d+);/gi, (m, n) => {
      const code = n[0] === 'x' || n[0] === 'X' ? parseInt(n.slice(1), 16) : parseInt(n, 10);
      return code > 0 && code < 0x110000 ? String.fromCodePoint(code) : m;
    });
  }
  function unescapeHtml(s) {
    // Numeric entities (a brace written as &#123;) are decoded before and after
    // the &amp; step, so a doubly escaped one (&amp;#123;) comes out as a brace too.
    const t = numericEntities(String(s)).replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"')
      .replace(/&amp;/g, '&');
    return numericEntities(t);
  }
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  const r1 = (n) => Math.round(n * 10) / 10;

  // --- text measuring (no DOM, so it works the same in tests) -------------
  function textWidth(s, size) {
    let w = 0;
    for (const ch of String(s)) {
      if ('il.,:;|!\'`ı'.includes(ch)) w += 0.28;
      else if ('fjrt()[]{}/\\-'.includes(ch)) w += 0.4;
      else if ('mwMW@%'.includes(ch)) w += 0.88;
      else if (/[A-Z]/.test(ch)) w += 0.66;
      else if (/[0-9]/.test(ch)) w += 0.58;
      else if (ch === ' ') w += 0.3;
      else if (ch.charCodeAt(0) > 0x2e80) w += 1.0;
      else w += 0.56;
    }
    return w * (size || FONT) * 1.04;
  }

  function wrap(text, maxChars) {
    const out = [];
    String(text).split('\n').forEach((para) => {
      const words = para.split(/\s+/).filter(Boolean);
      if (!words.length) { out.push(''); return; }
      let line = '';
      words.forEach((w) => {
        if (!line) line = w;
        else if ((line + ' ' + w).length <= maxChars) line += ' ' + w;
        else { out.push(line); line = w; }
      });
      if (line) out.push(line);
    });
    return out.length ? out : [''];
  }

  function cleanLabel(s) {
    let t = String(s == null ? '' : s).trim();
    if ((t.startsWith('"') && t.endsWith('"')) || (t.startsWith("'") && t.endsWith("'"))) t = t.slice(1, -1);
    return t.replace(/<br\s*\/?>/gi, '\n').replace(/\\n/g, '\n').replace(/<[^>]+>/g, '').trim();
  }

  const COLOR_NAMES = { ember: 0, orange: 0, blue: 1, amber: 2, yellow: 2, green: 3, teal: 4, violet: 5, purple: 5, rose: 6, pink: 6, grey: 7, gray: 7, red: 8 };

  // =======================================================================
  // flow
  // =======================================================================
  const CLOSERS = [
    ['(((', ')))', 'dcircle'], ['((', '))', 'circle'], ['([', '])', 'stadium'], ['[(', ')]', 'db'], ['[[', ']]', 'sub'],
    ['{{', '}}', 'hex'], ['[', ']', 'rect'], ['(', ')', 'round'], ['{', '}', 'diamond'], ['>', ']', 'flag'],
  ];
  const EDGE_A = /^(<-->|-->|---|==>|===|-\.->|-\.-|--x|--o|->)(\|([^|]*)\|)?/;
  const EDGE_B = /^(--|==|-\.)\s+(.+?)\s+(-->|---|==>|===|-\.->|\.->|--x|->)/;

  function parseFlow(src) {
    const g = { nodes: new Map(), edges: [], dir: 'TB', state: false };
    let startUsed = 0;
    let endUsed = 0;
    function node(id, label, shape, color) {
      let n = g.nodes.get(id);
      if (!n) { n = { id, label: null, shape: 'rect', color: null, explicit: false, order: g.nodes.size }; g.nodes.set(id, n); }
      if (label != null && label !== '') n.label = label;
      if (shape) { n.shape = shape; n.explicit = true; }
      if (color != null) n.color = color;
      return n;
    }

    function readNode(line, p, role) {
      while (line[p] === ' ') p++;
      if (line.startsWith('[*]', p)) {
        const id = role === 'target' ? '__end' : '__start';
        if (role === 'target') endUsed++; else startUsed++;
        node(id, '', id === '__end' ? 'end' : 'start');
        return { id, p: p + 3 };
      }
      const m = /^[^\s\[\](){}<>|;"'`]+/.exec(line.slice(p));
      if (!m) return null;
      const id = m[0];
      p += id.length;
      let label = null;
      let shape = null;
      const rest = line.slice(p);
      for (const [o, c, sh] of CLOSERS) {
        if (rest.startsWith(o)) {
          let end = -1;
          const q = rest[o.length];
          if (q === '"') { const e = rest.indexOf('"', o.length + 1); end = e < 0 ? -1 : rest.indexOf(c, e); }
          else end = rest.indexOf(c, o.length);
          if (end < 0) return null;
          label = cleanLabel(rest.slice(o.length, end));
          shape = sh;
          p += end + c.length;
          break;
        }
      }
      let color = null;
      const cm = /^:::([A-Za-z]+)/.exec(line.slice(p));
      if (cm) { p += cm[0].length; color = COLOR_NAMES[cm[1].toLowerCase()]; if (color === undefined) color = null; }
      node(id, label, shape, color);
      return { id, p };
    }

    const lines = String(src).split('\n');
    for (let raw of lines) {
      let line = raw.replace(/%%.*$/, '').trim();
      if (!line) continue;
      let m;
      if ((m = /^(?:graph|flowchart)\s*([A-Za-z]{2})?\s*;?$/i.exec(line))) { if (m[1]) g.dir = m[1].toUpperCase(); continue; }
      if ((m = /^direction\s*:?\s*([A-Za-z]{2})\s*;?$/i.exec(line))) { g.dir = m[1].toUpperCase(); continue; }
      if (/^stateDiagram/i.test(line)) { g.state = true; continue; }
      if (/^(subgraph|end|style|classDef|class|linkStyle|click|title|note\b|%%)/i.test(line)) continue;
      if ((m = /^([^\s:\-<>]+):::([A-Za-z]+)$/.exec(line))) { const c = COLOR_NAMES[m[2].toLowerCase()]; node(m[1], null, null, c === undefined ? null : c); continue; }
      if ((m = /^state\s+"([^"]+)"\s+as\s+(\S+)/i.exec(line))) { node(m[2], m[1], 'round'); continue; }
      // "X : description" in a state diagram labels a state.
      if (g.state && (m = /^([^\s:\-<>]+)\s*:(?!::)\s*(.+)$/.exec(line)) && !/-->|->/.test(line)) { node(m[1], cleanLabel(m[2]), 'round'); continue; }

      line = line.replace(/;+\s*$/, '');
      let trailing = '';
      if (g.state && (m = /^(.*?-->.*?)\s*:\s*([^:]+)$/.exec(line))) { line = m[1]; trailing = cleanLabel(m[2]); }

      let a = readNode(line, 0, 'source');
      if (!a) { node(cleanLabel(line).slice(0, 40) || '?', null, null); continue; }
      const chainEdges = [];
      let p = a.p;
      let guard = 0;
      while (p < line.length && guard++ < 40) {
        while (line[p] === ' ') p++;
        if (p >= line.length) break;
        const rest = line.slice(p);
        let em = EDGE_A.exec(rest);
        let label = '';
        let op;
        if (em) { op = em[1]; label = cleanLabel(em[3] || ''); p += em[0].length; }
        else if ((em = EDGE_B.exec(rest))) { op = em[3]; label = cleanLabel(em[2]); p += em[0].length; }
        else break;
        // Mermaid lets a label follow the arrow: A -->|x| B, handled above.
        const b = readNode(line, p, 'target');
        if (!b) break;
        p = b.p;
        chainEdges.push({
          from: a.id, to: b.id, label,
          dashed: op.includes('.'), thick: op[0] === '=',
          arrow: /[>xo]$/.test(op) || op === '->',
          both: op === '<-->',
        });
        a = b;
      }
      if (trailing && chainEdges.length) chainEdges[chainEdges.length - 1].label = trailing;
      chainEdges.forEach((e) => g.edges.push(e));
    }
    if (!g.nodes.size) return null;
    // A state diagram with only a start marker and no targets still reads fine.
    g.nodes.forEach((n) => { if (n.label == null) n.label = n.id; if (g.state && !n.explicit) n.shape = 'round'; });
    if (g.nodes.size > 60) return null;
    return g;
  }

  function nodeSize(n, vertical) {
    if (n.shape === 'start' || n.shape === 'end') return { w: 22, h: 22, lines: [''] };
    const maxChars = n.shape === 'diamond' ? 16 : 26;
    const lines = wrap(n.label, maxChars);
    const tw = Math.max(...lines.map((l) => textWidth(l, FONT)));
    const th = lines.length * LINE_H;
    let w = tw + 48;
    let h = th + 30;
    if (n.shape === 'diamond') { w = tw * 1.6 + 44; h = th * 1.8 + 34; }
    else if (n.shape === 'circle' || n.shape === 'dcircle') { const d = Math.max(tw + 34, th + 28, 62) + (n.shape === 'dcircle' ? 10 : 0); w = d; h = d; }
    else if (n.shape === 'stadium') { h = Math.max(h, 40); w += 12; }
    else if (n.shape === 'db') { h += 14; }
    else if (n.shape === 'hex') { w += 22; }
    if (n.shape !== 'circle' && n.shape !== 'dcircle') { w = Math.max(w, 92); h = Math.max(h, 48); }
    return { w: Math.ceil(w), h: Math.ceil(h), lines };
  }

  function layoutFlow(g) {
    const vertical = g.dir === 'TB' || g.dir === 'TD' || g.dir === 'BT';
    const ids = [...g.nodes.keys()];
    const info = new Map();
    const loopCount = new Map();
    g.edges.forEach((e) => { if (e.from === e.to) loopCount.set(e.from, (loopCount.get(e.from) || 0) + 1); });
    ids.forEach((id) => {
      const n = g.nodes.get(id);
      const s = nodeSize(n, vertical);
      const room = (loopCount.get(id) || 0) * 56;
      info.set(id, { id, n, w: s.w, h: s.h, lines: s.lines, main: vertical ? s.h : s.w, cross: (vertical ? s.w : s.h) + room, layer: 0, dummy: false });
    });

    // Cycle removal: a depth-first walk marks edges that point back up.
    const out = new Map(ids.map((i) => [i, []]));
    g.edges.forEach((e, k) => { if (e.from !== e.to && info.has(e.from) && info.has(e.to)) out.get(e.from).push([e.to, k]); });
    const state = new Map();
    const back = new Set();
    function dfs(u) {
      state.set(u, 1);
      for (const [v, k] of out.get(u)) {
        const s = state.get(v);
        if (s === 1) back.add(k);
        else if (!s) dfs(v);
      }
      state.set(u, 2);
    }
    ids.forEach((i) => { if (!state.get(i)) dfs(i); });

    // Layers by longest path over the acyclic edges.
    const dag = [];
    g.edges.forEach((e, k) => {
      if (e.from === e.to || !info.has(e.from) || !info.has(e.to)) return;
      dag.push(back.has(k) ? [e.to, e.from, k] : [e.from, e.to, k]);
    });
    const indeg = new Map(ids.map((i) => [i, 0]));
    const adj = new Map(ids.map((i) => [i, []]));
    dag.forEach(([u, v]) => { indeg.set(v, indeg.get(v) + 1); adj.get(u).push(v); });
    const queue = ids.filter((i) => indeg.get(i) === 0);
    const topo = [];
    while (queue.length) {
      const u = queue.shift();
      topo.push(u);
      adj.get(u).forEach((v) => {
        info.get(v).layer = Math.max(info.get(v).layer, info.get(u).layer + 1);
        indeg.set(v, indeg.get(v) - 1);
        if (indeg.get(v) === 0) queue.push(v);
      });
    }
    // Pull sources down next to what they feed, so a lone start doesn't float.
    const hasIn = new Set(dag.map(([, v]) => v));
    ids.forEach((i) => {
      if (hasIn.has(i)) return;
      const outs = adj.get(i);
      if (outs.length) info.get(i).layer = Math.min(...outs.map((v) => info.get(v).layer)) - 1;
    });
    const minL = Math.min(...ids.map((i) => info.get(i).layer));
    ids.forEach((i) => { info.get(i).layer -= minL; });

    // Edge chains with a placeholder node on every layer an edge passes.
    const chains = [];
    let dn = 0;
    g.edges.forEach((e, k) => {
      if (!info.has(e.from) || !info.has(e.to)) return;
      if (e.from === e.to) { chains.push({ e, k, self: true }); return; }
      const rev = back.has(k);
      const top = rev ? e.to : e.from;
      const bot = rev ? e.from : e.to;
      const path = [top];
      for (let l = info.get(top).layer + 1; !rev && l < info.get(bot).layer; l++) {
        const id = '__d' + (dn++);
        info.set(id, { id, n: null, w: 8, h: 8, lines: [], main: 8, cross: 8, layer: l, dummy: true });
        path.push(id);
      }
      path.push(bot);
      chains.push({ e, k, rev, path });
    });

    const nLayers = Math.max(...[...info.values()].map((x) => x.layer)) + 1;
    const layers = Array.from({ length: nLayers }, () => []);
    const seq = [...info.values()].sort((a, b) => (a.n ? a.n.order : 1e6) - (b.n ? b.n.order : 1e6));
    seq.forEach((x) => layers[x.layer].push(x.id));

    const up = new Map();
    const down = new Map();
    info.forEach((_, id) => { up.set(id, []); down.set(id, []); });
    chains.forEach((c) => {
      if (c.self || c.rev) return;
      for (let i = 0; i + 1 < c.path.length; i++) { down.get(c.path[i]).push(c.path[i + 1]); up.get(c.path[i + 1]).push(c.path[i]); }
    });
    const idx = () => { const m = new Map(); layers.forEach((L) => L.forEach((id, i) => m.set(id, i))); return m; };
    function sweep(order, neigh) {
      const pos = idx();
      order.forEach((li) => {
        const L = layers[li];
        const bary = new Map();
        L.forEach((id, i) => {
          const ns = neigh.get(id);
          bary.set(id, ns.length ? ns.reduce((s, v) => s + pos.get(v), 0) / ns.length : i);
        });
        L.sort((a, b) => bary.get(a) - bary.get(b));
        L.forEach((id, i) => pos.set(id, i));
      });
    }
    for (let it = 0; it < 6; it++) {
      sweep(Array.from({ length: nLayers - 1 }, (_, i) => i + 1), up);
      sweep(Array.from({ length: nLayers - 1 }, (_, i) => nLayers - 2 - i), down);
    }

    // Cross-axis positions: pack, then pull toward neighbours without overlap.
    const GAP = vertical ? 60 : 46;
    const c = new Map();
    layers.forEach((L) => {
      let x = 0;
      L.forEach((id) => { const d = info.get(id); c.set(id, x + d.cross / 2); x += d.cross + GAP; });
      const mid = (x - GAP) / 2;
      L.forEach((id) => c.set(id, c.get(id) - mid));
    });
    function relax(li, neigh) {
      const L = layers[li];
      const want = L.map((id) => {
        const ns = neigh.get(id);
        return ns.length ? ns.reduce((s, v) => s + c.get(v), 0) / ns.length : c.get(id);
      });
      const res = want.slice();
      for (let i = 1; i < L.length; i++) {
        const need = res[i - 1] + (info.get(L[i - 1]).cross + info.get(L[i]).cross) / 2 + GAP;
        if (res[i] < need) res[i] = need;
      }
      const dMean = want.reduce((s, v) => s + v, 0) / (want.length || 1);
      const rMean = res.reduce((s, v) => s + v, 0) / (res.length || 1);
      L.forEach((id, i) => c.set(id, res[i] - (rMean - dMean)));
    }
    for (let it = 0; it < 8; it++) {
      for (let li = 1; li < nLayers; li++) relax(li, up);
      for (let li = nLayers - 2; li >= 0; li--) relax(li, down);
    }

    // Main axis.
    // Room between layers for the widest edge label, so a label never lands on a box.
    let labelMain = 0;
    g.edges.forEach((e) => {
      if (!e.label) return;
      const ls = wrap(e.label, 22);
      labelMain = Math.max(labelMain, vertical ? ls.length * 15 + 8 : Math.max(...ls.map((l) => textWidth(l, 11.5))) + 14);
    });
    const LAYER_GAP = Math.max(g.edges.some((e) => e.label) ? 112 : 84, labelMain + (vertical ? 64 : 72));
    const m = new Map();
    let at = 0;
    layers.forEach((L) => {
      const th = Math.max(...L.map((id) => info.get(id).main));
      L.forEach((id) => m.set(id, at + th / 2));
      at += th + LAYER_GAP;
    });
    const totalMain = at - LAYER_GAP;

    // To x/y.
    let minX = 1e9; let minY = 1e9; let maxX = -1e9; let maxY = -1e9;
    info.forEach((d, id) => {
      let x = vertical ? c.get(id) : m.get(id);
      let y = vertical ? m.get(id) : c.get(id);
      if (g.dir === 'BT') y = totalMain - y;
      if (g.dir === 'RL') x = totalMain - x;
      d.x = x; d.y = y;
      minX = Math.min(minX, x - d.w / 2); maxX = Math.max(maxX, x + d.w / 2);
      minY = Math.min(minY, y - d.h / 2); maxY = Math.max(maxY, y + d.h / 2);
    });
    return { info, chains, vertical, back, nLayers, bounds: { minX, minY, maxX, maxY } };
  }

  function nodeColor(g, id, dagIn, dagOut) {
    const n = g.nodes.get(id);
    if (n.color != null) return n.color;
    if (n.shape === 'start' || n.shape === 'end') return 7;
    if (n.shape === 'diamond') return 2;
    if (n.shape === 'db') return 4;
    if (!dagIn.has(id) && dagOut.has(id)) return 0;
    if (dagIn.has(id) && !dagOut.has(id)) return 3;
    return 1;
  }

  function shapeSvg(d, cls) {
    const { x, y, w, h } = d;
    const x0 = r1(x - w / 2); const y0 = r1(y - h / 2);
    switch (d.n.shape) {
      case 'diamond':
        return `<polygon class="${cls}" points="${r1(x)},${y0} ${r1(x + w / 2)},${r1(y)} ${r1(x)},${r1(y + h / 2)} ${x0},${r1(y)}"/>`;
      case 'dcircle':
        return `<ellipse class="${cls}" cx="${r1(x)}" cy="${r1(y)}" rx="${r1(w / 2)}" ry="${r1(h / 2)}"/>`
          + `<ellipse class="dg-ring" cx="${r1(x)}" cy="${r1(y)}" rx="${r1(w / 2 - 6)}" ry="${r1(h / 2 - 6)}"/>`;
      case 'circle':
        return `<ellipse class="${cls}" cx="${r1(x)}" cy="${r1(y)}" rx="${r1(w / 2)}" ry="${r1(h / 2)}"/>`;
      case 'stadium':
        return `<rect class="${cls}" x="${x0}" y="${y0}" width="${w}" height="${h}" rx="${r1(h / 2)}"/>`;
      case 'round':
        return `<rect class="${cls}" x="${x0}" y="${y0}" width="${w}" height="${h}" rx="16"/>`;
      case 'hex': {
        const k = 14;
        return `<polygon class="${cls}" points="${r1(x0 + k)},${y0} ${r1(x + w / 2 - k)},${y0} ${r1(x + w / 2)},${r1(y)} ${r1(x + w / 2 - k)},${r1(y + h / 2)} ${r1(x0 + k)},${r1(y + h / 2)} ${x0},${r1(y)}"/>`;
      }
      case 'flag':
        return `<polygon class="${cls}" points="${x0},${y0} ${r1(x + w / 2)},${y0} ${r1(x + w / 2)},${r1(y + h / 2)} ${x0},${r1(y + h / 2)} ${r1(x0 + 12)},${r1(y)}"/>`;
      case 'db': {
        const ry = 7;
        return `<path class="${cls}" d="M${x0},${r1(y0 + ry)} a${r1(w / 2)},${ry} 0 0 1 ${w},0 v${r1(h - 2 * ry)} a${r1(w / 2)},${ry} 0 0 1 -${w},0 z"/>`
          + `<path class="${cls} dg-line" d="M${x0},${r1(y0 + ry)} a${r1(w / 2)},${ry} 0 0 0 ${w},0"/>`;
      }
      case 'sub':
        return `<rect class="${cls}" x="${x0}" y="${y0}" width="${w}" height="${h}" rx="6"/>`
          + `<line class="dg-line" x1="${r1(x0 + 8)}" y1="${y0}" x2="${r1(x0 + 8)}" y2="${r1(y0 + h)}"/>`
          + `<line class="dg-line" x1="${r1(x0 + w - 8)}" y1="${y0}" x2="${r1(x0 + w - 8)}" y2="${r1(y0 + h)}"/>`;
      default:
        return `<rect class="${cls}" x="${x0}" y="${y0}" width="${w}" height="${h}" rx="10"/>`;
    }
  }

  function arrowHead(px, py, dx, dy, cls) {
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len; const uy = dy / len;
    const s = 9; const wd = 4.6;
    const bx = px - ux * s; const by = py - uy * s;
    return `<polygon class="${cls}" points="${r1(px)},${r1(py)} ${r1(bx - uy * wd)},${r1(by + ux * wd)} ${r1(bx + uy * wd)},${r1(by - ux * wd)}"/>`;
  }

  function renderFlow(src) {
    const g = parseFlow(src);
    if (!g) return null;
    let L = layoutFlow(g);
    // A long chain left to right is wider than any column: let it run down instead.
    if (L.vertical === false && L.nLayers > 5 && g.dir !== 'TB-forced') { g.dir = 'TB'; L = layoutFlow(g); }
    const { info, chains, vertical, back, bounds } = L;
    const PAD = 22;
    const hasLoop = g.edges.some((e) => e.from === e.to);
    const topRoom = hasLoop && !vertical ? 62 : 0;
    const leftRoom = vertical && back.size ? 52 + 18 * back.size + 34 : 0;
    const dx = PAD + leftRoom - bounds.minX;
    const dy = PAD + topRoom - bounds.minY;
    const ext = { maxX: bounds.maxX + dx, maxY: bounds.maxY + dy };
    const loopIdx = {};
    let backIdx = 0;
    const sign = g.dir === 'BT' || g.dir === 'RL' ? -1 : 1;

    const dagIn = new Set(); const dagOut = new Set();
    g.edges.forEach((e, k) => { if (e.from !== e.to && !back.has(k)) { dagOut.add(e.from); dagIn.add(e.to); } });

    function anchor(d, towardPositive) {
      // Leaving a node along the main axis: the side facing the next layer.
      const off = (vertical ? d.h : d.w) / 2 * (towardPositive ? 1 : -1) * sign;
      return vertical ? { x: d.x, y: d.y + off } : { x: d.x + off, y: d.y };
    }

    let edgesSvg = '';
    let labelsSvg = '';
    chains.forEach((c) => {
      const e = c.e;
      const cls = 'dg-edge' + (e.dashed ? ' dg-dash' : '') + (e.thick ? ' dg-thick' : '');
      if (c.self) {
        const d = info.get(e.from);
        const k = (loopIdx[e.from] = (loopIdx[e.from] || 0) + 1);
        const out = 36 + 18 * (k - 1);
        if (vertical) {
          const x = d.x + dx + d.w / 2; const y = d.y + dy;
          edgesSvg += `<path class="${cls}" d="M${r1(x)},${r1(y - 10)} C${r1(x + out)},${r1(y - 26)} ${r1(x + out)},${r1(y + 26)} ${r1(x)},${r1(y + 10)}"/>`
            + arrowHead(x, y + 10, -1, 0, 'dg-arrow');
          if (e.label) { const lw = textWidth(e.label, 11.5) + 14; labelsSvg += labelSvg(x + out * 0.75 + lw / 2 + 4, y, e.label); ext.maxX = Math.max(ext.maxX, x + out + lw + 10); }
          else ext.maxX = Math.max(ext.maxX, x + out + 8);
        } else {
          const x = d.x + dx; const y = d.y + dy - d.h / 2;
          edgesSvg += `<path class="${cls}" d="M${r1(x - 11)},${r1(y + 1)} C${r1(x - 30)},${r1(y - out)} ${r1(x + 30)},${r1(y - out)} ${r1(x + 11)},${r1(y + 1)}"/>`
            + arrowHead(x + 11, y + 1, 0, 1, 'dg-arrow');
          if (e.label) labelsSvg += labelSvg(x, y - out * 0.75 - 12, e.label);
        }
        return;
      }
      if (c.rev) {
        // A way back to something earlier: round the outside, not through the middle.
        const a = info.get(e.from); const b = info.get(e.to);
        const k = backIdx++;
        let dpath; let lx; let ly;
        if (vertical) {
          // Round the LEFT of everything (self-loops sit on the right).
          const x1 = a.x + dx - a.w / 2; const y1 = a.y + dy; const x2 = b.x + dx - b.w / 2; const y2 = b.y + dy;
          const edge = bounds.minX + dx; const bulge = edge - 52 - 18 * k;
          dpath = `M${r1(x1)},${r1(y1)} C${r1(bulge)},${r1(y1)} ${r1(bulge)},${r1(y2)} ${r1(x2)},${r1(y2)}`;
          if (e.arrow) edgesSvg += arrowHead(x2, y2, 1, 0, 'dg-arrow');
          lx = edge - 0.75 * (edge - bulge); ly = (y1 + y2) / 2;
        } else {
          const x1 = a.x + dx; const y1 = a.y + dy + a.h / 2; const x2 = b.x + dx; const y2 = b.y + dy + b.h / 2;
          const edge = bounds.maxY + dy; const bulge = edge + 40 + 18 * k;
          dpath = `M${r1(x1)},${r1(y1)} C${r1(x1)},${r1(bulge)} ${r1(x2)},${r1(bulge)} ${r1(x2)},${r1(y2)}`;
          if (e.arrow) edgesSvg += arrowHead(x2, y2, 0, -1, 'dg-arrow');
          lx = (x1 + x2) / 2; ly = edge + 0.75 * (bulge - edge);
          ext.maxY = Math.max(ext.maxY, bulge + 22);
        }
        edgesSvg += `<path class="${cls}" d="${dpath}"/>`;
        if (e.label) labelsSvg += labelSvg(lx, ly, e.label);
        return;
      }
      const ids = c.path;
      const pts = ids.map((id, i) => {
        const d = info.get(id);
        if (i === 0) return anchor(d, true);
        if (i === ids.length - 1) return anchor(d, false);
        return { x: d.x, y: d.y };
      }).map((p) => ({ x: p.x + dx, y: p.y + dy }));
      const drawn = c.rev ? pts.slice().reverse() : pts;
      let d = `M${r1(drawn[0].x)},${r1(drawn[0].y)}`;
      for (let i = 0; i + 1 < drawn.length; i++) {
        const a = drawn[i]; const b = drawn[i + 1];
        if (vertical) {
          const k = (b.y - a.y) / 2;
          d += ` C${r1(a.x)},${r1(a.y + k)} ${r1(b.x)},${r1(b.y - k)} ${r1(b.x)},${r1(b.y)}`;
        } else {
          const k = (b.x - a.x) / 2;
          d += ` C${r1(a.x + k)},${r1(a.y)} ${r1(b.x - k)},${r1(b.y)} ${r1(b.x)},${r1(b.y)}`;
        }
      }
      // Stop the line short of the head so it doesn't poke through the tip.
      edgesSvg += `<path class="${cls}" d="${d}"/>`;
      const last = drawn[drawn.length - 1]; const prev = drawn[drawn.length - 2];
      const tdx = vertical ? 0 : last.x - prev.x; const tdy = vertical ? last.y - prev.y : 0;
      if (e.arrow) edgesSvg += arrowHead(last.x, last.y, tdx, tdy, 'dg-arrow');
      if (e.both) { const f = drawn[0]; const n = drawn[1]; edgesSvg += arrowHead(f.x, f.y, vertical ? 0 : f.x - n.x, vertical ? f.y - n.y : 0, 'dg-arrow'); }
      if (e.label) {
        let mx; let my;
        if (drawn.length > 2) { const mid = drawn[Math.floor(drawn.length / 2)]; mx = mid.x; my = mid.y; }
        else { mx = (drawn[0].x + drawn[1].x) / 2; my = (drawn[0].y + drawn[1].y) / 2; }
        labelsSvg += labelSvg(mx, my, e.label);
      }
    });

    let nodesSvg = '';
    info.forEach((d) => {
      if (d.dummy) return;
      const n = d.n;
      d.x += dx; d.y += dy;
      if (n.shape === 'start') { nodesSvg += `<circle class="dg-start" cx="${r1(d.x)}" cy="${r1(d.y)}" r="9"/>`; return; }
      if (n.shape === 'end') { nodesSvg += `<circle class="dg-endring" cx="${r1(d.x)}" cy="${r1(d.y)}" r="11"/><circle class="dg-start" cx="${r1(d.x)}" cy="${r1(d.y)}" r="6"/>`; return; }
      const ci = nodeColor(g, n.id, dagIn, dagOut);
      const cls = 'dg-node dg-c' + ci;
      nodesSvg += `<g class="dg-g">` + shapeSvg(d, cls);
      const lh = LINE_H;
      const y0 = d.y - ((d.lines.length - 1) * lh) / 2;
      nodesSvg += `<text class="dg-text" x="${r1(d.x)}" y="${r1(y0)}" text-anchor="middle" dominant-baseline="central">`
        + d.lines.map((ln, i) => `<tspan x="${r1(d.x)}" dy="${i === 0 ? 0 : lh}">${esc(ln)}</tspan>`).join('') + '</text></g>';
    });

    const W = Math.ceil(Math.max(ext.maxX, bounds.maxX + dx) + PAD + 8);
    const H = Math.ceil(Math.max(ext.maxY, bounds.maxY + dy) + PAD);
    return wrapSvg('flow', W, H, edgesSvg + nodesSvg + labelsSvg);
  }

  function labelSvg(x, y, label) {
    const lines = wrap(label, 22);
    const w = Math.max(...lines.map((l) => textWidth(l, 11.5))) + 14;
    const h = lines.length * 15 + 8;
    return `<g><rect class="dg-elabel" x="${r1(x - w / 2)}" y="${r1(y - h / 2)}" width="${r1(w)}" height="${h}" rx="7"/>`
      + `<text class="dg-etext" x="${r1(x)}" y="${r1(y - ((lines.length - 1) * 15) / 2)}" text-anchor="middle" dominant-baseline="central">`
      + lines.map((ln, i) => `<tspan x="${r1(x)}" dy="${i === 0 ? 0 : 15}">${esc(ln)}</tspan>`).join('') + '</text></g>';
  }

  function sig(str) {
    let h = 5381;
    for (let i = 0; i < str.length; i++) h = ((h * 33) ^ str.charCodeAt(i)) >>> 0;
    return h.toString(36);
  }

  function wrapSvg(kind, W, H, inner, extra) {
    return `<figure class="dg-wrap dg-${kind}" role="img" data-sig="${sig(inner)}"${extra ? ' ' + extra : ''}><div class="dg-scroll">`
      + `<svg class="dg-svg" xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">${inner}</svg></div></figure>`;
  }

  // =======================================================================
  // sequence
  // =======================================================================
  function parseSequence(src) {
    const parts = new Map();
    const msgs = [];
    function part(id, label) {
      if (!parts.has(id)) parts.set(id, { id, label: label || id, order: parts.size });
      else if (label) parts.get(id).label = label;
    }
    const ARROW = /^(.+?)\s*(<?-{1,2}>{1,2}|<?-{1,2}x|--?\)|-{1,2}>>|-{1,2})\s*([+-]?)([^:\s][^:]*?)\s*:\s*(.*)$/;
    String(src).split('\n').forEach((raw) => {
      const line = raw.replace(/%%.*$/, '').trim();
      if (!line || /^sequenceDiagram|^autonumber|^title\b|^(activate|deactivate)\b/i.test(line)) return;
      let m;
      if ((m = /^(?:participant|actor)\s+(\S+)(?:\s+as\s+(.+))?$/i.exec(line))) { part(m[1], m[2] ? cleanLabel(m[2]) : null); return; }
      if ((m = /^note\s+(?:over|left of|right of)\s+([^:]+):\s*(.*)$/i.exec(line))) {
        const who = m[1].split(',').map((s) => s.trim()).filter(Boolean);
        who.forEach((w) => part(w));
        msgs.push({ note: cleanLabel(m[2]), over: who });
        return;
      }
      if ((m = ARROW.exec(line))) {
        const from = m[1].trim(); const to = m[4].trim();
        const op = m[2];
        part(from); part(to);
        msgs.push({ from, to, text: cleanLabel(m[5]), dashed: op.startsWith('--') || op.startsWith('<--'), open: /x$/.test(op) });
      }
    });
    if (parts.size < 1 || !msgs.length || parts.size > 8 || msgs.length > 40) return null;
    return { parts: [...parts.values()], msgs };
  }

  function renderSequence(src) {
    const s = parseSequence(src);
    if (!s) return null;
    const PAD = 20;
    const colW = Math.max(150, ...s.parts.map((p) => textWidth(p.label, FONT) + 44));
    const x = new Map();
    s.parts.forEach((p, i) => x.set(p.id, PAD + colW / 2 + i * colW));
    const W = PAD * 2 + colW * s.parts.length;
    const headH = 38;
    let y = PAD + headH + 24;
    let body = '';
    const ROW = 46;
    s.msgs.forEach((m) => {
      if (m.note != null) {
        const xs = m.over.map((id) => x.get(id));
        const cx = (Math.min(...xs) + Math.max(...xs)) / 2;
        const lines = wrap(m.note, 30);
        const w = Math.max(Math.max(...lines.map((l) => textWidth(l, 12))) + 22, (Math.max(...xs) - Math.min(...xs)) + 60);
        const h = lines.length * 16 + 14;
        body += `<g><rect class="dg-note" x="${r1(cx - w / 2)}" y="${r1(y - h / 2)}" width="${r1(w)}" height="${h}" rx="8"/>`
          + `<text class="dg-etext" x="${r1(cx)}" y="${r1(y - ((lines.length - 1) * 16) / 2)}" text-anchor="middle" dominant-baseline="central">`
          + lines.map((ln, i) => `<tspan x="${r1(cx)}" dy="${i === 0 ? 0 : 16}">${esc(ln)}</tspan>`).join('') + '</text></g>';
        y += h + 22;
        return;
      }
      const x1 = x.get(m.from); const x2 = x.get(m.to);
      const cls = 'dg-edge' + (m.dashed ? ' dg-dash' : '');
      const lines = wrap(m.text, 34);
      if (m.from === m.to) {
        body += `<path class="${cls}" d="M${r1(x1)},${r1(y)} h34 v20 h-34"/>` + arrowHead(x1, y + 20, -8, 0, 'dg-arrow');
        lines.forEach((ln, i) => { body += `<text class="dg-etext dg-left" x="${r1(x1 + 42)}" y="${r1(y + 10 + i * 15)}" dominant-baseline="central">${esc(ln)}</text>`; });
        y += ROW + (lines.length - 1) * 15 + 6;
        return;
      }
      body += `<line class="${cls}" x1="${r1(x1)}" y1="${r1(y)}" x2="${r1(x2)}" y2="${r1(y)}"/>`;
      if (!m.open) body += arrowHead(x2, y, x2 - x1, 0, 'dg-arrow');
      const mid = (x1 + x2) / 2;
      lines.forEach((ln, i) => { body += `<text class="dg-etext" x="${r1(mid)}" y="${r1(y - 10 - (lines.length - 1 - i) * 15)}" text-anchor="middle" dominant-baseline="central">${esc(ln)}</text>`; });
      y += ROW + (lines.length - 1) * 15;
    });
    const H = Math.ceil(y + 10 + PAD);
    let top = '';
    s.parts.forEach((p, i) => {
      const cx = x.get(p.id);
      const w = textWidth(p.label, FONT) + 30;
      top += `<line class="dg-life" x1="${r1(cx)}" y1="${PAD + headH}" x2="${r1(cx)}" y2="${H - PAD}"/>`;
      top += `<g class="dg-g"><rect class="dg-node dg-c${[0, 1, 4, 5, 2, 6][i % 6]}" x="${r1(cx - w / 2)}" y="${PAD}" width="${r1(w)}" height="${headH}" rx="10"/>`
        + `<text class="dg-text" x="${r1(cx)}" y="${PAD + headH / 2}" text-anchor="middle" dominant-baseline="central">${esc(p.label)}</text></g>`;
    });
    return wrapSvg('sequence', Math.ceil(W), H, top + body);
  }

  // =======================================================================
  // chart
  // =======================================================================
  function parseNum(s) {
    const t = String(s).replace(/[,\s$€£₹%]/g, '').replace(/^\+/, '');
    if (!/^-?\d*\.?\d+(e-?\d+)?$/i.test(t)) return null;
    return Number(t);
  }

  function parseChart(src) {
    const c = { type: 'bar', title: '', unit: '', labels: [], series: [], points: [] };
    let m;
    const lines = String(src).split('\n');
    for (const raw of lines) {
      const line = raw.replace(/%%.*$/, '').trim();
      if (!line) continue;
      if ((m = /^pie\b(?:\s+showData)?(?:\s+title\s+(.*))?$/i.exec(line))) { c.type = 'pie'; if (m[1]) c.title = cleanLabel(m[1]); continue; }
      if ((m = /^(type|chart)\s*:\s*(\w+)/i.exec(line))) { c.type = m[2].toLowerCase(); continue; }
      if ((m = /^title\s*:?\s*(.+)$/i.exec(line))) { c.title = cleanLabel(m[1]); continue; }
      if ((m = /^(?:unit|units)\s*:\s*(.+)$/i.exec(line))) { c.unit = cleanLabel(m[1]); continue; }
      if ((m = /^labels?\s*:\s*(.+)$/i.exec(line))) { c.labels = m[1].split(',').map((s) => cleanLabel(s)); continue; }
      if ((m = /^series\s+([^:]+):\s*(.+)$/i.exec(line))) {
        const vals = m[2].split(',').map(parseNum);
        if (vals.some((v) => v == null)) return null;
        c.series.push({ name: cleanLabel(m[1]), values: vals });
        continue;
      }
      if ((m = /^"?([^":]+?)"?\s*:\s*(.+)$/.exec(line))) {
        const v = parseNum(m[2]);
        if (v == null) continue;
        c.points.push({ label: cleanLabel(m[1]), value: v });
      }
    }
    const pieLike = c.type === 'pie' || c.type === 'donut' || c.type === 'doughnut';
    if (c.type === 'doughnut') c.type = 'donut';
    if (!['bar', 'hbar', 'line', 'area', 'pie', 'donut'].includes(c.type)) c.type = c.points.length > 0 && c.points.length < 8 && !c.series.length ? 'bar' : 'bar';
    if (!c.series.length && c.points.length) {
      c.labels = c.points.map((p) => p.label);
      c.series = [{ name: c.title || '', values: c.points.map((p) => p.value) }];
    }
    if (!c.series.length) return null;
    const n = c.series[0].values.length;
    if (!c.labels.length) c.labels = Array.from({ length: n }, (_, i) => String(i + 1));
    if (c.series.some((s) => s.values.length !== c.labels.length) || n > 40 || c.series.length > 8) return null;
    if (pieLike && c.series.length > 1) c.series = [c.series[0]];
    return c;
  }

  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    const f = v / p;
    const nf = [1, 1.2, 1.6, 2, 2.4, 3, 4, 5, 6, 8, 10].find((x) => f <= x + 1e-9) || 10;
    return nf * p;
  }
  function fmt(v, unit) {
    const a = Math.abs(v);
    let s;
    if (a >= 1e9) s = r1(v / 1e9) + 'B';
    else if (a >= 1e6) s = r1(v / 1e6) + 'M';
    else if (a >= 1e4) s = r1(v / 1e3) + 'k';
    else s = String(Math.round(v * 100) / 100);
    if (!unit) return s;
    return /^[$€£₹]/.test(unit) ? unit + s : s + (unit.length <= 2 ? unit : ' ' + unit);
  }
  const clip = (s, n) => (s.length > n ? s.slice(0, n - 1) + '…' : s);

  function legendSvg(items, x, y, maxW) {
    let out = ''; let cx = x; let cy = y;
    items.forEach((it) => {
      const w = textWidth(it.name, 12) + 28;
      if (cx + w > x + maxW && cx > x) { cx = x; cy += 22; }
      out += `<rect class="dg-sw dg-s${it.i % 9}" x="${r1(cx)}" y="${r1(cy - 5)}" width="10" height="10" rx="3"/>`
        + `<text class="dg-etext dg-left" x="${r1(cx + 16)}" y="${r1(cy)}" dominant-baseline="central">${esc(it.name)}</text>`;
      cx += w + 6;
    });
    return { svg: out, h: cy - y + 16 };
  }

  function renderChart(src) {
    const c = parseChart(src);
    if (!c) return null;
    const pieLike = c.type === 'pie' || c.type === 'donut';
    const W = 560;
    const titleH = c.title ? 48 : 12;
    let inner = '';
    if (c.title) inner += `<text class="dg-title" x="20" y="22" dominant-baseline="central">${esc(c.title)}</text>`;
    let H;

    if (pieLike) {
      const vals = c.series[0].values.map((v) => Math.max(0, v));
      const total = vals.reduce((a, b) => a + b, 0);
      if (!total) return null;
      const cx = 150; const cy = titleH + 140; const R = 110; const r = c.type === 'donut' ? 66 : 0;
      let ang = -Math.PI / 2;
      vals.forEach((v, i) => {
        const a2 = ang + (v / total) * Math.PI * 2;
        const large = a2 - ang > Math.PI ? 1 : 0;
        const p = (a, rad) => `${r1(cx + Math.cos(a) * rad)},${r1(cy + Math.sin(a) * rad)}`;
        let d;
        if (vals.filter((x) => x > 0).length === 1) {
          d = r
            ? `M${p(0, R)} A${R},${R} 0 1 1 ${p(Math.PI, R)} A${R},${R} 0 1 1 ${p(0, R)} M${p(0, r)} A${r},${r} 0 1 0 ${p(Math.PI, r)} A${r},${r} 0 1 0 ${p(0, r)} Z`
            : `M${p(0, R)} A${R},${R} 0 1 1 ${p(Math.PI, R)} A${R},${R} 0 1 1 ${p(0, R)} Z`;
        } else if (r) {
          d = `M${p(ang, R)} A${R},${R} 0 ${large} 1 ${p(a2, R)} L${p(a2, r)} A${r},${r} 0 ${large} 0 ${p(ang, r)} Z`;
        } else {
          d = `M${r1(cx)},${r1(cy)} L${p(ang, R)} A${R},${R} 0 ${large} 1 ${p(a2, R)} Z`;
        }
        if (v > 0) inner += `<path class="dg-slice dg-s${i % 9}" d="${d}"/>`;
        ang = a2;
      });
      if (r) inner += `<text class="dg-big" x="${cx}" y="${cy - 2}" text-anchor="middle" dominant-baseline="central">${esc(fmt(total, c.unit))}</text><text class="dg-etext" x="${cx}" y="${cy + 20}" text-anchor="middle" dominant-baseline="central">total</text>`;
      let ly = titleH + 30;
      vals.forEach((v, i) => {
        inner += `<rect class="dg-sw dg-s${i % 9}" x="300" y="${ly - 5}" width="10" height="10" rx="3"/>`
          + `<text class="dg-etext dg-left" x="318" y="${ly}" dominant-baseline="central">${esc(clip(c.labels[i], 24))}</text>`
          + `<text class="dg-etext dg-right" x="540" y="${ly}" text-anchor="end" dominant-baseline="central">${esc(fmt(v, c.unit))} · ${Math.round((v / total) * 100)}%</text>`;
        ly += 26;
      });
      H = Math.max(cy + R + 24, ly + 10);
      return wrapSvg('chart', W, Math.ceil(H), inner);
    }

    const horizontal = c.type === 'hbar';
    const multi = c.series.length > 1;
    const all = c.series.flatMap((s) => s.values);
    const vmin = Math.min(0, ...all);
    const vmax = niceMax(Math.max(...all, 0.0001));
    const range = vmax - vmin;
    let top = titleH;
    let legendH = 0;
    let legend = '';
    if (multi) {
      const lg = legendSvg(c.series.map((s, i) => ({ name: s.name, i })), 20, top + 8, W - 40);
      legend = lg.svg; legendH = lg.h + 10;
    }
    top += legendH;

    if (horizontal) {
      const labelW = Math.min(150, Math.max(...c.labels.map((l) => textWidth(clip(l, 22), 12))) + 14);
      const left = 20 + labelW; const right = W - 56;
      const n = c.labels.length;
      const gs = multi ? c.series.length : 1;
      const rowH = Math.max(26, gs * 14 + 12);
      const plotH = n * rowH;
      H = top + plotH + 24;
      const sx = (v) => left + ((v - vmin) / range) * (right - left);
      for (let t = 0; t <= 4; t++) {
        const v = vmin + (range * t) / 4;
        const x = sx(v);
        inner += `<line class="dg-grid" x1="${r1(x)}" y1="${top}" x2="${r1(x)}" y2="${top + plotH}"/>`
          + `<text class="dg-tick" x="${r1(x)}" y="${top + plotH + 14}" text-anchor="middle" dominant-baseline="central">${esc(fmt(v, c.unit))}</text>`;
      }
      c.labels.forEach((lb, i) => {
        const y0 = top + i * rowH;
        inner += `<text class="dg-etext dg-right" x="${left - 10}" y="${r1(y0 + rowH / 2)}" text-anchor="end" dominant-baseline="central">${esc(clip(lb, 22))}</text>`;
        const bh = Math.min(18, (rowH - 8) / gs);
        c.series.forEach((s, k) => {
          const v = s.values[i];
          const by = y0 + (rowH - bh * gs) / 2 + k * bh;
          const x0 = sx(Math.min(0, v)); const x1 = sx(Math.max(0, v));
          inner += `<rect class="dg-bar dg-s${k % 9}" x="${r1(x0)}" y="${r1(by + 1)}" width="${r1(Math.max(2, x1 - x0))}" height="${r1(bh - 2)}" rx="4"/>`;
          if (!multi) inner += `<text class="dg-val" x="${r1(x1 + 7)}" y="${r1(by + bh / 2)}" dominant-baseline="central">${esc(fmt(v, c.unit))}</text>`;
        });
      });
      return wrapSvg('chart', W, Math.ceil(H), inner + legend);
    }

    const left = 52; const right = W - 20;
    const plotH = 190;
    const n = c.labels.length;
    const bottom = top + plotH;
    H = bottom + 44;
    const sy = (v) => bottom - ((v - vmin) / range) * plotH;
    for (let t = 0; t <= 4; t++) {
      const v = vmin + (range * t) / 4;
      const y = sy(v);
      inner += `<line class="dg-grid" x1="${left}" y1="${r1(y)}" x2="${right}" y2="${r1(y)}"/>`
        + `<text class="dg-tick" x="${left - 8}" y="${r1(y)}" text-anchor="end" dominant-baseline="central">${esc(fmt(v, c.unit))}</text>`;
    }
    const slot = (right - left) / n;
    const xc = (i) => left + slot * (i + 0.5);
    const crowded = n > 8 || slot < 46;
    c.labels.forEach((lb, i) => {
      if (crowded && n > 14 && i % 2) return;
      inner += `<text class="dg-tick" x="${r1(xc(i))}" y="${bottom + 16}" text-anchor="middle" dominant-baseline="central">${esc(clip(lb, crowded ? 6 : 12))}</text>`;
    });
    if (c.type === 'bar') {
      const gs = c.series.length;
      const bw = Math.min(46, (slot * 0.66) / gs);
      c.series.forEach((s, k) => {
        s.values.forEach((v, i) => {
          const x = xc(i) - (bw * gs) / 2 + k * bw;
          const y0 = sy(Math.max(0, v)); const y1 = sy(Math.min(0, v));
          inner += `<rect class="dg-bar dg-s${k % 9}" x="${r1(x + 1)}" y="${r1(y0)}" width="${r1(bw - 2)}" height="${r1(Math.max(2, y1 - y0))}" rx="4"/>`;
          if (!multi && !crowded) inner += `<text class="dg-val" x="${r1(x + bw / 2)}" y="${r1(y0 - 9)}" text-anchor="middle" dominant-baseline="central">${esc(fmt(v, c.unit))}</text>`;
        });
      });
    } else {
      c.series.forEach((s, k) => {
        const pts = s.values.map((v, i) => [xc(i), sy(v)]);
        const line = pts.map((p, i) => `${i ? 'L' : 'M'}${r1(p[0])},${r1(p[1])}`).join(' ');
        if (c.type === 'area') inner += `<path class="dg-area dg-s${k % 9}" d="${line} L${r1(pts[pts.length - 1][0])},${bottom} L${r1(pts[0][0])},${bottom} Z"/>`;
        inner += `<path class="dg-lineplot dg-s${k % 9}" d="${line}"/>`;
        pts.forEach((p, i) => {
          inner += `<circle class="dg-dot dg-s${k % 9}" cx="${r1(p[0])}" cy="${r1(p[1])}" r="3.6"/>`;
          if (!multi && !crowded) inner += `<text class="dg-val" x="${r1(p[0])}" y="${r1(p[1] - 12)}" text-anchor="middle" dominant-baseline="central">${esc(fmt(s.values[i], c.unit))}</text>`;
        });
      });
    }
    return wrapSvg('chart', W, Math.ceil(H), inner + legend);
  }

  // =======================================================================
  // A drawing a helper is still making: a placeholder in the chat.
  function renderPending(src) {
    const first = String(src).trim().split('\n')[0].trim().toLowerCase();
    const what = /^sequence/.test(first) ? 'a sequence diagram' : /^chart/.test(first) ? 'a chart' : 'a diagram';
    return `<div class="dg-pending"><span class="dg-spin" aria-hidden="true"></span>Drawing ${what}…</div>`;
  }

  const KINDS = {
    draw: renderPending,
    flow: renderFlow, flowchart: renderFlow, graph: renderFlow, diagram: renderFlow, state: renderFlow,
    sequence: renderSequence, chart: renderChart, pie: renderChart,
    mermaid: (src) => {
      const first = String(src).split('\n').map((l) => l.trim()).find((l) => l && !l.startsWith('%%')) || '';
      if (/^sequenceDiagram/i.test(first)) return renderSequence(src);
      if (/^pie\b/i.test(first)) return renderChart(src);
      if (/^(graph|flowchart|stateDiagram)/i.test(first)) return renderFlow(src);
      return null;
    },
  };

  function isDiagramLang(lang) { return Object.prototype.hasOwnProperty.call(KINDS, String(lang || '').toLowerCase()); }

  // Returns an HTML string, or null when the text can't be drawn.
  function render(lang, escapedSource) {
    const fn = KINDS[String(lang || '').toLowerCase()];
    if (!fn) return null;
    try {
      return fn(unescapeHtml(escapedSource));
    } catch (_) {
      return null;
    }
  }

  const api = { render, isDiagramLang, _parseFlow: parseFlow, _parseChart: parseChart, _parseSequence: parseSequence };
  root.AanyaDiagram = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
