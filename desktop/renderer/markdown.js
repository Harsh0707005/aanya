/**
 * Port of client/app.js AanyaMarkdown.renderMarkdownLite + renderInline.
 * Differences vs the old web app: mermaid → plain code block; links opened via shell;
 * code blocks get a Copy button (added by app.js after insert).
 */
(function (root) {
  'use strict';

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  // Text that could be a file path. The chat asks the app whether it exists
  // on this computer and only then makes it clickable (see app.js), so this
  // can be generous; it just has to skip commands, routes and prose.
  const ABS_PATH_START = /^(~[\\/]|\/|\.{1,2}\/|[A-Za-z]:\\)/;
  function looksLikePath(text) {
    const t = String(text || '').replace(/&amp;/g, '&');
    if (t.length < 3 || t.length > 400 || /[\n<>|*{}$=;`"]/.test(t) || /:\/\//.test(t)) return false;
    if (ABS_PATH_START.test(t)) return t !== '/' && !/^\/\s/.test(t);
    if (/\s/.test(t)) return false;
    if (!/[\\/]/.test(t)) return false;
    return /[\\/]$/.test(t) || /\.[A-Za-z0-9]{1,8}$/.test(t);
  }

  function pathCode(content) {
    if (!looksLikePath(content)) return '<code>' + content + '</code>';
    return '<code class="md-path-cand" data-path="' + content + '">' + content + '</code>';
  }

  // Bare absolute paths in prose (~/x, /Users/x, /Volumes/x, C:\x), outside
  // tags, code and links.
  const PROSE_PATH_RE = /(^|[\s(])((?:~\/|\/(?:Users|Volumes|home|tmp|private|opt|Applications|Library)\/|[A-Za-z]:\\)[^\s<>()"'`]*[^\s<>()"'`.,;:!?])/g;
  function markProsePaths(html) {
    const parts = html.split(/(<code[\s\S]*?<\/code>|<a [\s\S]*?<\/a>|<[^>]+>)/);
    for (let i = 0; i < parts.length; i += 2) {
      parts[i] = parts[i].replace(PROSE_PATH_RE, (m, lead, p) =>
        lead + '<span class="md-path-cand" data-path="' + p + '">' + p + '</span>');
    }
    return parts.join('');
  }

  // An odd number of ** means one is stray (the writer lost its partner). A
  // closing mark with no opener (glued to a word, followed by a space) is
  // dropped so it can't pair up wrongly with the next ** and bold the gaps.
  function repairBold(text) {
    const marks = text.match(/\*\*/g);
    if (!marks || marks.length % 2 === 0) return text;
    return text.replace(/(\S)\*\*(?=\s)/, '$1');
  }

  function renderInline(escaped) {
    let s = repairBold(escaped)
      .replace(/`([^`]+)`/g, (m, c) => pathCode(c))
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,!?]|$)/g, '$1<em>$2</em>');

    s = (function linkifyMarkdown(src) {
      let out = '';
      let i = 0;
      while (i < src.length) {
        const open = src.indexOf('[', i);
        if (open < 0) { out += src.slice(i); break; }
        const mid = src.indexOf('](', open);
        if (mid < 0) { out += src.slice(i); break; }
        let j = mid + 2;
        let depth = 1;
        while (j < src.length && depth > 0) {
          if (src[j] === '(') depth++;
          else if (src[j] === ')') depth--;
          j++;
        }
        if (depth !== 0) {
          out += src.slice(i, open + 1);
          i = open + 1;
          continue;
        }
        out += src.slice(i, open);
        const text = src.slice(open + 1, mid);
        const href = src.slice(mid + 2, j - 1).trim();
        if (/^(https?:|mailto:)/i.test(href)) {
          out += '<a href="' + href + '" target="_blank" rel="noopener noreferrer">'
            + text + '</a>';
        } else {
          out += text;
        }
        i = j;
      }
      return out;
    })(s);

    s = s.replace(
      /(?<!href=")https?:\/\/[^\s<"']+/gi,
      (rawUrl) => {
        let url = rawUrl;
        let trailing = '';
        while (url.length) {
          const last = url[url.length - 1];
          if ('. ,;:!?'.includes(last)) {
            trailing = last + trailing;
            url = url.slice(0, -1);
            continue;
          }
          if (last === ')') {
            const opens = (url.match(/\(/g) || []).length;
            const closes = (url.match(/\)/g) || []).length;
            if (closes > opens) {
              trailing = ')' + trailing;
              url = url.slice(0, -1);
              continue;
            }
          }
          break;
        }
        if (!/^https?:\/\//i.test(url)) return rawUrl;
        return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">'
          + url + '</a>' + trailing;
      }
    );

    return markProsePaths(s);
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

  // --- Fenced code blocks -------------------------------------------------
  // A fence may be preceded by indentation (so a fence nested inside a list or
  // a blockquote still opens) and/or by one or more blockquote markers.
  // NOTE: the document is HTML-escaped before parsing, so a '>' arrives as
  // '&gt;' — the marker alternation covers both.
  const QUOTE_MARK = '(?:&gt;|>)';
  const FENCE_OPEN_RE = new RegExp(
    '^([ \\t]*(' + QUOTE_MARK + '[ \\t]?)*)(' + '`{3,}|~{3,}' + ')([^\\n]*)$'
  );

  // Returns {prefix, indent, quotes, marker, char, len} or null.
  function parseFenceOpen(line) {
    const raw = String(line == null ? '' : line);
    const m = raw.match(FENCE_OPEN_RE);
    if (!m) return null;
    // A backtick fence's info string may not itself contain a backtick.
    if (m[3][0] === '`' && m[4].indexOf('`') >= 0) return null;
    const prefix = m[1];
    const quotes = (prefix.match(new RegExp(QUOTE_MARK, 'g')) || []).length;
    return {
      prefix,
      indent: quotes ? '' : prefix,
      quotes,
      marker: m[3],
      info: m[4].trim(),
      char: m[3][0],
      len: m[3].length,
    };
  }

  // A closing fence: same marker char, at least as long as the opener, and no
  // info string of its own.
  function isFenceClose(line, open) {
    const m = String(line == null ? '' : line).match(
      new RegExp('^([ \\t]*(' + QUOTE_MARK + '[ \\t]?)*)(' + '`{3,}|~{3,}' + ')[ \\t]*$')
    );
    if (!m) return false;
    return m[3][0] === open.char && m[3].length >= open.len;
  }

  // Remove the opener's own indent / blockquote prefix from a content line so
  // an indented block's body isn't rendered over-indented.
  function stripFenceIndent(line, open) {
    let s = String(line == null ? '' : line);
    for (let q = 0; q < open.quotes; q++) {
      const m = s.match(new RegExp('^[ \\t]?' + QUOTE_MARK + '[ \\t]?'));
      if (!m) break;
      s = s.slice(m[0].length);
    }
    if (open.indent) {
      let n = 0;
      while (n < open.indent.length && (s[n] === ' ' || s[n] === '\t')) n++;
      s = s.slice(n);
    }
    return s;
  }

  function looksLikeTableRow(line) {
    const t = String(line).trim();
    return t.includes('|') && !parseFenceOpen(line) && !/^#{1,6}\s/.test(t);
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

  function renderMarkdownLite(text) {
    const escaped = escapeHtml(text || '');
    // Normalise CRLF / bare CR so '#'-headings and fences are recognised and
    // no stray '\r' leaks into the rendered output.
    const lines = escaped.replace(/\r\n?/g, '\n').split('\n');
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

      const fence = parseFenceOpen(line);
      if (fence) {
        // Mermaid → plain code block (no CDN under CSP).
        // An unterminated fence runs to end-of-input and still yields a block.
        const buf = [];
        i++;
        while (i < lines.length && !isFenceClose(lines[i], fence)) {
          buf.push(stripFenceIndent(lines[i], fence));
          i++;
        }
        const closed = i < lines.length;
        if (closed) i++; // consume the closing fence
        flushList();
        const body = buf.join('\n');
        const lang = (fence.info || '').split(/\s+/)[0].toLowerCase();
        if (root.AanyaDiagram && root.AanyaDiagram.isDiagramLang(lang)) {
          if (lang === 'draw') { html += root.AanyaDiagram.render('draw', body); continue; }
          if (!closed) { html += '<div class="dg-pending"><span class="dg-spin" aria-hidden="true"></span>Drawing…</div>'; continue; }
          const drawn = root.AanyaDiagram.render(lang, body);
          if (drawn) { html += drawn; continue; }
        }
        html += `<div class="md-code-wrap"><button type="button" class="md-copy" aria-label="Copy">Copy</button><pre><code>${body}</code></pre></div>`;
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

      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        flushList();
        const level = heading[1].length;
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

  // CSI / OSC / C1 — keep in sync with orchestrator/textutil.py::strip_ansi.
  // Fast path: no ESC / C1 → return unchanged. Used by app.js + office.js so
  // already-stored rows with escapes never render as literal garbage.
  const _ANSI_RE = new RegExp(
    '(?:'
    + '\\x1b\\[[0-9;?]*[ -/]*[@-~]'           // CSI
    + '|\\x1b\\][^\\x07\\x1b]*(?:\\x07|\\x1b\\\\)' // OSC
    + '|\\x1b[@-_]'                             // other single-char Fe/Fp
    + '|\\x9b[0-9;?]*[ -/]*[@-~]'               // 8-bit C1 CSI
    + ')',
    'g'
  );

  function stripAnsi(s) {
    const str = String(s == null ? '' : s);
    if (!str) return str;
    if (str.indexOf('\x1b') < 0 && str.indexOf('\x9b') < 0) return str;
    return str.replace(_ANSI_RE, '');
  }

  root.AanyaText = { stripAnsi };
  root.AanyaMarkdown = {
    escapeHtml,
    renderInline,
    renderMarkdownLite,
    looksLikePath,
    stripAttachedFileBlocks,
    stripAnsi,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { stripAnsi, escapeHtml, looksLikePath, renderInline };
  }
})(typeof window !== 'undefined' ? window : globalThis);
