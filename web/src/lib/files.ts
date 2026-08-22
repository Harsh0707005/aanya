// Auth-gated file fetch → blob URL for image/PDF previews and the modal.

import { apiUrl } from './api';
import { getToken } from './storage';

const cache = new Map<string, string>();


// Stable, directly-loadable URL for an attachment render. Images and PDFs
// are drawn inside <img>/<object>/<iframe> elements, which browsers cannot
// attach an Authorization header to — so this reuses the exact ?token=
// pattern the WebSocket already uses (_ws_token in server.py). Pure: the
// token is a parameter so the Node test suite can exercise it without
// storage. A missing id or token returns "" (callers fall back to the
// generic file icon).
export function fileUrlWithToken(fileId: string | number, token?: string): string {
  const id = String(fileId || '').trim();
  if (!id) return '';
  const t = (token !== undefined ? token : getToken()).trim();
  if (!t) return '';
  return `${apiUrl(`/files/${encodeURIComponent(id)}`)}?token=${encodeURIComponent(t)}`;
}

export async function fetchFileBlobUrl(fileId: string | number): Promise<string | null> {
  const id = String(fileId || '').trim();
  if (!id) return null;
  const hit = cache.get(id);
  if (hit) return hit;
  const token = getToken();
  if (!token) return null;
  try {
    const res = await fetch(apiUrl(`/files/${encodeURIComponent(id)}`), {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!res.ok) return null;
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    cache.set(id, url);
    return url;
  } catch {
    return null;
  }
}

export function revokeCachedFileUrl(fileId: string | number): void {
  const id = String(fileId || '').trim();
  const url = cache.get(id);
  if (!url) return;
  try { URL.revokeObjectURL(url); } catch { /* best-effort */ }
  cache.delete(id);
}
