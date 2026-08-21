// Pure, testable PWA upload/drag-drop helpers. Ported from client/app.js's
// `AanyaPwaUI` (upload-related members) plus the drag/drop file-gathering
// helper used by the composer's drop zone. No DOM globals beyond the Web
// File/Blob/FormData/DataTransfer APIs, which exist in jsdom for tests.

/* eslint-disable @typescript-eslint/no-explicit-any */

export function looksLikeImage(file: { type?: string; name?: string } | null | undefined): boolean {
  const ct = (file && file.type) || '';
  if (ct.startsWith('image/')) return true;
  const name = (file && file.name) || '';
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(name);
}

// POST /upload requires the multipart field to be named exactly `file`
// (orchestrator/pwa.py: `file: UploadFile = File(...)`). Always pass the
// filename as the 3rd FormData.append arg so a Blob without .name still
// arrives as a file part, not a plain form string.
export function buildUploadFormData(file: File | Blob | null | undefined): FormData {
  const form = new FormData();
  if (!file) return form;
  const filename = ((file as File).name && String((file as File).name)) || 'upload';
  form.append('file', file, filename);
  return form;
}

// DataTransfer File objects (esp. from item.getAsFile() — the iOS Safari
// fallback) can stop yielding readable bytes once the drop event's call
// stack finishes. Pinning via slice() while still inside that stack keeps a
// stable Blob/File for the later async upload; an unreadable/empty body is
// what FastAPI reports as "body.file: Field required" (no parsable
// multipart file part).
export function pinDroppedFile(file: File | null | undefined): File | Blob | null {
  if (!file || typeof (file as any).slice !== 'function') return file || null;
  const type = file.type || 'application/octet-stream';
  const name = (file.name && String(file.name)) || 'upload';
  const pinned = file.slice(0, file.size, type);
  if (typeof File === 'function') {
    try {
      return new File([pinned], name, {
        type,
        lastModified: file.lastModified || Date.now(),
      });
    } catch {
      /* older engines — Blob is enough for FormData */
    }
  }
  return pinned;
}

// Never surface raw FastAPI/Pydantic validation text ("body.file: Field
// required", "body: field required") in the chat UI — map those to a short
// human phrase. Other errors stay as their readable message.
export function humanizeUploadError(raw: unknown, file: { type?: string; name?: string } | null | undefined): string {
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

function isFileDrag(e: DragEvent): boolean {
  const types = e.dataTransfer && e.dataTransfer.types;
  if (!types) return false;
  if (typeof (types as any).includes === 'function') return (types as any).includes('Files');
  if (typeof (types as any).contains === 'function') return (types as any).contains('Files'); // older Safari DOMStringList
  return false;
}

// Some browsers (incl. iOS Safari) expose the dropped file only via `items`,
// not `files` — fall back so the drop actually attaches.
export function filesFromDataTransfer(dt: DataTransfer | null | undefined): File[] {
  const out: File[] = [];
  if (!dt) return out;
  if (dt.files && dt.files.length) {
    for (const f of Array.from(dt.files)) out.push(f);
  }
  if (dt.items) {
    for (const item of Array.from(dt.items)) {
      if (item.kind === 'file' && typeof item.getAsFile === 'function') {
        const f = item.getAsFile();
        if (f && !out.some((x) => x.name === f.name && x.size === f.size)) out.push(f);
      }
    }
  }
  return out;
}

export { isFileDrag };
