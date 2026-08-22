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

export function isPdfAttachment(meta: Pick<AttachmentMeta, "content_type" | "filename" | "name"> | null | undefined): boolean {
  const ct = ((meta && meta.content_type) || '').toLowerCase();
  if (ct === 'application/pdf' || ct.includes('pdf')) return true;
  const name = (meta && (meta.filename || meta.name)) || '';
  return /\.pdf$/i.test(name);
}

/** WhatsApp-style 12-hour clock for a message timestamp. */
export function formatMessageTime(isoOrMs: string | number | Date | null | undefined): string {
  if (isoOrMs == null || isoOrMs === '') return '';
  const d = isoOrMs instanceof Date ? isoOrMs : new Date(isoOrMs);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
}

/** Sticky date-pill label: Today / Yesterday / "Aug 22". */
export function formatDatePill(isoOrMs: string | number | Date | null | undefined): string {
  if (isoOrMs == null || isoOrMs === '') return '';
  const d = isoOrMs instanceof Date ? isoOrMs : new Date(isoOrMs);
  if (Number.isNaN(d.getTime())) return '';
  const now = new Date();
  const startOf = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diffDays = Math.round((startOf(now) - startOf(d)) / 86400000);
  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  return d.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: d.getFullYear() !== now.getFullYear() ? 'numeric' : undefined,
  });
}

export function dayKey(isoOrMs: string | number | Date | null | undefined): string {
  if (isoOrMs == null || isoOrMs === '') return '';
  const d = isoOrMs instanceof Date ? isoOrMs : new Date(isoOrMs);
  if (Number.isNaN(d.getTime())) return '';
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}
