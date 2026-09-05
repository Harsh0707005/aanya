# aanya Desktop (macOS, Electron) — v1 Implementation Plan

Status: planning document only. No app code exists yet. Everything below was
verified against the repo on 2026-09-06 (file:line references are to that
state). An implementer should be able to build v1 from this file alone.

---

## 0. Verified facts about the backend (read before building)

| Fact | Where verified |
|---|---|
| FastAPI app `orchestrator/server.py`; every API route depends on `_require_auth` → constant-time compare of `Authorization: Bearer` against env `AANYA_API_TOKEN`; fail-closed (unset token → 503). | `server.py:158-213` |
| `?token=` query auth is accepted ONLY for `GET /files/{id}` and `WS /ws`. Never for `/ask*`, `/conversations*`. | `server.py:206-213`, `216-227` |
| **Lockout**: 5 bad tokens from one IP → that IP is blocked for 900 s (15 min). Loopback counts as one IP. | `server.py:74-75`, `162-171` |
| **No CORS middleware anywhere** (`grep -rn CORS orchestrator/*.py` → nothing). A `file://` renderer cannot call the API. All HTTP/WS goes through Electron main. | grep |
| `POST /ask` body `{text, voice?, conversation_id?, attachments?}` (text OR attachments required) → `{answer, attachments:[]}`. Sync `def`, blocks until the manager turn finishes. | `server.py:257-300`, `410-455` |
| `POST /ask/stream` same body → `text/event-stream`. Frames: `data: {json}\n\n` with `type` ∈ `activity{text,task_id?}` · `task{task_id,status,title,result?,error?,conversation_id?,current_step?}` · `answer{answer,attachments?}` · `error{error}` · `done`. Comment frames `: keep-alive\n\n` every ~1 s while idle. After `answer` the connection stays open up to **45 min** (`_STREAM_TAIL_SECONDS=2700`) forwarding events from background tasks this turn spawned, then `done`. | `server.py:477-692` |
| Work continues server-side if the client disconnects mid-stream (daemon thread). `GET /conversations/{id}/messages` returns `processing: true` while a run for that conversation is in flight. | `server.py:560-590`, `pwa.py:112-124`, `inflight.py` |
| `WS /ws`: auth via Bearer header (preferred) or `?token=`. On bad auth: accept → `{"type":"error"}` → close code 4401 (4408 rate-limited, 4503 misconfigured). On success: `hello`, then `snapshot{tasks:[Task.summary()], activity_backfill:[task_log…]}`, then `activity` / `task` / `task_log{task_id,message}` / `ping` (every 25 s; reply `{"type":"pong"}`). Client may send `subscribe{task_ids}` / `unsubscribe`. | `server.py:778-817`, `ws_hub.py:16-25,150-296` |
| `Task.summary()` = `{id,title,status,conversation_id,elapsed_seconds,result,error,current_step,recent_activity:[{seconds_ago,message}],thoughts}`. `GET /tasks` → `{tasks:[…]}`; `GET /tasks/{id}`; `POST /tasks/{id}/cancel` → `{cancelled,status}`. | `tasks/registry.py:111-135`, `server.py:754-775` |
| `GET /conversations?limit&offset` → `{conversations:[{id,kind:'conversation',title,updated_at,source,message_count}], total, has_more}`; limit clamped 1..100. `POST /conversations {title?}` → `{id,title}` (503 if DB down). `GET /conversations/{id}/messages` → `{messages: format_pwa_messages(...), processing}`. | `pwa.py:79-124` |
| Conversations table: `id TEXT PK (uuid hex), title, source, created_at, updated_at, title_source ∈ seed/ai/user`. `exchanges.conversation_id TEXT` (nullable, indexed, **no FK**). `set_conversation_title(id,title,source='user')` exists (returns bool, False for both not-found and DB-down). **No delete helper.** `_PLACEHOLDER_TITLE = "New conversation"`. AI titling never overwrites `title_source='user'`. | `conversations.py:23-53, 75, 158-186, 548-575` |
| Exchanges with `conversation_id IS NULL` are grouped into "Voice · day" rows by `_voice_day_groups` (TUI); the PWA list already filters `kind=='conversation'`. | `conversations.py:230-266`, `pwa.py:79-97` |
| Static PWA: server mounts `web/out` if built, else `client/`. `web/out` is **not built** on this machine → `client/` is what runs today; `web/src/lib/markdown.ts` is a verbatim port of `client/app.js`'s `AanyaMarkdown`. Neither has a light theme. | `server.py:911-923`, `web/src/lib/markdown.ts:1-10` |
| `uvicorn orchestrator.server:app` bypasses `main()` → **no `load_dotenv()`**, no scheduler thread, no startup token check. `--env-file .env` is required. `aanya-server` defaults to `AANYA_PORT=8080` (not set in `.env`). | `server.py:926-966` |
| Ports 8000, 8002–8005 (Python) and 5173 (node) are occupied. 8010 and 8080 are free. | `lsof` |
| Toolchain: Node v20.19.5, npm 11.6.1. rustup has no default toolchain → Tauri is out. | shell |

### 0.1 Does `format_pwa_messages` carry everything the desktop needs? — Yes, with two caveats

Each item is one **exchange pair**, not a per-bubble message
(`pwa.py:218-447`):

```
{ id, query, response, created_at, source, actions,
  activity: [ "started background task t1 — …" | {text, task_id?} ],
  tasks:    [ {id, task_id?, title, status, result, error, activity?, steps?, attachments?} ],
  steps:    [ {kind:'tool'|'tool-fail', name, args, output, icon, status:'done'|'failed'} ],
  outcome:  str|null,                 # background-task result to show INSTEAD of response
  attachments: [ {id, filename, content_type, size} ],       # aanya → user files
  user_attachments: [ {id, filename, content_type, size} ] } # user → aanya uploads
```

Render rule (mirror `client/app.js:1869-1922` `hydrateAanyaMessage`): user bubble =
`query` (+ `user_attachments` chips); assistant bubble = `outcome || response`;
thoughts panel = `activity` if non-empty ELSE `steps`; task chips from `tasks`;
a task with non-terminal status means "still running" → keep the panel live and
subscribe to WS for it. Roles are implicit (query=user, response=assistant) — no
`role` field exists and none is needed.

Caveats (not blockers, don't fix server-side in v1):
1. When `activity` is non-empty the PWA ignores `steps`, so tool **output**
   (only present in `steps`, from the `actions` table) is not shown on reload.
   Desktop v1 may do better cheaply: render `activity` for ordering, then attach
   `steps[i].output` to the i-th `kind:'tool'` row by name match. Optional.
2. `created_at` is per exchange (no per-bubble timestamps). Fine.
3. File bytes need `GET /files/{id}` with Bearer → fetched in main (see IPC).

---

## 1. Backend additions (small, additive; only `conversations.py` and `pwa.py`)

### 1.1 `orchestrator/conversations.py` — two helpers, same best-effort style

```python
def get_conversation(conversation_id: str) -> dict | None:
    """{id,title,title_source,source,created_at,updated_at} or None (not found OR DB down)."""
    # SELECT id, title, title_source, source, created_at, updated_at FROM conversations WHERE id=%s

def delete_conversation(conversation_id: str) -> tuple[bool, int] | None:
    """Delete the thread row and DETACH its exchanges (exchanges.conversation_id = NULL)
    so the raw exchange log is preserved. One transaction.
    Returns None when the store is unavailable, (False, 0) when no such
    conversation, (True, n_detached) on success."""
    # BEGIN
    #   UPDATE exchanges SET conversation_id = NULL WHERE conversation_id = %s   -> n
    #   DELETE FROM conversations WHERE id = %s                                 -> rowcount
    # COMMIT   (rollback + warn on exception, return None)
```

Known side effect (accepted, per spec): detached exchanges have
`conversation_id IS NULL`, which the TUI's `_voice_day_groups` treats as voice-day
history. PWA/desktop lists are unaffected (`kind=='conversation'` filter). If
this ever matters, the follow-up is `ALTER TABLE exchanges ADD COLUMN IF NOT
EXISTS detached_from TEXT` set in the same UPDATE — NOT part of v1.

### 1.2 `orchestrator/pwa.py` — two routes on the existing `router` (auth inherited)

```python
class RenameConversationRequest(BaseModel):
    title: str

@router.patch("/conversations/{conversation_id}")
def rename_conversation(conversation_id: str, payload: RenameConversationRequest) -> dict:
    title = (payload.title or "").strip()
    if not title or len(title) > 120:
        raise HTTPException(400, "title must be 1–120 characters")
    if conversations.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    if not conversations.set_conversation_title(conversation_id, title, source="user"):
        raise HTTPException(503, "conversation store unavailable (is DATABASE_URL reachable?)")
    return {"id": conversation_id, "title": title, "title_source": "user"}

@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: str) -> dict:
    result = conversations.delete_conversation(conversation_id)
    if result is None:
        raise HTTPException(503, "conversation store unavailable (is DATABASE_URL reachable?)")
    deleted, detached = result
    if not deleted:
        raise HTTPException(404, "conversation not found")
    return {"deleted": True, "id": conversation_id, "detached_exchanges": detached}
```

Status codes: 200 / 400 / 404 / 503; errors surface as `{"error": detail}` via
the global handler (`server.py:898-900`). `source='user'` guarantees the AI
titler never overwrites the rename.

### 1.3 Tests (mirror existing style)
- `orchestrator/tests/test_conversations.py`: `test_delete_conversation_detaches_exchanges`
  using the `clean_conv` fixture and real Postgres: create → `log_exchange` twice →
  delete → row gone, both exchanges still present with `conversation_id IS NULL`,
  `(True, 2)` returned; `(False, 0)` for a random id; `None` with `DATABASE_URL` unset.
- `orchestrator/tests/test_pwa_server.py`: rename (200 / 400 blank / 404 / 503 via
  monkeypatched store fns), delete (200 with counts / 404 / 503), and both 401
  without auth. Note this file's fixture runs `npm run build` in `web/` if
  `web/out` is missing — slow first run; that is pre-existing.

---

## 2. Stack decisions

| Decision | Choice | Why |
|---|---|---|
| Shell | **Electron**, latest stable (`npm i -D electron@latest`; any ≥ 30 is fine — contextBridge/sandbox/nativeTheme are long-stable). Pin the resolved version in `package-lock.json`. | Only viable native shell here (no Rust toolchain). |
| Packaging | **None in v1.** `npm run dev` = `electron .`. No electron-builder. | Builder adds a 100 MB+ toolchain and signing questions for a single-user dev app. Icon handled at runtime (§3.4). Packaging is a later step. |
| Runtime deps | **Exactly one: `ws`** (zero transitive deps). Everything else is Node built-ins: `fetch` (undici, SSE via `res.body` async iteration), `fs`, `path`. | Keeps the token in main (§2.1). |
| Dev deps | `electron` only. No bundler, no TypeScript, no framework. Plain ES modules in renderer, CommonJS in main/preload. | Matches the repo's "no build step" convention (PWA, HUD). |

### 2.1 Where the WebSocket client lives — MAIN process, via `ws`

Decision: the renderer **never sees the token**. Main owns HTTP and WS.

- Renderer-native `WebSocket` to `ws://127.0.0.1:PORT/ws?token=…` would work
  (no CORS on WS) but (a) puts the token in renderer memory/DevTools, (b) puts
  it in uvicorn's access log (the request-target incl. query is logged),
  (c) splits transport into two places, so the lockout guard (§7 #3) would have
  to be implemented twice.
- Node 20 has no global `WebSocket`; Electron's bundled Node may (≥ 22) but
  the WHATWG API can't set an `Authorization` header anyway. `ws` can:
  `new WebSocket(url, { headers: { Authorization: 'Bearer …' } })`, which the
  server prefers (`_ws_token`, `server.py:216-227`).
- Fallback if `ws` is ever unwanted: Electron ≥ 35 exposes a global
  `WebSocket` in main; use `?token=`. Not the v1 path.

Consequence: renderer = pure UI over IPC. It can be opened in a browser tab with
a mocked `window.aanya` for layout work.

---

## 3. File layout and IPC contract

### 3.1 Layout

```
desktop/
  PLAN.md
  package.json            # name "aanya-desktop", "main": "main.js", scripts: dev="electron .", start=dev
  main.js                 # app lifecycle, window, menu, settings, ApiClient, SseStream, WsClient
  preload.js              # contextBridge.exposeInMainWorld('aanya', {...})  (sandboxed)
  lib/
    settings.js           # load/save ~/Library/Application Support/aanya-desktop/settings.json
    api.js                # fetch wrapper: base URL + Bearer, error normalization, lockout guard
    sse.js                # SSE parser over fetch body (comments, multi-line, chunk boundaries)
    wsclient.js           # ws-based /ws client: backoff, ping/pong, auth-fail stop
    dotenv-read.js        # read repo ../.env for AANYA_API_TOKEN / AANYA_PORT defaults (no dep)
  renderer/
    index.html            # CSP meta; three-pane shell; <template>s for rows/bubbles/steps
    styles.css            # tokens (dark default + [data-theme=light]), layout, components, states
    app.js                # state store, router of IPC events, views
    markdown.js           # port of client/app.js AanyaMarkdown.renderMarkdownLite (no mermaid)
    icons.js              # inline SVG strings (menu, plus, gear, activity, trash, pencil, x)
  assets/
    icon-1024.png         # generated (see §3.4); icon.icns built from it when packaging later
```

`.gitignore` (in `desktop/`): `node_modules/`, `dist/`.

### 3.2 Settings (main only) — `app.getPath('userData')/settings.json`

```json
{ "serverUrl": "http://127.0.0.1:8010", "token": "…",
  "theme": "dark" | "light" | "system", "fontSize": 15,
  "sidebarOpen": true, "activityOpen": false, "sidebarWidth": 260,
  "lastConversationId": null,
  "window": { "x":…, "y":…, "width": 1180, "height": 760 } }
```

First launch (no file): `token` ← `AANYA_API_TOKEN` and port ← `AANYA_PORT`
(default 8010 if unset — matches §5 dev command) read from `../.env` relative to
`desktop/` via `lib/dotenv-read.js` (a 20-line KEY=VALUE parser; strips quotes;
ignores comments). Written to settings.json (mode 0600) so the app works with
zero setup during development. The token is **never** sent to the renderer:
`settings:get` returns `tokenSet: boolean` and `tokenHint: "…last4"`.

### 3.3 IPC contract (all `ipcMain.handle` ↔ `ipcRenderer.invoke` unless marked push)

Preload exposes `window.aanya`:

| Channel | Direction | Payload → Result |
|---|---|---|
| `api:request` | invoke | `{method:'GET'|'POST'|'PATCH'|'DELETE', path:'/conversations', query?:{}, body?:{}}` → `{status, data}` on 2xx. Rejects with `ApiError {kind:'http'|'auth'|'network'|'locked'|'unreachable', status?, message}` (`message` already humanized via a port of `client/app.js:490-508 humanizeError`; raw kept in `raw`). |
| `stream:start` | invoke | `{requestId, conversationId, text, attachments?}` → `{started:true}`. Main POSTs `/ask/stream`, parses SSE, pushes each frame on `stream:event`. |
| `stream:event` | push main→renderer | `{requestId, conversationId, event}` where `event` is the raw server frame (`activity|task|answer|error|done`) plus synthetic `{type:'closed', reason:'eof'|'abort'|'network', message?}` when the socket ends without `done`. |
| `stream:abort` | invoke | `{requestId}` → `{aborted:boolean}`. Calls the request's `AbortController`. Used ONLY on app quit and on explicit user "Stop watching" (§4.5); never on conversation switch. |
| `ws:state` | push | `{state:'connecting'|'open'|'closed'|'auth-failed'|'locked'|'disabled', attempt?, retryInMs?}` |
| `ws:event` | push | raw `/ws` frame (`snapshot|activity|task|task_log|error`; `hello/ping/pong` consumed in main) |
| `ws:reconnect` | invoke | `{}` → forces reconnect now (used by the "Retry" button). |
| `settings:get` | invoke | `{}` → settings with `token` replaced by `tokenSet`, `tokenHint` |
| `settings:set` | invoke | partial `{serverUrl?, token?, theme?, fontSize?, sidebarOpen?, activityOpen?, sidebarWidth?, lastConversationId?}` → masked full settings. Changing `serverUrl`/`token` → main resets the lockout guard, reconnects WS, and emits `server:health`. |
| `server:health` | invoke | `{}` → `{ok:true, started_at, commit}` from `GET /health` (unauthenticated) or `{ok:false, message}`; also pushed on `server:health` after settings change and every 30 s while unreachable. |
| `files:fetch` | invoke | `{fileId}` → `{dataUrl, filename, contentType, size}` (main GETs `/files/{id}` with Bearer; cap 25 MB, else `{tooLarge:true, filename}` and offer "Save…" via `dialog.showSaveDialog` in main). |
| `shell:openExternal` | invoke | `{url}` → main validates `http(s):` / `mailto:` then `shell.openExternal`. |
| `theme:effective` | push | `{effective:'dark'|'light'}` on `nativeTheme.updated` (only matters when setting is `system`). |
| `menu:action` | push | `'new-chat'|'settings'|'toggle-sidebar'|'toggle-activity'|'focus-search'|'focus-composer'|'rename-current'|'delete-current'` from the native menu/accelerators. |

Rules: every handler validates payload shape (typeof checks) and rejects
unknown fields; `ipcRenderer` is never exposed raw; `webContents.setWindowOpenHandler(() => ({action:'deny'}))`;
`will-navigate` prevented.

### 3.4 Window, menu, icon

- `BrowserWindow({ titleBarStyle:'hiddenInset', trafficLightPosition:{x:14,y:14}, vibrancy: undefined (keep flat), minWidth: 720, minHeight: 480, backgroundColor: theme bg, webPreferences:{ preload, contextIsolation:true, nodeIntegration:false, sandbox:true, spellcheck:true } })`.
  The top 44 px of the sidebar and the chat header are `-webkit-app-region: drag`.
- Window bounds saved on `resize`/`move` (debounced 300 ms) and validated against
  `screen.getAllDisplays()` on restore (fall back to centered default if off-screen).
- Menu: standard macOS app menu (About, Settings… ⌘, , Hide, Quit), Edit (native
  roles — needed for ⌘C/⌘V/⌘Z in the composer), View (Toggle Sidebar ⌘\,
  Toggle Activity ⇧⌘A, theme submenu, Zoom roles, DevTools in dev), Chat
  (New Chat ⌘N, Rename… ⇧⌘R, Delete… ⌘⌫, Focus Composer ⇧⌘L), Window, Help.
- Icon: generate `assets/icon-1024.png` with the existing
  `client/generate_icons.py` approach (amber three-bar mark on near-black rounded
  square — same mark as the PWA/HUD). In dev call `app.dock.setIcon(icon-1024.png)`;
  `.icns` (via `iconutil`) only when packaging later.
- `app.setName('aanya')`; single-instance lock; on `window-all-closed` keep app
  alive (macOS convention), `activate` recreates the window.

---

## 4. UI/UX specification

### 4.1 Layout — three panes: sidebar · chat · right activity panel

```
┌ sidebar 260px ┬ chat (flex, content max 760px centered) ┬ activity 320px (collapsible) ┐
│ ⌘N New chat   │ header: title · status dot · [activity ⇧⌘A] │ tabs: Live | Tasks         │
│ search ⌘K     │ messages (scroll)                          │ (live lines / task cards)  │
│ list (pages)  │                                            │                            │
│ footer: ⚙ ·◐  │ composer (autosize, ⌘↩ / ↩ send)           │ Clear                      │
└───────────────┴────────────────────────────────────────────┴────────────────────────────┘
```

Why a right panel, not a bottom sheet: a bottom sheet is a phone affordance
(PWA) that covers the thread you're reading; on desktop there is horizontal
room, and activity is something you *glance at alongside* the answer forming.
Same Live/Tasks split as the PWA drawer. Default closed; the header toggle shows
a small count badge (new lines since last open) so nothing is lost.

Sidebar collapses to 0 (⌘\) with the chat header gaining a "≡" button; the
activity panel collapses to 0. Both persist in settings. Panel widths are fixed
in v1 (no drag-resize).

### 4.2 Visual system — monochrome, one warm accent, no gradients

Dark (default) reuses the PWA tokens exactly (`client/styles.css:5-22`);
light is new and tuned to feel like paper, not blue-white:

| token | dark | light |
|---|---|---|
| `--bg` | `#0b0d10` | `#f5f5f3` |
| `--bg-elevated` (sidebar/header/panel) | `#121419` | `#ffffff` |
| `--panel` (cards, assistant bubble) | `#171a20` | `#ffffff` |
| `--panel-2` (hover, chips) | `#1d2129` | `#eeeeeb` |
| `--line` | `#262b34` | `#e2e1dc` |
| `--line-soft` | `#1c2028` | `#eceae5` |
| `--text` | `#e8eaed` | `#1a1b1e` |
| `--text-dim` | `#98a1b0` | `#5b6068` |
| `--text-faint` | `#5f6673` | `#8a9099` |
| `--accent` | `#edb561` | `#b07a1d` (4.6:1 on white) |
| `--accent-soft` | `rgba(237,181,97,.14)` | `rgba(176,122,29,.12)` |
| `--success` / `--danger` | `#7fae86` / `#e5686c` | `#3f7d4a` / `#c4403f` |
| `--user-bubble` | `#1d2129` | `#e9e8e3` |

Accent use is limited to: active spinner, focused input ring, tool-step icon
tint, task-chip running state, primary send button. Never as a fill for large
areas. No box-shadows except the settings modal (`0 20px 60px rgba(0,0,0,.35)`)
and the context menu. Theme applied via `<html data-theme="dark|light">`; the
"system" setting resolves through `theme:effective`. Transition
`background-color .15s, color .15s` on theme change only.

Typography: `-apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui`; mono
`ui-monospace, SFMono-Regular, Menlo`. Scale: 11 (meta/uppercase labels), 12.5
(thought steps, mono), 13 (sidebar rows, secondary), 14 (UI controls), **15 chat
body** (user setting 13–18 via `--font-chat`), 17 (section titles), 20 (empty
state heading). Line-height 1.5 body, 1.3 UI. `-webkit-font-smoothing: antialiased`.

Spacing scale: 4 / 8 / 12 / 16 / 20 / 24 / 32 px. Radii: 6 (buttons, inputs),
10 (cards, thoughts panel), 14 (bubbles), full for chips. Borders 1px `--line`.
Focus: `outline: 2px solid var(--accent); outline-offset: 2px` on `:focus-visible` only.

### 4.3 Components

**Sidebar**
- Header row: wordmark "aanya" (15/600) + "New chat" icon button (⌘N).
- Search field (⌘K): filters the loaded list client-side by title (v1 does not
  search the server — cheap and honest; placeholder "Filter conversations").
- Row: title (13px, 1 line, ellipsis) + relative time (11px faint, right). Active row
  `--panel-2` bg + 2px accent bar on the left. Hover reveals a "…" button.
- "…" and right-click open the **context menu** (custom DOM menu, not native, so it
  themes): Rename, Delete (danger). Rename = inline editable title in the row
  (Enter saves via `PATCH`, Esc cancels, blur saves; empty → revert). Delete →
  confirm dialog: "Delete “{title}”? The messages stay in aanya's memory log but
  this thread disappears from the list." [Cancel] [Delete]. On success remove the
  row; if it was current, select the next row or show the empty state.
- Infinite scroll: page size 30, sentinel row "Loading more…"; stop when
  `has_more` is false. Realtime: after each successful send, move the current
  conversation to the top (server bumps `updated_at`).
- Footer: gear (Settings ⌘,) · theme toggle (◐ cycles dark→light→system with a
  tooltip) · server status dot with tooltip ("Connected · build 78e26e8" /
  "Server unreachable").

**Chat header**: conversation title (editable on double-click, same PATCH),
subtle `processing` indicator ("aanya is working…") when `processing:true` or a
stream is live, activity toggle with badge.

**Messages**
- User bubble: right-aligned, `--user-bubble`, max 72% width, plain text with
  preserved newlines; attachment chips beneath (filename · size; images as 96px
  thumbnails via `files:fetch`).
- Assistant message: left, no bubble border (text on `--bg`, like a document),
  max 760px; markdown rendered (§4.6); assistant attachments as chips → click
  fetches via `files:fetch` and opens Save dialog / inline image lightbox.
- **Thoughts panel** (Cursor-style, mirror `client/styles.css:212-330`): a
  collapsed disclosure above the answer — spinner + "Working…" while live,
  "Worked for 12s · 6 steps" when done, chevron. Rows: 18px icon cell + mono
  text; kinds `thinking …`, `tool ⚙ name(args)` (expandable `<details>` showing
  output), `tool-done ✓`, `tool-fail ✗` (danger), `sub ↳`, `task ▶`, `info ·`.
  Port `parseActivityStep` from `client/app.js:1387-1445` verbatim (it parses the
  server's `→ using tool: x(...)`, `tool x done`, `┃ t1 …`, `↳ …` line formats).
- **Task chips** row under the thoughts panel: `t1 · title · running|done|failed`
  with a 6px status dot (running = accent pulse, done = success, failed = danger).
  Clicking a chip opens the Activity panel on the Tasks tab with that card expanded.
- Auto-scroll: stick to bottom only if the user is already within 80px of the
  bottom; otherwise show a "↓ New messages" pill.

**Composer**: textarea autosizes 1–8 lines; Enter sends, Shift+Enter newline,
⌘Enter also sends; send button disabled while empty or while this conversation
has a live stream (`processing`); placeholder "Message aanya…". No attachments
in v1 (the upload endpoint exists; adding drag-drop → `POST /upload` is a v1.1
item — note it in the UI as nothing, not as a disabled button).

**Activity panel**: tabs Live | Tasks. Live = monospace lines, newest at bottom,
color-classified via a port of `classifyLine` (`client/app.js:2277`), grouped by
`task_id` prefix pill, "Clear" button, cap 500 lines. Tasks = cards from the WS
snapshot + `GET /tasks` on open: title, status pill, elapsed, `current_step`,
expandable `recent_activity` log, "Cancel" button for non-terminal tasks
(`POST /tasks/{id}/cancel`, confirm first).

**Settings modal** (⌘, or gear): Server URL (text), API token (password with
"Show" and a hint "currently set · …last4"; blank = keep), Theme (segmented
Dark/Light/System), Chat font size (13–18 stepper, live preview), then a
read-only "Server: build · started" line and "Test connection" button
(`server:health`). Save applies immediately; Cancel reverts. Esc closes.

### 4.4 Designed states

| State | Design |
|---|---|
| Empty (no conversations) | Sidebar shows a quiet centered note "No conversations yet". Chat shows the wordmark at 20px, "Ask aanya anything." and a focused composer. First send creates the conversation (`POST /conversations`, title from first 40 chars as the PWA does) then streams. |
| Empty conversation selected | Just the composer + "Say something to start this conversation." |
| Loading | Sidebar: 8 skeleton rows (shimmer-free — a static `--panel-2` block with 60% opacity pulse at 1.4s). Messages: 3 skeleton pairs. Never a spinner over the whole window. |
| Streaming | Assistant message appears immediately with a 3-dot typing indicator inside the thoughts label ("Working…"), steps appear live; on `answer` the dots are replaced by rendered markdown and the panel collapses unless tasks are still running. |
| Error (request) | Inline error bubble (danger-tinted left border, humanized text, raw on hover title) with a "Retry" link that re-sends the same text. Sidebar/list failures show a one-line banner at the top of that pane with "Retry". |
| Auth failed (401/4401) | Banner across the top of the chat: "The API token was rejected. Open Settings to fix it." with a Settings button. WS reconnects are paused (§7 #3). |
| Locked out (429) | Banner: "Too many failed attempts — the server locked this address for 15 minutes." Shows a countdown from the 900 s constant. |
| Offline / unreachable | Persistent slim banner under the header: "Can't reach aanya at http://127.0.0.1:8010 — is the server running?" + "Retry"; composer stays enabled but send shows the error inline. Status dot grey. Health poll every 30 s. |
| Deleting / renaming | Row shows a subtle inline spinner; optimistic UI for rename (revert on failure with toast); delete waits for the server. |
| Toasts | Bottom-right, 3.5 s, monochrome, used only for non-blocking confirmations ("Conversation deleted", "Settings saved"). |

### 4.5 Streaming behaviour (decisions)

- One `SseStream` per send, keyed by `requestId`, owned by main. Renderer keeps a
  `streams: Map<requestId,{conversationId, messageEl}>`.
- **Switching conversations never aborts** the stream (the server continues the
  run anyway; aborting only loses the client's view). Events for a
  conversation not on screen update in-memory state; on return the thread is
  reloaded from `GET …/messages`, which carries the persisted trace.
- Sending a new message while the current conversation is streaming is blocked
  (send disabled) — same as the PWA. Other conversations may stream concurrently.
- After `answer`, the stream stays open for the task tail; the message shows task
  chips and stays "live" until every task in it is terminal (WS `task` events
  with matching `task_id`, `conversation_id`). A "Stop watching" item in the
  message's "…" menu calls `stream:abort` (client-side only).
- WS is the source for cross-conversation task events and the Live tab; when WS
  is open, SSE `activity` frames are NOT added to the Live tab (dedupe, exactly
  as `client/app.js:3080-3082`); they still drive the message's thoughts panel.
- No "Stop generating" — the server exposes no foreground cancel. Don't fake one.

### 4.6 Markdown

Port `AanyaMarkdown.renderMarkdownLite` + `renderInline` from
`client/app.js:18-273` verbatim into `renderer/markdown.js` (escape-first, then
fixed tags; headings h1–h3, `-`/`*` bullets, ordered lists, fenced code, GFM pipe
tables with alignment). Differences: (1) ```` ```mermaid ```` renders as a plain
code block — no CDN script under the app's CSP, and Mermaid is a heavy dep for
a rare case; (2) links render as `<a>` but clicks are intercepted and sent to
`shell:openExternal`; (3) code blocks get a hover "Copy" button. CSP for the
renderer: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'none'`.

### 4.7 Keyboard

⌘N new chat · ⌘, settings · ⌘K focus sidebar filter · ⌘\ toggle sidebar ·
⇧⌘A toggle activity · ⇧⌘L focus composer · ⇧⌘R rename current · ⌘⌫ delete
current (confirm) · Enter / ⌘Enter send · Shift+Enter newline · Esc closes
menu/modal/lightbox · ↑/↓ in the sidebar filter moves selection, Enter opens.
All live in the native menu (discoverable) and mirrored in renderer key handlers
for when focus is in a web control.

---

## 5. Dev, run, verify

### 5.1 Start the orchestrator (repo root)

```bash
cd /Users/harshmaster/Desktop/Projects/agent
pg_isready -h localhost -p 5432            # Postgres 15 must be up (brew services)
.venv/bin/uvicorn orchestrator.server:app --host 127.0.0.1 --port 8010 --env-file .env
# 8000, 8002-8005 are occupied by unrelated services; 8010 is free.
# --env-file is REQUIRED: importing the app skips main()'s load_dotenv().
# Alternative (also starts the scheduler thread, defaults to :8080): .venv/bin/aanya-server
curl -s http://127.0.0.1:8010/health        # {"ok":true,...}
```

### 5.2 Launch the app

```bash
cd desktop && npm install                   # electron (dev) + ws; first run downloads the Electron binary
npm run dev                                 # = electron .
```

First launch reads `../.env` for the token and pre-fills Settings; Server URL
defaults to `http://127.0.0.1:8010`.

### 5.3 Verification checklist (map 1:1 to features)

1. Backend: `pytest orchestrator/tests/test_conversations.py orchestrator/tests/test_pwa_server.py -q` green; manual `curl -X PATCH … -d '{"title":"x"}'` → 200; `DELETE` → 200 with `detached_exchanges`; repeat `DELETE` → 404; `psql agent -c "select count(*) from exchanges where conversation_id is null"` grew by the detached count.
2. Launch with no settings.json → token auto-filled, status dot green, `/health` build shown in Settings.
3. Empty state renders; first message creates a conversation, streams, sidebar row appears at top with derived title; AI title later replaces it on next list refresh.
4. Streaming: thoughts panel shows `thinking` then `using tool: run_shell(...)` rows live; answer renders markdown (table, code block with Copy, list, link opens in default browser).
5. Background task: ask "in the background, count files on my Desktop" → ack bubble + task chip running → chip turns done and the bubble text becomes the result (via WS `task` done and/or SSE tail) without reload; Tasks tab shows the card; Cancel works on a long task.
6. Reload history: switch away and back → identical rendering (thoughts collapsed with step count, chips, outcome text); `processing:true` shows the header indicator when reopening a thread mid-run.
7. Sidebar: pagination past 30 rows; ⌘K filter; hover "…" → Rename inline (Enter/Esc/blur) and Delete with confirm; deleting the current thread selects the next; context menu themes correctly in both modes.
8. Themes: dark and light both pass a squint test — no pure-blue whites, accent only on the listed elements; System follows macOS appearance change live.
9. States: stop the server → unreachable banner + grey dot within 30 s, send shows inline error with Retry; restart → banner clears, WS reconnects with backoff (watch `ws:state` in DevTools console). Put a wrong token in Settings → single 401 banner, WS stops retrying, **no lockout** (verify `curl` with the right token still works). Fix the token → reconnects immediately.
10. Window: bounds restored across relaunch; traffic lights sit in the sidebar header; drag region works; ⌘Q quits cleanly (streams aborted, WS closed, settings flushed).
11. Security: DevTools `window.aanya.token` undefined; `require` undefined in renderer; external `<a>` never navigates the window; CSP violations absent in console.

---

## 6. Build order (suggested, each step runnable)

1. Backend helpers + routes + tests (§1).
2. `desktop/package.json`, `main.js` window + menu + settings + `.env` bootstrap; blank `index.html` loads.
3. `lib/api.js` + `api:request`; renderer sidebar list/pagination/new/rename/delete; settings modal; states (loading/empty/error/unreachable).
4. Messages view + history hydration from `format_pwa_messages` + markdown port.
5. `lib/sse.js` + `stream:*`; live thoughts/steps; answer resolution.
6. `lib/wsclient.js` + `ws:*`; task chips, Live/Tasks panel, lockout guard.
7. Themes, keyboard, polish pass against §4.4; run §5.3.

---

## 7. Top pitfalls and chosen mitigations

1. **SSE parsing in main with `fetch`**: chunks split mid-line; comment frames `: keep-alive` every ~1 s; blank-line delimited events. Mitigation: `lib/sse.js` accumulates a string buffer from `for await (const chunk of res.body)` (TextDecoder streaming), splits on `\n\n`, ignores lines not starting with `data:`, `JSON.parse` per line in try/catch (a bad line is dropped, never kills the stream). Set no request timeout (the tail can last 45 min); use `AbortController` only for explicit abort/quit.
2. **Stream lifetime vs UI**: switching threads or sending elsewhere must not kill a live run; the answer bubble must resolve even if the tail dies. Mitigation: streams are owned by main and keyed by `requestId`+`conversationId`; renderer resolves the bubble on `answer` and treats a later `closed{reason:'network'}` as a quiet Live-tab note, not an error (exactly the PWA's `answered` flag logic, `client/app.js:3022,3116-3128`).
3. **Lockout by our own reconnect loop**: 5 bad tokens → 15-minute IP lockout, and a WS reconnect loop with a stale token burns those 5 in seconds — then even correct requests 429. Mitigation: `lib/api.js` and `lib/wsclient.js` share an `authState`: on any 401 / WS close 4401 set `auth-failed`, **stop all retries**, surface the banner; only a `settings:set` that changes the token (or a manual Retry, max once per 30 s) resets it. On 429 / 4408 set `locked` with a 900 s countdown and no automatic retries.
4. **WS reconnect storms / half-open sockets**: exponential backoff 500 ms → 15 s + jitter (PWA constants, `client/app.js:1991-1993`); answer server `ping` with `pong`; treat 40 s without any frame as dead and reconnect; on `snapshot` reconcile task chips/cards (statuses may have changed while disconnected); reset backoff on `open`.
5. **Token handling**: default from `.env`, editable in Settings, never in renderer. Mitigation: main-only storage (0600 file), masked `settings:get`, Bearer header on HTTP and WS (no query-string token anywhere), blank token field = keep existing.
6. **macOS chrome**: `hiddenInset` traffic lights overlap content; a frameless window has no drag region; default Electron menu lacks Edit roles so ⌘C/⌘V die in the textarea. Mitigation: 44 px `-webkit-app-region: drag` bars in both the sidebar header and chat header (interactive children `no-drag`), full native menu with `role` items for Edit/Window, `app.dock.setIcon` in dev, `app.setName`.
7. **Renderer security defaults**: `contextIsolation:true`, `sandbox:true`, `nodeIntegration:false`, strict CSP meta, `setWindowOpenHandler` deny, `will-navigate` prevent, intercept `<a>` clicks → `shell:openExternal` with scheme allowlist; markdown output is escape-first (ported renderer) so tool output/answers can't inject HTML.
8. **Window state**: restore off-screen or on a disconnected display; save-on-every-resize thrash. Mitigation: validate saved bounds intersect a current display, debounce saves 300 ms, write settings atomically (temp file + rename).
9. **Wrong server module entry**: `uvicorn orchestrator.server:app` without `--env-file` → `AANYA_API_TOKEN` unset → every request 503 "server misconfigured" and no DB. Mitigation: §5.1 command as written; the app's unreachable/503 banner text points at this ("is the server running with .env loaded?").
10. **Delete semantics**: exchanges detached to NULL join the TUI's voice-day groups. Accepted per spec; documented in §1.1 with the optional `detached_from` follow-up.

---

## 8. Explicitly out of scope for v1

Packaging/signing (electron-builder), attachments/upload and push-to-talk,
server-side search, drag-resizable panes, Mermaid rendering, a foreground
"stop generating" control (no server endpoint), multi-window, auto-update.
