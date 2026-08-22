"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatMessage } from "@/lib/types";
import { Message } from "./Message";
import { isNearBottom } from "@/lib/scroll";

export function Chat({ messages }: { messages: ChatMessage[] }) {
  const chatRef = useRef<HTMLElement>(null);
  const nearBottomRef = useRef(true);
  const [showScrollBtn, setShowScrollBtn] = useState(false);

  const updateScrollState = useCallback(() => {
    const el = chatRef.current;
    if (!el) return;
    const near = isNearBottom(el.scrollTop, el.clientHeight, el.scrollHeight);
    nearBottomRef.current = near;
    setShowScrollBtn(!near);
  }, []);

  // Track scroll position; also re-evaluate on content-size changes (images
  // loading, fonts, etc.) so the button never stays stuck visible at bottom.
  useEffect(() => {
    const el = chatRef.current;
    if (!el) return;
    updateScrollState();
    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(updateScrollState);
      ro.observe(el);
    }
    return () => ro?.disconnect();
  }, [updateScrollState]);

  // Auto-follow new messages only while the user is already at/near the
  // bottom; if they've scrolled up, don't yank them down — the
  // scroll-to-bottom button appears instead.
  useEffect(() => {
    if (nearBottomRef.current) {
      chatRef.current?.scrollTo({ top: chatRef.current.scrollHeight, behavior: "smooth" });
    }
  }, [messages]);

  const scrollToBottom = useCallback(() => {
    chatRef.current?.scrollTo({ top: chatRef.current.scrollHeight, behavior: "smooth" });
  }, []);

  return (
    <main id="chat" ref={chatRef} onScroll={updateScrollState}>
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
