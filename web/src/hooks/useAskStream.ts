'use client';

// POST /ask/stream, hand-parsed SSE. Ported from client/app.js's
// sendMessage()'s fetch+reader loop — EventSource can't send a POST body or
// an Authorization header, so the response body stream is read directly.

import { useCallback, useRef } from 'react';
import { apiUrl } from '@/lib/api';
import { getToken } from '@/lib/storage';
import type { AttachmentMeta, SseEvent } from '@/lib/types';

export interface AskStreamPayload {
  text: string;
  conversation_id?: string | number;
  attachments?: AttachmentMeta[];
}

export interface AskStreamHandlers {
  onEvent: (event: SseEvent) => void;
  /** Called once the stream ends, with whether an `answer`/`error` event ever arrived. */
  onDone: (answered: boolean) => void;
  /** Called on a genuine failure — either nothing was ever delivered (real
   * failure) or the answer already arrived and only the post-answer tail
   * (background-task activity) was lost (network blip, not fatal). */
  onFailure: (err: Error, answered: boolean) => void;
}

export interface UseAskStreamHandle {
  send: (payload: AskStreamPayload, handlers: AskStreamHandlers) => Promise<void>;
}

function parseSseBlock(block: string, onEvent: (event: SseEvent) => void): void {
  for (const line of block.split('\n')) {
    if (line.startsWith('data:')) {
      try {
        onEvent(JSON.parse(line.slice(5).trim()));
      } catch {
        /* ignore a malformed line rather than breaking the stream */
      }
    }
  }
}

export function useAskStream(): UseAskStreamHandle {
  const abortRef = useRef<AbortController | null>(null);

  const send = useCallback(async (payload: AskStreamPayload, handlers: AskStreamHandlers) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    let answered = false;
    try {
      const res = await fetch(apiUrl('/ask/stream'), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: 'Bearer ' + getToken(),
          Accept: 'text/event-stream',
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const body = await res.json();
          detail = body.error || body.detail || detail;
        } catch { /* not JSON */ }
        const err = new Error(typeof detail === 'string' ? detail : `HTTP ${res.status}`) as Error & { status?: number };
        err.status = res.status;
        throw err;
      }

      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let buf = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx: number;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          parseSseBlock(block, (event) => {
            if (event.type === 'answer' || event.type === 'error') answered = true;
            handlers.onEvent(event);
          });
        }
      }
      handlers.onDone(answered);
    } catch (err) {
      if ((err as Error).name === 'AbortError') return;
      // fetch() itself throws on a network drop (iOS suspend → "Load failed" /
      // "Network request failed") with no HTTP status. Tag it the same way
      // lib/api does so App can treat it as "may still be processing
      // server-side" instead of a permanent error bubble.
      const e = err as Error & { status?: number; isNetworkError?: boolean };
      if (e.status == null) e.isNetworkError = true;
      handlers.onFailure(e, answered);
    }
  }, []);

  return { send };
}
