'use client';

// Staged-attachment upload pipeline. Ported from client/app.js's
// stageFiles/uploadAttachmentFile/removeStagedAttachment.

import { useCallback, useRef, useState } from 'react';
import { apiUrl, describeErrorBody } from '@/lib/api';
import { getToken } from '@/lib/storage';
import { buildUploadFormData, humanizeUploadError, pinDroppedFile } from '@/lib/upload';
import { isImageAttachment } from '@/lib/format';
import type { StagedAttachment } from '@/lib/types';

export interface UseAttachmentsHandle {
  staged: StagedAttachment[];
  stageFiles: (files: FileList | File[] | null | undefined) => Promise<void>;
  remove: (localId: string) => void;
  clear: () => void;
}

async function uploadAttachmentFile(file: File | Blob) {
  if (!getToken()) throw new Error('API token required');
  const form = buildUploadFormData(file);
  if (typeof form.get === 'function' && !form.get('file')) {
    throw new Error(humanizeUploadError('body.file: Field required', file as File));
  }
  let res: Response;
  try {
    res = await fetch(apiUrl('/upload'), {
      method: 'POST',
      headers: { Authorization: 'Bearer ' + getToken() },
      body: form,
    });
  } catch (err) {
    (err as Error & { isNetworkError?: boolean }).isNetworkError = true;
    throw err;
  }
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(humanizeUploadError(describeErrorBody(body, res.status), file as File));
  }
  return res.json().catch(() => {
    throw new Error('server sent a non-JSON response');
  });
}

export function useAttachments(): UseAttachmentsHandle {
  const [staged, setStaged] = useState<StagedAttachment[]>([]);
  const previewUrlsRef = useRef<Map<string, string>>(new Map());

  const remove = useCallback((localId: string) => {
    const url = previewUrlsRef.current.get(localId);
    if (url) {
      try { URL.revokeObjectURL(url); } catch { /* best-effort */ }
      previewUrlsRef.current.delete(localId);
    }
    setStaged((prev) => prev.filter((a) => a.localId !== localId));
  }, []);

  const clear = useCallback(() => {
    previewUrlsRef.current.forEach((url) => {
      try { URL.revokeObjectURL(url); } catch { /* best-effort */ }
    });
    previewUrlsRef.current.clear();
    setStaged([]);
  }, []);

  const stageFiles = useCallback(async (fileList: FileList | File[] | null | undefined) => {
    const files = [...(fileList || [])]
      .filter((f) => f && f.size > 0)
      .map((f) => pinDroppedFile(f) || f)
      .filter((f): f is File => !!f && f.size > 0);
    if (!files.length) return;

    for (const file of files) {
      const localId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const isImg = isImageAttachment({ content_type: file.type, filename: file.name });
      const isPdf = /\.pdf$/i.test(file.name) || file.type === 'application/pdf';
      const previewUrl = (isImg || isPdf) ? URL.createObjectURL(file) : null;
      if (previewUrl) previewUrlsRef.current.set(localId, previewUrl);

      const item: StagedAttachment = {
        localId,
        file,
        previewUrl,
        meta: null,
        uploading: true,
        error: null,
      };
      setStaged((prev) => [...prev, item]);

      try {
        const meta = await uploadAttachmentFile(file);
        setStaged((prev) => prev.map((a) => (a.localId === localId ? { ...a, meta, uploading: false } : a)));
      } catch (err) {
        const message = humanizeUploadError((err as Error)?.message || 'upload failed', file);
        setStaged((prev) => prev.map((a) => (a.localId === localId ? { ...a, uploading: false, error: message } : a)));
      }
    }
  }, []);

  return { staged, stageFiles, remove, clear };
}
