"use client";

import { useEffect, useMemo, useState } from "react";
import { classifyLine, formatElapsed } from "@/lib/activity";
import type { TaskEventLike } from "@/lib/types";

const TERMINAL = new Set(["done", "failed", "cancelled", "interrupted"]);

function taskIdOf(task: TaskEventLike): string {
  return String(task.task_id ?? task.id ?? "");
}

function isRunning(task: TaskEventLike): boolean {
  const s = task.status || "running";
  return !TERMINAL.has(s);
}

function activityText(task: TaskEventLike): string {
  const fromRecent = (task.recent_activity || []).map((a) => a.message).filter(Boolean);
  if (fromRecent.length) return fromRecent.join("\n");
  const fromAct = (task.activity || []).map((a) => (
    typeof a === "string" ? a : a.message || a.text || ""
  )).filter(Boolean);
  return fromAct.join("\n") || "No activity yet.";
}

export function ActivityDrawer({
  open,
  lines,
  tasks,
  onClose,
  onClear,
  onRefresh,
}: {
  open: boolean;
  lines: string[];
  tasks: TaskEventLike[];
  onClose: () => void;
  onClear: () => void;
  onRefresh: () => void;
}) {
  const [tab, setTab] = useState<"live" | "tasks">("live");
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [userCollapsed, setUserCollapsed] = useState<Set<string>>(() => new Set());

  // Opening the drawer should immediately pull the latest task snapshot so
  // logs appear without waiting for the user to send another message.
  useEffect(() => {
    if (open) onRefresh();
  }, [open, onRefresh]);

  // Auto-expand running tasks; smoothly collapse when they finish (unless
  // the user has manually toggled that card).
  useEffect(() => {
    setExpanded((prev) => {
      const next = new Set(prev);
      let changed = false;
      tasks.forEach((task) => {
        const id = taskIdOf(task);
        if (!id) return;
        if (isRunning(task)) {
          if (!userCollapsed.has(id) && !next.has(id)) {
            next.add(id);
            changed = true;
          }
        } else if (next.has(id) && !userCollapsed.has(id)) {
          // Let CSS animate closed — remove after a tick so the class
          // transition can run; we drop immediately and rely on the
          // max-height transition on .task-detail-wrap.
          next.delete(id);
          changed = true;
        }
      });
      return changed ? next : prev;
    });
  }, [tasks, userCollapsed]);

  const sorted = useMemo(() => {
    // Running first, then most recent.
    return [...tasks].sort((a, b) => {
      const ar = isRunning(a) ? 0 : 1;
      const br = isRunning(b) ? 0 : 1;
      if (ar !== br) return ar - br;
      return 0;
    });
  }, [tasks]);

  const toggle = (id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
        setUserCollapsed((u) => new Set(u).add(id));
      } else {
        next.add(id);
        setUserCollapsed((u) => {
          const n = new Set(u);
          n.delete(id);
          return n;
        });
      }
      return next;
    });
  };

  return (
    <section id="activity-drawer" className={open ? "open" : ""} aria-hidden={!open}>
      <div className="drawer-handle" id="activity-handle">
        <span className="grip" aria-hidden="true" />
        <div className="drawer-tabs">
          <button className={`tab-btn${tab === "live" ? " active" : ""}`} data-tab="live" type="button" onClick={() => setTab("live")}>Live</button>
          <button className={`tab-btn${tab === "tasks" ? " active" : ""}`} data-tab="tasks" type="button" onClick={() => setTab("tasks")}>Tasks</button>
        </div>
        <button id="activity-clear" className="text-btn" type="button" onClick={onClear}>Clear</button>
        <button id="activity-close" className="icon-btn drawer-close" type="button" aria-label="Close activity" onClick={onClose}>
          <svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12" /></svg>
        </button>
      </div>
      <div id="activity-live" className="activity-pane" hidden={tab !== "live"}>
        {lines.length
          ? lines.map((line, i) => (
            <div className={`log-line lvl-${classifyLine(line)}${line.trim().startsWith("↳") ? " lvl-sub" : ""}`} key={`${i}-${line}`}>{line}</div>
          ))
          : <div className="log-empty">Live activity will appear here.</div>}
      </div>
      <div id="activity-tasks" className="activity-pane" hidden={tab !== "tasks"}>
        <div className="tasks-toolbar">
          <button id="tasks-refresh" className="text-btn" type="button" onClick={onRefresh}>Refresh</button>
        </div>
        <div id="tasks-list">
          {sorted.length ? sorted.map((task) => {
            const id = taskIdOf(task);
            const isOpen = expanded.has(id);
            const status = task.status || "running";
            return (
              <div className={`task-card${isOpen ? " expanded" : ""}${isRunning(task) ? " is-live" : ""}`} key={id} data-task-id={id}>
                <button className="task-card-head" type="button" onClick={() => toggle(id)}>
                  <div className="t-title">
                    <span className="t-title-text">{task.title || id}</span>
                    <span className={`task-status ${status}`}>{status}</span>
                    <span className="t-chevron">▾</span>
                  </div>
                  <div className="t-meta">{task.current_step || formatElapsed(task.elapsed_seconds)}</div>
                </button>
                <div className="task-detail-wrap">
                  <div className="task-detail">
                    <div className="task-detail-section">
                      <div className="task-detail-label">Activity</div>
                      <div className="task-detail-body">{activityText(task)}</div>
                    </div>
                    {(task.result || task.error) && (
                      <div className="task-detail-section">
                        <div className="task-detail-label">{task.error ? "Error" : "Result"}</div>
                        <div className="task-detail-body">{task.error || task.result}</div>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            );
          }) : <div className="log-empty">No tasks yet.</div>}
        </div>
      </div>
    </section>
  );
}
