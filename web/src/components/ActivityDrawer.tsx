"use client";

import { useState } from "react";
import { classifyLine, formatElapsed } from "@/lib/activity";
import type { TaskEventLike } from "@/lib/types";

export function ActivityDrawer({ open, lines, tasks, onClose, onClear, onRefresh }: { open: boolean; lines: string[]; tasks: TaskEventLike[]; onClose: () => void; onClear: () => void; onRefresh: () => void }) {
  const [tab, setTab] = useState<"live" | "tasks">("live");
  const [expanded, setExpanded] = useState<string | null>(null);
  return <section id="activity-drawer" className={open ? "open" : ""} aria-hidden={!open}>
    <div className="drawer-handle" id="activity-handle"><span className="grip" aria-hidden="true"/><div className="drawer-tabs">
      <button className={`tab-btn${tab === "live" ? " active" : ""}`} data-tab="live" type="button" onClick={() => setTab("live")}>Live</button>
      <button className={`tab-btn${tab === "tasks" ? " active" : ""}`} data-tab="tasks" type="button" onClick={() => setTab("tasks")}>Tasks</button>
    </div><button id="activity-clear" className="text-btn" type="button" onClick={onClear}>Clear</button><button id="activity-close" className="icon-btn drawer-close" type="button" aria-label="Close activity" onClick={onClose}><svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg></button></div>
    <div id="activity-live" className="activity-pane" hidden={tab !== "live"}>{lines.length ? lines.map((line, i) => <div className={`log-line lvl-${classifyLine(line)}${line.trim().startsWith("↳") ? " lvl-sub" : ""}`} key={`${i}-${line}`}>{line}</div>) : <div className="log-empty">Live activity will appear here.</div>}</div>
    <div id="activity-tasks" className="activity-pane" hidden={tab !== "tasks"}><div className="tasks-toolbar"><button id="tasks-refresh" className="text-btn" type="button" onClick={onRefresh}>Refresh</button></div><div id="tasks-list">{tasks.length ? tasks.map((task) => {
      const id = String(task.task_id ?? task.id); const isOpen = expanded === id;
      return <div className={`task-card${isOpen ? " expanded" : ""}`} key={id}><button className="task-card-head" type="button" onClick={() => setExpanded(isOpen ? null : id)}><div className="t-title"><span className="t-title-text">{task.title || id}</span><span className={`task-status ${task.status || "running"}`}>{task.status || "running"}</span><span className="t-chevron">▾</span></div><div className="t-meta">{formatElapsed(task.elapsed_seconds)}</div></button><div className="task-detail"><div className="task-detail-section"><div className="task-detail-label">Activity</div><div className="task-detail-body">{(task.recent_activity || []).map((a) => a.message).join("\n") || (task.activity || []).map((a) => typeof a === "string" ? a : a.message || a.text || "").join("\n") || "No activity yet."}</div></div>{(task.result || task.error) && <div className="task-detail-section"><div className="task-detail-label">{task.error ? "Error" : "Result"}</div><div className="task-detail-body">{task.error || task.result}</div></div>}</div></div>;
    }) : <div className="log-empty">No tasks yet.</div>}</div></div>
  </section>;
}
