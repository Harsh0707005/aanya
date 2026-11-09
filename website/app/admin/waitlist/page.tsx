"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import SiteHeader from "@/components/SiteHeader";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";
import { OS_OPTIONS, type WaitlistEntry, type WaitlistResponse } from "@/lib/waitlist";

type Phase = "checking" | "blocked" | "expired" | "forbidden" | "error" | "ready";
const PAGE = 50;
const OS_LABEL: Record<string, string> = { mac: "Mac", windows: "Windows", linux: "Linux" };

function joined(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" });
}

function StateCard({ title, children, actions }: { title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <main id="main" className="auth-page">
      <div className="wrap auth-wrap">
        <div className="auth-card admin-state">
          <p className="eyebrow">Admin · Waitlist</p>
          <h1>{title}</h1>
          {children ? <div className="auth-lede">{children}</div> : null}
          {actions ? <div className="admin-state-actions">{actions}</div> : null}
        </div>
      </div>
    </main>
  );
}

function csvCell(v: string): string {
  return /[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v;
}

export default function AdminWaitlistPage() {
  const [phase, setPhase] = useState<Phase>("checking");
  const [message, setMessage] = useState("");
  const [data, setData] = useState<WaitlistResponse | null>(null);
  const [offset, setOffset] = useState(0);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const token = useRef<string | null>(null);

  const load = useCallback(async (off: number, q: string) => {
    const t = token.current;
    if (!t) {
      setPhase("blocked");
      return;
    }
    setLoading(true);
    const params = new URLSearchParams({ limit: String(PAGE), offset: String(off) });
    if (q) params.set("search", q);
    const res = await adminRequest<WaitlistResponse>(`/admin/waitlist?${params}`, t);
    setLoading(false);
    if (res.ok) {
      setData(res.data);
      setOffset(off);
      setPhase("ready");
      return;
    }
    if (res.kind === "unauthorized") {
      try {
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);
      } catch {
        /* storage unavailable */
      }
      token.current = null;
      setPhase("expired");
    } else if (res.kind === "forbidden") {
      setPhase("forbidden");
    } else {
      setMessage(res.message);
      setPhase((p) => (p === "ready" ? p : "error"));
    }
  }, []);

  useEffect(() => {
    try {
      token.current = localStorage.getItem(TOKEN_KEY);
    } catch {
      token.current = null;
    }
    void load(0, "");
  }, [load]);

  useEffect(() => {
    if (phase !== "ready") return;
    const id = window.setTimeout(() => {
      if (search.trim() !== query) {
        setQuery(search.trim());
        void load(0, search.trim());
      }
    }, 300);
    return () => window.clearTimeout(id);
  }, [search, query, phase, load]);

  const exportCsv = async () => {
    const t = token.current;
    if (!t) return;
    setExporting(true);
    const rows: WaitlistEntry[] = [];
    for (let off = 0; off < 20000; off += 200) {
      const res = await adminRequest<WaitlistResponse>(`/admin/waitlist?limit=200&offset=${off}`, t);
      if (!res.ok) break;
      rows.push(...res.data.entries);
      if (res.data.entries.length < 200) break;
    }
    setExporting(false);
    const lines = ["name,email,os,joined", ...rows.map((r) =>
      [r.name, r.email, r.os.map((o) => OS_LABEL[o] || o).join(" + "), r.created_at || ""].map(csvCell).join(","))];
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `aanya-waitlist-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  };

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
          <p>{phase === "expired" ? "Your session expired. Log in again with an admin account." : "Log in with an admin account to see the waitlist."}</p>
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
        <StateCard title="Couldn't load the waitlist." actions={<button type="button" className="btn btn-primary" onClick={() => void load(0, query)}>Retry</button>}>
          <p>{message || "Something went wrong. Try again in a moment."}</p>
        </StateCard>
      );
    return <>{header}{card}</>;
  }

  const end = Math.min(offset + data.entries.length, data.total);

  return (
    <>
      {header}
      <main id="main" className="admin-page">
        <div className="wrap">
          <header className="admin-head">
            <div>
              <p className="eyebrow">Admin</p>
              <h1>Waitlist</h1>
              <p className="admin-summary">
                <span>{data.all} {data.all === 1 ? "person" : "people"} waiting</span>
              </p>
            </div>
            <div className="admin-head-actions">
              <a className="btn btn-ghost btn-sm" href="/admin">Users</a>
              <a className="btn btn-ghost btn-sm" href="/admin/whatsapp">WhatsApp</a>
              <a className="btn btn-ghost btn-sm" href="/admin/logs">Logs</a>
              <a className="btn btn-ghost btn-sm" href="/admin/usage">Usage</a>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void exportCsv()} disabled={exporting || data.all === 0}>
                {exporting ? "Exporting…" : "Download CSV"}
              </button>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void load(offset, query)} disabled={loading}>
                Refresh
              </button>
            </div>
          </header>

          <div className="admin-tiles wl-tiles">
            <div className="admin-tile">
              <span className="admin-tile-value">{data.all}</span>
              <span className="admin-tile-label">Total</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{data.last_7_days}</span>
              <span className="admin-tile-label">Last 7 days</span>
            </div>
            {OS_OPTIONS.map((o) => (
              <div className="admin-tile" key={o.id}>
                <span className="admin-tile-value">{data.by_os[o.id] ?? 0}</span>
                <span className="admin-tile-label">{o.label}</span>
                <span className="wl-tile-bar" aria-hidden="true">
                  <i style={{ width: `${data.all ? ((data.by_os[o.id] ?? 0) / data.all) * 100 : 0}%` }} />
                </span>
              </div>
            ))}
          </div>

          <div className="admin-toolbar wl-toolbar">
            <label className="wl-search">
              <span className="visually-hidden">Search by name or email</span>
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search name or email" />
            </label>
          </div>

          {data.entries.length === 0 ? (
            <p className="admin-empty admin-empty--inline">{query ? "Nobody matches that." : "Nobody on the waitlist yet."}</p>
          ) : (
            <ul className={`admin-list${loading ? " is-loading" : ""}`}>
              {data.entries.map((e) => (
                <li key={e.id} className="admin-row wl-row">
                  <div className="admin-row-main">
                    <div className="admin-row-top">
                      <span className="admin-row-email">{e.name}</span>
                      {e.os.map((o) => (
                        <span key={o} className="admin-badge admin-badge--role">{OS_LABEL[o] || o}</span>
                      ))}
                    </div>
                    <a className="admin-row-name" href={`mailto:${e.email}`}>{e.email}</a>
                  </div>
                  <span className="admin-row-meta">
                    {joined(e.created_at)}
                    {e.joins > 1 ? ` · signed up ${e.joins}×` : ""}
                  </span>
                </li>
              ))}
            </ul>
          )}

          {data.total > PAGE ? (
            <div className="admin-pager">
              <span>{offset + 1}–{end} of {data.total}</span>
              <span className="admin-pager-btns">
                <button type="button" className="btn btn-ghost btn-sm" disabled={offset === 0 || loading} onClick={() => void load(Math.max(0, offset - PAGE), query)}>Previous</button>
                <button type="button" className="btn btn-ghost btn-sm" disabled={end >= data.total || loading} onClick={() => void load(offset + PAGE, query)}>Next</button>
              </span>
            </div>
          ) : null}
        </div>
      </main>
    </>
  );
}
