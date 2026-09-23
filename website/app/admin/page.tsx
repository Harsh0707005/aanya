"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode, RefObject } from "react";
import SiteHeader from "@/components/SiteHeader";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import {
  DETAIL_PAGE_SIZE,
  PAGE_SIZE,
  adminRequest,
  formatConfidence,
  formatDate,
  isOwner,
  isPlausibleUserId,
  statusLabel,
  truncate,
} from "@/lib/admin";
import type {
  ActionResponse,
  AdminErrorKind,
  AdminUser,
  ConversationItem,
  MemoryItem,
  Paged,
  StatusFilter,
  UserDetail,
  UsersResponse,
} from "@/lib/admin";

/* -------------------------------------------------------------------------
   Types
   ------------------------------------------------------------------------- */

/** What the page as a whole is showing. Only "ready" ever renders user data. */
type Phase =
  | "checking"
  | "blocked"
  | "expired"
  | "forbidden"
  | "rate_limited"
  | "error"
  | "ready";

type ActionKind = "approve" | "decline";

type RowState = {
  busy?: ActionKind;
  confirm?: ActionKind;
  feedback?: { kind: "ok" | "error"; text: string };
};

type DetailState = {
  id: string;
  convOffset: number;
  memOffset: number;
  loading: boolean;
  data: UserDetail | null;
  error: string | null;
  notFound: boolean;
};

type Failure = { kind: AdminErrorKind; message: string };

const FILTERS: { value: StatusFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "pending", label: "Pending" },
  { value: "active", label: "Active" },
  { value: "declined", label: "Declined" },
];

const MEMORY_PREVIEW_CHARS = 280;
const FEEDBACK_MS = 6000;

/* -------------------------------------------------------------------------
   Small helpers
   ------------------------------------------------------------------------- */

function normalizeDetail(raw: UserDetail): UserDetail | null {
  if (!raw || typeof raw !== "object" || !raw.user) return null;
  const page = <T,>(p: Paged<T> | undefined): Paged<T> => ({
    total: typeof p?.total === "number" ? p.total : (p?.items?.length ?? 0),
    limit: typeof p?.limit === "number" && p.limit > 0 ? p.limit : DETAIL_PAGE_SIZE,
    offset: typeof p?.offset === "number" ? p.offset : 0,
    items: Array.isArray(p?.items) ? p.items : [],
  });
  return {
    ...raw,
    conversations: page<ConversationItem>(raw.conversations),
    memories: page<MemoryItem>(raw.memories),
  };
}

function setUrlUser(id: string | null): void {
  try {
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("user", id);
    else url.searchParams.delete("user");
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  } catch {
    /* history unavailable — the view still works, it just isn't linkable */
  }
}

function focusId(id: string): void {
  window.requestAnimationFrame(() => document.getElementById(id)?.focus());
}

function pluralUsers(n: number): string {
  return `${n} ${n === 1 ? "user" : "users"}`;
}

/* -------------------------------------------------------------------------
   Presentational pieces
   ------------------------------------------------------------------------- */

function StateCard({
  eyebrow,
  title,
  children,
  actions,
  live,
}: {
  eyebrow: string;
  title: string;
  children?: ReactNode;
  actions?: ReactNode;
  live?: "status" | "alert";
}) {
  return (
    <main id="main" className="auth-page">
      <div className="wrap auth-wrap">
        <div className="auth-card admin-state" role={live}>
          <p className="eyebrow">{eyebrow}</p>
          <h1>{title}</h1>
          {children ? <div className="auth-lede">{children}</div> : null}
          {actions ? <div className="admin-state-actions">{actions}</div> : null}
        </div>
      </div>
    </main>
  );
}

function StatusBadge({ status }: { status: string }) {
  const known = status === "pending" || status === "active" || status === "declined";
  return (
    <span className={`admin-badge admin-badge--${known ? status : "muted"}`}>
      {statusLabel(status)}
    </span>
  );
}

function RoleBadges({ user }: { user: AdminUser }) {
  if (isOwner(user)) return <span className="admin-badge admin-badge--role">Owner</span>;
  if (user.is_admin) return <span className="admin-badge admin-badge--role">Admin</span>;
  return null;
}

function Pager({
  label,
  offset,
  count,
  total,
  limit,
  busy,
  onPage,
}: {
  label: string;
  offset: number;
  count: number;
  total: number;
  limit: number;
  busy: boolean;
  onPage: (nextOffset: number) => void;
}) {
  if (total <= 0) return null;
  const from = count === 0 ? 0 : offset + 1;
  const to = Math.min(offset + count, total);
  return (
    <nav className="admin-pager" aria-label={label}>
      <p>
        Showing {from}–{to} of {total}
      </p>
      {total > limit ? (
        <div className="admin-pager-btns">
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => onPage(Math.max(0, offset - limit))}
            disabled={busy || offset <= 0}
          >
            Previous
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => onPage(offset + limit)}
            disabled={busy || offset + limit >= total}
          >
            Next
          </button>
        </div>
      ) : null}
    </nav>
  );
}

function ListSkeleton() {
  return (
    <div className="admin-list admin-skeleton" role="status" aria-live="polite">
      <span className="visually-hidden">Loading users…</span>
      {[0, 1, 2, 3].map((i) => (
        <div className="admin-skel-row" key={i} aria-hidden="true">
          <span className="admin-skel admin-skel--wide" />
          <span className="admin-skel admin-skel--mid" />
        </div>
      ))}
    </div>
  );
}

function UserRow({
  user,
  row,
  onOpen,
  onAsk,
  onCancel,
  onConfirm,
}: {
  user: AdminUser;
  row: RowState;
  onOpen: () => void;
  onAsk: (kind: ActionKind) => void;
  onCancel: (kind: ActionKind) => void;
  onConfirm: (kind: ActionKind) => void;
}) {
  const canApprove = user.status !== "active";
  const canDecline = user.status !== "declined";
  const meta: string[] = [`Signed up ${formatDate(user.created_at)}`];
  if (typeof user.session_count === "number") {
    meta.push(`${user.session_count} ${user.session_count === 1 ? "session" : "sessions"}`);
  }
  if (user.last_active_at) meta.push(`Last active ${formatDate(user.last_active_at)}`);

  let actions: ReactNode = null;
  if (!isOwner(user)) {
    if (row.confirm) {
      const verb = row.confirm === "approve" ? "Approve" : "Decline";
      actions = (
        <div className="admin-actions">
          <span className="admin-confirm-text">{verb} this user?</span>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            aria-label={`Yes, ${verb.toLowerCase()} ${user.email}`}
            onClick={() => onConfirm(row.confirm as ActionKind)}
          >
            Yes
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            autoFocus
            onClick={() => onCancel(row.confirm as ActionKind)}
          >
            Cancel
          </button>
        </div>
      );
    } else {
      actions = (
        <div className="admin-actions">
          {canApprove ? (
            <button
              type="button"
              id={`admin-act-${user.id}-approve`}
              className="btn btn-ghost btn-sm"
              aria-label={`Approve ${user.email}`}
              disabled={Boolean(row.busy)}
              onClick={() => onAsk("approve")}
            >
              {row.busy === "approve" ? "Approving…" : "Approve"}
            </button>
          ) : null}
          {canDecline ? (
            <button
              type="button"
              id={`admin-act-${user.id}-decline`}
              className="btn btn-ghost btn-sm"
              aria-label={`Decline ${user.email}`}
              disabled={Boolean(row.busy)}
              onClick={() => onAsk("decline")}
            >
              {row.busy === "decline" ? "Declining…" : "Decline"}
            </button>
          ) : null}
        </div>
      );
    }
  }

  return (
    <li className={row.busy ? "admin-row is-busy" : "admin-row"}>
      <button
        type="button"
        id={`admin-user-${user.id}`}
        className="admin-row-main"
        onClick={onOpen}
      >
        <span className="admin-row-top">
          <span className="admin-row-email">{user.email}</span>
          <StatusBadge status={user.status} />
          <RoleBadges user={user} />
        </span>
        {user.display_name ? <span className="admin-row-name">{user.display_name}</span> : null}
        <span className="admin-row-meta">{meta.join(" · ")}</span>
      </button>
      {actions}
      <p
        className={`admin-row-feedback${row.feedback ? ` is-${row.feedback.kind}` : ""}`}
        role="status"
        aria-live="polite"
      >
        {row.feedback?.text ?? ""}
      </p>
    </li>
  );
}

function MemoryRow({ memory }: { memory: MemoryItem }) {
  const [open, setOpen] = useState(false);
  const content = memory.content ?? "";
  const long = content.length > MEMORY_PREVIEW_CHARS;
  const shown = open || !long ? content : truncate(content, MEMORY_PREVIEW_CHARS);
  return (
    <li className="admin-item">
      <div className="admin-item-top">
        <span className="admin-badge admin-badge--role">{memory.type || "memory"}</span>
        {memory.archived ? <span className="admin-badge admin-badge--muted">Archived</span> : null}
        <span className="admin-item-meta">
          {formatDate(memory.created_at)} · confidence {formatConfidence(memory.confidence)}
        </span>
      </div>
      <p className="admin-memory-text">{shown}</p>
      {long ? (
        <button
          type="button"
          className="admin-link"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? "Show less" : "Show more"}
        </button>
      ) : null}
    </li>
  );
}

function DetailView({
  detail,
  headingRef,
  onBack,
  onPage,
  onRetry,
}: {
  detail: DetailState;
  headingRef: RefObject<HTMLHeadingElement | null>;
  onBack: () => void;
  onPage: (convOffset: number, memOffset: number) => void;
  onRetry: () => void;
}) {
  const { data, loading, error, notFound } = detail;
  const user = data?.user;
  const conv = data?.conversations;
  const mem = data?.memories;
  const stats = data?.stats ?? {
    conversations: conv?.total ?? 0,
    memories: mem?.total ?? 0,
    sessions: user?.session_count ?? 0,
  };

  return (
    <div className="admin-detail">
      <button type="button" className="btn btn-ghost btn-sm admin-back" onClick={onBack}>
        <span aria-hidden="true">←</span> Back to users
        <span className="admin-kbd" aria-hidden="true">
          Esc
        </span>
      </button>

      <header className="admin-detail-head">
        <p className="eyebrow">User</p>
        <h1 ref={headingRef} tabIndex={-1}>
          {user ? user.display_name || user.email : notFound ? "User not found" : "Loading user…"}
        </h1>
        {user ? (
          <p className="admin-detail-sub">
            {user.display_name ? <span>{user.email}</span> : null}
            <StatusBadge status={user.status} />
            <RoleBadges user={user} />
          </p>
        ) : null}
      </header>

      {error && !data ? (
        <div className="form-notice form-notice-error admin-notice" role="alert">
          <span>{error}</span>
          {!notFound ? (
            <button type="button" className="btn btn-ghost btn-sm" onClick={onRetry}>
              Try again
            </button>
          ) : null}
        </div>
      ) : null}

      {!data && !error ? (
        <div className="admin-list admin-skeleton" role="status" aria-live="polite">
          <span className="visually-hidden">Loading user…</span>
          {[0, 1, 2].map((i) => (
            <div className="admin-skel-row" key={i} aria-hidden="true">
              <span className="admin-skel admin-skel--wide" />
              <span className="admin-skel admin-skel--mid" />
            </div>
          ))}
        </div>
      ) : null}

      {data && user && conv && mem ? (
        <>
          {error ? (
            <div className="form-notice form-notice-error admin-notice" role="alert">
              <span>{error}</span>
              <button type="button" className="btn btn-ghost btn-sm" onClick={onRetry}>
                Try again
              </button>
            </div>
          ) : null}

          <dl className="admin-facts">
            <div>
              <dt>Signed up</dt>
              <dd>{formatDate(user.created_at)}</dd>
            </div>
            <div>
              <dt>Last active</dt>
              <dd>{user.last_active_at ? formatDate(user.last_active_at) : "—"}</dd>
            </div>
            {user.approved_at ? (
              <div>
                <dt>Approved</dt>
                <dd>{formatDate(user.approved_at)}</dd>
              </div>
            ) : null}
            {user.declined_at ? (
              <div>
                <dt>Declined</dt>
                <dd>{formatDate(user.declined_at)}</dd>
              </div>
            ) : null}
          </dl>

          <ul className="admin-tiles" aria-label="Totals">
            <li className="admin-tile">
              <span className="admin-tile-value">{stats.conversations}</span>
              <span className="admin-tile-label">Conversations</span>
            </li>
            <li className="admin-tile">
              <span className="admin-tile-value">{stats.memories}</span>
              <span className="admin-tile-label">Memories</span>
            </li>
            <li className="admin-tile">
              <span className="admin-tile-value">{stats.sessions}</span>
              <span className="admin-tile-label">Sessions</span>
            </li>
          </ul>

          <section className="admin-section" aria-labelledby="admin-conv-h" aria-busy={loading}>
            <div className="admin-section-head">
              <h2 id="admin-conv-h">Conversations</h2>
              <span className="admin-section-count">{conv.total}</span>
            </div>
            {conv.items.length === 0 ? (
              <p className="admin-empty admin-empty--inline">No conversations yet.</p>
            ) : (
              <ul className={loading ? "admin-items is-loading" : "admin-items"}>
                {conv.items.map((c) => (
                  <li className="admin-item" key={c.id}>
                    <p className="admin-item-title">{c.title?.trim() || "Untitled"}</p>
                    <p className="admin-item-meta">
                      {[
                        c.source || null,
                        `${c.message_count} ${c.message_count === 1 ? "message" : "messages"}`,
                        `Updated ${formatDate(c.updated_at)}`,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                  </li>
                ))}
              </ul>
            )}
            <Pager
              label="Conversation pages"
              offset={conv.offset}
              count={conv.items.length}
              total={conv.total}
              limit={conv.limit}
              busy={loading}
              onPage={(next) => onPage(next, mem.offset)}
            />
          </section>

          <section className="admin-section" aria-labelledby="admin-mem-h" aria-busy={loading}>
            <div className="admin-section-head">
              <h2 id="admin-mem-h">Memories</h2>
              <span className="admin-section-count">{mem.total}</span>
            </div>
            {mem.items.length === 0 ? (
              <p className="admin-empty admin-empty--inline">No memories yet.</p>
            ) : (
              <ul className={loading ? "admin-items is-loading" : "admin-items"}>
                {mem.items.map((m) => (
                  <MemoryRow memory={m} key={m.id} />
                ))}
              </ul>
            )}
            <Pager
              label="Memory pages"
              offset={mem.offset}
              count={mem.items.length}
              total={mem.total}
              limit={mem.limit}
              busy={loading}
              onPage={(next) => onPage(conv.offset, next)}
            />
          </section>
        </>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------
   Page
   ------------------------------------------------------------------------- */

export default function AdminPage() {
  const [phase, setPhase] = useState<Phase>("checking");
  const [phaseMessage, setPhaseMessage] = useState("");

  const [users, setUsers] = useState<AdminUser[]>([]);
  const [total, setTotal] = useState(0);
  const [filter, setFilter] = useState<StatusFilter>("all");
  const [offset, setOffset] = useState(0);
  const [listLoading, setListLoading] = useState(true);
  const [listNotice, setListNotice] = useState<string | null>(null);
  const [pendingCount, setPendingCount] = useState<number | null>(null);
  const [rows, setRows] = useState<Record<string, RowState>>({});
  const [flash, setFlash] = useState("");
  const [detail, setDetail] = useState<DetailState | null>(null);

  // Mutable bookkeeping that must not trigger renders.
  const tokenRef = useRef<string | null>(null);
  const startedRef = useRef(false);
  const deepLinkRef = useRef<string | null>(null);
  const viewRef = useRef<{ filter: StatusFilter; offset: number }>({ filter: "all", offset: 0 });
  const listReq = useRef(0);
  const pendingReq = useRef(0);
  const detailReq = useRef(0);
  const timers = useRef<Map<string, number>>(new Map());
  const flashTimer = useRef<number | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const lastSelected = useRef<string | null>(null);

  /* ---- row + flash state ---- */

  const patchRow = useCallback((id: string, next: RowState | null) => {
    setRows((prev) => {
      const copy = { ...prev };
      if (next) copy[id] = next;
      else delete copy[id];
      return copy;
    });
  }, []);

  const clearRowTimer = useCallback((id: string) => {
    const t = timers.current.get(id);
    if (t !== undefined) window.clearTimeout(t);
    timers.current.delete(id);
  }, []);

  const scheduleFeedbackClear = useCallback(
    (id: string) => {
      clearRowTimer(id);
      const t = window.setTimeout(() => {
        timers.current.delete(id);
        // Only clear a success note nobody has acted on since.
        setRows((prev) => {
          const row = prev[id];
          if (!row || row.busy || row.confirm || row.feedback?.kind !== "ok") return prev;
          const copy = { ...prev };
          delete copy[id];
          return copy;
        });
      }, FEEDBACK_MS);
      timers.current.set(id, t);
    },
    [clearRowTimer],
  );

  const showFlash = useCallback((text: string) => {
    if (flashTimer.current !== null) window.clearTimeout(flashTimer.current);
    setFlash(text);
    flashTimer.current = window.setTimeout(() => {
      flashTimer.current = null;
      setFlash("");
    }, FEEDBACK_MS + 1000);
  }, []);

  useEffect(() => {
    const t = timers.current;
    return () => {
      t.forEach((id) => window.clearTimeout(id));
      t.clear();
      if (flashTimer.current !== null) window.clearTimeout(flashTimer.current);
    };
  }, []);

  /* ---- auth-level failures replace the whole page and drop admin data ---- */

  const escalate = useCallback((res: Failure): boolean => {
    if (res.kind !== "unauthorized" && res.kind !== "forbidden") return false;
    if (res.kind === "unauthorized") {
      try {
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);
      } catch {
        /* storage unavailable */
      }
      tokenRef.current = null;
    }
    listReq.current++;
    detailReq.current++;
    setUsers([]);
    setTotal(0);
    setDetail(null);
    setRows({});
    setPendingCount(null);
    setFlash("");
    setPhase(res.kind === "unauthorized" ? "expired" : "forbidden");
    return true;
  }, []);

  /* ---- user detail ---- */

  const loadDetail = useCallback(
    async (id: string, convOffset: number, memOffset: number) => {
      const token = tokenRef.current;
      if (!token) return;
      const reqId = ++detailReq.current;
      setDetail((d) => (d && d.id === id ? { ...d, loading: true, error: null } : d));

      const qs = new URLSearchParams({
        conv_limit: String(DETAIL_PAGE_SIZE),
        conv_offset: String(convOffset),
        mem_limit: String(DETAIL_PAGE_SIZE),
        mem_offset: String(memOffset),
      });
      const res = await adminRequest<UserDetail>(
        `/admin/users/${encodeURIComponent(id)}?${qs.toString()}`,
        token,
      );
      if (reqId !== detailReq.current) return;

      if (!res.ok) {
        if (escalate(res)) return;
        setDetail((d) =>
          d && d.id === id
            ? { ...d, loading: false, error: res.message, notFound: res.kind === "not_found" }
            : d,
        );
        return;
      }
      const data = normalizeDetail(res.data);
      setDetail((d) => {
        if (!d || d.id !== id) return d;
        if (!data) {
          return { ...d, loading: false, error: "aanya sent back something unexpected. Try again." };
        }
        return { ...d, convOffset, memOffset, loading: false, data, error: null, notFound: false };
      });
    },
    [escalate],
  );

  const openUser = useCallback(
    (id: string) => {
      setDetail({
        id,
        convOffset: 0,
        memOffset: 0,
        loading: true,
        data: null,
        error: null,
        notFound: false,
      });
      setUrlUser(id);
      void loadDetail(id, 0, 0);
    },
    [loadDetail],
  );

  const closeUser = useCallback(() => {
    detailReq.current++;
    setDetail(null);
    setUrlUser(null);
  }, []);

  /* ---- user list ---- */

  const loadList = useCallback(
    async function load(
      nextFilter: StatusFilter,
      nextOffset: number,
      opts: { initial?: boolean; silent?: boolean; retried?: boolean } = {},
    ): Promise<void> {
      const token = tokenRef.current;
      if (!token) {
        setPhase("blocked");
        return;
      }
      const reqId = ++listReq.current;
      viewRef.current = { filter: nextFilter, offset: nextOffset };
      if (!opts.silent) {
        setFilter(nextFilter);
        setOffset(nextOffset);
        setListLoading(true);
        setListNotice(null);
        setRows({});
      }

      const qs = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(nextOffset) });
      if (nextFilter !== "all") qs.set("status", nextFilter);
      const res = await adminRequest<UsersResponse>(`/admin/users?${qs.toString()}`, token);
      if (reqId !== listReq.current) return;

      if (!res.ok) {
        if (escalate(res)) return;
        if (opts.initial) {
          setPhaseMessage(res.message);
          setPhase(res.kind === "rate_limit" ? "rate_limited" : "error");
          return;
        }
        setListLoading(false);
        setListNotice(res.message);
        if (!opts.silent) {
          setUsers([]);
          setTotal(0);
        }
        return;
      }

      const items = Array.isArray(res.data.users) ? res.data.users : [];
      const count = typeof res.data.total === "number" ? res.data.total : items.length;

      // The page we asked for fell off the end (e.g. the last row on it was
      // just approved out of this filter) — step back to the last real page.
      if (items.length === 0 && nextOffset > 0 && count > 0 && !opts.retried) {
        await load(nextFilter, Math.floor((count - 1) / PAGE_SIZE) * PAGE_SIZE, {
          ...opts,
          retried: true,
        });
        return;
      }

      setUsers(items);
      setTotal(count);
      setFilter(nextFilter);
      setOffset(nextOffset);
      setListLoading(false);
      setListNotice(null);
      if (opts.initial) setPhase("ready");

      // The "awaiting approval" chip: a second call, only after the list
      // succeeded, and its failure is non-fatal (the chip just hides).
      if (nextFilter === "pending") {
        setPendingCount(count);
      } else {
        const pid = ++pendingReq.current;
        void adminRequest<UsersResponse>("/admin/users?status=pending&limit=1", token).then((r) => {
          if (pid !== pendingReq.current) return;
          setPendingCount(r.ok && typeof r.data.total === "number" ? r.data.total : null);
        });
      }

      if (opts.initial && deepLinkRef.current) {
        const id = deepLinkRef.current;
        deepLinkRef.current = null;
        openUser(id);
      }
    },
    [escalate, openUser],
  );

  /* ---- mount: read the token; no token means no API call at all ---- */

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

    const wanted = new URLSearchParams(window.location.search).get("user");
    if (wanted && isPlausibleUserId(wanted)) deepLinkRef.current = wanted;

    void loadList("all", 0, { initial: true });
  }, [loadList]);

  /* ---- Esc closes the detail view; focus follows the selection ---- */

  const selectedId = detail?.id ?? null;

  useEffect(() => {
    if (!selectedId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) closeUser();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedId, closeUser]);

  useEffect(() => {
    if (selectedId) {
      lastSelected.current = selectedId;
      headingRef.current?.focus();
    } else if (lastSelected.current) {
      const id = lastSelected.current;
      lastSelected.current = null;
      focusId(`admin-user-${id}`);
    }
  }, [selectedId]);

  /* ---- row actions ---- */

  const runAction = async (user: AdminUser, kind: ActionKind) => {
    const token = tokenRef.current;
    if (!token) {
      setPhase("blocked");
      return;
    }
    clearRowTimer(user.id);
    patchRow(user.id, { busy: kind });

    const res = await adminRequest<ActionResponse>(
      `/admin/users/${encodeURIComponent(user.id)}/${kind}`,
      token,
      "POST",
    );
    if (!res.ok) {
      if (escalate(res)) return;
      patchRow(user.id, { feedback: { kind: "error", text: res.message } });
      return;
    }

    const serverStatus = res.data.user?.status;
    const newStatus =
      typeof serverStatus === "string" ? serverStatus : kind === "approve" ? "active" : "declined";
    setUsers((prev) => prev.map((u) => (u.id === user.id ? { ...u, status: newStatus } : u)));
    patchRow(user.id, {
      feedback: { kind: "ok", text: kind === "approve" ? "Approved — now active" : "Declined" },
    });
    scheduleFeedbackClear(user.id);

    // If the current filter is about to drop this row, say what happened
    // somewhere that survives the refetch.
    const { filter: f, offset: o } = viewRef.current;
    if (f !== "all" && f !== newStatus) {
      showFlash(
        kind === "approve"
          ? `Approved ${user.email} — now active.`
          : `Declined ${user.email}.`,
      );
    }
    focusId(`admin-user-${user.id}`);
    void loadList(f, o, { silent: true });
  };

  const askAction = (user: AdminUser, kind: ActionKind) => {
    clearRowTimer(user.id);
    patchRow(user.id, { confirm: kind });
  };

  const cancelAction = (user: AdminUser, kind: ActionKind) => {
    patchRow(user.id, null);
    focusId(`admin-act-${user.id}-${kind}`);
  };

  const retryInitial = () => {
    setPhase("checking");
    void loadList(viewRef.current.filter, viewRef.current.offset, { initial: true });
  };

  /* ---- render: gate first, data only in "ready" ---- */

  if (phase !== "ready") {
    let card: ReactNode;
    if (phase === "checking") {
      card = (
        <StateCard eyebrow="Admin" title="Loading users…" live="status">
          <p>Checking your access.</p>
          <div className="admin-skeleton admin-skeleton--card" aria-hidden="true">
            <span className="admin-skel admin-skel--wide" />
            <span className="admin-skel admin-skel--mid" />
          </div>
        </StateCard>
      );
    } else if (phase === "blocked" || phase === "expired") {
      card = (
        <StateCard
          eyebrow="Admin"
          title="You need to be an admin to see this page."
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
              : "Log in with an admin account to continue."}
          </p>
        </StateCard>
      );
    } else if (phase === "forbidden") {
      card = (
        <StateCard
          eyebrow="Admin"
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
    } else if (phase === "rate_limited") {
      card = (
        <StateCard
          eyebrow="Admin"
          title="aanya is asking you to slow down."
          actions={
            <button type="button" className="btn btn-primary" onClick={retryInitial}>
              Retry
            </button>
          }
        >
          <p>Too many requests came in. Give it a few minutes, then try again.</p>
        </StateCard>
      );
    } else {
      card = (
        <StateCard
          eyebrow="Admin"
          title="Couldn't load the users."
          live="alert"
          actions={
            <button type="button" className="btn btn-primary" onClick={retryInitial}>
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

  const summary =
    filter === "all" ? pluralUsers(total) : `${total} ${filter} ${total === 1 ? "user" : "users"}`;

  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <SiteHeader />

      <main id="main" className="admin-page">
        <div className="wrap">
          {detail ? (
            <DetailView
              detail={detail}
              headingRef={headingRef}
              onBack={closeUser}
              onPage={(c, m) => void loadDetail(detail.id, c, m)}
              onRetry={() => void loadDetail(detail.id, detail.convOffset, detail.memOffset)}
            />
          ) : (
            <>
              <header className="admin-head">
                <div>
                  <p className="eyebrow">Admin</p>
                  <h1>Users</h1>
                  <p className="admin-summary">
                    <span>{listLoading && users.length === 0 ? "Loading…" : summary}</span>
                    {pendingCount !== null && pendingCount > 0 && filter !== "pending" ? (
                      <button
                        type="button"
                        className="admin-chip"
                        onClick={() => void loadList("pending", 0)}
                      >
                        {pendingCount} awaiting approval
                      </button>
                    ) : null}
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => void loadList(filter, offset)}
                  disabled={listLoading}
                >
                  Refresh
                </button>
              </header>

              <div className="admin-toolbar" role="group" aria-label="Filter by status">
                {FILTERS.map((f) => (
                  <button
                    key={f.value}
                    type="button"
                    className="admin-filter"
                    aria-pressed={filter === f.value}
                    onClick={() => {
                      if (filter !== f.value) void loadList(f.value, 0);
                    }}
                  >
                    {f.label}
                  </button>
                ))}
              </div>

              <p className="admin-flash" role="status" aria-live="polite">
                {flash}
              </p>

              {listNotice ? (
                <div className="form-notice form-notice-error admin-notice" role="alert">
                  <span>{listNotice}</span>
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void loadList(filter, offset)}
                    disabled={listLoading}
                  >
                    Try again
                  </button>
                </div>
              ) : null}

              {listLoading && users.length === 0 ? (
                <ListSkeleton />
              ) : users.length > 0 ? (
                <ul
                  className={listLoading ? "admin-list is-loading" : "admin-list"}
                  aria-busy={listLoading}
                >
                  {users.map((u) => (
                    <UserRow
                      key={u.id}
                      user={u}
                      row={rows[u.id] ?? {}}
                      onOpen={() => openUser(u.id)}
                      onAsk={(k) => askAction(u, k)}
                      onCancel={(k) => cancelAction(u, k)}
                      onConfirm={(k) => void runAction(u, k)}
                    />
                  ))}
                </ul>
              ) : !listLoading && !listNotice ? (
                <div className="admin-list">
                  <p className="admin-empty">
                    {filter === "all" ? "No users yet." : "No users with this status."}
                  </p>
                </div>
              ) : null}

              <Pager
                label="User pages"
                offset={offset}
                count={users.length}
                total={total}
                limit={PAGE_SIZE}
                busy={listLoading}
                onPage={(next) => void loadList(filter, next)}
              />
            </>
          )}
        </div>
      </main>
    </>
  );
}
