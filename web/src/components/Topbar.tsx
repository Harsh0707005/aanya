"use client";

import type { ConnState } from "@/lib/types";

export function Topbar({
  connState, buildStamp, convoOpen, activityOpen, activityCount, onConversations,
  onActivity, onSettings,
}: {
  connState: ConnState; buildStamp: string; convoOpen: boolean; activityOpen: boolean;
  activityCount: number; onConversations: () => void; onActivity: () => void; onSettings: () => void;
}) {
  return <header id="topbar">
    <button id="convo-toggle" className="icon-btn" type="button" aria-label="Conversations"
      aria-expanded={convoOpen} onClick={onConversations}><svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h10"/></svg></button>
    <div id="title-block"><h1>aanya</h1><span id="conn-dot" className="dot" data-state={connState} aria-hidden="true"/></div>
    <span id="build-stamp" title="Server build / last restart">{buildStamp}</span><span className="sp"/>
    <button id="activity-toggle" className="icon-btn" type="button" aria-label="Live activity"
      aria-expanded={activityOpen} onClick={onActivity}><svg viewBox="0 0 24 24"><path d="M3 12h4l2-7 4 14 2-7h6"/></svg>
      <span id="activity-badge" className="badge" hidden={!activityCount}/></button>
    <button id="settings-toggle" className="icon-btn" type="button" aria-label="Settings" onClick={onSettings}>
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1 1.56V21a2 2 0 1 1-4 0v-.09A1.7 1.7 0 0 0 9 19.4a1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.56-1H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 9a1.7 1.7 0 0 0 .34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1-1.56V3a2 2 0 1 1 4 0v.09A1.7 1.7 0 0 0 15 4.6a1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.7 1.7 0 0 0 19.4 9a1.7 1.7 0 0 0 1.56 1H21a2 2 0 1 1 0 4h-.09A1.7 1.7 0 0 0 19.4 15z"/></svg>
    </button>
  </header>;
}
