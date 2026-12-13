"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { TOKEN_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";

type Item = {
  id: number;
  email: string | null;
  name: string | null;
  kind: "problem" | "idea" | "question";
  text: string;
  conversation_id: string | null;
  app: string | null;
  device: string | null;
  status: "new" | "replied" | "closed";
  reply: string | null;
  replied_at: string | null;
  created_at: string | null;
};
type Listing = { items: Item[]; counts: Record<string, number>; total: number };

const FILTERS: { key: string; label: string }[] = [
  { key: "new", label: "New" },
  { key: "replied", label: "Replied" },
  { key: "closed", label: "Closed" },
  { key: "", label: "All" },
];
const KIND: Record<string, string> = { problem: "Problem", idea: "Idea", question: "Question" };

function when(iso: string | null): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
}

/** What people send from Help in the apps: read it, reply by email, close it. */
export default function AdminFeedbackPage() {
  const token = useRef<string | null>(null);
  const [filter, setFilter] = useState("new");
  const [data, setData] = useState<Listing | null>(null);
  const [note, setNote] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (f: string) => {
    const t = token.current;
    if (!t) return;
    const res = await adminRequest<Listing>(`/admin/feedback?limit=100${f ? `&status=${f}` : ""}`, t);
    if (res.ok) {
      setData(res.data);
      setNote("");
    } else setNote(res.message);
  }, []);

  useEffect(() => {
    try {
      token.current = localStorage.getItem(TOKEN_KEY);
    } catch {
      token.current = null;
    }
    void load(filter);
  }, [load, filter]);

  const act = async (path: string, body: unknown) => {
    const t = token.current;
    if (!t) return;
    setBusy(true);
    const res = await adminRequest<{ ok: boolean }>(path, t, "POST", body);
    setBusy(false);
    if (!res.ok) return setNote(res.message);
    setOpen(null);
    setDraft("");
    void load(filter);
  };

  const counts = data?.counts || {};
  return (
    <div className="admin-page">
      <div className="wrap">
        <div className="admin-head">
          <div>
            <h1>Feedback</h1>
            <p className="admin-summary">Problems, ideas and questions people send from Help in the apps. A reply is emailed to them and shown in their app.</p>
          </div>
        </div>

        <div className="admin-toolbar fb-filters" role="tablist" aria-label="Show">
          {FILTERS.map((f) => (
            <button key={f.key || "all"} role="tab" aria-selected={filter === f.key} className={`btn btn-sm ${filter === f.key ? "btn-primary" : "btn-ghost"}`} onClick={() => setFilter(f.key)}>
              {f.label}
              {f.key ? ` ${counts[f.key] ?? 0}` : data ? ` ${data.total}` : ""}
            </button>
          ))}
        </div>

        {note ? <p className="admin-empty admin-empty--inline" role="status">{note}</p> : null}

        {data && !data.items.length ? (
          <p className="admin-empty admin-empty--inline">{filter === "new" ? "Nothing waiting for a reply." : "Nothing here."}</p>
        ) : null}

        {(data?.items || []).map((it) => (
          <article key={it.id} className="admin-row fb-row">
            <div className="admin-row-main">
              <div className="admin-row-top">
                <span className="admin-row-name">{it.name || it.email || "Owner"}</span>
                <span className="admin-badge admin-badge--role">{KIND[it.kind] || it.kind}</span>
                {it.status !== "new" ? <span className="admin-badge">{it.status === "replied" ? "Replied" : "Closed"}</span> : null}
              </div>
              <p className="fb-text">{it.text}</p>
              <p className="admin-row-meta">
                {[it.email, it.app, it.device, when(it.created_at), it.conversation_id ? "chat included" : ""].filter(Boolean).join(" · ")}
              </p>
              {it.reply ? (
                <p className="fb-reply">
                  <strong>You replied{it.replied_at ? `, ${when(it.replied_at)}` : ""}:</strong> {it.reply}
                </p>
              ) : null}
              {open === it.id ? (
                <div className="fb-compose">
                  <label className="visually-hidden" htmlFor={`fb-${it.id}`}>Your reply</label>
                  <textarea id={`fb-${it.id}`} value={draft} onChange={(e) => setDraft(e.target.value)} rows={4} placeholder="Write a reply. It is emailed to them and shown in their app." autoFocus />
                  <div className="fb-actions">
                    <button className="btn btn-primary btn-sm" disabled={busy || !draft.trim()} onClick={() => act(`/admin/feedback/${it.id}/reply`, { text: draft.trim() })}>
                      {busy ? "Sending…" : "Send reply"}
                    </button>
                    <button className="btn btn-ghost btn-sm" onClick={() => { setOpen(null); setDraft(""); }}>Cancel</button>
                  </div>
                </div>
              ) : (
                <div className="fb-actions">
                  <button className="btn btn-ghost btn-sm" onClick={() => { setOpen(it.id); setDraft(""); }}>{it.reply ? "Reply again" : "Reply"}</button>
                  {it.status !== "closed" ? (
                    <button className="btn btn-ghost btn-sm" disabled={busy} onClick={() => act(`/admin/feedback/${it.id}/status`, { status: "closed" })}>Close</button>
                  ) : (
                    <button className="btn btn-ghost btn-sm" disabled={busy} onClick={() => act(`/admin/feedback/${it.id}/status`, { status: "new" })}>Reopen</button>
                  )}
                </div>
              )}
            </div>
          </article>
        ))}
      </div>
    </div>
  );
}
