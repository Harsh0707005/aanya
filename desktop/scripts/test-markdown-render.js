#!/usr/bin/env node
'use strict';

/**
 * Regression tests for the desktop chat markdown renderer
 * (renderer/markdown.js → window.AanyaMarkdown.renderMarkdownLite).
 *
 * Covers the defects fixed here:
 *   - headings # .. ###### were clamped to 3 levels (#### fell through to <p>)
 *   - a fenced block indented inside a list/blockquote did not open a code block
 *   - CRLF input broke '#'-headings and leaked '\r' into the output
 * and guards the behaviour that must not regress: tables, inline code,
 * bold/italic, links, literal code-block content, and the emitted class set.
 *
 * No Electron. Run: node scripts/test-markdown-render.js
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }

function read(rel) {
  return fs.readFileSync(path.join(__dirname, '..', rel), 'utf8');
}

// Load exactly the way index.html does: a classic <script> populating
// window.AanyaMarkdown / window.AanyaText.
function loadMarkdown() {
  const ctx = { module: { exports: {} }, exports: {}, console };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, '..', 'renderer', 'markdown.js'), 'utf8'),
    vm.createContext(ctx),
    { filename: 'markdown.js' }
  );
  return ctx;
}

const ctx = loadMarkdown();
const md = ctx.AanyaMarkdown;
const R = (s) => md.renderMarkdownLite(s);

// ---------------------------------------------------------------- exports
function testExportsShape() {
  // app.js / office.js / files-panel.js call these off window.AanyaMarkdown.
  ['escapeHtml', 'renderInline', 'renderMarkdownLite',
   'stripAttachedFileBlocks', 'stripAnsi'].forEach((k) => {
    assert.strictEqual(typeof md[k], 'function', `AanyaMarkdown.${k} missing`);
  });
  assert.strictEqual(typeof ctx.AanyaText.stripAnsi, 'function');
  ctx.module.exports && assert.ok(true);
  // The CommonJS surface app-agnostic callers may use.
  const cjs = { module: { exports: {} }, exports: {}, console };
  cjs.globalThis = cjs; cjs.window = cjs;
  vm.runInContext(read('renderer/markdown.js'), vm.createContext(cjs), { filename: 'markdown.js' });
  assert.strictEqual(typeof cjs.module.exports.stripAnsi, 'function');
  assert.strictEqual(typeof cjs.module.exports.escapeHtml, 'function');
  pass('export shape unchanged (window.AanyaMarkdown + window.AanyaText)');
}

// ------------------------------------------------------------- headings
function testHeadings() {
  const cases = [
    ['# One', 'h1'], ['## Two', 'h2'], ['### Three', 'h3'],
    ['#### Four', 'h4'], ['##### Five', 'h5'], ['###### Six', 'h6'],
  ];
  const seen = new Set();
  cases.forEach(([src, tag]) => {
    const out = R(src);
    console.log(`      ${JSON.stringify(src).padEnd(20)} -> ${out}`);
    assert.strictEqual(out, `<${tag}>${src.replace(/^#+\s+/, '')}</${tag}>`,
      `${src} should render as <${tag}>`);
    assert.ok(!out.startsWith('<p>'), `${src} must not fall through to a paragraph`);
    seen.add(out.match(/^<(h\d)>/)[1]);
  });
  assert.strictEqual(seen.size, 6, 'all six levels are distinct');

  // The mixed-document case that was visibly broken.
  const mixed = R('# A\n## B\n### C\n#### D\n##### E\n###### F');
  console.log(`      mixed -> ${mixed}`);
  ['<h1>A</h1>', '<h2>B</h2>', '<h3>C</h3>', '<h4>D</h4>', '<h5>E</h5>', '<h6>F</h6>']
    .forEach((frag) => assert.ok(mixed.includes(frag), `mixed output missing ${frag}`));
  assert.ok(!/####/.test(mixed), 'no raw hashes left in mixed output');

  // 7 hashes is not a heading (unchanged behaviour); '#noSpace' is not either.
  assert.strictEqual(R('####### Seven'), '<p>####### Seven</p>');
  assert.strictEqual(R('#NoSpace'), '<p>#NoSpace</p>');

  // CRLF input must still produce headings and no stray \r.
  const crlf = R('# Hi\r\n\r\n## There\r\n');
  console.log(`      crlf  -> ${JSON.stringify(crlf)}`);
  assert.ok(crlf.includes('<h1>Hi</h1>') && crlf.includes('<h2>There</h2>'),
    'CRLF headings render');
  assert.ok(!crlf.includes('\r'), 'no carriage returns leak into output');

  // Heading text still goes through inline formatting.
  assert.strictEqual(R('## Use `code`'), '<h2>Use <code>code</code></h2>');
  pass('headings 1-6 render at distinct levels (no paragraph fall-through)');
}

// ---------------------------------------------------------- code blocks
function testFencedCodeBlocks() {
  // Language tag still renders as a code block.
  const lang = R('```js\nconst x = 1;\n```');
  assert.ok(lang.includes('<pre><code>const x = 1;</code></pre>'), 'lang-tagged fence');
  assert.strictEqual((lang.match(/<pre><code>/g) || []).length, 1);
  assert.ok(lang.includes('class="md-code-wrap"') && lang.includes('class="md-copy"'));

  // 4-space-indented fence INSIDE a list -> still a code block.
  const inList = R('- item\n\n    ```js\n    const x = 1;\n    ```');
  console.log(`      list  -> ${inList}`);
  assert.ok(inList.includes('<ul><li>item</li></ul>'), 'list item preserved');
  assert.ok(inList.includes('<pre><code>const x = 1;</code></pre>'),
    'indented fence in a list opens a code block, body dedented');
  assert.ok(!inList.includes('```'), 'no raw fence markers left as prose');

  // Fence inside a blockquote.
  const inQuote = R('> ```\n> npm run build\n> ```');
  console.log(`      quote -> ${inQuote}`);
  assert.ok(inQuote.includes('<pre><code>npm run build</code></pre>'),
    'fence inside a blockquote opens a code block');

  // Unterminated fence at end-of-input still yields a code block.
  const unterminated = R('text before\n\n```js\nconst y = 2;');
  console.log(`      unterm-> ${unterminated}`);
  assert.ok(unterminated.includes('<p>text before</p>'), 'prose before the fence kept');
  assert.ok(unterminated.includes('<pre><code>const y = 2;</code></pre>'),
    'unterminated fence still renders as code');
  assert.ok(!unterminated.includes('<p>const y = 2;</p>'), 'not swallowed as prose');

  // Unterminated fence with an empty body.
  assert.ok(R('```').includes('<pre><code></code></pre>'));

  // ~~~ fences.
  assert.ok(R('~~~\nhi\n~~~').includes('<pre><code>hi</code></pre>'));

  // A closer must be at least as long as the opener, so a ``` inside a
  // ```` block does not truncate it.
  const longFence = R('````\n```\ninner\n````');
  assert.ok(longFence.includes('inner'), 'inner content survives a shorter fence');
  assert.strictEqual((longFence.match(/<pre><code>/g) || []).length, 1);

  // Two adjacent blocks stay separate.
  const two = R('```js\na\n```\n```py\nb\n```');
  assert.strictEqual((two.match(/<pre><code>/g) || []).length, 2);
  assert.ok(two.includes('<pre><code>a</code></pre>') && two.includes('<pre><code>b</code></pre>'));

  pass('fenced code blocks robust (indented, quoted, tagged, unterminated)');
}

// --------------------------------------------------- literal code content
function testCodeContentIsLiteral() {
  const src = '```\n<div class="x">\n**not bold**\n# not a heading\n[not a link](x)\n'
    + 'https://example.com\n*not italic*\n```';
  const out = R(src);
  console.log(`      literal -> ${out}`);
  const body = out.match(/<pre><code>([\s\S]*?)<\/code><\/pre>/);
  assert.ok(body, 'a <pre><code> block was produced');
  const inner = body[1];

  // HTML escaped for safety, but shown as literal glyphs.
  assert.ok(inner.includes('&lt;div class=&quot;x&quot;&gt;'), 'HTML escaped in code');
  assert.ok(!inner.includes('<div'), 'no live HTML element inside code');

  // No inline formatting, no link autodetection, no heading parsing.
  assert.ok(inner.includes('**not bold**'), '** literal inside code');
  assert.ok(!inner.includes('<strong>'), 'no <strong> inside code');
  assert.ok(inner.includes('# not a heading'), '# literal inside code');
  assert.ok(!inner.includes('<h1>'), 'no heading inside code');
  assert.ok(inner.includes('[not a link](x)'), 'markdown link left literal');
  assert.ok(inner.includes('https://example.com'), 'bare URL left literal');
  assert.ok(!inner.includes('<a '), 'no anchors inside code');
  assert.ok(inner.includes('*not italic*') && !inner.includes('<em>'), 'no <em> inside code');

  // Indented-fence bodies are dedented but otherwise untouched.
  const indented = R('    ```\n    <b>&amp;</b>\n    **x**\n    ```');
  const ind = indented.match(/<pre><code>([\s\S]*?)<\/code><\/pre>/)[1];
  assert.strictEqual(ind, '&lt;b&gt;&amp;amp;&lt;/b&gt;\n**x**',
    'dedented, escaped once, no double-escaping damage');
  pass('code-block content preserved literally (escaped, un-formatted)');
}

// ------------------------------------------------------------ regressions
function testTableRegression() {
  const t = R('| A | B |\n| --- | --- |\n| 1 | 2 |');
  console.log(`      table -> ${t}`);
  assert.ok(t.includes('<div class="md-table-wrap"><table><thead><tr>'), 'table wrap');
  assert.ok(t.includes('<th class="md-align-left">A</th>'), 'header cell');
  assert.ok(t.includes('<td class="md-align-left">1</td>'), 'body cell');

  // Alignment parsing intact.
  const al = R('| L | C | R |\n| :--- | :---: | ---: |\n| a | b | c |');
  assert.ok(al.includes('md-align-left') && al.includes('md-align-center')
    && al.includes('md-align-right'), 'alignment classes');

  // A heading line that contains a pipe is not turned into a table.
  assert.ok(R('### a | b\n| --- | --- |\n| 1 | 2 |').startsWith('<h3>'),
    'heading-with-pipe still a heading, not a table');

  // A fence line containing a pipe is not a table row.
  assert.ok(R('```\na|b\n```').includes('<pre><code>a|b</code></pre>'));

  pass('table detection guard still works');
}

function testInlineRegression() {
  assert.strictEqual(R('use `code` here'), '<p>use <code>code</code> here</p>');
  assert.strictEqual(R('a **bold** b'), '<p>a <strong>bold</strong> b</p>');
  assert.strictEqual(R('an *italic* word'), '<p>an <em>italic</em> word</p>');
  assert.strictEqual(
    R('[link](https://x.com)'),
    '<p><a href="https://x.com" target="_blank" rel="noopener noreferrer">link</a></p>'
  );
  assert.ok(R('go https://x.com now')
    .includes('<a href="https://x.com" target="_blank" rel="noopener noreferrer">https://x.com</a>'),
    'bare URL autolinked');
  assert.ok(R('- a\n- b').includes('<ul><li>a</li><li>b</li></ul>'), 'bullets');
  assert.ok(R('1. a\n2. b').includes('<ol><li>a</li><li>b</li></ol>'), 'numbered');
  assert.strictEqual(R('<script>alert(1)</script>'),
    '<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>', 'prose HTML escaped');
  assert.strictEqual(R(''), '<p></p>');
  assert.strictEqual(R(null), '<p></p>');
  pass('inline code, bold/italic, links, lists, escaping intact');
}

function testClassNamesStable() {
  const inputs = [
    '| A | B |\n| --- | --- |\n| 1 | 2 |',
    '| A | B |\n| :---: | ---: |\n| 1 | 2 |',
    '```js\nx\n```',
    '- a',
  ];
  const found = new Set();
  inputs.forEach((src) => {
    const out = R(src);
    (out.match(/class="([^"]*)"/g) || []).forEach((attr) => {
      attr.slice(7, -1).split(/\s+/).filter(Boolean).forEach((c) => found.add(c));
    });
  });
  const expected = [
    'md-align-center', 'md-align-left', 'md-align-right',
    'md-code-wrap', 'md-copy', 'md-table-wrap',
  ];
  const sorted = Array.from(found).sort();
  console.log(`      emitted md- classes -> ${JSON.stringify(sorted)}`);
  assert.deepStrictEqual(sorted, expected, 'emitted class set unchanged');
  // These are the ones app.js / styles.css actually key off.
  assert.ok(found.has('md-code-wrap'), 'md-code-wrap still emitted');
  assert.ok(found.has('md-copy'), 'md-copy still emitted');
  pass('emitted class-name set unchanged');

  // app.js keys the Copy button off .md-copy and reads its text.
  const code = R('```\nx\n```');
  assert.ok(code.includes('<button type="button" class="md-copy" aria-label="Copy">Copy</button>'),
    'copy button markup unchanged');
}

function testSharedHelpers() {
  assert.strictEqual(md.stripAnsi('\x1b[31mred\x1b[0m'), 'red');
  assert.strictEqual(md.escapeHtml('<a href="x">&\'</a>'),
    '&lt;a href=&quot;x&quot;&gt;&amp;&#39;&lt;/a&gt;');
  assert.strictEqual(md.stripAttachedFileBlocks('[Attached File: a.png]\n```\nzz\n```\n\nhi'), 'hi');
  pass('shared helpers (stripAnsi / escapeHtml / stripAttachedFileBlocks) intact');
}

testExportsShape();
testHeadings();
testFencedCodeBlocks();
testCodeContentIsLiteral();
testTableRegression();
testInlineRegression();
testClassNamesStable();
testSharedHelpers();
console.log(`\n${passed} groups passed`);
