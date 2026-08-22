"use client";

import { useEffect } from "react";
import { formatFileSize, isImageAttachment, isPdfAttachment } from "@/lib/format";
import type { AttachmentMeta } from "@/lib/types";

export function AttachmentModal({
  attachment,
  url,
  onClose,
}: {
  attachment: AttachmentMeta;
  url: string;
  onClose: () => void;
}) {
  const name = attachment.filename || attachment.name || "Attachment";
  const isImage = isImageAttachment(attachment);
  const isPdf = isPdfAttachment(attachment);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = prev;
    };
  }, [onClose]);

  return (
    <div className="att-modal-scrim" role="dialog" aria-modal="true" aria-label={name} onClick={onClose}>
      <div className="att-modal" onClick={(e) => e.stopPropagation()}>
        <header className="att-modal-head">
          <div className="att-modal-title">
            <strong>{name}</strong>
            {attachment.size != null && <span className="att-modal-size">{formatFileSize(attachment.size)}</span>}
          </div>
          <button type="button" className="icon-btn att-modal-close" aria-label="Close" onClick={onClose}>
            <svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>
          </button>
        </header>
        <div className={`att-modal-body${isPdf ? " is-pdf" : ""}${isImage ? " is-image" : ""}`}>
          {isImage ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={url} alt={name} />
          ) : isPdf ? (
            <iframe src={url} title={name} />
          ) : (
            <div className="att-modal-fallback">
              <p>Preview not available for this file type.</p>
              <a href={url} download={name} className="text-btn">Download</a>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
