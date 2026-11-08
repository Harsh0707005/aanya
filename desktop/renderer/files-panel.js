/**
 * The "Opened" tab of the right sidebar: files and images opened from a
 * conversation, stacked as individually-closable tabs with a real preview.
 *
 * All decisions that don't need a DOM (which viewer a file gets, the tab
 * reducer — reuse / close-neighbour / LRU cap — text decoding, safe names) are
 * in lib/viewer.js (window.AanyaViewer) and unit-tested there. This file is
 * only the DOM around them, wired to app.js through init() the same way
 * office.js is.
 *
 * ── The two kinds of tab ─────────────────────────────────────────────────
 *  • fileId mode — a SERVER attachment. Key: `${fileId}::${conversationId}`.
 *    Bytes: window.aanya.filesFetch({fileId}) -> main.js files:fetch ->
 *    GET /files/:id -> base64 data URL.
 *  • path mode   — a LOCAL file opened by absolute path. Key:
 *    AanyaViewer.pathTabKey(path) (NUL-prefixed, so it can never collide with a
 *    fileId key). Bytes: window.aanya.filesFetch({path}) -> main.js files:fetch,
 *    which stats and reads the real path.
 *  Images/PDFs -> Blob URLs (revoked on close); text is decoded and held as a
 *  string; the base64 itself is dropped as soon as it has been converted.
 *
 * ── PUBLIC API (window.AanyaFiles) ───────────────────────────────────────
 * AanyaFiles.init(deps)                  wire the panel (app.js calls this once)
 * AanyaFiles.open(item)         -> key|null
 *     Open (or focus) a SERVER attachment. item: { fileId, conversationId,
 *     filename, size, contentType, exchangeId, side, createdAt }.
 * AanyaFiles.openPath(absPath, opts) -> key|null
 *     Open (or focus) a LOCAL file in the panel and reveal it. `absPath` MUST
 *     be absolute (POSIX "/…", or Windows "C:\…" / "\host\…"); anything else
 *     is refused with null and nothing opens. Re-opening the same path focuses
 *     the tab already open for it. opts (optional):
 *        name   {string}  display name for the tab (default: the basename)
 *        origin {string}  where it was referenced, shown in the origin row,
 *                         e.g. "mentioned in aanya's reply"
 *     Returns the tab key, or null on refusal. A missing / unreadable path, a
 *     directory, or a file too big to preview all become a clear error or card
 *     state — never a blank pane or an empty tab.
 * AanyaFiles.closeAll() / reset()
 *     closeAll and reset drop path tabs too. closeForConversation(id) only
 *     closes SERVER tabs for that conversation: a path tab belongs to no
 *     conversation, so it is deliberately left open.
 * AanyaFiles.refresh() / openKeys() / count()
 *     refresh() re-renders (call when the panel becomes visible). openKeys()
 *     returns a Set of every open tab key, path keys included.
 * AanyaFiles._debug { state, runtime, ensureActiveVisible }   test hooks
 *
 * The chat-message wiring that makes a path clickable lives in another file and
 * only needs: AanyaFiles.openPath(absolutePath, { origin: '…' }).
 */
(function (root) {
  'use strict';

  const V = root.AanyaViewer;
  const ICON_BY_KIND = {
    image: 'fileImage', pdf: 'filePdf', archive: 'fileArchive', code: 'fileCode', text: 'fileText', generic: 'fileGeneric',
  };

  let deps = null;
  let ts = V.emptyTabs(); // reducer state: { tabs, activeKey, clock }
  const runtime = new Map(); // key -> per-tab load/view state (kept out of the reducer)
  let els = null;
  let ro = null;

  const $ = (id) => document.getElementById(id);

  /** Basename of a local path, for a display name (keeps dotfiles intact). */
  function pathName(p) {
    const parts = String(p || '').split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : 'file';
  }

  /** The directory part of a local path, for the origin row / menu subtitle. */
  function dirName(p) {
    const s = String(p || '');
    const i = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'));
    return i > 0 ? s.slice(0, i) : s;
  }

  /**
   * main.js wraps an IPC failure as Error('AANYA_API_ERROR:{json}') (Electron
   * keeps only `message` across invoke). Pull the human message back out so a
   * path error reads plainly instead of dumping the encoded payload.
   */
  function decodeIpcError(err) {
    const raw = err && typeof err.message === 'string' ? err.message : '';
    // main.js may still hand back the JSON-encoded form (see serializeErr).
    const m = raw.match(/AANYA_API_ERROR:([\s\S]+)$/);
    if (m) {
      try {
        const p = JSON.parse(m[1]);
        if (p && p.message) return String(p.message);
      } catch { /* fall through to the wrapper strip */ }
    }
    // Electron wraps an invoke rejection as
    //   Error invoking remote method '<channel>': <Name>: <message>
    // — strip it so the panel shows only the human sentence main.js sent.
    const stripped = raw.replace(/^Error invoking remote method '[^']*':\s*/, '').replace(/^[A-Za-z]+Error:\s*/, '');
    return stripped || 'Could not load this file.';
  }

  function icon(kind, size) {
    const fn = root.Icons[ICON_BY_KIND[kind] || 'fileGeneric'];
    return fn(size || 16);
  }

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function tabByKey(key) {
    return ts.tabs.find((t) => t.key === key) || null;
  }

  function activeTab() {
    return ts.activeKey ? tabByKey(ts.activeKey) : null;
  }

  // ── lifecycle ─────────────────────────────────────────────────────────
  function init(d) {
    deps = d;
    els = {
      body: $('activity-files'),
      bar: $('files-bar'),
      strip: $('files-strip'),
      wrap: $('files-strip-wrap'),
      listBtn: $('files-list-btn'),
      closeAll: $('files-close-all'),
      menu: $('files-menu'),
      pane: $('files-pane'),
    };
    els.listBtn.innerHTML = root.Icons.chevronDown(15);
    els.closeAll.addEventListener('click', () => closeAll());
    els.listBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleMenu();
    });
    document.addEventListener('click', (e) => {
      if (!els.menu.hidden && !els.menu.contains(e.target) && e.target !== els.listBtn) closeMenu();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !els.menu.hidden) {
        closeMenu();
        els.listBtn.focus();
      }
    });
    els.strip.addEventListener('scroll', updateFades, { passive: true });
    els.strip.addEventListener('wheel', (e) => {
      // A vertical wheel over a horizontally-scrolling strip should scroll it.
      if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && els.strip.scrollWidth > els.strip.clientWidth) {
        els.strip.scrollLeft += e.deltaY;
        e.preventDefault();
      }
    }, { passive: false });
    els.pane.addEventListener('click', onPaneClick);
    if (typeof ResizeObserver === 'function') {
      ro = new ResizeObserver(() => { ensureActiveVisible(); });
      ro.observe(els.strip);
    }
    renderAll();
  }

  // ── public API ────────────────────────────────────────────────────────
  /**
   * Shared tail of open()/openPath(): adopt the reducer result, start the load
   * (or re-point a reused tab), reveal the panel and return the key. `onReuse`
   * runs only when an existing tab is being focused again.
   */
  function present(r, onReuse) {
    ts = r.state;
    for (const gone of r.evicted) {
      disposeRuntime(gone.key);
      deps.toast(`Closed “${gone.filename}” to keep the list short`);
    }
    if (r.created) {
      runtime.set(r.key, freshRuntime());
      load(r.key);
    } else {
      if (onReuse) onReuse();
      const rt = runtime.get(r.key);
      if (rt && rt.status === 'error') load(r.key);
    }
    deps.onNeedPanel();
    renderAll();
    return r.key;
  }

  /**
   * Open an item (or focus its existing tab).
   * item: { fileId, conversationId, filename, size, contentType, exchangeId, side, createdAt }
   */
  function open(item) {
    if (!item || !item.fileId) return null;
    const r = V.openTab(ts, {
      fileId: String(item.fileId),
      conversationId: item.conversationId == null ? '' : item.conversationId,
      filename: item.filename || 'file',
      size: Number(item.size) || 0,
      contentType: item.contentType || '',
      exchangeId: item.exchangeId || '',
      side: item.side || 'user',
      createdAt: item.createdAt || '',
    });
    return present(r, () => {
      // Same file, opened again from (possibly) a different message: keep the
      // tab, but point "Go to message" at where the user just clicked.
      patchTab(r.key, {
        exchangeId: item.exchangeId || tabByKey(r.key).exchangeId,
        side: item.side || tabByKey(r.key).side,
        createdAt: item.createdAt || tabByKey(r.key).createdAt,
      });
    });
  }

  /**
   * Open (or focus) a LOCAL file by ABSOLUTE path, previewed through the same
   * viewer machinery as a server attachment. Returns the tab key, or null if the
   * path is empty / not absolute (refused: we never guess at a relative path).
   * See the API note at the top of this file.
   */
  function openPath(absPath, opts) {
    const o = opts || {};
    const p = typeof absPath === 'string' ? absPath.trim() : '';
    if (!p || !V.isAbsolutePath(p)) return null;
    const r = V.openPathTab(ts, {
      path: p,
      filename: (o.name && String(o.name).trim()) || pathName(p),
      size: 0,
      contentType: '',
      origin: o.origin ? String(o.origin) : '',
    });
    return present(r);
  }

  function closeTabByKey(key) {
    const r = V.closeTab(ts, key);
    if (!r.closed) return;
    ts = r.state;
    disposeRuntime(key);
    renderAll();
  }

  function closeAll() {
    const r = V.closeAll(ts);
    ts = r.state;
    for (const t of r.closed) disposeRuntime(t.key);
    closeMenu();
    renderAll();
  }

  function closeForConversation(conversationId) {
    const r = V.closeForConversation(ts, conversationId);
    if (!r.closed.length) return;
    ts = r.state;
    for (const t of r.closed) disposeRuntime(t.key);
    renderAll();
  }

  function reset() {
    for (const k of [...runtime.keys()]) disposeRuntime(k);
    ts = V.emptyTabs();
    closeMenu();
    renderAll();
  }

  function openKeys() {
    return new Set(ts.tabs.map((t) => t.key));
  }

  function count() {
    return ts.tabs.length;
  }

  /** Call when the panel becomes visible: measuring the strip needs layout. */
  function refresh() {
    renderAll();
  }

  // ── runtime / loading ─────────────────────────────────────────────────
  function freshRuntime() {
    return { status: 'loading', ui: { wrap: false, md: 'rendered', fit: true }, token: Math.random() };
  }

  function patchTab(key, patch) {
    ts = { ...ts, tabs: ts.tabs.map((t) => (t.key === key ? { ...t, ...patch } : t)) };
  }

  function disposeRuntime(key) {
    const rt = runtime.get(key);
    if (rt && rt.blobUrl) {
      try { URL.revokeObjectURL(rt.blobUrl); } catch { /* ignore */ }
      dropPdf(rt);
    }
    runtime.delete(key);
  }

  async function load(key) {
    const tab = tabByKey(key);
    const rt = runtime.get(key);
    if (!tab || !rt) return;
    rt.status = 'loading';
    rt.error = '';
    const token = (rt.token = Math.random());
    if (rt.blobUrl) {
      try { URL.revokeObjectURL(rt.blobUrl); } catch { /* ignore */ }
      dropPdf(rt);
      rt.blobUrl = '';
    }
    try {
      const isPath = tab.mode === 'path';
      const pre = V.resolveViewer({ filename: tab.filename, contentType: tab.contentType });
      // A SERVER file that is a card from its name / declared type alone (a PDF,
      // a zip, a HEIC…) needs no bytes to show one — don't download it (or, above
      // the 25MB cap, pop main.js's Save dialog) just to draw a card. A LOCAL path
      // always fetches instead: that is what turns a missing / unreadable /
      // directory path into an honest error rather than a card for a file that
      // isn't there.
      if (!isPath && pre.kind === 'card' && (V.extOf(tab.filename) || tab.contentType)) {
        rt.info = pre;
        rt.size = tab.size;
        rt.status = 'card';
        rt.reason = pre.reason || 'binary';
        renderAll();
        return;
      }
      const res = await root.aanya.filesFetch(
        isPath ? { path: tab.path, filename: tab.filename } : { fileId: tab.fileId, filename: tab.filename });
      // The tab may have been closed (or re-loaded) while the bytes were in flight.
      if (runtime.get(key) !== rt || rt.token !== token) return;
      const filename = tab.filename && tab.filename !== 'file' ? tab.filename : (res.filename || 'file');
      if (filename !== tab.filename) patchTab(key, { filename });
      const contentType = res.contentType || tab.contentType || '';
      const info = V.resolveViewer({ filename, contentType });
      rt.info = info;
      rt.size = res.size || tab.size;
      if (res.tooLarge) {
        // main.js already offered a Save dialog for this one.
        rt.status = 'card';
        rt.reason = 'too-large';
        rt.info = { ...info, kind: 'card' };
      } else if (info.kind === 'card') {
        rt.status = 'card';
        rt.reason = info.reason || 'binary';
      } else {
        const parsed = V.parseDataUrl(res.dataUrl);
        if (!parsed) throw new Error('The file came back in an unexpected format.');
        const bytes = V.base64ToBytes(parsed.base64);
        if (info.kind === 'image') {
          rt.blobUrl = URL.createObjectURL(new Blob([bytes], { type: V.imageMime(filename, contentType) }));
          rt.status = 'ready';
        } else if (info.kind === 'pdf') {
          rt.pdfBytes = bytes;          // rendered page by page by pdf.js (see renderPdfInto)
          rt.ui.zoom = rt.ui.zoom || 1;
          rt.status = 'ready';
        } else {
          const dec = V.decodeTextPreview(bytes);
          if (dec.ok) {
            rt.text = dec;
            rt.status = 'ready';
          } else {
            rt.status = 'card';
            rt.reason = dec.reason; // 'binary' | 'too-large'
            rt.info = { ...info, kind: 'card' };
          }
        }
      }
    } catch (err) {
      if (runtime.get(key) !== rt || rt.token !== token) return;
      rt.status = 'error';
      rt.error = decodeIpcError(err);
    }
    renderAll();
  }

  // ── rendering ─────────────────────────────────────────────────────────
  function renderAll() {
    if (!els) return;
    renderBar();
    renderPane();
    deps.onCountChange(ts.tabs.length);
  }

  function renderBar() {
    const has = ts.tabs.length > 0;
    els.bar.hidden = !has;
    if (!has) {
      els.strip.replaceChildren();
      closeMenu();
      return;
    }
    const hadFocus = els.strip.contains(document.activeElement);
    const frag = document.createDocumentFragment();
    for (const t of ts.tabs) {
      const rt = runtime.get(t.key) || {};
      const info = rt.info || V.resolveViewer({ filename: t.filename, contentType: t.contentType });
      const active = t.key === ts.activeKey;
      const wrap = el('div', 'ftab' + (active ? ' active' : '') + (rt.status === 'error' ? ' errored' : ''));
      wrap.dataset.key = t.key;
      const main = el('button', 'ftab-main');
      main.type = 'button';
      main.setAttribute('role', 'tab');
      main.setAttribute('aria-selected', active ? 'true' : 'false');
      main.tabIndex = active ? 0 : -1;
      main.title = t.filename;
      const ico = el('span', 'ftab-ico');
      ico.innerHTML = icon(info.iconKind, 14);
      const name = el('span', 'ftab-name', t.filename);
      main.append(ico, name);
      if (rt.status === 'loading') main.append(el('span', 'ftab-spin'));
      main.addEventListener('click', () => activate(t.key));
      main.addEventListener('auxclick', (e) => {
        if (e.button === 1) { e.preventDefault(); closeTabByKey(t.key); }
      });
      main.addEventListener('keydown', (e) => onTabKey(e, t.key));
      const x = el('button', 'ftab-x');
      x.type = 'button';
      x.tabIndex = -1;
      x.title = `Close ${t.filename}`;
      x.setAttribute('aria-label', `Close ${t.filename}`);
      x.innerHTML = root.Icons.x(12);
      x.addEventListener('click', (e) => { e.stopPropagation(); closeTabByKey(t.key); });
      wrap.append(main, x);
      frag.append(wrap);
    }
    els.strip.replaceChildren(frag);
    els.listBtn.title = `All opened files (${ts.tabs.length})`;
    els.closeAll.hidden = false;
    if (hadFocus) {
      const a = els.strip.querySelector('.ftab.active .ftab-main');
      if (a) a.focus({ preventScroll: true });
    }
    if (!els.menu.hidden) renderMenu();
    requestAnimationFrame(ensureActiveVisible);
  }

  function activate(key) {
    ts = V.activateTab(ts, key);
    renderAll();
  }

  function onTabKey(e, key) {
    let target = null;
    if (e.key === 'ArrowRight') target = V.neighborKey(ts, key, 1);
    else if (e.key === 'ArrowLeft') target = V.neighborKey(ts, key, -1);
    else if (e.key === 'Home') target = ts.tabs[0] && ts.tabs[0].key;
    else if (e.key === 'End') target = ts.tabs[ts.tabs.length - 1] && ts.tabs[ts.tabs.length - 1].key;
    else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      closeTabByKey(key);
      return;
    } else return;
    e.preventDefault();
    if (target) {
      activate(target);
      const b = els.strip.querySelector('.ftab.active .ftab-main');
      if (b) b.focus();
    }
  }

  function ensureActiveVisible() {
    const a = els.strip.querySelector('.ftab.active');
    if (a) {
      const pad = 28; // clears the edge fade
      const l = a.offsetLeft;
      const r = l + a.offsetWidth;
      if (l - pad < els.strip.scrollLeft) els.strip.scrollLeft = Math.max(0, l - pad);
      else if (r + pad > els.strip.scrollLeft + els.strip.clientWidth) {
        els.strip.scrollLeft = r + pad - els.strip.clientWidth;
      }
    }
    updateFades();
  }

  function updateFades() {
    const s = els.strip;
    els.wrap.classList.toggle('fade-l', s.scrollLeft > 1);
    els.wrap.classList.toggle('fade-r', s.scrollLeft + s.clientWidth < s.scrollWidth - 1);
  }

  // All-items menu: the "I have twelve of these" affordance.
  function toggleMenu() {
    if (els.menu.hidden) {
      renderMenu();
      els.menu.hidden = false;
      els.listBtn.setAttribute('aria-expanded', 'true');
    } else closeMenu();
  }

  function closeMenu() {
    if (!els) return;
    els.menu.hidden = true;
    els.listBtn.setAttribute('aria-expanded', 'false');
  }

  /** The one-line subtitle for a tab: a conversation title, or a path's directory. */
  function tabSubtitle(t) {
    return t.mode === 'path' ? dirName(t.path) : deps.conversationTitle(t.conversationId);
  }

  function renderMenu() {
    const frag = document.createDocumentFragment();
    for (const t of ts.tabs) {
      const rt = runtime.get(t.key) || {};
      const info = rt.info || V.resolveViewer({ filename: t.filename, contentType: t.contentType });
      const row = el('div', 'fmenu-row' + (t.key === ts.activeKey ? ' active' : ''));
      const b = el('button', 'fmenu-item');
      b.type = 'button';
      b.setAttribute('role', 'menuitem');
      const ico = el('span', 'fmenu-ico');
      ico.innerHTML = icon(info.iconKind, 15);
      const txt = el('span', 'fmenu-txt');
      txt.append(el('span', 'fmenu-name', t.filename), el('span', 'fmenu-sub', tabSubtitle(t)));
      b.append(ico, txt);
      b.addEventListener('click', () => { activate(t.key); closeMenu(); });
      const x = el('button', 'fmenu-x');
      x.type = 'button';
      x.title = `Close ${t.filename}`;
      x.setAttribute('aria-label', `Close ${t.filename}`);
      x.innerHTML = root.Icons.x(12);
      x.addEventListener('click', (e) => { e.stopPropagation(); closeTabByKey(t.key); });
      row.append(b, x);
      frag.append(row);
    }
    els.menu.replaceChildren(frag);
  }

  // ── the preview pane ──────────────────────────────────────────────────
  function renderPane() {
    const tab = activeTab();
    if (!tab) {
      const e = el('div', 'files-empty');
      const ico = el('span', 'ae-icon');
      ico.innerHTML = root.Icons.fileGeneric(20);
      e.append(
        ico,
        el('span', 'files-empty-title', 'Nothing opened'),
        el('span', 'files-empty-sub', 'Click an attachment in a conversation to preview it here.'),
      );
      els.pane.replaceChildren(e);
      return;
    }
    const rt = runtime.get(tab.key) || freshRuntime();
    const info = rt.info || V.resolveViewer({ filename: tab.filename, contentType: tab.contentType });
    const rootEl = el('div', 'fv');
    rootEl.dataset.key = tab.key;
    rootEl.dataset.kind = rt.status === 'ready' ? info.kind : rt.status;
    rootEl.append(renderHead(tab, rt, info), renderOrigin(tab));
    if (rt.status === 'ready') rootEl.append(renderToolbar(tab, rt, info));
    rootEl.append(renderView(tab, rt, info));
    els.pane.replaceChildren(rootEl);
  }

  function metaLine(tab, rt, info) {
    const parts = [info.label];
    const size = rt.size || tab.size;
    if (size) parts.push(V.formatBytes(size));
    if (rt.dims) parts.push(`${rt.dims.w} × ${rt.dims.h}`);
    if (rt.pdfPages) parts.push(`${rt.pdfPages} ${rt.pdfPages === 1 ? 'page' : 'pages'}`);
    if (rt.text && rt.status === 'ready') parts.push(`${rt.text.lines.toLocaleString()} ${rt.text.lines === 1 ? 'line' : 'lines'}`);
    return parts.join(' · ');
  }

  function renderHead(tab, rt, info) {
    const head = el('div', 'fv-head');
    const ico = el('span', 'fv-icon');
    ico.innerHTML = icon(info.iconKind, 20);
    const titles = el('div', 'fv-titles');
    const name = el('div', 'fv-name', tab.filename);
    name.title = tab.filename;
    const sub = el('div', 'fv-sub', metaLine(tab, rt, info));
    sub.dataset.role = 'meta';
    titles.append(name, sub);
    head.append(ico, titles);
    return head;
  }

  function renderOrigin(tab) {
    if (tab.mode === 'path') return renderPathOrigin(tab);
    const row = el('div', 'fv-origin');
    const text = el('div', 'fv-origin-text');
    const title = deps.conversationTitle(tab.conversationId);
    const who = tab.side === 'assistant' ? 'shared by aanya' : 'attached by you';
    const when = tab.createdAt ? deps.fmtClock(tab.createdAt) : '';
    const k = el('span', 'fv-origin-k', 'From');
    const conv = el('span', 'fv-origin-conv', title);
    conv.title = title;
    const rest = el('span', 'fv-origin-rest', `${who}${when ? ' · ' + when : ''}`);
    text.append(k, conv, rest);
    const jump = el('button', 'fv-jump');
    jump.type = 'button';
    jump.dataset.act = 'jump';
    jump.title = 'Switch to that conversation and highlight the message';
    jump.innerHTML = `${root.Icons.locate(13)}<span>Go to message</span>`;
    row.append(text, jump);
    return row;
  }

  /**
   * Origin row for a path tab: there is no conversation to jump back to, so show
   * where the file lives (the full path is in the tooltip) plus the optional
   * origin note the caller passed to openPath(). No "Go to message".
   */
  function renderPathOrigin(tab) {
    const row = el('div', 'fv-origin');
    const text = el('div', 'fv-origin-text');
    const k = el('span', 'fv-origin-k', 'Path');
    const name = el('span', 'fv-origin-conv', tab.filename);
    name.title = tab.path;
    const dir = dirName(tab.path);
    const rest = el('span', 'fv-origin-rest', (tab.origin ? `${tab.origin} · ` : '') + dir);
    rest.title = tab.path;
    text.append(k, name, rest);
    row.append(text);
    return row;
  }

  function tbButton(act, label, iconHtml, opts = {}) {
    const b = el('button', 'fv-btn' + (opts.primary ? ' primary' : ''));
    b.type = 'button';
    b.dataset.act = act;
    b.innerHTML = `${iconHtml || ''}<span>${label}</span>`;
    if (opts.pressed !== undefined) b.setAttribute('aria-pressed', opts.pressed ? 'true' : 'false');
    if (opts.title) b.title = opts.title;
    return b;
  }

  function renderToolbar(tab, rt, info) {
    const bar = el('div', 'fv-toolbar');
    const left = el('div', 'fv-tools');
    const right = el('div', 'fv-tools');
    if (info.kind === 'image') {
      left.append(tbButton('fit', rt.ui.fit ? 'Actual size' : 'Fit', root.Icons.expand(14), {
        pressed: !rt.ui.fit, title: 'Toggle between fit-to-panel and actual size',
      }));
    } else if (info.kind === 'pdf') {
      const z = rt.ui.zoom || 1;
      left.append(tbButton('zoomout', '−', null, { title: 'Zoom out' }));
      left.append(tbButton('zoomfit', z === 1 ? 'Fit width' : `${Math.round(z * 100)}%`, null, { pressed: z !== 1, title: 'Fit the page to the panel' }));
      left.append(tbButton('zoomin', '+', null, { title: 'Zoom in' }));
    } else if (V.isTextKind(info.kind)) {
      if (info.kind === 'markdown') {
        const seg = el('div', 'fv-seg');
        for (const [mode, label] of [['rendered', 'Rendered'], ['source', 'Source']]) {
          const b = el('button', rt.ui.md === mode ? 'active' : '', label);
          b.type = 'button';
          b.dataset.act = 'md';
          b.dataset.mode = mode;
          seg.append(b);
        }
        left.append(seg);
      }
      if (info.kind !== 'markdown' || rt.ui.md === 'source') {
        left.append(tbButton('wrap', 'Wrap', root.Icons.wrap(14), { pressed: rt.ui.wrap, title: 'Toggle line wrapping' }));
      }
      left.append(tbButton('copy', 'Copy', root.Icons.copy(14), { title: 'Copy the whole file to the clipboard' }));
    }
    // A path tab IS the local file, so "Save as…" is meaningless there — it
    // keeps only "Open".
    if (tab.mode !== 'path') {
      right.append(tbButton('save', 'Save as…', root.Icons.download(14), { title: 'Save a copy of this file' }));
    }
    if (V.canOpenExternally(tab.filename)) {
      right.append(tbButton('open', 'Open', root.Icons.external(14), { title: 'Open in your default app' }));
    }
    bar.append(left, right);
    return bar;
  }

  // ── PDF: pdf.js, bundled (renderer/vendor/pdfjs), drawn page by page onto
  // canvases that fit the pane's width. Chromium's own viewer in an <iframe>
  // painted only a strip of the frame inside this app, whatever the frame's
  // size — so the pages are drawn here, like any other content.
  let pdfjsPromise = null;
  function ensurePdfJs() {
    if (!pdfjsPromise) {
      pdfjsPromise = import('./vendor/pdfjs/pdf.min.mjs').then((m) => {
        m.GlobalWorkerOptions.workerSrc = new URL('./vendor/pdfjs/pdf.worker.min.mjs', document.baseURI).href;
        return m;
      }).catch((err) => { pdfjsPromise = null; throw err; });
    }
    return pdfjsPromise;
  }

  const PDF_PAD = 14;
  const PDF_ZOOM_MIN = 0.5;
  const PDF_ZOOM_MAX = 3;

  async function renderPdfInto(tab, rt, view, pages) {
    const token = (rt.pdfToken = (rt.pdfToken || 0) + 1);
    const stale = () => rt.pdfToken !== token || !view.isConnected;
    rt.pdfView = view;
    rt.pdfPagesEl = pages;
    wirePdfGestures(tab, rt, view, pages);
    try {
      const pdfjs = await ensurePdfJs();
      if (stale()) return;
      if (!rt.pdfDoc) {
        rt.pdfDoc = await pdfjs.getDocument({ data: rt.pdfBytes.slice(0) }).promise;
        rt.pdfPages = rt.pdfDoc.numPages;
        const sub = els.pane.querySelector('.fv-sub[data-role="meta"]');
        if (sub && activeTab() && activeTab().key === tab.key) sub.textContent = metaLine(tab, rt, rt.info);
      }
      if (stale()) return;
      const zoom = rt.ui.zoom || 1;
      const avail = Math.max(120, view.clientWidth - PDF_PAD * 2);
      const dpr = Math.min(3, window.devicePixelRatio || 1);
      const keepLeft = view.scrollLeft;
      const keepTop = view.scrollTop;
      const frag = document.createDocumentFragment();
      for (let n = 1; n <= rt.pdfDoc.numPages; n++) {
        const page = await rt.pdfDoc.getPage(n);
        if (stale()) return;
        const base = page.getViewport({ scale: 1 });
        const scale = (avail / base.width) * zoom;
        const vp = page.getViewport({ scale });
        const canvas = el('canvas', 'fv-page');
        canvas.width = Math.round(vp.width * dpr);
        canvas.height = Math.round(vp.height * dpr);
        canvas.dataset.w = String(Math.round(vp.width));
        canvas.dataset.h = String(Math.round(vp.height));
        canvas.style.width = `${Math.round(vp.width)}px`;
        canvas.style.height = `${Math.round(vp.height)}px`;
        canvas.dataset.page = String(n);
        canvas.setAttribute('aria-label', `Page ${n} of ${rt.pdfDoc.numPages}`);
        frag.append(canvas);
        const ctx = canvas.getContext('2d', { alpha: false });
        await page.render({ canvasContext: ctx, viewport: vp, transform: dpr === 1 ? null : [dpr, 0, 0, dpr, 0, 0] }).promise;
        if (stale()) return;
      }
      // Swap all pages at once so the scroll position survives a re-render
      // (emptying the container first would clamp it to the top).
      pages.replaceChildren(frag);
      rt.pdfRenderedZoom = zoom;
      view.scrollLeft = keepLeft;
      view.scrollTop = keepTop;
      updatePdfChrome(rt, view);
      // Re-fit when the pane is resized (the sidebar is draggable).
      if (!rt.pdfRo && typeof ResizeObserver === 'function') {
        let last = view.clientWidth;
        let timer = null;
        rt.pdfRo = new ResizeObserver(() => {
          if (!view.isConnected) return;
          const w = view.clientWidth;
          if (Math.abs(w - last) < 8) return;
          last = w;
          clearTimeout(timer);
          timer = setTimeout(() => { if (view.isConnected) renderPdfInto(tab, rt, view, pages); }, 150);
        });
        rt.pdfRo.observe(view);
      }
    } catch (err) {
      if (stale()) return;
      rt.status = 'card';
      rt.reason = 'pdf';
      rt.error = err && err.message ? err.message : String(err);
      rt.errorStack = err && err.stack ? String(err.stack).slice(0, 600) : '';
      rt.info = { ...(rt.info || {}), kind: 'card' };
      renderAll();
    }
  }

  function clampZoom(z) {
    return Math.min(PDF_ZOOM_MAX, Math.max(PDF_ZOOM_MIN, Math.round(z * 100) / 100));
  }

  /** Zoom to `zoom`, keeping the document point under `anchor` (view-relative
   * px) where it is. The existing canvases are CSS-scaled at once (aspect
   * kept), and a sharp re-render follows once the gesture settles. */
  function setPdfZoom(tab, rt, zoom, anchor) {
    const view = rt.pdfView;
    const pages = rt.pdfPagesEl;
    if (!view || !pages || !view.isConnected) return;
    zoom = clampZoom(zoom);
    const prev = rt.ui.zoom || 1;
    if (zoom === prev) return;
    const f = zoom / prev;
    const ax = anchor ? anchor.x : view.clientWidth / 2;
    const ay = anchor ? anchor.y : view.clientHeight / 2;
    const sl = view.scrollLeft;
    const st = view.scrollTop;
    rt.ui.zoom = zoom;
    const rz = rt.pdfRenderedZoom || prev;
    for (const c of pages.querySelectorAll('canvas.fv-page')) {
      c.style.width = `${Math.round(Number(c.dataset.w) * zoom / rz)}px`;
      c.style.height = `${Math.round(Number(c.dataset.h) * zoom / rz)}px`;
    }
    view.scrollLeft = Math.max(0, (sl + ax) * f - ax);
    view.scrollTop = Math.max(0, (st + ay) * f - ay);
    updatePdfChrome(rt, view);
    clearTimeout(rt.pdfZoomTimer);
    rt.pdfZoomTimer = setTimeout(() => { if (view.isConnected && rt.pdfRenderedZoom !== rt.ui.zoom) renderPdfInto(tab, rt, view, pages); }, 220);
  }

  /** The zoom label/buttons and the pan cursor, without rebuilding the pane. */
  function updatePdfChrome(rt, view) {
    const z = rt.ui.zoom || 1;
    const fit = els.pane.querySelector('[data-act="zoomfit"]');
    if (fit) {
      const span = fit.querySelector('span') || fit;
      span.textContent = z === 1 ? 'Fit width' : `${Math.round(z * 100)}%`;
      fit.setAttribute('aria-pressed', z !== 1 ? 'true' : 'false');
    }
    const pannable = view.scrollWidth > view.clientWidth + 2 || view.scrollHeight > view.clientHeight + 2;
    view.classList.toggle('is-pannable', pannable);
  }

  /** Pinch (ctrl+wheel) and double-click zoom at the cursor; drag to pan. */
  function wirePdfGestures(tab, rt, view, pages) {
    if (view._pdfWired) return;
    view._pdfWired = true;
    const anchorOf = (e) => { const r = view.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
    view.addEventListener('wheel', (e) => {
      if (!e.ctrlKey && !e.metaKey) return;          // a trackpad pinch arrives as ctrl+wheel
      e.preventDefault();
      const f = Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.002));
      setPdfZoom(tab, rt, (rt.ui.zoom || 1) * f, anchorOf(e));
    }, { passive: false });
    view.addEventListener('dblclick', (e) => {
      if (!e.target.closest('canvas.fv-page')) return;
      e.preventDefault();
      setPdfZoom(tab, rt, (rt.ui.zoom || 1) > 1.05 ? 1 : 2, anchorOf(e));
    });
    let drag = null;
    view.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || !e.target.closest('canvas.fv-page')) return;
      if (!view.classList.contains('is-pannable')) return;
      drag = { x: e.clientX, y: e.clientY, sl: view.scrollLeft, st: view.scrollTop, moved: false };
      view.classList.add('is-panning');
      e.preventDefault();
    });
    const move = (e) => {
      if (!drag) return;
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) > 2) drag.moved = true;
      view.scrollLeft = drag.sl - dx;
      view.scrollTop = drag.st - dy;
    };
    const end = () => { if (!drag) return; drag = null; view.classList.remove('is-panning'); };
    window.addEventListener('mousemove', move);
    window.addEventListener('mouseup', end);
    view.addEventListener('scroll', () => updatePdfChrome(rt, view), { passive: true });
  }

  function dropPdf(rt) {
    if (!rt) return;
    rt.pdfToken = (rt.pdfToken || 0) + 1;
    if (rt.pdfRo) { try { rt.pdfRo.disconnect(); } catch { /* ignore */ } rt.pdfRo = null; }
    clearTimeout(rt.pdfZoomTimer);
    rt.pdfView = null;
    rt.pdfPagesEl = null;
    if (rt.pdfDoc) { try { rt.pdfDoc.destroy(); } catch { /* ignore */ } rt.pdfDoc = null; }
    rt.pdfBytes = null;
  }

  function renderView(tab, rt, info) {
    const view = el('div', 'fv-view');
    if (rt.status === 'loading') {
      view.classList.add('is-loading');
      for (let i = 0; i < 5; i++) {
        const sk = el('div', 'skeleton-row');
        sk.style.height = i === 0 ? '160px' : '14px';
        sk.style.width = i === 0 ? '100%' : `${88 - i * 11}%`;
        view.append(sk);
      }
      return view;
    }
    if (rt.status === 'error') {
      view.append(card({
        iconKind: info.iconKind,
        title: 'Couldn’t load this file',
        text: rt.error,
        actions: [tbButton('retry', 'Try again', root.Icons.refresh(14), { primary: true })],
        tone: 'error',
      }));
      return view;
    }
    if (rt.status === 'card') {
      const reasons = {
        binary: 'There’s no inline preview for this type of file.',
        'unsupported-image': 'This image format can’t be shown inline.',
        pdf: 'PDFs open best in your default viewer.',
      };
      let text = reasons[rt.reason] || 'There’s no inline preview for this file.';
      if (rt.reason === 'too-large') {
        const size = V.formatBytes(rt.size || tab.size);
        text = `At ${size} this is too large to preview here.`;
      }
      const actions = [];
      if (tab.mode !== 'path') actions.push(tbButton('save', 'Save as…', root.Icons.download(14), { primary: true }));
      if (V.canOpenExternally(tab.filename)) actions.push(tbButton('open', 'Open in default app', root.Icons.external(14)));
      view.append(card({ iconKind: info.iconKind, title: info.label, text, actions }));
      return view;
    }
    if (info.kind === 'image') {
      view.classList.add('fv-stage');
      if (!rt.ui.fit) view.classList.add('actual');
      const img = el('img', 'fv-img');
      img.alt = tab.filename;
      img.src = rt.blobUrl;
      img.draggable = false;
      img.addEventListener('load', () => {
        rt.dims = { w: img.naturalWidth, h: img.naturalHeight };
        const sub = els.pane.querySelector('.fv-sub[data-role="meta"]');
        if (sub && activeTab() && activeTab().key === tab.key) sub.textContent = metaLine(tab, rt, info);
      });
      img.addEventListener('error', () => {
        rt.status = 'card';
        rt.reason = 'unsupported-image';
        rt.info = { ...info, kind: 'card' };
        renderAll();
      });
      img.addEventListener('click', () => { rt.ui.fit = !rt.ui.fit; renderPane(); });
      view.append(img);
      return view;
    }
    if (info.kind === 'pdf') {
      view.classList.add('fv-pdfdoc');
      const pages = el('div', 'fv-pages');
      view.append(pages);
      renderPdfInto(tab, rt, view, pages);
      return view;
    }
    // text / code / markdown
    const dec = rt.text;
    if (info.kind === 'markdown' && rt.ui.md === 'rendered') {
      view.classList.add('fv-mdwrap');
      const md = el('div', 'fv-md');
      md.innerHTML = root.AanyaMarkdown.renderMarkdownLite(dec.shown);
      view.append(md);
    } else {
      view.classList.add('fv-codewrap');
      const pre = el('pre', 'fv-code' + (rt.ui.wrap ? ' wrap' : ''));
      const code = el('code');
      code.textContent = dec.shown;
      pre.append(code);
      view.append(pre);
    }
    if (dec.truncated) {
      const note = el('div', 'fv-note',
        `Showing the first ${dec.shown.length.toLocaleString()} of ${dec.text.length.toLocaleString()} characters. Copy and Save as… include everything.`);
      view.append(note);
    }
    return view;
  }

  function card({ iconKind, title, text, actions, tone }) {
    const c = el('div', 'fv-card' + (tone ? ` ${tone}` : ''));
    const ico = el('span', 'fv-card-icon');
    ico.innerHTML = icon(iconKind, 30);
    c.append(ico, el('div', 'fv-card-title', title));
    if (text) c.append(el('div', 'fv-card-text', text));
    if (actions && actions.length) {
      const row = el('div', 'fv-card-actions');
      row.append(...actions);
      c.append(row);
    }
    return c;
  }

  // ── actions ───────────────────────────────────────────────────────────
  async function onPaneClick(e) {
    const a = e.target.closest('a[href]');
    if (a) {
      e.preventDefault();
      root.aanya.openExternal(a.getAttribute('href'));
      return;
    }
    const copyCode = e.target.closest('.md-copy');
    if (copyCode) {
      const code = copyCode.parentElement.querySelector('code');
      if (code) copyText(code.textContent || '', copyCode, 'Copy');
      return;
    }
    const btn = e.target.closest('[data-act]');
    if (!btn) return;
    const tab = activeTab();
    if (!tab) return;
    const rt = runtime.get(tab.key);
    switch (btn.dataset.act) {
      case 'jump': deps.jumpToOrigin(tab); break;
      case 'retry': load(tab.key); renderAll(); break;
      case 'fit': rt.ui.fit = !rt.ui.fit; renderPane(); break;
      case 'zoomin': setPdfZoom(tab, rt, (rt.ui.zoom || 1) * 1.25); break;
      case 'zoomout': setPdfZoom(tab, rt, (rt.ui.zoom || 1) / 1.25); break;
      case 'zoomfit': setPdfZoom(tab, rt, 1); break;
      case 'wrap': rt.ui.wrap = !rt.ui.wrap; renderPane(); break;
      case 'md': rt.ui.md = btn.dataset.mode; renderPane(); break;
      case 'copy': if (rt && rt.text) copyText(rt.text.text, btn, 'Copy'); break;
      case 'save': await doSave(tab); break;
      case 'open': await doOpen(tab); break;
      default: break;
    }
  }

  function copyText(text, btn, label) {
    const span = btn.querySelector('span') || btn;
    navigator.clipboard.writeText(text).then(() => {
      span.textContent = 'Copied';
      setTimeout(() => { span.textContent = label; }, 1300);
    }).catch(() => deps.toast('Couldn’t copy to the clipboard'));
  }

  async function doSave(tab) {
    if (tab.mode === 'path') return; // the file is already on disk (Save is hidden for path tabs)
    try {
      const r = await root.aanya.filesSave({ fileId: tab.fileId, filename: tab.filename });
      if (r && r.saved) deps.toast(`Saved ${V.safeFilename(tab.filename)}`);
    } catch (err) {
      deps.toast((err && err.message) || 'Save failed');
    }
  }

  async function doOpen(tab) {
    try {
      const r = tab.mode === 'path'
        ? await root.aanya.filesOpen({ path: tab.path, filename: tab.filename })
        : await root.aanya.filesOpen({ fileId: tab.fileId, filename: tab.filename });
      if (r && r.opened === false) {
        deps.toast(r.reason === 'not-allowed'
          ? 'That type of file can only be saved, not opened.'
          : `Couldn’t open it${r.message ? ': ' + r.message : ''}`);
      }
    } catch (err) {
      deps.toast((err && err.message) || 'Couldn’t open the file');
    }
  }

  root.AanyaFiles = {
    init, open, openPath, closeAll, closeForConversation, reset, refresh, openKeys, count,
    // Test/verification hooks (same idea as AanyaOffice._debug).
    _debug: {
      state: () => ts,
      runtime: () => runtime,
      ensureActiveVisible,
    },
  };
})(window);
