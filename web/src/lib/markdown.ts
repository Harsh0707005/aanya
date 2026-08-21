// Tiny, XSS-safe markdown-lite renderer + Mermaid hydration.
//
// Ported verbatim (same behavior, same function shapes) from
// client/app.js's `AanyaMarkdown` IIFE (lines 18-334). Text is HTML-escaped
// FIRST; every transform only ever inserts fixed tags around already-escaped
// text. Mirrors the shape of light markdown aanya's replies actually use
// (see orchestrator/markdown_lite.py) plus GFM pipe tables and ```mermaid
// fences.
//
// A CommonJS mirror of this exact logic lives at web/lib-cjs/markdown.js so
// existing Node test suites can `require()` it without a bundler.

/* eslint-disable @typescript-eslint/no-explicit-any */

let mermaidIdSeq = 0;
let mermaidInited = false;

export function escapeHtml(s: unknown): string {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c] as string));
}

export function renderInline(escaped: string): string {
  return escaped
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,!?]|$)/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1'); // link text only, never the raw URL
}

function splitTableRow(line: string): string[] {
  let s = String(line).trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

function isTableSepRow(line: string): boolean {
  const cells = splitTableRow(line);
  if (!cells.length) return false;
  return cells.every((c) => /^:?-{3,}:?$/.test(c.replace(/\s/g, '')));
}

function looksLikeTableRow(line: string): boolean {
  const t = String(line).trim();
  return t.includes('|') && !/^```/.test(t) && !/^#{1,3}\s/.test(t);
}

function parseAlign(cell: string): 'left' | 'right' | 'center' {
  const t = String(cell).replace(/\s/g, '');
  const left = t.startsWith(':');
  const right = t.endsWith(':');
  if (left && right) return 'center';
  if (right) return 'right';
  return 'left';
}

function alignClass(align: string): string {
  if (align === 'center') return ' md-align-center';
  if (align === 'right') return ' md-align-right';
  return ' md-align-left';
}

function renderTable(headers: string[], aligns: string[], rows: string[][]): string {
  const colCount = Math.max(
    headers.length,
    aligns.length,
    ...rows.map((r) => r.length),
    1,
  );
  const pad = (arr: string[]) => {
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

function mermaidPlaceholder(escapedSource: string): string {
  return (
    '<div class="mermaid-block" data-mermaid="1">'
    + `<pre class="mermaid-fallback"><code>${escapedSource}</code></pre>`
    + '</div>'
  );
}

// Strip auto-injected "[Attached File: …]" blocks that the server prepends
// for the model (vision description / file text). The chat bubble must
// show only what the user typed. Mirrors attachments.display_query().
export function stripAttachedFileBlocks(text: unknown): string {
  let s = String(text || '');
  const re = /^\[Attached File: [^\]]+\]\n(`{3,})\n[\s\S]*?\n\1(?:\n+|$)/;
  while (true) {
    const m = s.match(re);
    if (!m) break;
    s = s.slice(m[0].length);
  }
  return s.trim();
}

export function renderMarkdownLite(text: unknown): string {
  const escaped = escapeHtml(text || '');
  const lines = escaped.split('\n');
  let html = '';
  let i = 0;
  let listBuf: { tag: 'ul' | 'ol'; items: string[] } | null = null;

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
      const buf: string[] = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) { buf.push(lines[i]); i++; }
      i++; // skip closing fence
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
      const rows: string[][] = [];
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

export function initMermaid(mermaidLib?: any): boolean {
  const lib = mermaidLib || (typeof window !== 'undefined' ? (window as any).mermaid : null);
  if (!lib || mermaidInited) return !!lib;
  try {
    lib.initialize(MERMAID_THEME);
    mermaidInited = true;
    return true;
  } catch {
    return false;
  }
}

function showMermaidError(el: Element, message: string) {
  el.classList.add('mermaid-error');
  let note = el.querySelector('.mermaid-error-msg');
  if (!note) {
    note = el.ownerDocument.createElement('div');
    note.className = 'mermaid-error-msg';
    el.insertBefore(note, el.firstChild);
  }
  note.textContent = message
    ? `Couldn\u2019t render diagram — ${message}`
    : 'Couldn\u2019t render diagram';
}

export async function hydrateMermaid(root?: ParentNode | null, mermaidLib?: any): Promise<void> {
  if (!root || typeof (root as any).querySelectorAll !== 'function') return;
  const blocks = [...root.querySelectorAll('[data-mermaid="1"]:not([data-rendered])')];
  if (!blocks.length) return;

  const lib = mermaidLib || (typeof window !== 'undefined' ? (window as any).mermaid : null);
  if (!lib || typeof lib.render !== 'function') {
    // CDN failed / blocked — leave the fenced source visible, don't throw.
    blocks.forEach((el) => { el.setAttribute('data-rendered', '1'); });
    return;
  }
  initMermaid(lib);

  for (const el of blocks) {
    // Mark first so a second hydrate pass (SSE re-render, overlapping
    // calls) cannot start a duplicate mermaid.render on the same node.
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
    } catch (err: any) {
      if (!el.isConnected) continue;
      const msg = (err && err.message) ? String(err.message).split('\n')[0] : '';
      showMermaidError(el, msg);
    }
  }
}

// Test-only: reset init/id state between Node cases.
export function _resetForTests(): void {
  mermaidIdSeq = 0;
  mermaidInited = false;
}
