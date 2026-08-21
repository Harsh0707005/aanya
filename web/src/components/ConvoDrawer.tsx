"use client";

import { useRef } from "react";
import { relTime, shouldLoadMore } from "@/lib/convo";
import type { Conversation } from "@/lib/types";

export function ConvoDrawer({ open, conversations, activeId, loading, loadingMore, hasMore, error, onNew, onSelect, onLoadMore }:
  { open: boolean; conversations: Conversation[]; activeId: string | number | null; loading: boolean; loadingMore: boolean; hasMore: boolean; error: string | null; onNew: () => void; onSelect: (id: string | number) => void; onLoadMore: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  return <aside id="convo-drawer" className={open ? "open" : ""} aria-hidden={!open}>
    <div className="drawer-head"><strong>Conversations</strong><button id="convo-new" className="pill-btn" type="button" onClick={onNew}>+ New</button></div>
    <div id="convo-list" className="convo-list" ref={ref} onScroll={() => {
      const el = ref.current; if (el && hasMore && !loadingMore && shouldLoadMore(el.scrollHeight, el.scrollTop, el.clientHeight)) onLoadMore();
    }}>
      {loading && !conversations.length && <div className="convo-skeleton"><i className="skeleton"/><i className="skeleton"/><i className="skeleton"/></div>}
      {error && !conversations.length && <div className="convo-empty">{error}</div>}
      {!loading && !error && !conversations.length && <div className="convo-empty">No conversations yet.</div>}
      {conversations.map((c) => <button type="button" key={c.id} className={`convo-item${c.id === activeId ? " active" : ""}`} onClick={() => onSelect(c.id)}>
        <div className="ci-title">{c.title || "Untitled"}</div><div className="ci-meta">{c.message_count || 0} msg{c.message_count === 1 ? "" : "s"} · {relTime(c.updated_at)}</div>
      </button>)}
      {loadingMore && <div className="convo-more">Loading…</div>}
      {hasMore && !loadingMore && conversations.length > 0 && <div className="convo-more">Scroll for more</div>}
    </div>
  </aside>;
}
