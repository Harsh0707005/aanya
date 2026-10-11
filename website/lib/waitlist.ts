/** Client for the public waitlist endpoint and the admin waitlist list. */

import { AUTH_API } from "@/lib/auth";

export type OsId = "mac" | "windows" | "linux";
export const OS_OPTIONS: { id: OsId; label: string; note: string }[] = [
  { id: "mac", label: "Mac", note: "macOS" },
  { id: "windows", label: "Windows", note: "10 or 11" },
  { id: "linux", label: "Linux", note: "any distro" },
];

export type JoinResult =
  | { ok: true; already: boolean; name: string; founding: boolean }
  | { ok: false; message: string; field?: "name" | "email" | "os" };

export async function joinWaitlist(input: {
  name: string;
  email: string;
  os: OsId[];
  website: string;
}): Promise<JoinResult> {
  let res: Response;
  try {
    res = await fetch(`${AUTH_API}/waitlist`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...input, source: "site" }),
    });
  } catch {
    return { ok: false, message: "We couldn't reach aanya. Check your connection and try again." };
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (res.ok) {
    const b = (body || {}) as { already?: boolean; name?: string; founding?: boolean };
    return { ok: true, already: Boolean(b.already), name: b.name || input.name, founding: Boolean(b.founding) };
  }
  if (res.status === 429) {
    return { ok: false, message: "Lots of sign-ups from this network. Try again in a little while." };
  }
  if (res.status === 422 && body && typeof body === "object") {
    const detail = (body as { detail?: unknown }).detail;
    if (Array.isArray(detail) && detail[0] && typeof detail[0] === "object") {
      const d = detail[0] as { loc?: unknown[]; msg?: string };
      const field = (d.loc || []).slice(-1)[0];
      const msg = (d.msg || "").replace(/^Value error,\s*/i, "");
      if (field === "name" || field === "email" || field === "os") {
        return { ok: false, field, message: msg || "Check this field." };
      }
    }
  }
  const detail = body && typeof body === "object" ? (body as { detail?: unknown }).detail : null;
  return {
    ok: false,
    message: typeof detail === "string" ? detail : "Something went wrong on our side. Try again in a minute.",
  };
}

export type WaitlistEntry = {
  id: number;
  name: string;
  email: string;
  os: OsId[];
  created_at: string | null;
  updated_at: string | null;
  joins: number;
};

export type WaitlistResponse = {
  total: number;
  all: number;
  last_7_days: number;
  by_os: Record<OsId, number>;
  entries: WaitlistEntry[];
  limit: number;
  offset: number;
};
