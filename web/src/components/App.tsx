"use client";

import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { useAskStream } from "@/hooks/useAskStream";
import { useAttachments } from "@/hooks/useAttachments";
import { useConversations } from "@/hooks/useConversations";
import { useMic } from "@/hooks/useMic";
import { useWebSocket } from "@/hooks/useWebSocket";
import { api, apiRetry, isAuthError } from "@/lib/api";
import { chatReducer, hydrateHistory, newId } from "@/lib/chat";
import type { ChatAction } from "@/lib/chat";
import { stripMarkdownForSpeech } from "@/lib/activity";
import { initMermaid } from "@/lib/markdown";
import { clearLastConversation, getLastConversation, getSpeak, getToken, setLastConversation, setRememberedKeyboardHeight } from "@/lib/storage";
import type { AttachmentMeta, ChatMessage, ConnState, ConversationMessagesResponse, SseEvent, TaskEventLike, WsEvent } from "@/lib/types";
import { ActivityDrawer } from "./ActivityDrawer";
import { Chat } from "./Chat";
import { Composer, focusComposer } from "./Composer";
import { ConvoDrawer } from "./ConvoDrawer";
import { SettingsDialog } from "./SettingsDialog";
import { Topbar } from "./Topbar";

function speak(text: string) {
  if (!getSpeak() || !("speechSynthesis" in window)) return;
  try { window.speechSynthesis.cancel(); const utterance = new SpeechSynthesisUtterance(stripMarkdownForSpeech(text)); utterance.rate = 1.02; window.speechSynthesis.speak(utterance); } catch {}
}

export function App() {
  const [messages, dispatch] = useReducer((state: ChatMessage[], action: ChatAction) => chatReducer(state, action), []);
  const [connState, setConnState] = useState<ConnState>("idle");
  const [busy, setBusy] = useState(false); const [convoOpen, setConvoOpen] = useState(false); const [activityOpen, setActivityOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false); const [authHint, setAuthHint] = useState<string | null>(null);
  const [currentConversation, setCurrentConversation] = useState<string | number | null>(null);
  const [activity, setActivity] = useState<string[]>([]); const [tasks, setTasks] = useState<TaskEventLike[]>([]);
  const [buildInfo, setBuildInfo] = useState(""); const [buildStamp, setBuildStamp] = useState("");
  const appRef = useRef<HTMLDivElement>(null); const sendRef = useRef<(text: string) => void>(() => {});
  const { staged, stageFiles, remove, clear } = useAttachments();
  const notice = useCallback((text: string) => setActivity((x) => [...x, text]), []);
  const onAuthError = useCallback((message: string) => { setAuthHint(message); setSettingsOpen(true); }, []);
  const conversations = useConversations(onAuthError);
  const ask = useAskStream();

  const refreshTasks = useCallback(async () => {
    try { const body = await apiRetry<{ tasks?: TaskEventLike[] }>("/tasks"); setTasks(body.tasks || []); body.tasks?.forEach((task) => dispatch({ type: "ingest_task_snapshot", task })); } catch (err) { notice(`⚠ Couldn't refresh tasks: ${(err as Error).message}`); }
  }, [notice]);
  const handleTask = useCallback((event: TaskEventLike) => {
    dispatch({ type: "task_event", event });
    setTasks((previous) => { const id = String(event.task_id ?? event.id ?? ""); const index = previous.findIndex((t) => String(t.task_id ?? t.id) === id); return index < 0 ? [...previous, event] : previous.map((t, i) => i === index ? { ...t, ...event } : t); });
  }, []);
  const handleActivity = useCallback((text: string, taskId?: string | number) => { if (!text) return; setActivity((x) => [...x, text]); dispatch({ type: "activity", text, taskId: taskId == null ? null : String(taskId) }); }, []);
  const ws = useWebSocket({ onMessage: (event: WsEvent) => {
    if (event.type === "activity" || event.type === "task_log") handleActivity(String(event.text || event.message || ""), event.task_id);
    if (event.type === "task") handleTask(event as TaskEventLike);
    if (event.type === "snapshot") (event.tasks || []).forEach(handleTask);
  }, onOpen: () => setConnState((state) => state === "busy" ? state : "idle"), onClose: () => setConnState("error"), onErrorState: () => setConnState("error") });

  const ensureConversation = useCallback(async (firstText: string) => {
    if (currentConversation != null) return currentConversation;
    try { const created = await api<{ id: string | number }>("/conversations", { method: "POST", body: JSON.stringify({ title: firstText.slice(0, 100) }) }); setCurrentConversation(created.id); setLastConversation(created.id); void conversations.refresh(created.id); return created.id; } catch { return undefined; }
  }, [conversations, currentConversation]);

  const send = useCallback(async (rawText: string) => {
    const text = rawText.trim(); const attachmentMeta = staged.map((item) => item.meta).filter((item): item is AttachmentMeta => !!item);
    if (!text && !attachmentMeta.length) return;
    if (!getToken()) { setAuthHint("Enter your API token to send messages."); setSettingsOpen(true); return; }
    if (staged.some((a) => a.uploading)) return notice("⚠ wait for attachments to finish uploading.");
    const failed = staged.find((a) => a.error); if (failed) return notice(`⚠ ${failed.file.name} failed to attach: ${failed.error} — remove it before sending.`);
    const displayText = text || "(attached files)"; const pendingId = newId("a");
    dispatch({ type: "add_user", id: newId("u"), text: displayText, attachments: attachmentMeta });
    dispatch({ type: "add_pending_aanya", id: pendingId }); clear(); setBusy(true); setConnState("busy");
    const conversationId = await ensureConversation(displayText);
    void ask.send({ text: text || displayText, conversation_id: conversationId, attachments: attachmentMeta }, {
      onEvent: (event: SseEvent) => {
        if (event.type === "activity" && !ws.isLive()) handleActivity(event.text || "", event.task_id);
        if (event.type === "task") handleTask(event as TaskEventLike);
        if (event.type === "answer") { dispatch({ type: "answer", id: pendingId, text: event.answer || "", attachments: event.attachments, speak: false }); speak(event.answer || ""); setBusy(false); setConnState("idle"); void conversations.refresh(conversationId); }
        if (event.type === "error") { dispatch({ type: "error", id: pendingId, text: event.error || "something went wrong" }); setBusy(false); setConnState("error"); }
      },
      onDone: (answered) => { if (!answered) { dispatch({ type: "error", id: pendingId, text: "Connection closed before an answer arrived." }); setConnState("error"); } setBusy(false); },
      onFailure: (error, answered) => { if (!answered) { if (isAuthError(error)) onAuthError(error.message); dispatch({ type: "error", id: pendingId, text: error.message || "network error" }); setConnState("error"); } else { notice(`⚠ lost the live task feed (${error.message || "network error"}) — check the Tasks tab for the latest status.`); setConnState("idle"); } setBusy(false); },
    });
  }, [ask, clear, conversations, ensureConversation, handleActivity, handleTask, notice, onAuthError, staged, ws]);
  sendRef.current = (text) => { void send(text); };
  const mic = useMic({ onTranscribed: (text) => sendRef.current(text), onNotice: notice });

  const selectConversation = useCallback(async (id: string | number) => {
    setCurrentConversation(id); setLastConversation(id); setConvoOpen(false);
    try { const body = await apiRetry<ConversationMessagesResponse>(`/conversations/${id}/messages`); dispatch({ type: "hydrate", messages: hydrateHistory(body.messages || []) }); }
    catch (err) { dispatch({ type: "clear" }); notice(`Couldn't load this conversation: ${(err as Error).message}`); }
  }, [notice]);
  const newConversation = useCallback(() => { setCurrentConversation(null); clearLastConversation(); dispatch({ type: "clear" }); setConvoOpen(false); }, []);

  useEffect(() => {
    initMermaid();
    if ("caches" in window) void caches.keys().then((keys) => keys.forEach((k) => caches.delete(k)));
    if ("serviceWorker" in navigator) void navigator.serviceWorker.register("/sw.js?v=27").catch(() => {});
    const health = async () => { try { const h = await api<{ commit?: string; started_at?: string }>("/health"); const when = h.started_at ? new Date(h.started_at) : null; const parts = [h.commit && `build ${h.commit}`, when && `restarted ${when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`].filter(Boolean).join(" · "); setBuildInfo(parts); setBuildStamp(when ? when.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : ""); } catch {} };
    void health(); if (getToken()) { ws.connect(); void conversations.refresh(); const remembered = getLastConversation(); if (remembered) void selectConversation(remembered); } else { setAuthHint("Enter your API token to connect."); setSettingsOpen(true); }
    const onOnline = () => { ws.connect(); void conversations.refresh(); }; window.addEventListener("online", onOnline);
    const drop = (event: DragEvent) => { event.preventDefault(); appRef.current?.classList.remove("drag-over"); if (event.dataTransfer?.files) void stageFiles(event.dataTransfer.files); };
    const over = (event: DragEvent) => { event.preventDefault(); appRef.current?.classList.add("drag-over"); }; const leave = () => appRef.current?.classList.remove("drag-over");
    const app = appRef.current; app?.addEventListener("drop", drop); app?.addEventListener("dragover", over); app?.addEventListener("dragleave", leave);
    return () => { window.removeEventListener("online", onOnline); app?.removeEventListener("drop", drop); app?.removeEventListener("dragover", over); app?.removeEventListener("dragleave", leave); };
  }, [conversations.refresh, selectConversation, stageFiles, ws.connect]);

  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const updateInsets = () => {
      const keyboard = Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop);
      document.documentElement.style.setProperty("--kb-inset", `${keyboard}px`);
      document.documentElement.style.setProperty("--vv-top", `${viewport.offsetTop}px`);
      if (keyboard > 80) setRememberedKeyboardHeight(keyboard);
    };
    updateInsets();
    viewport.addEventListener("resize", updateInsets);
    viewport.addEventListener("scroll", updateInsets);
    return () => { viewport.removeEventListener("resize", updateInsets); viewport.removeEventListener("scroll", updateInsets); };
  }, []);

  return <div id="app" ref={appRef}>
    <div id="scrim" className={convoOpen || activityOpen ? "show" : ""} hidden={!convoOpen && !activityOpen} onClick={() => { setConvoOpen(false); setActivityOpen(false); }}/>
    <Topbar connState={connState} buildStamp={buildStamp} convoOpen={convoOpen} activityOpen={activityOpen} activityCount={activity.length} onConversations={() => setConvoOpen(!convoOpen)} onActivity={() => setActivityOpen(!activityOpen)} onSettings={() => { setAuthHint(null); setSettingsOpen(true); }}/>
    <ConvoDrawer open={convoOpen} conversations={conversations.conversations} activeId={currentConversation} loading={conversations.loading} loadingMore={conversations.loadingMore} hasMore={conversations.hasMore} error={conversations.error} onNew={newConversation} onSelect={selectConversation} onLoadMore={() => void conversations.loadMore()}/>
    <Chat messages={messages}/>
    <ActivityDrawer open={activityOpen} lines={activity} tasks={tasks} onClose={() => setActivityOpen(false)} onClear={() => setActivity([])} onRefresh={() => void refreshTasks()}/>
    <Composer staged={staged} onStage={(files) => void stageFiles(files)} onRemove={remove} onSubmit={(text) => void send(text)} busy={busy} micSupported={mic.supported} recording={mic.recording} onMic={mic.toggle}/>
    <SettingsDialog open={settingsOpen} authHint={authHint} buildInfo={buildInfo} onClose={() => setSettingsOpen(false)} onSaved={() => { setSettingsOpen(false); ws.connect({ force: true }); void conversations.refresh(currentConversation); focusComposer(); }}/>
  </div>;
}
