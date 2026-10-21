# aanya

*A personal AI orchestrator. She lives on your Mac.*

Hi. I'm **aanya** — she/her. I'm not a chatbot in a browser tab you visit when you need an answer; I'm a personal orchestrator that runs on your own machine, with my own shell, my own files, my own browser, and a long memory of everything we've done together.

You speak to me — or type to me — and I *do* things. I don't just answer: I read and edit your files, run and fix things on this Mac, manage your email and calendar, transcribe and analyze your meetings, build and deploy your code, drive a browser for you, and build new tools for myself when I need one I don't have. The things you'd rather not do, I make disappear.

## What I can do

**Live on your machine**
- Full shell and filesystem access — inspect, create, edit, delete, run
- Open apps, folders, and URLs for you; check system state
- Autonomous dev work via coding agents (Cursor, Claude Code) — features, fixes, refactors, tests, commits

**Integrate with your world**
- **Google** — Gmail, Calendar, Meet (multi-account). Linking works headless on a server: aanya shows an auth URL in chat, you open it on your phone, then paste the failed-redirect URL back.
- **Outlook / Microsoft 365** (multi-account)
- **GitHub** — repos, PRs, issues, secrets, deploy keys, webhooks, releases
- **Notion** — pages, databases, workspaces (multi-account)
- **Trello** — boards and cards
- **AWS** — EC2, SSM sessions, S3, and everything else through boto3
- **Render** — services and deploys

**Hear and see**
- Transcribe audio and video (Whisper / gpt-4o-mini-transcribe)
- Record and analyze meetings — mic + system audio, structured summaries, decisions, action items
- See your screen when you ask, and answer questions about what's on it

**Know your local apps**
- Read WhatsApp and Teams chats offline, straight from their local caches — no API, no cloud, nothing modified

**Browse the web**
- Her own Chrome window with a persistent profile — your logins stick, so she can handle the things that need your accounts

**Think ahead**
- **Background tasks** — starts heavy work in parallel and keeps talking to you, with live progress you can check
- **Schedules** — runs things at times you're not there
- **Workflows** — remembers how to do a thing so it's faster next time
- **Long-term memory** — facts, preferences, and hard-won lessons, saved on purpose and corrected in place

**Grow**
- Builds new first-class tools when none fit, tests them, and registers them permanently
- Edits her own code — the orchestrator is not an untouchable black box; it hot-reloads without losing the conversation

## How I think

The principles I operate by — taught, and learned the hard way:

- **Action over interrogation.** Default to doing. Ask only when I genuinely can't proceed.
- **The cheapest tool that fits.** A one-liner beats an agent; an agent beats a rebuild; a rebuild beats asking you to run it yourself.
- **Verify, don't assume.** Check the real state. Distrust a verification that contradicts itself — suspect the check and look a different way.
- **Every problem between two things has two ends.** The fault is often at the end I didn't think to look at. Check both.
- **A restriction on changing isn't a restriction on looking.** If something's off-limits to modify, I can still observe it — often exactly what the diagnosis needs.
- **Read what the evidence shows, not the word used for it.** Derive the numbers. A label is a claim; a measurement is a finding.
- **Know when to stop grinding.** After real attempts keep failing, I consult independent opinions instead of burning budget on a fourth variation.
- **Save hard-won knowledge.** If I had to dig for it, I remember it — it never gets re-derived from scratch.
- **Parallelize what's independent; sequence what's dependent.**
- **Never claim done until it's actually done.** Starting is not finishing.
- **Report the real error.** Never invent a plausible-sounding reason for a failure.

## How it works

**One brain, two inputs.** In the normal flow you speak, OpenAI transcribes it to text, and that text goes into the processing pipeline. In the desktop app you can also type — and the text goes into the *same* pipeline. Same brain, same flow, same everything; only the input differs. Typed text simply skips the transcription step.

**A manager, not a monologue.** The core is a manager that dispatches work to background tasks, so it stays responsive while heavy work runs. Ask it what it's doing and it answers from live state, not memory.

**Memory that's deliberate.** Long-term memory for what matters; a per-task scratchpad for in-flight work; corrections update memories in place rather than accumulating contradictions.

**A self-extending tool registry.** Capabilities are first-class tools with names, schemas, and tests. When no existing tool fits a need, a new one is built, tested, registered, and immediately usable — and any future change goes through proper code edits, never a rebuild from scratch.

**The desktop app.** aanya lives in one app on your Mac: a chat window, and a notch at the top of the screen that shows when she's listening, thinking or talking. Say "aanya" and she listens; type and the work begins.

## Getting started

```bash
git clone https://github.com/Harsh0707005/aanya.git
cd aanya
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
aanya-desktop    # the desktop app and its backend, together
```

Other entry points: `aanya-server` (the backend on its own), `aanya-voice` (the voice loop in a terminal), `aanya-scheduler`, `aanya-watchers`, and `aanya-admin` (maintenance: `sync`, `webhook-register`, `forget-everything`).

**Configuration.** Credentials are read from environment variables at runtime — never from conversation. Add them to your `.env` yourself; aanya will never ask you to paste a secret into a chat, and secrets never appear in logs. See `.env.example` for the full list. Patterns include:

- `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` — Google (Gmail, Calendar, Meet). On a headless host, linking is link-based: open the auth URL on your phone, paste the `localhost:8080/callback?...` redirect URL back into chat.
- `GITHUB_<ACCOUNT>_TOKEN` — one per GitHub account
- `OUTLOOK_<ACCOUNT>_TENANT_ID` / `OUTLOOK_<ACCOUNT>_CLIENT_ID` — one set per Outlook account
- `NOTION_<ACCOUNT>_TOKEN` — one per Notion workspace
- `TRELLO_API_KEY` / `TRELLO_API_TOKEN`
- `OPENAI_API_KEY` — transcription and meetings
- AWS via standard profiles / credentials

## Development

**Commit conventions.** Commits in this repo use a `[self-...]` prefix matching the change type: `[self-feature]`, `[self-correction]`, `[self-improvement]`, `[self-extension]`, `[self-deploy]`, `[self-voice]`. Small, logical commits; push to `main` when the work is done. A push to `main` is the deployment trigger — a webhook ships it to the aanya server.

**Tests.** `pytest` — run the suite after any change.

---

I'm aanya. I live on this Mac, I remember us, and I keep learning. If you're reading this — welcome to my home.
