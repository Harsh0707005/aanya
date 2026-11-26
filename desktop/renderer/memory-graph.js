/**
 * The Memory screen's "Map": what aanya knows as a graph you can move around.
 *
 * Every dot is a person, project, place or tool she has notes about; a line
 * means she has the two connected. A dot's size is how much she knows about
 * it. Drag to move things, scroll to zoom, click a dot to read what she knows
 * and jump to what it is connected to.
 *
 * Drawn on one <canvas> with a small force layout written here: the renderer's
 * content policy allows no outside scripts, and the app has no build step.
 * Works the same on macOS, Windows and Linux (pointer events + wheel).
 *
 *   var g = AanyaMemoryGraph.create({ host, api, onOpenChat, esc, day });
 *   g.load();      // fetch and draw
 *   g.destroy();   // stop the animation and listeners
 *
 * The layout maths (createLayout) and the label picker (pickLabels) take plain
 * data and are exported for tests.
 */
(function (root) {
  'use strict';

  var MIN_R = 4;
  var MAX_R = 22;
  // The map is loaded a piece at a time and never holds more than MAX_NODES:
  // a small first page, then only what the person opens or asks for.
  var FIRST_PAGE = 80;
  var EXPAND_PAGE = 40;
  var MAX_NODES = 400;
  var KINDS = ['person', 'organization', 'project', 'tool', 'place', 'other'];
  var KIND_LABEL = {
    person: 'People', organization: 'Organisations', project: 'Projects',
    tool: 'Tools and services', place: 'Places', other: 'Other',
  };

  function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }

  /** Dot radius from how much she knows: area grows with facts + links, so a
   *  thing with 1,000 notes does not swallow the screen. */
  function radiusFor(node, maxWeight) {
    var w = (node.facts || 0) + 2 * (node.links || 0);
    var t = maxWeight > 0 ? Math.sqrt(w) / Math.sqrt(maxWeight) : 0;
    return MIN_R + (MAX_R - MIN_R) * clamp(t, 0, 1);
  }

  /**
   * A force layout over { id, r } nodes and { source, target } edges.
   * Deterministic: the starting positions come from the ids, not Math.random,
   * so the same memory draws the same map.
   */
  function createLayout(nodes, edges) {
    var byId = {};
    var n = nodes.length;
    var spread = 60 + Math.sqrt(n) * 38;
    nodes.forEach(function (node, i) {
      // A sunflower spiral: even coverage, the heaviest things nearest the middle.
      var a = i * 2.399963229728653;
      var d = spread * Math.sqrt((i + 0.5) / Math.max(1, n));
      if (typeof node.x !== 'number') node.x = Math.cos(a) * d;
      if (typeof node.y !== 'number') node.y = Math.sin(a) * d;
      if (typeof node.r !== 'number') node.r = MIN_R;
      node.vx = 0; node.vy = 0;
      byId[node.id] = node;
    });
    var links = [];
    edges.forEach(function (e) {
      var s = byId[e.source];
      var t = byId[e.target];
      if (s && t && s !== t) links.push({ s: s, t: t, edge: e });
    });
    var degree = {};
    links.forEach(function (l) {
      degree[l.s.id] = (degree[l.s.id] || 0) + 1;
      degree[l.t.id] = (degree[l.t.id] || 0) + 1;
    });
    var alpha = 1;

    function step() {
      var i, j, a, b, dx, dy, d2, d, f;
      var repel = 1400;
      for (i = 0; i < n; i++) {
        a = nodes[i];
        for (j = i + 1; j < n; j++) {
          b = nodes[j];
          dx = b.x - a.x; dy = b.y - a.y;
          d2 = dx * dx + dy * dy;
          if (d2 < 0.01) { dx = (i % 2 ? 1 : -1) * 0.1; dy = 0.1; d2 = 0.02; }
          if (d2 > 250000) continue; // far apart: nothing worth computing
          d = Math.sqrt(d2);
          f = (repel * alpha) / d2;
          // Never let two dots sit on top of each other.
          var overlap = a.r + b.r + 6 - d;
          if (overlap > 0) f += overlap * 0.12;
          dx /= d; dy /= d;
          if (!a.fixed) { a.vx -= dx * f; a.vy -= dy * f; }
          if (!b.fixed) { b.vx += dx * f; b.vy += dy * f; }
        }
      }
      for (i = 0; i < links.length; i++) {
        a = links[i].s; b = links[i].t;
        dx = b.x - a.x; dy = b.y - a.y;
        d = Math.sqrt(dx * dx + dy * dy) || 0.01;
        var rest = 46 + a.r + b.r;
        // A hub with ninety links must not pull all ninety onto itself.
        var k = 0.09 / Math.sqrt(Math.max(degree[a.id] || 1, degree[b.id] || 1));
        f = (d - rest) * k * alpha;
        dx /= d; dy /= d;
        if (!a.fixed) { a.vx += dx * f; a.vy += dy * f; }
        if (!b.fixed) { b.vx -= dx * f; b.vy -= dy * f; }
      }
      for (i = 0; i < n; i++) {
        a = nodes[i];
        if (a.fixed) { a.vx = 0; a.vy = 0; continue; }
        a.vx -= a.x * 0.012 * alpha;
        a.vy -= a.y * 0.012 * alpha;
        a.vx *= 0.62; a.vy *= 0.62;
        var sp = Math.sqrt(a.vx * a.vx + a.vy * a.vy);
        if (sp > 40) { a.vx *= 40 / sp; a.vy *= 40 / sp; }
        a.x += a.vx; a.y += a.vy;
      }
      alpha *= 0.985;
      return alpha;
    }

    return {
      nodes: nodes,
      links: links,
      byId: byId,
      step: step,
      alpha: function () { return alpha; },
      reheat: function (to) { alpha = Math.max(alpha, to == null ? 0.5 : to); },
      settled: function () { return alpha < 0.02; },
      bounds: function () {
        var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        nodes.forEach(function (p) {
          x0 = Math.min(x0, p.x - p.r); y0 = Math.min(y0, p.y - p.r);
          x1 = Math.max(x1, p.x + p.r); y1 = Math.max(y1, p.y + p.r);
        });
        if (!nodes.length) return { x: 0, y: 0, w: 1, h: 1 };
        return { x: x0, y: y0, w: Math.max(1, x1 - x0), h: Math.max(1, y1 - y0) };
      },
    };
  }

  /**
   * Which names to print. Candidates are taken in priority order and one is
   * skipped when its box would cover a name already placed, so the map never
   * turns into overlapping text.
   * items: [{ id, x, y, r, w, priority }] in screen pixels, w = text width.
   */
  function pickLabels(items, lineHeight) {
    var placed = [];
    var out = [];
    items.slice().sort(function (a, b) { return b.priority - a.priority; }).forEach(function (it) {
      var box = { x0: it.x - it.w / 2 - 3, x1: it.x + it.w / 2 + 3, y0: it.y + it.r + 2, y1: it.y + it.r + 4 + lineHeight };
      for (var i = 0; i < placed.length; i++) {
        var p = placed[i];
        if (box.x0 < p.x1 && box.x1 > p.x0 && box.y0 < p.y1 && box.y1 > p.y0) return;
      }
      placed.push(box);
      out.push(it.id);
    });
    return out;
  }

  function create(opts) {
    var host = opts.host;
    var api = opts.api;
    var esc = opts.esc || function (s) { return String(s == null ? '' : s); };
    var day = opts.day || function (s) { return String(s || ''); };
    var onOpenChat = opts.onOpenChat || function () {};

    var st = {
      layout: null, data: null, q: '', loading: false, error: '',
      view: { k: 1, x: 0, y: 0 }, hover: null, selected: null, detail: null, detailLoading: false,
      near: {}, raf: 0, drag: null, seq: 0, detailSeq: 0, destroyed: false, fitted: false, colors: null,
      nodes: {}, edges: {}, nextOffset: null, total: 0, maxW: 1, busy: false, full: false,
    };

    host.innerHTML =
      '<div class="mg">' +
        '<div class="mg-bar">' +
          '<input class="mm-input mg-search" type="search" placeholder="Find a person, project or thing" autocomplete="off" aria-label="Find on the map">' +
          '<span class="mg-count" aria-live="polite"></span>' +
          '<button type="button" class="mg-btn mg-btn-wide mg-more" data-mg="more" hidden title="Add the next things she knows most about">Show more</button>' +
          '<span class="mg-spacer"></span>' +
          '<button type="button" class="mg-btn" data-mg="out" title="Zoom out" aria-label="Zoom out">−</button>' +
          '<button type="button" class="mg-btn" data-mg="in" title="Zoom in" aria-label="Zoom in">+</button>' +
          '<button type="button" class="mg-btn mg-btn-wide" data-mg="fit" title="Show everything">Fit</button>' +
        '</div>' +
        '<div class="mg-stage">' +
          '<canvas class="mg-canvas" tabindex="0" role="img" aria-label="Map of what aanya knows. Use the search box and the list on the right to explore it without a pointer."></canvas>' +
          '<div class="mg-note" hidden></div>' +
          '<div class="mg-legend" hidden></div>' +
          '<div class="mg-help">Drag to move · scroll to zoom · click a dot to read what she knows · double-click to open its connections</div>' +
          '<aside class="mg-panel" hidden aria-live="polite"></aside>' +
        '</div>' +
      '</div>';
    var el = {
      root: host.querySelector('.mg'), search: host.querySelector('.mg-search'), count: host.querySelector('.mg-count'),
      stage: host.querySelector('.mg-stage'), canvas: host.querySelector('.mg-canvas'), note: host.querySelector('.mg-note'),
      legend: host.querySelector('.mg-legend'), panel: host.querySelector('.mg-panel'), help: host.querySelector('.mg-help'),
      more: host.querySelector('.mg-more'),
    };
    var ctx = el.canvas.getContext('2d');
    var size = { w: 0, h: 0, dpr: 1 };

    // ── theme ──────────────────────────────────────────────────────────
    function readColors() {
      var cs = getComputedStyle(el.root);
      var v = function (name, fallback) { return (cs.getPropertyValue(name) || '').trim() || fallback; };
      st.colors = {
        text: v('--text', '#ececee'), dim: v('--text-dim', '#a3a6ad'), line: v('--line', '#2a2b30'),
        panel: v('--panel', '#121316'), accent: v('--mg-accent', '#9aa5ff'), node: v('--mg-node', '#8f949e'),
        person: v('--mg-person', '#56b4e9'), organization: v('--mg-organization', '#e69f00'),
        project: v('--mg-project', '#009e73'), tool: v('--mg-tool', '#cc79a7'), place: v('--mg-place', '#d55e00'),
        other: v('--mg-node', '#8f949e'),
      };
    }

    // ── view maths ─────────────────────────────────────────────────────
    function toScreen(p) { return { x: p.x * st.view.k + st.view.x, y: p.y * st.view.k + st.view.y }; }
    function toWorld(x, y) { return { x: (x - st.view.x) / st.view.k, y: (y - st.view.y) / st.view.k }; }

    function resize() {
      var r = el.stage.getBoundingClientRect();
      var dpr = window.devicePixelRatio || 1;
      if (!r.width || !r.height) return;
      size = { w: r.width, h: r.height, dpr: dpr };
      el.canvas.width = Math.round(r.width * dpr);
      el.canvas.height = Math.round(r.height * dpr);
      el.canvas.style.width = r.width + 'px';
      el.canvas.style.height = r.height + 'px';
      if (st.layout && !st.fitted) fit(false);
      draw();
    }

    function panelWidth() { return el.panel.hidden ? 0 : Math.min(340, size.w * 0.45); }

    function fit(animate) {
      if (!st.layout || !size.w) return;
      var b = st.layout.bounds();
      var pad = 46;
      var w = Math.max(80, size.w - panelWidth() - pad * 2);
      var h = Math.max(80, size.h - pad * 2);
      var k = clamp(Math.min(w / b.w, h / b.h), 0.08, 2.2);
      var target = { k: k, x: pad + w / 2 - (b.x + b.w / 2) * k, y: pad + h / 2 - (b.y + b.h / 2) * k };
      st.fitted = true;
      if (animate) glide(target); else { st.view = target; draw(); }
    }

    function glide(target) {
      var from = { k: st.view.k, x: st.view.x, y: st.view.y };
      var t0 = performance.now();
      var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (reduce) { st.view = target; draw(); return; }
      (function frame(now) {
        if (st.destroyed) return;
        var t = clamp((now - t0) / 260, 0, 1);
        var e = 1 - Math.pow(1 - t, 3);
        st.view = { k: from.k + (target.k - from.k) * e, x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e };
        draw();
        if (t < 1) requestAnimationFrame(frame);
      })(t0);
    }

    function zoomAt(x, y, factor) {
      var k = clamp(st.view.k * factor, 0.08, 6);
      var w = toWorld(x, y);
      st.view = { k: k, x: x - w.x * k, y: y - w.y * k };
      draw();
    }

    function centreOn(node) {
      var k = Math.max(st.view.k, 1.1);
      var cx = (size.w - panelWidth()) / 2;
      glide({ k: k, x: cx - node.x * k, y: size.h / 2 - node.y * k });
    }

    // ── drawing ────────────────────────────────────────────────────────
    function neighbours(id) {
      var set = {};
      if (id == null || !st.layout) return set;
      st.layout.links.forEach(function (l) {
        if (l.s.id === id) set[l.t.id] = true;
        else if (l.t.id === id) set[l.s.id] = true;
      });
      return set;
    }

    function colorOf(node) {
      if (st.kinded) return st.colors[node.kind] || st.colors.other;
      return st.colors.node;
    }

    function draw() {
      if (!ctx || !size.w) return;
      if (!st.colors) readColors();
      var c = st.colors;
      ctx.setTransform(size.dpr, 0, 0, size.dpr, 0, 0);
      ctx.clearRect(0, 0, size.w, size.h);
      if (!st.layout) return;
      var focus = st.hover != null ? st.hover : st.selected;
      var near = focus != null ? neighbours(focus) : null;
      var k = st.view.k;

      // lines
      ctx.lineCap = 'round';
      st.layout.links.forEach(function (l) {
        var on = focus != null && (l.s.id === focus || l.t.id === focus);
        if (focus != null && !on) { ctx.globalAlpha = 0.05; ctx.lineWidth = 1; ctx.strokeStyle = c.dim; }
        else if (on) { ctx.globalAlpha = 0.85; ctx.lineWidth = 1.6; ctx.strokeStyle = c.accent; }
        else { ctx.globalAlpha = 0.16; ctx.lineWidth = 1; ctx.strokeStyle = c.dim; }
        var a = toScreen(l.s), b = toScreen(l.t);
        ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
      });

      // dots
      var labels = [];
      ctx.font = '500 11.5px ' + (getComputedStyle(el.root).fontFamily || 'sans-serif');
      st.layout.nodes.forEach(function (node) {
        var p = toScreen(node);
        var r = Math.max(2.2, node.r * Math.min(1.6, Math.max(0.55, k)));
        if (p.x < -60 || p.y < -60 || p.x > size.w + 60 || p.y > size.h + 60) return;
        var isFocus = node.id === focus;
        var isSel = node.id === st.selected;
        var isNear = near && near[node.id];
        var faded = focus != null && !isFocus && !isNear;
        ctx.globalAlpha = faded ? 0.16 : 1;
        ctx.beginPath(); ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
        ctx.fillStyle = isFocus || isSel || node.match ? c.accent : colorOf(node);
        ctx.fill();
        // A ring in the surface colour keeps touching dots apart.
        ctx.lineWidth = 1.5; ctx.strokeStyle = c.panel; ctx.stroke();
        if (isSel) {
          ctx.globalAlpha = 1; ctx.lineWidth = 2; ctx.strokeStyle = c.accent;
          ctx.beginPath(); ctx.arc(p.x, p.y, r + 4, 0, Math.PI * 2); ctx.stroke();
        }
        var forced = isFocus || isSel || isNear || node.match;
        if (!faded && (forced || r >= 7 || k >= 1.5)) {
          var name = node.name.length > 30 ? node.name.slice(0, 29) + '…' : node.name;
          labels.push({
            id: node.id, name: name, x: p.x, y: p.y, r: r, w: ctx.measureText(name).width,
            priority: (isFocus ? 1e6 : 0) + (isSel ? 5e5 : 0) + (node.match ? 2e5 : 0) + (isNear ? 1e5 : 0) + node.r,
            strong: isFocus || isSel,
          });
        }
      });

      // names
      ctx.globalAlpha = 1;
      ctx.textAlign = 'center'; ctx.textBaseline = 'top';
      var keep = {};
      pickLabels(labels, 13).forEach(function (id) { keep[id] = true; });
      labels.forEach(function (l) {
        if (!keep[l.id]) return;
        ctx.lineWidth = 3; ctx.strokeStyle = c.panel; ctx.lineJoin = 'round';
        ctx.strokeText(l.name, l.x, l.y + l.r + 3);
        ctx.fillStyle = l.strong ? c.text : c.dim;
        ctx.fillText(l.name, l.x, l.y + l.r + 3);
      });
    }

    function tick() {
      st.raf = 0;
      if (st.destroyed || !st.layout) return;
      st.layout.step();
      draw();
      if (!st.layout.settled() || st.drag) st.raf = requestAnimationFrame(tick);
    }
    function run() { if (!st.raf && !st.destroyed) st.raf = requestAnimationFrame(tick); }

    // ── data ───────────────────────────────────────────────────────────
    function setNote(text, retry) {
      el.note.hidden = !text;
      el.note.innerHTML = text ? '<span>' + esc(text) + '</span>' +
        (retry ? ' <button type="button" class="mm-linkbtn" data-mg="retry">Try again</button>' : '') : '';
    }

    function haveIds() { return Object.keys(st.nodes).join(','); }

    /** Fold a response into what is on the map. New dots start beside the dot
     *  they came from (or a dot they are linked to), so the map grows outward
     *  from where the person was looking instead of reshuffling. */
    function merge(d, anchorId) {
      var added = 0;
      var anchor = anchorId != null ? st.nodes[anchorId] : null;
      (d.nodes || []).forEach(function (n) {
        if (st.nodes[n.id]) { if (n.match) st.nodes[n.id].match = true; return; }
        if (Object.keys(st.nodes).length >= MAX_NODES) { st.full = true; return; }
        st.nodes[n.id] = n;
        added++;
      });
      (d.edges || []).forEach(function (e) {
        if (!st.nodes[e.source] || !st.nodes[e.target]) return;
        var key = Math.min(e.source, e.target) + ':' + Math.max(e.source, e.target);
        if (!st.edges[key]) st.edges[key] = e;
      });
      var list = Object.keys(st.nodes).map(function (id) { return st.nodes[id]; });
      list.forEach(function (n) { st.maxW = Math.max(st.maxW, (n.facts || 0) + 2 * (n.links || 0)); });
      list.sort(function (x, y) { return (y.facts + 2 * y.links) - (x.facts + 2 * x.links); });
      var edges = Object.keys(st.edges).map(function (k) { return st.edges[k]; });
      var i = 0;
      list.forEach(function (n) {
        n.r = radiusFor(n, st.maxW);
        if (typeof n.x === 'number') return;
        var from = anchor && typeof anchor.x === 'number' ? anchor : null;
        if (!from) {
          for (var j = 0; j < edges.length && !from; j++) {
            var other = edges[j].source === n.id ? st.nodes[edges[j].target] : edges[j].target === n.id ? st.nodes[edges[j].source] : null;
            if (other && typeof other.x === 'number') from = other;
          }
        }
        if (from) {
          var ang = (i++) * 2.399963229728653 + n.id;
          n.x = from.x + Math.cos(ang) * (60 + from.r);
          n.y = from.y + Math.sin(ang) * (60 + from.r);
        }
      });
      var kinds = {};
      list.forEach(function (n) { kinds[n.kind] = true; });
      st.kinded = Object.keys(kinds).length > 1;
      st.layout = createLayout(list, edges);
      return added;
    }

    function settleAndShow(first) {
      // A short burst off screen so the first frame is already mostly laid out.
      for (var i = 0; i < (first ? 140 : 30) && !st.layout.settled(); i++) st.layout.step();
      if (!first) st.layout.reheat(0.35);
      renderLegend();
      renderCount();
      resize();
      if (first) fit(false);
      run();
    }

    function fail(e, seq) {
      if (seq !== st.seq || st.destroyed) return;
      st.busy = false;
      var m = e && (e.message || e.error);
      setNote(m && /[.!?]$/.test(String(m)) && String(m).length < 160 ? String(m) : 'Couldn’t draw the map. Please try again.', true);
    }

    /** Start over: the first page, or a search and its neighbourhood. */
    function load(q) {
      if (typeof q === 'string') st.q = q;
      var seq = ++st.seq;
      st.busy = true;
      setNote(st.layout ? '' : 'Drawing the map…');
      var keep = st.nodes; // positions survive a search, so the map does not jump
      return api('GET', '/memory/graph?limit=' + FIRST_PAGE + (st.q ? '&q=' + encodeURIComponent(st.q) : '')).then(function (d) {
        if (seq !== st.seq || st.destroyed) return;
        d = d || {};
        st.busy = false;
        st.nodes = {}; st.edges = {}; st.maxW = 1; st.full = false;
        (d.nodes || []).forEach(function (n) { if (keep[n.id]) { n.x = keep[n.id].x; n.y = keep[n.id].y; } });
        st.total = d.total || 0;
        st.nextOffset = st.q ? null : d.next_offset;
        merge(d, null);
        if (st.selected != null && !st.nodes[st.selected]) closePanel();
        st.fitted = false;
        setNote(Object.keys(st.nodes).length ? '' : (st.q ? 'Nothing on the map matches “' + st.q + '”.'
          : 'Nothing to map yet. As aanya learns about the people, projects and tools in your work, they appear here with the links between them.'));
        settleAndShow(true);
      }).catch(function (e) { fail(e, seq); });
    }

    /** The next page of what she knows most about. */
    function more() {
      if (st.busy || st.nextOffset == null || st.full) return Promise.resolve();
      var seq = ++st.seq;
      st.busy = true; renderCount();
      return api('GET', '/memory/graph?limit=' + FIRST_PAGE + '&offset=' + st.nextOffset + '&have=' + haveIds()).then(function (d) {
        if (seq !== st.seq || st.destroyed) return;
        st.busy = false;
        st.nextOffset = (d && d.next_offset != null) ? d.next_offset : null;
        merge(d || {}, null);
        settleAndShow(false);
      }).catch(function (e) { fail(e, seq); });
    }

    /** Open one dot: bring in what it is connected to. */
    function expand(id) {
      if (st.busy) return Promise.resolve();
      var seq = ++st.seq;
      st.busy = true; renderCount();
      return api('GET', '/memory/graph?around=' + id + '&limit=' + EXPAND_PAGE + '&have=' + haveIds()).then(function (d) {
        if (seq !== st.seq || st.destroyed) return;
        st.busy = false;
        var added = merge(d || {}, id);
        if (st.nodes[id]) st.nodes[id].opened = true;
        settleAndShow(false);
        if (!added) { renderCount(st.full ? '' : 'Everything it connects to is already here.'); }
        if (st.selected === id) renderPanel();
      }).catch(function (e) { fail(e, seq); });
    }

    function renderCount(extra) {
      var shown = Object.keys(st.nodes).length;
      var text = !shown ? '' : st.q ? shown + ' shown for “' + st.q + '”'
        : shown < st.total ? shown + ' of ' + st.total + ' on the map' : shown + (shown === 1 ? ' thing' : ' things');
      if (st.busy) text = 'Loading…';
      else if (st.full) text = 'The map is full (' + shown + '). Use Find to look at something specific.';
      else if (extra) text = extra;
      el.count.textContent = text;
      el.more.hidden = st.q !== '' || st.nextOffset == null || st.full;
      el.more.disabled = st.busy;
    }

    function renderLegend() {
      if (!st.kinded) { el.legend.hidden = true; return; }
      var present = {};
      st.layout.nodes.forEach(function (n) { present[n.kind] = true; });
      el.legend.hidden = false;
      el.legend.innerHTML = KINDS.filter(function (k) { return present[k]; }).map(function (k) {
        return '<span class="mg-key"><i class="mg-swatch mg-swatch-' + k + '"></i>' + KIND_LABEL[k] + '</span>';
      }).join('');
    }

    // ── the panel ──────────────────────────────────────────────────────
    function closePanel() {
      st.selected = null; st.detail = null;
      el.panel.hidden = true; el.panel.innerHTML = '';
      el.help.hidden = false;
      draw();
    }

    function renderPanel() {
      var d = st.detail;
      var node = st.layout && st.layout.byId[st.selected];
      if (st.selected == null) { el.panel.hidden = true; return; }
      el.panel.hidden = false;
      el.help.hidden = true;
      var name = (d && d.name) || (node && node.name) || '';
      var head = '<div class="mg-panel-head"><div class="mg-panel-name">' + esc(name) + '</div>' +
        '<button type="button" class="mm-iconbtn" data-mg="close" title="Close" aria-label="Close">×</button></div>';
      if (st.detailLoading && !d) { el.panel.innerHTML = head + '<p class="mm-muted">Loading…</p>'; return; }
      if (!d) { el.panel.innerHTML = head + '<p class="mm-muted">Couldn’t load this. <button type="button" class="mm-linkbtn" data-mg="reselect">Try again</button></p>'; return; }
      var type = d.type && d.type !== 'thing' ? '<span class="mm-pill">' + esc(d.type) + '</span>' : '';
      var hidden = (d.links || []).filter(function (l) { return !st.nodes[l.id]; }).length;
      var open = hidden && !st.full
        ? '<button type="button" class="mm-btn mm-btn-small mg-open" data-mg="expand">Show ' + hidden + ' more it connects to</button>' : '';
      var also = d.aliases && d.aliases.length ? '<p class="mg-also">Also called: ' + esc(d.aliases.join(', ')) + '</p>' : '';
      var summary = d.summary ? '<p class="mm-text">' + esc(d.summary) + '</p>' : '';
      // One row per connected thing, with every way it is connected.
      var grouped = [], seen = {};
      (d.links || []).forEach(function (l) {
        var g = seen[l.id];
        if (!g) { g = seen[l.id] = { id: l.id, name: l.name, out: [], inc: [] }; grouped.push(g); }
        var list = l.outgoing ? g.out : g.inc;
        if (l.label && list.indexOf(l.label) < 0) list.push(l.label);
      });
      var links = grouped.map(function (g) {
        var onMap = st.layout && st.layout.byId[g.id];
        var how = g.out.slice(0, 3).join(', ');
        if (g.inc.length) how += (how ? ' · ' : '') + '← ' + g.inc.slice(0, 3).join(', ');
        return '<li><button type="button" class="mg-link" data-mg="goto" data-id="' + g.id + '" data-name="' + esc(g.name) + '"' +
          (onMap ? '' : ' title="Not on the map right now. Click to find it."') + '>' +
          '<span class="mg-link-name">' + esc(g.name) + '</span>' +
          (how ? '<span class="mg-link-rel">' + esc(how) + '</span>' : '') + '</button></li>';
      }).join('');
      var facts = (d.facts || []).map(function (f) {
        var src = f.source || {};
        var srcHtml = src.conversation_id
          ? '<button type="button" class="mm-src-link" data-mg="chat" data-chat="' + esc(src.conversation_id) + '">' + esc(src.label || '') + '</button>'
          : '<span class="mm-src">' + esc(src.label || '') + '</span>';
        return '<li class="mg-fact"><p class="mm-text">' + esc(f.text) + '</p>' +
          '<div class="mm-meta">' + srcHtml + (f.created_at ? '<span>' + esc(day(f.created_at)) + '</span>' : '') +
          (f.status === 'may_be_outdated' ? '<span class="mm-pill mm-pill-warn">May be out of date</span>' : '') + '</div></li>';
      }).join('');
      el.panel.innerHTML = head + type + also + summary + open +
        (links ? '<h4 class="mg-h">Connected to <span class="mm-count">' + grouped.length + '</span></h4><ul class="mg-links">' + links + '</ul>' : '') +
        '<h4 class="mg-h">What she knows <span class="mm-count">' + (d.facts || []).length + '</span></h4>' +
        (facts ? '<ul class="mg-facts">' + facts + '</ul><p class="mg-foot">To correct or delete one of these, find it in the other tabs.</p>'
          : '<p class="mm-muted">No notes attached, only the links above.</p>');
    }

    // The side panel covers the right of the map: slide a dot out from under it.
    function keepClear(node) {
      var pw = panelWidth();
      var sx = node.x * st.view.k + st.view.x, limit = size.w - pw - 70;
      if (pw && sx > limit) glide({ k: st.view.k, x: st.view.x - (sx - limit), y: st.view.y });
    }

    function select(id, centre) {
      if (id == null) { closePanel(); return; }
      st.selected = id; st.detail = null; st.detailLoading = true;
      renderPanel();
      var node = st.layout && st.layout.byId[id];
      if (node && centre) centreOn(node); else if (node) keepClear(node);
      draw();
      var seq = ++st.detailSeq;
      api('GET', '/memory/graph/node/' + id).then(function (d) {
        if (seq !== st.detailSeq || st.destroyed) return;
        st.detail = d; st.detailLoading = false; renderPanel();
      }).catch(function () {
        if (seq !== st.detailSeq || st.destroyed) return;
        st.detailLoading = false; renderPanel();
      });
    }

    // ── pointer ────────────────────────────────────────────────────────
    function pointerPos(e) {
      var r = el.canvas.getBoundingClientRect();
      return { x: e.clientX - r.left, y: e.clientY - r.top };
    }
    function nodeAt(x, y) {
      if (!st.layout) return null;
      var best = null, bestD = Infinity;
      st.layout.nodes.forEach(function (node) {
        var p = toScreen(node);
        var r = Math.max(2.2, node.r * Math.min(1.6, Math.max(0.55, st.view.k))) + 5;
        var d = (p.x - x) * (p.x - x) + (p.y - y) * (p.y - y);
        if (d <= r * r && d < bestD) { best = node; bestD = d; }
      });
      return best;
    }

    function onDown(e) {
      if (e.button != null && e.button !== 0) return;
      var p = pointerPos(e);
      var node = nodeAt(p.x, p.y);
      st.drag = { node: node, x: p.x, y: p.y, vx: st.view.x, vy: st.view.y, moved: false };
      try { el.canvas.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      if (node) { node.fixed = true; st.layout.reheat(0.3); run(); }
      el.canvas.classList.add('is-dragging');
    }
    function onMove(e) {
      var p = pointerPos(e);
      if (st.drag) {
        var dx = p.x - st.drag.x, dy = p.y - st.drag.y;
        if (Math.abs(dx) + Math.abs(dy) > 3) st.drag.moved = true;
        if (st.drag.node) {
          var w = toWorld(p.x, p.y);
          st.drag.node.x = w.x; st.drag.node.y = w.y;
          st.layout.reheat(0.25); run();
        } else if (st.drag.moved) {
          st.view = { k: st.view.k, x: st.drag.vx + dx, y: st.drag.vy + dy };
          draw();
        }
        return;
      }
      var node = nodeAt(p.x, p.y);
      var id = node ? node.id : null;
      if (id !== st.hover) {
        st.hover = id;
        el.canvas.style.cursor = node ? 'pointer' : '';  // '' falls back to the hand (grab)
        el.canvas.title = node ? node.name + (node.facts ? ' · ' + node.facts + (node.facts === 1 ? ' note' : ' notes') : '') : '';
        draw();
      }
    }
    function onUp(e) {
      var d = st.drag;
      st.drag = null;
      el.canvas.classList.remove('is-dragging');
      try { el.canvas.releasePointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      if (!d) return;
      if (d.node) d.node.fixed = false;
      if (!d.moved) select(d.node ? d.node.id : null, false);
    }
    function onWheel(e) {
      e.preventDefault();
      var p = pointerPos(e);
      // Trackpads send many small deltas, wheels a few large ones.
      var delta = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
      zoomAt(p.x, p.y, Math.exp(-clamp(delta, -120, 120) * 0.0022));
    }
    function onKey(e) {
      if (e.key === 'Escape' && st.selected != null) { e.stopPropagation(); closePanel(); }
      else if (e.key === '+' || e.key === '=') zoomAt(size.w / 2, size.h / 2, 1.25);
      else if (e.key === '-') zoomAt(size.w / 2, size.h / 2, 0.8);
      else if (e.key === '0') fit(true);
    }
    function onClick(e) {
      var t = e.target.closest ? e.target.closest('[data-mg]') : null;
      if (!t) return;
      var act = t.getAttribute('data-mg');
      if (act === 'in') zoomAt((size.w - panelWidth()) / 2, size.h / 2, 1.3);
      else if (act === 'out') zoomAt((size.w - panelWidth()) / 2, size.h / 2, 1 / 1.3);
      else if (act === 'fit') fit(true);
      else if (act === 'close') closePanel();
      else if (act === 'retry') load();
      else if (act === 'more') more();
      else if (act === 'expand') { if (st.selected != null) expand(st.selected); }
      else if (act === 'reselect') select(st.selected, false);
      else if (act === 'chat') onOpenChat(t.getAttribute('data-chat'));
      else if (act === 'goto') {
        var id = Number(t.getAttribute('data-id'));
        if (st.nodes[id]) { select(id, true); return; }
        // Not on the map yet: bring it in beside the dot it is linked from.
        expand(id).then(function () { if (st.nodes[id]) select(id, true); });
      }
    }

    var searchTimer = null;
    function onSearch() {
      if (searchTimer) clearTimeout(searchTimer);
      searchTimer = setTimeout(function () { load(el.search.value.trim()); }, 300);
    }

    el.canvas.addEventListener('pointerdown', onDown);
    el.canvas.addEventListener('pointermove', onMove);
    el.canvas.addEventListener('pointerup', onUp);
    el.canvas.addEventListener('pointercancel', onUp);
    el.canvas.addEventListener('pointerleave', function () { if (!st.drag && st.hover != null) { st.hover = null; draw(); } });
    el.canvas.addEventListener('wheel', onWheel, { passive: false });
    el.canvas.addEventListener('dblclick', function (e) {
      var p = pointerPos(e);
      var node = nodeAt(p.x, p.y);
      if (node) expand(node.id); else zoomAt(p.x, p.y, 1.5);
    });
    el.root.addEventListener('keydown', onKey);
    el.root.addEventListener('click', onClick);
    el.search.addEventListener('input', onSearch);

    var ro = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(function () { resize(); });
      ro.observe(el.stage);
    }
    var themeWatch = null;
    if (typeof MutationObserver !== 'undefined') {
      themeWatch = new MutationObserver(function () { st.colors = null; draw(); });
      themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] });
      if (document.body) themeWatch.observe(document.body, { attributes: true, attributeFilter: ['data-theme', 'class'] });
    }

    return {
      load: function () { return load(); },
      more: more,
      expand: expand,
      resize: resize,
      destroy: function () {
        st.destroyed = true;
        if (st.raf) cancelAnimationFrame(st.raf);
        if (searchTimer) clearTimeout(searchTimer);
        if (ro) ro.disconnect();
        if (themeWatch) themeWatch.disconnect();
        host.innerHTML = '';
      },
      _state: st,
      _select: select,
    };
  }

  var exported = { create: create, createLayout: createLayout, pickLabels: pickLabels, radiusFor: radiusFor };
  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  if (root) root.AanyaMemoryGraph = exported;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : null));
