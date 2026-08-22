// CommonJS mirror of src/lib/scroll.ts.

'use strict';

const SCROLL_NEAR_BOTTOM_PX = 100;

function isNearBottom(scrollTop, clientHeight, scrollHeight, threshold = SCROLL_NEAR_BOTTOM_PX) {
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

function distanceFromBottom(scrollTop, clientHeight, scrollHeight) {
  return Math.max(0, scrollHeight - scrollTop - clientHeight);
}

module.exports = { SCROLL_NEAR_BOTTOM_PX, isNearBottom, distanceFromBottom };
