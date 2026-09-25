'use strict';

/**
 * Pure, Electron-free sidebar layout math — the min/max table, the clamp that
 * keeps the chat column usable, and the drag / keyboard → width mapping.
 *
 * Loaded two ways from ONE file (no second copy to drift):
 *   - main.js / scripts/test-panel-layout.js  -> require('./lib/panel-layout')
 *   - renderer (no module system under contextIsolation) -> a plain <script>
 *     that lands on window.AanyaPanelLayout (see the UMD wrapper).
 *
 * Model: a sidebar's PREFERRED width is what the user chose (persisted). The
 * EFFECTIVE width is that preference clamped to the current window — so
 * shrinking the window never overwrites the preference, and growing it again
 * restores what the user picked. Only an explicit drag / key press / reset
 * changes the preference.
 */

// Wrapped in a function on purpose: classic <script> tags in the renderer share
// ONE global lexical scope, so top-level `const api` / `const SIDEBAR` here
// would collide with the other lib files (and with app.js). Node's module
// scope hides that; the test loads every script into one shared context.
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AanyaPanelLayout = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  const SIDEBAR = Object.freeze({ min: 220, def: 268, max: 420 });
  const ACTIVITY = Object.freeze({ min: 280, def: 330, max: 640 });
  // The chat column never shrinks below this while a sidebar can still give
  // ground. (The window's own minWidth is 720, so with BOTH sidebars open at
  // their minimums the chat can still be squeezed below this — see
  // resolveLayout().limited; the sidebars' own minimums win over CHAT_MIN.)
  const CHAT_MIN = 420;
  const KEY_STEP = 16;
  const KEY_STEP_LARGE = 48;

  const SIDES = { sidebar: SIDEBAR, activity: ACTIVITY };

  function spec(side) {
    const s = SIDES[side];
    if (!s) throw new Error(`unknown side: ${side}`);
    return s;
  }

  function clamp(n, lo, hi) {
    return Math.min(hi, Math.max(lo, n));
  }

  /**
   * A finite number from a number or a numeric string; NaN for everything else.
   * (Plain Number() would turn null / '' / [] / false into 0 and true into 1 —
   * "no value" must not read as "the narrowest width".)
   */
  function toPx(value) {
    if (typeof value === 'number') return value;
    if (typeof value === 'string' && value.trim() !== '') return Number(value);
    return NaN;
  }

  /** Coerce anything to a whole-pixel width inside the absolute [min,max]. */
  function sanitizeWidth(side, value) {
    const s = spec(side);
    const n = toPx(value);
    if (!Number.isFinite(n)) return s.def;
    return clamp(Math.round(n), s.min, s.max);
  }

  /**
   * Effective widths for the current window.
   * @param {{windowWidth:number, sidebarOpen:boolean, activityOpen:boolean,
   *          sidebarWidth:number, activityWidth:number}} o
   * @returns {{sidebar:number, activity:number, chat:number, limited:boolean}}
   *   sidebar/activity are 0 when collapsed. `limited` is true when the chat
   *   column had to go below CHAT_MIN because the window is too narrow even
   *   with every open sidebar at its minimum.
   */
  function resolveLayout(o) {
    const windowWidth = Math.max(0, Number(o.windowWidth) || 0);
    let s = o.sidebarOpen ? sanitizeWidth('sidebar', o.sidebarWidth) : 0;
    let a = o.activityOpen ? sanitizeWidth('activity', o.activityWidth) : 0;

    const budget = windowWidth - CHAT_MIN;
    const excess = s + a - budget;
    if (excess > 0) {
      // Take the excess from each open sidebar in proportion to how much room
      // it has above its own minimum — never below that minimum.
      const slackS = s ? s - SIDEBAR.min : 0;
      const slackA = a ? a - ACTIVITY.min : 0;
      const slack = slackS + slackA;
      if (slack > 0) {
        const take = Math.min(excess, slack);
        let cutS = Math.round((take * slackS) / slack);
        let cutA = take - cutS;
        // Rounding can push a cut past its own slack by a pixel; hand it over.
        if (cutS > slackS) { cutA += cutS - slackS; cutS = slackS; }
        if (cutA > slackA) { cutS += cutA - slackA; cutA = slackA; }
        s -= cutS;
        a -= cutA;
      }
    }
    const chat = windowWidth - s - a;
    return { sidebar: s, activity: a, chat, limited: chat < CHAT_MIN };
  }

  /**
   * The widest `side` may be right now (used while dragging): its own max, and
   * whatever leaves CHAT_MIN for the chat given the OTHER sidebar's current
   * effective width. Never below the side's min.
   */
  function maxWidthFor(side, ctx) {
    const s = spec(side);
    const otherEffective = ctx && ctx.otherOpen ? Math.max(0, Number(ctx.otherWidth) || 0) : 0;
    const room = (Number(ctx && ctx.windowWidth) || 0) - CHAT_MIN - otherEffective;
    return Math.max(s.min, Math.min(s.max, room));
  }

  function clampWidth(side, want, ctx) {
    const s = spec(side);
    const w = toPx(want);
    const n = Number.isFinite(w) ? Math.round(w) : s.def;
    return clamp(n, s.min, maxWidthFor(side, ctx));
  }

  /**
   * Pointer drag → width. The sidebar's handle sits on its RIGHT edge (moving
   * right grows it); the activity panel's handle is on its LEFT edge (moving
   * left grows it).
   */
  function widthFromDrag(side, startWidth, startX, currentX, ctx) {
    const dx = Number(currentX) - Number(startX);
    const raw = side === 'sidebar' ? Number(startWidth) + dx : Number(startWidth) - dx;
    return clampWidth(side, raw, ctx);
  }

  /**
   * Keyboard on a focused separator. Arrow keys move the separator itself:
   * the sidebar handle moving RIGHT grows the sidebar; the activity handle
   * moving LEFT grows the activity panel. Returns the new width, or null when
   * the key is not one the separator handles.
   */
  function widthFromKey(side, current, key, shift, ctx) {
    const step = shift ? KEY_STEP_LARGE : KEY_STEP;
    const s = spec(side);
    if (key === 'Home') return s.min;
    if (key === 'End') return maxWidthFor(side, ctx);
    let delta;
    if (key === 'ArrowRight') delta = side === 'sidebar' ? step : -step;
    else if (key === 'ArrowLeft') delta = side === 'sidebar' ? -step : step;
    else return null;
    return clampWidth(side, Number(current) + delta, ctx);
  }

  const api = {
    SIDEBAR,
    ACTIVITY,
    CHAT_MIN,
    KEY_STEP,
    KEY_STEP_LARGE,
    sanitizeWidth,
    resolveLayout,
    maxWidthFor,
    clampWidth,
    widthFromDrag,
    widthFromKey,
  };

  return api;
});
