import { fetch as streamFetch } from 'expo/fetch';
import { API_URL, ApiError, authHeaders, type Upload } from './api';

export type StreamEvent =
  | { type: 'reply_start' }
  | { type: 'reply_delta'; text: string }
  | { type: 'answer'; answer: string; attachments?: any[] | null }
  | { type: 'task'; task_id: string; status: string; title?: string; result?: string | null; error?: string | null }
  | { type: 'error'; error: string; kind?: string }
  | { type: 'done' }
  | { type: string; [k: string]: any };

// One turn. The server keeps the stream open after the answer while work it
// started in the background is still going, so the result arrives here too.
export async function askStream(
  body: { text: string; conversation_id: string; attachments?: Upload[]; edit_of?: number },
  onEvent: (e: StreamEvent) => void,
  signal?: AbortSignal,
) {
  let res: Awaited<ReturnType<typeof streamFetch>>;
  try {
    res = await streamFetch(API_URL + '/ask/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream', ...authHeaders() },
      // Tells her the reply will be read on a phone, so it comes back short enough to skim.
      body: JSON.stringify({ ...body, client: 'phone', tz: Intl.DateTimeFormat().resolvedOptions().timeZone }),
      signal,
    });
  } catch {
    throw new ApiError('unreachable', 0);
  }
  if (!res.ok) {
    let detail = '';
    try {
      detail = (await res.json())?.detail ?? '';
    } catch {}
    throw new ApiError(typeof detail === 'string' ? detail : '', res.status);
  }
  const reader = res.body?.getReader();
  if (!reader) throw new ApiError('unreachable', 0);
  const decoder = new TextDecoder();
  let buf = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let cut: number;
    while ((cut = buf.indexOf('\n\n')) >= 0) {
      const frame = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      for (const line of frame.split('\n')) {
        if (!line.startsWith('data:')) continue; // comments are keep-alives
        try {
          onEvent(JSON.parse(line.slice(5).trim()));
        } catch {}
      }
    }
  }
}
