"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import SiteHeader from "@/components/SiteHeader";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";
import {
  WINDOWS,
  compact,
  dayLabel,
  exact,
  percent,
  personLabel,
  type DailyUsage,
  type UsageResponse,
  type UsageUser,
  type UserUsageResponse,
  type Window,
} from "@/lib/usage";

type Phase = "checking" | "blocked" | "expired" | "forbidden" | "error" | "ready";
type SortKey = "units" | "input" | "output" | "calls" | "runs" | "today";

function StateCard({ title, children, actions }: { title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <main id="main" className="auth-page">
      <div className="wrap auth-wrap">
        <div className="auth-card admin-state">
          <p className="eyebrow">Admin · Usage</p>
          <h1>{title}</h1>
          {children ? <div className="auth-lede">{children}</div> : null}
          {actions ? <div className="admin-state-actions">{actions}</div> : null}
        </div>
      </div>
    </main>
  );
}

/* -------------------------------------------------------------------------
   Daily chart: one series (cost units per day), hover for the detail.
   ------------------------------------------------------------------------- */

function DailyChart({ daily, today }: { daily: DailyUsage[]; today: string }) {
  const [hover, setHover] = useState<number | null>(null);
  const box = useRef<HTMLDivElement | null>(null);
  const [W, setW] = useState(720);
  // The SVG is sized to its container in CSS pixels, so axis text stays the
  // same size on a phone instead of shrinking with a fixed viewBox.
  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const w = Math.floor(entries[0]?.contentRect.width || 0);
      if (w > 0) setW(Math.max(280, w));
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const H = W < 480 ? 150 : 180;
  const padL = 44;
  const padR = 8;
  const padT = 10;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const max = Math.max(1, ...daily.map((d) => d.units));
  const n = daily.length;
  const slot = plotW / n;
  const gap = Math.min(6, slot * 0.25);
  const barW = Math.max(2, slot - gap);
  const ticks = niceTicks(max);
  const perLabel = W < 480 ? 56 : 64; // px of width each date label needs
  const labelEvery = Math.max(1, Math.ceil(perLabel / slot));
  const hovered = hover !== null ? daily[hover] : null;
  const tipAt = hover !== null ? ((padL + hover * slot + slot / 2) / W) * 100 : 0;

  return (
    <div className="us-chart" ref={box} onMouseLeave={() => setHover(null)}>
      <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label="Cost units per day">
        <defs>
          <clipPath id="us-plot">
            <rect x={padL} y={0} width={plotW} height={padT + plotH} />
          </clipPath>
        </defs>
        {ticks.map((t) => {
          const y = padT + plotH - (t / max) * plotH;
          return (
            <g key={t}>
              <line className="us-grid" x1={padL} x2={W - padR} y1={y} y2={y} />
              <text className="us-axis" x={padL - 8} y={y + 3} textAnchor="end">{compact(t)}</text>
            </g>
          );
        })}
        <g clipPath="url(#us-plot)">
          {daily.map((d, i) => {
            const h = (d.units / max) * plotH;
            const x = padL + i * slot + gap / 2;
            const y = padT + plotH - h;
            const dim = hover !== null && hover !== i;
            return (
              <rect
                key={d.day}
                className={`us-bar${dim ? " is-dim" : ""}${d.day === today ? " is-today" : ""}`}
                x={x}
                y={h > 0 ? y : padT + plotH - 1}
                width={barW}
                height={h > 0 ? h + 4 : 1}
                rx={Math.min(4, barW / 2)}
              />
            );
          })}
        </g>
        <line className="us-baseline" x1={padL} x2={W - padR} y1={padT + plotH} y2={padT + plotH} />
        {daily.map((d, i) => {
          if ((n - 1 - i) % labelEvery !== 0) return null;
          return (
            <text key={d.day} className="us-axis" x={padL + i * slot + slot / 2} y={H - 8} textAnchor="middle">
              {d.day === today ? "Today" : new Date(d.day + "T00:00:00Z").toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" })}
            </text>
          );
        })}
        {daily.map((d, i) => (
          <rect
            key={`hit-${d.day}`}
            className="us-hit"
            x={padL + i * slot}
            y={0}
            width={slot}
            height={H}
            onMouseEnter={() => setHover(i)}
            onFocus={() => setHover(i)}
            tabIndex={-1}
          />
        ))}
      </svg>
      {hovered ? (
        <div
          className={`us-tip${tipAt > 70 ? " is-right" : tipAt < 30 ? " is-left" : ""}`}
          style={tipAt > 70 ? { right: `${100 - tipAt}%` } : { left: `${tipAt}%` }}
        >
          <strong>{dayLabel(hovered.day, today)}</strong>
          <span>{exact(hovered.units)} units</span>
          <span>{compact(hovered.input)} in · {percent(hovered.cached, hovered.input)} cached · {compact(hovered.output)} out</span>
          <span>{hovered.calls} model calls · {hovered.runs} runs · {hovered.users} {hovered.users === 1 ? "person" : "people"}</span>
        </div>
      ) : null}
    </div>
  );
}

function niceTicks(max: number): number[] {
  const raw = max / 3;
  const mag = Math.pow(10, Math.floor(Math.log10(raw || 1)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? mag * 10;
  const out: number[] = [];
  for (let t = step; t <= max; t += step) out.push(t);
  return out;
}

/* -------------------------------------------------------------------------
   Per-person expanded history
   ------------------------------------------------------------------------- */

function PersonHistory({ data, today, loading, error }: { data: UserUsageResponse | null; today: string; loading: boolean; error: string | null }) {
  if (loading) return <p className="us-detail-note">Loading…</p>;
  if (error) return <p className="us-detail-note">{error}</p>;
  if (!data) return null;
  if (data.history.length === 0) return <p className="us-detail-note">No usage in this window.</p>;
  const max = Math.max(1, ...data.history.map((h) => h.units));
  return (
    <ul className="us-history">
      {data.history.map((h) => (
        <li key={h.day}>
          <span className="us-history-day">{dayLabel(h.day, today)}</span>
          <span className="us-history-bar" aria-hidden="true"><i style={{ width: `${(h.units / max) * 100}%` }} /></span>
          <span className="us-history-units">{compact(h.units)} units</span>
          <span className="us-history-detail">{compact(h.input)} in · {percent(h.cached, h.input)} cached · {compact(h.output)} out · {h.calls} calls · {h.runs} {h.runs === 1 ? "run" : "runs"}</span>
        </li>
      ))}
    </ul>
  );
}

/* -------------------------------------------------------------------------
   Page
   ------------------------------------------------------------------------- */

export default function AdminUsagePage() {
  const [phase, setPhase] = useState<Phase>("checking");
  const [message, setMessage] = useState("");
  const [data, setData] = useState<UsageResponse | null>(null);
  const [days, setDays] = useState<Window>(7);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<SortKey>("units");
  const [showIdle, setShowIdle] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [detail, setDetail] = useState<{ id: string; data: UserUsageResponse | null; loading: boolean; error: string | null } | null>(null);
  const token = useRef<string | null>(null);

  const load = useCallback(async (d: Window) => {
    const t = token.current;
    if (!t) {
      setPhase("blocked");
      return;
    }
    setLoading(true);
    const res = await adminRequest<UsageResponse>(`/admin/usage?days=${d}`, t);
    setLoading(false);
    if (res.ok) {
      setData(res.data);
      setDays(d);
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
    void load(7);
  }, [load]);

  const openPerson = useCallback(async (id: string) => {
    if (open === id) {
      setOpen(null);
      return;
    }
    setOpen(id);
    const t = token.current;
    if (!t) return;
    setDetail({ id, data: null, loading: true, error: null });
    const res = await adminRequest<UserUsageResponse>(`/admin/usage/${id}?days=${days}`, t);
    setDetail((cur) => {
      if (!cur || cur.id !== id) return cur;
      return res.ok ? { id, data: res.data, loading: false, error: null } : { id, data: null, loading: false, error: res.message };
    });
  }, [open, days]);

  const rows = useMemo(() => {
    if (!data) return [];
    const q = search.trim().toLowerCase();
    const key = (u: UsageUser): number =>
      sort === "today" ? u.today.units : sort === "units" ? u.window.units : u.window[sort];
    return data.users
      .filter((u) => showIdle || u.window.runs > 0 || u.window.input > 0 || u.tasks.running + u.tasks.queued > 0)
      .filter((u) => !q || (u.email || "").toLowerCase().includes(q) || (u.display_name || "").toLowerCase().includes(q))
      .sort((a, b) => key(b) - key(a) || (a.email || "").localeCompare(b.email || ""));
  }, [data, search, sort, showIdle]);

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
          <p>{phase === "expired" ? "Your session expired. Log in again with an admin account." : "Log in with an admin account to see usage."}</p>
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
        <StateCard title="Couldn't load usage." actions={<button type="button" className="btn btn-primary" onClick={() => void load(days)}>Retry</button>}>
          <p>{message || "Something went wrong. Try again in a moment."}</p>
        </StateCard>
      );
    return <>{header}{card}</>;
  }

  const o = data.overall;
  const w = o.window;
  const windowLabel = days === 7 ? "last 7 days" : days === 30 ? "last 30 days" : "last 90 days";
  const idleCount = data.users.length - data.users.filter((u) => u.window.runs > 0 || u.window.input > 0).length;
  const totalUnits = Math.max(1, w.units);

  const sortBtn = (k: SortKey, label: string) => (
    <button type="button" className="admin-filter" aria-pressed={sort === k} onClick={() => setSort(k)}>{label}</button>
  );

  return (
    <>
      {header}
      <main id="main" className="admin-page">
        <div className="wrap">
          <header className="admin-head">
            <div>
              <p className="eyebrow">Admin</p>
              <h1>Usage</h1>
              <p className="admin-summary">
                <span>
                  {o.active_users_window} {o.active_users_window === 1 ? "person" : "people"} active in the {windowLabel} · {compact(w.units)} units
                  {o.tasks.running + o.tasks.queued > 0 ? ` · ${o.tasks.running} running, ${o.tasks.queued} queued right now` : " · nothing running right now"}
                </span>
              </p>
            </div>
            <div className="admin-head-actions">
              <a className="btn btn-ghost btn-sm" href="/admin">Users</a>
              <a className="btn btn-ghost btn-sm" href="/admin/whatsapp">WhatsApp</a>
              <a className="btn btn-ghost btn-sm" href="/admin/waitlist">Waitlist</a>
              <a className="btn btn-ghost btn-sm" href="/admin/logs">Logs</a>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void load(days)} disabled={loading}>Refresh</button>
            </div>
          </header>

          <div className="admin-toolbar us-toolbar">
            <div className="us-windows" role="group" aria-label="Time window">
              {WINDOWS.map((d) => (
                <button key={d} type="button" className="admin-filter" aria-pressed={days === d} onClick={() => void load(d)} disabled={loading}>
                  {d} days
                </button>
              ))}
            </div>
            <p className="us-note">
              {data.enforced
                ? `Daily limits are on · default ${data.default_limit_units > 0 ? compact(data.default_limit_units) + " units a day" : "unlimited"}.`
                : "Usage is metered; daily limits are off."}{" "}
              1 unit = one input token the model read fresh; a cached input token costs 0.1, an output token 5.
            </p>
          </div>

          <div className={`admin-tiles us-tiles${loading ? " is-loading" : ""}`}>
            <div className="admin-tile">
              <span className="admin-tile-value">{compact(w.units)}</span>
              <span className="admin-tile-label">Cost units · {windowLabel}</span>
              <span className="us-tile-sub">{compact(o.today.units)} today</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{compact(w.input)}</span>
              <span className="admin-tile-label">Tokens in</span>
              <span className="us-tile-sub">{percent(w.cached, w.input)} from cache</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{compact(w.output)}</span>
              <span className="admin-tile-label">Tokens out</span>
              <span className="us-tile-sub">{compact(o.today.output)} today</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{compact(w.calls)}</span>
              <span className="admin-tile-label">Model calls</span>
              <span className="us-tile-sub">{w.runs ? (w.calls / w.runs).toFixed(1) : "0"} per run</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{compact(w.runs)}</span>
              <span className="admin-tile-label">Runs</span>
              <span className="us-tile-sub">{compact(o.today.runs)} today</span>
            </div>
            <div className="admin-tile">
              <span className="admin-tile-value">{o.active_users_window}</span>
              <span className="admin-tile-label">People active</span>
              <span className="us-tile-sub">{o.active_users_today} today · {data.users.length} accounts</span>
            </div>
          </div>

          <section className="us-section" aria-labelledby="us-chart-title">
            <h2 id="us-chart-title" className="us-h2">Cost units per day</h2>
            <DailyChart daily={o.daily} today={data.day} />
          </section>

          <section className="us-section" aria-labelledby="us-people-title">
            <div className="us-people-head">
              <h2 id="us-people-title" className="us-h2">By person</h2>
              <div className="us-people-tools">
                <label className="wl-search">
                  <span className="visually-hidden">Search by name or email</span>
                  <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search name or email" />
                </label>
                <div className="us-sort" role="group" aria-label="Sort by">
                  {sortBtn("units", "Units")}
                  {sortBtn("input", "Tokens in")}
                  {sortBtn("output", "Tokens out")}
                  {sortBtn("calls", "Calls")}
                  {sortBtn("runs", "Runs")}
                  {sortBtn("today", "Today")}
                </div>
                {idleCount > 0 ? (
                  <label className="us-idle">
                    <input type="checkbox" checked={showIdle} onChange={(e) => setShowIdle(e.target.checked)} />
                    Show {idleCount} with no usage
                  </label>
                ) : null}
              </div>
            </div>

            {rows.length === 0 ? (
              <p className="admin-empty admin-empty--inline">{search ? "Nobody matches that." : "No usage in this window yet."}</p>
            ) : (
              <ul className={`admin-list us-list${loading ? " is-loading" : ""}`}>
                {rows.map((u) => {
                  const share = u.window.units / totalUnits;
                  const limit = u.unlimited || u.is_admin || u.is_owner ? 0 : u.limit_units;
                  const used = limit ? Math.min(1, u.today.units / limit) : 0;
                  const isOpen = open === u.user_id;
                  return (
                    <li key={u.user_id} className={`admin-row us-row${isOpen ? " is-open" : ""}`}>
                      <button type="button" className="admin-row-main us-row-main" onClick={() => void openPerson(u.user_id)} aria-expanded={isOpen}>
                        <div className="us-who">
                          <div className="admin-row-top">
                            <span className="admin-row-email">{personLabel(u)}</span>
                            {u.is_owner ? <span className="admin-badge admin-badge--role">Owner</span> : null}
                            {u.is_admin ? <span className="admin-badge admin-badge--role">Admin</span> : null}
                            {u.tasks.running + u.tasks.queued > 0 ? (
                              <span className="admin-badge admin-badge--active">{u.tasks.running} running{u.tasks.queued ? `, ${u.tasks.queued} queued` : ""}</span>
                            ) : null}
                          </div>
                          {u.display_name && u.email ? <span className="admin-row-name">{u.email}</span> : null}
                          <span className="admin-row-meta">
                            {u.days_active ? `Active ${u.days_active} of ${days} days` : "No usage in this window"}
                            {u.last_active ? ` · last ${dayLabel(u.last_active, data.day).toLowerCase()}` : ""}
                          </span>
                        </div>
                        <div className="us-share">
                          <span className="us-share-bar" aria-hidden="true"><i style={{ width: `${share * 100}%` }} /></span>
                          <span className="us-share-text"><strong>{compact(u.window.units)}</strong> units · {percent(u.window.units, w.units)}</span>
                        </div>
                        <dl className="us-stats">
                          <div><dt>In</dt><dd>{compact(u.window.input)}<small>{percent(u.window.cached, u.window.input)} cached</small></dd></div>
                          <div><dt>Out</dt><dd>{compact(u.window.output)}</dd></div>
                          <div><dt>Calls</dt><dd>{compact(u.window.calls)}</dd></div>
                          <div><dt>Runs</dt><dd>{compact(u.window.runs)}</dd></div>
                          <div>
                            <dt>Today</dt>
                            <dd>
                              {compact(u.today.units)}
                              {limit ? (
                                <small className={used >= 0.9 ? "is-hot" : ""}>{percent(u.today.units, limit)} of {compact(limit)}</small>
                              ) : (
                                <small>no limit</small>
                              )}
                            </dd>
                          </div>
                        </dl>
                      </button>
                      {isOpen ? (
                        <div className="us-detail">
                          <PersonHistory
                            data={detail && detail.id === u.user_id ? detail.data : null}
                            today={data.day}
                            loading={!!detail && detail.id === u.user_id && detail.loading}
                            error={detail && detail.id === u.user_id ? detail.error : null}
                          />
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>
      </main>
    </>
  );
}

