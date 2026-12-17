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

// The server says something at least every second or two. Silence this long
// means the connection died without telling us (a phone changing networks), and
// without this the chat would wait forever with its send button off.
const QUIET_MS = 40000;
async function readOrGiveUp<T>(reader: { read: () => Promise<T>; cancel: () => Promise<void> }): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([reader.read(), new Promise<never>((_, no) => (timer = setTimeout(() => no(new ApiError('unreachable', 0)), QUIET_MS)))]);
  } catch (e) {
    reader.cancel().catch(() => {});
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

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
    const { done, value } = await readOrGiveUp(reader);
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
