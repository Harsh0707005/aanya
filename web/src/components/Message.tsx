"use client";

import { useEffect, useRef } from "react";
import { hydrateMermaid, renderMarkdownLite } from "@/lib/markdown";
import { isImageAttachment } from "@/lib/format";
import type { AttachmentMeta, ChatMessage } from "@/lib/types";
import { ThoughtsPanel } from "./ThoughtsPanel";

function Attachments({ attachments }: { attachments?: AttachmentMeta[] }) {
  if (!attachments?.length) return null;
  return <div className="msg-attachments">{attachments.map((a, i) => {
    const name = a.filename || a.name || "Attachment";
    return <div className="msg-attachment" key={`${a.id}-${i}`}>{isImageAttachment(a) && a.previewUrl ? <img src={a.previewUrl} alt={name}/> : <div className="att-icon">⌁</div>}<div className="att-label"><strong>{name}</strong></div></div>;
  })}</div>;
}

export function Message({ message }: { message: ChatMessage }) {
  const bubble = useRef<HTMLDivElement>(null);
  useEffect(() => { if (bubble.current && !message.pending && message.role === "aanya") void hydrateMermaid(bubble.current); }, [message.text, message.pending, message.role]);
  if (message.role === "user") return <div className="msg msg-user"><div className="msg-body"><Attachments attachments={message.attachments}/><div className="bubble">{message.text}</div></div></div>;
  if (message.role === "error") return <div className="msg msg-error"><div className="bubble">{message.text}</div></div>;
  return <div className="msg msg-aanya"><div className="msg-body">
    {message.thoughts && <ThoughtsPanel thoughts={message.thoughts}/>}
    {message.thoughts?.taskIds.length ? <div className="task-chips">{message.thoughts.taskIds.map((id) => <button className={`task-chip ${message.taskStatuses?.[id] || ""}`} key={id} type="button"><i className="tc-dot"/> {id}</button>)}</div> : null}
    <Attachments attachments={message.attachments}/>
    <div className={`bubble${message.background ? " bubble-bg-pending" : ""}`} ref={bubble}>
      {message.pending
        ? (message.background
          ? <span className="bg-pending">{message.text || "processing in background…"}</span>
          : <span className="typing"><i/><i/><i/></span>)
        : <span dangerouslySetInnerHTML={{ __html: renderMarkdownLite(message.text) }}/>}
    </div>
  </div></div>;
}
