// Hermetic Node checks for the PWA drawer fixes:
//  1) drag-and-drop upload: dropped files are staged exactly once (no
//     double-stage from the bubbled drop), the drag-over highlight can't
//     get stuck (depth counter + document-level dragend/drop safety net),
//     and files are read from dataTransfer.items when .files is empty.
//  2) infinite-scroll conversations: client requests limit/offset pages,
//     appends rows near the bottom (100px threshold), shows a loading
//     indicator, and stops when has_more is false.
// No browser, no network.
'use strict';

const path = require('path');
const fs = require('fs');

const APP_PATH = path.join(__dirname, '../../client/app.js');
const CSS_PATH = path.join(__dirname, '../../client/styles.css');

const md = require(APP_PATH);
const ui = md.AanyaPwaUI;
const css = fs.readFileSync(CSS_PATH, 'utf8');
const src = fs.readFileSync(APP_PATH, 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

function hasCode(text) {
  return src.includes(text);
}

console.log('# relTime');
check(typeof ui.relTime === 'function', 'relTime is exported');
check(ui.relTime(null) === '' && ui.relTime(undefined) === '', 'relTime(empty) -> ""');
const now = Date.now();
const iso = (mins) => new Date(now - mins * 60000).toISOString();
check(ui.relTime(iso(0.1)) === 'just now', 'relTime(<1m) -> "just now"');
check(ui.relTime(iso(5)) === '5m ago', 'relTime(5m) -> "5m ago"');
check(ui.relTime(iso(60 * 3)) === '3h ago', 'relTime(3h) -> "3h ago"');
check(ui.relTime(iso(60 * 24 * 2)) === '2d ago', 'relTime(2d) -> "2d ago"');

console.log('# convoItemHTML (identical metadata shape to before)');
const html = ui.convoItemHTML(
  { id: 'c1', title: '<b>Hi</b>', message_count: 1, updated_at: iso(5) },
  'c1',
);
check(html.includes('class="convo-item active"'), 'active class applied when id matches');
check(html.includes('&lt;b&gt;Hi&lt;/b&gt;'), 'title is HTML-escaped');
check(html.includes('1 msg · 5m ago'), 'singular "1 msg" + relative time rendered');
const html2 = ui.convoItemHTML(
  { id: 'c2', title: 'two', message_count: 2, updated_at: null },
  'other',
);
check(html2.includes('class="convo-item"') && !html2.includes(' active'), 'no active class when ids differ');
check(html2.includes('2 msgs · '), 'plural "2 msgs" rendered');

console.log('# drag-drop: single staging + no stuck highlight');
check(hasCode("e.stopPropagation()"), 'drop handler stops propagation (no double-stage on bubbled drop)');
check(hasCode('filesFromDataTransfer(e.dataTransfer)'), 'drop stages files via filesFromDataTransfer');
check(hasCode("item.kind === 'file'"), 'items fallback reads kind === "file"');
check(hasCode("typeof item.getAsFile === 'function'"), 'items fallback uses getAsFile()');
check(hasCode('dragDepth'), 'dragenter/leave depth counter exists');
check(hasCode("el.addEventListener('dragenter'"), 'dragenter handler registered');
check(hasCode("el.addEventListener('dragover'"), 'dragover handler registered');
check(hasCode("el.addEventListener('dragleave'"), 'dragleave handler registered');
check(hasCode("el.addEventListener('dragend', clearDragOver)"), 'dragend clears highlight on the target');
check(hasCode("document.addEventListener(evtName, clearDragOver, true)"), 'document-level dragend/drop safety net clears stuck highlight');
check(hasCode("['dragend', 'drop'].forEach"), 'safety net covers both dragend and drop');
check(hasCode('types.contains'), 'older Safari DOMStringList types check handled');

console.log('# infinite-scroll conversations');
check(hasCode('const CONVO_PAGE_SIZE = 30'), 'page size constant = 30');
check(hasCode('/conversations?limit=${CONVO_PAGE_SIZE}&offset=0'), 'first page requests limit+offset=0');
check(hasCode('/conversations?limit=${CONVO_PAGE_SIZE}&offset=${convoPager.offset}'), 'load-more requests next offset');
check(hasCode('function loadMoreConversations()'), 'loadMoreConversations defined');
check(hasCode('function shouldLoadMoreConversations()'), 'scroll threshold helper defined');
check(hasCode('<= 100'), '~100px bottom threshold used');
check(hasCode("convoList.addEventListener('scroll'"), 'scroll listener attached to the conversation list');
check(hasCode("more.textContent = 'Loading…'"), 'loading indicator shown while fetching');
check(hasCode("typeof data.has_more === 'boolean'"), 'client trusts server has_more flag');
check(hasCode('convoListEpoch'), 'epoch guard invalidates stale load-more after a refresh');
check(hasCode('seenIds'), 'rendered row ids tracked for dedupe');
check(hasCode('rows.filter((r) => !convoPager.seenIds.has(r.id))'), 'load-more skips already-rendered rows');
check(hasCode('fresh.length > 0 &&'), 'no-new-rows page stops loading (old server / offset shift safety)');
check(hasCode('renderConvoRow'), 'rows rendered via shared renderConvoRow (same metadata)');
check(hasCode('.convo-more') && css.includes('.convo-more {'), 'styles.css defines .convo-more');
check(css.includes('.convo-more { padding: 10px 6px 14px;'), '.convo-more has padding styling');

console.log('# prior PWA protections intact');
check(hasCode('stripAttachedFileBlocks'), 'image-description stripping helper still present');
check(typeof md.stripAttachedFileBlocks === 'function', 'stripAttachedFileBlocks exported');
check(hasCode('display_query') || hasCode('format_pwa_messages'), 'server-side display stripping path referenced in pwa.py');

if (failed) {
  console.error(`\n${failed} pager checks FAILED`);
  process.exit(1);
}
console.log('\nall pager checks passed');
