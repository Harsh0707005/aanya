// node scripts/test-usage.js
const assert = require('assert');
const { usageView } = require('../renderer/usage.js');

assert.strictEqual(usageView(null), null);
assert.strictEqual(usageView({ daily: null, monthly: null }), null, 'no limits: nothing shown');

let v = usageView({
  daily: { limit_units: 100, used_percent: 10, remaining_percent: 90, resets_in_s: 7200 },
  monthly: { limit_units: 1000, used_percent: 38.2, remaining_percent: 61.8, resets_in_s: 5 * 86400 },
});
assert.strictEqual(v.meters.length, 2);
assert.strictEqual(v.tight.period, 'month', 'the tighter allowance leads');
assert.strictEqual(v.short, '62% left this month');
assert.strictEqual(v.meters[0].resets, 'resets in 5 days');
assert.strictEqual(v.meters[1].resets, 'resets in 2 hours');

v = usageView({ monthly: { limit_units: 10, used_percent: 100, remaining_percent: 0, resets_in_s: 86400 } });
assert.strictEqual(v.tight.level, 'out');
assert.ok(/used up/.test(v.short));

v = usageView({ monthly: { limit_units: 10, used_percent: 95, remaining_percent: 5, resets_in_s: 86400 } });
assert.strictEqual(v.tight.level, 'low');

// an older server: daily numbers only
v = usageView({ limit_units: 200, today: { units: 50 }, resets_in_s: 3600 });
assert.strictEqual(v.short, '75% left today');

v = usageView({ monthly: { limit_units: 1000, used_percent: 0.3, remaining_percent: 99.7, resets_in_s: 86400 } });
assert.strictEqual(v.meters[0].usedText, '<1% used');
console.log('usage: ok');
