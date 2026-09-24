/**
 * Client for the aanya command-log stream (/admin/logs).
 *
 * The site is a static export, so this runs in the browser against the live
 * API. Rows live only in React state — nothing here touches localStorage /
 * sessionStorage / IndexedDB, and every request opts out of the HTTP cache.
 *
 * The stream is Server-Sent Events, but it is read with `fetch` rather than
 * `EventSource`: EventSource cannot send an Authorization header, and the
 * bearer token must not go in a URL.
 */

import { AUTH_API } from "@/lib/auth";
import { truncate } from "@/lib/admin";

export type LogScope = "device" | "server";

export type LogStreamState =
  | "idle"
  | "connecting"
  | "live"
  | "reconnecting"
  | "closed"
  | "error";

export type LogRow = {
  id: number;
  created_at: string;
  scope: LogScope | string;
  tool: string | null;
  status: string;
  duration_ms: number | null;
  device_id: string | null;
  device_name: string | null;
  user_id: string | null;
  /** Only present on admin responses. */
  user_email?: string | null;
  source: string | null;
  conversation_id: string | null;
  args_preview: string | null;
  message: string | null;
};

export type LogHello = { scope: LogScope | string; admin: boolean };

export type LogStreamErrorKind =
  | "network"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "rate_limit"
  | "unavailable"
  | "rejected";

export type LogStreamError = {
  kind: LogStreamErrorKind;
  status: number;
  message: string;
  /** Retrying cannot help (bad/expired token, not an admin, no such endpoint). */
  fatal: boolean;
};

export type OpenLogStreamOptions = {
  scope: LogScope;
  token: string;
  /** Resume after this row id (the highest one already seen). */
  afterId?: number;
  limit?: number;
  onFrame: (row: LogRow, backfill: boolean) => void;
  onHello?: (hello: LogHello) => void;
  onState?: (state: LogStreamState) => void;
  onError?: (error: LogStreamError) => void;
};

export const LOG_BACKFILL_LIMIT = 200;

/** Same mapping (and wording) as `adminRequest`, for a status with no JSON body. */
export function logHttpError(status: number): LogStreamError {
  if (status === 401) {
    return {
      kind: "unauthorized",
      status,
      message: "Your session has expired. Log in again.",
      fatal: true,
    };
  }
  if (status === 403) {
    return { kind: "forbidden", status, message: "This account isn't an admin.", fatal: true };
  }
  if (status === 404) {
    return {
      kind: "not_found",
      status,
      message: "The log stream isn't available on this server yet.",
      fatal: true,
    };
  }
  if (status === 429) {
    return {
      kind: "rate_limit",
      status,
      message: "aanya is asking you to slow down. Try again in a few minutes.",
      fatal: false,
    };
  }
  if (status >= 500) {
    return {
      kind: "unavailable",
      status,
      message: "aanya is having trouble right now. Try again in a moment.",
      fatal: false,
    };
  }
  return { kind: "rejected", status, message: "That request was not accepted.", fatal: true };
}

const NETWORK_ERROR: LogStreamError = {
  kind: "network",
  status: 0,
  message: "Could not reach aanya. Check your connection.",
  fatal: false,
};

/** Pull the JSON payloads out of one SSE event block; comment lines are dropped. */
function eventData(block: string): string | null {
  const parts: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (line === "" || line.startsWith(":")) continue;
    if (line.startsWith("data:")) parts.push(line.slice(5).replace(/^ /, ""));
    // `event:` / `id:` / `retry:` are not used by this server.
  }
  return parts.length > 0 ? parts.join("\n") : null;
}

function isRow(value: unknown): value is LogRow & { backfill?: boolean } {
  if (!value || typeof value !== "object") return false;
  const v = value as Record<string, unknown>;
  return typeof v.id === "number" && typeof v.created_at === "string";
}

/**
 * Open the stream once. There is no retry in here — the caller decides how to
 * reconnect (and from which `afterId`). Returns `close()`, which aborts the
 * fetch; no callback fires after it has been called.
 *
 * State flow: `connecting` → `live` (response OK) → `closed` (the server ended
 * the stream) or `error` (non-OK response / dropped connection). `onError`
 * always fires just before an `error`/`closed` caused by a failure.
 */
export function openLogStream(opts: OpenLogStreamOptions): () => void {
  const controller = new AbortController();
  let closed = false;

  const state = (s: LogStreamState) => {
    if (!closed) opts.onState?.(s);
  };
  const fail = (error: LogStreamError) => {
    if (closed) return;
    opts.onError?.(error);
    opts.onState?.("error");
  };

  const qs = new URLSearchParams({
    scope: opts.scope,
    after_id: String(Math.max(0, Math.floor(opts.afterId ?? 0))),
    limit: String(opts.limit ?? LOG_BACKFILL_LIMIT),
  });

  const run = async () => {
    state("connecting");

    let res: Response;
    try {
      res = await fetch(`${AUTH_API}/admin/logs/stream?${qs.toString()}`, {
        headers: { Authorization: `Bearer ${opts.token}`, Accept: "text/event-stream" },
        cache: "no-store",
        signal: controller.signal,
      });
    } catch {
      fail(NETWORK_ERROR);
      return;
    }
    if (closed) return;
    if (!res.ok) {
      fail(logHttpError(res.status));
      return;
    }
    if (!res.body) {
      fail({ ...NETWORK_ERROR, message: "This browser can't read a live stream.", fatal: true });
      return;
    }

    state("live");

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    const handleBlock = (block: string) => {
      const data = eventData(block);
      if (data === null) return;
      let parsed: unknown;
      try {
        parsed = JSON.parse(data);
      } catch {
        return; // a malformed frame must not take the stream down
      }
      if (!parsed || typeof parsed !== "object") return;
      const obj = parsed as Record<string, unknown>;
      if (obj.type === "hello") {
        opts.onHello?.({
          scope: typeof obj.scope === "string" ? obj.scope : opts.scope,
          admin: obj.admin === true,
        });
        return;
      }
      if (isRow(parsed)) {
        const { backfill, ...row } = parsed;
        opts.onFrame(row as LogRow, backfill === true);
      }
    };

    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (closed) return;
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let match: RegExpExecArray | null;
        while ((match = /\r?\n\r?\n/.exec(buffer)) !== null) {
          const block = buffer.slice(0, match.index);
          buffer = buffer.slice(match.index + match[0].length);
          handleBlock(block);
        }
      }
    } catch {
      fail(NETWORK_ERROR);
      return;
    }
    // The server ended the stream cleanly (restart / deploy) — not a failure.
    state("closed");
  };

  void run();

  return () => {
    closed = true;
    controller.abort();
  };
}

/* ---- formatting ---- */

/** Local `HH:MM:SS` (24h) — the column the log is scanned by. */
export function formatLogTime(iso?: string | null): string {
  if (!iso) return "--:--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "--:--:--";
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/** A plain server line (lifecycle note) rather than a tool call. */
export function isInfoRow(row: LogRow): boolean {
  return row.status === "info" || (!row.tool && Boolean(row.message));
}

const KNOWN_STATUSES = new Set(["ok", "error", "refused", "info"]);

/** Modifier for the status badge; anything unexpected renders as muted. */
export function statusTone(status: string): string {
  return KNOWN_STATUSES.has(status) ? status : "other";
}

export function formatDuration(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} s`;
}

/** One-line text for the row body: the message for info rows, else the tool name. */
export function rowLabel(row: LogRow): string {
  if (isInfoRow(row)) return truncate((row.message ?? "").trim() || "(no message)", 400);
  return row.tool || "(unknown tool)";
}
