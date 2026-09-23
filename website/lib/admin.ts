/**
 * Client helpers for the admin panel (/admin).
 *
 * The site is a static export, so everything here runs in the browser against
 * the live API. Admin data is only ever held in React state: it is never
 * written to localStorage / sessionStorage / IndexedDB and every request opts
 * out of the HTTP cache.
 */

import { AUTH_API } from "@/lib/auth";

export const PAGE_SIZE = 50;
export const DETAIL_PAGE_SIZE = 20;

export type UserStatus = "pending" | "active" | "declined";
export type StatusFilter = "all" | UserStatus;

export type AdminUser = {
  id: string;
  email: string;
  display_name: string;
  status: string;
  is_admin: boolean;
  is_owner?: boolean;
  created_at: string;
  updated_at?: string;
  last_active_at?: string | null;
  session_count?: number;
  approved_at?: string | null;
  declined_at?: string | null;
  approved_by?: string | null;
};

/**
 * The server's fixed owner pseudo-user id. `GET /admin/users` (the list) omits
 * `is_owner` from its rows (only `GET /admin/users/{id}` includes it), so the
 * owner row is identified by this id. The server refuses owner actions
 * regardless; this only keeps the UI from offering them.
 */
export const OWNER_USER_ID = "00000000-0000-0000-0000-000000000001";

export function isOwner(user: AdminUser): boolean {
  return user.is_owner === true || user.id === OWNER_USER_ID;
}

export type UsersResponse = {
  users: AdminUser[];
  total: number;
  limit: number;
  offset: number;
};

export type ConversationItem = {
  id: string;
  title: string | null;
  updated_at: string;
  source: string | null;
  message_count: number;
};

export type MemoryItem = {
  id: string;
  type: string;
  content: string;
  confidence: number | null;
  created_at: string;
  last_accessed_at?: string | null;
  access_count?: number;
  archived: boolean;
};

export type Paged<T> = {
  total: number;
  limit: number;
  offset: number;
  items: T[];
};

export type UserDetail = {
  user: AdminUser;
  stats?: { conversations: number; memories: number; sessions: number };
  conversations: Paged<ConversationItem>;
  memories: Paged<MemoryItem>;
};

export type ActionResponse = {
  ok?: boolean;
  event?: string;
  user?: Partial<AdminUser>;
};

export type AdminErrorKind =
  | "network"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "rate_limit"
  | "unavailable"
  | "rejected"
  | "unknown";

export type AdminResult<T> =
  | { ok: true; data: T }
  | { ok: false; kind: AdminErrorKind; status: number; message: string };

/** Server error bodies are `{"detail": "..."}` or `{"error": "..."}`. */
function serverMessage(payload: unknown): string {
  if (!payload || typeof payload !== "object") return "";
  const obj = payload as Record<string, unknown>;
  for (const key of ["error", "detail"] as const) {
    const value = obj[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim().slice(0, 240);
    }
  }
  return "";
}

/**
 * One request, one result. Never throws and never retries: the API locks an IP
 * out after a handful of invalid-auth attempts, so callers decide (from an
 * explicit user action) whether to call again.
 */
export async function adminRequest<T>(
  path: string,
  token: string,
  method: "GET" | "POST" = "GET",
): Promise<AdminResult<T>> {
  let res: Response;
  try {
    res = await fetch(`${AUTH_API}${path}`, {
      method,
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}` },
    });
  } catch {
    return {
      ok: false,
      kind: "network",
      status: 0,
      message: "Could not reach aanya. Check your connection and try again.",
    };
  }

  let payload: unknown = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }

  if (res.ok) {
    if (payload && typeof payload === "object") {
      return { ok: true, data: payload as T };
    }
    return {
      ok: false,
      kind: "unknown",
      status: res.status,
      message: "aanya sent back something unexpected. Try again in a moment.",
    };
  }

  const message = serverMessage(payload);
  const status = res.status;
  if (status === 401) {
    return {
      ok: false,
      kind: "unauthorized",
      status,
      message: "Your session has expired. Log in again.",
    };
  }
  if (status === 403) {
    return {
      ok: false,
      kind: "forbidden",
      status,
      message: "This account isn't an admin.",
    };
  }
  if (status === 404) {
    return {
      ok: false,
      kind: "not_found",
      status,
      message: message || "That user could not be found.",
    };
  }
  if (status === 429) {
    return {
      ok: false,
      kind: "rate_limit",
      status,
      message:
        "aanya is asking you to slow down. Try again in a few minutes.",
    };
  }
  if (status >= 500) {
    return {
      ok: false,
      kind: "unavailable",
      status,
      message: "aanya is having trouble right now. Try again in a moment.",
    };
  }
  return {
    ok: false,
    kind: "rejected",
    status,
    message: message || "That request was not accepted.",
  };
}

/* ---- formatting ---- */

export function formatDate(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

export function formatConfidence(value: number | null | undefined): string {
  if (typeof value !== "number" || Number.isNaN(value)) return "—";
  return value <= 1 ? `${Math.round(value * 100)}%` : String(value);
}

export function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max).trimEnd()}…` : text;
}

export function statusLabel(status: string): string {
  return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Unknown";
}

/** ids go into a URL path, so only accept what a uuid/slug could contain. */
export function isPlausibleUserId(id: string): boolean {
  return /^[A-Za-z0-9_-]{1,64}$/.test(id);
}
