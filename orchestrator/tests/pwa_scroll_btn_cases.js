// Hermetic Node checks for the PWA scroll-to-bottom button:
//  1) pure scroll-state logic (isNearBottom / distanceFromBottom) works
//     for "at bottom", "scrolled up", and threshold edges;
//  2) the chat component renders the button only when scrolled up, wires
//     onScroll + click-to-bottom, and re-pins to bottom on new messages;
//  3) the button is styled as a small centered circle above the composer;
//  4) the shell version was bumped so iPhones refresh the service worker.
// No browser, no network.
'use strict';

const path = require('path');
const fs = require('fs');

const WEB = path.join(__dirname, '../../web');

const md = require(path.join(WEB, 'lib-cjs'));
const ui = md.AanyaPwaUI;

const chatSrc = fs.readFileSync(path.join(WEB, 'src/components/Chat.tsx'), 'utf8');
const css = fs.readFileSync(path.join(WEB, 'src/app/globals.css'), 'utf8');
const layout = fs.readFileSync(path.join(WEB, 'src/app/layout.tsx'), 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) console.log('  ok  ' + name);
  else { failed += 1; console.error('  FAIL  ' + name); }
}

console.log('# isNearBottom logic');
check(typeof ui.isNearBottom === 'function', 'isNearBottom is exported');
check(ui.isNearBottom(0, 600, 600) === true, 'at exact bottom -> true');
check(ui.isNearBottom(550, 600, 1200) === true, 'within 100px threshold -> true');
check(ui.isNearBottom(400, 600, 1200) === false, 'scrolled up 200px -> false');
check(ui.isNearBottom(540, 600, 1200, 50) === false, 'custom tighter threshold respected');
check(ui.distanceFromBottom(0, 600, 900) === 300, 'distanceFromBottom 300px');
check(ui.distanceFromBottom(700, 600, 900) === 0, 'distanceFromBottom clamped >= 0');
check(ui.SCROLL_NEAR_BOTTOM_PX === 100, 'default threshold constant exported');

console.log('# Chat component');
check(
  chatSrc.includes('onScroll={updateScrollState}') || chatSrc.includes('onScroll={onScroll}'),
  'chat list wires onScroll',
);
check(chatSrc.includes('isNearBottom(el.scrollTop, el.clientHeight, el.scrollHeight)'), 'near-bottom computed from scroll values');
check(chatSrc.includes('id="scroll-bottom-btn"'), 'button element rendered');
check(chatSrc.includes('showScrollBtn &&'), 'button rendered conditionally (only when scrolled up)');
check(chatSrc.includes('onClick={scrollToBottom}'), 'click scrolls back to bottom');
check(chatSrc.includes('chatRef.current.scrollHeight'), 'scrollTo uses scrollHeight (latest message)');
check(chatSrc.includes('behavior: "smooth"'), 'scroll is smooth');
check(chatSrc.includes('nearBottomRef.current'), 'auto-follow guarded by near-bottom ref (no yank while scrolled up)');

console.log('# styles');
const btnIdx = css.indexOf('#scroll-bottom-btn');
check(btnIdx !== -1, '#scroll-bottom-btn rule exists');
const btnRule = css.slice(btnIdx, css.indexOf('}', btnIdx));
// position:sticky (NOT absolute): inside the #chat scroll container an
// absolute button is positioned against the full content height and scrolls
// away with the messages — never visible when scrolled up. sticky pins it to
// the visible scrollport.
check(/position:\s*sticky/.test(btnRule), 'sticky inside the scroll container (absolute would scroll with content)');
check(/bottom:\s*14px/.test(btnRule), 'pinned 14px above the scrollport bottom');
check(/margin:\s*0 auto/.test(btnRule), 'horizontally centered via auto margins');
check(!/left:\s*50%/.test(btnRule), 'no absolute left-offset centering (breaks sticky pinning)');
check(/border-radius:\s*50%/.test(btnRule), 'circular button');
check(/animation:\s*scroll-btn-in/.test(btnRule), 'fade/slide-in transition');

console.log('# shell version bump');
const m = layout.match(/"aanya-shell-version":\s*"(\d+)"/);
check(m && parseInt(m[1], 10) >= 30, 'shell version bumped to 30+ for SW refresh (got ' + (m && m[1]) + ')');

if (failed) { console.error('\n' + failed + ' scroll-button check(s) FAILED'); process.exit(1); }
console.log('\nall scroll-button checks passed');
