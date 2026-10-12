/*
 * Images and videos aanya sends back, shown in the chat itself.
 *
 * window.AanyaMedia.split(list)   -> { media, docs }   (docs keep their chips
 *                                     and open in the side panel)
 * window.AanyaMedia.gallery(media) -> element laid out for the count
 *
 * Bytes stream from aanya-media://file/<id> (desktop/lib/media-protocol.js),
 * which adds the sign-in token in the main process and passes Range through,
 * so videos seek and nothing is held in memory as a data: URL.
 */
(function () {
  'use strict';

  const IMAGE_RE = /\.(png|jpe?g|gif|webp|avif|svg)$/i;
  const VIDEO_RE = /\.(mp4|m4v|mov|webm)$/i;
  const MAX_TILES = 6;

  function kindOf(a) {
    const type = String((a && (a.content_type || a.contentType)) || '').toLowerCase();
    const name = String((a && a.filename) || '');
    if (type.startsWith('image/') || IMAGE_RE.test(name)) return 'image';
    if (type.startsWith('video/') || VIDEO_RE.test(name)) return 'video';
    return null;
  }

  function srcOf(a) {
    return /^[0-9a-f]{32}$/.test(String((a && a.id) || '')) ? `aanya-media://file/${a.id}` : '';
  }

  function split(list) {
    const media = [];
    const docs = [];
    for (const a of list || []) {
      if (kindOf(a) && srcOf(a)) media.push(a);
      else docs.push(a);
    }
    return { media, docs };
  }

  function el(tag, cls, attrs) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (attrs) for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  }

  function fmtTime(sec) {
    if (!isFinite(sec) || sec <= 0) return '';
    const s = Math.round(sec);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  }

  const PLAY_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l11-6.5Z"/></svg>';

  /** The visual for one item; loading shimmer until it paints. */
  function mediaEl(a, { controls = false } = {}) {
    const k = kindOf(a);
    let node;
    if (k === 'video') {
      node = el('video', 'media-el', { preload: 'metadata', playsinline: '' });
      node.muted = !controls;
      if (controls) node.controls = true;
      // #t= paints the first frame as the still.
      node.src = srcOf(a) + (controls ? '' : '#t=0.1');
    } else {
      node = el('img', 'media-el', { alt: a.filename || 'image', decoding: 'async', draggable: 'false' });
      node.src = srcOf(a);
    }
    return node;
  }

  function wireLoading(holder, node, a) {
    holder.classList.add('is-loading');
    const done = () => holder.classList.remove('is-loading');
    const fail = () => {
      holder.classList.remove('is-loading');
      holder.classList.add('is-broken');
      const msg = el('span', 'media-broken');
      msg.textContent = a.filename || 'Couldn’t load';
      holder.appendChild(msg);
    };
    if (node.tagName === 'VIDEO') {
      node.addEventListener('loadeddata', done, { once: true });
      node.addEventListener('loadedmetadata', () => {
        const d = holder.querySelector('.media-duration');
        if (d) d.textContent = fmtTime(node.duration);
      }, { once: true });
    } else {
      node.addEventListener('load', done, { once: true });
    }
    node.addEventListener('error', fail, { once: true });
  }

  function tile(a, i, items, extra) {
    const btn = el('button', 'media-tile', { type: 'button' });
    btn.dataset.kind = kindOf(a);
    btn.setAttribute('aria-label', `${kindOf(a) === 'video' ? 'Play' : 'Open'} ${a.filename || 'media'}`);
    const node = mediaEl(a);
    btn.appendChild(node);
    if (kindOf(a) === 'video') {
      const badge = el('span', 'media-play');
      badge.innerHTML = PLAY_SVG;
      btn.append(badge, el('span', 'media-duration'));
    }
    if (extra > 0) {
      const more = el('span', 'media-more');
      more.textContent = `+${extra}`;
      btn.appendChild(more);
    }
    wireLoading(btn, node, a);
    btn.addEventListener('click', () => openLightbox(items, i));
    return btn;
  }

  /** One item: an image at its own shape, or a video player in place. */
  function single(a, items) {
    if (kindOf(a) === 'video') {
      const box = el('div', 'media-single media-single--video');
      const v = mediaEl(a, { controls: true });
      box.appendChild(v);
      wireLoading(box, v, a);
      const expand = el('button', 'media-expand', { type: 'button', 'aria-label': 'Open full screen' });
      expand.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>';
      expand.addEventListener('click', () => {
        const t = v.currentTime;
        v.pause();
        openLightbox(items, 0, t);
      });
      box.appendChild(expand);
      return box;
    }
    const btn = el('button', 'media-single media-single--image', { type: 'button', 'aria-label': `Open ${a.filename || 'image'}` });
    const img = mediaEl(a);
    btn.appendChild(img);
    wireLoading(btn, img, a);
    btn.addEventListener('click', () => openLightbox(items, 0));
    return btn;
  }

  /** The layout family for a set of width/height ratios (their median), so
   *  wide renders aren't cropped into portrait tiles and phone screenshots
   *  aren't squeezed into landscape ones. */
  function shapeOf(ratios) {
    const r = [...ratios].sort((x, y) => x - y)[Math.floor(ratios.length / 2)];
    if (r >= 1.25) return 'wide';
    if (r <= 0.8) return 'tall';
    return 'square';
  }

  function gallery(items) {
    const wrap = el('div', 'media-gallery');
    const n = items.length;
    if (!n) return wrap;
    if (n === 1) {
      wrap.dataset.count = '1';
      wrap.appendChild(single(items[0], items));
      return wrap;
    }
    const shown = Math.min(n, MAX_TILES);
    wrap.dataset.count = String(shown);
    wrap.dataset.shape = 'square';
    const ratios = [];
    for (let i = 0; i < shown; i++) {
      const extra = i === shown - 1 ? n - shown : 0;
      const t = tile(items[i], i, items, extra);
      const node = t.querySelector('.media-el');
      const measure = () => {
        const w = node.naturalWidth || node.videoWidth;
        const h = node.naturalHeight || node.videoHeight;
        if (w && h) {
          ratios.push(w / h);
          wrap.dataset.shape = shapeOf(ratios);
        }
      };
      node.addEventListener(node.tagName === 'VIDEO' ? 'loadedmetadata' : 'load', measure, { once: true });
      wrap.appendChild(t);
    }
    return wrap;
  }

  // ── Full-screen viewer ─────────────────────────────────────────
  let open = null;

  function openLightbox(items, index, startAt) {
    closeLightbox();
    const prevFocus = document.activeElement;
    const root = el('div', 'media-lightbox', { role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Media viewer' });
    const bar = el('div', 'mlb-bar');
    const count = el('span', 'mlb-count');
    const name = el('span', 'mlb-name');
    const save = el('button', 'mlb-btn', { type: 'button' });
    save.textContent = 'Save';
    const close = el('button', 'mlb-btn mlb-close', { type: 'button', 'aria-label': 'Close' });
    close.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
    bar.append(count, name, save, close);
    const stage = el('div', 'mlb-stage');
    const prev = el('button', 'mlb-nav mlb-prev', { type: 'button', 'aria-label': 'Previous' });
    prev.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>';
    const next = el('button', 'mlb-nav mlb-next', { type: 'button', 'aria-label': 'Next' });
    next.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>';
    root.append(bar, stage, prev, next);

    let at = index;
    function show(i, t) {
      at = (i + items.length) % items.length;
      const a = items[at];
      stage.innerHTML = '';
      const node = mediaEl(a, { controls: true });
      if (node.tagName === 'VIDEO') {
        node.autoplay = true;
        if (t) node.addEventListener('loadedmetadata', () => { node.currentTime = t; }, { once: true });
      }
      stage.appendChild(node);
      count.textContent = items.length > 1 ? `${at + 1} / ${items.length}` : '';
      name.textContent = a.filename || '';
      const multi = items.length > 1;
      prev.hidden = !multi;
      next.hidden = !multi;
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); closeLightbox(); }
      else if (e.key === 'ArrowLeft' && items.length > 1) { e.preventDefault(); show(at - 1); }
      else if (e.key === 'ArrowRight' && items.length > 1) { e.preventDefault(); show(at + 1); }
    }
    prev.addEventListener('click', () => show(at - 1));
    next.addEventListener('click', () => show(at + 1));
    close.addEventListener('click', closeLightbox);
    save.addEventListener('click', () => {
      const a = items[at];
      if (window.aanya && window.aanya.filesSave) {
        window.aanya.filesSave({ fileId: a.id, filename: a.filename }).catch(() => {});
      }
    });
    root.addEventListener('click', (e) => { if (e.target === root || e.target === stage) closeLightbox(); });
    document.addEventListener('keydown', onKey, true);
    document.body.appendChild(root);
    requestAnimationFrame(() => root.classList.add('is-open'));
    show(index, startAt);
    close.focus();
    open = { root, onKey, prevFocus };
  }

  function closeLightbox() {
    if (!open) return;
    const { root, onKey, prevFocus } = open;
    open = null;
    document.removeEventListener('keydown', onKey, true);
    root.querySelectorAll('video').forEach((v) => v.pause());
    root.remove();
    if (prevFocus && prevFocus.focus) prevFocus.focus();
  }

  window.AanyaMedia = { kindOf, split, gallery, openLightbox, closeLightbox };
})();
