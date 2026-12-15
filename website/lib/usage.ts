/** Types and formatters for the admin usage page (`GET /admin/usage`). */

export type UsageBlock = {
  input: number;
  cached: number;
  output: number;
  calls: number;
  runs: number;
  units: number;
  /** Estimated dollars, priced at the default model's list prices. */
  cost?: number;
};

/** The current UTC month: each person's usage and cost for every day so far. */
export type MonthBreakdown = {
  start: string;
  days: string[];
  elapsed_days: number;
  total_days: number;
  total: UsageBlock;
  daily: UsageBlock[];
  users: { user_id: string; daily: UsageBlock[]; total: UsageBlock }[];
};

export type DailyUsage = UsageBlock & { day: string; users: number };

export type UsageUser = {
  user_id: string;
  email: string | null;
  display_name: string | null;
  is_admin: boolean;
  is_owner: boolean;
  today: UsageBlock;
  window: UsageBlock;
  limit_units: number;
  unlimited: boolean;
  month?: UsageBlock;
  limits?: EffectiveLimits;
  own_setting?: LimitSetting | null;
  days_active: number;
  last_active: string | null;
  tasks: { running: number; queued: number };
  worker_slots: { running: number; queued: number };
};

/** What was really spent, counted at every model call (metering.py). */
export type SpendLine = {
  calls: number; input: number; cached: number; cache_write: number; output: number;
  seconds: number; units: number; cost: number; share?: number;
};
export type SpendProvider = SpendLine & { models: Record<string, SpendLine>; purposes: Record<string, SpendLine> };
export type SpendUser = SpendLine & {
  user_id: string; name: string; email: string; api_cost: number; agent_cost: number;
  providers: Record<string, SpendLine>;
};
export type SpendReport = {
  start: string; end: string; counting_since: string | null; complete: boolean; metering_on: boolean;
  total: SpendLine; api_cost: number; agent_cost: number;
  providers: Record<string, SpendProvider>; users: SpendUser[];
};

export const PROVIDER_NAMES: Record<string, string> = {
  deepseek: "DeepSeek", openai: "OpenAI", claude: "Claude API", gemini: "Gemini", grok: "Grok",
  embeddings: "Embeddings", claude_code: "Claude Code", cursor: "Cursor",
};
export const AGENT_PROVIDERS = ["claude_code", "cursor"];

export type UsageResponse = {
  enforced: boolean;
  day: string;
  window_days: number;
  default_limit_units: number;
  default_limits?: DefaultLimits;
  suggested_limits?: LimitValues;
  overall: {
    today: UsageBlock;
    window: UsageBlock;
    active_users_today: number;
    active_users_window: number;
    daily: DailyUsage[];
    tasks: { running: number; queued: number };
  };
  month?: MonthBreakdown;
  spend?: SpendReport;
  users: UsageUser[];
};

export type UserUsageResponse = {
  limits?: EffectiveLimits;
  own_setting?: LimitSetting | null;
  month?: UsageBlock;
  user_id: string;
  window_days: number;
  limit_units: number;
  unlimited: boolean;
  today: UsageBlock;
  history: (UsageBlock & { day: string })[];
  tasks: { running: number; queued: number };
};

/** The one limit an admin can set: how much someone may use in a month.
 * 0 = no limit. There is no limit on messages, tasks, or use per day. */
export type LimitValues = {
  monthly_units: number;
};
export type LimitKey = keyof LimitValues;
export type EffectiveLimits = LimitValues & { mode: "default" | "custom" | "off"; enabled: boolean };
export type DefaultLimits = LimitValues & { enabled: boolean; source: "saved" | "environment" };
/** A saved setting: null means "not set" (for a person: same as the default). */
export type LimitSetting = { enabled: boolean } & { [K in LimitKey]: number | null };

export const LIMIT_FIELDS: { key: LimitKey; label: string; hint: string; units: boolean }[] = [
  { key: "monthly_units", label: "Monthly allowance", hint: "usage units a month (about one per token read)", units: true },
];

/** "5M" → 5000000, "500k" → 500000, "1,200" → 1200. Empty → null. NaN when it can't be read. */
export function parseAmount(text: string): number | null {
  const t = text.trim().toLowerCase().replace(/[,_\s]/g, "");
  if (!t) return null;
  const m = /^(\d+(?:\.\d+)?)([kmb])?$/.exec(t);
  if (!m) return NaN;
  const mult = m[2] === "k" ? 1e3 : m[2] === "m" ? 1e6 : m[2] === "b" ? 1e9 : 1;
  return Math.round(parseFloat(m[1]) * mult);
}

/** One line for a person's limit: "60M a month". */
export function limitsLine(l: LimitValues): string {
  const parts: string[] = [];
  if (l.monthly_units > 0) parts.push(`${compact(l.monthly_units)} a month`);
  return parts.length ? parts.join(" · ") : "no limits";
}

export const WINDOWS = [7, 30, 90] as const;
export type Window = (typeof WINDOWS)[number];

/** 1234 → "1.2k", 5_600_000 → "5.6M"; small numbers stay exact. */
export function compact(n: number): string {
  const v = Math.round(n);
  const abs = Math.abs(v);
  if (abs < 1000) return String(v);
  if (abs < 1_000_000) return trim(v / 1000) + "k";
  if (abs < 1_000_000_000) return trim(v / 1_000_000) + "M";
  return trim(v / 1_000_000_000) + "B";
}

function trim(x: number): string {
  const s = x >= 100 ? x.toFixed(0) : x >= 10 ? x.toFixed(1) : x.toFixed(2);
  return s.replace(/\.0+$/, "").replace(/(\.\d*[1-9])0+$/, "$1");
}

/** 0 → "$0.00", 0.004 → "<$0.01", 1.234 → "$1.23", 123.4 → "$123". */
export function money(n: number | undefined | null): string {
  const v = Number(n || 0);
  if (v <= 0) return "$0.00";
  if (v < 0.01) return "<$0.01";
  if (v >= 100) return "$" + Math.round(v).toLocaleString();
  return "$" + v.toFixed(2);
}

export function exact(n: number): string {
  return Math.round(n).toLocaleString();
}

export function percent(part: number, whole: number): string {
  if (!whole) return "0%";
  const p = (part / whole) * 100;
  return (p >= 10 || p === 0 ? p.toFixed(0) : p.toFixed(1)) + "%";
}

/** "2026-11-09" → "9 Nov" (or "Today" / "Yesterday" relative to `today`). */
export function dayLabel(iso: string, today: string): string {
  if (iso === today) return "Today";
  const d = new Date(iso + "T00:00:00Z");
  const t = new Date(today + "T00:00:00Z");
  const diff = Math.round((t.getTime() - d.getTime()) / 86_400_000);
  if (diff === 1) return "Yesterday";
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });
}

export function personLabel(u: UsageUser): string {
  if (u.display_name) return u.display_name;
  if (u.email) return u.email;
  if (u.is_owner) return "Owner (master token)";
  return "Unknown account";
}
