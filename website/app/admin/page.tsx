"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode, RefObject } from "react";
import { TOKEN_KEY, USER_KEY } from "@/lib/auth";
import {
  DETAIL_PAGE_SIZE,
  PAGE_SIZE,
  adminRequest,
  fetchConversationMessages,
  fetchUserFileBlob,
  formatConfidence,
  formatDate,
  formatDateTime,
  formatDurationShort,
  isOwner,
  isPlausibleConversationId,
  isPlausibleUserId,
  platformLabel,
  statusLabel,
  truncate,
} from "@/lib/admin";
import { Markdown } from "@/lib/markdown-lite";
import type {
  ActionResponse,
  AdminDevice,
  AdminErrorKind,
  AdminUser,
  ConversationItem,
  ConversationMessage,
  ConversationMessages,
  MemoryItem,
  MessageFile,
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

type ActionKind = "approve" | "decline" | "delete";

type RowState = {
  busy?: ActionKind;
  confirm?: ActionKind;
  /** What the admin has typed into the delete confirmation so far. */
  deleteText?: string;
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

type ConvState = {
  userId: string;
  id: string;
  /** Title from the list row we clicked (or null on a deep link) — shown until the server's arrives. */
  title: string | null;
  loading: boolean;
  data: ConversationMessages | null;
  error: string | null;
  notFound: boolean;
};

type Failure = { kind: AdminErrorKind; message: string };

const FILTERS: { value: StatusFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "pending", label: "Pending" },
  { value: "active", label: "Approved" },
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

/** Marker on history entries this page pushed, so "Back" inside the panel can
 * be the browser's own Back (keeps history tidy) when there is one to go to. */
const NAV_DEPTH_KEY = "aanyaAdminDepth";

function readUrl(): { user: string | null; conversation: string | null } {
  try {
    const params = new URLSearchParams(window.location.search);
    const u = params.get("user");
    const c = params.get("conversation");
    const user = u && isPlausibleUserId(u) ? u : null;
    // A conversation only means something inside a user.
    const conversation = user && c && isPlausibleConversationId(c) ? c : null;
    return { user, conversation };
  } catch {
    return { user: null, conversation: null };
  }
}

/** Reflect depth in the URL: `?user=<id>` and `?user=<id>&conversation=<id>`.
 * `push` adds a history entry (opening a level); `replace` rewrites the current one. */
function writeUrl(
  user: string | null,
  conversation: string | null,
  mode: "push" | "replace",
): void {
  try {
    const url = new URL(window.location.href);
    if (user) url.searchParams.set("user", user);
    else url.searchParams.delete("user");
    if (user && conversation) url.searchParams.set("conversation", conversation);
    else url.searchParams.delete("conversation");
    const target = url.pathname + url.search + url.hash;
    if (mode === "push") {
      const prev = window.history.state?.[NAV_DEPTH_KEY];
      const depth = (typeof prev === "number" ? prev : 0) + 1;
      window.history.pushState({ [NAV_DEPTH_KEY]: depth }, "", target);
    } else {
      window.history.replaceState({ [NAV_DEPTH_KEY]: 0 }, "", target);
    }
  } catch {
    /* history unavailable — the view still works, it just isn't linkable */
  }
}

function normalizeMessages(raw: ConversationMessages): ConversationMessages | null {
  if (!raw || typeof raw !== "object" || !raw.conversation) return null;
  const messages: ConversationMessage[] = Array.isArray(raw.messages)
    ? raw.messages.filter((m) => m && typeof m === "object")
    : [];
  return { ...raw, messages };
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

/** Presence right now: the app is running and signed in (chat socket) and/or
 * its computer is reachable for tools (device link). Distinct from the
 * approval state the StatusBadge shows. */
function OnlineBadge({ user }: { user: AdminUser }) {
  if (!user.online) return null;
  const devices = user.devices ?? [];
  const what = devices.length
    ? devices.map((d) => platformLabel(d.platform) || d.name).filter(Boolean).join(", ")
    : "app open";
  return (
    <span className="admin-badge admin-badge--online" title={`Connected now: ${what}`}>
      Online
    </span>
  );
}

/** "Mac · app 1.0.51 · macOS 15.6" from the newest device we know about. */
function deviceSummary(user: AdminUser): string | null {
  const d: AdminDevice | undefined = (user.devices && user.devices[0]) || (user.devices_seen && user.devices_seen[0]);
  if (!d) return null;
  const bits = [platformLabel(d.platform) || d.name, d.version ? `app ${d.version}` : null, d.os_version || null];
  return bits.filter(Boolean).join(" · ");
}

function DevicesSection({ user }: { user: AdminUser }) {
  const live = new Map((user.devices ?? []).map((d) => [d.device_id, d]));
  const seen = user.devices_seen ?? [];
  const ids = new Set<string>([...live.keys(), ...seen.map((d) => d.device_id)]);
  if (ids.size === 0) {
    return (
      <section className="admin-section" aria-labelledby="admin-dev-h">
        <div className="admin-section-head">
          <h2 id="admin-dev-h">Devices</h2>
          <span className="admin-section-count">0</span>
        </div>
        <p className="admin-empty admin-empty--inline">The desktop app has never connected for this account.</p>
      </section>
    );
  }
  const rows = [...ids].map((id) => {
    const l = live.get(id);
    const s = seen.find((d) => d.device_id === id);
    return { id, live: l, seen: s, d: (l ?? s) as AdminDevice };
  });
  return (
    <section className="admin-section" aria-labelledby="admin-dev-h">
      <div className="admin-section-head">
        <h2 id="admin-dev-h">Devices</h2>
        <span className="admin-section-count">{rows.length}</span>
      </div>
      <ul className="admin-items">
        {rows.map(({ id, live: l, seen: sn, d }) => (
          <li className="admin-item" key={id}>
            <div className="admin-item-top">
              <span className="admin-item-title">{d.name || id}</span>
              {l ? <span className="admin-badge admin-badge--online">Connected</span> : null}
            </div>
            <span className="admin-item-meta">
              {[
                platformLabel(d.platform) || null,
                d.version ? `app ${d.version}` : "app version unknown",
                d.os_version || null,
                d.arch || null,
                l ? `connected ${formatDurationShort(l.connected_for_s) || "just now"}` : null,
                !l && sn?.last_seen_at ? `last seen ${formatDateTime(sn.last_seen_at)}` : null,
                sn?.first_seen_at ? `first seen ${formatDate(sn.first_seen_at)}` : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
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
  onDeleteText,
}: {
  user: AdminUser;
  row: RowState;
  onOpen: () => void;
  onAsk: (kind: ActionKind) => void;
  onCancel: (kind: ActionKind) => void;
  onConfirm: (kind: ActionKind) => void;
  onDeleteText: (text: string) => void;
}) {
  const canApprove = user.status !== "active";
  const canDecline = user.status !== "declined";
  const meta: string[] = [`Signed up ${formatDate(user.created_at)}`];
  if (typeof user.session_count === "number") {
    meta.push(`${user.session_count} ${user.session_count === 1 ? "session" : "sessions"}`);
  }
  if (user.last_active_at) meta.push(`Last active ${formatDate(user.last_active_at)}`);
  const device = deviceSummary(user);
  if (device) meta.push(device);

  let actions: ReactNode = null;
  if (!isOwner(user)) {
    if (row.confirm === "delete") {
      const typed = (row.deleteText ?? "").trim().toLowerCase();
      const matches = typed === user.email.trim().toLowerCase();
      actions = (
        <div className="admin-actions admin-actions--delete">
          <span className="admin-confirm-text">
            Delete this account and everything stored for it — chats, memories, tasks, connected apps?
            This cannot be undone. Type the email to confirm.
          </span>
          <input
            type="email"
            className="admin-confirm-input"
            autoFocus
            placeholder={user.email}
            value={row.deleteText ?? ""}
            onChange={(e) => onDeleteText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && matches) onConfirm("delete");
              if (e.key === "Escape") onCancel("delete");
            }}
            aria-label={`Type ${user.email} to confirm deletion`}
          />
          <button
            type="button"
            className="btn btn-danger btn-sm"
            disabled={!matches || Boolean(row.busy)}
            onClick={() => onConfirm("delete")}
          >
            {row.busy === "delete" ? "Deleting…" : "Delete forever"}
          </button>
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => onCancel("delete")}>
            Cancel
          </button>
        </div>
      );
    } else if (row.confirm) {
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
          <button
            type="button"
            id={`admin-act-${user.id}-delete`}
            className="btn btn-ghost btn-sm admin-btn-danger"
            aria-label={`Delete ${user.email}`}
            disabled={Boolean(row.busy)}
            onClick={() => onAsk("delete")}
          >
            Delete
          </button>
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
          <OnlineBadge user={user} />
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

function Crumbs({ items }: { items: { label: string; onClick?: () => void }[] }) {
  return (
    <nav className="admin-crumbs" aria-label="Breadcrumb">
      <ol>
        {items.map((item, i) => (
          <li key={`${i}-${item.label}`}>
            {item.onClick ? (
              <button type="button" className="admin-crumb" onClick={item.onClick}>
                {item.label}
              </button>
            ) : (
              <span className="admin-crumb admin-crumb--current" aria-current="page">
                {item.label}
              </span>
            )}
          </li>
        ))}
      </ol>
    </nav>
  );
}

function FileChips({
  files,
  userId,
  label,
}: {
  files?: MessageFile[];
  userId: string;
  label: string;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const list = (files ?? []).filter((f) => f && f.id);
  if (list.length === 0) return null;
  const open = async (f: MessageFile) => {
    let token: string | null = null;
    try {
      token = localStorage.getItem(TOKEN_KEY);
    } catch {
      token = null;
    }
    if (!token) return;
    setBusy(f.id);
    setFailed(null);
    const url = await fetchUserFileBlob(userId, f.id, token);
    setBusy(null);
    if (!url) {
      setFailed(f.id);
      return;
    }
    const a = document.createElement("a");
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener";
    a.download = f.filename || f.name || "file";
    const image = (f.content_type || "").startsWith("image/") || f.content_type === "application/pdf";
    if (image) a.removeAttribute("download");
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60000);
  };
  return (
    <p className="admin-msg-text">
      <span className="admin-msg-who">{label} </span>
      {list.map((f) => (
        <button
          type="button"
          key={f.id}
          className="btn btn-ghost btn-sm"
          disabled={busy === f.id}
          onClick={() => void open(f)}
          title={failed === f.id ? "Could not load this file" : undefined}
        >
          {f.filename || f.name || "file"}
          {failed === f.id ? " (unavailable)" : ""}
        </button>
      ))}
    </p>
  );
}

function MessageTurn({ message, userId }: { message: ConversationMessage; userId: string }) {
  const when = formatDateTime(message.created_at);
  // What the person sees as aanya's answer: a finished helper's result replaces
  // the "started in the background" note the first message carries.
  const finalText = message.outcome?.trim() || message.response;
  return (
    <li className="admin-msg">
      <div className="admin-msg-turn admin-msg-turn--user">
        <p className="admin-msg-who">
          <span>User</span>
          <time dateTime={message.created_at ?? undefined}>{when}</time>
        </p>
        <p className="admin-msg-text">{message.query}</p>
        <FileChips files={message.user_attachments} userId={userId} label="Attached:" />
      </div>
      {message.interrupted ? (
        <div className="admin-msg-turn admin-msg-turn--note">
          <p className="admin-msg-text">
            Interrupted — aanya was closed before this was answered, so there is no reply.
          </p>
        </div>
      ) : (
        <div className="admin-msg-turn admin-msg-turn--aanya">
          <p className="admin-msg-who">
            <span>aanya</span>
            <time dateTime={message.created_at ?? undefined}>{when}</time>
          </p>
          {finalText?.trim() ? (
            <Markdown className="admin-msg-text admin-md" text={finalText} />
          ) : (
            <p className="admin-msg-text admin-msg-text--muted">No reply recorded.</p>
          )}
          <FileChips files={message.attachments} userId={userId} label="Files:" />
        </div>
      )}
    </li>
  );
}

function ConversationView({
  conv,
  userLabel,
  headingRef,
  onBackToUser,
  onBackToUsers,
  onRetry,
}: {
  conv: ConvState;
  userLabel: string;
  headingRef: RefObject<HTMLHeadingElement | null>;
  onBackToUser: () => void;
  onBackToUsers: () => void;
  onRetry: () => void;
}) {
  const { data, loading, error, notFound } = conv;
  const info = data?.conversation;
  const title = (info?.title ?? conv.title)?.trim() || (data || notFound ? "Untitled" : "Loading conversation…");
  const heading = notFound && !data ? "Conversation not found" : title;
  const messages = data?.messages ?? [];

  const meta: string[] = [];
  if (info) {
    if (info.source) meta.push(info.source);
    meta.push(`${info.message_count} ${info.message_count === 1 ? "message" : "messages"}`);
    if (info.updated_at) meta.push(`Updated ${formatDate(info.updated_at)}`);
  }

  return (
    <div className="admin-detail">
      <button type="button" className="btn btn-ghost btn-sm admin-back" onClick={onBackToUser}>
        <span aria-hidden="true">←</span> Back to {userLabel}
        <span className="admin-kbd" aria-hidden="true">
          Esc
        </span>
      </button>

      <Crumbs
        items={[
          { label: "Users", onClick: onBackToUsers },
          { label: userLabel, onClick: onBackToUser },
          { label: heading },
        ]}
      />

      <header className="admin-detail-head">
        <p className="eyebrow">Conversation</p>
        <h1 ref={headingRef} tabIndex={-1}>
          {heading}
        </h1>
        {meta.length > 0 ? <p className="admin-detail-sub">{meta.join(" · ")}</p> : null}
      </header>

      {error ? (
        <div className="form-notice form-notice-error admin-notice" role="alert">
          <span>{error}</span>
          {!notFound ? (
            <button type="button" className="btn btn-ghost btn-sm" onClick={onRetry}>
              Try again
            </button>
          ) : null}
        </div>
      ) : null}

      {loading && !data ? (
        <div className="admin-list admin-skeleton" role="status" aria-live="polite">
          <span className="visually-hidden">Loading messages…</span>
          {[0, 1, 2].map((i) => (
            <div className="admin-skel-row" key={i} aria-hidden="true">
              <span className="admin-skel admin-skel--wide" />
              <span className="admin-skel admin-skel--mid" />
            </div>
          ))}
        </div>
      ) : null}

      {data ? (
        messages.length === 0 ? (
          <p className="admin-empty admin-empty--inline">No messages</p>
        ) : (
          <ol className="admin-messages" aria-label="Messages">
            {messages.map((m, i) => (
              <MessageTurn message={m} userId={data.user.id} key={`${m.id}-${i}`} />
            ))}
          </ol>
        )
      ) : null}
    </div>
  );
}

function DetailView({
  detail,
  headingRef,
  onBack,
  onPage,
  onRetry,
  onOpenConversation,
}: {
  detail: DetailState;
  headingRef: RefObject<HTMLHeadingElement | null>;
  onBack: () => void;
  onPage: (convOffset: number, memOffset: number) => void;
  onRetry: () => void;
  onOpenConversation: (c: ConversationItem) => void;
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

      <Crumbs
        items={[
          { label: "Users", onClick: onBack },
          { label: user ? user.display_name || user.email : notFound ? "Not found" : "Loading…" },
        ]}
      />

      <header className="admin-detail-head">
        <p className="eyebrow">User</p>
        <h1 ref={headingRef} tabIndex={-1}>
          {user ? user.display_name || user.email : notFound ? "User not found" : "Loading user…"}
        </h1>
        {user ? (
          <p className="admin-detail-sub">
            {user.display_name ? <span>{user.email}</span> : null}
            <OnlineBadge user={user} />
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
            <div>
              <dt>App</dt>
              <dd>{deviceSummary(user) ?? "never connected"}</dd>
            </div>
            <div>
              <dt>Right now</dt>
              <dd>
                {user.online
                  ? `online — ${user.chat_connections ?? 0} app ${(user.chat_connections ?? 0) === 1 ? "window" : "windows"}, ${(user.devices ?? []).length} ${(user.devices ?? []).length === 1 ? "device" : "devices"} reachable`
                  : "offline"}
              </dd>
            </div>
          </dl>

          <DevicesSection user={user} />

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
                  <li className="admin-item admin-item--link" key={c.id}>
                    <button
                      type="button"
                      id={`admin-conv-${c.id}`}
                      className="admin-row-main"
                      onClick={() => onOpenConversation(c)}
                    >
                      <span className="admin-item-title">{c.title?.trim() || "Untitled"}</span>
                      <span className="admin-item-meta">
                        {[
                          c.source || null,
                          `${c.message_count} ${c.message_count === 1 ? "message" : "messages"}`,
                          `Updated ${formatDate(c.updated_at)}`,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </button>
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
  const [conv, setConv] = useState<ConvState | null>(null);

  // Mutable bookkeeping that must not trigger renders.
  const tokenRef = useRef<string | null>(null);
  const startedRef = useRef(false);
  const deepLinkRef = useRef<{ user: string; conversation: string | null } | null>(null);
  const viewRef = useRef<{ filter: StatusFilter; offset: number }>({ filter: "all", offset: 0 });
  const listReq = useRef(0);
  const pendingReq = useRef(0);
  const detailReq = useRef(0);
  const convReq = useRef(0);
  const detailRef = useRef<DetailState | null>(null);
  const convRef = useRef<ConvState | null>(null);
  const convHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const lastConv = useRef<string | null>(null);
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
    convReq.current++;
    setUsers([]);
    setTotal(0);
    setDetail(null);
    setConv(null);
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

  /** Show a user (state only — the URL is the caller's business). */
  const showUser = useCallback(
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
      void loadDetail(id, 0, 0);
    },
    [loadDetail],
  );

  /* ---- one conversation ---- */

  const loadConversation = useCallback(
    async (userId: string, convId: string) => {
      const token = tokenRef.current;
      if (!token) return;
      const reqId = ++convReq.current;
      setConv((c) => (c && c.id === convId && c.userId === userId ? { ...c, loading: true, error: null } : c));

      const res = await fetchConversationMessages(userId, convId, token);
      if (reqId !== convReq.current) return;

      if (!res.ok) {
        if (escalate(res)) return;
        setConv((c) =>
          c && c.id === convId && c.userId === userId
            ? { ...c, loading: false, error: res.message, notFound: res.kind === "not_found" }
            : c,
        );
        return;
      }
      const data = normalizeMessages(res.data);
      setConv((c) => {
        if (!c || c.id !== convId || c.userId !== userId) return c;
        if (!data) {
          return { ...c, loading: false, error: "aanya sent back something unexpected. Try again." };
        }
        return { ...c, loading: false, data, error: null, notFound: false };
      });
    },
    [escalate],
  );

  const showConversation = useCallback(
    (userId: string, convId: string, title: string | null) => {
      setConv({ userId, id: convId, title, loading: true, data: null, error: null, notFound: false });
      void loadConversation(userId, convId);
    },
    [loadConversation],
  );

  /** Make the on-screen state match the URL (deep link, Back/Forward, or an
   * in-panel "back" that rewrote the URL). The URL is the source of truth. */
  const syncFromUrl = useCallback(() => {
    if (!tokenRef.current) return;
    const { user, conversation } = readUrl();
    if (!user) {
      detailReq.current++;
      convReq.current++;
      setDetail(null);
      setConv(null);
      return;
    }
    if (detailRef.current?.id !== user) showUser(user);
    if (!conversation) {
      convReq.current++;
      setConv(null);
      return;
    }
    const cur = convRef.current;
    if (!cur || cur.id !== conversation || cur.userId !== user) {
      showConversation(user, conversation, null);
    }
  }, [showUser, showConversation]);

  const openUser = useCallback(
    (id: string) => {
      writeUrl(id, null, "push");
      showUser(id);
    },
    [showUser],
  );

  const openConversation = useCallback(
    (c: ConversationItem) => {
      const userId = detailRef.current?.id;
      if (!userId) return;
      writeUrl(userId, c.id, "push");
      showConversation(userId, c.id, c.title);
    },
    [showConversation],
  );

  /** Go up one level ("user" from a conversation, "users" from a user). When
   * the current history entry was pushed by this page, that is exactly the
   * browser's own Back; otherwise (deep link) rewrite the URL in place. */
  const goUp = useCallback(
    (to: "user" | "users") => {
      const target = to === "user" ? (detailRef.current?.id ?? readUrl().user) : null;
      const depth = window.history.state?.[NAV_DEPTH_KEY];
      if (typeof depth === "number" && depth > 0) {
        window.history.back(); // popstate -> syncFromUrl
        return;
      }
      writeUrl(target, null, "replace");
      syncFromUrl();
    },
    [syncFromUrl],
  );

  const closeUser = useCallback(() => goUp("users"), [goUp]);
  const closeConversation = useCallback(() => goUp("user"), [goUp]);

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
        const link = deepLinkRef.current;
        deepLinkRef.current = null;
        // The URL already says where we are — just show it, don't push again.
        showUser(link.user);
        if (link.conversation) showConversation(link.user, link.conversation, null);
      }
    },
    [escalate, showUser, showConversation],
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

    const wanted = readUrl();
    if (wanted.user) deepLinkRef.current = { user: wanted.user, conversation: wanted.conversation };

    void loadList("all", 0, { initial: true });
  }, [loadList]);

  /* ---- keep refs current, follow Back/Forward, Esc closes ONE level ---- */

  useEffect(() => {
    detailRef.current = detail;
    convRef.current = conv;
  }, [detail, conv]);

  useEffect(() => {
    const onPop = () => syncFromUrl();
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [syncFromUrl]);

  const selectedId = detail?.id ?? null;

  useEffect(() => {
    if (!selectedId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      // Esc on a conversation returns to the user, not all the way out.
      if (convRef.current) closeConversation();
      else closeUser();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedId, closeUser, closeConversation]);

  useEffect(() => {
    if (selectedId) {
      lastSelected.current = selectedId;
      if (!convRef.current) headingRef.current?.focus();
    } else if (lastSelected.current) {
      const id = lastSelected.current;
      lastSelected.current = null;
      focusId(`admin-user-${id}`);
    }
  }, [selectedId]);

  const convId = conv?.id ?? null;

  useEffect(() => {
    if (convId) {
      lastConv.current = convId;
      convHeadingRef.current?.focus();
    } else if (lastConv.current) {
      const id = lastConv.current;
      lastConv.current = null;
      // Back on the user view: land on the row we came from.
      window.requestAnimationFrame(() => {
        const row = document.getElementById(`admin-conv-${id}`);
        if (row) row.focus();
        else headingRef.current?.focus();
      });
    }
  }, [convId]);

  /* ---- row actions ---- */

  const runAction = async (user: AdminUser, kind: ActionKind) => {
    const token = tokenRef.current;
    if (!token) {
      setPhase("blocked");
      return;
    }
    clearRowTimer(user.id);
    patchRow(user.id, { busy: kind });

    if (kind === "delete") {
      const res = await adminRequest<ActionResponse>(
        `/admin/users/${encodeURIComponent(user.id)}`,
        token,
        "DELETE",
        { confirm: user.email },
      );
      if (!res.ok) {
        if (escalate(res)) return;
        patchRow(user.id, { busy: undefined, feedback: { kind: "error", text: res.message } });
        return;
      }
      setUsers((prev) => prev.filter((u) => u.id !== user.id));
      setTotal((t) => Math.max(0, t - 1));
      patchRow(user.id, null);
      showFlash(`Deleted ${user.email} and everything stored for that account.`);
      headingRef.current?.focus();
      const { filter: f, offset: o } = viewRef.current;
      void loadList(f, o, { silent: true });
      return;
    }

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
    patchRow(user.id, { confirm: kind, deleteText: "" });
  };

  const setDeleteText = (user: AdminUser, text: string) => {
    // Merge: patchRow replaces the whole row state, which would drop `confirm`.
    setRows((prev) => ({ ...prev, [user.id]: { ...(prev[user.id] ?? {}), deleteText: text } }));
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
        {card}
      </>
    );
  }

  const summary =
    filter === "all" ? pluralUsers(total) : `${total} ${filter} ${total === 1 ? "user" : "users"}`;

  return (
    <>

      <main id="main" className="admin-page">
        <div className="wrap">
          {detail && conv ? (
            <ConversationView
              conv={conv}
              userLabel={
                (conv.data?.user ?? detail.data?.user)?.display_name ||
                (conv.data?.user ?? detail.data?.user)?.email ||
                "user"
              }
              headingRef={convHeadingRef}
              onBackToUser={closeConversation}
              onBackToUsers={closeUser}
              onRetry={() => void loadConversation(conv.userId, conv.id)}
            />
          ) : detail ? (
            <DetailView
              detail={detail}
              headingRef={headingRef}
              onBack={closeUser}
              onPage={(c, m) => void loadDetail(detail.id, c, m)}
              onRetry={() => void loadDetail(detail.id, detail.convOffset, detail.memOffset)}
              onOpenConversation={openConversation}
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
                <div className="admin-head-actions">
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void loadList(filter, offset)}
                    disabled={listLoading}
                  >
                    Refresh
                  </button>
                </div>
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
                      onDeleteText={(t) => setDeleteText(u, t)}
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
