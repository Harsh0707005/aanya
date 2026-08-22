// CommonJS mirror of src/lib/files.ts (pure parts only — the direct-URL
// helper used by the PWA to render image/PDF attachments after reload).

'use strict';

function fileUrlWithToken(fileId, token) {
  const id = String(fileId == null ? '' : fileId).trim();
  if (!id) return '';
  const t = String(token == null ? '' : token).trim();
  if (!t) return '';
  return '/files/' + encodeURIComponent(id) + '?token=' + encodeURIComponent(t);
}

module.exports = { fileUrlWithToken };
