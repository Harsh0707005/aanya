"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatMessage } from "@/lib/types";
import { dayKey, formatDatePill } from "@/lib/format";
import { Message } from "./Message";
import { isNearBottom } from "@/lib/scroll";

export function Chat({ messages }: { messages: ChatMessage[] }) {
  const chatRef = useRef<HTMLElement>(null);
  const nearBottomRef = useRef(true);
  const [showScrollBtn, setShowScrollBtn] = useState(false);
  const [datePill, setDatePill] = useState("");
  const [datePillVisible, setDatePillVisible] = useState(false);
  const hidePillTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pillRaf = useRef<number | null>(null);

  const updateScrollState = useCallback(() => {
    const el = chatRef.current;
    if (!el) return;
    const near = isNearBottom(el.scrollTop, el.clientHeight, el.scrollHeight);
    nearBottomRef.current = near;
    setShowScrollBtn(!near);
  }, []);

  const updateDatePill = useCallback(() => {
    const root = chatRef.current;
    if (!root) return;
    // At the newest position (bottom) there's nothing to orient to — hide.
    if (nearBottomRef.current) {
      if (hidePillTimer.current) { clearTimeout(hidePillTimer.current); hidePillTimer.current = null; }
      setDatePillVisible(false);
      return;
    }
    const nodes = root.querySelectorAll<HTMLElement>(".msg[data-created-at]");
    if (!nodes.length) {
      setDatePillVisible(false);
      return;
    }
    const top = root.getBoundingClientRect().top + 24;
    let bestEl: HTMLElement | null = null;
    let bestDist = Infinity;
    for (let i = 0; i < nodes.length; i++) {
      const node = nodes[i];
      const rect = node.getBoundingClientRect();
      const dist = Math.abs(rect.top - top);
      if (rect.bottom > top - 40 && dist < bestDist) {
        bestDist = dist;
        bestEl = node;
      }
    }
    const iso = bestEl ? bestEl.dataset.createdAt : undefined;
    if (!iso) {
      setDatePillVisible(false);
      return;
    }
    const label = formatDatePill(iso);
    if (!label) {
      setDatePillVisible(false);
      return;
    }
    setDatePill(label);
    setDatePillVisible(true);
    if (hidePillTimer.current) clearTimeout(hidePillTimer.current);
    hidePillTimer.current = setTimeout(() => setDatePillVisible(false), 700);
  }, []);

  useEffect(() => {
    const el = chatRef.current;
    if (!el) return;
    updateScrollState();
    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(updateScrollState);
      ro.observe(el);
    }
    return () => { ro?.disconnect(); if (pillRaf.current != null) cancelAnimationFrame(pillRaf.current); };
  }, [updateScrollState]);

  useEffect(() => {
    if (nearBottomRef.current) {
      chatRef.current?.scrollTo({ top: chatRef.current.scrollHeight, behavior: "smooth" });
    }
  }, [messages]);

  const onScroll = useCallback(() => {
    // One rAF per frame — setState on every scroll event is jank on iPhone.
    if (pillRaf.current != null) return;
    pillRaf.current = requestAnimationFrame(() => {
      pillRaf.current = null;
      updateScrollState();
      updateDatePill();
    });
  }, [updateScrollState, updateDatePill]);

  const scrollToBottom = useCallback(() => {
    chatRef.current?.scrollTo({ top: chatRef.current.scrollHeight, behavior: "smooth" });
  }, []);

  // Group key for tests / future day separators — also seeds the pill on mount.
  useEffect(() => {
    if (messages.some((m) => m.createdAt && dayKey(m.createdAt))) updateDatePill();
  }, [messages, updateDatePill]);

  return (
    <main id="chat" ref={chatRef} onScroll={onScroll}>
      <div
        id="date-pill"
        className={`date-pill${datePillVisible && datePill ? " visible" : ""}`}
        aria-hidden={!datePillVisible}
      >
        {datePill}
      </div>
      <div id="messages">
        {!messages.length ? (
          <div id="empty-state">
            <p>Ask aanya anything, or attach files for context.</p>
          </div>
        ) : (
          messages.map((message) => <Message key={message.id} message={message} />)
        )}
      </div>
      {showScrollBtn && (
        <button
          id="scroll-bottom-btn"
          type="button"
          aria-label="Scroll to bottom"
          title="Scroll to bottom"
          onClick={scrollToBottom}
        >
          <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
            <path
              d="M6 9l6 6 6-6"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </button>
      )}
    </main>
  );
}
