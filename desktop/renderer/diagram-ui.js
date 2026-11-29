/**
 * Pan, zoom and full-screen for drawings in the chat (see diagram.js).
 *
 * A drawing keeps its natural size instead of being squeezed into the column:
 * it is shown in a window as tall as it needs (up to most of the screen) and
 * can be dragged, zoomed (pinch, Ctrl/Cmd + wheel, or the buttons), reset
 * with a double click, or opened full screen. Chat repaints are watched, so
 * every drawing that appears is set up once.
 */
(function (root) {
  'use strict';

  const MIN_FIT = 0.62;       // a wide drawing starts no smaller than this, and can be dragged
  const MIN_S = 0.25;
  const MAX_S = 4;

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function enhance(wrap) {
    if (wrap.dataset.dgLive) return;
    const svg = wrap.querySelector('.dg-svg');
    const view = wrap.querySelector('.dg-scroll');
    if (!svg || !view || !/dg-(flow|sequence)\b/.test(wrap.className)) return;
    const vb = (svg.getAttribute('viewBox') || '').split(/\s+/).map(Number);
    if (vb.length !== 4 || !(vb[2] > 0) || !(vb[3] > 0)) return;
    wrap.dataset.dgLive = '1';
    const W = vb[2];
    const H = vb[3];
    view.classList.add('dg-live');
    svg.removeAttribute('width');
    svg.removeAttribute('height');

    const st = { s: 1, x: 0, y: 0, cw: 0, ch: 0, touched: false };

    function maxHeight() {
      const full = wrap.classList.contains('dg-full');
      return full ? Math.max(240, window.innerHeight - 90) : Math.max(260, Math.min(620, window.innerHeight * 0.72));
    }

    function apply() {
      const vw = st.cw / st.s;
      const vh = st.ch / st.s;
      st.x = W <= vw ? -(vw - W) / 2 : clamp(st.x, -40, W - vw + 40);
      st.y = H <= vh ? -(vh - H) / 2 : clamp(st.y, -40, H - vh + 40);
      svg.setAttribute('viewBox', `${st.x} ${st.y} ${vw} ${vh}`);
      if (label) label.textContent = Math.round(st.s * 100) + '%';
    }

    function fit() {
      const cw = Math.floor(view.clientWidth - 8);
      if (cw < 40) return;
      st.cw = cw;
      // Inline it starts no smaller than readable and can be dragged; full screen fits it all.
      st.s = wrap.classList.contains('dg-full')
        ? clamp(Math.min(1.4, cw / W, maxHeight() / H), MIN_S, 1.4)
        : clamp(Math.min(1, cw / W, maxHeight() / H), MIN_FIT, 1);
      st.ch = clamp(Math.ceil(H * st.s) + 12, 150, maxHeight());
      // A drawing that is wider than the column but short still gets a window of its own height.
      svg.style.width = cw + 'px';
      svg.style.height = st.ch + 'px';
      st.x = 0; st.y = 0;
      st.touched = false;
      apply();
    }

    function zoomAt(f, cx, cy) {
      const r = svg.getBoundingClientRect();
      const px = st.x + (cx - r.left) / st.s;
      const py = st.y + (cy - r.top) / st.s;
      const s2 = clamp(st.s * f, MIN_S, MAX_S);
      st.x = px - (cx - r.left) / s2;
      st.y = py - (cy - r.top) / s2;
      st.s = s2;
      st.touched = true;
      apply();
    }

    // Controls.
    const tools = document.createElement('div');
    tools.className = 'dg-tools';
    const mk = (cls, text, title, fn) => {
      const b = document.createElement('button');
      b.type = 'button'; b.className = cls; b.textContent = text; b.title = title; b.setAttribute('aria-label', title);
      b.addEventListener('click', (e) => { e.stopPropagation(); fn(); });
      b.addEventListener('pointerdown', (e) => e.stopPropagation());
      b.addEventListener('dblclick', (e) => e.stopPropagation());
      tools.appendChild(b);
      return b;
    };
    const centre = () => { const r = svg.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; };
    mk('dg-btn', '−', 'Zoom out', () => zoomAt(1 / 1.25, ...centre()));
    const label = document.createElement('span');
    label.className = 'dg-zoom';
    tools.appendChild(label);
    mk('dg-btn', '+', 'Zoom in', () => zoomAt(1.25, ...centre()));
    mk('dg-btn dg-fit', 'Fit', 'Fit to the window', fit);
    const full = mk('dg-btn dg-expand', '⤢', 'Full screen', () => {
      const on = wrap.classList.toggle('dg-full');
      document.body.classList.toggle('dg-lock', on || !!document.querySelector('.dg-wrap.dg-full'));
      full.textContent = on ? '✕' : '⤢';
      full.title = on ? 'Close' : 'Full screen';
      fit();
    });
    wrap.appendChild(tools);

    // Drag to move, two fingers to zoom.
    const pts = new Map();
    let pinch = 0;
    svg.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      svg.setPointerCapture(e.pointerId);
      view.classList.add('dg-grab');
      if (pts.size === 2) { const [a, b] = [...pts.values()]; pinch = Math.hypot(a.x - b.x, a.y - b.y); }
    });
    svg.addEventListener('pointermove', (e) => {
      const p = pts.get(e.pointerId);
      if (!p) return;
      if (pts.size === 2) {
        pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
        const [a, b] = [...pts.values()];
        const d = Math.hypot(a.x - b.x, a.y - b.y);
        if (pinch > 0 && d > 0) zoomAt(d / pinch, (a.x + b.x) / 2, (a.y + b.y) / 2);
        pinch = d;
        return;
      }
      st.x -= (e.clientX - p.x) / st.s;
      st.y -= (e.clientY - p.y) / st.s;
      st.touched = true;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      apply();
    });
    const up = (e) => {
      pts.delete(e.pointerId);
      pinch = 0;
      if (!pts.size) view.classList.remove('dg-grab');
    };
    svg.addEventListener('pointerup', up);
    svg.addEventListener('pointercancel', up);
    svg.addEventListener('dblclick', fit);
    // Ctrl/Cmd + wheel (and a trackpad pinch) zooms; a plain wheel still scrolls the chat.
    svg.addEventListener('wheel', (e) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        zoomAt(Math.exp(-e.deltaY * (Math.abs(e.deltaY) < 40 ? 0.012 : 0.004)), e.clientX, e.clientY);
        return;
      }
      // Two-finger scroll moves a zoomed-in drawing; one that fits still scrolls the chat.
      const vw = st.cw / st.s; const vh = st.ch / st.s;
      if (st.touched && (W > vw + 1 || H > vh + 1)) {
        e.preventDefault();
        st.x += (e.shiftKey && !e.deltaX ? e.deltaY : e.deltaX) / st.s;
        st.y += (e.shiftKey && !e.deltaX ? 0 : e.deltaY) / st.s;
        apply();
      }
    }, { passive: false });
    view.tabIndex = 0;
    view.addEventListener('keydown', (e) => {
      const step = 60 / st.s;
      const k = e.key;
      if (k === '+' || k === '=') zoomAt(1.25, ...centre());
      else if (k === '-' || k === '_') zoomAt(1 / 1.25, ...centre());
      else if (k === '0') fit();
      else if (k === 'ArrowLeft') { st.x -= step; st.touched = true; apply(); }
      else if (k === 'ArrowRight') { st.x += step; st.touched = true; apply(); }
      else if (k === 'ArrowUp') { st.y -= step; st.touched = true; apply(); }
      else if (k === 'ArrowDown') { st.y += step; st.touched = true; apply(); }
      else return;
      e.preventDefault();
    });

    if (typeof ResizeObserver !== 'undefined') {
      let lastW = 0;
      new ResizeObserver(() => {
        const w = view.clientWidth;
        if (w !== lastW) { lastW = w; if (!st.touched) fit(); }
      }).observe(view);
    }
    fit();
  }

  function scan() {
    document.querySelectorAll('.dg-wrap:not([data-dg-live])').forEach(enhance);
  }

  let queued = false;
  function schedule() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; scan(); });
  }

  function start() {
    scan();
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      const f = document.querySelector('.dg-wrap.dg-full');
      if (!f) return;
      const b = f.querySelector('.dg-expand');
      if (b) b.click();
    });
  }

  root.AanyaDiagramUI = { enhance, scan };
  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
  }
})(typeof window !== 'undefined' ? window : globalThis);
