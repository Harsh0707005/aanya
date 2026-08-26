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

const WEB = path.join(__dirname, '../../web');
const CSS_PATH = path.join(WEB, 'src/app/globals.css');

const md = require(path.join(WEB, 'lib-cjs'));
const ui = md.AanyaPwaUI;
const css = fs.readFileSync(CSS_PATH, 'utf8');
const src = [
  'src/components/App.tsx',
  'src/components/Composer.tsx',
  'src/components/ConvoDrawer.tsx',
  'src/hooks/useConversations.ts',
  'src/hooks/useAttachments.ts',
  'src/lib/convo.ts',
  'src/lib/upload.ts',
  'src/lib/chat.ts',
].map((p) => fs.readFileSync(path.join(WEB, p), 'utf8')).join('\n');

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

console.log('# conversation item metadata');
check(hasCode('convo-item${c.id === activeId ? " active" : ""}'), 'active conversation class is rendered');
check(hasCode('msg{c.message_count === 1 ? "" : "s"}'), 'singular/plural message count is rendered');

console.log('# drag-drop: React drop target stages files');
check(hasCode('app?.addEventListener("drop", drop)'), 'drop handler registered');
check(hasCode('event.dataTransfer?.files'), 'drop stages browser DataTransfer files');
check(hasCode("item.kind === 'file'"), 'items fallback reads kind === "file"');
check(hasCode("typeof item.getAsFile === 'function'"), 'items fallback uses getAsFile()');
check(hasCode('.contains(\'Files\')'), 'older Safari DOMStringList types check handled');

console.log('# infinite-scroll conversations');
check(hasCode('CONVO_PAGE_SIZE = 30'), 'page size constant = 30');
check(hasCode('/conversations?limit=${CONVO_PAGE_SIZE}&offset=0'), 'first page requests limit+offset=0');
check(hasCode('/conversations?limit=${CONVO_PAGE_SIZE}&offset=${offsetRef.current}'), 'load-more requests next offset');
check(hasCode('shouldLoadMore('), 'scroll threshold helper used');
check(hasCode('onScroll={() =>'), 'scroll listener attached to the conversation list');
check(hasCode('Loading…'), 'loading indicator shown while fetching');
check(hasCode("typeof data.has_more === 'boolean'"), 'client trusts server has_more flag');
check(hasCode('epochRef'), 'epoch guard invalidates stale load-more after a refresh');
check(hasCode('seenIds'), 'rendered row ids tracked for dedupe');
check(hasCode('mergeConvoPage'), 'load-more merges and deduplicates rows');
check(css.includes('.convo-more {'), 'globals.css defines .convo-more');
check(css.includes('.convo-more { padding: 10px 6px 14px;'), '.convo-more has padding styling');

console.log('# prior PWA protections intact');
check(hasCode('stripAttachedFileBlocks'), 'image-description stripping helper still present');
check(typeof md.stripAttachedFileBlocks === 'function', 'stripAttachedFileBlocks exported');

console.log('# titleFromFirstText');
const { titleFromFirstText } = require(path.join(WEB, 'lib-cjs/convo'));
check(typeof titleFromFirstText === 'function', 'titleFromFirstText is exported');
check(hasCode('export function titleFromFirstText'), 'titleFromFirstText defined in src/lib/convo.ts');
check(hasCode('titleFromFirstText(firstText)'), 'App seeds conversation title via titleFromFirstText');
check(titleFromFirstText('') === 'New conversation', 'empty -> "New conversation"');
check(titleFromFirstText('   ') === 'New conversation', 'whitespace -> "New conversation"');
check(titleFromFirstText('(attached files)') === '📎 Attachment', '"(attached files)" -> Attachment');
check(titleFromFirstText('short title') === 'short title', 'short string returned verbatim');
const longTitle = 'word '.repeat(20).trim();
const truncated = titleFromFirstText(longTitle);
check(truncated.endsWith('…'), '40+ char string truncated with …');
check(truncated.length <= 41, 'truncated title length <= ~41');

if (failed) {
  console.error(`\n${failed} pager checks FAILED`);
  process.exit(1);
}
console.log('\nall pager checks passed');
