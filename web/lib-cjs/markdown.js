// CommonJS mirror of src/lib/markdown.ts — same logic, plain JS, so
// existing Node test suites can `require()` it without a bundler. Keep
// this in sync with src/lib/markdown.ts by hand; the two are duplicated
// deliberately (same convention already used across the orchestrator
// backend for its own self-migrating store modules).

'use strict';

let mermaidIdSeq = 0;
let mermaidInited = false;

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function renderInline(escaped) {
  return escaped
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,!?]|$)/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');
}

function splitTableRow(line) {
  let s = String(line).trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

function isTableSepRow(line) {
  const cells = splitTableRow(line);
  if (!cells.length) return false;
  return cells.every((c) => /^:?-{3,}:?$/.test(c.replace(/\s/g, '')));
}

function looksLikeTableRow(line) {
  const t = String(line).trim();
  return t.includes('|') && !/^```/.test(t) && !/^#{1,3}\s/.test(t);
}

function parseAlign(cell) {
  const t = String(cell).replace(/\s/g, '');
  const left = t.startsWith(':');
  const right = t.endsWith(':');
  if (left && right) return 'center';
  if (right) return 'right';
  return 'left';
}

function alignClass(align) {
  if (align === 'center') return ' md-align-center';
  if (align === 'right') return ' md-align-right';
  return ' md-align-left';
}

function renderTable(headers, aligns, rows) {
  const colCount = Math.max(
    headers.length,
    aligns.length,
    ...rows.map((r) => r.length),
    1,
  );
  const pad = (arr) => {
    const out = arr.slice();
    while (out.length < colCount) out.push('');
    return out;
  };
  const H = pad(headers);
  const A = pad(aligns);
  let html = '<div class="md-table-wrap"><table><thead><tr>';
  for (let c = 0; c < colCount; c++) {
    html += `<th class="${alignClass(A[c]).trim()}">${renderInline(H[c])}</th>`;
  }
  html += '</tr></thead><tbody>';
  rows.forEach((row) => {
    const R = pad(row);
    html += '<tr>';
    for (let c = 0; c < colCount; c++) {
      html += `<td class="${alignClass(A[c]).trim()}">${renderInline(R[c])}</td>`;
    }
    html += '</tr>';
  });
  html += '</tbody></table></div>';
  return html;
}

function mermaidPlaceholder(escapedSource) {
  return (
    '<div class="mermaid-block" data-mermaid="1">'
    + `<pre class="mermaid-fallback"><code>${escapedSource}</code></pre>`
    + '</div>'
  );
}

function stripAttachedFileBlocks(text) {
  let s = String(text || '');
  const re = /^\[Attached File: [^\]]+\]\n(`{3,})\n[\s\S]*?\n\1(?:\n+|$)/;
  while (true) {
    const m = s.match(re);
    if (!m) break;
    s = s.slice(m[0].length);
  }
  return s.trim();
}

function renderMarkdownLite(text) {
  const escaped = escapeHtml(text || '');
  const lines = escaped.split('\n');
  let html = '';
  let i = 0;
  let listBuf = null;

  function flushList() {
    if (!listBuf) return;
    const tag = listBuf.tag;
    html += `<${tag}>` + listBuf.items.map((it) => `<li>${renderInline(it)}</li>`).join('') + `</${tag}>`;
    listBuf = null;
  }

  while (i < lines.length) {
    const line = lines[i];

    if (/^```/.test(line)) {
      const lang = line.replace(/^```/, '').trim().toLowerCase();
      const buf = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) { buf.push(lines[i]); i++; }
      i++;
      flushList();
      const body = buf.join('\n');
      html += (lang === 'mermaid') ? mermaidPlaceholder(body) : `<pre><code>${body}</code></pre>`;
      continue;
    }

    if (looksLikeTableRow(line) && i + 1 < lines.length && isTableSepRow(lines[i + 1])) {
      flushList();
      const headers = splitTableRow(line);
      const aligns = splitTableRow(lines[i + 1]).map(parseAlign);
      i += 2;
      const rows = [];
      while (i < lines.length && looksLikeTableRow(lines[i]) && !isTableSepRow(lines[i]) && lines[i].trim() !== '') {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      html += renderTable(headers, aligns, rows);
      continue;
    }

    const heading = line.match(/^(#{1,3})\s+(.*)$/);
    if (heading) {
      flushList();
      const level = Math.min(heading[1].length, 3);
      html += `<h${level}>${renderInline(heading[2])}</h${level}>`;
      i++;
      continue;
    }

    const bullet = line.match(/^[-*]\s+(.*)$/);
    if (bullet) {
      if (!listBuf || listBuf.tag !== 'ul') { flushList(); listBuf = { tag: 'ul', items: [] }; }
      listBuf.items.push(bullet[1]);
      i++;
      continue;
    }

    const numbered = line.match(/^\d+[.)]\s+(.*)$/);
    if (numbered) {
      if (!listBuf || listBuf.tag !== 'ol') { flushList(); listBuf = { tag: 'ol', items: [] }; }
      listBuf.items.push(numbered[1]);
      i++;
      continue;
    }

    flushList();
    if (line.trim() === '') {
      i++;
      continue;
    }
    html += `<p>${renderInline(line)}</p>`;
    i++;
  }
  flushList();
  return html || '<p></p>';
}

const MERMAID_THEME = {
  startOnLoad: false,
  theme: 'dark',
  securityLevel: 'strict',
  fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif',
  flowchart: { htmlLabels: false, curve: 'basis' },
  themeVariables: {
    darkMode: true,
    background: '#121419',
    fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif',
    fontSize: '14px',
    primaryColor: '#1d2129',
    primaryTextColor: '#e8eaed',
    primaryBorderColor: '#5f6673',
    secondaryColor: '#171a20',
    secondaryTextColor: '#e8eaed',
    secondaryBorderColor: '#262b34',
    tertiaryColor: '#0b0d10',
    tertiaryTextColor: '#e8eaed',
    tertiaryBorderColor: '#262b34',
    lineColor: '#98a1b0',
    textColor: '#e8eaed',
    mainBkg: '#1d2129',
    nodeBorder: '#5f6673',
    clusterBkg: '#171a20',
    clusterBorder: '#262b34',
    titleColor: '#e8eaed',
    edgeLabelBackground: '#121419',
    actorBorder: '#5f6673',
    actorBkg: '#1d2129',
    actorTextColor: '#e8eaed',
    actorLineColor: '#98a1b0',
    signalColor: '#e8eaed',
    signalTextColor: '#e8eaed',
    labelBoxBkgColor: '#1d2129',
    labelBoxBorderColor: '#262b34',
    labelTextColor: '#e8eaed',
    loopTextColor: '#e8eaed',
    noteBorderColor: '#5f6673',
    noteBkgColor: '#171a20',
    noteTextColor: '#e8eaed',
    activationBorderColor: '#edb561',
    activationBkgColor: 'rgba(237, 181, 97, 0.14)',
    sequenceNumberColor: '#0b0d10',
  },
};

function initMermaid(mermaidLib) {
  const lib = mermaidLib || (typeof window !== 'undefined' ? window.mermaid : null);
  if (!lib || mermaidInited) return !!lib;
  try {
    lib.initialize(MERMAID_THEME);
    mermaidInited = true;
    return true;
  } catch (_) {
    return false;
  }
}

function showMermaidError(el, message) {
  el.classList.add('mermaid-error');
  let note = el.querySelector('.mermaid-error-msg');
  if (!note) {
    note = el.ownerDocument.createElement('div');
    note.className = 'mermaid-error-msg';
    el.insertBefore(note, el.firstChild);
  }
  note.textContent = message
    ? `Couldn\u2019t render diagram \u2014 ${message}`
    : 'Couldn\u2019t render diagram';
}

async function hydrateMermaid(root, mermaidLib) {
  if (!root || typeof root.querySelectorAll !== 'function') return;
  const blocks = [...root.querySelectorAll('[data-mermaid="1"]:not([data-rendered])')];
  if (!blocks.length) return;

  const lib = mermaidLib || (typeof window !== 'undefined' ? window.mermaid : null);
  if (!lib || typeof lib.render !== 'function') {
    blocks.forEach((el) => { el.setAttribute('data-rendered', '1'); });
    return;
  }
  initMermaid(lib);

  for (const el of blocks) {
    el.setAttribute('data-rendered', '1');
    const code = el.querySelector('code');
    const source = (code ? code.textContent : '') || '';
    if (!source.trim()) continue;
    const renderId = 'aanyaMmd' + (++mermaidIdSeq);
    try {
      const result = await lib.render(renderId, source);
      const svg = (result && result.svg) || result;
      if (!el.isConnected) continue;
      const wrap = el.ownerDocument.createElement('div');
      wrap.className = 'mermaid-wrap';
      wrap.setAttribute('data-rendered', '1');
      wrap.innerHTML = typeof svg === 'string' ? svg : '';
      const svgEl = wrap.querySelector('svg');
      if (svgEl) {
        svgEl.setAttribute('role', 'img');
        svgEl.setAttribute('aria-label', 'Diagram');
      }
      el.replaceWith(wrap);
    } catch (err) {
      if (!el.isConnected) continue;
      const msg = (err && err.message) ? String(err.message).split('\n')[0] : '';
      showMermaidError(el, msg);
    }
  }
}

function _resetForTests() {
  mermaidIdSeq = 0;
  mermaidInited = false;
}

module.exports = {
  escapeHtml,
  renderInline,
  renderMarkdownLite,
  stripAttachedFileBlocks,
  initMermaid,
  hydrateMermaid,
  _resetForTests,
};
