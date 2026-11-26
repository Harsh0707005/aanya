// Usage meter: how much of the person's allowance is used and left.
// Pure formatting here (tested by scripts/test-usage.js); app.js fetches
// GET /usage and draws what `usageView` returns.
(function (root) {
  'use strict';

  function resetText(seconds, period) {
    const s = Math.max(0, Number(seconds) || 0);
    if (period === 'day') {
      const h = Math.round(s / 3600);
      if (h < 1) return 'resets within the hour';
      return `resets in ${h} hour${h === 1 ? '' : 's'}`;
    }
    const d = Math.round(s / 86400);
    if (d < 1) return 'resets today';
    return `resets in ${d} day${d === 1 ? '' : 's'}`;
  }

  function meter(m, period) {
    if (!m || !(m.limit_units > 0)) return null;
    const used = Math.max(0, Math.min(100, Number(m.used_percent) || 0));
    const left = Math.max(0, Math.min(100, m.remaining_percent != null ? Number(m.remaining_percent) : 100 - used));
    const round = (n) => (n > 0 && n < 1 ? '<1' : String(Math.round(n)));
    return {
      period,
      label: period === 'day' ? 'Today' : 'This month',
      used, left,
      usedText: `${round(used)}% used`,
      leftText: `${round(left)}% left`,
      resets: resetText(m.resets_in_s, period),
      level: left <= 0 ? 'out' : left <= 10 ? 'low' : 'ok',
    };
  }

  /** What to draw for one GET /usage answer. `null` = draw nothing (no limits). */
  function usageView(summary) {
    if (!summary || typeof summary !== 'object') return null;
    let daily = summary.daily;
    // An older server only reports the daily allowance, as numbers.
    if (daily === undefined && summary.limit_units > 0 && summary.today) {
      const used = Number(summary.today.units) || 0;
      daily = {
        limit_units: summary.limit_units,
        used_percent: Math.min(100, (used / summary.limit_units) * 100),
        remaining_percent: Math.max(0, 100 - (used / summary.limit_units) * 100),
        resets_in_s: summary.resets_in_s,
      };
    }
    const meters = [meter(summary.monthly, 'month'), meter(daily, 'day')].filter(Boolean);
    if (!meters.length) return null;
    // The sidebar shows the allowance closest to running out.
    const tight = meters.slice().sort((a, b) => a.left - b.left)[0];
    const short = tight.left <= 0
      ? (tight.period === 'day' ? 'Today’s allowance is used up' : 'This month’s allowance is used up')
      : `${tight.leftText} ${tight.period === 'day' ? 'today' : 'this month'}`;
    return { meters, tight, short };
  }

  const api = { usageView, resetText };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AanyaUsage = api;
})(typeof window !== 'undefined' ? window : globalThis);
