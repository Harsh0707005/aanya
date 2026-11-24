# Listening

aanya hears a meeting, a call or any conversation on the person's computer
while they have it switched on, and keeps what was said: a live transcript,
notes, and the recording. It is not tied to any app: she records the
microphone and whatever the computer plays, so Google Meet in a browser, a
WhatsApp call, Zoom, Teams, a video or people in the room are all the same.

## Starting and stopping

Only the person starts it:

- the **Listen** screen in the desktop app (sidebar), Start listening
- `⌘⇧Y` / `Ctrl+Shift+Y` (works from inside the meeting while listening)
- asking aanya ("listen to this meeting") — the `listen` tool, `start`

A red pill stays at the top of the screen for as long as she listens, with the
time, a level meter and Stop. It stops by itself after 15 minutes with no
sound at all, and after 6 hours.

## What is recorded

Two tracks, kept apart:

| track | what | how |
|---|---|---|
| `mic` | the person | `getUserMedia` |
| `system` | everyone else: the computer's own sound | macOS and Windows: `getDisplayMedia` answered by Electron with loopback audio. Linux: the sound server's "Monitor of ..." input |

On macOS the system track needs **Screen & System Audio Recording**. Without
it she records the microphone only and says so, with a button to the setting.

A headset or AirPods connected or removed mid-conversation: the track is
opened again on the new device, into the same recording
(`renderer/listen-recorder.js` `reopen`).

Each track is recorded as complete webm/opus files of 45 to 75 seconds, cut at
a pause where there is one. Recording goes through a Web Audio node, so a
silent system track still advances in time.

## From audio to memory

Desktop (`desktop/lib/listen-mode.js`):

1. `POST /listen/sessions` → an id.
2. Each piece is written to a spool folder, uploaded
   (`POST /listen/sessions/{id}/segments`), then deleted. Uploads retry for as
   long as listening runs. What cannot be sent stays on disk and goes out later
   (`resumeSpool`, also at the next launch).
3. Stop → `POST /listen/sessions/{id}/finish`.

Server (`orchestrator/listen/`):

1. Each non-silent piece is transcribed on arrival (`whisper-1`, language
   detected; `AANYA_LISTEN_LANGUAGE` pins one). Lines are filtered for the
   things Whisper writes over silence.
2. `process.lines()` merges both tracks: microphone lines are "You", system
   lines "Others". A microphone line that repeats what the computer just
   played (loudspeakers) is dropped. With nothing on the system track there
   are no speaker labels.
3. On finish: notes from the utility model (title, summary, topics, decisions,
   action items, open questions, people, up to 5 lasting facts), the whole
   conversation saved to the knowledge corpus (origin `listen`) so later chats
   recall it, facts saved as memories, and the pieces joined with ffmpeg into
   `recording.webm`.

The audio is kept, in the person's own folder on the server:
`~/.aanya/users/<id>/listen/<session>/` (the owner / dev: `~/.aanya/listen/`).
Deleting a conversation removes the transcript, notes, corpus document, facts
and audio.

A conversation still marked listening with no audio for 20 minutes (the app
quit) is finished from what arrived, when the list is next read and at server
start.

## Asking about it

- While listening, the request context tells aanya she is listening and to
  read the live transcript (`core._listen_block`).
- `listen(action='get' | 'search' | 'list')` reads any conversation; `get`
  takes `last_minutes` and `query`.
- The corpus document means a plain question in any chat finds it.
- "Ask aanya about this" on a conversation opens a chat with it named.

## Routes

`POST /listen/sessions`, `POST …/{id}/segments`, `POST …/{id}/finish`,
`POST …/{id}/reprocess`, `GET /listen/sessions`, `GET …/{id}`,
`PATCH …/{id}` (rename), `GET …/{id}/audio`, `DELETE …/{id}`. Same sign-in as
the chat API; everything is scoped to the caller. `/listen/*` is in both Caddy
matchers.

## Checking it

- `orchestrator/tests/test_listen.py`, `desktop/scripts/test-listen-mode.js`
- `npx electron scripts/verify-listen-electron.js <dir> [s]`: the real recorder
- `npx electron scripts/verify-listen-e2e.js [s]` with `AANYA_E2E_URL` and
  `AANYA_E2E_TOKEN`: recorder, uploads, transcription, notes, recording

## Found on the first real recording (2026-11-25)

A 97 second recording came back with 15 seconds missing and one sentence
repeated three times. Causes, each with a test:

- The noise filter dropped real speech that followed a silence (Whisper gave
  it no_speech 0.61 with a confident avg_logprob of -0.25). A line is now
  dropped only when the model is also unsure of the words.
- The previous lines were passed as the prompt for the next piece, and the
  model wrote them out again. Nothing said is used as a prompt now, and no
  prompt is sent at all (the voice-mode word list made it stop punctuating).
  `clean_lines` also drops a sentence repeated straight after itself.
- A piece could be transcribed twice (finalize re-queued one already running).

`POST …/reprocess` on a finished conversation transcribes it again from the
kept recording; the tracks are one by then, so that result has no You / Others
labels.

## Found on the second real recording (2026-11-25)

The lines of the two tracks were interleaved wrongly: a question asked at
0:44 was saved at 0:30, in the middle of what the other side said. Measured
causes and what changed (`process.transcribe_file`):

- **The model's timestamps are wrong across silence.** A piece that opens
  with 14 quiet seconds came back with its first sentence at 0.0. Timing now
  comes from the audio: ffmpeg `silencedetect` finds the stretches with sound,
  only those are sent (joined, with a short gap), and each line is mapped back
  to where its sound really was. A silent piece is not sent at all.
- **The end of a piece cut mid-sentence was sometimes left out** (five seconds
  on one piece). Any stretch with sound that got no words is transcribed once
  more on its own (`unheard`).
- **Some runs came back with no capitals or full stops.** Such a piece is asked
  for once more with a short neutral style example, and that answer is used
  only if it is written properly and has not lost words.
- **Misheard names** ("clod code" for "Claude Code"): after the transcript is
  complete, the utility model lists terms it is sure were misheard and only
  those are replaced (`find_corrections`). Nothing else is reworded.

Tried and rejected, with the same two recordings: `gpt-4o-transcribe` and
`gpt-4o-mini-transcribe` cut sentences short (one returned 10 of 33 words of a
question), and a vocabulary prompt to whisper-1 fixed "Claude" but dropped a
20 second passage elsewhere.

## Who it was with, and finding it again

- **Calendar** (`listen/calendar.py`): when listening stops, the person's
  connected Google Calendar accounts (Composio, read-only) are asked what was
  on at that time. The timed event that overlaps the conversation most gives
  it its name (unless the person named it) and its people
  (`notes.calendar = {title, attendees, start, end, account}`). No connected
  calendar or no event means no match. `AANYA_LISTEN_CALENDAR=0` turns it off.
- **Memory**: a fact saved from a conversation is linked to it
  (`listen_memories`), and the Memory screen shows "Heard in “<title>” on
  <date>" as its source.
- **List**: `GET /listen/sessions?since=&until=&q=` (ISO times bounding the
  start, and a search of what was said). The Listen screen has All / Today /
  Yesterday / This week / This month, From and To dates and a search box;
  items are grouped by day and show start and end time, length, kind and who
  it was with. The tool's `list` takes `date_from` / `date_to`.
- **Screen sharing**: the pill is marked as protected content
  (`setContentProtection`), so it is left out of screen shares and recordings.
  Measured on macOS 26.5: absent from both the system screenshot tool and
  Chromium's capture. Windows 10 2004+ excludes it too; some macOS 15 builds
  are reported to ignore the flag; Linux has no such switch.

## Not done

- Telling apart several people on the "Others" side, or in a room.
- A piece being recorded when the app quits is lost (at most about a minute).
- aanya's own spoken replies during a conversation land on the system track.
- No usage limit on listening time.
- The older Mac-only `meetings` tool is still there for the owner's local use.
