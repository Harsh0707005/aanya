// Hermetic Node checks for PWA chat-bubble attachment + pre/code layout.
// No browser, no network.
//
// Covers:
// 1) stripAttachedFileBlocks — user bubble must not show vision/description
//    text that augment_query injects for the model.
// 2) CSS: .msg-attachments stacks vertically; .bubble pre has min-width:0
//    + pre-wrap so monospace blocks don't one-char-per-line / truncate.
'use strict';

const path = require('path');
const fs = require('fs');

const APP_PATH = path.join(__dirname, '../../client/app.js');
const CSS_PATH = path.join(__dirname, '../../client/styles.css');
const HTML_PATH = path.join(__dirname, '../../client/index.html');

const md = require(APP_PATH);
const css = fs.readFileSync(CSS_PATH, 'utf8');
const html = fs.readFileSync(HTML_PATH, 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

function ruleBody(selector) {
  // Prefer the first top-level rule matching the selector exactly as a
  // substring at a rule start (after } or start-of-file / whitespace).
  const re = new RegExp(
    '(?:^}|\\n)\\s*' + selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*\\{',
    'm',
  );
  const m = css.match(re);
  if (!m) {
    // Fallback: first indexOf occurrence.
    const idx = css.indexOf(selector);
    if (idx < 0) return '';
    const open = css.indexOf('{', idx);
    if (open < 0) return '';
    let depth = 0;
    for (let i = open; i < css.length; i++) {
      if (css[i] === '{') depth += 1;
      else if (css[i] === '}') {
        depth -= 1;
        if (depth === 0) return css.slice(open + 1, i);
      }
    }
    return '';
  }
  const open = css.indexOf('{', m.index + m[0].length - 1);
  let depth = 0;
  for (let i = open; i < css.length; i++) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(open + 1, i);
    }
  }
  return '';
}

// --- stripAttachedFileBlocks ---
const visionDump =
  "[Attached File: IMG_1037.png]\n```\n"
  + "Here's a detailed, plain-language description of the screenshot:\n"
  + "- Dark panel\n"
  + "- Bullet list\n"
  + "```\n\nwhat does this mean?";

check(
  typeof md.stripAttachedFileBlocks === 'function',
  'stripAttachedFileBlocks is exported on AanyaMarkdown',
);
check(
  md.stripAttachedFileBlocks(visionDump) === 'what does this mean?',
  'strips vision description; keeps the user\'s typed text',
);
check(
  md.stripAttachedFileBlocks(
    "[Attached File: a.txt]\n```\naaa\n```\n\n[Attached File: b.txt]\n```\nbbb\n```\n\nhi",
  ) === 'hi',
  'strips multiple leading attachment blocks',
);
check(
  md.stripAttachedFileBlocks('plain message') === 'plain message',
  'leaves ordinary messages alone',
);
check(
  md.stripAttachedFileBlocks(
    "[Attached File: x.md]\n````\nsee:\n```\ncode\n```\nend\n````\n\nexplain",
  ) === 'explain',
  'handles longer fences when the body itself contains ```',
);

// Rendered markdown of a polluted query must not be what we put in the bubble
// after stripping — the strip happens first.
const cleaned = md.stripAttachedFileBlocks(visionDump);
check(
  !cleaned.includes('detailed, plain-language'),
  'cleaned text has no auto-generated description',
);
check(
  !cleaned.includes('[Attached File:'),
  'cleaned text has no Attached File marker',
);

// --- HTML: user messages use msg-body (column stack, not side-by-side) ---
check(
  /tpl-msg-user[\s\S]*msg-body[\s\S]*bubble/.test(html),
  'user message template wraps bubble in .msg-body',
);

// --- CSS: vertical attachment stack + safe pre blocks ---
const attWrap = ruleBody('.msg-attachments');
check(
  /flex-direction\s*:\s*column/.test(attWrap),
  '.msg-attachments stacks vertically (flex-direction: column)',
);

const attChip = ruleBody('.msg-attachment');
check(
  /flex-direction\s*:\s*column/.test(attChip),
  '.msg-attachment is a vertical preview card',
);
check(
  /max-width\s*:\s*100%/.test(attChip) || /width\s*:\s*min\(/.test(attChip),
  '.msg-attachment is compact (not a wide side tile)',
);

const preBody = ruleBody('.bubble pre');
check(/min-width\s*:\s*0/.test(preBody), '.bubble pre has min-width: 0');
check(/white-space\s*:\s*pre-wrap/.test(preBody), '.bubble pre uses white-space: pre-wrap');
check(/overflow-wrap\s*:\s*anywhere/.test(preBody), '.bubble pre uses overflow-wrap: anywhere');
check(!/text-overflow\s*:\s*ellipsis/.test(preBody), '.bubble pre does not ellipsize');

const bubbleBody = ruleBody('.bubble');
check(/min-width\s*:\s*0/.test(bubbleBody), '.bubble itself has min-width: 0');

if (failed) {
  console.error('\n' + failed + ' chat-bubble check(s) failed');
  process.exit(1);
}
console.log('\nall chat-bubble checks passed');
