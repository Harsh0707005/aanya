"use client";

import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { getBaseUrl, getSpeak, getToken, setBaseUrl, setSpeak, setToken } from "@/lib/storage";

export function viewportDiagnostics(): string {
  if (typeof window === "undefined") return "";
  const vv = window.visualViewport;
  const probe = document.createElement("div");
  probe.style.cssText = "position:fixed;bottom:0;padding-bottom:env(safe-area-inset-bottom);visibility:hidden";
  document.body.appendChild(probe);
  const safeBottom = getComputedStyle(probe).paddingBottom;
  probe.remove();
  return [
    `inner ${window.innerWidth}x${window.innerHeight}`,
    `visualViewport ${vv ? `${Math.round(vv.width)}x${Math.round(vv.height)} top=${Math.round(vv.offsetTop)}` : "unavailable"}`,
    `100dvh ${window.innerHeight}`,
    `safe-area-inset-bottom ${safeBottom}`,
    `standalone ${Boolean(window.matchMedia("(display-mode: standalone)").matches || (navigator as Navigator & { standalone?: boolean }).standalone)}`,
    "shell v27",
  ].join("\n");
}

export function SettingsDialog({ open, authHint, buildInfo, onClose, onSaved }: { open: boolean; authHint: string | null; buildInfo: string; onClose: () => void; onSaved: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [token, setTokenValue] = useState(""); const [baseUrl, setBaseUrlValue] = useState(""); const [speak, setSpeakValue] = useState(false); const [limit, setLimit] = useState(1); const [diag, setDiag] = useState(false);
  useEffect(() => { const dialog = ref.current; if (!dialog) return; if (open && !dialog.open) { setTokenValue(getToken()); setBaseUrlValue(getBaseUrl()); setSpeakValue(getSpeak()); dialog.showModal(); if (getToken()) void api<{ limit?: number }>("/settings/coding-concurrency").then((r) => r.limit && setLimit(r.limit)).catch(() => {}); } if (!open && dialog.open) dialog.close(); }, [open]);
  const save = async () => { setToken(token.trim()); setBaseUrl(baseUrl.trim()); setSpeak(speak); if (token.trim()) await api<{ limit?: number }>("/settings/coding-concurrency", { method: "POST", body: JSON.stringify({ limit: Math.max(1, Math.min(10, limit)) }) }).catch(() => {}); if (!speak) window.speechSynthesis?.cancel(); onSaved(); };
  return <dialog id="settings-dialog" ref={ref} onClose={onClose}><form method="dialog" className="settings-form"><strong>Settings</strong>
    <p id="settings-auth-hint" className="settings-hint" hidden={!authHint}>{authHint}</p>
    <label className="field"><span>API token</span><input id="token-input" type="password" placeholder="AANYA_API_TOKEN" autoComplete="off" spellCheck={false} value={token} onChange={(e) => setTokenValue(e.target.value)}/></label>
    <label className="field"><span>Server URL <span className="hint">(blank = this page&apos;s origin)</span></span><input id="base-url-input" type="text" placeholder="https://aanya.example.com" autoComplete="off" spellCheck={false} value={baseUrl} onChange={(e) => setBaseUrlValue(e.target.value)}/></label>
    <label className="toggle-row"><span>Speak replies aloud</span><input id="speak-toggle" type="checkbox" checked={speak} onChange={(e) => setSpeakValue(e.target.checked)}/></label>
    <label className="field"><span>Max concurrent coding agents (Cursor / Claude)</span><input id="concurrency-input" type="number" min="1" max="10" step="1" value={limit} onChange={(e) => setLimit(Number(e.target.value) || 1)}/></label>
    <div className="settings-actions"><button id="settings-close" className="text-btn" type="button" autoFocus onClick={onClose}>Cancel</button><button id="settings-save" className="pill-btn primary" type="button" onClick={() => void save()}>Save</button></div>
    <p id="settings-build-info" className="settings-build-info" title="Tap for viewport diagnostics" onClick={() => setDiag(!diag)}>{buildInfo}</p><pre id="viewport-diag" className="viewport-diag" hidden={!diag}>{viewportDiagnostics()}</pre>
  </form></dialog>;
}
