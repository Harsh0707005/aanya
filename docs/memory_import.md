# Bringing memory over from another assistant

A person who used ChatGPT, Claude or any other assistant can hand aanya what
that assistant knows about them. It is separate from Teach aanya: nothing is
recorded or demonstrated. aanya reads the export and keeps what will still
matter later, as ordinary memories.

## Three ways in

| Way | What the person does |
|---|---|
| Upload the export | Downloads their data export from ChatGPT or Claude and drops the zip in Memory → Bring memory over. |
| Let aanya get it | One button. A background task opens the service in aanya's own browser, asks for the export, and hands the zip to `import_memory` when the emailed link arrives. If she cannot reach the email she says so, and the person uploads the zip themselves. |
| Paste a handover | For any other assistant: copy the prompt aanya shows, paste it into that assistant, paste its answer back. |

## What happens to the file

1. Saved under the person's own folder: `<workspace>/imports/<id>/` for a
   user on the shared server, `~/.aanya/memory_imports/<id>/` for the owner.
2. Read (`parse.py`). The format is recognised from the content. Read: custom
   instructions, saved memories, project instructions, and each conversation's
   own messages with a short clip of each reply for context. `conversations.json`
   is read one conversation at a time, so a large export does not need to fit in memory.
3. Planned (`process.plan`). Stated material first, then conversations newest
   first, until `AANYA_IMPORT_MAX_CHARS` (default 3,000,000) is used. What is
   left out is counted and shown.
4. Extracted, four parts at a time, on the cheap model, with secrets redacted.
5. Saved through the usual dedup path. Each memory is marked "Imported from
   ChatGPT" (table `memory_origins`), is never fully trusted (0.9 at most, 0.75
   from a conversation), and an old fact about a passing state goes straight to
   "Needs a look".
6. The file is deleted once the job succeeds (`AANYA_IMPORT_KEEP_RAW=1` keeps
   it). After a failure it is kept so "Try again" works.

## When "let aanya get it" needs the person

The fetch is a background task driving her browser, and several steps can need
the person (signing in, a verification code, an inbox she cannot read). It no
longer keeps trying other routes. The import goes to `needs_you` with one
plain sentence, and the app shows it in the dialog, in the Memory strip and as
a toast, with three buttons: Try again, Open aanya's browser, Upload it myself.

It gets there three ways (`process.start_fetch`):

1. The task says so: `import_memory(action='need_user', message=…)`. That call
   also stops the task.
2. The task ends for any reason while the import is still waiting.
3. It is still waiting after `AANYA_IMPORT_FETCH_MAX` seconds (default 1200):
   the task is stopped.

A waiting import whose task no longer exists (a restart) is handed over the
next time the list is read. `POST /memory/imports/{id}/fetch` lets her try
again on the same import.

## Routes (bearer auth, user-scoped, under `/memory*` in Caddy)

- `GET /memory/imports`: the caller's imports, newest first, with progress.
- `POST /memory/imports`: multipart `file`, `source` (`chatgpt`, `claude`, `other`), optional `label`.
- `POST /memory/imports/text`: `{source, text, label}`.
- `POST /memory/imports/browser`: `{source}`; starts the fetch task.
- `GET /memory/imports/prompt`: the handover prompt.
- `POST /memory/imports/{id}/retry`
- `DELETE /memory/imports/{id}?forget=true`: remove it (stops it if running);
  `forget` also deletes every memory it added.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AANYA_IMPORT_MAX_UPLOAD_MB` | 2048 | Largest file accepted. |
| `AANYA_IMPORT_MAX_CHARS` | 3000000 | How much text one import reads. |
| `AANYA_IMPORT_KEEP_RAW` | off | Keep the file after success. |
| `AANYA_IMPORT_DIR` | unset | Put import files somewhere else (tests). |

## Not verified

The export readers were written from the known layout of ChatGPT and Claude
exports and tested on files built to that layout, not on a real export. The
"let aanya get it" route has not been run against a real account.
