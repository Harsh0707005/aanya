"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import SiteHeader from "@/components/SiteHeader";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import { adminRequest } from "@/lib/admin";
import {
  formatDuration,
  formatLogTime,
  isInfoRow,
  openLogStream,
  rowLabel,
  statusTone,
} from "@/lib/logs";
import type { LogRow, LogScope, LogStreamError, LogStreamState } from "@/lib/logs";

/* -------------------------------------------------------------------------
   Types + constants
   ------------------------------------------------------------------------- */

/** What the page as a whole is showing. Only "ready" ever renders log rows. */
type Phase = "checking" | "blocked" | "expired" | "forbidden" | "error" | "ready";

type GateResponse = { scope?: string; rows?: unknown[]; latest_id?: number };

const SCOPES: { value: LogScope; label: string; hint?: string }[] = [
  { value: "device", label: "This device" },
  { value: "server", label: "Server", hint: "admin only" },
];

/** Keep the DOM bounded on a long-running tab; the oldest rows fall off first. */
const MAX_ROWS = 1000;
/** Frames arrive in bursts (the 200-row backfill) — render them in batches. */
const FLUSH_MS = 80;
const RECONNECT_DELAYS_MS = [1000, 2000, 5000];
/** Within this many px of the bottom counts as "at the bottom". */
const NEAR_BOTTOM_PX = 48;

const STATE_LABEL: Record<LogStreamState, string> = {
  idle: "Idle",
  connecting: "Connecting",
  live: "Live",
  reconnecting: "Reconnecting",
  closed: "Closed",
  error: "Disconnected",
};

/* -------------------------------------------------------------------------
   Presentational pieces
   ------------------------------------------------------------------------- */

function StateCard({
  title,
  children,
  actions,
  live,
}: {
  title: string;
  children?: ReactNode;
  actions?: ReactNode;
  live?: "status" | "alert";
}) {
  return (
    <main id="main" className="auth-page">
      <div className="wrap auth-wrap">
        <div className="auth-card admin-state" role={live}>
          <p className="eyebrow">Admin · Logs</p>
          <h1>{title}</h1>
          {children ? <div className="auth-lede">{children}</div> : null}
          {actions ? <div className="admin-state-actions">{actions}</div> : null}
        </div>
      </div>
    </main>
  );
}

function LogLine({ row }: { row: LogRow }) {
  const info = isInfoRow(row);
  const tone = statusTone(row.status);
  const where = [row.scope === "device" ? row.device_name : null, row.user_email]
    .filter((v): v is string => Boolean(v))
    .join(" · ");
  const duration = formatDuration(row.duration_ms);
  return (
    <li className={`logs-row logs-row--${tone}`}>
      <time className="logs-time" dateTime={row.created_at}>
        {formatLogTime(row.created_at)}
      </time>
      <span className={`logs-badge logs-badge--${row.scope === "server" ? "server" : "device"}`}>
        {row.scope}
      </span>
      {info ? (
        <span className="logs-message">{rowLabel(row)}</span>
      ) : (
        <span className="logs-tool">{rowLabel(row)}</span>
      )}
      <span className={`logs-badge logs-status logs-status--${tone}`}>{row.status || "unknown"}</span>
      {duration ? <span className="logs-duration">{duration}</span> : null}
      {where ? <span className="logs-where">{where}</span> : null}
      {!info && row.args_preview ? (
        <code className="logs-args" title={row.args_preview}>
          {row.args_preview}
        </code>
      ) : null}
    </li>
  );
}

/* -------------------------------------------------------------------------
   Page
   ------------------------------------------------------------------------- */

export default function AdminLogsPage() {
  const [phase, setPhase] = useState<Phase>("checking");
  const [phaseMessage, setPhaseMessage] = useState("");

  const [scope, setScope] = useState<LogScope>("device");
  const [rows, setRows] = useState<LogRow[]>([]);
  const [streamState, setStreamState] = useState<LogStreamState>("idle");
  const [notice, setNotice] = useState<string | null>(null);
  const [paused, setPaused] = useState(false);
  const [held, setHeld] = useState(0);
  const [following, setFollowing] = useState(true);
  /** Bumped to force a fresh connection (the "Reconnect" button). */
  const [nonce, setNonce] = useState(0);

  const tokenRef = useRef<string | null>(null);
  const startedRef = useRef(false);
  const maxIdRef = useRef(0);
  const seenRef = useRef<Set<number>>(new Set());
  const incomingRef = useRef<LogRow[]>([]);
  const heldRef = useRef<LogRow[]>([]);
  const flushTimer = useRef<number | null>(null);
  const pausedRef = useRef(false);
  const followRef = useRef(true);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  /* ---- rows: batch incoming frames; while paused, hold them instead ---- */

  const appendRows = useCallback((next: LogRow[]) => {
    if (next.length === 0) return;
    setRows((prev) => {
      const merged = prev.length === 0 ? next : prev.concat(next);
      return merged.length > MAX_ROWS ? merged.slice(merged.length - MAX_ROWS) : merged;
    });
  }, []);

  const flush = useCallback(() => {
    flushTimer.current = null;
    const batch = incomingRef.current;
    incomingRef.current = [];
    if (batch.length === 0) return;
    if (pausedRef.current) {
      heldRef.current = heldRef.current.concat(batch);
      if (heldRef.current.length > MAX_ROWS) {
        heldRef.current = heldRef.current.slice(heldRef.current.length - MAX_ROWS);
      }
      setHeld(heldRef.current.length);
    } else {
      appendRows(batch);
    }
  }, [appendRows]);

  const enqueue = useCallback(
    (row: LogRow) => {
      if (seenRef.current.has(row.id)) return; // a resume can replay the boundary row
      seenRef.current.add(row.id);
      if (row.id > maxIdRef.current) maxIdRef.current = row.id;
      incomingRef.current.push(row);
      if (flushTimer.current === null) {
        flushTimer.current = window.setTimeout(flush, FLUSH_MS);
      }
    },
    [flush],
  );

  const resetRows = useCallback(() => {
    if (flushTimer.current !== null) {
      window.clearTimeout(flushTimer.current);
      flushTimer.current = null;
    }
    incomingRef.current = [];
    heldRef.current = [];
    seenRef.current = new Set();
    maxIdRef.current = 0;
    setRows([]);
    setHeld(0);
  }, []);

  /** Auth-level failures replace the whole page and drop the rows. */
  const escalate = useCallback(
    (error: LogStreamError): boolean => {
      if (error.kind !== "unauthorized" && error.kind !== "forbidden") return false;
      if (error.kind === "unauthorized") {
        try {
          localStorage.removeItem(TOKEN_KEY);
          localStorage.removeItem(USER_KEY);
        } catch {
          /* storage unavailable */
        }
        tokenRef.current = null;
      }
      resetRows();
      setPhase(error.kind === "unauthorized" ? "expired" : "forbidden");
      return true;
    },
    [resetRows],
  );

  /* ---- gate: no token means no API call at all ---- */

  const runGate = useCallback(async () => {
    const token = tokenRef.current;
    if (!token) {
      setPhase("blocked");
      return;
    }
    setPhase("checking");
    // Probe with scope=server on purpose: this page is the ADMIN log view, so a
    // signed-in non-admin must land on the forbidden state rather than being let
    // into a device view here. scope=device is legitimately readable by any
    // signed-in user (the desktop app's own device-log panel uses it); it is
    // therefore NOT a valid admin gate. scope=server is the admin-only scope, so
    // a 403 here means exactly "not an admin".
    const res = await adminRequest<GateResponse>("/admin/logs?scope=server&limit=1", token);
    if (res.ok) {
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
      tokenRef.current = null;
      setPhase("expired");
    } else if (res.kind === "forbidden") {
      setPhase("forbidden");
    } else {
      setPhaseMessage(res.message);
      setPhase("error");
    }
  }, []);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;
    let token: string | null = null;
    try {
      token = localStorage.getItem(TOKEN_KEY);
    } catch {
      token = null;
    }
    if (!token) {
      setPhase("blocked");
      return;
    }
    tokenRef.current = token;
    void runGate();
  }, [runGate]);

  /* ---- the stream: one effect per (scope, reconnect-nonce) ---- */

  useEffect(() => {
    if (phase !== "ready") return;
    const token = tokenRef.current;
    if (!token) return;

    let cancelled = false;
    let close: (() => void) | null = null;
    let retryTimer: number | null = null;
    let attempt = 0;
    let lastError: LogStreamError | null = null;

    // A new scope (or a manual reconnect) starts from a clean slate.
    resetRows();
    setNotice(null);

    const connect = () => {
      lastError = null;
      close = openLogStream({
        scope,
        token,
        afterId: maxIdRef.current,
        onHello: () => {
          attempt = 0; // the server answered properly — start the backoff over
          setNotice(null);
        },
        onFrame: (row) => enqueue(row),
        onError: (error) => {
          lastError = error;
        },
        onState: (state) => {
          if (cancelled) return;
          if (state !== "closed" && state !== "error") {
            setStreamState(attempt > 0 && state === "connecting" ? "reconnecting" : state);
            return;
          }
          if (lastError?.fatal) {
            if (escalate(lastError)) return;
            setNotice(lastError.message);
            setStreamState("error");
            return;
          }
          // Dropped (or ended by a server restart): resume from the last row seen.
          const delay = RECONNECT_DELAYS_MS[Math.min(attempt, RECONNECT_DELAYS_MS.length - 1)];
          attempt += 1;
          setStreamState("reconnecting");
          setNotice(
            lastError
              ? `${lastError.message} Retrying in ${Math.round(delay / 1000)}s…`
              : `Stream ended. Reconnecting in ${Math.round(delay / 1000)}s…`,
          );
          retryTimer = window.setTimeout(() => {
            retryTimer = null;
            if (!cancelled) connect();
          }, delay);
        },
      });
    };
    connect();

    return () => {
      cancelled = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      close?.();
    };
  }, [phase, scope, nonce, enqueue, escalate, resetRows]);

  // Never leave a flush timer behind on unmount.
  useEffect(
    () => () => {
      if (flushTimer.current !== null) window.clearTimeout(flushTimer.current);
    },
    [],
  );

  /* ---- controls ---- */

  const changeScope = (next: LogScope) => {
    if (next === scope) return;
    pausedRef.current = false;
    setPaused(false);
    followRef.current = true;
    setFollowing(true);
    setStreamState("connecting");
    setScope(next);
  };

  const togglePause = () => {
    if (pausedRef.current) {
      pausedRef.current = false;
      setPaused(false);
      const backlog = heldRef.current;
      heldRef.current = [];
      setHeld(0);
      appendRows(backlog);
    } else {
      pausedRef.current = true;
      setPaused(true);
    }
  };

  const clearRows = () => {
    // Keep maxId + the seen set: after Clear a reconnect resumes with new rows
    // only instead of backfilling everything that was just cleared.
    if (flushTimer.current !== null) {
      window.clearTimeout(flushTimer.current);
      flushTimer.current = null;
    }
    incomingRef.current = [];
    heldRef.current = [];
    setRows([]);
    setHeld(0);
  };

  const jumpToLatest = () => {
    const el = scrollRef.current;
    if (!el) return;
    followRef.current = true;
    setFollowing(true);
    el.scrollTop = el.scrollHeight;
  };

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX;
    if (near !== followRef.current) {
      followRef.current = near;
      setFollowing(near);
    }
  };

  // Follow the newest row — but only while the reader is already at the bottom.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && followRef.current) el.scrollTop = el.scrollHeight;
  }, [rows]);

  /* ---- render: gate first, rows only in "ready" ---- */

  if (phase !== "ready") {
    let card: ReactNode;
    if (phase === "checking") {
      card = (
        <StateCard title="Checking your access…" live="status">
          <p>One moment.</p>
          <div className="admin-skeleton admin-skeleton--card" aria-hidden="true">
            <span className="admin-skel admin-skel--wide" />
            <span className="admin-skel admin-skel--mid" />
          </div>
        </StateCard>
      );
    } else if (phase === "blocked" || phase === "expired") {
      card = (
        <StateCard
          title="Sign in first"
          actions={
            <>
              <a className="btn btn-primary" href="/login">
                Log in
              </a>
              <a className="btn btn-ghost" href="/">
                Back to home
              </a>
            </>
          }
        >
          <p>
            {phase === "expired"
              ? "Your session expired or is no longer valid. Log in again with an admin account to continue."
              : "Log in with an admin account to see the logs."}
          </p>
        </StateCard>
      );
    } else if (phase === "forbidden") {
      card = (
        <StateCard
          title="You're signed in, but this account isn't an admin."
          actions={
            <>
              <a className="btn btn-primary" href="/login">
                Log in with another account
              </a>
              <a className="btn btn-ghost" href="/">
                Back to home
              </a>
            </>
          }
        >
          <p>This page is only for aanya admins. Nothing here is available to your account.</p>
        </StateCard>
      );
    } else {
      card = (
        <StateCard
          title="Couldn't load the logs."
          live="alert"
          actions={
            <button type="button" className="btn btn-primary" onClick={() => void runGate()}>
              Retry
            </button>
          }
        >
          <p>{phaseMessage || "Something went wrong. Try again in a moment."}</p>
        </StateCard>
      );
    }
    return (
      <>
        <a className="skip" href="#main">
          Skip to content
        </a>
        <SiteHeader />
        {card}
      </>
    );
  }

  const tone =
    streamState === "live"
      ? "live"
      : streamState === "connecting" || streamState === "reconnecting"
        ? "pending"
        : "off";
  const count = `${rows.length} ${rows.length === 1 ? "entry" : "entries"}`;

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="admin-page logs-page">
        <div className="wrap">
          <a className="btn btn-ghost btn-sm admin-back" href="/admin">
            <span aria-hidden="true">←</span> Users
          </a>

          <header className="admin-head">
            <div>
              <p className="eyebrow">Admin</p>
              <h1>Logs</h1>
              <p className="admin-summary">
                <span
                  className={`logs-pill logs-pill--${tone}`}
                  role="status"
                  aria-live="polite"
                >
                  <span className="logs-pill-dot" aria-hidden="true" />
                  {STATE_LABEL[streamState]}
                </span>
                <span aria-live="off">
                  {count}
                  {paused && held > 0 ? ` · ${held} new while paused` : ""}
                </span>
              </p>
            </div>
          </header>

          <div className="admin-toolbar logs-toolbar">
            <div className="logs-scopes" role="group" aria-label="Log scope">
              {SCOPES.map((s) => (
                <button
                  key={s.value}
                  type="button"
                  className="admin-filter"
                  aria-pressed={scope === s.value}
                  onClick={() => changeScope(s.value)}
                >
                  {s.label}
                  {s.hint ? <span className="logs-scope-hint"> · {s.hint}</span> : null}
                </button>
              ))}
            </div>
            <div className="logs-controls">
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                aria-pressed={paused}
                onClick={togglePause}
                title={
                  paused
                    ? "Show the entries that arrived while paused"
                    : "Stop adding entries to the view (the connection stays open)"
                }
              >
                {paused ? "Resume" : "Pause"}
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={clearRows}
                disabled={rows.length === 0 && held === 0}
              >
                Clear
              </button>
              {streamState === "error" || streamState === "closed" ? (
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => setNonce((n) => n + 1)}
                >
                  Reconnect
                </button>
              ) : null}
            </div>
          </div>

          <p className="logs-explain">
            {scope === "device"
              ? "Commands aanya ran on your own Mac, as they happen."
              : "Everything aanya ran on the server, across all users. Visible to admins only."}
          </p>

          {notice ? (
            <div className="form-notice form-notice-error admin-notice" role="alert">
              <span>{notice}</span>
            </div>
          ) : null}

          <div className="logs-frame">
            <div
              className="logs-scroll"
              ref={scrollRef}
              onScroll={onScroll}
              tabIndex={0}
              aria-label={scope === "device" ? "Device command log" : "Server command log"}
            >
              {rows.length === 0 ? (
                <p className="logs-empty">
                  {streamState === "live" ? "Waiting for activity…" : "No activity yet"}
                </p>
              ) : (
                <ol className="logs-list">
                  {rows.map((row) => (
                    <LogLine row={row} key={row.id} />
                  ))}
                </ol>
              )}
            </div>
            <div className="logs-follow">
              {following ? (
                <span className="logs-follow-state" aria-live="off">
                  <span className="logs-pill-dot" aria-hidden="true" /> Following latest
                </span>
              ) : (
                <button type="button" className="admin-link" onClick={jumpToLatest}>
                  Scrolled up — jump to latest ↓
                </button>
              )}
            </div>
          </div>
        </div>
      </main>
    </>
  );
}
