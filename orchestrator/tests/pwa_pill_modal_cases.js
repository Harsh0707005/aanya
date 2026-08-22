// Hermetic Node checks for the PWA shell v32 fixes:
//  1) the date pill appears WHILE the user scrolls (sticky inside the #chat
//     scrollport — not absolute, which scrolls away with the content) and
//     fades out ~600-900ms after scrolling stops;
//  2) the attachment preview modal renders above EVERYTHING (portal to
//     document.body + high z-index), escaping the .msg stacking context
//     created by the message-enter animation's permanent transform.
// No browser, no network.
'use strict';

const path = require('path');
const fs = require('fs');

const WEB = path.join(__dirname, '../../web');

const chatSrc = fs.readFileSync(path.join(WEB, 'src/components/Chat.tsx'), 'utf8');
const modalSrc = fs.readFileSync(path.join(WEB, 'src/components/AttachmentModal.tsx'), 'utf8');
const css = fs.readFileSync(path.join(WEB, 'src/app/globals.css'), 'utf8');
const layout = fs.readFileSync(path.join(WEB, 'src/app/layout.tsx'), 'utf8');
const appSrc = fs.readFileSync(path.join(WEB, 'src/components/App.tsx'), 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) console.log('  ok  ' + name);
  else { failed += 1; console.error('  FAIL  ' + name); }
}

console.log('# date pill — scroll behavior (Chat.tsx)');
check(chatSrc.includes('onScroll={onScroll}'), 'chat list wires onScroll');
check(chatSrc.includes('id="date-pill"'), 'pill element rendered');
check(chatSrc.includes('setDatePillVisible(true)'), 'pill shown while scrolling');
check(chatSrc.includes('setDatePillVisible(false)'), 'pill can hide');
const timerMatch = chatSrc.match(/hidePillTimer\.current = setTimeout\(\(\) => setDatePillVisible\(false\), (\d+)\);/);
check(!!timerMatch, 'fade timer scheduled on scroll stop');
check(timerMatch && parseInt(timerMatch[1], 10) >= 600 && parseInt(timerMatch[1], 10) <= 900,
  'fade timer in 600-900ms window (got ' + (timerMatch ? timerMatch[1] : 'none') + ')');
check(chatSrc.includes('requestAnimationFrame'), 'scroll handling is rAF-throttled (smooth on iPhone)');
check(/updateDatePill[\s\S]{0,900}nearBottomRef\.current/.test(chatSrc),
  'pill hides when at the newest position (near bottom)');

console.log('# date pill — CSS');
const pillIdx = css.indexOf('.date-pill {');
check(pillIdx !== -1, '.date-pill rule exists');
const pillRule = css.slice(pillIdx, css.indexOf('}', pillIdx));
check(/position:\s*sticky/.test(pillRule), 'sticky inside the #chat scrollport (absolute scrolls away with content)');
check(/top:\s*10px/.test(pillRule), 'pinned near the top of the viewport while scrolling');
check(/margin:\s*0 auto/.test(pillRule), 'horizontally centered via auto margins');
check(!/left:\s*50%/.test(pillRule), 'no absolute left-offset centering (breaks sticky pinning)');
check(/transition:\s*opacity \.25s/.test(pillRule), 'smooth ~250ms opacity fade');

console.log('# attachment modal — stacking');
check(modalSrc.includes('createPortal(') && modalSrc.includes('document.body'), 'modal is portaled to document.body (escapes .msg stacking context)');
check(modalSrc.includes('role="dialog"') && modalSrc.includes('aria-modal="true"'), 'modal is a proper dialog');
check(modalSrc.includes('Escape'), 'closes on Escape');
check(modalSrc.includes('className="att-modal" onClick={(e) => e.stopPropagation()}'), 'click-outside closes (inner click does not)');
const scrimIdx = css.indexOf('.att-modal-scrim {');
check(scrimIdx !== -1, '.att-modal-scrim rule exists');
const scrimRule = css.slice(scrimIdx, css.indexOf('}', scrimIdx));
const zMatch = scrimRule.match(/z-index:\s*(\d+)/);
check(zMatch && parseInt(zMatch[1], 10) >= 100, 'scrim z-index >= 100, above drawers (40) and page scrim (30) (got ' + (zMatch ? zMatch[1] : 'none') + ')');
check(/position:\s*fixed/.test(scrimRule), 'scrim is position:fixed (full-viewport backdrop)');
check(!/animation:\s*msg-enter[\s\S]{0,200}translateY\(0\)/.test(css) &&
      /to \{\s*opacity: 1;\s*transform: none;\s*\}/.test(css),
  'msg-enter ends at transform:none — no permanent stacking context on .msg');

console.log('# shell version bump (SW refresh for iPhones)');
const m = layout.match(/"aanya-shell-version":\s*"(\d+)"/);
check(m && parseInt(m[1], 10) >= 32, 'layout shell version bumped to 32+ (got ' + (m ? m[1] : 'none') + ')');
const sw = appSrc.match(/serviceWorker\.register\("\/sw\.js\?v=(\d+)"\)/);
check(sw && sw[1] === (m ? m[1] : null), 'sw.js registration URL matches shell version (v' + (sw ? sw[1] : '?') + ')');

if (failed) { console.error('\n' + failed + ' pill/modal check(s) FAILED'); process.exit(1); }
console.log('\nall pill/modal checks passed');
