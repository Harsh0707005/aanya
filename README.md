<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/generated/mark-on-dark.png">
    <img src="brand/generated/mark-on-light.png" width="110" alt="aanya">
  </picture>
</p>

<h1 align="center">aanya</h1>

<p align="center">
  <b>The assistant that actually runs things.</b><br>
  Talk to her. Point at your screen. Show her a task once.<br>
  She does the work in your apps, keeps going after you walk away, and remembers.
</p>

<p align="center">
  <a href="https://github.com/Harsh0707005/aanya/releases/latest">Download</a> ·
  <a href="#run-it-from-source">Run from source</a> ·
  <a href="ARCHITECTURE.md">How it works</a>
</p>

<p align="center">
  <img src="docs/media/helpers.gif" width="820" alt="aanya splitting a request between three helpers that work in parallel">
</p>

---

## What she does

Most assistants answer. aanya **does the job**, on your computer, in the apps you already use.

| | |
|---|---|
| **Voice, everywhere** | Say "aanya" from any app. A small notch at the top of the screen shows she's listening, working or talking. Talk over her to change course. |
| **Point and ask** | "What does this mean?" about whatever is on your screen: a contract clause, a chart, an error. |
| **Works while you're away** | Long jobs go to background helpers that run in parallel, each on its own part. A manager checks on them, steers them and reports back. |
| **Monitors** | "Tell me the moment the visa slots open." She watches pages, inboxes and feeds, and only wakes up when something actually changed. |
| **Teach her once** | Record yourself doing a task and narrate it. She learns where things are and the steps, and does it herself next time. |
| **1,000+ apps** | Gmail, Slack, Notion, Linear, GitHub, Calendar, Sheets and more, connected with one click each. Several accounts per app. |
| **Your computer and your browser** | She runs commands, reads and edits files, drives her own browser and, when needed, your desktop. |
| **Code and servers** | Bigger coding jobs are handed to a coding agent (Cursor or Claude Code) in a sandbox. Server work goes through one persistent shell, not a hundred one-off commands. |
| **Meetings and conversations** | She can listen to a call on any app, transcribe it live and write the notes afterwards. |
| **Memory you can see and fix** | She remembers people, projects and how you like things done, and you can read, edit or delete every fact in the Memory screen. |

<table>
  <tr>
    <td width="50%"><img src="docs/media/point-and-ask.gif" alt="Point at a PDF and ask what it means"><br><sub><b>Point and ask.</b> "aanya, what does this mean?"</sub></td>
    <td width="50%"><img src="docs/media/teach.gif" alt="Teaching aanya a task by showing it once"><br><sub><b>Teach her once.</b> Show the steps, she repeats them.</sub></td>
  </tr>
</table>

## Safe by design

An assistant that can act on your behalf needs brakes. aanya has them built in, not bolted on:

- **She asks first** before anything that sends, pays, deletes or publishes, unless your request already asked for exactly that.
- **Coding agents run in a sandbox**, with a memory cap and no access to secrets or other people's files.
- **Every account is separate.** On a shared server each person's data, files, connected apps and background work are isolated.
- **A plain activity log** shows what she did, in words, not tool names.
- **Secrets stay out of the conversation.** She never asks you to paste a password or key; app sign-ins happen on the app's own page.

## Model-agnostic

aanya is not tied to one AI company. The core talks to a small provider interface, and each model is a thin adapter:

**DeepSeek · OpenAI · Anthropic · Google Gemini · xAI Grok**

Pick one in `.env`, switch per request ("ask gemini for this"), or let her choose by role: a capable model for judgment, a cheap one for small internal steps. With prompt caching, everyday use costs cents.

## Download

Grab the latest build from **[Releases](https://github.com/Harsh0707005/aanya/releases/latest)**:

| Platform | File |
|---|---|
| **macOS** (Apple silicon, macOS 13+) | `aanya-desktop-<version>-arm64.dmg` |
| **Windows** (10 and 11, x64) | `aanya-desktop-<version>-x64-setup.exe` |
| **Linux** (x86_64, any distro) | `aanya-desktop-<version>-x86_64.AppImage` |
| **Android** | `aanya-<version>.apk` |

Each release lists a SHA-256 checksum for every file. The desktop app updates itself when a new version is out.

The desktop app connects to a brain server. To run your own, see [Run it from source](#run-it-from-source).

> **First launch on macOS:** the app is signed but not notarized yet, so macOS may refuse to open it the first time. Open **System Settings → Privacy & Security**, scroll down and click **Open Anyway**. You only need to do this once.

## Platforms

| | |
|---|---|
| **Desktop app** | macOS (Apple silicon), Windows, Linux (AppImage) |
| **Phone** | Android (iPhone planned) |
| **Brain** | Python server you run on your own machine or a small cloud box |

## Run it from source

**You need:** Python 3.10+, Node 20+, PostgreSQL (with the `pgvector` extension for faster memory search), and an API key for at least one model provider.

```bash
git clone https://github.com/Harsh0707005/aanya.git
cd aanya

# 1. the brain
python3 -m venv .venv
.venv/bin/pip install -e ".[desktop]"
createdb agent
cp .env.example .env        # add a model key, DATABASE_URL and AANYA_API_TOKEN

# 2. the desktop app
cd desktop && npm install && cd ..

# 3. start both with one command
.venv/bin/aanya-desktop
```

`aanya-desktop` starts the brain on `127.0.0.1:8010` and opens the app. Closing the window stops both.

Other entry points:

| Command | What it is |
|---|---|
| `aanya-server` | The brain on its own (for a server) |
| `aanya-reload aanya-server` | Same, restarting when code or `.env` changes (development) |
| `aanya-scheduler` | Fires scheduled jobs when nothing else is running |
| `aanya-watchers` | The monitor daemon |
| `aanya-eval` | Outcome evals: real requests, graded on whether the job got done |

Every setting is documented in [`.env.example`](.env.example).

## How it's built

```mermaid
flowchart LR
  subgraph Computer["Your computer"]
    App["Desktop app<br/>chat · notch · voice"]
    Tools["Device tools<br/>shell · files · browser · screen"]
  end
  subgraph Brain["Brain (Python)"]
    Core["Agent loop"]
    Mgr["Manager + helpers"]
    Mem["Memory"]
    Mon["Schedules & monitors"]
  end
  Models["Model providers"]
  Apps["1,000+ connected apps"]

  App <--> Core
  Core --> Mgr
  Core <--> Mem
  Mon --> Mgr
  Core <--> Models
  Core --> Apps
  Core -- device link --> Tools
```

- **`orchestrator/`** the brain: agent loop, tools, memory, background helpers, schedules, monitors, the HTTP/WebSocket server
- **`desktop/`** the Electron app: chat, notch, voice, office view, device tools
- **`mobile/`** the Expo phone app
- **`website/`** the Next.js site
- **`deploy/`** scripts and service files for running the brain on a Linux server

The full tour is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Tests

```bash
DATABASE_URL=postgresql://localhost:5432/agent_test .venv/bin/python -m pytest -q
cd desktop && npm test
```

## Contributing

Issues and pull requests are welcome. Start with [ARCHITECTURE.md](ARCHITECTURE.md), keep changes focused, and add a test for what you change. Please report security problems privately (see [SECURITY.md](SECURITY.md)) rather than in a public issue.

## License

[GNU Affero General Public License v3.0](LICENSE). You can use, study, change and share aanya. If you run a modified version as a service for others, you must publish your changes under the same license.
