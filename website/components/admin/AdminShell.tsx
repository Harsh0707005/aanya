"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";

/**
 * The frame every admin page lives in: a sidebar, a top bar with the current
 * section's tabs, and the gate that decides whether you may be here at all.
 * Pages render only their own content.
 */

type Item = { href: string; label: string; icon: string; badge?: "pending"; /** every page that counts as this section */ match: string[] };

const ITEMS: Item[] = [
  { href: "/admin", label: "People", icon: "users", badge: "pending", match: ["/admin", "/admin/waitlist", "/admin/whatsapp"] },
  { href: "/admin/usage", label: "Usage and limits", icon: "chart", match: ["/admin/usage"] },
  { href: "/admin/feedback", label: "Feedback", icon: "chat", match: ["/admin/feedback"] },
  { href: "/admin/logs", label: "Logs", icon: "terminal", match: ["/admin/logs"] },
];

/** Pages that are views of the same thing share a row of tabs. */
const TAB_SETS: { match: string[]; tabs: { href: string; label: string }[] }[] = [
  {
    match: ["/admin", "/admin/waitlist", "/admin/whatsapp"],
    tabs: [
      { href: "/admin", label: "Accounts" },
      { href: "/admin/waitlist", label: "Waitlist" },
      { href: "/admin/whatsapp", label: "WhatsApp" },
    ],
  },
];

const ICONS: Record<string, string> = {
  users: "M16 20v-1.5a3.5 3.5 0 0 0-3.5-3.5h-5A3.5 3.5 0 0 0 4 18.5V20M10 12a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7ZM20 20v-1.5a3.5 3.5 0 0 0-2.5-3.35M15.5 5.15a3.5 3.5 0 0 1 0 6.7",
  list: "M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01",
  chat: "M20 12a8 8 0 0 1-11.6 7.1L4 20l1-4.1A8 8 0 1 1 20 12Z",
  chart: "M5 20V10M12 20V4M19 20v-7",
  terminal: "M4 6l5 6-5 6M12 18h8",
  menu: "M4 7h16M4 12h16M4 17h16",
  sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8ZM12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4",
  moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z",
  out: "M9 20H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h4M16 16l4-4-4-4M20 12H9",
  home: "M4 11l8-7 8 7M6 10v9h12v-9",
};

function Icon({ name }: { name: string }) {
  return (
    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={ICONS[name] || ""} />
    </svg>
  );
}

type Gate = "checking" | "blocked" | "expired" | "forbidden" | "error" | "ready";

function norm(path: string | null): string {
  const p = (path || "/admin").replace(/\/+$/, "");
  return p || "/admin";
}

export default function AdminShell({ children }: { children: ReactNode }) {
  const pathname = norm(usePathname());
  const [gate, setGate] = useState<Gate>("checking");
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState<number | null>(null);
  const [open, setOpen] = useState(false);
  const [dark, setDark] = useState(false);
  const token = useRef<string | null>(null);

  const check = useCallback(async () => {
    try {
      token.current = localStorage.getItem(TOKEN_KEY);
    } catch {
      token.current = null;
    }
    if (!token.current) {
      setGate("blocked");
      return;
    }
    // Also gives the number waiting for approval, for the badge.
    const res = await adminRequest<{ total?: number }>("/admin/users?status=pending&limit=1&offset=0", token.current);
    if (res.ok) {
      setPending(typeof res.data.total === "number" ? res.data.total : null);
      setGate("ready");
      return;
    }
    if (res.kind === "unauthorized") {
      try {
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);
      } catch {
        /* storage unavailable */
      }
      setGate("expired");
    } else if (res.kind === "forbidden") {
      setGate("forbidden");
    } else {
      setMessage(res.message);
      setGate((g) => (g === "ready" ? g : "error"));
    }
  }, []);

  useEffect(() => {
    void check();
  }, [check]);

  // The waiting-for-approval number stays fresh while the panel is open.
  useEffect(() => {
    if (gate !== "ready") return;
    const refresh = async () => {
      if (!token.current || document.hidden) return;
      const res = await adminRequest<{ total?: number }>("/admin/users?status=pending&limit=1&offset=0", token.current);
      if (res.ok && typeof res.data.total === "number") setPending(res.data.total);
    };
    const t = window.setInterval(refresh, 60_000);
    const onVis = () => { if (!document.hidden) void refresh(); };
    document.addEventListener("visibilitychange", onVis);
    return () => { window.clearInterval(t); document.removeEventListener("visibilitychange", onVis); };
  }, [gate]);

  useEffect(() => {
    setDark(document.documentElement.getAttribute("data-theme") === "dark");
  }, []);
  useEffect(() => { setOpen(false); }, [pathname]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);

  const toggleTheme = () => {
    const next = dark ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem("aanya-theme", next); } catch { /* storage unavailable */ }
    setDark(!dark);
  };

  const signOut = () => {
    try {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(USER_KEY);
    } catch { /* storage unavailable */ }
    window.location.href = "/login";
  };

  const current = useMemo(() => ITEMS.find((it) => it.match.includes(pathname)) || null, [pathname]);
  const tabSet = TAB_SETS.find((s) => s.match.includes(pathname));

  if (gate !== "ready") {
    const card = {
      checking: { title: "Checking your access…", body: "One moment.", action: null as ReactNode },
      blocked: { title: "Sign in first", body: "Log in with an admin account to use the admin panel.", action: <a className="btn btn-primary" href="/login">Log in</a> },
      expired: { title: "Sign in again", body: "Your session expired. Log in again with an admin account.", action: <a className="btn btn-primary" href="/login">Log in</a> },
      forbidden: { title: "This account isn't an admin", body: "The admin panel is only for aanya admins.", action: <a className="btn btn-ghost" href="/">Back to home</a> },
      error: { title: "Couldn't open the admin panel", body: message || "Something went wrong. Try again in a moment.", action: <button type="button" className="btn btn-primary" onClick={() => { setGate("checking"); void check(); }}>Try again</button> },
    }[gate];
    return (
      <div className="adm-gate">
        <div className="adm-gate-card" role="status">
          <h1>{card.title}</h1>
          <p>{card.body}</p>
          {card.action ? <div className="adm-gate-actions">{card.action}</div> : null}
        </div>
      </div>
    );
  }

  return (
    <div className="adm">
      <a className="skip" href="#main">Skip to content</a>
      {open ? <button type="button" className="adm-scrim" aria-label="Close menu" onClick={() => setOpen(false)} /> : null}
      <aside className={`adm-side${open ? " is-open" : ""}`} aria-label="Admin">
        <Link href="/admin" className="adm-brand">
          <span className="adm-brand-mark" aria-hidden="true" />
          <span className="adm-brand-name">aanya</span>
          <span className="adm-brand-tag">admin</span>
        </Link>
        <nav className="adm-nav">
          {ITEMS.map((it) => {
            const active = it === current;
            return (
              <Link key={it.href} href={it.href} className={`adm-item${active ? " is-active" : ""}`} aria-current={active ? "page" : undefined}>
                <Icon name={it.icon} />
                <span className="adm-item-label">{it.label}</span>
                {it.badge === "pending" && pending ? (
                  <span className="adm-badge" title={`${pending} awaiting approval`}>{pending > 99 ? "99+" : pending}</span>
                ) : null}
              </Link>
            );
          })}
        </nav>
        <div className="adm-side-foot">
          <a className="adm-item" href="/"><Icon name="home" /><span className="adm-item-label">Back to the site</span></a>
          <button type="button" className="adm-item" onClick={toggleTheme}>
            <Icon name={dark ? "sun" : "moon"} />
            <span className="adm-item-label">{dark ? "Light theme" : "Dark theme"}</span>
          </button>
          <button type="button" className="adm-item" onClick={signOut}><Icon name="out" /><span className="adm-item-label">Sign out</span></button>
        </div>
      </aside>

      <div className="adm-main">
        <header className="adm-top">
          <button type="button" className="adm-menu" aria-label="Open menu" aria-expanded={open} onClick={() => setOpen(true)}>
            <Icon name="menu" />
          </button>
          <h1 className="adm-title">{current ? current.label : "Admin"}</h1>
          {tabSet ? (
            <nav className="adm-tabs" aria-label="Sections">
              {tabSet.tabs.map((t) => (
                <Link key={t.href} href={t.href} className={`adm-tab${t.href === pathname ? " is-active" : ""}`} aria-current={t.href === pathname ? "page" : undefined}>
                  {t.label}
                  {t.href === "/admin" && pending ? <span className="adm-tab-count">{pending}</span> : null}
                </Link>
              ))}
            </nav>
          ) : null}
        </header>
        <div className="adm-content" id="main-region">{children}</div>
      </div>
    </div>
  );
}
