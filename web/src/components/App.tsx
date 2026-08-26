"use client";

import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { useAskStream } from "@/hooks/useAskStream";
import { useAttachments } from "@/hooks/useAttachments";
import { useConversations } from "@/hooks/useConversations";
import { useWebSocket } from "@/hooks/useWebSocket";
import { api, apiRetry, isAuthError } from "@/lib/api";
import { BACKGROUND_PENDING_TEXT, BACKGROUND_STILL_WAITING_TEXT, chatReducer, hydrateHistory, newId } from "@/lib/chat";
import type { ChatAction } from "@/lib/chat";
import { stripMarkdownForSpeech } from "@/lib/activity";
import { stripAttachedFileBlocks } from "@/lib/markdown";
import { initMermaid } from "@/lib/markdown";
import { titleFromFirstText } from "@/lib/convo";
import { clearLastConversation, getLastConversation, getSpeak, getToken, setLastConversation, setRememberedKeyboardHeight } from "@/lib/storage";
import type { ApiError, AttachmentMeta, ChatMessage, ConnState, ConversationMessagesResponse, RawMessage, SseEvent, TaskEventLike, WsEvent } from "@/lib/types";
import { ActivityDrawer } from "./ActivityDrawer";
import { Chat } from "./Chat";
import { Composer, focusComposer } from "./Composer";
import { ConvoDrawer } from "./ConvoDrawer";
import { SettingsDialog } from "./SettingsDialog";
import { Topbar } from "./Topbar";

const RESYNC_POLL_MS = 3000;
const RESYNC_MAX_TRIES = 10;

function speak(text: string) {
  if (!getSpeak() || !("speechSynthesis" in window)) return;
  try { window.speechSynthesis.cancel(); const utterance = new SpeechSynthesisUtterance(stripMarkdownForSpeech(text)); utterance.rate = 1.02; window.speechSynthesis.speak(utterance); } catch {}
}

function normQuery(text: string | undefined | null): string {
  return stripAttachedFileBlocks(text || "").trim();
}

/** Newest exchange whose query matches the pending user text and has a reply. */
function findCompletedReply(rows: RawMessage[], userText: string): RawMessage | null {
  const want = normQuery(userText);
  if (!want) return null;
  for (let i = rows.length - 1; i >= 0; i--) {
    const q = normQuery(rows[i].query);
    if (!q) continue;
    if (q === want || q.includes(want) || want.includes(q)) {
      const resp = (rows[i].outcome || rows[i].response || "").trim();
      if (resp) return rows[i];
    }
  }
  return null;
}

interface PendingBackground {
  pendingId: string;
  conversationId: string | number;
  userText: string;
  tries: number;
  pollTimer: ReturnType<typeof setTimeout> | null;
}

export function App() {
  const [messages, dispatch] = useReducer((state: ChatMessage[], action: ChatAction) => chatReducer(state, action), []);
  const [connState, setConnState] = useState<ConnState>("idle");
  const [busy, setBusy] = useState(false); const [convoOpen, setConvoOpen] = useState(false); const [activityOpen, setActivityOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false); const [authHint, setAuthHint] = useState<string | null>(null);
  const [currentConversation, setCurrentConversation] = useState<string | number | null>(null);
  const [activity, setActivity] = useState<string[]>([]); const [tasks, setTasks] = useState<TaskEventLike[]>([]);
  const [buildInfo, setBuildInfo] = useState(""); const [buildStamp, setBuildStamp] = useState("");
  const appRef = useRef<HTMLDivElement>(null);
  const pendingBgRef = useRef<PendingBackground | null>(null);
  const resyncPendingRef = useRef<() => Promise<void>>(async () => {});
  const { staged, stageFiles, remove, clear } = useAttachments();
  const notice = useCallback((text: string) => setActivity((x) => [...x, text]), []);
  const onAuthError = useCallback((message: string) => { setAuthHint(message); setSettingsOpen(true); }, []);
  const conversations = useConversations(onAuthError);
  const ask = useAskStream();

  const clearPendingBg = useCallback(() => {
    const cur = pendingBgRef.current;
    if (cur?.pollTimer) clearTimeout(cur.pollTimer);
    pendingBgRef.current = null;
  }, []);

  const refreshTasks = useCallback(async () => {
    try {
      const body = await apiRetry<{ tasks?: TaskEventLike[] }>("/tasks");
      setTasks(body.tasks || []);
      (body.tasks || []).forEach((task) => {
        dispatch({ type: "ingest_task_snapshot", task });
        // Also mirror status/result through task_event so chat bubbles update
        // even when the user never received the live WS done frame.
        dispatch({ type: "task_event", event: task });
      });
    } catch (err) {
      notice(`⚠ Couldn't refresh tasks: ${(err as Error).message}`);
    }
  }, [notice]);

  const handleTask = useCallback((event: TaskEventLike) => {
    dispatch({ type: "task_event", event });
    // Rich snapshots also carry recent_activity — ingest those lines into
    // thoughts so reconnect/backfill isn't just a status chip.
    if (event.recent_activity?.length || event.activity?.length) {
      dispatch({ type: "ingest_task_snapshot", task: event });
    }
    const status = (event.status === "started" || event.status === "slow"
      || event.status === "reviewing" || event.status === "tool_failed")
      ? "running"
      : (event.status || "running");
    if (status === "done" && event.result) speak(String(event.result));
    setTasks((previous) => {
      const id = String(event.task_id ?? event.id ?? "");
      if (!id) return previous;
      const index = previous.findIndex((t) => String(t.task_id ?? t.id) === id);
      const merged: TaskEventLike = index < 0
        ? { ...event, id, task_id: id, status }
        : {
          ...previous[index],
          ...event,
          id,
          task_id: id,
          status,
          result: event.result !== undefined ? event.result : previous[index].result,
          error: event.error !== undefined ? event.error : previous[index].error,
          recent_activity: event.recent_activity?.length
            ? event.recent_activity
            : previous[index].recent_activity,
        };
      if (index < 0) return [...previous, merged];
      return previous.map((t, i) => (i === index ? merged : t));
    });
  }, []);

  const handleActivity = useCallback((text: string, taskId?: string | number) => {
    if (!text) return;
    setActivity((x) => [...x, text]);
    const tid = taskId == null ? null : String(taskId);
    dispatch({ type: "activity", text, taskId: tid });
    // Keep the Tasks-tab cards' recent_activity in sync with live logs so
    // opening the drawer doesn't look empty until a manual Refresh.
    if (tid) {
      setTasks((previous) => {
        const index = previous.findIndex((t) => String(t.task_id ?? t.id) === tid);
        if (index < 0) {
          return [...previous, {
            id: tid,
            task_id: tid,
            status: "running",
            current_step: text,
            recent_activity: [{ message: text }],
          }];
        }
        const prev = previous[index];
        const recent = [...(prev.recent_activity || [])];
        if (!recent.some((a) => a.message === text)) recent.push({ message: text });
        const next = {
          ...prev,
          current_step: text,
          recent_activity: recent.slice(-80),
        };
        return previous.map((t, i) => (i === index ? next : t));
      });
    }
  }, []);

  const applySnapshot = useCallback((snapshotTasks: TaskEventLike[], backfill?: Array<{ task_id?: string | number; message?: string }>) => {
    setTasks(snapshotTasks || []);
    const active = (snapshotTasks || []).filter((t) => {
      const s = t.status || "running";
      return s !== "done" && s !== "failed" && s !== "cancelled" && s !== "interrupted";
    });
    // Seed the Live tab from the snapshot / explicit backfill when empty so
    // returning to the app mid-task isn't a blank pane.
    setActivity((lines) => {
      if (lines.length) return lines;
      const seeded: string[] = [];
      if (active.length) seeded.push(`— reconnected — ${active.length} task(s) still running —`);
      const fromBackfill = (backfill || []).filter((e) => e?.message);
      if (fromBackfill.length) {
        fromBackfill.forEach((e) => {
          const id = e.task_id != null ? String(e.task_id) : "";
          seeded.push(id ? `[${id}] ${e.message}` : String(e.message));
        });
      } else {
        active.forEach((t) => {
          const id = String(t.task_id ?? t.id ?? "");
          (t.recent_activity || []).forEach((a) => {
            if (a?.message) seeded.push(id ? `[${id}] ${a.message}` : a.message);
          });
          if (!(t.recent_activity || []).length && t.current_step) {
            seeded.push(id ? `[${id}] ${t.current_step}` : t.current_step);
          }
        });
      }
      return seeded.length ? seeded : lines;
    });
    (snapshotTasks || []).forEach((task) => {
      dispatch({ type: "ingest_task_snapshot", task });
      dispatch({ type: "task_event", event: task });
    });
  }, []);

  const ws = useWebSocket({ onMessage: (event: WsEvent) => {
    if (event.type === "activity" || event.type === "task_log") {
      // Ignore handshake backfill frames if they somehow arrive as standalone
      // task_log events with backfill:true after we've already seeded — the
      // reducer dedupes by seenActivity / exact line match.
      handleActivity(String(event.text || event.message || ""), event.task_id);
    }
    if (event.type === "task") handleTask(event as TaskEventLike);
    if (event.type === "snapshot") applySnapshot(event.tasks || [], event.activity_backfill);
  }, onOpen: () => setConnState((state) => state === "busy" ? state : "idle"), onClose: () => setConnState("error"), onErrorState: () => setConnState("error") });

  const resolvePendingAnswer = useCallback((pendingId: string, conversationId: string | number | undefined, text: string, attachments?: AttachmentMeta[]) => {
    clearPendingBg();
    dispatch({ type: "answer", id: pendingId, text, attachments, speak: false });
    speak(text);
    setBusy(false);
    setConnState("idle");
    if (conversationId != null) void conversations.refresh(conversationId);
  }, [clearPendingBg, conversations]);

  const resyncPending = useCallback(async () => {
    const pending = pendingBgRef.current;
    if (!pending) return;
    const { pendingId, conversationId, userText } = pending;
    try {
      const body = await apiRetry<ConversationMessagesResponse>(`/conversations/${conversationId}/messages`);
      // Stale if a newer send replaced the pending tracker.
      if (pendingBgRef.current?.pendingId !== pendingId) return;
      const reply = findCompletedReply(body.messages || [], userText);
      if (reply) {
        const text = stripAttachedFileBlocks(reply.outcome || reply.response || "");
        resolvePendingAnswer(pendingId, conversationId, text, reply.attachments);
        return;
      }
      if (body.processing) {
        // Still in-flight — keep the soft pending state and poll again.
        dispatch({ type: "background_pending", id: pendingId, text: BACKGROUND_PENDING_TEXT });
        setBusy(true);
        setConnState("busy");
      } else if (pending.tries >= RESYNC_MAX_TRIES) {
        dispatch({ type: "background_pending", id: pendingId, text: BACKGROUND_STILL_WAITING_TEXT });
        setBusy(false);
        setConnState("idle");
        return;
      }
    } catch {
      if (pendingBgRef.current?.pendingId !== pendingId) return;
      if (pending.tries >= RESYNC_MAX_TRIES) {
        dispatch({ type: "background_pending", id: pendingId, text: BACKGROUND_STILL_WAITING_TEXT });
        setBusy(false);
        setConnState("idle");
        return;
      }
    }
    if (pendingBgRef.current?.pendingId !== pendingId) return;
    const cur = pendingBgRef.current;
    if (!cur) return;
    if (cur.pollTimer) clearTimeout(cur.pollTimer);
    cur.tries += 1;
    if (cur.tries > RESYNC_MAX_TRIES) {
      dispatch({ type: "background_pending", id: pendingId, text: BACKGROUND_STILL_WAITING_TEXT });
      setBusy(false);
      setConnState("idle");
      return;
    }
    cur.pollTimer = setTimeout(() => { void resyncPending(); }, RESYNC_POLL_MS);
  }, [resolvePendingAnswer]);

  const markBackgroundPending = useCallback((pendingId: string, conversationId: string | number | undefined, userText: string) => {
    dispatch({ type: "background_pending", id: pendingId, text: BACKGROUND_PENDING_TEXT });
    setBusy(true);
    setConnState("busy");
    if (conversationId == null) return;
    if (pendingBgRef.current?.pollTimer) clearTimeout(pendingBgRef.current.pollTimer);
    pendingBgRef.current = { pendingId, conversationId, userText, tries: 0, pollTimer: null };
    void resyncPending();
  }, [resyncPending]);

  const ensureConversation = useCallback(async (firstText: string) => {
    if (currentConversation != null) return currentConversation;
    try { const created = await api<{ id: string | number }>("/conversations", { method: "POST", body: JSON.stringify({ title: titleFromFirstText(firstText) }) }); setCurrentConversation(created.id); setLastConversation(created.id); void conversations.refresh(created.id); return created.id; } catch { return undefined; }
  }, [conversations, currentConversation]);

  const send = useCallback(async (rawText: string) => {
    const text = rawText.trim(); const attachmentMeta = staged.map((item) => item.meta).filter((item): item is AttachmentMeta => !!item);
    if (!text && !attachmentMeta.length) return;
    if (!getToken()) { setAuthHint("Enter your API token to send messages."); setSettingsOpen(true); return; }
    if (staged.some((a) => a.uploading)) return notice("⚠ wait for attachments to finish uploading.");
    const failed = staged.find((a) => a.error); if (failed) return notice(`⚠ ${failed.file.name} failed to attach: ${failed.error} — remove it before sending.`);
    // Guard against duplicate sends while a background-pending reply is unresolved.
    if (busy || pendingBgRef.current) return;
    const displayText = text || "(attached files)"; const pendingId = newId("a");
    dispatch({ type: "add_user", id: newId("u"), text: displayText, attachments: attachmentMeta });
    dispatch({ type: "add_pending_aanya", id: pendingId }); clear(); setBusy(true); setConnState("busy");
    const conversationId = await ensureConversation(displayText);
    void ask.send({ text: text || displayText, conversation_id: conversationId, attachments: attachmentMeta }, {
      onEvent: (event: SseEvent) => {
        if (event.type === "activity" && !ws.isLive()) handleActivity(event.text || "", event.task_id);
        if (event.type === "task") handleTask(event as TaskEventLike);
        if (event.type === "answer") {
          resolvePendingAnswer(pendingId, conversationId, event.answer || "", event.attachments);
        }
        if (event.type === "error") {
          clearPendingBg();
          dispatch({ type: "error", id: pendingId, text: event.error || "something went wrong" });
          setBusy(false);
          setConnState("error");
        }
      },
      onDone: (answered) => {
        if (!answered) {
          // Stream ended with no answer — typically iOS suspend / network cut.
          // Server work continues; show soft pending + resync instead of "load failed".
          markBackgroundPending(pendingId, conversationId, displayText);
          return;
        }
        setBusy(false);
      },
      onFailure: (error, answered) => {
        if (!answered) {
          if (isAuthError(error)) {
            onAuthError(error.message);
            clearPendingBg();
            dispatch({ type: "error", id: pendingId, text: error.message || "network error" });
            setConnState("error");
            setBusy(false);
            return;
          }
          const net = !!(error as ApiError).isNetworkError || (error as ApiError).status == null;
          if (net) {
            markBackgroundPending(pendingId, conversationId, displayText);
            return;
          }
          clearPendingBg();
          dispatch({ type: "error", id: pendingId, text: error.message || "network error" });
          setConnState("error");
          setBusy(false);
          return;
        }
        notice(`⚠ lost the live task feed (${error.message || "network error"}) — check the Tasks tab for the latest status.`);
        setConnState("idle");
        setBusy(false);
      },
    });
  }, [ask, busy, clear, clearPendingBg, conversations, ensureConversation, handleActivity, handleTask, markBackgroundPending, notice, onAuthError, resolvePendingAnswer, staged, ws]);

  const selectConversation = useCallback(async (id: string | number) => {
    clearPendingBg();
    setBusy(false);
    setCurrentConversation(id); setLastConversation(id); setConvoOpen(false);
    try { const body = await apiRetry<ConversationMessagesResponse>(`/conversations/${id}/messages`); dispatch({ type: "hydrate", messages: hydrateHistory(body.messages || []) }); }
    catch (err) { dispatch({ type: "clear" }); notice(`Couldn't load this conversation: ${(err as Error).message}`); }
  }, [clearPendingBg, notice]);
  const newConversation = useCallback(() => {
    clearPendingBg();
    setBusy(false);
    setCurrentConversation(null); clearLastConversation(); dispatch({ type: "clear" }); setConvoOpen(false);
  }, [clearPendingBg]);

  useEffect(() => {
    initMermaid();
    if ("caches" in window) void caches.keys().then((keys) => keys.forEach((k) => caches.delete(k)));
    if ("serviceWorker" in navigator) void navigator.serviceWorker.register("/sw.js?v=33").catch(() => {});
    const health = async () => { try { const h = await api<{ commit?: string; started_at?: string }>("/health"); const when = h.started_at ? new Date(h.started_at) : null; const parts = [h.commit && `build ${h.commit}`, when && `restarted ${when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`].filter(Boolean).join(" · "); setBuildInfo(parts); setBuildStamp(when ? when.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : ""); } catch {} };
    void health(); if (getToken()) { ws.connect(); void conversations.refresh(); const remembered = getLastConversation(); if (remembered) void selectConversation(remembered); } else { setAuthHint("Enter your API token to connect."); setSettingsOpen(true); }
    const onOnline = () => { ws.connect(); void conversations.refresh(); if (pendingBgRef.current) void resyncPendingRef.current(); };
    window.addEventListener("online", onOnline);
    const drop = (event: DragEvent) => { event.preventDefault(); appRef.current?.classList.remove("drag-over"); if (event.dataTransfer?.files) void stageFiles(event.dataTransfer.files); };
    const over = (event: DragEvent) => { event.preventDefault(); appRef.current?.classList.add("drag-over"); }; const leave = () => appRef.current?.classList.remove("drag-over");
    const app = appRef.current; app?.addEventListener("drop", drop); app?.addEventListener("dragover", over); app?.addEventListener("dragleave", leave);
    return () => { window.removeEventListener("online", onOnline); app?.removeEventListener("drop", drop); app?.removeEventListener("dragover", over); app?.removeEventListener("dragleave", leave); };
  }, [conversations.refresh, selectConversation, stageFiles, ws.connect]);

  // Re-attach when the PWA returns from iOS suspend / background: reconnect WS
  // and resync any in-flight reply the aborted SSE left unresolved.
  resyncPendingRef.current = resyncPending;
  useEffect(() => {
    const onForeground = () => {
      if (!ws.isLive()) ws.connect();
      if (pendingBgRef.current) void resyncPendingRef.current();
    };
    const onVisibility = () => { if (document.visibilityState === "visible") onForeground(); };
    window.addEventListener("focus", onForeground);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("focus", onForeground);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [ws]);

  useEffect(() => () => { clearPendingBg(); }, [clearPendingBg]);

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
    <ActivityDrawer
      open={activityOpen}
      lines={activity}
      tasks={tasks}
      onClose={() => setActivityOpen(false)}
      onClear={() => setActivity([])}
      onRefresh={() => void refreshTasks()}
    />
    <Composer staged={staged} onStage={(files) => void stageFiles(files)} onRemove={remove} onSubmit={(text) => void send(text)} busy={busy}/>
    <SettingsDialog open={settingsOpen} authHint={authHint} buildInfo={buildInfo} onClose={() => setSettingsOpen(false)} onSaved={() => { setSettingsOpen(false); ws.connect({ force: true }); void conversations.refresh(currentConversation); focusComposer(); }}/>
  </div>;
}
