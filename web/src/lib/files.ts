// Auth-gated file fetch → blob URL for image/PDF previews and the modal.

import { apiUrl } from './api';
import { getToken } from './storage';

const cache = new Map<string, string>();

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
