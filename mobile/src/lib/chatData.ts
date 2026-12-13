import { api } from './api';
import type { ConnectRequest } from './apps';

export type Msg = {
  key: string;
  sid?: number; // the saved message this came from
  who: 'you' | 'aanya';
  text: string;
  images?: string[];
  files?: string[]; // names of attached files that are not pictures
  fresh?: boolean; // arrived in this session: gets an entrance
  problem?: boolean;
  connect?: ConnectRequest[]; // apps she asked to have connected in this reply
};

export const PAGE = 30;
const DONE = new Set(['done', 'failed', 'cancelled', 'interrupted']);

export function fileNames(list: any[] | null | undefined) {
  return (list || []).filter((a) => !String(a?.content_type || '').startsWith('image/')).map((a) => String(a?.filename || a?.name || 'file'));
}

export function imageIds(list: any[] | null | undefined) {
  return (list || []).filter((a) => String(a?.content_type || '').startsWith('image/') && a?.id).map((a) => String(a.id));
}

// Is a helper she started for this conversation still going? Asked of the
// server's own list of running work, which is right even when the saved
// conversation has not caught up (the app was closed mid-reply).
// Returns null when the list could not be read, so the caller can tell
// "nothing is running" from "don't know".
export async function stillRunning(conversationId: string): Promise<boolean | null> {
  try {
    const res = await api('/tasks');
    return ((res.tasks || []) as any[]).some((t) => String(t.conversation_id || '') === conversationId && (t.status === 'running' || t.status === 'queued'));
  } catch {
    return null;
  }
}

// Saved messages -> what the chat draws. Pure, so paging and refreshing share it.
export function toMsgs(messages: any[], processing: boolean) {
  const out: Msg[] = [];
  let working = processing; // certain: a reply is being written right now
  let maybe = false; // a saved helper record that was never marked finished
  const recent = Date.now() - 3 * 3600 * 1000;
  for (const m of messages) {
    const sid = typeof m.id === 'number' ? m.id : undefined;
    const q = String(m.query || '').trim();
    const sentFiles = fileNames(m.user_attachments);
    if (q || sentFiles.length || imageIds(m.user_attachments).length) out.push({ key: `q${m.id}`, sid, who: 'you', text: q, images: imageIds(m.user_attachments), files: sentFiles.length ? sentFiles : undefined });
    if (m.pending) {
      working = true;
      continue;
    }
    const a = String(m.response || '').trim();
    if (a) out.push({ key: `a${m.id}`, sid, who: 'aanya', text: a, images: imageIds(m.attachments), connect: Array.isArray(m.connect) && m.connect.length ? m.connect : undefined });
    let o = String(m.outcome || '').trim();
    const failed = /^Task failed/i.test(o) || /interrupted before it finished/i.test(o);
    if (failed) o = "I couldn't finish that one. Tell me if you want me to try again.";
    if (o && o !== a) out.push({ key: `o${m.id}`, sid, who: 'aanya', text: o, problem: failed });
    const open = ((m.tasks || []) as any[]).some((t) => !DONE.has(String(t.status)));
    if (open && !o && new Date(m.created_at || 0).getTime() > recent) maybe = true;
    if (m.interrupted) out.push({ key: `i${m.id}`, sid, who: 'aanya', text: "I didn't get to answer this one. Send it again and I will.", problem: true });
  }
  return { out, working, maybe };
}

export type Page = { msgs: Msg[]; hasOlder: boolean; working: boolean; maybe: boolean };

// The newest page of each chat seen this session. Opening a chat draws from
// here at once and then checks the server quietly, so there is no blank wait.
export const seen = new Map<string, Page>();
const inFlight = new Map<string, Promise<Page>>();

// One request per chat at a time: a tap starts it (prefetch) and the screen
// that opens a moment later joins the same request instead of starting again.
export function fetchPage(id: string, fresh = false): Promise<Page> {
  const running = inFlight.get(id);
  if (running && !fresh) return running;
  const p = api(`/conversations/${id}/messages?include_pending=true&limit=${PAGE}&lean=true`)
    .then((res) => {
      const { out, working, maybe } = toMsgs(res.messages || [], !!res.processing);
      const page = { msgs: out, hasOlder: !!res.has_more, working, maybe };
      seen.set(id, page);
      return page;
    })
    .finally(() => {
      if (inFlight.get(id) === p) inFlight.delete(id);
    });
  inFlight.set(id, p);
  return p;
}

// Start loading a chat the person is about to open (finger down on its row,
// or it is near the top of the list). Failures are left for the screen to report.
export function prefetch(id: string) {
  if (!id || id === 'new' || seen.has(id) || inFlight.has(id)) return;
  fetchPage(id).catch(() => {});
}
