import { api } from './api';
import type { ConnectRequest } from './apps';

// Something attached to a message. `uri` is the copy already on this phone, so
// what you send is on screen at once, before the server has been asked for it.
export type Att = { id: string; name: string; type: string; size?: number; uri?: string };

export type Msg = {
  key: string;
  sid?: number; // the saved message this came from
  who: 'you' | 'aanya';
  text: string;
  atts?: Att[];
  re?: string; // the question this late result answers, when others were asked since
  fresh?: boolean; // arrived in this session: gets an entrance
  problem?: boolean;
  connect?: ConnectRequest[]; // apps she asked to have connected in this reply
};

export const PAGE = 30;
const DONE = new Set(['done', 'failed', 'cancelled', 'interrupted']);

const BY_NAME: [RegExp, string][] = [
  [/\.(png|jpe?g|gif|webp|heic)$/i, 'image/*'],
  [/\.(mp4|mov|m4v|webm)$/i, 'video/mp4'],
];

export function toAtts(list: any[] | null | undefined): Att[] {
  const seenIds = new Set<string>();
  return (list || []).flatMap((a) => {
    const id = String(a?.id || '');
    if (!id || seenIds.has(id)) return [];
    seenIds.add(id);
    const name = String(a?.filename || a?.name || 'file');
    const type = String(a?.content_type || '') || BY_NAME.find(([re]) => re.test(name))?.[1] || 'application/octet-stream';
    return [{ id, name, type, size: Number(a?.size) || undefined, uri: a?.uri }];
  });
}

// Is a helper she started for this conversation still going? Asked of the
// server's own list of running work, which is right even when the saved
// conversation has not caught up (the app was closed mid-reply).
// Returns null when the list could not be read, so the caller can tell
// "nothing is running" from "don't know".
export type Running = { on: boolean; now?: string; found?: string };
export async function stillRunning(conversationId: string): Promise<Running | null> {
  try {
    const res = await api('/tasks');
    const mine = ((res.tasks || []) as any[]).filter((t) => String(t.conversation_id || '') === conversationId && (t.status === 'running' || t.status === 'queued'));
    const t = mine.find((x) => x.now || x.update) || mine[0];
    return { on: mine.length > 0, now: t?.now || undefined, found: t?.update || undefined };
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
  // A helper's result is shown where it came in, after anything said while it
  // was being worked on, not back up beside the question that started it.
  const late: { at: number; msg: Msg }[] = [];
  const bringIn = (before: number) => {
    late.sort((a, b) => a.at - b.at);
    while (late.length && late[0].at <= before) out.push(late.shift()!.msg);
  };
  for (const m of messages) {
    bringIn(new Date(m.created_at || 0).getTime());
    const sid = typeof m.id === 'number' ? m.id : undefined;
    const q = String(m.query || '').trim();
    const sent = toAtts(m.user_attachments);
    if (q || sent.length) out.push({ key: `q${m.id}`, sid, who: 'you', text: q, atts: sent });
    if (m.pending) {
      working = true;
      continue;
    }
    const a = String(m.response || '').trim();
    // What she made belongs with the message that says it is ready.
    const made = toAtts(m.attachments);
    const later = String(m.outcome || '').trim() && String(m.outcome || '').trim() !== a;
    if (a || (made.length && !later)) out.push({ key: `a${m.id}`, sid, who: 'aanya', text: a, atts: later ? [] : made, connect: Array.isArray(m.connect) && m.connect.length ? m.connect : undefined });
    let o = String(m.outcome || '').trim();
    const failed = /^Task failed/i.test(o) || /interrupted before it finished/i.test(o);
    if (failed) o = "I couldn't finish that one. Tell me if you want me to try again.";
    if (o && o !== a) {
      const msg: Msg = { key: `o${m.id}`, sid, who: 'aanya', text: o, problem: failed, atts: made };
      const at = m.outcome_at ? new Date(m.outcome_at).getTime() : 0;
      const askedSince = messages.slice(messages.indexOf(m) + 1).some((x) => String(x.query || '').trim() && (x.pending || new Date(x.created_at || 0).getTime() < at));
      if (at && askedSince) late.push({ at, msg: { ...msg, re: q || undefined } });
      else out.push(msg);
    }
    const open = ((m.tasks || []) as any[]).some((t) => !DONE.has(String(t.status)));
    if (open && !o && new Date(m.created_at || 0).getTime() > recent) maybe = true;
    if (m.interrupted) out.push({ key: `i${m.id}`, sid, who: 'aanya', text: "I didn't get to answer this one. Send it again and I will.", problem: true });
  }
  bringIn(Infinity);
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
