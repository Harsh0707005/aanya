"use client";

import { useEffect, useState } from "react";
import { fetchFileBlobUrl } from "@/lib/files";
import { formatMessageTime, isImageAttachment, isPdfAttachment } from "@/lib/format";
import { hydrateMermaid, renderMarkdownLite } from "@/lib/markdown";
import type { AttachmentMeta, ChatMessage } from "@/lib/types";
import { AttachmentModal } from "./AttachmentModal";
import { ThoughtsPanel } from "./ThoughtsPanel";

function PdfThumb({ url, name }: { url: string; name: string }) {
  return (
    <div className="att-pdf-thumb" aria-hidden="true">
      <object data={url} type="application/pdf" title={name}>
        <div className="att-icon att-icon-pdf">PDF</div>
      </object>
      <span className="att-pdf-badge">PDF</span>
    </div>
  );
}

function Attachments({ attachments }: { attachments?: AttachmentMeta[] }) {
  const [urls, setUrls] = useState<Record<string, string>>({});
  const [viewer, setViewer] = useState<{ att: AttachmentMeta; url: string } | null>(null);

  useEffect(() => {
    let cancelled = false;
    (attachments || []).forEach((a) => {
      const id = String(a.id || "");
      if (!id) return;
      if (a.previewUrl) {
        setUrls((prev) => (prev[id] ? prev : { ...prev, [id]: a.previewUrl! }));
        return;
      }
      if (!isImageAttachment(a) && !isPdfAttachment(a)) return;
      void fetchFileBlobUrl(id).then((url) => {
        if (!cancelled && url) setUrls((prev) => ({ ...prev, [id]: url }));
      });
    });
    return () => { cancelled = true; };
  }, [attachments]);

  if (!attachments?.length) return null;

  return (
    <>
      <div className="msg-attachments">
        {attachments.map((a, i) => {
          const name = a.filename || a.name || "Attachment";
          const id = String(a.id || i);
          const url = a.previewUrl || urls[String(a.id)] || "";
          const isImage = isImageAttachment(a);
          const isPdf = isPdfAttachment(a);
          const canOpen = !!(url && (isImage || isPdf));
          return (
            <button
              type="button"
              className={`msg-attachment${canOpen ? " clickable" : ""}${isPdf ? " is-pdf" : ""}${isImage ? " is-image" : ""}`}
              key={`${id}-${i}`}
              onClick={() => { if (canOpen) setViewer({ att: a, url }); }}
              disabled={!canOpen}
              aria-label={canOpen ? `Open ${name}` : name}
            >
              {isImage && url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img src={url} alt={name} />
              ) : isPdf && url ? (
                <PdfThumb url={url} name={name} />
              ) : (
                <div className={`att-icon${isPdf ? " att-icon-pdf" : ""}`}>{isPdf ? "PDF" : "⌁"}</div>
              )}
              <div className="att-label"><strong>{name}</strong></div>
            </button>
          );
        })}
      </div>
      {viewer && <AttachmentModal attachment={viewer.att} url={viewer.url} onClose={() => setViewer(null)} />}
    </>
  );
}

export function Message({ message }: { message: ChatMessage }) {
  const [bubbleEl, setBubbleEl] = useState<HTMLDivElement | null>(null);
  useEffect(() => {
    if (bubbleEl && !message.pending && message.role === "aanya") void hydrateMermaid(bubbleEl);
  }, [message.text, message.pending, message.role, bubbleEl]);

  if (message.role === "user") {
    const time = formatMessageTime(message.createdAt);
    return (
      <div className="msg msg-user" data-created-at={message.createdAt || undefined}>
        <div className="msg-body">
          <Attachments attachments={message.attachments} />
          <div className="bubble">{message.text}</div>
          {time && <div className="msg-time">{time}</div>}
        </div>
      </div>
    );
  }
  if (message.role === "error") return <div className="msg msg-error"><div className="bubble">{message.text}</div></div>;
  return (
    <div className="msg msg-aanya" data-created-at={message.createdAt || undefined}>
      <div className="msg-body">
        {message.thoughts && <ThoughtsPanel thoughts={message.thoughts} />}
        {message.thoughts?.taskIds.length ? (
          <div className="task-chips">
            {message.thoughts.taskIds.map((id) => (
              <button className={`task-chip ${message.taskStatuses?.[id] || ""}`} key={id} type="button">
                <i className="tc-dot" /> {id}
              </button>
            ))}
          </div>
        ) : null}
        <Attachments attachments={message.attachments} />
        <div className={`bubble${message.background ? " bubble-bg-pending" : ""}`} ref={setBubbleEl}>
          {message.pending
            ? (message.background
              ? <span className="bg-pending">{message.text || "processing in background…"}</span>
              : <span className="typing"><i /><i /><i /></span>)
            : <span dangerouslySetInnerHTML={{ __html: renderMarkdownLite(message.text) }} />}
        </div>
      </div>
    </div>
  );
}
