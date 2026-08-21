// Small pure display-formatting helpers ported from client/app.js.

import type { AttachmentMeta } from './types';

export function formatFileSize(bytes: unknown): string {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10 * 1024 ? 1 : 0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(n < 10 * 1024 * 1024 ? 1 : 0)} MB`;
}

export function isImageAttachment(meta: Pick<AttachmentMeta, "content_type" | "filename" | "name"> | null | undefined): boolean {
  const ct = (meta && meta.content_type) || '';
  if (ct.startsWith('image/')) return true;
  const name = (meta && (meta.filename || meta.name)) || '';
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(name);
}
