'use strict';

/**
 * Pure, Electron-free attachment helpers — shared by main.js (the upload
 * IPC handler) and desktop/scripts/test-attachments.js. Kept dependency-free
 * so it's testable with plain node+assert, same convention as lib/profile.js.
 *
 * The staging/icon logic here mirrors what desktop/renderer/app.js does
 * inline (the renderer has no module system under contextIsolation, so it
 * can't require() this file — it duplicates the small pieces it needs,
 * same "deliberate duplication across files" convention this project uses
 * elsewhere, e.g. main.js already duplicates web/src/lib/upload.ts's
 * humanizeUploadError instead of importing TS). This module is the one
 * place that logic is actually unit-tested.
 */

// Mirrors orchestrator/attachments.py's _MAX_UPLOAD_BYTES — kept in sync by
// hand (same convention as this project's other server-mirrored constants).
const UPLOAD_MAX_BYTES = 100 * 1024 * 1024;

// Same accept-style list as web/src/components/Composer.tsx's file input,
// translated to dialog.showOpenDialog's {name, extensions} filter shape
// (no leading dot, no image/* wildcard).
const ATTACH_FILE_EXTENSIONS = [
  'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg',
  'pdf', 'txt', 'md', 'markdown', 'json', 'csv', 'xml', 'yaml', 'yml',
  'py', 'js', 'ts', 'html', 'css', 'doc', 'docx', 'xls', 'xlsx', 'ppt',
  'pptx', 'zip', 'log', 'toml', 'ini', 'cfg', 'env', 'sh', 'rb', 'go',
  'rs', 'java', 'cpp', 'c', 'h', 'php', 'swift', 'kt', 'sql',
];

function formatFileSize(n) {
  const size = Number(n) || 0;
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function looksLikeImageName(name) {
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(String(name || ''));
}
function looksLikePdfName(name) {
  return /\.pdf$/i.test(String(name || ''));
}
function looksLikeArchiveName(name) {
  return /\.(zip|tar|gz|tgz|rar|7z)$/i.test(String(name || ''));
}
function looksLikeCodeName(name) {
  return /\.(py|jsx?|tsx?|java|go|rs|rb|php|c|cpp|h|hpp|cs|swift|kt|scala|sh|bash|zsh|sql|html|css|json|ya?ml|toml|xml)$/i
    .test(String(name || ''));
}
function looksLikeTextName(name) {
  return /\.(txt|md|markdown|csv|log|ini|cfg|env)$/i.test(String(name || ''));
}

/** image | pdf | archive | code | text | generic — drives which icons.js glyph a staged chip shows. */
function attachmentIconKind(name) {
  if (looksLikeImageName(name)) return 'image';
  if (looksLikePdfName(name)) return 'pdf';
  if (looksLikeArchiveName(name)) return 'archive';
  if (looksLikeCodeName(name)) return 'code';
  if (looksLikeTextName(name)) return 'text';
  return 'generic';
}

// A dropped/picked entry is stageable only with real bytes — a directory
// entry is filtered separately by the caller (webkitGetAsEntry().isDirectory
// on the drop side); this only catches the zero-byte-placeholder case,
// mirroring web/src/hooks/useAttachments.ts's `f.size > 0` filter — those
// are silently skipped, never shown as an error chip.
function isStageableSize(size) {
  return Number(size) > 0;
}

function isOversized(size) {
  return Number(size) > UPLOAD_MAX_BYTES;
}

/**
 * Pulls a readable string out of a FastAPI/Pydantic error body — ported
 * from web/src/lib/api.ts's describeErrorBody (TS, not importable from here
 * without a build step, so duplicated deliberately per this project's own
 * "deliberate duplication across files" convention — see CLAUDE.md).
 */
function describeUploadErrorBody(text, status) {
  if (!text) return `HTTP ${status}`;
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    return text.slice(0, 200);
  }
  const d = body && (body.detail !== undefined ? body.detail : body.error);
  if (typeof d === 'string' && d) return d;
  if (Array.isArray(d) && d.length) {
    const first = d[0];
    if (first && typeof first === 'object') {
      const where = Array.isArray(first.loc) ? first.loc.join('.') : '';
      if (first.msg) return where ? `${where}: ${first.msg}` : String(first.msg);
    }
    return JSON.stringify(d).slice(0, 200);
  }
  if (d && typeof d === 'object') return d.msg || d.message || JSON.stringify(d).slice(0, 200);
  return `HTTP ${status}`;
}

/**
 * Never let raw FastAPI/Pydantic validation text ("body.file: Field
 * required") reach the user — ported from web/src/lib/upload.ts's
 * humanizeUploadError (same duplication rationale as above).
 */
function humanizeUploadError(raw, isImg) {
  const s = String(raw || '').trim();
  const fallback = isImg ? 'Image upload failed' : 'File upload failed';
  if (!s) return fallback;
  if (/body\.file|field required|value_error|type_error|validation error/i.test(s)) return fallback;
  if (/^body\b/i.test(s)) return fallback;
  return s.length > 200 ? fallback : s;
}

module.exports = {
  UPLOAD_MAX_BYTES,
  ATTACH_FILE_EXTENSIONS,
  formatFileSize,
  looksLikeImageName,
  looksLikePdfName,
  looksLikeArchiveName,
  looksLikeCodeName,
  looksLikeTextName,
  attachmentIconKind,
  isStageableSize,
  isOversized,
  describeUploadErrorBody,
  humanizeUploadError,
};
