// CommonJS mirror of src/lib/upload.ts.

'use strict';

function looksLikeImage(file) {
  const ct = (file && file.type) || '';
  if (ct.startsWith('image/')) return true;
  const name = (file && file.name) || '';
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(name);
}

function buildUploadFormData(file) {
  const form = new FormData();
  if (!file) return form;
  const filename = (file.name && String(file.name)) || 'upload';
  form.append('file', file, filename);
  return form;
}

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

function isFileDrag(e) {
  const types = e.dataTransfer && e.dataTransfer.types;
  if (!types) return false;
  if (typeof types.includes === 'function') return types.includes('Files');
  if (typeof types.contains === 'function') return types.contains('Files');
  return false;
}

function filesFromDataTransfer(dt) {
  const out = [];
  if (!dt) return out;
  if (dt.files && dt.files.length) {
    for (const f of dt.files) out.push(f);
  }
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

module.exports = {
  looksLikeImage,
  buildUploadFormData,
  pinDroppedFile,
  humanizeUploadError,
  isFileDrag,
  filesFromDataTransfer,
};
