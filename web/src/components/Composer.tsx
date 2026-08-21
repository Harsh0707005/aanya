"use client";

import { useEffect, useRef, useState } from "react";
import { formatFileSize, isImageAttachment } from "@/lib/format";
import type { StagedAttachment } from "@/lib/types";

export function focusComposer(): void {
  if (typeof window === "undefined") return;
  if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  document.querySelector<HTMLTextAreaElement>("#input")?.focus();
}

export function Composer({ staged, onStage, onRemove, onSubmit, busy, micSupported, recording, onMic }:
  { staged: StagedAttachment[]; onStage: (files: FileList | File[] | null) => void; onRemove: (id: string) => void; onSubmit: (text: string) => void; busy: boolean; micSupported: boolean; recording: boolean; onMic: () => void }) {
  const [text, setText] = useState("");
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  useEffect(() => { const el = inputRef.current; if (el) { el.style.height = "auto"; el.style.height = `${Math.min(el.scrollHeight, 140)}px`; } }, [text]);
  const submit = (e: React.FormEvent) => { e.preventDefault(); const value = text; setText(""); onSubmit(value); };
  return <form id="composer" onSubmit={submit}>
    <div id="attachment-strip" className="attachment-strip" hidden={!staged.length}>{staged.map((a) => <div className={`attachment-chip${a.uploading ? " uploading" : ""}`} key={a.localId}>
      <div className="att-thumb">{isImageAttachment({ content_type: a.file.type, filename: a.file.name }) && a.previewUrl ? <img src={a.previewUrl} alt=""/> : "⌁"}</div>
      <div className="att-meta"><span className="att-name">{a.file.name}</span><span className="att-size">{a.error || (a.uploading ? "Uploading…" : formatFileSize(a.file.size))}</span></div>
      <button className="att-remove" type="button" aria-label={`Remove ${a.file.name}`} onClick={() => onRemove(a.localId)}>×</button>
    </div>)}</div>
    <div className="composer-inner">
      <input id="file-input" ref={fileRef} type="file" multiple hidden onChange={(e) => { onStage(e.currentTarget.files); e.currentTarget.value = ""; }}
        accept="image/*,.pdf,.txt,.md,.markdown,.json,.csv,.xml,.yaml,.yml,.py,.js,.ts,.html,.css,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.zip,.log,.toml,.ini,.cfg,.env,.sh,.rb,.go,.rs,.java,.cpp,.c,.h,.php,.swift,.kt,.sql"/>
      <button id="attach-btn" className="icon-btn attach" type="button" aria-label="Attach files" disabled={busy} onClick={() => fileRef.current?.click()}><svg viewBox="0 0 24 24"><path d="M21.44 11.05 12.25 20.24a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 1 1 5.66 5.66l-9.2 9.19a2 2 0 1 1-2.83-2.83l8.49-8.48"/></svg></button>
      <button id="mic-btn" className={`icon-btn mic${micSupported ? "" : " hidden"}`} type="button" aria-label="Push to speak" aria-pressed={recording} hidden={!micSupported} disabled={busy} onClick={onMic}><svg viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 11a7 7 0 0 1-14 0M12 18v4M8 22h8"/></svg></button>
      <textarea id="input" ref={inputRef} rows={1} placeholder="Message aanya…" autoComplete="off" autoCapitalize="sentences" value={text} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !window.matchMedia("(pointer: coarse)").matches) { e.preventDefault(); e.currentTarget.form?.requestSubmit(); } }}/>
      <button id="send-btn" className="icon-btn primary" type="submit" aria-label="Send" disabled={busy}><svg viewBox="0 0 24 24"><path d="M22 2 11 13M22 2l-7 20-4-9-9-4 20-7z"/></svg></button>
    </div>
  </form>;
}
