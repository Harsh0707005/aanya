'use strict';

/**
 * Pure, Electron-free logic behind the right-sidebar file viewer: which
 * viewer a file gets, safe-filename / open-externally rules, data-URL and text
 * decoding, and the open-tabs reducer (reuse a tab for the same file, close
 * neighbours, evict the least recently used one past a cap).
 *
 * Loaded two ways from ONE file (no second copy to drift):
 *   - main.js / scripts/test-viewer.js  -> require('./lib/viewer')
 *   - renderer (no module system under contextIsolation) -> a plain <script>
 *     that lands on window.AanyaViewer (see the UMD wrapper).
 */

// Wrapped in a function on purpose: classic <script> tags in the renderer share
// ONE global lexical scope, so top-level `const api` / `const SIDEBAR` here
// would collide with the other lib files (and with app.js). Node's module
// scope hides that; the test loads every script into one shared context.
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AanyaViewer = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  const TEXT_PREVIEW_MAX_BYTES = 2 * 1024 * 1024;
  const TEXT_RENDER_MAX_CHARS = 200000;
  const MAX_TABS = 12;

  // ── type tables ─────────────────────────────────────────────────────────
  // Images <img> can actually paint in Chromium. Anything else image-like
  // (tiff, heic, psd, raw…) is a card, never a broken <img>.
  const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'avif', 'apng']);
  const IMAGE_MIMES = new Set([
    'image/png', 'image/jpeg', 'image/jpg', 'image/gif', 'image/webp', 'image/svg+xml',
    'image/bmp', 'image/x-icon', 'image/vnd.microsoft.icon', 'image/avif', 'image/apng',
  ]);
  const UNSUPPORTED_IMAGE_EXTS = new Set(['tif', 'tiff', 'heic', 'heif', 'psd', 'raw', 'cr2', 'nef', 'dng']);
  const MARKDOWN_EXTS = new Set(['md', 'markdown', 'mdown', 'mkd']);
  const TEXT_EXTS = new Set(['txt', 'text', 'log', 'csv', 'tsv', 'ini', 'cfg', 'conf', 'env', 'properties']);

  // ext -> display language
  const CODE_LANGS = {
    py: 'Python', pyw: 'Python', js: 'JavaScript', mjs: 'JavaScript', cjs: 'JavaScript', jsx: 'JSX',
    ts: 'TypeScript', tsx: 'TSX', json: 'JSON', jsonc: 'JSON', json5: 'JSON5',
    yaml: 'YAML', yml: 'YAML', toml: 'TOML', xml: 'XML', html: 'HTML', htm: 'HTML', xhtml: 'HTML',
    css: 'CSS', scss: 'SCSS', sass: 'Sass', less: 'Less',
    sh: 'Shell', bash: 'Shell', zsh: 'Shell', fish: 'Shell', ps1: 'PowerShell', bat: 'Batch',
    sql: 'SQL', java: 'Java', kt: 'Kotlin', kts: 'Kotlin', go: 'Go', rs: 'Rust', rb: 'Ruby',
    php: 'PHP', c: 'C', h: 'C header', cc: 'C++', cpp: 'C++', cxx: 'C++', hpp: 'C++ header',
    cs: 'C#', swift: 'Swift', m: 'Objective-C', mm: 'Objective-C++', scala: 'Scala', lua: 'Lua',
    r: 'R', pl: 'Perl', pm: 'Perl', dart: 'Dart', vue: 'Vue', svelte: 'Svelte', gradle: 'Gradle',
    tf: 'Terraform', hcl: 'HCL', proto: 'Protobuf', graphql: 'GraphQL', gql: 'GraphQL',
    diff: 'Diff', patch: 'Patch', mk: 'Makefile',
  };
  const CODE_BASENAMES = {
    dockerfile: 'Dockerfile', makefile: 'Makefile', gemfile: 'Ruby', rakefile: 'Ruby',
    '.gitignore': 'Git ignore', '.dockerignore': 'Docker ignore', '.editorconfig': 'EditorConfig',
  };
  const CODE_MIMES = new Set([
    'application/json', 'application/xml', 'application/javascript', 'application/x-javascript',
    'application/x-yaml', 'application/yaml', 'application/x-sh', 'application/x-httpd-php',
    'application/typescript', 'application/sql', 'application/toml',
  ]);

  // Binary document types we know by name — used only for a friendly label.
  const BINARY_LABELS = {
    zip: 'ZIP archive', tar: 'TAR archive', gz: 'GZIP archive', tgz: 'GZIP archive', rar: 'RAR archive',
    '7z': '7-Zip archive', doc: 'Word document', docx: 'Word document', xls: 'Excel spreadsheet',
    xlsx: 'Excel spreadsheet', ppt: 'PowerPoint deck', pptx: 'PowerPoint deck', odt: 'OpenDocument text',
    ods: 'OpenDocument spreadsheet', odp: 'OpenDocument presentation', pages: 'Pages document',
    numbers: 'Numbers spreadsheet', key: 'Keynote deck', rtf: 'Rich text', epub: 'EPUB book',
    mp3: 'MP3 audio', wav: 'WAV audio', m4a: 'AAC audio', flac: 'FLAC audio', ogg: 'Ogg audio',
    mp4: 'MP4 video', mov: 'QuickTime video', webm: 'WebM video', mkv: 'Matroska video',
    dmg: 'Disk image', pkg: 'Installer package', exe: 'Windows program', bin: 'Binary file',
    sqlite: 'SQLite database', db: 'Database', parquet: 'Parquet data',
    tif: 'TIFF image', tiff: 'TIFF image', heic: 'HEIC image', heif: 'HEIF image', psd: 'Photoshop file',
  };

  // Extensions that are safe to hand to the OS default app. An allowlist, not a
  // denylist: opening an attacker-influenced file in whatever the OS maps its
  // type to can run code (scripts, .command, .app, installers, an SVG in a
  // browser…), so anything not clearly a passive document/image is Save-only.
  const OPEN_EXTERNALLY_EXTS = new Set([
    'pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tif', 'tiff', 'heic', 'heif',
    'txt', 'md', 'markdown', 'csv', 'tsv', 'log', 'json',
    'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'rtf', 'odt', 'ods', 'odp', 'pages', 'numbers', 'key',
  ]);

  const IMAGE_MIME_BY_EXT = {
    png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
    svg: 'image/svg+xml', bmp: 'image/bmp', ico: 'image/x-icon', avif: 'image/avif', apng: 'image/apng',
  };

  /** The mime to give an image Blob: the extension wins (as in resolveViewer), then the server's type. */
  function imageMime(filename, contentType) {
    const byExt = IMAGE_MIME_BY_EXT[extOf(filename)];
    if (byExt) return byExt;
    const m = normMime(contentType);
    if (IMAGE_MIMES.has(m)) return m === 'image/jpg' ? 'image/jpeg' : m;
    return 'image/png';
  }

  function extOf(name) {
    const base = baseNameOf(name);
    const i = base.lastIndexOf('.');
    return i > 0 && i < base.length - 1 ? base.slice(i + 1).toLowerCase() : '';
  }
  /**
   * A message-body link to one of THIS server's files (GET /files/:id) ->
   * the file id, else null. Anything on another origin, or any other path, is
   * left for the normal open-in-browser handling.
   */
  function parseFileRef(href, serverUrl) {
    try {
      const u = new URL(String(href || ''), serverUrl || undefined);
      const base = new URL(String(serverUrl || ''));
      if (u.origin !== base.origin) return null;
      const m = /^\/files\/([^/]+)\/?$/.exec(u.pathname);
      return m ? decodeURIComponent(m[1]) : null;
    } catch {
      return null;
    }
  }

  function baseNameOf(name) {
    return String(name || '').split(/[\\/]/).pop().trim();
  }
  function normMime(contentType) {
    return String(contentType || '').split(';')[0].trim().toLowerCase();
  }

  /**
   * Which viewer a file gets.
   * @returns {{kind:'image'|'markdown'|'code'|'text'|'card', label:string,
   *            language:string, iconKind:string, reason?:string}}
   *   kind 'card' means "no inline viewer" (metadata + Save as… / Open).
   *   iconKind is one of image|pdf|archive|code|text|generic (icons.js file* set).
   */
  function resolveViewer({ filename, contentType } = {}) {
    const ext = extOf(filename);
    const base = baseNameOf(filename).toLowerCase();
    const mime = normMime(contentType);

    // 1. Extension first — the server's content-type is a guess from the same
    //    filename, and an extension is more specific than "text/plain".
    // PDFs have no inline viewer: Electron 37's built-in PDF viewer, embedded
    // (<iframe>/<embed>/<object>, any sizing) in this app, only ever laid out
    // 150px of height when measured on the running app, and enabling it needs a
    // CSP amendment. A card with "Open in default app" / "Save as…" beats a
    // viewer that shows the top 150px of a page.
    if (ext === 'pdf' || (!ext && mime === 'application/pdf')) {
      return v('card', 'PDF document', '', 'pdf', 'pdf');
    }
    if (IMAGE_EXTS.has(ext)) return v('image', `${ext === 'jpg' ? 'JPEG' : ext.toUpperCase()} image`, '', 'image');
    if (UNSUPPORTED_IMAGE_EXTS.has(ext)) {
      return v('card', BINARY_LABELS[ext] || `${ext.toUpperCase()} image`, '', 'image', 'unsupported-image');
    }
    if (MARKDOWN_EXTS.has(ext)) return v('markdown', 'Markdown', 'Markdown', 'text');
    if (CODE_LANGS[ext]) return v('code', `${CODE_LANGS[ext]} source`, CODE_LANGS[ext], 'code');
    if (CODE_BASENAMES[base]) return v('code', `${CODE_BASENAMES[base]} file`, CODE_BASENAMES[base], 'code');
    if (TEXT_EXTS.has(ext)) return v('text', ext === 'csv' ? 'CSV table' : ext === 'log' ? 'Log file' : 'Plain text', '', 'text');
    if (BINARY_LABELS[ext]) {
      const archive = /archive/i.test(BINARY_LABELS[ext]);
      return v('card', BINARY_LABELS[ext], '', archive ? 'archive' : 'generic', 'binary');
    }

    // 2. Fall back to the content-type when the name told us nothing.
    if (mime === 'application/pdf') return v('card', 'PDF document', '', 'pdf', 'pdf');
    if (IMAGE_MIMES.has(mime)) return v('image', `${mime.split('/')[1].replace('svg+xml', 'SVG').toUpperCase()} image`, '', 'image');
    if (mime.startsWith('image/')) return v('card', 'Image', '', 'image', 'unsupported-image');
    if (mime === 'text/markdown') return v('markdown', 'Markdown', 'Markdown', 'text');
    if (mime === 'text/html') return v('code', 'HTML source', 'HTML', 'code');
    if (CODE_MIMES.has(mime)) return v('code', 'Source file', '', 'code');
    if (mime.startsWith('text/')) return v('text', 'Plain text', '', 'text');

    const label = ext ? `${ext.toUpperCase()} file` : 'File';
    return v('card', label, '', 'generic', 'binary');
  }

  function v(kind, label, language, iconKind, reason) {
    const out = { kind, label, language, iconKind };
    if (reason) out.reason = reason;
    return out;
  }

  /** True for a kind that is shown by decoding the bytes as text. */
  function isTextKind(kind) {
    return kind === 'text' || kind === 'code' || kind === 'markdown';
  }

  function formatBytes(n) {
    const size = Number(n) || 0;
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  }

  /**
   * A filename that is safe to hand to fs / a save dialog: one path segment,
   * no control characters, never empty, never a dotfile-only or `..`.
   */
  function safeFilename(name, fallback = 'file') {
    let s = baseNameOf(name);
    // eslint-disable-next-line no-control-regex
    s = s.replace(/[\u0000-\u001f\u007f<>:"|?*]/g, '').trim();
    s = s.replace(/^\.+/, '');
    if (!s) s = fallback;
    if (s.length > 180) {
      const ext = extOf(s);
      s = s.slice(0, 160) + (ext ? `.${ext}` : '');
    }
    return s;
  }

  function canOpenExternally(filename) {
    return OPEN_EXTERNALLY_EXTS.has(extOf(filename));
  }

  // ── local-path tabs ─────────────────────────────────────────────────────
  // A tab points either at a SERVER file (keyed by fileId + conversationId) or
  // at a LOCAL absolute path (keyed by pathTabKey). The path key carries a NUL
  // sentinel prefix so it can never collide with a `fileId::conversationId`
  // key — a real server file id is never NUL-bearing.
  const PATH_KEY_PREFIX = 'path\u0000';

  /** The tab key for a local absolute path. */
  function pathTabKey(absPath) {
    return PATH_KEY_PREFIX + String(absPath == null ? '' : absPath);
  }

  /** True when a tab key came from pathTabKey (a local-path tab). */
  function isPathKey(key) {
    return typeof key === 'string' && key.slice(0, PATH_KEY_PREFIX.length) === PATH_KEY_PREFIX;
  }

  /** POSIX (/…), Windows drive (C:\ or C:/) or UNC (\\host) absolute path. */
  function isAbsolutePath(p) {
    const s = String(p == null ? '' : p);
    return /^\//.test(s) || /^[a-zA-Z]:[\\/]/.test(s) || /^\\\\/.test(s);
  }

  // ext -> mime for a LOCAL file whose bytes we read ourselves (the server sends
  // its own content-type; here there is nothing to ask). Only a fallback —
  // resolveViewer decides the viewer from the extension first.
  const MIME_BY_EXT = {
    txt: 'text/plain', text: 'text/plain', log: 'text/plain', csv: 'text/csv',
    tsv: 'text/tab-separated-values', md: 'text/markdown', markdown: 'text/markdown',
    html: 'text/html', htm: 'text/html', css: 'text/css', xml: 'application/xml',
    json: 'application/json', jsonc: 'application/json', yaml: 'application/x-yaml',
    yml: 'application/x-yaml', toml: 'application/toml', ini: 'text/plain',
    cfg: 'text/plain', env: 'text/plain',
    js: 'text/javascript', mjs: 'text/javascript', cjs: 'text/javascript', jsx: 'text/jsx',
    ts: 'text/typescript', tsx: 'text/tsx', py: 'text/x-python', rb: 'text/x-ruby',
    go: 'text/x-go', rs: 'text/x-rust', java: 'text/x-java', c: 'text/x-c', h: 'text/x-c',
    cpp: 'text/x-c++', cc: 'text/x-c++', cs: 'text/x-csharp', php: 'text/x-php',
    swift: 'text/x-swift', kt: 'text/x-kotlin', sh: 'application/x-sh', bash: 'application/x-sh',
    zsh: 'application/x-sh', sql: 'application/sql',
    pdf: 'application/pdf',
    png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif',
    webp: 'image/webp', svg: 'image/svg+xml', bmp: 'image/bmp', ico: 'image/x-icon',
    avif: 'image/avif', apng: 'image/apng', tif: 'image/tiff', tiff: 'image/tiff',
    heic: 'image/heic', heif: 'image/heif',
    zip: 'application/zip', gz: 'application/gzip', tar: 'application/x-tar',
    tgz: 'application/gzip', rar: 'application/vnd.rar', '7z': 'application/x-7z-compressed',
    mp4: 'video/mp4', mov: 'video/quicktime', webm: 'video/webm', mkv: 'video/x-matroska',
    mp3: 'audio/mpeg', wav: 'audio/wav', m4a: 'audio/mp4', flac: 'audio/flac', ogg: 'audio/ogg',
    doc: 'application/msword',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    xls: 'application/vnd.ms-excel',
    xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    ppt: 'application/vnd.ms-powerpoint',
    pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    rtf: 'application/rtf', epub: 'application/epub+zip',
  };

  /** Best-effort mime for a filename — the fallback when there is no server content-type. */
  function mimeForName(name) {
    return MIME_BY_EXT[extOf(name)] || 'application/octet-stream';
  }

  // ── bytes / text ────────────────────────────────────────────────────────
  /** 'data:<mime>[;params];base64,<payload>' -> { mime, base64 } (or null). */
  function parseDataUrl(dataUrl) {
    const m = /^data:([^,;]*)((?:;[^,;]*)*?),(.*)$/s.exec(String(dataUrl || ''));
    if (!m) return null;
    const isB64 = /;base64/i.test(m[2]);
    if (!isB64) return null;
    return { mime: m[1].toLowerCase(), base64: m[3] };
  }

  function base64ToBytes(b64) {
    if (typeof Buffer !== 'undefined') return new Uint8Array(Buffer.from(b64, 'base64'));
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  /**
   * Decode bytes for the text viewers.
   * @returns {{ok:true, text:string, shown:string, truncated:boolean, lines:number}
   *          |{ok:false, reason:'binary'|'too-large'}}
   */
  function decodeTextPreview(bytes) {
    if (!bytes || bytes.length > TEXT_PREVIEW_MAX_BYTES) return { ok: false, reason: 'too-large' };
    const head = Math.min(bytes.length, 4096);
    for (let i = 0; i < head; i++) {
      if (bytes[i] === 0) return { ok: false, reason: 'binary' };
    }
    let text = new TextDecoder('utf-8', { fatal: false }).decode(bytes);
    if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
    if (text.length) {
      let bad = 0;
      for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 0xfffd) bad += 1;
      if (bad / text.length > 0.02) return { ok: false, reason: 'binary' };
    }
    const truncated = text.length > TEXT_RENDER_MAX_CHARS;
    const shown = truncated ? text.slice(0, TEXT_RENDER_MAX_CHARS) : text;
    let lines = 1;
    for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) lines += 1;
    return { ok: true, text, shown, truncated, lines: text.length ? lines : 0 };
  }

  // ── open-tabs reducer ───────────────────────────────────────────────────
  // state: { tabs: Tab[], activeKey: string|null, clock: number }
  // Tab:   { key, fileId, conversationId, filename, size, contentType, exchangeId,
  //          side, createdAt, lastActive, ...anything the caller attaches }
  // Every function is pure: it returns a NEW state and never mutates its input.

  function emptyTabs() {
    return { tabs: [], activeKey: null, clock: 0 };
  }

  function tabKey(fileId, conversationId) {
    return `${String(fileId)}::${String(conversationId == null ? '' : conversationId)}`;
  }

  /**
   * Open (or re-activate) an item. The same file in the same conversation
   * REUSES its tab; past `max` open tabs the least-recently-activated inactive
   * tab is evicted so the strip and the memory held by previews stay bounded.
   * @returns {{state, key, created:boolean, evicted:Tab[]}}
   */
  function insertTab(state, key, item, max) {
    const clock = state.clock + 1;
    const existing = state.tabs.find((t) => t.key === key);
    if (existing) {
      return {
        state: {
          tabs: state.tabs.map((t) => (t.key === key ? { ...t, lastActive: clock } : t)),
          activeKey: key,
          clock,
        },
        key,
        created: false,
        evicted: [],
      };
    }
    let tabs = [...state.tabs, { ...item, key, lastActive: clock }];
    const evicted = [];
    while (tabs.length > max) {
      const victims = tabs.filter((t) => t.key !== key);
      if (!victims.length) break;
      const oldest = victims.reduce((a, b) => (b.lastActive < a.lastActive ? b : a));
      evicted.push(oldest);
      tabs = tabs.filter((t) => t.key !== oldest.key);
    }
    return { state: { tabs, activeKey: key, clock }, key, created: true, evicted };
  }

  /** Open (or re-activate) a SERVER file. Same file + conversation reuses its tab. */
  function openTab(state, item, { max = MAX_TABS } = {}) {
    return insertTab(state, tabKey(item.fileId, item.conversationId), { mode: 'file', ...item }, max);
  }

  /**
   * Open (or re-activate) a LOCAL absolute path through the SAME reducer, keyed by
   * pathTabKey(path): a path tab never collides with a fileId tab, and re-opening
   * the same path focuses the tab already there. `item.path` is required;
   * `item.filename` is the display name; it belongs to no conversation.
   */
  function openPathTab(state, item, { max = MAX_TABS } = {}) {
    return insertTab(state, pathTabKey(item.path), { mode: 'path', conversationId: '', ...item }, max);
  }

  function activateTab(state, key) {
    if (!state.tabs.some((t) => t.key === key)) return state;
    const clock = state.clock + 1;
    return {
      tabs: state.tabs.map((t) => (t.key === key ? { ...t, lastActive: clock } : t)),
      activeKey: key,
      clock,
    };
  }

  /** Close one tab. Closing the active tab activates its right neighbour, else its left. */
  function closeTab(state, key) {
    const i = state.tabs.findIndex((t) => t.key === key);
    if (i === -1) return { state, closed: null };
    const closed = state.tabs[i];
    const tabs = state.tabs.filter((t) => t.key !== key);
    let activeKey = state.activeKey;
    if (state.activeKey === key) {
      const next = tabs[i] || tabs[i - 1] || null;
      activeKey = next ? next.key : null;
    }
    return { state: { ...state, tabs, activeKey }, closed };
  }

  function closeAll(state) {
    return { state: { tabs: [], activeKey: null, clock: state.clock }, closed: state.tabs };
  }

  /** Key of the tab `dir` (+1 / -1) steps from `key`, wrapping. */
  function neighborKey(state, key, dir) {
    const n = state.tabs.length;
    if (!n) return null;
    const i = state.tabs.findIndex((t) => t.key === key);
    const from = i === -1 ? 0 : i;
    return state.tabs[(from + (dir < 0 ? -1 : 1) + n) % n].key;
  }

  /** Drop every tab belonging to a conversation (e.g. it was deleted). */
  function closeForConversation(state, conversationId) {
    // A path tab belongs to no conversation: closing a conversation must never
    // close a file the user opened straight from disk.
    const doomed = state.tabs.filter((t) => t.mode !== 'path' && t.conversationId === conversationId);
    if (!doomed.length) return { state, closed: [] };
    let s = state;
    for (const t of doomed) s = closeTab(s, t.key).state;
    return { state: s, closed: doomed };
  }

  const api = {
    TEXT_PREVIEW_MAX_BYTES,
    TEXT_RENDER_MAX_CHARS,
    MAX_TABS,
    extOf,
    parseFileRef,
    imageMime,
    mimeForName,
    isAbsolutePath,
    pathTabKey,
    isPathKey,
    resolveViewer,
    isTextKind,
    formatBytes,
    safeFilename,
    canOpenExternally,
    parseDataUrl,
    base64ToBytes,
    decodeTextPreview,
    emptyTabs,
    tabKey,
    openTab,
    openPathTab,
    activateTab,
    closeTab,
    closeAll,
    neighborKey,
    closeForConversation,
  };

  return api;
});
