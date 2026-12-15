"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";
import {
  LIMIT_FIELDS,
  WINDOWS,
  compact,
  limitsLine,
  parseAmount,
  dayLabel,
  exact,
  money,
  AGENT_PROVIDERS,
  PROVIDER_NAMES,
  percent,
  personLabel,
  type DailyUsage,
  type DefaultLimits,
  type EffectiveLimits,
  type LimitKey,
  type LimitSetting,
  type LimitValues,
  type MonthBreakdown,
  type SpendLine,
  type SpendReport,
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
   Limits: one editor for the default and for one person
   ------------------------------------------------------------------------- */

type Mode = "default" | "custom" | "off";
type Draft = Record<LimitKey, string>;

function toDraft(v: Partial<Record<LimitKey, number | null>> | null | undefined): Draft {
  // Units read better short ("5M"), when that is exactly the number.
  const units = (n: number | null | undefined) => {
    if (!n || n <= 0) return "";
    const short = compact(n).toUpperCase().replace("K", "k");
    return parseAmount(short) === n ? short : String(n);
  };
  return {
    monthly_units: units(v?.monthly_units),
  };
}

function LimitsEditor({
  who,
  mode,
  values,
  fallback,
  suggested,
  busy,
  error,
  onSave,
}: {
  /** "default" edits the limits for everyone; "user" edits one person. */
  who: "default" | "user";
  mode: Mode;
  values: Partial<Record<LimitKey, number | null>> | null;
  /** What an empty box means for a person: the default's values. */
  fallback: LimitValues | null;
  suggested: LimitValues;
  busy: boolean;
  error: string | null;
  onSave: (mode: Mode, values: Record<LimitKey, number | null>) => void;
}) {
  const [m, setM] = useState<Mode>(mode);
  const [draft, setDraft] = useState<Draft>(() => toDraft(values));
  const [bad, setBad] = useState<LimitKey | null>(null);
  useEffect(() => {
    setM(mode);
    setDraft(toDraft(values));
    setBad(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, JSON.stringify(values)]);

  const pick = (next: Mode) => {
    setM(next);
    // Turning limits on with every box empty: start from sensible numbers.
    if (next === "custom" && who === "default" && LIMIT_FIELDS.every((f) => !draft[f.key])) setDraft(toDraft(suggested));
  };
  const save = () => {
    const out = {} as Record<LimitKey, number | null>;
    for (const f of LIMIT_FIELDS) {
      const n = parseAmount(draft[f.key]);
      if (n !== null && Number.isNaN(n)) {
        setBad(f.key);
        return;
      }
      out[f.key] = n;
    }
    setBad(null);
    onSave(m, out);
  };
  const on = m === "custom";
  const choices: [Mode, string][] =
    who === "default" ? [["custom", "On"], ["off", "Off"]] : [["default", "Same as everyone"], ["custom", "Own limits"], ["off", "No limits"]];

  return (
    <div className="lim-editor">
      <div className="lim-modes" role="group" aria-label={who === "default" ? "Limits for everyone" : "Limits for this person"}>
        {choices.map(([k, label]) => (
          <button key={k} type="button" className="admin-filter" aria-pressed={m === k} onClick={() => pick(k)} disabled={busy}>
            {label}
          </button>
        ))}
      </div>
      {on ? (
        <div className="lim-fields">
          {LIMIT_FIELDS.map((f) => {
            const fb = fallback ? fallback[f.key] : 0;
            const empty = who === "user" ? (fb > 0 ? `same as everyone (${f.units ? compact(fb) : fb})` : "same as everyone (none)") : "no limit";
            return (
              <label key={f.key} className={`lim-field${bad === f.key ? " is-bad" : ""}`}>
                <span className="lim-label">{f.label}</span>
                <input
                  inputMode={f.units ? "text" : "numeric"}
                  value={draft[f.key]}
                  placeholder={empty}
                  onChange={(e) => setDraft((d) => ({ ...d, [f.key]: e.target.value }))}
                  disabled={busy}
                />
                <span className="lim-hint">{bad === f.key ? "Use a number, like 5M or 500k" : f.hint}</span>
              </label>
            );
          })}
        </div>
      ) : (
        <p className="us-detail-note">
          {m === "off"
            ? who === "default"
              ? "Nobody is limited unless they have their own limits."
              : "This person is not limited."
            : fallback
              ? `Follows the limits for everyone: ${limitsLine(fallback)}.`
              : "Follows the limits for everyone."}
        </p>
      )}
      <div className="lim-actions">
        <button type="button" className="btn btn-primary btn-sm" onClick={save} disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
        {on ? <span className="lim-hint">Accepts 60M or 500k. Leave it empty for {who === "user" ? "the same as everyone" : "no limit"}.</span> : null}
        {error ? <span className="lim-error" role="alert">{error}</span> : null}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------
   Page
   ------------------------------------------------------------------------- */

/* -------------------------------------------------------------------------
   This month: who has used how much of their allowance, and what each person
   cost on each day so far.
   ------------------------------------------------------------------------- */

/* Real spend: every model call, the coding agents, speech and pictures,
   counted where they happen and priced per model. */
function SpendView({ spend }: { spend: SpendReport | undefined }) {
  if (!spend) return null;
  const providers = Object.entries(spend.providers).sort((a, b) => b[1].cost - a[1].cost);
  const apis = providers.filter(([k]) => !AGENT_PROVIDERS.includes(k));
  const agents = providers.filter(([k]) => AGENT_PROVIDERS.includes(k));
  const tokens = (l: SpendLine) => l.input + l.cached + l.cache_write + l.output;
  const since = spend.counting_since
    ? new Date(spend.counting_since + "T00:00:00Z").toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" })
    : null;
  if (!spend.metering_on) return <p className="us-note mo-note">Spend counting is off on this server.</p>;
  if (providers.length === 0) {
    return <p className="us-note mo-note">Spend by provider is being counted from now on. Nothing has been recorded yet.</p>;
  }
  return (
    <section className="us-section" aria-labelledby="sp-title">
      <h2 id="sp-title" className="us-h2">What was spent, by provider</h2>
      <div className="admin-tiles us-tiles sp-tiles">
        <div className="admin-tile">
          <span className="admin-tile-value">{money(spend.api_cost)}</span>
          <span className="admin-tile-label">Model APIs</span>
          <span className="us-tile-sub">{compact(apis.reduce((n, [, v]) => n + v.calls, 0))} calls</span>
        </div>
        {agents.map(([k, v]) => (
          <div className="admin-tile" key={k}>
            <span className="admin-tile-value">{compact(v.calls)} runs</span>
            <span className="admin-tile-label">{PROVIDER_NAMES[k] ?? k}</span>
            <span className="us-tile-sub">{compact(tokens(v))} tokens · {money(v.cost)} at list price</span>
          </div>
        ))}
      </div>
      {!spend.complete && since ? (
        <p className="us-note mo-note">Counted since {since}, so this month is partial. Compare with each provider&apos;s own bill from that date.</p>
      ) : null}
      <div className="mo-grid-box" tabIndex={0} role="region" aria-label="Spend by provider">
        <table className="mo-grid sp-grid">
          <thead>
            <tr><th scope="col">Provider</th><th scope="col">Calls</th><th scope="col">Fresh input</th><th scope="col">Cached</th><th scope="col">Output</th><th scope="col">Cost</th></tr>
          </thead>
          <tbody>
            {providers.map(([k, v]) => (
              <tr key={k}>
                <th scope="row" title={Object.entries(v.purposes).sort((a, b) => b[1].cost - a[1].cost).map(([p, l]) => `${p}: ${money(l.cost)} · ${compact(l.calls)} calls`).join("\n")}>
                  {PROVIDER_NAMES[k] ?? k}
                  <small className="sp-models">{Object.keys(v.models).slice(0, 3).join(", ")}</small>
                </th>
                <td>{compact(v.calls)}</td><td>{compact(v.input)}</td><td>{compact(v.cached)}</td><td>{compact(v.output)}</td>
                <td>{money(v.cost)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h2 className="us-h2 sp-h2">By person</h2>
      <div className="mo-grid-box" tabIndex={0} role="region" aria-label="Spend by person">
        <table className="mo-grid sp-grid">
          <thead>
            <tr>
              <th scope="col">Person</th><th scope="col">Model APIs</th>
              <th scope="col">Claude Code</th><th scope="col">Cursor</th><th scope="col">Total</th>
            </tr>
          </thead>
          <tbody>
            {spend.users.map((u) => {
              const cc = u.providers.claude_code;
              const cu = u.providers.cursor;
              const share = (l: SpendLine | undefined) => (l ? `${Math.round((l.share ?? 0) * 100)}% · ${compact(l.calls)} runs` : "none");
              return (
                <tr key={u.user_id}>
                  <th scope="row" title={Object.entries(u.providers).map(([p, l]) => `${PROVIDER_NAMES[p] ?? p}: ${money(l.cost)}`).join("\n")}>
                    {u.name || u.email || "Owner or unassigned"}
                  </th>
                  <td>{money(u.api_cost)}</td>
                  <td title={cc ? `${money(cc.cost)} at list price` : ""}>{share(cc)}</td>
                  <td title={cu ? `${money(cu.cost)} at list price` : ""}>{share(cu)}</td>
                  <td>{money(u.cost)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="us-note mo-note">
        Every model call is counted here, including the small helper calls, at each model&apos;s own list price. Claude Code and Cursor show each
        person&apos;s share of all use this month; their dollar figure is the list price of the tokens, not what a subscription bills. Speech and
        pictures are priced at estimated rates.
      </p>
    </section>
  );
}

function MonthView({ month, users, today, spend }: { month: MonthBreakdown | undefined; users: UsageUser[]; today: string; spend?: SpendReport }) {
  const gridBox = useRef<HTMLDivElement | null>(null);
  // Newest days are the interesting ones: start the table scrolled to the right.
  useEffect(() => {
    const el = gridBox.current;
    if (el) el.scrollLeft = el.scrollWidth;
  }, [month]);

  const people = useMemo(() => {
    if (!month) return [];
    const info = new Map(users.map((u) => [u.user_id, u]));
    return month.users
      .map((m) => ({ m, u: info.get(m.user_id) }))
      .filter(({ m }) => m.total.units > 0 || (m.total.cost ?? 0) > 0)
      .sort((a, b) => (b.m.total.cost ?? 0) - (a.m.total.cost ?? 0) || b.m.total.units - a.m.total.units);
  }, [month, users]);

  if (!month) return <p className="admin-empty admin-empty--inline">This server did not send month figures. Deploy the latest backend.</p>;

  const monthName = new Date(month.start + "T00:00:00Z").toLocaleDateString(undefined, { month: "long", year: "numeric", timeZone: "UTC" });
  const total = month.total;
  const cost = total.cost ?? 0;
  const pace = month.elapsed_days > 0 ? (cost / month.elapsed_days) * month.total_days : 0;
  const maxCell = Math.max(0, ...month.users.flatMap((m) => m.daily.map((d) => d.cost ?? 0)));
  const maxDay = Math.max(0, ...month.daily.map((d) => d.cost ?? 0));
  const activeToday = month.users.filter((m) => (m.daily[m.daily.length - 1]?.units ?? 0) > 0).length;

  return (
    <>
      <div className="admin-tiles us-tiles">
        <div className="admin-tile">
          <span className="admin-tile-value">{money(cost)}</span>
          <span className="admin-tile-label">Estimated cost · {monthName}</span>
          <span className="us-tile-sub">about {money(pace)} on pace for the month</span>
        </div>
        <div className="admin-tile">
          <span className="admin-tile-value">{compact(total.units)}</span>
          <span className="admin-tile-label">Usage units</span>
          <span className="us-tile-sub">day {month.elapsed_days} of {month.total_days}</span>
        </div>
        <div className="admin-tile">
          <span className="admin-tile-value">{people.length}</span>
          <span className="admin-tile-label">People active</span>
          <span className="us-tile-sub">{activeToday} today</span>
        </div>
        <div className="admin-tile">
          <span className="admin-tile-value">{compact(total.runs)}</span>
          <span className="admin-tile-label">Runs</span>
          <span className="us-tile-sub">{compact(total.calls)} model calls</span>
        </div>
      </div>
      <p className="us-note mo-note">
        The figures above are the allowance meter: the main model only, at the default model&apos;s list prices. The full spend, with helper calls,
        other models and the coding agents, is in the table below. The month resets on the 1st (UTC).
      </p>

      <SpendView spend={spend} />

      <section className="us-section" aria-labelledby="mo-use-title">
        <h2 id="mo-use-title" className="us-h2">Usage this month</h2>
        {people.length === 0 ? (
          <p className="admin-empty admin-empty--inline">Nobody has used aanya this month yet.</p>
        ) : (
          <ul className="admin-list mo-use">
            {people.map(({ m, u }) => {
              const exempt = !!u && (u.is_admin || u.is_owner);
              const limit = !u || exempt ? 0 : (u.limits?.monthly_units ?? u.limit_units ?? 0);
              const frac = limit > 0 ? m.total.units / limit : 0;
              const hot = limit > 0 && frac >= 0.9;
              return (
                <li key={m.user_id} className="admin-row mo-use-row">
                  <div className="mo-who">
                    <span className="admin-row-email">{u ? personLabel(u) : "Unknown account"}</span>
                    {u?.is_owner ? <span className="admin-badge admin-badge--role">Owner</span> : null}
                    {u?.is_admin ? <span className="admin-badge admin-badge--role">Admin</span> : null}
                  </div>
                  <div className="mo-meter">
                    {limit > 0 ? (
                      <>
                        <span className="us-share-bar" aria-hidden="true"><i className={hot ? "is-hot" : ""} style={{ width: `${Math.min(100, frac * 100)}%` }} /></span>
                        <span className={`us-share-text${hot ? " is-hot" : ""}`}>
                          <strong>{percent(m.total.units, limit)}</strong> of {compact(limit)} · {compact(m.total.units)} used
                        </span>
                      </>
                    ) : (
                      <span className="us-share-text"><strong>{compact(m.total.units)}</strong> units · {exempt ? "never limited" : "no limit"}</span>
                    )}
                  </div>
                  <div className="mo-cost">
                    <strong>{money(m.total.cost)}</strong>
                    <small>{percent(m.total.cost ?? 0, cost)} of total</small>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <section className="us-section" aria-labelledby="mo-days-title">
        <h2 id="mo-days-title" className="us-h2">Cost by person, day by day</h2>
        {people.length === 0 ? (
          <p className="admin-empty admin-empty--inline">Nothing to show yet.</p>
        ) : (
          <div className="mo-grid-box" ref={gridBox} tabIndex={0} role="region" aria-label="Estimated cost per person per day this month">
            <table className="mo-grid">
              <thead>
                <tr>
                  <th scope="col" className="mo-sticky">Person</th>
                  {month.days.map((d) => (
                    <th key={d} scope="col" className={d === today ? "is-today" : ""} title={dayLabel(d, today)}>{Number(d.slice(8))}</th>
                  ))}
                  <th scope="col" className="mo-total">Month</th>
                </tr>
              </thead>
              <tbody>
                {people.map(({ m, u }) => (
                  <tr key={m.user_id}>
                    <th scope="row" className="mo-sticky">{u ? personLabel(u) : "Unknown account"}</th>
                    {m.daily.map((d, i) => {
                      const c = d.cost ?? 0;
                      const a = maxCell > 0 && c > 0 ? 0.12 + 0.55 * (c / maxCell) : 0;
                      return (
                        <td
                          key={month.days[i]}
                          className={c > 0 ? "has" : ""}
                          style={a ? { background: `color-mix(in srgb, var(--accent) ${Math.round(a * 100)}%, transparent)` } : undefined}
                          title={`${dayLabel(month.days[i], today)}: ${money(c)} · ${compact(d.units)} units`}
                        >
                          {c > 0 ? money(c).replace("$", "") : ""}
                        </td>
                      );
                    })}
                    <td className="mo-total"><strong>{money(m.total.cost)}</strong></td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row" className="mo-sticky">Everyone</th>
                  {month.daily.map((d, i) => (
                    <td key={month.days[i]} className={maxDay > 0 && (d.cost ?? 0) === maxDay ? "is-peak" : ""} title={`${dayLabel(month.days[i], today)}: ${money(d.cost)}`}>
                      {(d.cost ?? 0) > 0 ? money(d.cost).replace("$", "") : ""}
                    </td>
                  ))}
                  <td className="mo-total"><strong>{money(cost)}</strong></td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
        <p className="us-note mo-note">Amounts are dollars. Hover a cell for the units. Darker means a costlier day for that person.</p>
      </section>
    </>
  );
}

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

  const [saving, setSaving] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<{ scope: string; text: string } | null>(null);
  type UsageTab = "month" | "overview" | "people" | "limits";
  const [tab, setTabState] = useState<UsageTab>("month");
  // Remembered in the address, so a tab can be linked to or reloaded.
  useEffect(() => {
    const h = window.location.hash.replace("#", "");
    if (h === "overview" || h === "people" || h === "limits") setTabState(h);
  }, []);
  const setTab = (t: UsageTab) => {
    setTabState(t);
    try { window.history.replaceState(null, "", t === "month" ? window.location.pathname : `#${t}`); } catch { /* ignore */ }
  };

  const saveLimits = useCallback(async (scope: string, mode: Mode, values: Record<LimitKey, number | null>) => {
    const t = token.current;
    if (!t) return;
    setSaving(scope);
    setSaveError(null);
    const path = scope === "default" ? "/admin/limits/default" : `/admin/limits/users/${scope}`;
    const res =
      mode === "default"
        ? await adminRequest<unknown>(path, t, "DELETE")
        : await adminRequest<unknown>(path, t, "PUT", mode === "off" ? { enabled: false } : { enabled: true, ...values });
    setSaving(null);
    if (!res.ok) {
      setSaveError({ scope, text: res.message });
      return;
    }
    await load(days);
  }, [load, days]);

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
    return <>{card}</>;
  }

  const suggested: LimitValues = data.suggested_limits ?? { monthly_units: 60_000_000 };
  const defaults: DefaultLimits = data.default_limits ?? { enabled: data.default_limit_units > 0, source: "environment", monthly_units: data.default_limit_units };
  const defaultValues: LimitValues = defaults.enabled ? defaults : { monthly_units: 0 };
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
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void load(days)} disabled={loading}>Refresh</button>
            </div>
          </header>

          <div className="us-tabs" role="tablist" aria-label="Usage sections">
            {([["month", "This month"], ["overview", "Overview"], ["people", "By person"], ["limits", "Limits"]] as const).map(([k, label]) => (
              <button key={k} type="button" role="tab" aria-selected={tab === k} className={`us-tab${tab === k ? " is-active" : ""}`} onClick={() => setTab(k)}>
                {label}
              </button>
            ))}
          </div>

          {tab === "overview" || tab === "people" ? (
          <div className="admin-toolbar us-toolbar">
            <div className="us-windows" role="group" aria-label="Time window">
              {WINDOWS.map((d) => (
                <button key={d} type="button" className="admin-filter" aria-pressed={days === d} onClick={() => void load(d)} disabled={loading}>
                  {d} days
                </button>
              ))}
            </div>
            <p className="us-note">
              1 unit = one input token the model read fresh; a cached input token costs 0.1, an output token 5.
            </p>
          </div>
          ) : null}

          {tab === "limits" ? (
          <section className="us-section lim-default" aria-labelledby="lim-title">
            <div className="lim-head">
              <div>
                <h2 id="lim-title" className="us-h2">Limits for everyone</h2>
                <p className="us-note">
                  {!data.enforced
                    ? "This server is in dev mode, so limits are saved but not applied."
                    : defaults.enabled
                      ? `On: ${limitsLine(defaults)}.`
                      : "Off. Nobody is limited unless they have their own limits."}{" "}
                  Admins and the owner are never limited.
                </p>
              </div>
            </div>
            {true ? (
              <LimitsEditor
                who="default"
                mode={defaults.enabled ? "custom" : "off"}
                values={defaults}
                fallback={null}
                suggested={suggested}
                busy={saving === "default"}
                error={saveError && saveError.scope === "default" ? saveError.text : null}
                onSave={(m, v) => void saveLimits("default", m, v)}
              />
            ) : null}
            <p className="us-note lim-people-hint">To change one person's limit, open their row under <button type="button" className="us-linkbtn" onClick={() => setTab("people")}>By person</button>.</p>
          </section>
          ) : null}

          {tab === "month" ? <MonthView month={data.month} users={data.users} today={data.day} spend={data.spend} /> : null}

          {tab === "overview" ? (<>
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
          </>) : null}

          {tab === "people" ? (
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
                  const exempt = u.is_admin || u.is_owner;
                  const eff: EffectiveLimits = u.limits ?? { mode: "default", enabled: !u.unlimited, monthly_units: u.limit_units };
                  const monthLimit = exempt ? 0 : eff.monthly_units;
                  const monthUsed = u.month ? u.month.units : 0;
                  const isOpen = open === u.user_id;
                  return (
                    <li key={u.user_id} className={`admin-row us-row${isOpen ? " is-open" : ""}`}>
                      <button type="button" className="admin-row-main us-row-main" onClick={() => void openPerson(u.user_id)} aria-expanded={isOpen}>
                        <div className="us-who">
                          <div className="admin-row-top">
                            <span className="admin-row-email">{personLabel(u)}</span>
                            {u.is_owner ? <span className="admin-badge admin-badge--role">Owner</span> : null}
                            {u.is_admin ? <span className="admin-badge admin-badge--role">Admin</span> : null}
                            {!exempt && eff.mode === "custom" ? <span className="admin-badge">Own limits</span> : null}
                            {!exempt && eff.mode === "off" ? <span className="admin-badge">No limits</span> : null}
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
                              {monthLimit ? (
                                <small className={monthUsed / monthLimit >= 0.9 ? "is-hot" : ""}>month {percent(monthUsed, monthLimit)} of {compact(monthLimit)}</small>
                              ) : (
                                <small>no limit</small>
                              )}
                            </dd>
                          </div>
                        </dl>
                      </button>
                      {isOpen ? (
                        <div className="us-detail">
                          <h3 className="lim-h3">Limits</h3>
                          {exempt ? (
                            <p className="us-detail-note">{u.is_owner ? "The owner" : "An admin"} is never limited.</p>
                          ) : (
                            <LimitsEditor
                              who="user"
                              mode={u.own_setting ? (u.own_setting.enabled ? "custom" : "off") : "default"}
                              values={u.own_setting as LimitSetting | null}
                              fallback={defaultValues}
                              suggested={suggested}
                              busy={saving === u.user_id}
                              error={saveError && saveError.scope === u.user_id ? saveError.text : null}
                              onSave={(m, v) => void saveLimits(u.user_id, m, v)}
                            />
                          )}
                          <h3 className="lim-h3">Day by day</h3>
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
          ) : null}
        </div>
      </main>
    </>
  );
}

