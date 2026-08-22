// Pure, testable scroll helpers for the chat list: deciding whether the
// user is at (or near) the bottom of the scrollable message area, and how
// far they've scrolled up from it. Mirrored in web/lib-cjs/scroll.js for
// the hermetic Node test suite (see orchestrator/tests).

export const SCROLL_NEAR_BOTTOM_PX = 100;

export function isNearBottom(
  scrollTop: number,
  clientHeight: number,
  scrollHeight: number,
  threshold = SCROLL_NEAR_BOTTOM_PX,
): boolean {
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

export function distanceFromBottom(
  scrollTop: number,
  clientHeight: number,
  scrollHeight: number,
): number {
  return Math.max(0, scrollHeight - scrollTop - clientHeight);
}
