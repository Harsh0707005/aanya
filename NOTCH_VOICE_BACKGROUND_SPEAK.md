# Notch voice: background results are spoken, and the notch stays clean

## What was verified

**Bug 1, before the fix** (`~/Documents/aanya-notch-evidence/repro-before.json`). A local HTTP stub on `127.0.0.1:18010` held `/ask/stream` open for 2200 ms after the answer, the way the brain's task tail does. The only `POST /speak` was the acknowledgment, at **2917 ms**. The task finished at **2748 ms** and the stream closed at **2749 ms**. `ackAfterTaskFinish` and `ackAfterStreamClose` are both true. `resultSpoken` is false. One tool event carried the raw line `using tool: cursor_agent(prompt=Inspect worker t7 …)`.

**Bug 1, after the fix** (`~/Documents/aanya-notch-evidence/repro-after.json`, `summary.ok: true`). Same stub, same hold.

- Acknowledgment `POST /speak` at **530 ms**, 9 ms after `answer_sent` (521 ms) and **before** `task_finished` (2722 ms). Text: `On it, I am pulling the latest status.`
- Result `POST /speak` at **2736 ms**, after the task finished. Text: `Your task, check-the-server-internal-worker-title-that-clips, is done. The server is healthy and serving traffic on port eighty ten.`
- `capture.play` ran for both (3244-byte wavs). `toolEvents` is empty. A `working` phase was published before the result.
- A synchronous answer (`Four.`, no task) produced exactly one `/speak`.
- Two `/ws` workers produced one consolidated `/speak`: `Your task, alpha, is done. Alpha is ready. Heads up — the task beta ran into a problem. disk full`. The first worker finishing did not speak on its own.

**Bug 2** (`~/Documents/aanya-notch-evidence/notch-metrics.json`). Isolated Electron (`CFFIXED_USER_HOME=/tmp/aanya-notch-harness-home`, `--remote-debugging-port=9337`, fake audio `orchestrator/voice/wakeword_training/positive_samples/aanya_001.wav`). Real `notch-window.js`, engine not started. Window content size **179×94**.

- Working, light and dark (`notch-working-light.png`, `notch-working-dark.png`): phase `working`, three dots, `#tool-label` hidden and empty, body text has no worker/tool/task title. Still `working` and visible after 4.5 s (past the 4 s idle hide).
- Speaking (`notch-speaking-light.png`): answer text `The server is healthy…` (22 characters, shortened from the full sentence). `#answer` `scrollWidth` 136 = `clientWidth` 136. Muted warning `muted · turn it up` fits (`scrollWidth` 118 = `clientWidth` 118).
- Pixels inside the notch rect, alpha ≥ 16: light 32632 opaque / 0 with B > R; dark 32632 / 0; speaking 67000 / 0.
- Reduced motion (`notch-metrics-reduced.json`, `--force-prefers-reduced-motion`): `prefers-reduced-motion` matches, dot `animationName` is `none`, opacity ≥ 0.8, dots still shown (`notch-working-reduced.png`).

**Tests.** `npm test` in `desktop/` exited 0. That chain includes `test-notch-geometry`, `test-notch-settings`, `test-voice-engine`, and the new `test-voice-announcements`. `node scripts/test-notch-copy.js` is not in that chain; run on its own it passed (10). No new failures.

## What was not verified

- Nothing was sent to the live brain on port 8010 (pids 76765 / 76773 / 76758 were left running).
- No packaged DMG, and no acoustic check in the room. Playback is proven by `capture.play` receiving the wav `/speak` returned, not by hearing it.
- `/ws` delivery was proven by feeding `ingestWsEvent` the brain's task-event shape, not by a live socket to aanya-server.
- Light and dark app themes do not change the notch CSS. Both captures are the same near-black surface; the theme switch was applied and recorded (`theme: dark` on the dark capture).

## Spoken form is a second brain pass (2026-09-27)

The full text on screen stays the full text. Voice asks the brain to say only the part that matters, with one tool-less completion (`orchestrator/spoken.py`). No character cap.

**What `/speak` received** (`~/Documents/aanya-notch-evidence/spoken-stub.json`). Stub brain `127.0.0.1:18010`, real `createVoiceEngine`, every `/ask/stream` body had `voice: true`.

- Immediate reply. SSE `answer` was the full paragraph. `POST /speak` text: `The server is healthy.` The published answer event was the full paragraph: `The server is healthy and serving traffic on port eighty ten. Disk is forty percent full. Uptime is four days.`
- Two workers (`alpha-worker-title` done, `beta-worker-title` failed). `POST /summarize` kind `completion` carried the full consolidated result (`Alpha is ready.` and `disk full`). Phase was `working` at the start of that request and still `working` 400 ms later, and no `/speak` happened during that wait. The completion `POST /speak` text: `Both checks finished. One is ready, and the other ran out of disk.` That string has no `t1`/`t2`, no worker titles, and no `working —`.
- `/summarize` returned HTTP 500. The completion `POST /speak` text was the deterministic announcement: `Your task, check the server, is done. The server is healthy.`

**Answer field, one provider call, no store write** (`~/Documents/aanya-notch-evidence/spoken-brain.json`). In-process TestClient, not port 8010.

- Text stream answer event: `{"type":"answer","answer":"The server is healthy and serving traffic on port eighty ten. Disk is forty percent full. Uptime is four days."}`
- Voice stream, summary present: the same `answer` string, plus `"spoken":"The server is healthy."`
- Voice stream, summary `None`: the same event as the text stream. No `spoken` key.
- `POST /summarize` on `Your task, alpha-worker-title, is done. Alpha is ready. Heads up — the task beta-worker-title ran into a problem. disk full` made exactly one `complete()` call with `tools=None`. Spoken result: `Alpha is ready, but beta couldn't finish because its disk is full.`
- Row counts immediately before and after that `/summarize` were identical: exchanges 2812, conversations 146, tasks 1291, pending_turns 0, actions 44343.

**Notch, working, light and dark** (`~/Documents/aanya-notch-evidence/notch-spoken-metrics.json`, `notch-working-light.png`, `notch-working-dark.png`). Isolated Electron, `userData` `/tmp/aanya-notch-spoken-home`, debugging port 9338. Phase `working`, height 46px, `#tool-label` hidden and empty, `#content` `scrollWidth` 179 = `clientWidth` 179. Visible body text empty. Opaque pixels (alpha ≥ 16): light 32632, dark 32632. Pixels with B > R: 0 and 0. Pixels breaking R ≥ G ≥ B: 0 and 0.

**Tests.** `cd desktop && npm test` exited 0 (voice-engine 16, voice-announcements 9, no failures). `.venv/bin/python -m pytest orchestrator/tests/test_spoken.py orchestrator/tests/test_activity_stream.py orchestrator/tests/test_ws_hub.py` — 62 passed. `py_compile` and import of `orchestrator/spoken.py` and `orchestrator/server.py` succeeded.

## What this pass could not verify

- The live brain on port 8010 (pids 76765 / 76773 / 76758) was not restarted, so that process does not have `spoken.py` or `POST /summarize` yet.
- No packaged DMG. The desktop path was proven with Node against a stub, which is the same engine the packaged app ships, but the DMG itself was not built or launched.
- No acoustic check in the room. `/speak` received the strings above; playback was the engine's capture stub, not speakers.
- A live background task on :8010 was not run.

## Reads that were wrong

None. `voice-engine.js` did publish the raw streamed line as a tool name. `processUtterance` was the only speech path and did not subscribe to task lifecycle. The three `working —` sites in `notch.js` were real. `notch-copy.js` is `MAX_CHARS = 22`, `MAX_WORDS = 6`. `sendToRenderer` reaches only the main window; `/ws` now also goes to `notchController.ingestWs` when that controller already exists. `voice-relay.js` was not used as the lifecycle source.
