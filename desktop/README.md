# aanya desktop (macOS, Electron)

A lightweight but fully functional native desktop client for aanya, the local
orchestrator. Talks to the orchestrator's FastAPI backend over its HTTP + SSE +
WebSocket APIs (same endpoints the PWA in `client/` uses) through Electron main —
the renderer is sandboxed and never talks to the network directly.

## Launch

Prereqs: Node 20+ (npm). Backend running on `127.0.0.1:8010` with `.env`
present at the repo root (supplies `AANYA_API_TOKEN` on first run; the token is
stored in the app's userData after that).

```sh
aanya-desktop    # one command: starts the backend (aanya-server, with the
                 # scheduler thread) on 8010 AND the app;
                 # closing the window (or Ctrl+C) stops both, nothing left behind
```

Or by hand, app only (needs a backend already running):

```sh
cd /Users/harshmaster/Desktop/Projects/agent/desktop
npm start        # or: ./node_modules/.bin/electron .
```

On first launch the app reads the repo `.env` to find the backend port + API
token and connects automatically. Server URL / token can be changed in
Settings (⌘,).

Backend (if not already running):

```sh
cd /Users/harshmaster/Desktop/Projects/agent
.venv/bin/uvicorn orchestrator.server:app --host 127.0.0.1 --port 8010 --env-file .env
```

## Features

- Chat with aanya over SSE (`POST /ask/stream`): streaming answers, live
  "working" panel with thought/tool steps, task chips, attachments, retry.
- Live tool activity panel (Live / Tasks tabs) over the WS hub (`/ws`):
  real-time `task_log` lines, task cards with status + cancel.
- Conversation history: sidebar list w/ search filter, open/rename/delete,
  message history hydrate from `GET /conversations/{id}/messages`.
- Persisted window state, last conversation, sidebar/activity open state.
- Office mode (⇧⌘O or the header button): a 2D office (wood floor, windows,
  plants, coffee corner, swivel chairs) where every
  background worker walks in and sits at a desk while its task runs, with
  done/failed/cancelled badges, and aanya at her own desk napping, working,
  or wandering over to check on workers. Click aanya for chat, click a
  worker for a floating popover with its live status/log plus "Ask" (routed
  to that task's conversation) and "Tell worker" (`POST /tasks/{id}/thought`);
  hover for a mini-card. Workers show thought bubbles derived from their live
  progress lines, and aanya's desk visits become a short exchange composed
  from what the worker is actually doing. Driven by the same `/ws` events as
  the activity panel (`renderer/office.js`).
- Theme: dark (default) / light / system — monochrome palette, no loud colors.
  Theme also drives Electron native UI via `nativeTheme.themeSource`.

## Architecture

- `main.js` — Electron main: window, menu, IPC, HTTP/SSE/WS clients (Node
  `fetch`, `lib/sse.js`, `lib/wsclient.js`), settings persistence, file fetch.
- `preload.js` — contextBridge API surface.
- `renderer/` — vanilla HTML/CSS/JS UI (no build step), mirrors PWA patterns.
- `lib/` — api client (auth/health/error taxonomy), SSE reader, WS client,
  settings, dotenv bootstrap.

## Verified (2026-09-06)

End-to-end chat (ask → tool run_shell activity → answer), live activity log,
tasks tab, conversation history render, selection state, dark + light themes,
window relaunch persistence, monochrome styling (no amber), dark scrollbars.
Screenshots: `docs/screenshots/`.

<!-- release workflow is manual-only; this line is a deliberate push-trigger probe (no [skip ci]) -->
