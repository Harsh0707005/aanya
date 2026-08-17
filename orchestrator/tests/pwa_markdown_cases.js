// Hermetic Node checks for client/app.js's AanyaMarkdown (tables + mermaid
// placeholders + hydrate). No browser, no network — require() skips the
// app IIFE because `document` is undefined here.
'use strict';

const path = require('path');
const md = require(path.join(__dirname, '../../client/app.js'));

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

md._resetForTests();

// --- escape / XSS ---
const xss = md.renderMarkdownLite('<script>alert(1)</script> and **ok**');
check(!xss.includes('<script>'), 'xss: raw script tag is not emitted');
check(xss.includes('&lt;script&gt;'), 'xss: script is escaped');
check(xss.includes('<strong>ok</strong>'), 'inline bold still works after escape');

// --- fenced code (non-mermaid) stays a <pre> ---
const code = md.renderMarkdownLite('```python\nprint("<hi>")\n```');
check(code.includes('<pre><code>'), 'code fence: pre/code wrapper');
check(code.includes('print(&quot;&lt;hi&gt;&quot;)'), 'code fence: contents escaped');
check(!code.includes('data-mermaid'), 'code fence: not treated as mermaid');

// --- mermaid fence becomes a placeholder, source stays escaped in <code> ---
const mermaidSrc = 'graph TD\nA["x<y"] --> B';
const mer = md.renderMarkdownLite('```mermaid\n' + mermaidSrc + '\n```');
check(mer.includes('data-mermaid="1"'), 'mermaid: placeholder attribute');
check(mer.includes('class="mermaid-block"'), 'mermaid: block class');
check(mer.includes('mermaid-fallback'), 'mermaid: visible fallback until hydrate');
check(mer.includes('&lt;'), 'mermaid: source is HTML-escaped in the fallback');
check(!mer.includes('A["x<y"]'), 'mermaid: raw < must not appear unescaped');

// --- GFM pipe table ---
const tableMd = [
  '| Name | Qty | Note |',
  '| :--- | ---: | :---: |',
  '| apples | 3 | **fresh** |',
  '| pears | 12 | `ok` |',
].join('\n');
const table = md.renderMarkdownLite(tableMd);
check(table.includes('<div class="md-table-wrap">'), 'table: overflow wrapper');
check(table.includes('<table>'), 'table: table tag');
check(table.includes('<thead>'), 'table: thead');
check(table.includes('<tbody>'), 'table: tbody');
check(table.includes('<th class="md-align-left">'), 'table: left-aligned header');
check(table.includes('<th class="md-align-right">'), 'table: right-aligned header');
check(table.includes('<th class="md-align-center">'), 'table: center-aligned header');
check(table.includes('<td class="md-align-right">3</td>'), 'table: body cell + alignment');
check(table.includes('<strong>fresh</strong>'), 'table: inline markdown in cells');
check(table.includes('<code>ok</code>'), 'table: inline code in cells');

// A lone pipe in a paragraph is NOT a table (no separator row).
const notTable = md.renderMarkdownLite('use the `|` character.');
check(!notTable.includes('<table>'), 'table: prose pipe is not a table');

(async () => {
  // --- hydrate: missing library leaves fallback, marks rendered, never throws ---
  const missingEl = { setAttribute() { this.marked = true; }, marked: false };
  const missingRoot = { querySelectorAll() { return [missingEl]; } };
  try {
    await md.hydrateMermaid(missingRoot, null);
    check(missingEl.marked, 'hydrate: missing mermaid marks rendered');
  } catch (err) {
    failed += 1;
    console.error('  FAIL  hydrate missing mermaid threw:', err);
  }

  // --- hydrate: unique ids, success replaces node, error is styled not thrown ---
  function fakeBlock(source) {
    const code = { textContent: source };
    const el = {
      attrs: {},
      classList: { added: [], add(c) { this.added.push(c); } },
      isConnected: true,
      _note: null,
      querySelector(sel) {
        if (sel === 'code') return code;
        if (sel === '.mermaid-error-msg') return this._note;
        return null;
      },
      ownerDocument: {
        createElement(tag) {
          const node = {
            tag,
            className: '',
            textContent: '',
            innerHTML: '',
            attrs: {},
            setAttribute(k, v) { this.attrs[k] = v; },
            querySelector(s) { return s === 'svg' ? { setAttribute() {} } : null; },
          };
          return node;
        },
      },
      insertBefore(note) { this._note = note; },
      setAttribute(k, v) { this.attrs[k] = v; },
      getAttribute(k) { return this.attrs[k]; },
      replaceWith(wrap) { this.replacedWith = wrap; },
    };
    return el;
  }

  const okEl = fakeBlock('graph TD; A-->B');
  const badEl = fakeBlock('not valid mermaid {{{');
  const ids = [];
  const fakeMermaid = {
    initialize() {},
    async render(id, source) {
      ids.push(id);
      if (source.includes('not valid')) throw new Error('Parse error on line 1');
      return { svg: '<svg><g>ok</g></svg>' };
    },
  };

  const root = {
    querySelectorAll() { return [okEl, badEl]; },
  };

  md._resetForTests();
  try {
    await md.hydrateMermaid(root, fakeMermaid);
    check(okEl.attrs['data-rendered'] === '1', 'hydrate: success marks rendered before replace');
    check(!!okEl.replacedWith, 'hydrate: success replaces the placeholder');
    check(okEl.replacedWith.className === 'mermaid-wrap', 'hydrate: replacement is mermaid-wrap');
    check(okEl.replacedWith.innerHTML.includes('<svg>'), 'hydrate: SVG lands in the wrap');
    check(badEl.classList.added.includes('mermaid-error'), 'hydrate: syntax error gets mermaid-error');
    check(badEl._note && /Couldn.t render diagram/.test(badEl._note.textContent), 'hydrate: error message shown');
    check(!badEl.replacedWith, 'hydrate: failed block is not replaced away');
    check(ids.length === 2 && ids[0] !== ids[1], 'hydrate: unique render ids');
    check(ids.every((id) => /^aanyaMmd\d+$/.test(id)), 'hydrate: render ids are valid HTML ids');

    const second = { querySelectorAll() { return []; } };
    await md.hydrateMermaid(second, fakeMermaid);
    check(ids.length === 2, 'hydrate: second pass does not duplicate renders');
  } catch (err) {
    failed += 1;
    console.error('  FAIL  hydrate threw:', err);
  }

  if (failed) {
    console.error('\n' + failed + ' markdown case(s) failed');
    process.exit(1);
  }
  console.log('\nall markdown cases passed');
})().catch((err) => {
  console.error('  FAIL  harness:', err);
  process.exit(1);
});
