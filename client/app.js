// aanya PWA client. No build step, no framework — same "one process, no
// extra toolchain" preference the rest of this project already follows
// (see CLAUDE.md's HUD notes). Talks to the existing aanya-server API
// (orchestrator/server.py + orchestrator/pwa.py): /ask/stream for chat +
// live activity, /ws for persistent task/activity updates (no polling),
// /transcribe for push-to-speak, /conversations for history.

// ---------------------------------------------------------------------
// Tiny, XSS-safe markdown-lite renderer + Mermaid hydration.
//
// Lives OUTSIDE the app IIFE so Node can `require` this file for unit
// tests without touching the DOM. Text is HTML-escaped FIRST; every
// transform only ever inserts fixed tags around already-escaped text.
// Mirrors the shape of light markdown aanya's replies actually use
// (see markdown_lite.py) plus GFM pipe tables and ```mermaid fences.
// ---------------------------------------------------------------------

var AanyaMarkdown = (function () {
  'use strict';

  let mermaidIdSeq = 0;
  let mermaidInited = false;

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function renderInline(escaped) {
    // Operate on already-escaped text only. Never re-unescape before inserting
    // tags — href values keep &amp; so the browser attribute-decodes to a real URL.
    let s = escaped
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,!?]|$)/g, '$1<em>$2</em>');

    // Markdown links [text](url) with balanced parentheses in the URL.
    // Only http(s)/mailto become anchors; javascript:/data:/etc stay plain text.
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

    // Bare http(s) URLs. Match even when & is already escaped as &amp;.
    // Skip anything already inside an href="..." from the markdown pass above.
    // Trim trailing punctuation that is clearly not part of the URL.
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

    return s;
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

  // Strip auto-injected "[Attached File: …]" blocks that the server prepends
  // for the model (vision description / file text). The chat bubble must
  // show only what the user typed. Mirrors attachments.display_query().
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
    let listBuf = null; // { tag: 'ul'|'ol', items: [] }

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
      ? `Couldn’t render diagram — ${message}`
      : 'Couldn’t render diagram';
  }

  async function hydrateMermaid(root, mermaidLib) {
    if (!root || typeof root.querySelectorAll !== 'function') return;
    const blocks = [...root.querySelectorAll('[data-mermaid="1"]:not([data-rendered])')];
    if (!blocks.length) return;

    const lib = mermaidLib || (typeof window !== 'undefined' ? window.mermaid : null);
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
      } catch (err) {
        if (!el.isConnected) continue;
        const msg = (err && err.message) ? String(err.message).split('\n')[0] : '';
        showMermaidError(el, msg);
      }
    }
  }

  // Test-only: reset init/id state between Node cases.
  function _resetForTests() {
    mermaidIdSeq = 0;
    mermaidInited = false;
  }

  return {
    escapeHtml,
    renderInline,
    renderMarkdownLite,
    stripAttachedFileBlocks,
    initMermaid,
    hydrateMermaid,
    _resetForTests,
  };
})();

// Pure, testable PWA UI helpers (no DOM) — used by the shell below and by
// the hermetic Node suite (orchestrator/tests/pwa_*_cases.js).
const AanyaPwaUI = (function () {
  function relTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    const mins = Math.round((Date.now() - d.getTime()) / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.round(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    return `${Math.round(hours / 24)}d ago`;
  }

  function convoItemHTML(r, activeId) {
    const count = r && r.message_count != null ? r.message_count : 0;
    const active = !!(r && r.id === activeId);
    return `<button type="button" class="convo-item${active ? ' active' : ''}">
      <div class="ci-title">${AanyaMarkdown.escapeHtml((r && r.title) || 'Untitled')}</div>
      <div class="ci-meta">${count} msg${count === 1 ? '' : 's'} · ${relTime(r && r.updated_at)}</div>
    </button>`;
  }

  function looksLikeImage(file) {
    const ct = (file && file.type) || '';
    if (ct.startsWith('image/')) return true;
    const name = (file && file.name) || '';
    return /\.(png|jpe?g|gif|webp|svg)$/i.test(name);
  }

  // POST /upload requires the multipart field to be named exactly `file`
  // (orchestrator/pwa.py: `file: UploadFile = File(...)`). Always pass the
  // filename as the 3rd FormData.append arg so a Blob without .name still
  // arrives as a file part, not a plain form string.
  function buildUploadFormData(file) {
    const form = new FormData();
    if (!file) return form;
    const filename = (file.name && String(file.name)) || 'upload';
    form.append('file', file, filename);
    return form;
  }

  // DataTransfer File objects (esp. from item.getAsFile() — the fa38272
  // iOS Safari fallback) can stop yielding readable bytes once the drop
  // event's call stack finishes. Pinning via slice() while still inside
  // that stack keeps a stable Blob/File for the later async upload; an
  // unreadable/empty body is what FastAPI reports as "body.file: Field
  // required" (no parsable multipart file part).
  function pinDroppedFile(file) {
    if (!file || typeof file.slice !== 'function') return file || null;
    const type = file.type || 'application/octet-stream';
    const name = (file.name && String(file.name)) || 'upload';
    const pinned = file.slice(0, file.size, type);
    if (typeof File === 'function') {
      try {
        return new File([pinned], name, {
          type,
          lastModified: file.lastModified || Date.now(),
        });
      } catch (_) { /* older engines — Blob is enough for FormData */ }
    }
    return pinned;
  }

  // Never surface raw FastAPI/Pydantic validation text ("body.file: Field
  // required", "body: field required") in the chat UI — map those to a
  // short human phrase. Other errors stay as their readable message.
  function humanizeUploadError(raw, file) {
    const s = String(raw || '').trim();
    const isImg = looksLikeImage(file);
    const fallback = isImg ? 'Image upload failed' : 'File upload failed';
    if (!s) return fallback;
    if (/body\.file|field required|value_error|type_error|validation error/i.test(s)) {
      return fallback;
    }
    if (/^body\b/i.test(s)) return fallback;
    return s;
  }

  // Turn a raw backend/provider error into a calm, human sentence so a failure
  // reads like software, not a stack trace. A raw dump (e.g. "Error code: 429 -
  // [{'error': {'code': 429, ... 'RESOURCE_EXHAUSTED'}}]") never reaches the
  // user; the caller keeps the raw text on hover (title=) for debugging.
  function humanizeError(raw) {
    const s = String(raw || '').trim();
    if (!s) return 'Something went wrong. Please try again.';
    if (/\b429\b|rate.?limit|resource_exhausted|\bquota\b|prepayment credits|too many requests|overloaded|insufficient.*(credit|balance)/i.test(s))
      return 'aanya is temporarily rate-limited or out of model quota — please try again in a little while.';
    if (/\b401\b|\b403\b|unauthorized|forbidden|invalid api key|authentication|permission denied|api key/i.test(s))
      return "aanya couldn't authenticate with its language model — the server's API key may need attention.";
    if (/\b5\d\d\b|internal server error|timed?\s?out|timeout|bad gateway|service unavailable|connection reset|econnreset/i.test(s))
      return 'aanya hit a temporary server problem — please try again.';
    if (/failed to fetch|load failed|networkerror|network error|err_/i.test(s))
      return "Couldn't reach aanya — check your connection and try again.";
    if (/^error code:\s*\d+/i.test(s) || /\{\s*['"]error['"]\s*:/.test(s) || /traceback|exception:/i.test(s))
      return 'aanya ran into a problem reaching its language model — please try again.';
    // Short, already-human messages pass through; long/technical ones don't.
    return s.length > 200 ? 'Something went wrong — please try again.' : s;
  }

  return {
    relTime,
    convoItemHTML,
    looksLikeImage,
    buildUploadFormData,
    humanizeError,
    pinDroppedFile,
    humanizeUploadError,
  };
})();

if (typeof module !== 'undefined' && module.exports) {
  module.exports = AanyaMarkdown;
  module.exports.AanyaPwaUI = AanyaPwaUI;
}

if (typeof document !== 'undefined') {
(() => {
  'use strict';

  const {
    renderMarkdownLite,
    hydrateMermaid,
    initMermaid,
    escapeHtml,
    stripAttachedFileBlocks,
  } = AanyaMarkdown;

  // ---------------------------------------------------------------------
  // Config: token + optional remote base URL, both local to this device.
  // ---------------------------------------------------------------------

  const SHELL_VERSION = '28';

  const LS = {
    token: 'aanya_token',
    baseUrl: 'aanya_base_url',
    speak: 'aanya_speak_replies',
    lastConversation: 'aanya_last_conversation',
  };

  const getToken = () => localStorage.getItem(LS.token) || '';
  const getBaseUrl = () => (localStorage.getItem(LS.baseUrl) || '').replace(/\/+$/, '');
  const getSpeak = () => localStorage.getItem(LS.speak) === '1';

  function apiUrl(path) {
    return getBaseUrl() + path;
  }

  // A network-level failure (DNS/TLS/dropped connection — this is exactly
  // what surfaces as "Load failed" in Safari, or "Failed to fetch" in
  // Chrome) throws INSIDE fetch() itself, before any Response ever exists.
  // Tag it so callers can tell a transient network blip apart from a real
  // HTTP error (a 401 or a 400 retrying won't fix) and decide whether it's
  // worth retrying.
  async function api(path, opts = {}) {
    let res;
    try {
      res = await fetch(apiUrl(path), {
        ...opts,
        headers: {
          'Content-Type': 'application/json',
          Authorization: 'Bearer ' + getToken(),
          ...(opts.headers || {}),
        },
      });
    } catch (err) {
      err.isNetworkError = true;
      throw err;
    }
    const isJson = (res.headers.get('content-type') || '').includes('application/json');
    const body = isJson ? await res.json().catch(() => ({})) : null;
    if (!res.ok) {
      const err = new Error((body && body.error) || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return body;
  }

  function isRetryableApiError(err) {
    if (err && err.isNetworkError) return true;
    if (err && typeof err.status === 'number' && err.status >= 500) return true;
    return false;
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // Retrying wrapper for idempotent reads only (conversation listing,
  // one-shot task fetches) — never used for a mutating POST, where a blind retry
  // could duplicate an effect the first attempt actually completed.
  // Exponential backoff with jitter; only retries on a genuine transient
  // failure (network-level, or a 5xx) — a 401/404/400 retrying wouldn't fix
  // anything and would just delay showing the user the real problem.
  async function apiRetry(path, opts = {}, { retries = 3, baseDelayMs = 600 } = {}) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await api(path, opts);
      } catch (err) {
        if (attempt >= retries || !isRetryableApiError(err)) throw err;
        await sleep(baseDelayMs * 2 ** attempt + Math.random() * 250);
      }
    }
  }

  function isAuthError(err) {
    return err && (err.status === 401 || err.status === 403);
  }

  function resetToFreshConversation(message) {
    currentConversationId = null;
    localStorage.removeItem(LS.lastConversation);
    messagesEl.innerHTML = `<div id="empty-state"><p>${escapeHtml(message || 'Starting a new conversation.')}</p></div>`;
  }

  function showConversationLoadFailure(err, retryFn) {
    const msg = err && err.message ? err.message : 'unknown error';
    const isNetwork = err && err.isNetworkError;
    const hint = isNetwork
      ? 'Check your connection or server URL in Settings.'
      : 'You can retry or start fresh.';
    messagesEl.innerHTML = `<div id="empty-state">
        <p>Couldn't load this conversation: ${escapeHtml(msg)}</p>
        <p class="empty-hint">${escapeHtml(hint)}</p>
        <div class="empty-actions">
          <button type="button" class="text-btn convo-msg-retry">Retry</button>
          <button type="button" class="text-btn convo-msg-fresh">Start fresh</button>
          <button type="button" class="text-btn convo-msg-settings">Settings</button>
        </div>
      </div>`;
    const retryBtn = messagesEl.querySelector('.convo-msg-retry');
    if (retryBtn && retryFn) retryBtn.addEventListener('click', retryFn);
    messagesEl.querySelector('.convo-msg-fresh')?.addEventListener('click', () => {
      resetToFreshConversation('Ask aanya anything, or hold the mic to speak.');
      refreshConversations(null);
    });
    messagesEl.querySelector('.convo-msg-settings')?.addEventListener('click', openSettings);
    addActivityLine(`✗ couldn't load conversation: ${msg}`);
  }

  // ---------------------------------------------------------------------
  // DOM refs
  // ---------------------------------------------------------------------

  const $ = (sel) => document.querySelector(sel);
  const messagesEl = $('#messages');
  const chatEl = $('#chat');
  const composer = $('#composer');
  const input = $('#input');
  const sendBtn = $('#send-btn');
  const micBtn = $('#mic-btn');
  const attachBtn = $('#attach-btn');
  const fileInput = $('#file-input');
  const attachmentStrip = $('#attachment-strip');
  const connDot = $('#conn-dot');
  const scrim = $('#scrim');

  const convoDrawer = $('#convo-drawer');
  const convoToggle = $('#convo-toggle');
  const convoList = $('#convo-list');
  const convoNewBtn = $('#convo-new');

  const activityDrawer = $('#activity-drawer');
  const activityToggle = $('#activity-toggle');
  const activityBadge = $('#activity-badge');
  const activityLive = $('#activity-live');
  const activityTasksPane = $('#activity-tasks');
  const activityClearBtn = $('#activity-clear');
  const activityCloseBtn = $('#activity-close');
  const activityHandle = $('#activity-handle');
  const tasksListEl = $('#tasks-list');
  const tasksRefreshBtn = $('#tasks-refresh');

  const settingsDialog = $('#settings-dialog');
  const settingsToggle = $('#settings-toggle');
  const settingsClose = $('#settings-close');
  const settingsSave = $('#settings-save');
  const settingsAuthHint = $('#settings-auth-hint');
  const settingsBuildInfo = $('#settings-build-info');
  const buildStamp = $('#build-stamp');
  const viewportDiag = $('#viewport-diag');
  const tokenInput = $('#token-input');
  const baseUrlInput = $('#base-url-input');
  const speakToggle = $('#speak-toggle');
  const concurrencyInput = $('#concurrency-input');
  // Last limit loaded from the server — only POST on save if the user changed it.
  let loadedConcurrencyLimit = 1;

  let currentConversationId = localStorage.getItem(LS.lastConversation) || null;
  let liveLineCount = 0;
  // Active pending aanya message receiving live activity for the current ask.
  let activeThoughtsEl = null;
  // Message that owns the current /ask/stream (kept through the post-answer
  // task tail so background-worker chips still attach to this turn).
  let streamAnchorEl = null;
  // Aanya message that dispatched background work — survives the SSE stream
  // ending (and a follow-up question stealing streamAnchorEl) so a later
  // WebSocket `done` can still find the bubble to replace.
  let backgroundAnchorEl = null;
  // task_id → { cardEl, logEl } for expanded drawer tasks (live via WebSocket).
  const expandedTasks = new Map();
  const TASK_STATUS_CLASS = { queued: 'queued', running: 'running', done: 'done', failed: 'failed', cancelled: 'cancelled' };
  const TERMINAL_TASK = new Set(['done', 'failed', 'cancelled']);
  let wsLive = false;

  // Staged attachments waiting to be sent with the next message.
  // Each item: { localId, file?, previewUrl?, meta?, uploading, error? }
  const stagedAttachments = [];

  function formatFileSize(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10 * 1024 ? 1 : 0)} KB`;
    return `${(n / (1024 * 1024)).toFixed(n < 10 * 1024 * 1024 ? 1 : 0)} MB`;
  }

  function isImageAttachment(meta, file) {
    const ct = (meta && meta.content_type) || (file && file.type) || '';
    if (ct.startsWith('image/')) return true;
    const name = (meta && meta.filename) || (file && file.name) || '';
    return /\.(png|jpe?g|gif|webp|svg)$/i.test(name);
  }

  function fileIconSvg() {
    return '<svg viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M16 13H8M16 17H8M10 9H8"/></svg>';
  }

  function renderAttachmentStrip() {
    if (!attachmentStrip) return;
    attachmentStrip.innerHTML = '';
    if (!stagedAttachments.length) {
      attachmentStrip.hidden = true;
      return;
    }
    attachmentStrip.hidden = false;
    stagedAttachments.forEach((item) => {
      const chip = document.createElement('div');
      chip.className = 'attachment-chip' + (item.uploading ? ' uploading' : '');
      chip.dataset.localId = item.localId;

      const thumb = document.createElement('div');
      thumb.className = 'att-thumb';
      if (item.previewUrl) {
        const img = document.createElement('img');
        img.src = item.previewUrl;
        img.alt = '';
        thumb.appendChild(img);
      } else {
        thumb.innerHTML = fileIconSvg();
      }

      const meta = document.createElement('div');
      meta.className = 'att-meta';
      const name = (item.meta && item.meta.filename) || (item.file && item.file.name) || 'file';
      const size = (item.meta && item.meta.size) || (item.file && item.file.size) || 0;
      meta.innerHTML = `<span class="att-name">${escapeHtml(name)}</span>
        <span class="att-size">${escapeHtml(item.uploading ? 'Uploading…' : (item.error || formatFileSize(size)))}</span>`;

      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'att-remove';
      remove.setAttribute('aria-label', 'Remove attachment');
      remove.textContent = '×';
      remove.addEventListener('click', () => removeStagedAttachment(item.localId));

      chip.append(thumb, meta, remove);
      attachmentStrip.appendChild(chip);
    });
  }

  function removeStagedAttachment(localId) {
    const idx = stagedAttachments.findIndex((a) => a.localId === localId);
    if (idx < 0) return;
    const item = stagedAttachments[idx];
    if (item.previewUrl) {
      try { URL.revokeObjectURL(item.previewUrl); } catch (_) { /* best-effort */ }
    }
    stagedAttachments.splice(idx, 1);
    renderAttachmentStrip();
  }

  // FastAPI's OWN request-validation failures (a malformed multipart body, a
  // missing/misnamed form field, a body the reverse proxy or framework
  // rejects before our handler ever runs) return {"detail": [{loc, msg,
  // type}, ...]} — an ARRAY of objects, not the plain string our own
  // handlers raise. `new Error(anArrayOfObjects)` stringifies it via
  // ToString(), which is exactly how a real upload failure rendered as the
  // literal text "[object Object]" in the attachment chip (reported live,
  // screenshotted) instead of any usable reason. This normalizes every
  // shape `detail`/`error` can come back as into one readable string.
  function describeErrorBody(body, status) {
    const d = body && (body.detail ?? body.error);
    if (typeof d === 'string' && d) return d;
    if (Array.isArray(d) && d.length) {
      const first = d[0];
      if (first && typeof first === 'object') {
        const where = Array.isArray(first.loc) ? first.loc.join('.') : '';
        if (first.msg) return where ? `${where}: ${first.msg}` : String(first.msg);
      }
      return JSON.stringify(d).slice(0, 200);
    }
    if (d && typeof d === 'object') {
      return d.msg || d.message || JSON.stringify(d).slice(0, 200);
    }
    return `HTTP ${status}`;
  }

  async function uploadAttachmentFile(file) {
    if (!getToken()) throw new Error('API token required');
    const form = AanyaPwaUI.buildUploadFormData(file);
    // Defensive: never POST an empty multipart — that is exactly the
    // "body.file: Field required" 422 from FastAPI.
    if (typeof form.get === 'function' && !form.get('file')) {
      throw new Error(AanyaPwaUI.humanizeUploadError('body.file: Field required', file));
    }
    let res;
    try {
      res = await fetch(apiUrl('/upload'), {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + getToken() },
        body: form,
      });
    } catch (err) {
      err.isNetworkError = true;
      throw err;
    }
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      const err = new Error(
        AanyaPwaUI.humanizeUploadError(describeErrorBody(body, res.status), file),
      );
      err.status = res.status;
      throw err;
    }
    const body = await res.json().catch(() => {
      throw new Error('server sent a non-JSON response');
    });
    return body;
  }

  async function stageFiles(fileList) {
    // Pin EVERY file synchronously before the first await. Drop/paste
    // DataTransfer files (and getAsFile() results) can go stale once the
    // originating event handler returns; file-picker Files are stable but
    // pinning them is harmless and keeps one code path.
    const files = [...(fileList || [])]
      .filter((f) => f && f.size > 0)
      .map((f) => AanyaPwaUI.pinDroppedFile(f) || f)
      .filter((f) => f && f.size > 0);
    if (!files.length) return;
    clearEmptyState();

    for (const file of files) {
      const localId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const item = {
        localId,
        file,
        previewUrl: isImageAttachment(null, file) ? URL.createObjectURL(file) : null,
        meta: null,
        uploading: true,
        error: null,
      };
      stagedAttachments.push(item);
      renderAttachmentStrip();

      try {
        item.meta = await uploadAttachmentFile(file);
        item.uploading = false;
      } catch (err) {
        item.uploading = false;
        item.error = AanyaPwaUI.humanizeUploadError(
          err && err.message ? err.message : 'upload failed',
          file,
        );
      }
      renderAttachmentStrip();
    }
  }

  function buildMessageAttachmentsMeta(items) {
    return items
      .filter((a) => a.meta && !a.error)
      .map((a) => ({
        id: a.meta.id,
        filename: a.meta.filename,
        content_type: a.meta.content_type,
        size: a.meta.size,
        path: a.meta.path,
      }));
  }

  function renderMessageAttachments(container, attachments) {
    if (!container || !attachments || !attachments.length) return;
    const body = container.querySelector('.msg-body') || container;
    const bubble = body.querySelector('.bubble');
    const wrap = document.createElement('div');
    wrap.className = 'msg-attachments';
    attachments.forEach((att) => {
      const chip = document.createElement('div');
      chip.className = 'msg-attachment';
      if (att && att.id) chip.dataset.fileId = String(att.id);
      const name = att.filename || att.name || 'file';
      const size = att.size || 0;
      const isImage = isImageAttachment(att, null) || !!att.previewUrl;
      if (att.previewUrl) {
        const img = document.createElement('img');
        img.src = att.previewUrl;
        img.alt = name;
        chip.appendChild(img);
      } else if (isImage && att.id) {
        // Reload path: auth-gated /files/{id} — hydrate via fetch+blob below.
        const img = document.createElement('img');
        img.alt = name;
        img.dataset.fileId = String(att.id);
        img.className = 'att-pending-preview';
        chip.appendChild(img);
        chip.classList.add('has-image');
      } else {
        const icon = document.createElement('div');
        icon.className = 'att-icon';
        icon.innerHTML = fileIconSvg();
        chip.appendChild(icon);
      }
      const label = document.createElement('div');
      label.className = 'att-label';
      label.innerHTML = `<strong>${escapeHtml(name)}</strong>${escapeHtml(formatFileSize(size))}`;
      chip.appendChild(label);
      wrap.appendChild(chip);
    });
    if (bubble) body.insertBefore(wrap, bubble);
    else body.insertBefore(wrap, body.firstChild);
    hydratePendingAttachmentPreviews(wrap);
  }

  async function hydratePendingAttachmentPreviews(root) {
    if (!root) return;
    const imgs = root.querySelectorAll('img.att-pending-preview[data-file-id]');
    for (const img of imgs) {
      const id = img.dataset.fileId;
      if (!id) continue;
      try {
        const res = await fetch(apiUrl('/files/' + encodeURIComponent(id)), {
          headers: { Authorization: 'Bearer ' + getToken() },
        });
        if (!res.ok) {
          img.remove();
          continue;
        }
        const blob = await res.blob();
        img.src = URL.createObjectURL(blob);
        img.classList.remove('att-pending-preview');
      } catch (_) {
        img.remove();
      }
    }
  }

  function renderAssistantAttachments(msgEl, attachments) {
    if (!msgEl || !attachments || !attachments.length) return;
    const existing = msgEl.querySelector('.msg-attachments');
    if (existing) existing.remove();
    const wrap = document.createElement('div');
    wrap.className = 'msg-attachments';
    attachments.forEach((att) => {
      const chip = document.createElement('div');
      chip.className = 'msg-attachment downloadable';
      if (att && att.id) chip.dataset.fileId = String(att.id);
      const name = att.filename || att.name || 'file';
      const size = att.size || 0;
      const icon = document.createElement('div');
      icon.className = 'att-icon';
      icon.innerHTML = fileIconSvg();
      chip.appendChild(icon);
      const label = document.createElement('div');
      label.className = 'att-label';
      label.innerHTML = `<strong>${escapeHtml(name)}</strong>${escapeHtml(formatFileSize(size))}`;
      chip.appendChild(label);
      const dlBtn = document.createElement('button');
      dlBtn.type = 'button';
      dlBtn.className = 'att-dl';
      dlBtn.setAttribute('aria-label', `Download ${name}`);
      dlBtn.title = `Download ${name}`;
      dlBtn.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12"/><path d="M7 11l5 5 5-5"/><path d="M5 21h14"/></svg>';
      dlBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        downloadAttachment(att, chip);
      });
      chip.appendChild(dlBtn);
      chip.addEventListener('click', () => downloadAttachment(att, chip));
      wrap.appendChild(chip);
    });
    const body = msgEl.querySelector('.msg-body') || msgEl;
    const bubble = body.querySelector('.bubble');
    // Same stacked-above-text layout as user attachments.
    if (bubble) body.insertBefore(wrap, bubble);
    else body.appendChild(wrap);
  }

  async function downloadAttachment(att, chipEl) {
    const id = att && att.id;
    if (!id) return;
    try {
      const res = await fetch(apiUrl('/files/' + encodeURIComponent(id)), {
        headers: { Authorization: 'Bearer ' + getToken() },
      });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const ct = String(att.content_type || blob.type || '').toLowerCase();
      let opened = false;
      if (ct.startsWith('image/') || ct === 'application/pdf') {
        const w = window.open(url, '_blank');
        opened = !!w;
      }
      if (!opened) {
        const a = document.createElement('a');
        a.href = url;
        a.download = att.filename || 'file';
        document.body.appendChild(a);
        a.click();
        a.remove();
      }
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (err) {
      console.error(err);
      const chip = chipEl || (att && att.id
        ? document.querySelector(`.msg-attachment[data-file-id="${CSS.escape(String(att.id))}"]`)
        : null);
      if (chip) {
        const label = chip.querySelector('.att-label');
        if (label) {
          const prev = label.innerHTML;
          label.textContent = 'Download failed';
          setTimeout(() => { label.innerHTML = prev; }, 2500);
        }
      }
    }
  }

  function clearStagedAttachments() {
    while (stagedAttachments.length) {
      removeStagedAttachment(stagedAttachments[0].localId);
    }
  }

  function setupAttachmentHandlers() {
    if (attachBtn && fileInput) {
      attachBtn.addEventListener('click', () => fileInput.click());
      fileInput.addEventListener('change', () => {
        stageFiles(fileInput.files);
        fileInput.value = '';
      });
    }

    // File drag-over state is tracked with a depth counter: dragenter/leave
    // fire per child element as the cursor moves across nested nodes, so a
    // naive leave handler clears the highlight mid-hover. The state is also
    // force-cleared on drop, dragend, and any document-level drag end — a
    // drop outside the window (or Esc) never fires drop/dragleave on us.
    const dropTargets = [composer, chatEl].filter(Boolean);
    let dragDepth = 0;
    const clearDragOver = () => {
      dragDepth = 0;
      composer.classList.remove('drag-over');
    };

    function isFileDrag(e) {
      const types = e.dataTransfer && e.dataTransfer.types;
      if (!types) return false;
      if (typeof types.includes === 'function') return types.includes('Files');
      if (typeof types.contains === 'function') return types.contains('Files'); // older Safari DOMStringList
      return false;
    }

    function filesFromDataTransfer(dt) {
      const out = [];
      if (!dt) return out;
      if (dt.files && dt.files.length) {
        for (const f of dt.files) out.push(f);
      }
      // Some browsers (incl. iOS Safari) expose the dropped file only via
      // items, not files — fall back so the drop actually attaches.
      if (dt.items) {
        for (const item of dt.items) {
          if (item.kind === 'file' && typeof item.getAsFile === 'function') {
            const f = item.getAsFile();
            if (f && !out.some((x) => x.name === f.name && x.size === f.size)) out.push(f);
          }
        }
      }
      return out;
    }

    dropTargets.forEach((el) => {
      el.addEventListener('dragenter', (e) => {
        if (!isFileDrag(e)) return;
        e.preventDefault();
        dragDepth += 1;
        composer.classList.add('drag-over');
      });
      el.addEventListener('dragover', (e) => {
        if (!isFileDrag(e)) return;
        e.preventDefault(); // required for the drop to be allowed at all
        composer.classList.add('drag-over');
      });
      el.addEventListener('dragleave', () => {
        dragDepth = Math.max(0, dragDepth - 1);
        if (dragDepth === 0) composer.classList.remove('drag-over');
      });
      el.addEventListener('drop', (e) => {
        const files = filesFromDataTransfer(e.dataTransfer);
        if (!files.length) return;
        e.preventDefault();
        // #composer sits inside #chat — without this, the bubbled drop
        // re-runs the handler and stages every file twice.
        e.stopPropagation();
        clearDragOver();
        stageFiles(files);
      });
      el.addEventListener('dragend', clearDragOver);
    });
    // Safety net for drags that end outside our drop zones (released over
    // another window/app, Esc-cancelled, OS-level end): any drag ending
    // anywhere must clear the stuck highlight.
    ['dragend', 'drop'].forEach((evtName) => {
      document.addEventListener(evtName, clearDragOver, true);
    });

    input.addEventListener('paste', (e) => {
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      const files = [];
      for (const item of items) {
        if (item.kind === 'file') {
          const f = item.getAsFile();
          if (f) files.push(f);
        }
      }
      if (files.length) {
        e.preventDefault();
        stageFiles(files);
      }
    });
  }

  setupAttachmentHandlers();

  // ---------------------------------------------------------------------
  // Mobile keyboard handling.
  //
  // #app is plain `position:fixed; inset-top:0; height:100dvh` — its size is
  // NEVER driven from JS. Two successive attempts to size it from
  // window.visualViewport (first with a height-difference heuristic, then
  // with focus-gated tracking) both still left a permanent dead zone below
  // the composer in the installed/standalone home-screen PWA — and only
  // there, never in an ordinary Safari tab. Whatever the precise cause,
  // the lesson is structural: if #app's own height depends on a runtime
  // measurement, any bad measurement becomes visible dead space. 100dvh
  // has no such failure mode in standalone mode (there is no address bar
  // for it to mistrack), and it is what the shell used before this bug
  // was ever introduced.
  //
  // So keyboard avoidance is additive instead: --kb-inset is extra BOTTOM
  // PADDING on #composer, nothing more. Worst case a wrong reading offsets
  // the composer relative to the keyboard; it can never shrink the shell
  // and expose background below it. The inset is only ever non-zero while
  // the composer's textarea is genuinely focused (the only thing here that
  // can raise a keyboard), and is hard-reset to 0 on blur, tab-return, and
  // pageshow so it cannot get stuck open.
  // ---------------------------------------------------------------------

  let keyboardOpen = false;
  let kbInsetPx = 0;

  // Remembering the last real keyboard height lets the NEXT focus make room
  // instantly instead of waiting for visualViewport to report. That gap is
  // what let iOS scroll the page to reveal the input — dragging the top bar
  // off-screen until a manual scroll snapped it back. Persisted so even the
  // first focus after a cold launch is already correct.
  const LS_KB_HEIGHT = 'aanya_kb_height';
  function rememberedKeyboardHeight() {
    const stored = Number(localStorage.getItem(LS_KB_HEIGHT));
    if (Number.isFinite(stored) && stored > 80) return stored;
    // No memory yet — a phone keyboard is reliably a large fraction of the
    // screen, and overshooting only costs a brief gap that the real
    // measurement corrects milliseconds later. Undershooting lets iOS
    // scroll, which is the bug being avoided.
    return Math.round(window.innerHeight * 0.45);
  }

  function setKeyboardInset(px) {
    kbInsetPx = Math.max(0, Math.round(px));
    document.documentElement.style.setProperty('--kb-inset', `${kbInsetPx}px`);
  }

  function setViewportTop(px) {
    document.documentElement.style.setProperty(
      '--vv-top', `${Math.max(0, Math.round(px))}px`,
    );
  }

  // iOS "scrolls" a fixed page by sliding the VISUAL viewport down inside the
  // layout viewport (vv.offsetTop > 0) to reveal a focused input. That is what
  // dragged the top bar off-screen. Once the shell shrinks above the keyboard
  // the input is already visible, so any offset left over is spurious — undo
  // it so the top bar stays pinned exactly like a native app's.
  function pinToTop() {
    // ...but ONLY once we have actually made room. Before the inset lands,
    // iOS's own scroll is the only thing keeping the input visible, and
    // snapping it back strands the input behind the keyboard — which is
    // exactly what made the FIRST focus fail while a second one worked (by
    // then the keyboard is warm and visualViewport reports immediately).
    if (keyboardOpen && kbInsetPx <= 0) return;
    if (window.scrollX !== 0 || window.scrollY !== 0) window.scrollTo(0, 0);
  }

  function syncKeyboardInset() {
    const vv = window.visualViewport;
    if (!keyboardOpen || !vv) {
      setKeyboardInset(0);
      setViewportTop(0);
      pinToTop();
      return;
    }
    // How much of the layout viewport the keyboard is covering. offsetTop is
    // included so a mid-animation offset doesn't over-report the coverage.
    const covered = window.innerHeight - (vv.height + vv.offsetTop);
    // Only trust a reading that actually looks like a keyboard. Mid-animation
    // (and before the keyboard exists at all) this reads ~0, and accepting
    // that would drop the optimistic inset back to nothing — reopening the
    // very gap iOS scrolls into.
    if (covered > 80) {
      setKeyboardInset(covered);
      try { localStorage.setItem(LS_KB_HEIGHT, String(Math.round(covered))); } catch (_) { /* private mode */ }
    }
    // Follow the visual viewport's own offset so the top bar stays on screen
    // even if iOS did manage to slide it before our inset landed.
    setViewportTop(vv.offsetTop);
    pinToTop();
  }

  function closeKeyboardState() {
    keyboardOpen = false;
    setKeyboardInset(0);
    setViewportTop(0);
    pinToTop();
  }

  input?.addEventListener('focus', () => {
    keyboardOpen = true;
    // Make room IMMEDIATELY from the remembered height, before the keyboard
    // has even finished animating in. Waiting for visualViewport to report
    // leaves a window in which the composer is still behind the keyboard, and
    // iOS fills that window by scrolling the page to reveal it — which is
    // what pushed the top bar out of view until a manual scroll fixed it.
    setKeyboardInset(rememberedKeyboardHeight());
    scrollChatToEnd();
    // ...then correct to the real measurement as it becomes available. The
    // visualViewport resize event is the authoritative signal; these are the
    // safety net for the case where it fires late or not at all.
    [60, 150, 300, 500, 800, 1200].forEach((ms) => setTimeout(() => {
      if (!keyboardOpen) return;
      syncKeyboardInset();
      // Keep the newest message in view as the shell shrinks — a chat that
      // silently scrolls away from the latest line feels broken.
      scrollChatToEnd();
    }, ms));
  });
  input?.addEventListener('blur', closeKeyboardState);

  // Focus the composer only where focusing is free — i.e. a device with a
  // real keyboard. On a touch device every programmatic focus throws the
  // on-screen keyboard up over half the screen, which is never what someone
  // wants from "app opened" or "settings saved".
  const hasPhysicalKeyboard = () =>
    window.matchMedia('(hover: hover) and (pointer: fine)').matches;

  function focusComposer() {
    if (hasPhysicalKeyboard()) input?.focus();
  }

  setKeyboardInset(0);
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', syncKeyboardInset);
    window.visualViewport.addEventListener('scroll', syncKeyboardInset);
  }
  window.addEventListener('scroll', pinToTop, { passive: true });
  window.addEventListener('orientationchange', () => setTimeout(syncKeyboardInset, 120));
  // A keyboard that was open before backgrounding is always closed on return.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) closeKeyboardState();
  });
  window.addEventListener('pageshow', closeKeyboardState);

  function stripMarkdownForSpeech(text) {
    return text
      .replace(/```[\s\S]*?```/g, ' ')
      .replace(/`([^`]+)`/g, '$1')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/\*([^*]+)\*/g, '$1')
      .replace(/^#{1,6}\s+/gm, '')
      .replace(/^[-*]\s+/gm, '')
      .replace(/^\d+[.)]\s+/gm, '');
  }

  // ---------------------------------------------------------------------
  // Chat rendering + inline Cursor-style thoughts
  // ---------------------------------------------------------------------

  function scrollChatToEnd() {
    chatEl.scrollTop = chatEl.scrollHeight;
  }

  function clearEmptyState() {
    const el = document.getElementById('empty-state');
    if (el) el.remove();
  }

  function stripAnsi(s) {
    return String(s || '').replace(/\u001b\[[0-9;]*m/g, '');
  }

  function setBubbleMarkdown(bubble, text) {
    if (!bubble) return;
    bubble.innerHTML = renderMarkdownLite(text);
    hydrateMermaid(bubble);
  }

  function addUserMessage(text, attachmentItems) {
    clearEmptyState();
    const node = document.getElementById('tpl-msg-user').content.cloneNode(true);
    const msg = node.querySelector('.msg');
    const bubble = node.querySelector('.bubble');
    const clean = stripAttachedFileBlocks(text);
    if (attachmentItems && attachmentItems.length) {
      renderMessageAttachments(msg, attachmentItems.map((a) => {
        // Live send: staged items have meta/file/previewUrl.
        // Reload: plain {id,filename,content_type,size} from the API.
        if (a && (a.meta || a.file || a.previewUrl)) {
          return {
            id: (a.meta && a.meta.id) || a.id,
            filename: (a.meta && a.meta.filename) || (a.file && a.file.name),
            content_type: (a.meta && a.meta.content_type) || (a.file && a.file.type) || '',
            size: (a.meta && a.meta.size) || (a.file && a.file.size),
            previewUrl: a.previewUrl,
          };
        }
        return a;
      }));
    }
    if (clean) {
      setBubbleMarkdown(bubble, clean);
    } else {
      bubble.hidden = true;
    }
    messagesEl.appendChild(node);
    scrollChatToEnd();
  }

  function addPendingAanyaMessage() {
    clearEmptyState();
    const node = document.getElementById('tpl-msg-aanya').content.cloneNode(true);
    const el = node.querySelector('.msg');
    el._thoughts = {
      steps: [],
      startedAt: performance.now(),
      live: true,
      taskIds: new Set(),
    };
    const toggle = el.querySelector('.thoughts-toggle');
    toggle.addEventListener('click', () => {
      const box = el.querySelector('.thoughts');
      const open = box.classList.toggle('open');
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    messagesEl.appendChild(node);
    scrollChatToEnd();
    return el;
  }

  function parseActivityStep(text, taskId) {
    const raw = stripAnsi(text).replace(/\s+$/, '');
    const cleaned = raw
      .replace(/^\s*[→➜]\s*/, '')
      .replace(/^\s*┃\s*t\d+\s+[^\s]*\s+/, '')
      .replace(/^\s*┃\s*t\d+\s+/, '')
      .replace(/^\s*↳\s*/, '')
      .trim();

    let kind = 'info';
    let name = '';
    let args = '';
    let icon = '·';

    const toolUse = cleaned.match(/^using tool:\s*([a-zA-Z0-9_]+)\s*(?:\((.*)\))?/i);
    if (toolUse) {
      kind = 'tool';
      name = toolUse[1];
      args = toolUse[2] || '';
      icon = '⚙';
    } else if (/^tool\s+\S+\s+failed/i.test(cleaned) || /✗\s*tool/i.test(cleaned)) {
      kind = 'tool-fail';
      const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
      name = m ? m[1] : '';
      args = cleaned;
      icon = '✗';
    } else if (/^tool\s+\S+\s+done/i.test(cleaned)) {
      kind = 'tool-done';
      const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
      name = m ? m[1] : '';
      icon = '✓';
    } else if (/thinking/i.test(cleaned)) {
      kind = 'thinking';
      args = cleaned;
      icon = '…';
    } else if (/↳/.test(raw) || /^\s{2,}/.test(raw)) {
      kind = 'sub';
      args = cleaned || raw.trim();
      icon = '↳';
    } else if (/▶|started|»\s*\[|reviewing/i.test(cleaned)) {
      kind = 'task';
      args = cleaned;
      icon = '▶';
    } else if (/✓|done\b/i.test(cleaned) && /task|t\d+/i.test(raw)) {
      kind = 'task';
      args = cleaned;
      icon = '✓';
    } else if (/✗|error|failed|refused/i.test(cleaned)) {
      kind = 'error';
      args = cleaned;
      icon = '✗';
    } else {
      args = cleaned || raw.trim();
      icon = '·';
    }

    const inferredTask = taskId || (raw.match(/┃\s*(t\d+)/) || raw.match(/\[(t\d+)\]/) || [])[1] || null;
    return { kind, name, args, icon, raw, taskId: inferredTask };
  }

  function renderThoughtStep(step) {
    const isTool = step.kind === 'tool' || step.kind === 'tool-done' || step.kind === 'tool-fail';
    const running = isTool && step.status !== 'done' && step.status !== 'failed';
    const row = document.createElement(isTool ? 'details' : 'div');
    row.className = `thought-step kind-${step.kind}` + (running ? ' running' : '');
    if (step.taskId) row.dataset.taskId = step.taskId;
    if (step.name) row.dataset.toolName = step.name;

    const nameHtml = step.name
      ? `<span class="ts-name">${escapeHtml(step.name.replace(/_/g, ' '))}</span>`
      : '';
    const preview = step.args
      ? `<span class="ts-args">${nameHtml ? ' ' : ''}${escapeHtml(String(step.args).slice(0, 180))}</span>`
      : (!nameHtml ? `<span class="ts-args">${escapeHtml(step.raw || '')}</span>` : '');
    const status = step.status || (step.kind === 'tool-done' ? 'done' : step.kind === 'tool-fail' ? 'failed' : '');
    const statusHtml = status ? `<span class="ts-status">${escapeHtml(status)}</span>` : '';
    const inner = `<span class="ts-icon" aria-hidden="true">${step.icon}</span>`
      + `<div class="ts-body">${nameHtml}${preview}${statusHtml}</div>`;

    if (isTool) {
      const summary = document.createElement('summary');
      summary.innerHTML = inner;
      row.appendChild(summary);
      const detail = document.createElement('div');
      detail.className = 'ts-detail';
      if (step.args) {
        const argsBlock = document.createElement('pre');
        argsBlock.className = 'ts-args-block';
        argsBlock.textContent = step.args;
        detail.appendChild(argsBlock);
      }
      if (step.output) {
        const out = document.createElement('pre');
        out.className = 'ts-output';
        out.textContent = step.output;
        detail.appendChild(out);
      }
      row.appendChild(detail);
    } else {
      row.innerHTML = inner;
    }
    return row;
  }

  function ensureThoughtsVisible(el) {
    const box = el.querySelector('.thoughts');
    if (!box || !box.hidden) return box;
    box.hidden = false;
    box.classList.add('open', 'live');
    el.querySelector('.thoughts-toggle').setAttribute('aria-expanded', 'true');
    return box;
  }

  function updateThoughtMeta(el) {
    if (!el || !el._thoughts) return;
    const label = el.querySelector('.thoughts-label');
    const meta = el.querySelector('.thoughts-meta');
    const n = el._thoughts.steps.length;
    if (el._thoughts.live) {
      if (label) label.textContent = 'Working…';
      if (meta) meta.textContent = n === 1 ? '1 step' : `${n} steps`;
    }
    const panel = el.querySelector('.thoughts-panel');
    if (panel) panel.scrollTop = panel.scrollHeight;
  }

  function patchRunningToolStep(el, step, output) {
    const steps = el._thoughts.steps;
    const prev = [...steps].reverse().find((s) => (
      (s.kind === 'tool' || s.kind === 'tool-done' || s.kind === 'tool-fail')
      && s.name === step.name
      && s.status !== 'done'
      && s.status !== 'failed'
      && (!step.taskId || !s.taskId || s.taskId === step.taskId)
    ));
    if (!prev) return false;
    prev.status = step.kind === 'tool-fail' ? 'failed' : 'done';
    prev.kind = step.kind;
    prev.icon = step.icon;
    if (output) prev.output = output;
    const stepsEl = el.querySelector('.thoughts-steps');
    if (!stepsEl) return true;
    const node = [...stepsEl.querySelectorAll('.thought-step[data-tool-name]')].reverse()
      .find((n) => n.dataset.toolName === prev.name && n.classList.contains('running'));
    if (node) {
      node.classList.remove('running');
      node.className = `thought-step kind-${prev.kind}`;
      if (prev.taskId) node.dataset.taskId = prev.taskId;
      let st = node.querySelector('.ts-status');
      if (!st) {
        const body = node.querySelector('.ts-body');
        st = document.createElement('span');
        st.className = 'ts-status';
        if (body) body.appendChild(st);
      }
      st.textContent = prev.status;
      if (prev.output) {
        const detail = node.querySelector('.ts-detail') || node;
        let out = node.querySelector('.ts-output');
        if (!out) {
          out = document.createElement('pre');
          out.className = 'ts-output';
          detail.appendChild(out);
        }
        out.textContent = prev.output;
      }
    }
    return true;
  }

  function appendThoughtStep(el, text, taskId) {
    if (!el || !el._thoughts) return;
    const step = parseActivityStep(text, taskId);
    if (!step.raw.trim()) return;
    if (step.kind === 'tool-done' || step.kind === 'tool-fail') {
      if (patchRunningToolStep(el, step)) {
        updateThoughtMeta(el);
        scrollChatToEnd();
        return;
      }
    }
    el._thoughts.steps.push(step);
    if (step.taskId) {
      el._thoughts.taskIds.add(step.taskId);
      upsertTaskChip(el, step.taskId);
    }
    if (step.name === 'start_task') {
      el._thoughts.expectingTask = true;
    }

    const box = ensureThoughtsVisible(el);
    const stepsEl = box.querySelector('.thoughts-steps');
    if (step.kind === 'tool' || step.kind === 'tool-done' || step.kind === 'tool-fail') {
      stepsEl.querySelectorAll('.thought-step.running').forEach((n) => {
        if (n.dataset.toolName !== step.name) n.classList.remove('running');
      });
    }
    stepsEl.appendChild(renderThoughtStep(step));
    updateThoughtMeta(el);
    scrollChatToEnd();
  }

  function collapseThoughts(el) {
    if (!el || !el._thoughts) return;
    const box = el.querySelector('.thoughts');
    if (!box || box.hidden) return;
    const elapsedSec = Math.max(1, Math.round((performance.now() - el._thoughts.startedAt) / 1000));
    const steps = el._thoughts.steps;
    const toolCount = steps.filter((s) => s.kind === 'tool' || s.kind === 'tool-done' || s.kind === 'tool-fail').length;
    const label = el.querySelector('.thoughts-label');
    const meta = el.querySelector('.thoughts-meta');
    label.textContent = `Thought for ${elapsedSec}s`;
    const parts = [];
    if (toolCount) parts.push(`Executed ${toolCount} tool call${toolCount === 1 ? '' : 's'}`);
    else if (steps.length) parts.push(`${steps.length} step${steps.length === 1 ? '' : 's'}`);
    meta.textContent = parts.join(' · ');
    box.classList.remove('live');
    box.classList.remove('open'); // collapse after answer
    el.querySelector('.thoughts-toggle').setAttribute('aria-expanded', 'false');
    el._thoughts.live = false;
  }

  function upsertTaskChip(el, taskId) {
    const chips = el.querySelector('.task-chips');
    if (!chips) return;
    chips.hidden = false;
    let chip = chips.querySelector(`[data-task-id="${CSS.escape(taskId)}"]`);
    if (!chip) {
      chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'task-chip';
      chip.dataset.taskId = taskId;
      chip.innerHTML = `<span class="tc-dot" aria-hidden="true"></span><span class="tc-label">${escapeHtml(taskId)}</span>`;
      chip.addEventListener('click', () => {
        openActivityDrawer();
        setActiveTab('tasks');
        expandTaskInDrawer(taskId);
      });
      chips.appendChild(chip);
    }
  }

  function updateTaskChipStatus(el, taskId, status) {
    const chip = el && el.querySelector(`.task-chip[data-task-id="${CSS.escape(taskId)}"]`);
    if (!chip) return;
    chip.classList.remove('done', 'failed', 'cancelled', 'running', 'queued');
    if (status) chip.classList.add(status);
    const label = chip.querySelector('.tc-label');
    if (label) label.textContent = `${taskId} · ${status || 'running'}`;
  }

  const chatTaskWatchers = new Map(); // taskId -> { el }

  function stopChatTaskWatch(taskId) {
    chatTaskWatchers.delete(normalizeTaskId(taskId) || taskId);
  }

  function looksLikeBackgroundAck(text) {
    const t = (text || '').toLowerCase();
    return /background|started (it|a task|working)|i('ll| will) (get|work|check|look|handle)|working on (that|it|this)|i have started|kicked off|on it\b|task t\d+|t\d+\s+started/.test(t);
  }

  function messageForActivity(taskId) {
    if (taskId) {
      const chip = messagesEl.querySelector(`.task-chip[data-task-id="${CSS.escape(taskId)}"]`);
      if (chip) {
        const msg = chip.closest('.msg');
        if (msg && msg._thoughts) return msg;
      }
    }
    if (activeThoughtsEl && activeThoughtsEl._thoughts && activeThoughtsEl._thoughts.live) {
      return activeThoughtsEl;
    }
    if (streamAnchorEl && streamAnchorEl._thoughts) return streamAnchorEl;
    return null;
  }

  function normalizeTaskId(id) {
    if (id == null || id === '') return '';
    return String(id);
  }

  function lastBackgroundAckMessage() {
    const msgs = [...messagesEl.querySelectorAll('.msg.msg-aanya')];
    for (let i = msgs.length - 1; i >= 0; i--) {
      const el = msgs[i];
      if (!el || !el._thoughts) continue;
      const bubble = el.querySelector('.bubble');
      const text = bubble ? bubble.textContent : '';
      if (el._thoughts.taskIds.size || looksLikeBackgroundAck(text)) return el;
    }
    return null;
  }

  function findMessageForTask(taskId) {
    const id = normalizeTaskId(taskId);
    if (!id) return null;
    const watcher = chatTaskWatchers.get(id);
    if (watcher && watcher.el && watcher.el._thoughts) return watcher.el;
    const chip = document.querySelector(`.task-chip[data-task-id="${CSS.escape(id)}"]`);
    if (chip) {
      const msg = chip.closest('.msg');
      if (msg && msg._thoughts) return msg;
    }
    return null;
  }

  function liveTurnMessage() {
    // Current in-flight turn first (a newly dispatched task belongs here),
    // then the bubble kept around after /ask/stream ended so a later
    // WebSocket `done` still has a home.
    const anchors = [streamAnchorEl, activeThoughtsEl, backgroundAnchorEl];
    for (const el of anchors) {
      if (el && el._thoughts) return el;
    }
    return null;
  }

  function shouldKeepStreamAnchor(el, answerText) {
    if (!el || !el._thoughts) return false;
    if (el._thoughts.taskIds.size || tasksStillRunning(el) || el._thoughts.expectingTask) return true;
    if (looksLikeBackgroundAck(answerText || '')) return true;
    return false;
  }

  function markBackgroundAnchor(el) {
    if (el && el._thoughts) backgroundAnchorEl = el;
  }

  function applyTaskOutcome(el, text, opts = {}) {
    if (!el || !text) return;
    if (el._thoughts && el._thoughts.outcome === text) return;
    if (el._thoughts) el._thoughts.outcome = text;
    const bubble = el.querySelector('.bubble');
    if (!bubble) return;
    if (opts.error) {
      bubble.textContent = text;
    } else {
      setBubbleMarkdown(bubble, text);
    }
    scrollChatToEnd();
    if (opts.speak && text.trim() && !el._thoughts?.outcomeSpoken) {
      if (el._thoughts) el._thoughts.outcomeSpoken = true;
      speakText(stripMarkdownForSpeech(text));
    }
  }

  function tasksStillRunning(el) {
    if (!el || !el._thoughts) return false;
    return [...el._thoughts.taskIds].some((id) => {
      const chip = el.querySelector(`.task-chip[data-task-id="${CSS.escape(id)}"]`);
      if (!chip) return true;
      return chip.classList.contains('running') || chip.classList.contains('queued') ||
        (!chip.classList.contains('done') && !chip.classList.contains('failed') && !chip.classList.contains('cancelled'));
    });
  }

  function maybeCollapseAfterTasks(el) {
    if (!el || !el._thoughts) return;
    if (!tasksStillRunning(el)) {
      collapseThoughts(el);
      if (activeThoughtsEl === el) activeThoughtsEl = null;
      if (streamAnchorEl === el) streamAnchorEl = null;
      if (backgroundAnchorEl === el) backgroundAnchorEl = null;
    }
  }

  function handleTaskEvent(el, event) {
    const taskId = normalizeTaskId(event && event.task_id);
    if (!taskId) return;
    if (!el || !el._thoughts) el = findMessageForTask(taskId) || liveTurnMessage();
    if (!el || !el._thoughts) {
      // Pin a newly-started task to this turn's bubble — not to an
      // unrelated last message, and never to a scheduled job with no
      // conversation (those belong in the Tasks drawer only).
      el = backgroundAnchorEl || streamAnchorEl;
    }
    if (!el || !el._thoughts) {
      const cid = event.conversation_id ? String(event.conversation_id) : '';
      if (cid && cid === String(currentConversationId || '')) {
        el = lastBackgroundAckMessage();
      }
    }
    if (!el || !el._thoughts) return;
    el._thoughts.taskIds.add(taskId);
    el._thoughts.live = true;
    markBackgroundAnchor(el);
    upsertTaskChip(el, taskId);
    ensureThoughtsVisible(el);
    const status = (event.status === 'started' || event.status === 'slow' || event.status === 'reviewing' || event.status === 'tool_failed')
      ? 'running'
      : event.status;
    updateTaskChipStatus(el, taskId, status);
    if (event.status === 'done' && event.result) {
      applyTaskOutcome(el, event.result, { speak: true });
    } else if (event.status === 'failed' && event.error) {
      applyTaskOutcome(el, `Task failed: ${event.error}`, { speak: false, error: true });
    }
    if (TERMINAL_TASK.has(status) || event.status === 'done' || event.status === 'failed' || event.status === 'cancelled') {
      stopChatTaskWatch(taskId);
      maybeCollapseAfterTasks(el);
    } else {
      watchChatTask(el, taskId);
    }
  }

  function ingestTaskActivity(el, task) {
    if (!el || !el._thoughts || !task) return;
    const seen = el._thoughts.seenActivity || (el._thoughts.seenActivity = new Set(
      el._thoughts.steps.map((s) => (s.raw || s.args || s.name || '').trim()).filter(Boolean)
    ));
    const lines = [];
    (task.recent_activity || []).forEach((a) => {
      if (a && a.message) lines.push(a.message);
    });
    (task.activity || []).forEach((a) => {
      const text = typeof a === 'string' ? a : (a && a.text) || (a && a.message) || '';
      if (text) lines.push(text);
    });
    lines.forEach((text) => {
      const key = String(text).trim();
      if (!key || seen.has(key)) return;
      seen.add(key);
      appendThoughtStep(el, text, normalizeTaskId(task.id || task.task_id));
    });
  }

  function fillTaskOntoChat(el, task) {
    if (!el || !task) return;
    const id = normalizeTaskId(task.id || task.task_id);
    if (!id) return;
    updateTaskChipStatus(el, id, task.status);
    ingestTaskActivity(el, task);
    if (task.status === 'done' && task.result) {
      applyTaskOutcome(el, task.result, { speak: false });
      maybeCollapseAfterTasks(el);
    } else if (task.status === 'failed' && task.error) {
      applyTaskOutcome(el, `Task failed: ${task.error}`, { speak: false, error: true });
      maybeCollapseAfterTasks(el);
    } else if (TERMINAL_TASK.has(task.status)) {
      maybeCollapseAfterTasks(el);
    }
  }

  function watchChatTask(el, taskId) {
    const id = normalizeTaskId(taskId);
    if (!id) return;
    const existing = chatTaskWatchers.get(id);
    if (existing) {
      existing.el = el;
      return;
    }
    chatTaskWatchers.set(id, { el });
  }

  async function attachLiveTasks(el, answerText) {
    if (!el || !el._thoughts) return;
    if (looksLikeBackgroundAck(answerText) || el._thoughts.taskIds.size || el._thoughts.expectingTask) {
      markBackgroundAnchor(el);
    }
    if (el._thoughts.taskIds.size) {
      [...el._thoughts.taskIds].forEach((id) => watchChatTask(el, id));
      return;
    }
    const expecting = el._thoughts.expectingTask || looksLikeBackgroundAck(answerText);
    if (!expecting) return;
    // WebSocket task events will attach chips as they arrive; only fall
    // back to a one-shot HTTP list when the socket isn't live.
    if (wsLive) return;
    try {
      const data = await api('/tasks');
      (data.tasks || []).filter((t) => !TERMINAL_TASK.has(t.status)).forEach((t) => {
        const id = normalizeTaskId(t.id);
        el._thoughts.taskIds.add(id);
        upsertTaskChip(el, id);
        updateTaskChipStatus(el, id, t.status);
        ingestTaskActivity(el, t);
        watchChatTask(el, id);
      });
    } catch (_) { /* best-effort */ }
  }

  function hydrateAanyaMessage(el, message) {
    const activity = message.activity || [];
    if (activity.length) {
      activity.forEach((a) => {
        const text = typeof a === 'string' ? a : (a && a.text) || '';
        const taskId = (a && typeof a === 'object') ? (a.task_id || a.taskId || null) : null;
        appendThoughtStep(el, text, taskId);
      });
    } else if (message.steps && message.steps.length) {
      const box = ensureThoughtsVisible(el);
      const stepsEl = box.querySelector('.thoughts-steps');
      message.steps.forEach((s) => {
        const step = {
          kind: s.kind || 'info',
          name: s.name || '',
          args: s.args || '',
          output: s.output || '',
          icon: s.icon || '·',
          raw: s.raw || s.args || s.name || '',
          taskId: s.taskId || s.task_id || null,
          status: s.status || '',
        };
        el._thoughts.steps.push(step);
        stepsEl.appendChild(renderThoughtStep(step));
      });
      updateThoughtMeta(el);
    }
    (message.tasks || []).forEach((t) => {
      const id = normalizeTaskId(t.id || t.task_id);
      if (!id) return;
      el._thoughts.taskIds.add(id);
      upsertTaskChip(el, id);
      updateTaskChipStatus(el, id, t.status || 'done');
      ingestTaskActivity(el, t);
      if (t.status && !TERMINAL_TASK.has(t.status)) {
        watchChatTask(el, id);
        markBackgroundAnchor(el);
      }
    });
    const text = message.outcome || message.response || '';
    const running = tasksStillRunning(el);
    if (el._thoughts.steps.length || el._thoughts.taskIds.size) {
      el._thoughts.live = running;
      if (!running) collapseThoughts(el);
    }
    resolveAanyaMessage(el, text, {
      speak: false,
      keepLive: running,
      attachments: message.attachments,
    });
  }

  // `speak` must be explicitly opted into per call — it is NEVER inferred
  // from context. This is what stops opening a past conversation from the
  // sidebar (which resolves every one of its messages through this same
  // function to render them) from also reading them aloud: only a live,
  // newly-streamed answer passes `speak: true` (see sendMessage's SSE
  // handler below); replaying history always passes false/omits it.
  function resolveAanyaMessage(el, text, opts = {}) {
    const { speak = false, keepLive = false, attachments } = opts;
    const bubble = el.querySelector('.bubble');
    setBubbleMarkdown(bubble, text);
    if (attachments && attachments.length) renderAssistantAttachments(el, attachments);
    if (!keepLive) {
      collapseThoughts(el);
      if (activeThoughtsEl === el) activeThoughtsEl = null;
    }
    scrollChatToEnd();
    if (speak && text.trim()) {
      speakText(stripMarkdownForSpeech(text));
    }
  }

  function resolveAanyaMessageAsError(el, message) {
    el.classList.remove('msg-aanya');
    el.classList.add('msg-error');
    // Keep thoughts if any were streamed, but drop the typing bubble chrome.
    const bubble = el.querySelector('.bubble');
    // Never paint raw FastAPI validation text into the bubble (e.g.
    // "body.file: Field required" from a failed upload/send).
    if (bubble) {
      const raw = String(message || '').trim() || 'something went wrong';
      const friendly = /body\.file|field required|value_error|type_error|^body\b/i.test(raw)
        ? AanyaPwaUI.humanizeUploadError(raw, null)
        : AanyaPwaUI.humanizeError(raw);
      bubble.textContent = friendly;
      // Keep the real error reachable for debugging without showing it.
      if (friendly !== raw) bubble.title = raw;
    }
    collapseThoughts(el);
    if (activeThoughtsEl === el) activeThoughtsEl = null;
    scrollChatToEnd();
  }

  // The ONLY place that ever calls speechSynthesis.speak — re-checks the
  // toggle itself (not just at each call site) so there is exactly one
  // place in the whole app that can make aanya speak, and it can never fire
  // while "speak aloud" is off, regardless of what a future caller forgets
  // to check.
  function speakText(text) {
    try {
      if (!getSpeak()) return;
      if (!('speechSynthesis' in window)) return;
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.02;
      window.speechSynthesis.speak(u);
    } catch (_) { /* best-effort */ }
  }

  // ---------------------------------------------------------------------
  // Connection status dot
  // ---------------------------------------------------------------------

  function setConn(state) {
    connDot.dataset.state = state;
  }

  // ---------------------------------------------------------------------
  // Persistent WebSocket — live activity + task updates, no polling.
  // ---------------------------------------------------------------------

  const WS_PING_MS = 20000;
  const WS_BACKOFF_START_MS = 500;
  const WS_BACKOFF_CAP_MS = 15000;

  let ws = null;
  let wsPingTimer = null;
  let wsReconnectTimer = null;
  let wsAttempts = 0;
  let wsGeneration = 0;
  let haveTaskSnapshot = false;
  let lastTaskSnapshot = [];

  function wsUrl() {
    const token = encodeURIComponent(getToken());
    const base = getBaseUrl();
    let proto;
    let host;
    if (base) {
      try {
        const u = new URL(base);
        proto = u.protocol === 'https:' ? 'wss:' : 'ws:';
        host = u.host;
      } catch (_) {
        proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
        host = location.host;
      }
    } else {
      proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      host = location.host;
    }
    return `${proto}//${host}/ws?token=${token}`;
  }

  function setConnUnlessBusy(state) {
    if (connDot.dataset.state === 'busy') return;
    setConn(state);
  }

  function stopWsHeartbeat() {
    if (wsPingTimer) {
      clearInterval(wsPingTimer);
      wsPingTimer = null;
    }
  }

  function startWsHeartbeat(socket) {
    stopWsHeartbeat();
    wsPingTimer = setInterval(() => {
      if (!socket || socket.readyState !== WebSocket.OPEN) return;
      try { socket.send(JSON.stringify({ type: 'ping' })); } catch (_) { /* drop */ }
    }, WS_PING_MS);
  }

  function applyTaskSnapshot(tasks) {
    lastTaskSnapshot = (Array.isArray(tasks) ? tasks : []).map((t) => ({
      ...t,
      id: normalizeTaskId(t.id),
    }));
    haveTaskSnapshot = true;
    lastTaskSnapshot.forEach((t) => {
      const id = t.id;
      let el = findMessageForTask(id);
      // Same fallback for a task that's ALREADY terminal by the time this
      // snapshot arrives (e.g. reconnecting well after it finished, or it
      // never got a chip established before a disconnect) — without this,
      // a finished task with nowhere to land was silently dropped, leaving
      // the chat bubble stuck on the manager's original "started" ack
      // forever even though the real result was sitting right here.
      if (!el) {
        const cid = t.conversation_id ? String(t.conversation_id) : '';
        if (cid && cid === String(currentConversationId || '')) {
          el = lastBackgroundAckMessage();
        }
      }
      if (!el || !el._thoughts) return;
      el._thoughts.taskIds.add(id);
      upsertTaskChip(el, id);
      if (!TERMINAL_TASK.has(t.status)) watchChatTask(el, id);
      else stopChatTaskWatch(id);
      fillTaskOntoChat(el, t);
    });
    // The Live tab is purely ephemeral (WS `activity` lines, never persisted
    // server-side) — a mobile cold reload (iOS Safari discarding the page
    // while backgrounded is common) wipes it to blank with nothing to
    // recover from, even while a task is still genuinely running. Seed it
    // from the snapshot so reopening the app shows real current state
    // instead of an empty pane that looks broken.
    if (!liveLineCount) {
      const active = lastTaskSnapshot.filter((t) => !TERMINAL_TASK.has(t.status));
      if (active.length) {
        addActivityLine(`— reconnected — ${active.length} task(s) still running —`);
        active.forEach((t) => {
          if (t.current_step) addActivityLine(`[${t.id}] ${t.current_step}`, { taskId: t.id });
        });
      }
    }
    if (activityDrawer.classList.contains('open') && getActiveTab() === 'tasks') {
      renderTaskList(lastTaskSnapshot);
    }
  }

  function patchTaskSnapshot(event) {
    const taskId = normalizeTaskId(event.task_id);
    if (!taskId) return;
    const status = (event.status === 'started' || event.status === 'slow' || event.status === 'reviewing' || event.status === 'tool_failed')
      ? 'running'
      : event.status;
    const idx = lastTaskSnapshot.findIndex((t) => normalizeTaskId(t.id) === taskId);
    const prev = idx >= 0 ? lastTaskSnapshot[idx] : {};
    const next = {
      ...prev,
      id: taskId,
      title: event.title || prev.title || taskId,
      status: status || prev.status,
      result: event.result !== undefined ? event.result : prev.result,
      error: event.error !== undefined ? event.error : prev.error,
      current_step: event.current_step || prev.current_step,
      conversation_id: event.conversation_id || prev.conversation_id,
    };
    if (idx >= 0) lastTaskSnapshot[idx] = next;
    else lastTaskSnapshot.push(next);
    haveTaskSnapshot = true;
    return next;
  }

  function syncTasksDrawer(patched) {
    if (!(activityDrawer.classList.contains('open') && getActiveTab() === 'tasks')) return;
    const taskId = patched && patched.id;
    const card = taskId && tasksListEl.querySelector(`.task-card[data-task-id="${CSS.escape(taskId)}"]`);
    if (card && patched) {
      fillTaskDetail(card, patched);
    } else {
      renderTaskList(lastTaskSnapshot);
    }
  }

  function applyWsTaskEvent(event) {
    const taskId = normalizeTaskId(event.task_id);
    if (!taskId) return;
    event = { ...event, task_id: taskId };
    const patched = patchTaskSnapshot(event);
    const el = findMessageForTask(taskId) || liveTurnMessage();
    handleTaskEvent(el, event);
    syncTasksDrawer(patched);
  }

  function applyWsTaskLog(event) {
    const taskId = normalizeTaskId(event.task_id);
    const message = event.message || '';
    if (!taskId || !message) return;
    const chatElForTask = findMessageForTask(taskId) || liveTurnMessage();
    if (chatElForTask && chatElForTask._thoughts) {
      chatElForTask._thoughts.live = true;
      const wasExpecting = !!chatElForTask._thoughts.expectingTask;
      appendThoughtStep(chatElForTask, message, taskId);
      if (chatElForTask._thoughts.expectingTask && !wasExpecting) {
        attachLiveTasks(chatElForTask, 'background');
      }
    }
    const entry = expandedTasks.get(taskId);
    const logEl = entry && entry.logEl;
    if (logEl) {
      const empty = !logEl.childElementCount || logEl.textContent === 'No activity yet.' || logEl.textContent === 'Loading…';
      if (empty) logEl.textContent = '';
      const row = document.createElement('div');
      row.className = 'log-line';
      row.textContent = message;
      logEl.appendChild(row);
      logEl.scrollTop = logEl.scrollHeight;
    }
    const card = tasksListEl.querySelector(`.task-card[data-task-id="${CSS.escape(taskId)}"]`);
    if (card) {
      const meta = card.querySelector('.t-meta');
      if (meta) meta.textContent = message.slice(0, 160);
    }
    const idx = lastTaskSnapshot.findIndex((t) => normalizeTaskId(t.id) === taskId);
    if (idx >= 0) lastTaskSnapshot[idx] = { ...lastTaskSnapshot[idx], current_step: message };
  }

  function handleWsMessage(event) {
    const kind = event && event.type;
    if (kind === 'hello') return;
    if (kind === 'ping') {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: 'pong' })); } catch (_) { /* drop */ }
      }
      return;
    }
    if (kind === 'pong') return;
    if (kind === 'snapshot') {
      applyTaskSnapshot(event.tasks || []);
      return;
    }
    if (kind === 'activity') {
      addActivityLine(event.text || '', { taskId: event.task_id || null });
      return;
    }
    if (kind === 'task') {
      applyWsTaskEvent(event);
      return;
    }
    if (kind === 'task_log') {
      applyWsTaskLog(event);
      return;
    }
    if (kind === 'error') {
      addActivityLine(`✗ live feed: ${event.error || 'error'}`);
    }
  }

  function scheduleWsReconnect() {
    if (wsReconnectTimer) return;
    const delay = Math.min(WS_BACKOFF_CAP_MS, WS_BACKOFF_START_MS * (2 ** wsAttempts));
    const jitter = Math.random() * 250;
    wsAttempts += 1;
    wsReconnectTimer = setTimeout(() => {
      wsReconnectTimer = null;
      connectWs();
    }, delay + jitter);
  }

  function disconnectWs() {
    wsGeneration += 1;
    stopWsHeartbeat();
    if (wsReconnectTimer) {
      clearTimeout(wsReconnectTimer);
      wsReconnectTimer = null;
    }
    const socket = ws;
    ws = null;
    wsLive = false;
    if (socket) {
      try { socket.close(); } catch (_) { /* already closed */ }
    }
  }

  function connectWs(opts = {}) {
    if (!getToken()) {
      disconnectWs();
      return;
    }
    if (!opts.force && ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    disconnectWs();
    const gen = wsGeneration;
    let socket;
    try {
      socket = new WebSocket(wsUrl());
    } catch (err) {
      wsLive = false;
      setConnUnlessBusy('error');
      scheduleWsReconnect();
      return;
    }
    ws = socket;
    socket.addEventListener('open', () => {
      if (gen !== wsGeneration || ws !== socket) return;
      wsLive = true;
      wsAttempts = 0;
      startWsHeartbeat(socket);
      setConnUnlessBusy('idle');
    });
    socket.addEventListener('message', (ev) => {
      if (gen !== wsGeneration) return;
      try {
        handleWsMessage(JSON.parse(ev.data));
      } catch (_) { /* ignore a malformed frame */ }
    });
    socket.addEventListener('close', () => {
      if (gen !== wsGeneration) return;
      stopWsHeartbeat();
      wsLive = false;
      if (ws === socket) ws = null;
      setConnUnlessBusy('error');
      scheduleWsReconnect();
    });
    socket.addEventListener('error', () => {
      // close handler does the reconnect; this just marks the drop.
      if (gen !== wsGeneration) return;
      wsLive = false;
    });
  }

  // ---------------------------------------------------------------------
  // Live activity drawer
  // ---------------------------------------------------------------------

  function classifyLine(text) {
    const t = text.toLowerCase();
    if (t.includes('✗') || t.includes('error') || t.includes('failed') || t.includes('refused')) return 'error';
    if (t.includes('⚠') || t.includes('still working') || t.includes('slow')) return 'warn';
    if (t.includes('✓') || / done\b/.test(t) || t.startsWith('✓')) return 'success';
    return 'info';
  }

  function addActivityLine(text, opts = {}) {
    const clean = stripAnsi(text);
    const line = document.createElement('div');
    const level = classifyLine(clean);
    const isSub = /^\s*(↳|\s{2,}↳)/.test(clean) || clean.trim().startsWith('↳');
    line.className = 'log-line' + (level !== 'info' ? ` lvl-${level}` : '') + (isSub ? ' lvl-sub' : '');
    line.textContent = clean;
    activityLive.appendChild(line);
    liveLineCount++;
    // Bound memory/DOM growth on a very chatty long-running task.
    while (activityLive.children.length > 600) activityLive.removeChild(activityLive.firstChild);
    if (activityDrawer.classList.contains('open') && getActiveTab() === 'live') {
      activityLive.scrollTop = activityLive.scrollHeight;
    } else {
      activityBadge.hidden = false;
    }

    // Mirror into the chat message's thoughts panel. Keep attaching after the
    // manager ack so background-worker steps stream inline, not only in the drawer.
    const taskId = normalizeTaskId(opts.taskId);
    let target = taskId ? findMessageForTask(taskId) : null;
    if (!target) {
      target = (activeThoughtsEl && activeThoughtsEl._thoughts && activeThoughtsEl._thoughts.live)
        ? activeThoughtsEl
        : (streamAnchorEl && streamAnchorEl._thoughts ? streamAnchorEl : null);
      if (!target && taskId) target = liveTurnMessage();
    }
    if (!target) target = messageForActivity(taskId);
    if (target) {
      target._thoughts.live = true;
      const wasExpecting = !!target._thoughts.expectingTask;
      appendThoughtStep(target, clean, taskId || null);
      if (target._thoughts.expectingTask && !wasExpecting) {
        attachLiveTasks(target, 'background');
      }
    }

    // Keep an expanded drawer card's live log fresh as activity arrives.
    if (taskId && expandedTasks.has(taskId)) {
      const entry = expandedTasks.get(taskId);
      if (entry && entry.logEl) {
        const row = document.createElement('div');
        row.className = 'log-line' + (isSub ? ' lvl-sub' : '');
        row.textContent = clean;
        entry.logEl.appendChild(row);
        entry.logEl.scrollTop = entry.logEl.scrollHeight;
      }
    }
  }

  function getActiveTab() {
    return document.querySelector('.tab-btn.active')?.dataset.tab || 'live';
  }

  function setActiveTab(tab) {
    document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    activityLive.hidden = tab !== 'live';
    activityTasksPane.hidden = tab !== 'tasks';
    if (tab === 'tasks') {
      if (haveTaskSnapshot) renderTaskList(lastTaskSnapshot);
      else refreshTasks();
    }
  }

  document.querySelectorAll('.tab-btn').forEach((b) => {
    b.addEventListener('click', () => setActiveTab(b.dataset.tab));
  });

  activityClearBtn.addEventListener('click', () => {
    activityLive.innerHTML = '';
    liveLineCount = 0;
  });

  function stopTaskPoll(taskId) {
    expandedTasks.delete(taskId);
  }

  function stopAllTaskPolls() {
    expandedTasks.clear();
  }

  function formatElapsed(sec) {
    if (sec == null) return '';
    const s = Math.round(Number(sec));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    return r ? `${m}m ${r}s` : `${m}m`;
  }

  function renderTaskActivityLog(container, recent) {
    container.innerHTML = '';
    if (!recent || !recent.length) {
      container.textContent = 'No activity yet.';
      return;
    }
    recent.forEach((a) => {
      const row = document.createElement('div');
      row.className = 'log-line';
      const ago = a.seconds_ago != null ? `${a.seconds_ago}s ago` : '';
      row.textContent = ago ? `[${ago}] ${a.message}` : (a.message || '');
      container.appendChild(row);
    });
    container.scrollTop = container.scrollHeight;
  }

  function fillTaskDetail(card, task) {
    const statusCls = TASK_STATUS_CLASS[task.status] || 'queued';
    const statusEl = card.querySelector('.task-status');
    if (statusEl) {
      statusEl.className = `task-status ${statusCls}`;
      statusEl.textContent = task.status;
    }
    const meta = card.querySelector('.t-meta');
    if (meta) {
      const bits = [];
      if (task.elapsed_seconds != null) bits.push(formatElapsed(task.elapsed_seconds));
      if (task.current_step) bits.push(task.current_step);
      else if (task.result) bits.push(String(task.result).slice(0, 120));
      else if (task.error) bits.push(String(task.error).slice(0, 120));
      meta.textContent = bits.join(' · ') || '—';
    }

    const logEl = card.querySelector('.task-live-log');
    if (logEl && Array.isArray(task.recent_activity)) renderTaskActivityLog(logEl, task.recent_activity);

    const outEl = card.querySelector('.task-output');
    if (outEl) {
      const out = task.result || task.error || '';
      outEl.textContent = out || (TERMINAL_TASK.has(task.status) ? '(no output)' : 'Still running…');
    }

    const cancelBtn = card.querySelector('.task-cancel-btn');
    if (cancelBtn) {
      cancelBtn.hidden = TERMINAL_TASK.has(task.status);
    }

    // Reflect status onto any chat chip that references this task, and if
    // the task finished, upgrade the chat bubble to the real result.
    document.querySelectorAll(`.task-chip[data-task-id="${CSS.escape(task.id)}"]`).forEach((chip) => {
      const msg = chip.closest('.msg');
      updateTaskChipStatus(msg, task.id, task.status);
      fillTaskOntoChat(msg, task);
    });
  }

  // A transient failure (network blip, or the server briefly too busy to
  // answer) must NOT nuke a task card's already-shown log/output. Only a
  // genuinely non-transient outcome (the task doesn't exist, or auth has
  // gone bad) is worth treating as terminal — WebSocket updates recover
  // everything else once the connection is back.
  const _NON_TRANSIENT_STATUS = new Set([401, 403, 404]);

  async function fetchAndFillTask(card, taskId) {
    try {
      const task = await api(`/tasks/${encodeURIComponent(taskId)}`);
      fillTaskDetail(card, task);
      return task;
    } catch (err) {
      if (err && _NON_TRANSIENT_STATUS.has(err.status)) {
        const logEl = card.querySelector('.task-live-log');
        if (logEl) logEl.textContent = `Couldn't load: ${err.message}`;
        stopTaskPoll(taskId);
        return null;
      }
      const meta = card.querySelector('.t-meta');
      if (meta) meta.textContent = 'Reconnecting…';
      return null;
    }
  }

  function startTaskPoll(card, taskId) {
    const logEl = card.querySelector('.task-live-log');
    expandedTasks.set(taskId, { cardEl: card, logEl });
  }

  function buildTaskCard(t, { expand = false } = {}) {
    const card = document.createElement('div');
    card.className = 'task-card';
    card.dataset.taskId = t.id;
    const statusCls = TASK_STATUS_CLASS[t.status] || 'queued';
    const preview = t.current_step || t.result || t.error || '';
    card.innerHTML = `
      <button type="button" class="task-card-head" aria-expanded="false">
        <div class="t-title">
          <span class="t-title-text">${escapeHtml(t.title || t.id)}</span>
          <span class="task-status ${statusCls}">${escapeHtml(t.status)}</span>
          <span class="t-chevron" aria-hidden="true">▾</span>
        </div>
        <div class="t-meta">${escapeHtml(String(preview).slice(0, 160))}</div>
      </button>
      <div class="task-detail">
        <div class="task-detail-section">
          <div class="task-detail-label">Live activity</div>
          <div class="task-detail-body task-live-log">Loading…</div>
        </div>
        <div class="task-detail-section">
          <div class="task-detail-label">Output</div>
          <div class="task-detail-body task-output">—</div>
        </div>
        <div class="task-detail-actions">
          <button type="button" class="pill-btn task-cancel-btn" ${TERMINAL_TASK.has(t.status) ? 'hidden' : ''}>Cancel</button>
          <button type="button" class="text-btn task-refresh-one">Refresh</button>
        </div>
      </div>
    `;

    const head = card.querySelector('.task-card-head');
    head.addEventListener('click', () => {
      const open = !card.classList.contains('expanded');
      if (open) expandTaskCard(card, t.id);
      else collapseTaskCard(card, t.id);
    });

    card.querySelector('.task-refresh-one').addEventListener('click', (e) => {
      e.stopPropagation();
      fetchAndFillTask(card, t.id);
    });

    card.querySelector('.task-cancel-btn').addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await api(`/tasks/${encodeURIComponent(t.id)}/cancel`, { method: 'POST' });
        await fetchAndFillTask(card, t.id);
      } catch (err) {
        addActivityLine(`✗ cancel failed: ${err.message}`);
      }
    });

    if (expand) expandTaskCard(card, t.id);
    return card;
  }

  function expandTaskCard(card, taskId) {
    card.classList.add('expanded');
    card.querySelector('.task-card-head').setAttribute('aria-expanded', 'true');
    fetchAndFillTask(card, taskId).then((task) => {
      if (task && !TERMINAL_TASK.has(task.status)) startTaskPoll(card, taskId);
    });
  }

  function collapseTaskCard(card, taskId) {
    card.classList.remove('expanded');
    card.querySelector('.task-card-head').setAttribute('aria-expanded', 'false');
    stopTaskPoll(taskId);
  }

  async function expandTaskInDrawer(taskId) {
    // Prefer an existing card; otherwise refresh the list then expand.
    let card = tasksListEl.querySelector(`.task-card[data-task-id="${CSS.escape(taskId)}"]`);
    if (!card) {
      await refreshTasks({ preferExpandId: taskId });
      card = tasksListEl.querySelector(`.task-card[data-task-id="${CSS.escape(taskId)}"]`);
    }
    if (card && !card.classList.contains('expanded')) expandTaskCard(card, taskId);
    if (card) card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  function renderTaskList(tasks, { preferExpandId = null } = {}) {
    const wasExpanded = new Set(
      [...tasksListEl.querySelectorAll('.task-card.expanded')].map((c) => c.dataset.taskId)
    );
    if (preferExpandId) wasExpanded.add(preferExpandId);
    const previouslyExpanded = [...expandedTasks.keys()];
    stopAllTaskPolls();
    previouslyExpanded.forEach((id) => wasExpanded.add(id));
    if (!tasks.length) {
      tasksListEl.innerHTML = '<div class="log-empty">No background tasks.</div>';
      return;
    }
    tasksListEl.innerHTML = '';
    tasks.slice().reverse().forEach((t) => {
      const expand = wasExpanded.has(t.id);
      tasksListEl.appendChild(buildTaskCard(t, { expand }));
    });
  }

  async function refreshTasks(opts = {}) {
    const hadCards = !!tasksListEl.querySelector('.task-card');
    if (!hadCards) tasksListEl.innerHTML = '<div class="log-empty">Loading…</div>';

    // Fetch BEFORE tearing anything down — a transient failure must leave
    // whatever's already on screen untouched rather than wiping the list
    // out from under the user with no way back short of a manual retry.
    let data;
    try {
      data = await apiRetry('/tasks');
    } catch (err) {
      if (hadCards) {
        addActivityLine(`⚠ couldn't refresh tasks: ${err.message}`);
      } else {
        tasksListEl.innerHTML = `<div class="log-empty">${escapeHtml(err.message)} — <button type="button" class="text-btn tasks-retry">retry</button></div>`;
        const retryBtn = tasksListEl.querySelector('.tasks-retry');
        if (retryBtn) retryBtn.addEventListener('click', () => refreshTasks(opts));
      }
      return;
    }

    lastTaskSnapshot = data.tasks || [];
    haveTaskSnapshot = true;
    renderTaskList(lastTaskSnapshot, opts);
  }

  tasksRefreshBtn.addEventListener('click', () => refreshTasks());

  // ---------------------------------------------------------------------
  // Drawers open/close
  // ---------------------------------------------------------------------

  function isDesktopLayout() {
    return window.matchMedia('(min-width: 768px)').matches;
  }

  function syncDesktopConvoA11y() {
    // On desktop the sidebar is always visible — keep aria in sync so
    // assistive tech doesn't treat it as a closed overlay.
    if (isDesktopLayout()) {
      convoDrawer.setAttribute('aria-hidden', 'false');
      convoToggle.setAttribute('aria-expanded', 'true');
    }
  }

  function openConvoDrawer() {
    convoDrawer.classList.add('open');
    convoDrawer.setAttribute('aria-hidden', 'false');
    convoToggle.setAttribute('aria-expanded', 'true');
    if (!isDesktopLayout()) showScrim();
  }
  function closeConvoDrawer() {
    // Desktop sidebar is persistent — closing it would just hide content
    // that's still on screen via CSS. No-op the dismiss path there.
    if (isDesktopLayout()) return;
    convoDrawer.classList.remove('open');
    convoDrawer.setAttribute('aria-hidden', 'true');
    convoToggle.setAttribute('aria-expanded', 'false');
    // Don't hide the scrim if the activity drawer still needs it.
    if (!activityDrawer.classList.contains('open')) hideScrim();
  }
  function openActivityDrawer() {
    activityDrawer.classList.add('open');
    activityDrawer.style.transform = '';
    activityDrawer.classList.remove('dragging');
    activityDrawer.setAttribute('aria-hidden', 'false');
    activityToggle.setAttribute('aria-expanded', 'true');
    activityBadge.hidden = true;
    showScrim();
    if (getActiveTab() === 'live') activityLive.scrollTop = activityLive.scrollHeight;
  }
  function closeActivityDrawer() {
    activityDrawer.classList.remove('open');
    activityDrawer.style.transform = '';
    activityDrawer.classList.remove('dragging');
    activityDrawer.setAttribute('aria-hidden', 'true');
    activityToggle.setAttribute('aria-expanded', 'false');
    if (!convoDrawer.classList.contains('open') || isDesktopLayout()) hideScrim();
  }
  function showScrim() { scrim.hidden = false; requestAnimationFrame(() => scrim.classList.add('show')); }
  function hideScrim() {
    scrim.classList.remove('show');
    setTimeout(() => {
      if (!scrim.classList.contains('show')) scrim.hidden = true;
    }, 200);
  }

  convoToggle.addEventListener('click', () => {
    convoDrawer.classList.contains('open') ? closeConvoDrawer() : (closeActivityDrawer(), openConvoDrawer());
  });
  activityToggle.addEventListener('click', () => {
    activityDrawer.classList.contains('open') ? closeActivityDrawer() : (closeConvoDrawer(), openActivityDrawer());
  });
  activityCloseBtn.addEventListener('click', closeActivityDrawer);
  // Only dismiss when the tap lands ON the scrim itself — never when a
  // drawer (or anything else) somehow sits under the same hit target.
  scrim.addEventListener('click', (e) => {
    if (e.target !== scrim) return;
    closeConvoDrawer();
    closeActivityDrawer();
  });
  // Belt-and-suspenders: clicks inside either panel must never bubble to
  // a parent that might dismiss (and never reach the scrim via capture).
  function stopDrawerBubble(e) { e.stopPropagation(); }
  convoDrawer.addEventListener('click', stopDrawerBubble);
  activityDrawer.addEventListener('click', stopDrawerBubble);
  convoDrawer.addEventListener('pointerdown', stopDrawerBubble);
  activityDrawer.addEventListener('pointerdown', stopDrawerBubble);

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (settingsDialog.open) return; // settings dialog owns Escape via <dialog>
    if (activityDrawer.classList.contains('open')) {
      e.preventDefault();
      closeActivityDrawer();
      return;
    }
    if (convoDrawer.classList.contains('open') && !isDesktopLayout()) {
      e.preventDefault();
      closeConvoDrawer();
    }
  });

  // Swipe/drag the handle downward to dismiss the activity drawer (mobile
  // bottom-sheet only — desktop uses a right-edge side panel + close button).
  (function setupActivitySwipe() {
    const DISMISS_PX = 80;
    let startY = 0;
    let lastY = 0;
    let startT = 0;
    let dragging = false;
    let pointerId = null;

    function onPointerDown(e) {
      if (isDesktopLayout()) return;
      if (!activityDrawer.classList.contains('open')) return;
      // Only start a drag from the handle chrome — not from tab/clear/close buttons.
      if (e.target.closest('button')) return;
      dragging = true;
      pointerId = e.pointerId;
      startY = lastY = e.clientY;
      startT = performance.now();
      activityDrawer.classList.add('dragging');
      try { activityHandle.setPointerCapture(e.pointerId); } catch (_) { /* older browsers */ }
      e.preventDefault();
    }

    function onPointerMove(e) {
      if (!dragging || e.pointerId !== pointerId) return;
      const dy = Math.max(0, e.clientY - startY);
      lastY = e.clientY;
      activityDrawer.style.transform = `translateY(${dy}px)`;
    }

    function endDrag(e) {
      if (!dragging || (e && e.pointerId !== pointerId)) return;
      dragging = false;
      pointerId = null;
      const dy = Math.max(0, lastY - startY);
      const elapsed = Math.max(1, performance.now() - startT);
      const velocity = dy / elapsed; // px/ms
      const shouldDismiss = dy >= DISMISS_PX || (dy > 24 && velocity >= 0.45);

      activityDrawer.classList.remove('dragging');
      if (shouldDismiss) {
        // Finish sliding off-screen from the current drag offset, then close.
        const h = activityDrawer.getBoundingClientRect().height || 400;
        activityDrawer.style.transform = `translateY(${Math.max(dy, h)}px)`;
        let done = false;
        const finish = (ev) => {
          if (done) return;
          if (ev && ev.propertyName && ev.propertyName !== 'transform') return;
          done = true;
          activityDrawer.removeEventListener('transitionend', finish);
          closeActivityDrawer();
        };
        activityDrawer.addEventListener('transitionend', finish);
        // Fallback if transitionend doesn't fire (reduced-motion / already done).
        setTimeout(finish, 280);
      } else {
        activityDrawer.style.transform = '';
      }
    }

    activityHandle.addEventListener('pointerdown', onPointerDown);
    activityHandle.addEventListener('pointermove', onPointerMove);
    activityHandle.addEventListener('pointerup', endDrag);
    activityHandle.addEventListener('pointercancel', endDrag);
  })();

  window.matchMedia('(min-width: 768px)').addEventListener('change', syncDesktopConvoA11y);
  syncDesktopConvoA11y();

  // ---------------------------------------------------------------------
  // Conversations
  // ---------------------------------------------------------------------

  const relTime = AanyaPwaUI.relTime;
  const CONVO_PAGE_SIZE = 30;
  const convoPager = {
    offset: 0,
    total: null,
    hasMore: true,
    loading: false,
    seenIds: new Set(), // dedupes appended rows (offset shifts, pre-restart old server)
  };
  let convoListEpoch = 0; // invalidates a stale loadMore landing after a refresh

  function renderConvoRow(r, activeId) {
    // convoItemHTML returns a complete <button class="convo-item">…</button>,
    // so parse it into that button directly. Wrapping it in another button
    // (the old code) nested a <button> inside a <button> — invalid HTML the
    // parser splits apart, leaving the outer wrapper without the .convo-item
    // class, so cards lost width:100% and shrink-wrapped to their title.
    const tpl = document.createElement('template');
    tpl.innerHTML = AanyaPwaUI.convoItemHTML(r, activeId || currentConversationId).trim();
    const btn = tpl.content.firstElementChild;
    btn.addEventListener('click', () => selectConversation(r.id, r.title));
    return btn;
  }

  function updateConvoMoreIndicator() {
    let more = convoList.querySelector('.convo-more');
    if (convoPager.loading) {
      if (!more) {
        more = document.createElement('div');
        more.className = 'convo-more';
        convoList.appendChild(more);
      }
      more.textContent = 'Loading…';
    } else if (more) {
      more.remove();
    }
  }

  function shouldLoadMoreConversations() {
    // ~100px from the bottom of the scrollable list.
    return convoList.scrollHeight - convoList.scrollTop - convoList.clientHeight <= 100;
  }

  async function loadMoreConversations() {
    if (convoPager.loading || !convoPager.hasMore) return;
    const epoch = convoListEpoch;
    convoPager.loading = true;
    updateConvoMoreIndicator();
    try {
      const data = await apiRetry(`/conversations?limit=${CONVO_PAGE_SIZE}&offset=${convoPager.offset}`);
      if (epoch !== convoListEpoch) return; // drawer was refreshed while we fetched
      const rows = data.conversations || [];
      convoPager.total = typeof data.total === 'number' ? data.total : convoPager.total;
      convoPager.offset += rows.length;
      // Never render a row twice: offset pagination can shift when a
      // conversation is created/deleted between pages, and a not-yet
      // restarted server ignores limit/offset entirely and returns the
      // whole list again. If a page yields no NEW rows, stop for good.
      const fresh = rows.filter((r) => !convoPager.seenIds.has(r.id));
      fresh.forEach((r) => {
        convoPager.seenIds.add(r.id);
        convoList.appendChild(renderConvoRow(r, currentConversationId));
      });
      convoPager.hasMore = fresh.length > 0 && (typeof data.has_more === 'boolean' ? data.has_more : rows.length >= CONVO_PAGE_SIZE);
    } catch (err) {
      if (isAuthError(err)) {
        convoPager.hasMore = false;
        openSettingsWithAuthError(err.message || 'Invalid or expired API token.');
        return;
      }
      addActivityLine(`⚠ couldn't load more conversations: ${err.message}`);
    } finally {
      convoPager.loading = false;
      updateConvoMoreIndicator();
    }
  }

  convoList.addEventListener('scroll', () => {
    if (shouldLoadMoreConversations()) loadMoreConversations();
  }, { passive: true });

  async function refreshConversations(selectId) {
    // Reset pagination — this is a fresh load of the drawer.
    convoListEpoch += 1;
    convoPager.offset = 0;
    convoPager.total = null;
    convoPager.hasMore = true;
    convoPager.loading = false;
    convoPager.seenIds = new Set();
    // Don't destroy an already-populated list just because ONE refresh
    // failed — a transient blip shouldn't erase something the user can
    // already see and interact with.
    const hadContent = !!convoList.querySelector('.convo-item');
    if (!hadContent) convoList.innerHTML = '<div class="convo-empty">Loading…</div>';
    try {
      const data = await apiRetry(`/conversations?limit=${CONVO_PAGE_SIZE}&offset=0`);
      const rows = data.conversations || [];
      convoPager.total = typeof data.total === 'number' ? data.total : null;
      convoPager.offset = rows.length;
      convoPager.hasMore = typeof data.has_more === 'boolean' ? data.has_more : rows.length >= CONVO_PAGE_SIZE;
      if (!rows.length) {
        convoList.innerHTML = '<div class="convo-empty">No conversations yet — send a message to start one.</div>';
        return;
      }
      convoList.innerHTML = '';
      rows.forEach((r) => {
        convoPager.seenIds.add(r.id);
        convoList.appendChild(renderConvoRow(r, selectId));
      });
      updateConvoMoreIndicator();
    } catch (err) {
      if (isAuthError(err)) {
        openSettingsWithAuthError(err.message || 'Invalid or expired API token.');
        return;
      }
      if (hadContent) {
        addActivityLine(`⚠ couldn't refresh conversations: ${err.message}`);
        return;
      }
      const retryable = isRetryableApiError(err);
      convoList.innerHTML = `<div class="convo-empty">${escapeHtml(err.message)} —
        ${retryable ? '<button type="button" class="text-btn convo-retry">retry</button>' : ''}
        <button type="button" class="text-btn convo-settings">settings</button>
        <button type="button" class="text-btn convo-fresh">start fresh</button></div>`;
      convoList.querySelector('.convo-retry')?.addEventListener('click', () => refreshConversations(selectId));
      convoList.querySelector('.convo-settings')?.addEventListener('click', openSettings);
      convoList.querySelector('.convo-fresh')?.addEventListener('click', () => {
        resetToFreshConversation('Ask aanya anything, or hold the mic to speak.');
        refreshConversations(null);
      });
    }
  }

  async function selectConversation(id, title) {
    // Switching threads must never carry a previous conversation's live
    // speech into the one being opened.
    if ('speechSynthesis' in window) {
      try { window.speechSynthesis.cancel(); } catch (_) { /* best-effort */ }
    }
    currentConversationId = id;
    localStorage.setItem(LS.lastConversation, id);
    closeConvoDrawer();
    messagesEl.innerHTML = '<div id="empty-state"><p>Loading…</p></div>';
    try {
      const data = await apiRetry(`/conversations/${encodeURIComponent(id)}/messages`);
      const msgs = data.messages || [];
      clearEmptyState();
      if (!msgs.length) {
        messagesEl.innerHTML = '<div id="empty-state"><p>No messages in this conversation yet.</p></div>';
      }
      msgs.forEach((m) => {
        const userText = stripAttachedFileBlocks(m.query || '');
        const userAtts = m.user_attachments || [];
        addUserMessage(
          userText || (userAtts.length ? '' : m.query || ''),
          userAtts,
        );
        const el = addPendingAanyaMessage();
        hydrateAanyaMessage(el, m);
      });
    } catch (err) {
      if (isAuthError(err)) {
        openSettingsWithAuthError(err.message || 'Invalid or expired API token.');
        return;
      }
      if (err && err.status === 404) {
        resetToFreshConversation('This conversation no longer exists — starting fresh.');
        refreshConversations(null);
        return;
      }
      showConversationLoadFailure(err, () => selectConversation(id, title));
    }
    refreshConversations(id);
  }

  convoNewBtn.addEventListener('click', () => {
    currentConversationId = null;
    localStorage.removeItem(LS.lastConversation);
    messagesEl.innerHTML = '<div id="empty-state"><p>Ask aanya anything, or attach files for context.</p></div>';
    closeConvoDrawer();
    refreshConversations(null);
    focusComposer();
  });

  async function ensureConversation(firstMessageText) {
    if (currentConversationId) return currentConversationId;
    try {
      const title = firstMessageText.length > 60 ? firstMessageText.slice(0, 57) + '…' : firstMessageText;
      const data = await api('/conversations', { method: 'POST', body: JSON.stringify({ title }) });
      currentConversationId = data.id;
      localStorage.setItem(LS.lastConversation, currentConversationId);
      refreshConversations(currentConversationId);
      return currentConversationId;
    } catch (err) {
      // Conversation persistence is a nice-to-have, not a blocker — a DB
      // outage must not prevent the user from talking to aanya at all.
      addActivityLine(`⚠ couldn't create a saved conversation (${err.message}) — this message won't be saved to history.`);
      return null;
    }
  }

  // ---------------------------------------------------------------------
  // Sending a message — POST /ask/stream, hand-parsed SSE (EventSource
  // can't send a POST body or an Authorization header, so this reads the
  // response body stream directly).
  // ---------------------------------------------------------------------

  function parseSseBlock(block, onEvent) {
    for (const line of block.split('\n')) {
      if (line.startsWith('data:')) {
        try {
          onEvent(JSON.parse(line.slice(5).trim()));
        } catch (_) { /* ignore a malformed line rather than breaking the stream */ }
      }
    }
  }

  async function sendMessage(text, options = {}) {
    text = (text || '').trim();
    const attachmentItems = options.attachments || stagedAttachments.slice();
    const attachmentMeta = buildMessageAttachmentsMeta(attachmentItems);
    const hasAttachments = attachmentMeta.length > 0;
    if (!text && !hasAttachments) return;
    if (!getToken()) { openSettings('Enter your API token to send messages.'); return; }

    if (attachmentItems.some((a) => a.uploading)) {
      addActivityLine('⚠ wait for attachments to finish uploading.');
      return;
    }
    const failed = attachmentItems.find((a) => a.error);
    if (failed) {
      const name = (failed.file && failed.file.name) || 'a file';
      const why = AanyaPwaUI.humanizeUploadError(failed.error, failed.file);
      addActivityLine(`⚠ ${name} failed to attach: ${why} — remove it before sending.`);
      return;
    }

    const displayText = text || '(attached files)';
    addUserMessage(displayText, attachmentItems);
    if (!options.attachments) clearStagedAttachments();

    const pendingEl = addPendingAanyaMessage();
    activeThoughtsEl = pendingEl;
    streamAnchorEl = pendingEl;
    setBusy(true);
    setConn('busy');

    const conversationId = await ensureConversation(displayText);
    // Declared here (not inside `try`) so the `catch` below can tell a real
    // failure (nothing ever arrived) apart from a drop during the harmless
    // post-answer tail (the answer is already delivered; only the
    // background-task activity feed was still streaming).
    let answered = false;

    try {
      const payload = {
        text: text || displayText,
        conversation_id: conversationId || undefined,
      };
      if (hasAttachments) payload.attachments = attachmentMeta;

      const res = await fetch(apiUrl('/ask/stream'), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: 'Bearer ' + getToken(),
          Accept: 'text/event-stream',
        },
        body: JSON.stringify(payload),
      });

      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { detail = (await res.json()).error || detail; } catch (_) { /* not JSON */ }
        const err = new Error(detail);
        err.status = res.status;
        if (isAuthError(err)) {
          openSettingsWithAuthError(detail);
        }
        throw err;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          parseSseBlock(block, (event) => {
            if (event.type === 'activity') {
              // When the WebSocket is live it already carries these lines —
              // rendering both would duplicate every status line in the drawer.
              if (!wsLive) addActivityLine(event.text || '', { taskId: event.task_id || null });
            } else if (event.type === 'task') {
              // Always apply to the chat bubble — WS may have missed the
              // `started` (streamAnchor already cleared) and applyTaskOutcome
              // is idempotent, so a duplicate `done` will not re-speak.
              handleTaskEvent(pendingEl, event);
            } else if (event.type === 'answer') {
              answered = true;
              const hasTasks = pendingEl._thoughts && (
                pendingEl._thoughts.taskIds.size > 0 || pendingEl._thoughts.expectingTask
              );
              const keep = hasTasks || looksLikeBackgroundAck(event.answer || '');
              resolveAanyaMessage(pendingEl, event.answer || '', {
                speak: true,
                keepLive: keep,
                attachments: event.attachments,
              });
              if (pendingEl._thoughts && keep) {
                pendingEl._thoughts.live = true;
                ensureThoughtsVisible(pendingEl);
                markBackgroundAnchor(pendingEl);
              }
              attachLiveTasks(pendingEl, event.answer || '');
              setBusy(false);
              setConn('idle');
            } else if (event.type === 'error') {
              answered = true;
              resolveAanyaMessageAsError(pendingEl, event.error || 'something went wrong');
              setBusy(false);
              setConn('error');
            } else if (event.type === 'done') {
              if (!shouldKeepStreamAnchor(pendingEl, pendingEl.querySelector('.bubble')?.textContent || '')) {
                if (streamAnchorEl === pendingEl) streamAnchorEl = null;
              }
            }
          });
        }
      }

      if (!answered) {
        resolveAanyaMessageAsError(pendingEl, 'Connection closed before an answer arrived.');
        setBusy(false);
        setConn('error');
      }
      if (!shouldKeepStreamAnchor(pendingEl, pendingEl.querySelector('.bubble')?.textContent || '')) {
        if (streamAnchorEl === pendingEl) streamAnchorEl = null;
      }
    } catch (err) {
      if (!answered) {
        // Nothing was ever delivered — a genuine failure, surface it.
        resolveAanyaMessageAsError(pendingEl, err.message || 'network error');
        setBusy(false);
        setConn('error');
        if (streamAnchorEl === pendingEl) streamAnchorEl = null;
      } else {
        // The real answer already arrived and is showing correctly; this
        // failure only dropped the POST-answer tail (live background-task
        // activity — e.g. a network blip during a long-running task).
        // Clobbering an already-correct answer bubble with an error here is
        // exactly the "Load failed" symptom this is fixing — note it
        // quietly instead and point at the Tasks tab for the real status.
        addActivityLine(`⚠ lost the live task feed (${err.message || 'network error'}) — check the Tasks tab for the latest status.`);
        setConn('idle');
        if (shouldKeepStreamAnchor(pendingEl, pendingEl.querySelector('.bubble')?.textContent || '')) {
          markBackgroundAnchor(pendingEl);
        } else if (streamAnchorEl === pendingEl) {
          streamAnchorEl = null;
        }
      }
    }
  }

  function setBusy(busy) {
    sendBtn.disabled = busy;
    if (micBtn) micBtn.disabled = busy;
    if (attachBtn) attachBtn.disabled = busy;
  }

  composer.addEventListener('submit', (e) => {
    e.preventDefault();
    const text = input.value;
    input.value = '';
    input.style.height = 'auto';
    sendMessage(text);
  });

  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !matchMedia('(pointer: coarse)').matches) {
      e.preventDefault();
      composer.requestSubmit();
    }
  });
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 140) + 'px';
  });
  // Keyboard-open animation takes a beat on iOS; re-sync the tracked height
  // and keep the composer + latest message in view once it settles, rather
  // than leaving the input bar (or dead space beneath it) mispositioned.
  input.addEventListener('focus', () => {
    setTimeout(() => {
      syncViewportHeight();
      scrollChatToEnd();
    }, 250);
  });

  // ---------------------------------------------------------------------
  // Push-to-speak: tap to start recording, tap again to stop + submit.
  // Deliberately push-to-talk, not always-listening — one MediaRecorder
  // session per tap, torn down immediately after, no background mic use.
  // ---------------------------------------------------------------------

  let mediaRecorder = null;
  let mediaChunks = [];
  let mediaStream = null;

  function pickMimeType() {
    const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
    for (const c of candidates) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(c)) return c;
    }
    return '';
  }

  async function startRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      addActivityLine('✗ this browser cannot record audio (no getUserMedia support).');
      return;
    }
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      addActivityLine(`✗ microphone permission denied or unavailable: ${err.message}`);
      return;
    }
    const mimeType = pickMimeType();
    mediaChunks = [];
    try {
      mediaRecorder = mimeType ? new MediaRecorder(mediaStream, { mimeType }) : new MediaRecorder(mediaStream);
    } catch (err) {
      addActivityLine(`✗ couldn't start recording: ${err.message}`);
      stopStreamTracks();
      return;
    }
    mediaRecorder.addEventListener('dataavailable', (e) => {
      if (e.data && e.data.size > 0) mediaChunks.push(e.data);
    });
    mediaRecorder.addEventListener('stop', onRecordingStopped);
    mediaRecorder.start();
    micBtn.setAttribute('aria-pressed', 'true');
  }

  function stopStreamTracks() {
    if (mediaStream) {
      mediaStream.getTracks().forEach((t) => t.stop());
      mediaStream = null;
    }
  }

  function stopRecording() {
    if (mediaRecorder && mediaRecorder.state !== 'inactive') {
      mediaRecorder.stop();
    }
    micBtn.setAttribute('aria-pressed', 'false');
  }

  async function onRecordingStopped() {
    stopStreamTracks();
    const mimeType = mediaRecorder ? mediaRecorder.mimeType : 'audio/webm';
    const blob = new Blob(mediaChunks, { type: mimeType || 'audio/webm' });
    mediaChunks = [];
    if (blob.size < 500) {
      addActivityLine('⚠ recording was too short — nothing sent.');
      return;
    }
    if (!getToken()) { openSettings('Enter your API token to send messages.'); return; }

    addActivityLine('↳ transcribing your recording…');
    const ext = (mimeType || '').includes('mp4') ? 'm4a' : (mimeType || '').includes('ogg') ? 'ogg' : 'webm';
    const form = new FormData();
    form.append('file', blob, `utterance.${ext}`);

    try {
      const res = await fetch(apiUrl('/transcribe'), {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + getToken() },
        body: form,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      const text = (body.text || '').trim();
      if (!text) {
        addActivityLine('⚠ didn\'t catch anything — try again.');
        return;
      }
      sendMessage(text);
    } catch (err) {
      addActivityLine(`✗ transcription failed: ${err.message}`);
    }
  }

  micBtn && micBtn.addEventListener('click', () => {
    if (micBtn.getAttribute('aria-pressed') === 'true') {
      stopRecording();
    } else {
      startRecording();
    }
  });

  // ---------------------------------------------------------------------
  // Settings
  // ---------------------------------------------------------------------

  // Shows when the SERVER process last (re)started — this deploy pipeline
  // restarts the process on every push, so this is a live, verifiable
  // "was my fix actually deployed" signal instead of trusting the shell
  // version alone (which only proves the STATIC files reloaded, not that
  // the server-side process behind them is the new build).
  //
  // Rendered in TWO places: a compact date/time in the topbar (visible at a
  // glance, no interaction) and the full build+timestamp line in Settings.
  async function refreshBuildInfo() {
    if (!settingsBuildInfo && !buildStamp) return;
    try {
      const health = await api('/health');
      const parts = [];
      if (health.commit) parts.push(`build ${health.commit}`);

      let when = null;
      if (health.started_at) {
        const parsed = new Date(health.started_at);
        if (!Number.isNaN(parsed.getTime())) when = parsed;
      }
      if (when) {
        parts.push(`restarted ${when.toLocaleString(undefined, {
          dateStyle: 'medium', timeStyle: 'short',
        })}`);
      }
      if (settingsBuildInfo) settingsBuildInfo.textContent = parts.join(' · ');
      if (buildStamp) {
        buildStamp.textContent = when
          ? when.toLocaleString(undefined, {
              day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
            })
          : '';
        if (when) {
          buildStamp.title = parts.join(' · ') || 'Server build / last restart';
        }
      }
    } catch (_) {
      if (settingsBuildInfo) settingsBuildInfo.textContent = '';
      // Leave any previously-shown topbar stamp alone — a transient /health
      // blip shouldn't blank a stamp that was correct a moment ago.
    }
  }

  // Real measurements from the actual device. The shell height has now been
  // wrong on a real iPhone in ways not reproducible from a desktop browser,
  // so this exists to answer "which number is lying" with evidence instead
  // of another round of theorising. Tap the build line in Settings to show.
  function viewportDiagnostics() {
    const vv = window.visualViewport;
    const probe = document.createElement('div');
    probe.style.cssText =
      'position:fixed;top:0;left:0;width:0;height:100dvh;' +
      'padding-bottom:env(safe-area-inset-bottom);' +
      'padding-top:env(safe-area-inset-top);visibility:hidden;pointer-events:none';
    document.body.appendChild(probe);
    const probeStyle = getComputedStyle(probe);
    const dvh = probe.getBoundingClientRect().height;
    const safeB = probeStyle.paddingBottom;
    const safeT = probeStyle.paddingTop;
    probe.remove();

    const appRect = document.getElementById('app')?.getBoundingClientRect();
    const composerRect = composer?.getBoundingClientRect();
    const standalone =
      window.matchMedia('(display-mode: standalone)').matches ||
      window.navigator.standalone === true;

    const rows = [
      `standalone   ${standalone}`,
      `dpr          ${window.devicePixelRatio}`,
      `screen       ${screen.width}x${screen.height}`,
      `inner        ${window.innerWidth}x${window.innerHeight}`,
      `clientHeight ${document.documentElement.clientHeight}`,
      `100dvh       ${dvh.toFixed(1)}`,
      `safe top/bot ${safeT} / ${safeB}`,
      vv ? `visualVP     ${vv.width.toFixed(1)}x${vv.height.toFixed(1)} @top ${vv.offsetTop.toFixed(1)} scale ${vv.scale}` : 'visualVP     (none)',
      appRect ? `#app         top ${appRect.top.toFixed(1)} h ${appRect.height.toFixed(1)} bottom ${appRect.bottom.toFixed(1)}` : '',
      composerRect ? `#composer    top ${composerRect.top.toFixed(1)} h ${composerRect.height.toFixed(1)} bottom ${composerRect.bottom.toFixed(1)}` : '',
      appRect ? `gap below app ${(window.innerHeight - appRect.bottom).toFixed(1)}` : '',
      `--kb-inset   ${getComputedStyle(document.documentElement).getPropertyValue('--kb-inset').trim()}`,
      `--vv-top     ${getComputedStyle(document.documentElement).getPropertyValue('--vv-top').trim()}`,
      `kb remembered ${localStorage.getItem('aanya_kb_height') || '(none)'}`,
      `shell        v${SHELL_VERSION}`,
    ];
    return rows.filter(Boolean).join('\n');
  }

  settingsBuildInfo?.addEventListener('click', () => {
    if (!viewportDiag) return;
    if (viewportDiag.hidden) {
      viewportDiag.textContent = viewportDiagnostics();
      viewportDiag.hidden = false;
    } else {
      viewportDiag.hidden = true;
    }
  });

  async function openSettings(authMessage) {
    if (settingsAuthHint) {
      if (authMessage) {
        settingsAuthHint.hidden = false;
        settingsAuthHint.textContent = authMessage;
      } else {
        settingsAuthHint.hidden = true;
        settingsAuthHint.textContent = '';
      }
    }
    tokenInput.value = getToken();
    baseUrlInput.value = getBaseUrl();
    speakToggle.checked = getSpeak();
    concurrencyInput.value = String(loadedConcurrencyLimit);
    settingsDialog.showModal();
    // Belt-and-braces for the autofocus attribute on #settings-close: older
    // WebKit focuses the first focusable child regardless, and a focused text
    // field means the keyboard covers the dialog the user just opened.
    const focused = document.activeElement;
    if (focused && (focused.tagName === 'INPUT' || focused.tagName === 'TEXTAREA')) {
      focused.blur();
    }
    if (viewportDiag) viewportDiag.hidden = true;  // collapsed on each open
    refreshBuildInfo();
    if (!getToken()) return;
    try {
      const status = await api('/settings/coding-concurrency');
      const limit = Number(status && status.limit);
      if (Number.isFinite(limit) && limit >= 1) {
        loadedConcurrencyLimit = limit;
        concurrencyInput.value = String(limit);
      }
    } catch (_) {
      // Keep the last known / default value — settings still open for token/URL.
    }
  }

  function openSettingsWithAuthError(message) {
    openSettings(message || 'Your API token was rejected — enter a valid token.');
  }

  settingsToggle.addEventListener('click', () => openSettings());
  settingsClose.addEventListener('click', () => settingsDialog.close());
  settingsSave.addEventListener('click', async () => {
    localStorage.setItem(LS.token, tokenInput.value.trim());
    localStorage.setItem(LS.baseUrl, baseUrlInput.value.trim().replace(/\/+$/, ''));
    const speakNow = speakToggle.checked;
    localStorage.setItem(LS.speak, speakNow ? '1' : '0');
    // Turning the toggle off must stop anything already being read aloud,
    // not just prevent future speech.
    if (!speakNow && 'speechSynthesis' in window) {
      try { window.speechSynthesis.cancel(); } catch (_) { /* best-effort */ }
    }

    const newLimit = parseInt(concurrencyInput.value, 10);
    if (
      getToken() &&
      Number.isFinite(newLimit) &&
      newLimit >= 1 &&
      newLimit !== loadedConcurrencyLimit
    ) {
      try {
        const status = await api('/settings/coding-concurrency', {
          method: 'POST',
          body: JSON.stringify({ limit: newLimit }),
        });
        const applied = Number(status && status.limit);
        if (Number.isFinite(applied) && applied >= 1) {
          loadedConcurrencyLimit = applied;
        } else {
          loadedConcurrencyLimit = newLimit;
        }
      } catch (_) {
        // Token/URL still saved; concurrency stays at the previous server value.
      }
    }

    settingsDialog.close();
    refreshConversations(currentConversationId);
    connectWs({ force: true });
    focusComposer();
  });

  // ---------------------------------------------------------------------
  // Reconnect handling
  //
  // A transient network blip (Wi-Fi/cell handoff, backgrounding the app) is
  // exactly the class of thing that should self-heal, not leave the UI
  // parked in an error state waiting for the user to manually retry
  // something. The browser's own online/offline signal is the cheapest,
  // most reliable trigger for "conditions changed, worth trying again" —
  // no polling needed.
  // ---------------------------------------------------------------------

  window.addEventListener('offline', () => {
    setConn('error');
  });
  window.addEventListener('online', () => {
    connectWs();
    setConnUnlessBusy('idle');
    if (getToken()) {
      refreshConversations(currentConversationId);
      if (activityDrawer.classList.contains('open') && getActiveTab() === 'tasks' && !wsLive) {
        refreshTasks();
      }
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden || !navigator.onLine) return;
    // Re-read the build stamp on return: the server may have redeployed
    // (and therefore restarted) while this tab was backgrounded.
    refreshBuildInfo();
    if (!getToken()) return;
    connectWs();
    refreshConversations(currentConversationId);
    if (activityDrawer.classList.contains('open') && getActiveTab() === 'tasks' && !wsLive) {
      refreshTasks();
    }
  });

  // ---------------------------------------------------------------------
  // Boot + service worker lifecycle
  // ---------------------------------------------------------------------

  // Purge any legacy CacheStorage left by older service workers.
  if ('caches' in window) {
    caches.keys().then((keys) => keys.forEach((k) => caches.delete(k)));
  }

  let swRefreshing = false;
  initMermaid();

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (swRefreshing) return;
      swRefreshing = true;
      window.location.reload();
    });

    window.addEventListener('load', () => {
      navigator.serviceWorker.register(`/pwa/sw.js?v=${SHELL_VERSION}`).then((reg) => {
        reg.addEventListener('updatefound', () => {
          const worker = reg.installing;
          if (!worker) return;
          worker.addEventListener('statechange', () => {
            if (worker.state === 'installed' && navigator.serviceWorker.controller) {
              // skipWaiting() in sw.js activates the new worker; controllerchange reloads.
            }
          });
        });
        // Check for updates when the app comes back to the foreground.
        if (reg.update) reg.update();
      }).catch(() => { /* best-effort */ });
    });

    document.addEventListener('visibilitychange', () => {
      if (document.hidden || !('serviceWorker' in navigator)) return;
      navigator.serviceWorker.getRegistration().then((reg) => {
        if (reg && reg.update) reg.update();
      }).catch(() => { /* best-effort */ });
    });
  }

  async function boot() {
    // /health needs no auth, so the build stamp works even before a token
    // is entered — useful precisely when something looks broken.
    refreshBuildInfo();
    if (!getToken()) {
      openSettings('Enter your API token to connect.');
      connectWs();
      // No focus here: the Settings modal is open on top, and focusing the
      // composer behind it just raises the keyboard over the dialog.
      return;
    }
    if (currentConversationId) {
      await selectConversation(currentConversationId);
    } else {
      refreshConversations(null);
    }
    connectWs();
    focusComposer();
  }

  boot();
})();
}
