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

/** One desktop app connected right now over the device link, or (in
 * `devices_seen`) one that connected at some point, with what it reported. */
export type AdminDevice = {
  device_id: string;
  name: string;
  platform: string;
  transport?: string;
  version: string;
  os_version: string;
  arch: string;
  connected_for_s?: number;
  quiet_for_s?: number;
  first_seen_at?: string | null;
  last_seen_at?: string | null;
};

export type AdminUser = {
  id: string;
  email: string;
  display_name: string;
  /** Account approval state: pending → active (approved) → declined. Not presence. */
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
  /** Presence, right now: an open chat socket or a live device link. */
  online?: boolean;
  chat_connections?: number;
  devices?: AdminDevice[];
  devices_seen?: AdminDevice[];
  app_version?: string | null;
  platform?: string | null;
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

/** One turn of a conversation, in the same shape the PWA's own
 * `GET /conversations/{id}/messages` returns (the server reuses its formatter).
 * `interrupted` marks a turn that was sent but never answered (the app was
 * closed mid-reply): it has the user's text and an empty `response`. */
export type ConversationMessage = {
  id: number | string;
  query: string;
  response: string;
  created_at: string | null;
  interrupted?: boolean;
  /** What the person sees as aanya's answer when a helper finished the work. */
  outcome?: string | null;
  attachments?: MessageFile[];
  user_attachments?: MessageFile[];
};

export type MessageFile = {
  id: string;
  filename?: string;
  name?: string;
  content_type?: string;
  size?: number;
};

/** Fetch one of a user's files with the admin token and return a blob URL. */
export async function fetchUserFileBlob(
  userId: string,
  fileId: string,
  token: string,
): Promise<string | null> {
  try {
    const res = await fetch(
      `${AUTH_API}/admin/users/${encodeURIComponent(userId)}/files/${encodeURIComponent(fileId)}`,
      { cache: "no-store", headers: { Authorization: `Bearer ${token}` } },
    );
    if (!res.ok) return null;
    return URL.createObjectURL(await res.blob());
  } catch {
    return null;
  }
}

export type ConversationSummary = {
  id: string;
  title: string | null;
  source: string | null;
  updated_at: string | null;
  message_count: number;
  total_messages: number;
};

export type ConversationMessages = {
  user: AdminUser;
  conversation: ConversationSummary;
  messages: ConversationMessage[];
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
  method: "GET" | "POST" | "PUT" | "DELETE" = "GET",
  body?: unknown,
): Promise<AdminResult<T>> {
  let res: Response;
  try {
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    res = await fetch(`${AUTH_API}${path}`, {
      method,
      cache: "no-store",
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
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
    // The server sends Retry-After (seconds) with an honest reason; use it so
    // the person knows how long to wait instead of guessing "a few minutes".
    const secs = Number.parseInt(res.headers.get("Retry-After") ?? "", 10);
    const wait =
      Number.isFinite(secs) && secs > 0
        ? secs >= 90
          ? `about ${Math.ceil(secs / 60)} minutes`
          : `${secs} seconds`
        : "a few minutes";
    return {
      ok: false,
      kind: "rate_limit",
      status,
      message: `aanya is asking you to slow down. Try again in ${wait}.`,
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

/**
 * Read one of a user's conversations. Goes through `adminRequest`, so it keeps
 * the same no-store + error-mapping behaviour as every other admin call, and
 * nothing is persisted anywhere: the messages live only in React state.
 */
export function fetchConversationMessages(
  userId: string,
  conversationId: string,
  token: string,
): Promise<AdminResult<ConversationMessages>> {
  return adminRequest<ConversationMessages>(
    `/admin/users/${encodeURIComponent(userId)}/conversations/${encodeURIComponent(conversationId)}/messages`,
    token,
  );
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

export function formatDateTime(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function formatConfidence(value: number | null | undefined): string {
  if (typeof value !== "number" || Number.isNaN(value)) return "—";
  return value <= 1 ? `${Math.round(value * 100)}%` : String(value);
}

export function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max).trimEnd()}…` : text;
}

/** The approval state as a word. "active" is the stored value for an approved
 * account; it is shown as "Approved" so nobody reads it as "online". */
export function statusLabel(status: string): string {
  if (status === "active") return "Approved";
  return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Unknown";
}

export function platformLabel(platform?: string | null): string {
  switch ((platform || "").toLowerCase()) {
    case "darwin":
    case "mac":
    case "macos":
      return "Mac";
    case "win32":
    case "windows":
      return "Windows";
    case "linux":
      return "Linux";
    default:
      return platform || "";
  }
}

/** "2 min", "3 h", "5 d" — for how long a device has been connected or quiet. */
export function formatDurationShort(seconds?: number | null): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h`;
  return `${Math.round(seconds / 86400)} d`;
}

/** ids go into a URL path, so only accept what a uuid/slug could contain. */
export function isPlausibleUserId(id: string): boolean {
  return /^[A-Za-z0-9_-]{1,64}$/.test(id);
}

/** Same idea for conversation ids (uuid hex). Synthetic `day:` voice groups
 * contain a colon and are deliberately NOT plausible: the server can't read
 * them, so a `?conversation=day:…` link is ignored rather than shown as a 404. */
export function isPlausibleConversationId(id: string): boolean {
  return /^[A-Za-z0-9_-]{1,64}$/.test(id);
}
