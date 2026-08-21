"use client";

import { useEffect, useRef } from "react";
import type { ChatMessage } from "@/lib/types";
import { Message } from "./Message";

export function Chat({ messages }: { messages: ChatMessage[] }) {
  const chatRef = useRef<HTMLElement>(null);
  useEffect(() => { chatRef.current?.scrollTo({ top: chatRef.current.scrollHeight, behavior: "smooth" }); }, [messages]);
  return <main id="chat" ref={chatRef}><div id="messages">
    {!messages.length ? <div id="empty-state"><p>Ask aanya anything, or attach files for context.</p></div> : messages.map((message) => <Message key={message.id} message={message}/>)}
  </div></main>;
}
