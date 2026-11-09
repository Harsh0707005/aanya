/** Types and formatters for the admin usage page (`GET /admin/usage`). */

export type UsageBlock = {
  input: number;
  cached: number;
  output: number;
  calls: number;
  runs: number;
  units: number;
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
  days_active: number;
  last_active: string | null;
  tasks: { running: number; queued: number };
  worker_slots: { running: number; queued: number };
};

export type UsageResponse = {
  enforced: boolean;
  day: string;
  window_days: number;
  default_limit_units: number;
  overall: {
    today: UsageBlock;
    window: UsageBlock;
    active_users_today: number;
    active_users_window: number;
    daily: DailyUsage[];
    tasks: { running: number; queued: number };
  };
  users: UsageUser[];
};

export type UserUsageResponse = {
  user_id: string;
  window_days: number;
  limit_units: number;
  unlimited: boolean;
  today: UsageBlock;
  history: (UsageBlock & { day: string })[];
  tasks: { running: number; queued: number };
};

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
