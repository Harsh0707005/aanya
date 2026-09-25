/**
 * Drag-resizable sidebars. Builds on the existing #app.sidebar-collapsed /
 * #app.activity-collapsed classes (app.js still owns those); this only adds
 * the WIDTH: two CSS variables on #app (--sidebar-w / --activity-w) that the
 * stylesheet's #sidebar / #activity read, and two separator handles.
 *
 * The math (min/max, keeping the chat column usable, drag/keyboard -> width)
 * lives in lib/panel-layout.js (window.AanyaPanelLayout) and is unit-tested
 * there. The PREFERRED width is what's persisted (settings.sidebarWidth /
 * activityWidth); the width actually applied is that preference clamped to the
 * current window, re-evaluated on every window resize — so shrinking the window
 * never overwrites what the user chose.
 */
(function (root) {
  'use strict';

  const PL = root.AanyaPanelLayout;
  const SIDES = {
    sidebar: { key: 'sidebarWidth', openKey: 'sidebarOpen', cssVar: '--sidebar-w', handle: 'resize-sidebar', other: 'activity' },
    activity: { key: 'activityWidth', openKey: 'activityOpen', cssVar: '--activity-w', handle: 'resize-activity', other: 'sidebar' },
  };
  const COMMIT_DELAY_MS = 220;

  let deps = null;
  let app = null;
  const handles = {};
  // A width the user has just chosen (drag / key / reset) that has not
  // round-tripped through main + settings yet. Without it a second key press
  // inside the commit delay would start from the stale persisted value.
  const pending = { sidebar: null, activity: null };
  const commitTimers = {};
  let liveTimer = null;

  const windowWidth = () => document.documentElement.clientWidth || root.innerWidth;

  function pref(side) {
    const s = deps.getSettings();
    return pending[side] != null ? pending[side] : s[SIDES[side].key];
  }

  function isOpen(side) {
    return !!deps.getSettings()[SIDES[side].openKey];
  }

  /** Effective widths for now, plus the width each side would open at. */
  function compute() {
    const W = windowWidth();
    const lay = PL.resolveLayout({
      windowWidth: W,
      sidebarOpen: isOpen('sidebar'),
      activityOpen: isOpen('activity'),
      sidebarWidth: pref('sidebar'),
      activityWidth: pref('activity'),
    });
    const shown = {};
    for (const side of Object.keys(SIDES)) {
      const other = SIDES[side].other;
      shown[side] = lay[side] || PL.clampWidth(side, pref(side), {
        windowWidth: W, otherOpen: isOpen(other), otherWidth: lay[other],
      });
    }
    return { W, lay, shown };
  }

  function ctxFor(side, c) {
    const other = SIDES[side].other;
    return { windowWidth: c.W, otherOpen: isOpen(other), otherWidth: c.lay[other] };
  }

  function setVar(side, px) {
    app.style.setProperty(SIDES[side].cssVar, `${px}px`);
  }

  function syncAria(c) {
    for (const side of Object.keys(SIDES)) {
      const h = handles[side];
      const range = PL[side === 'sidebar' ? 'SIDEBAR' : 'ACTIVITY'];
      h.setAttribute('aria-valuemin', String(range.min));
      h.setAttribute('aria-valuemax', String(PL.maxWidthFor(side, ctxFor(side, c))));
      h.setAttribute('aria-valuenow', String(c.shown[side]));
      h.setAttribute('aria-hidden', isOpen(side) ? 'false' : 'true');
      h.tabIndex = isOpen(side) ? 0 : -1;
    }
  }

  /** Re-apply settings + window size to the layout. `live` suppresses the width transition. */
  function apply(opts) {
    if (!app || !deps.getSettings()) return;
    if (opts && opts.live) markLive();
    const c = compute();
    setVar('sidebar', c.shown.sidebar);
    setVar('activity', c.shown.activity);
    syncAria(c);
  }

  function markLive() {
    app.classList.add('layout-live');
    clearTimeout(liveTimer);
    liveTimer = setTimeout(() => {
      if (!app.classList.contains('resizing')) app.classList.remove('layout-live');
    }, 200);
  }

  function commit(side, width) {
    const key = SIDES[side].key;
    pending[side] = width;
    return root.aanya.settingsSet({ [key]: width }).then((s) => {
      pending[side] = null;
      deps.applySettings(s);
    }).catch(() => { pending[side] = null; apply(); });
  }

  function commitSoon(side, width) {
    pending[side] = width;
    clearTimeout(commitTimers[side]);
    commitTimers[side] = setTimeout(() => commit(side, width), COMMIT_DELAY_MS);
  }

  function wireHandle(side) {
    const h = handles[side];

    h.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !isOpen(side)) return;
      e.preventDefault();
      const c0 = compute();
      const startX = e.clientX;
      const startWidth = c0.shown[side];
      let latest = startWidth;
      h.setPointerCapture(e.pointerId);
      app.classList.add('resizing', 'layout-live');
      h.classList.add('dragging');

      const onMove = (ev) => {
        const c = compute();
        latest = PL.widthFromDrag(side, startWidth, startX, ev.clientX, ctxFor(side, c));
        pending[side] = latest;
        setVar(side, latest);
        h.setAttribute('aria-valuenow', String(latest));
      };
      const onUp = (ev) => {
        h.removeEventListener('pointermove', onMove);
        h.removeEventListener('pointerup', onUp);
        h.removeEventListener('pointercancel', onUp);
        try { h.releasePointerCapture(ev.pointerId); } catch { /* already released */ }
        app.classList.remove('resizing');
        h.classList.remove('dragging');
        markLive();
        if (latest !== startWidth) commit(side, latest);
        else pending[side] = null;
      };
      h.addEventListener('pointermove', onMove);
      h.addEventListener('pointerup', onUp);
      h.addEventListener('pointercancel', onUp);
    });

    h.addEventListener('dblclick', () => {
      if (!isOpen(side)) return;
      const def = PL[side === 'sidebar' ? 'SIDEBAR' : 'ACTIVITY'].def;
      markLive();
      commit(side, def);
    });

    h.addEventListener('keydown', (e) => {
      if (!isOpen(side)) return;
      const c = compute();
      const next = PL.widthFromKey(side, c.shown[side], e.key, e.shiftKey, ctxFor(side, c));
      if (next == null) return;
      e.preventDefault();
      markLive();
      pending[side] = next;
      setVar(side, next);
      h.setAttribute('aria-valuenow', String(next));
      commitSoon(side, next);
    });
  }

  function init(d) {
    deps = d;
    app = document.getElementById('app');
    for (const side of Object.keys(SIDES)) {
      handles[side] = document.getElementById(SIDES[side].handle);
      wireHandle(side);
    }
    root.addEventListener('resize', () => apply({ live: true }));
    apply();
  }

  root.AanyaSidebars = {
    init,
    apply,
    // For the verification script (same idea as AanyaOffice._debug).
    _debug: { compute },
  };
})(window);
