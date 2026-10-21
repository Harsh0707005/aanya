# Learn mode — teach aanya by demonstration

You show aanya how you use a website or an app, and talk her through it the
way you would show a colleague. She records the screen, your narration and what
you click and type, then turns it into knowledge she already knows how to use:
a map of the site, a guided procedure, and a few remembered facts. The next time
you ask ("what's my attendance on my university portal?") she goes straight to
the page and steps you showed her.

## Using it

| Way | Start | Stop |
|---|---|---|
| Voice / chat | "aanya, learn this", "watch how I check grades on my portal" | "that's it", "stop learning" |
| Desktop app | Sidebar → **Teach aanya** → Start teaching (optional topic) | Stop on the red pill or in the app |
| Anywhere | ⌘⇧L | ⌘⇧L |

While recording, a red pill sits at the top centre of the screen on every Space
with the elapsed time and a Stop button. The notch is untouched. Recording stops
by itself after `AANYA_LEARN_MAX_SECONDS` (default 30 min) and what was captured
is kept.

Narrate as you go. Narration is the most important signal: "if you want grades,
go here" is mapped to the clicks, URLs and frames around that moment. A
recording with no narration and almost no clicks or typing is not learned from
at all (it fails with "Nothing to learn"), because a model shown an idle screen
will still invent something.

## How it works

```
Mac (desktop app)                                   brain (aanya-server or local)
 aanya_learn_rec (Swift)                             POST /learn/sessions
   ScreenCaptureKit, main display, ~2 fps,             └─ learn/process.py (background thread)
   ≤1440 px, H.264 + mic AAC  → screen.mp4                 1 privacy-scrub events.jsonl (overwrites it)
   CGEventTap + AX + NSWorkspace → events.jsonl           2 narration → timestamped segments
 lib/learn-mode.js  (spawn, stop, upload, poll)           3 merge events + narration → timeline
 lib/learn-window.js (pill, ⌘⇧L, learn:* IPC)             4 ≤40 keyframes → ffmpeg JPEGs (1280 px)
 renderer/learn.js  (Teach aanya surface)                 5 vision model per ≤10 frames (+1 merge call)
 device-link wire tool `learn_mode`                        6 persist → site_memory, app_memory,
                                                             workflows (guided), memory facts
                                                           7 delete raw video/audio
```

* **Recorder**: `orchestrator/learn/recorder/` (source + `build.sh`), built on
  first use into `~/.aanya/bin/aanya_learn_rec` and rebuilt when its source
  hash changes (stamp file next to the binary). Needs the Xcode command line
  tools.
* **Narration**: Apple SpeechAnalyzer on-device when `VOICE_STT_ENGINE=apple`
  and it is available (the Apple helper now returns timestamped `segments`),
  otherwise OpenAI `whisper-1` `verbose_json` segments.
* **Extraction**: the screen-snip vision model (`screen_snip._load_provider`,
  gpt-4.1-mini when an OpenAI key exists), through `ModelProvider` with
  `Message.images`. The model sees a compact text timeline plus keyframes —
  never the whole video. A 3–5 minute session is usually one or two calls.
* **Retrieval needs no new plumbing**: `core.run` already injects the site map
  for a host named in a request, app notes for a named app, saved workflows by
  semantic match on their description (which carries the taught steps), and
  relevant memories. Verified end to end: after learning a portal, "what is my
  attendance on my university portal" gets the learned workflow and memory in
  context, and naming the site also brings the page map.

## The bundle

Uploaded as multipart to `POST /learn/sessions`:

| Field | Content |
|---|---|
| `events` (file, required) | `events.jsonl`, one JSON object per line, each with `t_ms` since recording start |
| `video` (file) | `screen.mp4`, H.264 video ~2 fps, AAC microphone audio muxed in |
| `audio` (file, optional) | separate narration track, if a client records one |
| `topic` | what is being taught, free text |
| `meta` | JSON: `duration_ms`, `event_count`, `started_at`, `permissions`, `app_version`, `platform` |
| `device` | the Mac's name |

Event types: `start`, `app` (`bundle_id`, `name`), `window` (`title`; a title
must hold ~1 s before it is logged so spinners in titles are not noise), `url`
(`url`, `title`; Chrome/Brave/Edge/Arc/Vivaldi/Safari via AppleScript, 1 s
poll), `click` (`x`, `y`, `button`, `clicks`, `element` = the AX element under
the pointer: `role`, `subrole`, `title`, `label`, `placeholder`, `url`, `value`
unless secure), `scroll` (≤1/s), `typed` (a run of typed text: `text`, `field`,
`end` = return/tab/click/pause/…), `key`, `shortcut` (`keys`, e.g. `cmd+c`),
`warning`, `stop`.

## Privacy

* Text typed into a secure field (`AXSecureTextField`) is never written by the
  recorder: the event says `"<redacted>"` and the keystroke count. When macOS
  Secure Input is on, keys are not delivered to the tap at all.
* Shortcuts record the keys only (`cmd+v`), never what was copied or pasted.
  The clipboard is never read.
* The brain filters the log again before storing it or showing it to a model
  (`orchestrator/learn/privacy.py`): runs in fields labelled password /
  passcode / PIN / OTP / CVV / card number, short all-digit codes, and long
  high-entropy tokens become `<redacted>`; secure-field values are dropped;
  `redact.redact` strips keys and tokens from every remaining string. The
  unscrubbed log is overwritten.
* The model is told to record WHERE things are, never values (grades, balances,
  other people's names).
* Raw video/audio are deleted after successful processing unless
  `AANYA_LEARN_KEEP_RAW=1`. The scrubbed log, keyframes, timeline and summary
  stay until the session is deleted.
* Sessions are user-scoped (`user_scope`): a user only sees, reprocesses and
  deletes their own. In production, learned site/app notes go through the
  existing `shared_knowledge` sanitiser like any other landmark.

## Endpoints (bearer auth, same as the chat API routes)

| Route | |
|---|---|
| `POST /learn/sessions` | upload a bundle → `{id, status:"processing"}`; processing starts in the background |
| `GET /learn/sessions` | the caller's sessions, newest first |
| `GET /learn/sessions/{id}` | one session with its full extracted `knowledge` and what was `saved` |
| `DELETE /learn/sessions/{id}` | delete the session and its files |
| `POST /learn/sessions/{id}/reprocess` | run the pipeline again (without frames/narration once the raw video is gone) |

`/learn/*` is in both `@api` matchers in `deploy/Caddyfile`.

## Re-teach / extend an earlier session

A learned session can be shown MORE and merged into, instead of taught from
scratch. The desktop card has a **"Re-teach / add to this"** button
(`learnStart({extend: <id>})`); the recording uploads to
`POST /learn/sessions/{id}/extend` as a hidden CHILD row
(`learn_sessions.extends_session_id`, never listed on its own). The child is
processed like any session — so its save-time consolidation supersedes the
parent's overlapping workflows and reinforces its landmarks — then
`process.process_extend` folds the child's knowledge into the parent
(`_merge_knowledge`: union sites/apps/facts, newest-wins on a same-titled
procedure, saved-artifact ids unioned) and deletes the child row (never
unlearn — the child's artifacts are the live merged ones). The parent shows
processing → learned throughout; a failed re-teach leaves the original intact
and surfaces why. The `learn_mode` tool's `start` action also accepts `extend`.

## Learn-time references

If the narration tells aanya to consult external material ("to understand this
better, refer to the file/codebase at X", "check the spec at <url>"), that
material informs the lesson but is NOT a step repeated on every run.
`learn/references.py` detects a referral (a cue — refer/check/see/look-at/
read/consult — plus a path or URL, and for a bare path a subject word like
file/codebase) in the narration, reads it ONCE during post-processing (a text
file, a shallow codebase listing + a few small text files, or a URL — bounded,
text-only, best-effort; local reads are skipped for a non-owner in production),
and feeds it to the extractor marked "use to understand; do NOT turn reading
these into workflow steps". What was consulted is recorded in
`knowledge.references`.

## Workflow consolidation

Both ways a workflow is saved (the autonomous capture and learn-mode persist)
go through `workflows/rules.redundant_workflow`: a new workflow that names the
same target site/app as an existing one supersedes it (newest teaching wins)
rather than coexisting, so re-teaching a procedure updates it instead of
leaving several overlapping fragments. One teaching session's procedures for
the same target are also merged into a single workflow
(`learn/persist._merge_procedures`).

## The `learn_mode` tool

`learn_mode(action=start|stop|status|list|forget, topic?, session_id?)`.
The brain always runs the handler (`runs_on="server"`, classified PLATFORM in
production) and forwards start/stop/status over the device link to the
caller's own connected Mac that advertises `learn_mode`; with no such Mac it
says to open the desktop app. `list` and `forget` use the store; `forget`
also removes the site/app notes and workflows that session taught.

## macOS permissions (for the app that launches the recorder)

| Permission | Without it |
|---|---|
| Screen Recording | recording cannot start; the error says so |
| Microphone | no narration; reported as a warning |
| Accessibility + Input Monitoring | no clicks/typing in the log; reported as a warning |
| Automation (browser) | no URLs in the log; logged as a `warning` event |

## Flags

| Variable | Side | Default |
|---|---|---|
| `AANYA_LEARN_DIR` | brain | `~/.aanya/learn_sessions` |
| `AANYA_LEARN_KEEP_RAW` | brain | off |
| `AANYA_LEARN_MAX_UPLOAD_MB` | brain | 1024 |
| `AANYA_LEARN_MAX_SECONDS` | desktop | 1800 |
| `AANYA_LEARN_KEEP_LOCAL` | desktop | off (local bundle removed after a successful upload) |
