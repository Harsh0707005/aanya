"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import SiteHeader from "@/components/SiteHeader";
import { AUTH_API, TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";

type Phase = "checking" | "blocked" | "expired" | "forbidden" | "error" | "ready";
const PAGE = 50;

type Conversation = {
  phone: string;
  name: string | null;
  email: string | null;
  user_id: string | null;
  origin: string | null;
  linked: boolean;
  message_count: number;
  last_at: string | null;
  last_body: string;
  last_direction: string;
};
type ConversationsResp = { items: Conversation[]; total: number; limit: number; offset: number };

type Message = {
  id: number;
  at: string | null;
  direction: string;
  type: string | null;
  body: string | null;
  status: string | null;
  error: string | null;
  wa_message_id: string | null;
  media_kind: string | null;
  media_filename: string | null;
  media_mime: string | null;
  media_file_id: string | null;
};
type MessagesResp = {
  phone: string;
  contact: { name: string | null; email: string | null; user_id: string | null; origin: string | null; linked: boolean } | null;
  items: Message[];
  total: number;
};

function when(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
}
function prettyPhone(p: string): string {
  return p && !p.startsWith("+") ? `+${p}` : p;
}

function StateCard({ title, children, actions }: { title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <main id="main" className="auth-page">
      <div className="wrap auth-wrap">
        <div className="auth-card admin-state">
          <p className="eyebrow">Admin · WhatsApp</p>
          <h1>{title}</h1>
          {children ? <div className="auth-lede">{children}</div> : null}
          {actions ? <div className="admin-state-actions">{actions}</div> : null}
        </div>
      </div>
    </main>
  );
}

export default function AdminWhatsAppPage() {
  const [phase, setPhase] = useState<Phase>("checking");
  const [message, setMessage] = useState("");
  const [data, setData] = useState<ConversationsResp | null>(null);
  const [offset, setOffset] = useState(0);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [thread, setThread] = useState<MessagesResp | null>(null);
  const [threadLoading, setThreadLoading] = useState(false);
  const token = useRef<string | null>(null);

  const handleAuth = useCallback((kind: string) => {
    if (kind === "unauthorized") {
      try {
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);
      } catch { /* ignore */ }
      token.current = null;
      setPhase("expired");
      return true;
    }
    if (kind === "forbidden") {
      setPhase("forbidden");
      return true;
    }
    return false;
  }, []);

  const load = useCallback(async (off: number, q: string) => {
    const t = token.current;
    if (!t) { setPhase("blocked"); return; }
    setLoading(true);
    const params = new URLSearchParams({ limit: String(PAGE), offset: String(off) });
    if (q) params.set("search", q);
    const res = await adminRequest<ConversationsResp>(`/admin/whatsapp/conversations?${params}`, t);
    setLoading(false);
    if (res.ok) {
      setData(res.data);
      setOffset(off);
      setPhase("ready");
      return;
    }
    if (handleAuth(res.kind)) return;
    setMessage(res.message);
    setPhase((p) => (p === "ready" ? p : "error"));
  }, [handleAuth]);

  const openThread = useCallback(async (phone: string) => {
    const t = token.current;
    if (!t) return;
    setSelected(phone);
    setThread(null);
    setThreadLoading(true);
    const res = await adminRequest<MessagesResp>(
      `/admin/whatsapp/conversations/${encodeURIComponent(phone)}/messages?limit=500`, t);
    setThreadLoading(false);
    if (res.ok) { setThread(res.data); return; }
    if (handleAuth(res.kind)) return;
    setMessage(res.message);
  }, [handleAuth]);

  useEffect(() => {
    try { token.current = localStorage.getItem(TOKEN_KEY); } catch { token.current = null; }
    void load(0, "");
  }, [load]);

  useEffect(() => {
    const id = setTimeout(() => {
      if (search !== query) { setQuery(search); void load(0, search); }
    }, 300);
    return () => clearTimeout(id);
  }, [search, query, load]);

  const mediaUrl = (fileId: string) =>
    `${AUTH_API}/admin/whatsapp/media/${encodeURIComponent(fileId)}?token=${encodeURIComponent(token.current || "")}`;

  const header = (
    <>
      <a className="skip" href="#main">Skip to content</a>
      <SiteHeader />
    </>
  );

  if (phase !== "ready" || !data) {
    let card: ReactNode;
    if (phase === "checking") card = <StateCard title="Checking your access…"><p>One moment.</p></StateCard>;
    else if (phase === "blocked" || phase === "expired")
      card = (
        <StateCard title="Sign in first" actions={<a className="btn btn-primary" href="/login">Log in</a>}>
          <p>{phase === "expired" ? "Your session expired. Log in again with an admin account." : "Log in with an admin account to see WhatsApp conversations."}</p>
        </StateCard>
      );
    else if (phase === "forbidden")
      card = (
        <StateCard title="You're signed in, but this account isn't an admin." actions={<a className="btn btn-ghost" href="/">Back to home</a>}>
          <p>This page is only for aanya admins.</p>
        </StateCard>
      );
    else
      card = (
        <StateCard title="Couldn't load WhatsApp conversations." actions={<button type="button" className="btn btn-primary" onClick={() => void load(0, query)}>Retry</button>}>
          <p>{message || "Something went wrong. Try again in a moment."}</p>
        </StateCard>
      );
    return <>{header}{card}</>;
  }

  const end = Math.min(offset + data.items.length, data.total);

  return (
    <>
      {header}
      <main id="main" className="admin-page">
        <div className="wrap">
          <header className="admin-head">
            <div>
              <p className="eyebrow">Admin</p>
              <h1>WhatsApp</h1>
              <p className="admin-summary"><span>{data.total} {data.total === 1 ? "conversation" : "conversations"}</span></p>
            </div>
            <div className="admin-head-actions">
              <a className="btn btn-ghost btn-sm" href="/admin">Users</a>
              <a className="btn btn-ghost btn-sm" href="/admin/waitlist">Waitlist</a>
              <a className="btn btn-ghost btn-sm" href="/admin/logs">Logs</a>
              <a className="btn btn-ghost btn-sm" href="/admin/usage">Usage</a>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void load(offset, query)} disabled={loading}>Refresh</button>
            </div>
          </header>

          <div className="admin-toolbar">
            <label className="wl-search">
              <span className="visually-hidden">Search by number, name or email</span>
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search by number, name or email" />
            </label>
          </div>

          <div className="wa-admin">
            <div className="wa-admin-list">
              {data.items.length === 0 ? (
                <p className="admin-empty admin-empty--inline">{query ? "No conversations match that." : "No WhatsApp conversations yet."}</p>
              ) : (
                <ul className={`admin-list${loading ? " is-loading" : ""}`}>
                  {data.items.map((c) => (
                    <li key={c.phone}>
                      <button
                        type="button"
                        className={`admin-row wa-row${selected === c.phone ? " is-selected" : ""}`}
                        onClick={() => void openThread(c.phone)}
                      >
                        <div className="admin-row-main">
                          <div className="admin-row-top">
                            <span className="admin-row-email">{c.name || prettyPhone(c.phone)}</span>
                            {c.linked ? <span className="admin-badge admin-badge--role">linked</span> : <span className="admin-badge">guest</span>}
                          </div>
                          <span className="admin-row-name">{c.name ? prettyPhone(c.phone) : (c.email || "")}</span>
                          <span className="wa-preview">{c.last_direction === "out" ? "aanya: " : ""}{c.last_body}</span>
                        </div>
                        <span className="admin-row-meta">
                          {when(c.last_at)}<br />{c.message_count} msg
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {data.total > PAGE ? (
                <div className="admin-pager">
                  <button type="button" className="btn btn-ghost btn-sm" disabled={offset === 0 || loading} onClick={() => void load(Math.max(0, offset - PAGE), query)}>Previous</button>
                  <span>{offset + 1}–{end} of {data.total}</span>
                  <button type="button" className="btn btn-ghost btn-sm" disabled={end >= data.total || loading} onClick={() => void load(offset + PAGE, query)}>Next</button>
                </div>
              ) : null}
            </div>

            <div className="wa-admin-thread">
              {!selected ? (
                <p className="admin-empty admin-empty--inline">Pick a conversation to read it.</p>
              ) : threadLoading ? (
                <p className="admin-empty admin-empty--inline">Loading…</p>
              ) : thread ? (
                <>
                  <div className="wa-thread-head">
                    <strong>{thread.contact?.name || prettyPhone(thread.phone)}</strong>
                    <span>{prettyPhone(thread.phone)}{thread.contact?.email ? ` · ${thread.contact.email}` : ""}{thread.contact?.linked ? " · linked account" : " · guest"}</span>
                  </div>
                  <div className="wa-bubbles">
                    {thread.items.map((m) => {
                      const img = !!m.media_file_id && (m.media_kind === "image" || (m.media_mime || "").startsWith("image/"));
                      const fileLabel = m.media_filename || (m.media_kind ? `${m.media_kind} file` : "file");
                      const hasText = !!(m.body && m.body.trim());
                      return (
                        <div key={m.id} className={`wa-bubble wa-${m.direction === "in" ? "in" : "out"}`}>
                          {m.media_file_id ? (
                            img ? (
                              <a href={mediaUrl(m.media_file_id)} target="_blank" rel="noreferrer">
                                {/* eslint-disable-next-line @next/next/no-img-element */}
                                <img className="wa-media-img" src={mediaUrl(m.media_file_id)} alt={fileLabel} />
                              </a>
                            ) : (
                              <a className="wa-media-file" href={mediaUrl(m.media_file_id)} target="_blank" rel="noreferrer">
                                <span aria-hidden="true">📎</span> {fileLabel}
                              </a>
                            )
                          ) : null}
                          {hasText ? (
                            <div className="wa-bubble-body">{m.body}</div>
                          ) : !m.media_file_id ? (
                            <div className="wa-bubble-body"><em>({m.type})</em></div>
                          ) : null}
                          <div className="wa-bubble-meta">
                            {when(m.at)}
                            {m.direction === "out" && m.status ? ` · ${m.status}` : ""}
                            {m.error ? ` · failed` : ""}
                          </div>
                        </div>
                      );
                    })}
                    {thread.items.length === 0 ? <p className="admin-empty admin-empty--inline">No messages.</p> : null}
                  </div>
                </>
              ) : null}
            </div>
          </div>
        </div>
      </main>
    </>
  );
}
