# How aanya works

A tour of the code for contributors. For setup, see the [README](README.md).

## The pieces

```
orchestrator/        the brain (Python)
  core.py            the agent loop: model call -> tool calls -> results -> repeat
  providers/         one adapter per model provider, behind one interface
  tools/             every tool aanya can use; each file registers itself
  prompts/           the system prompt and its add-ons, as plain Markdown
  memory/            facts, people and projects, episodes, lessons, retrieval
  tasks/             background helpers, the scheduler and the supervising manager
  schedules/         timed jobs ("every morning at 8…") with zero-cost prechecks
  watchers/          event-driven monitors (page changes, DOM changes)
  learn/             teach-by-demonstration: recording in, routines and site maps out
  listen/            live transcription of calls and conversations
  server.py          HTTP + WebSocket API the apps talk to
desktop/             Electron app: chat, notch, voice, office view, device tools
mobile/              Expo phone app
website/             Next.js site
deploy/              service files and setup script for a Linux server
```

## The agent loop

`core.run(query)` is the whole assistant in one function:

1. Gather context in parallel: recent turns, relevant memories, saved routines, site maps, the person's profile.
2. Call the configured model with the system prompt, the context and the tool list.
3. If the reply asks for tools, run them (independent calls in one reply run in parallel), append the results, and call the model again.
4. Stop when the model answers without tool calls.

Along the way the loop tracks usage, catches a tool being called the same broken way twice, nudges a run that is looping, compacts old tool output when a long run gets big, and asks a small model every so often whether a long run is still making progress.

## Models: one interface, many providers

The core never imports a vendor SDK. It calls:

```python
class ModelProvider(ABC):
    def complete(self, messages, tools=None, system=None) -> Response: ...
```

Each provider in `orchestrator/providers/` translates that into its own API and back. OpenAI-compatible APIs (DeepSeek, Gemini, Grok) reuse the OpenAI adapter's message conversion. Adding a provider is one new file plus a line in `config.py`.

`config.provider_for_role("judgment" | "utility")` picks the first configured, healthy provider for a role. A provider that refuses a call (out of credit, bad key) is skipped for a while and the run continues on the next one.

The request is laid out most-stable-first (system prompt, then tools, then history, then the new message with its per-request context) so provider prompt caches hit on nearly every call.

## Tools

A tool is a file in `orchestrator/tools/` that calls `register(Tool(name, description, parameters, handler))` when imported. `tools/__init__.py` discovers every such file, so adding a tool never touches a central list. Edited tool files are reloaded on the next turn without a restart.

A tool declares what the core needs to know about it:

- `parallel_safe` — whether two calls can run at once
- `family` — tools that should be offered together (the browser tools, for example)
- `runs_on` — the brain or the person's computer (the device link routes it)
- `aliases` / `repair` — fix a common wrong parameter name instead of failing

`create_tool` lets aanya write a brand-new tool with a coding agent, test it and load it in the same conversation.

## Background helpers and the manager

A request that takes real work is handed to a background helper with `start_task`, so the conversation stays responsive. Helpers are `core.run` calls on worker threads, started when the machine has room for them (CPU and memory are checked live, not capped at a fixed number).

A manager thread watches each group of helpers: when one finishes, fails or goes quiet it reviews their progress and can steer a helper, start the next stage or stop duplicate work. Finished work is reviewed by an independent model before it is reported, and a helper's result is announced in the chat that started it.

## Memory

- **Facts** about people, projects and preferences, linked to **entities** in a graph, each with a source and an optional "check by" date for things that go stale.
- **Episodes**: short narratives of past work ("remember when we fixed…").
- **Lessons**: how a tool was called wrong and how it worked, so a mistake isn't repeated.
- **Routines**: multi-step procedures saved after a big task, run directly when safe or as a guided plan.
- **Site and app maps**: where things are on websites and in apps she has used.
- **Documents**: long research stored as searchable sections.

Retrieval combines meaning (embeddings with pgvector), keywords and the entity graph, then filters to what the request is actually about. A background pass consolidates new exchanges into facts, merges duplicates and archives what nobody uses.

## Schedules and monitors

A scheduled job can carry a **precheck**: one cheap tool call, no model, that runs every tick. The full helper only starts when the precheck's output changed or contains something new, so an hourly inbox check costs nothing on the hours when nothing arrived.

Watchers are push-based instead: a page diff, a DOM observer in the browser, with a daemon that starts a helper the moment something happens.

## The desktop app and the device link

The desktop app is the way in: chat, a notch at the top of the screen for voice, a wake word that runs locally, dictation, screen context, an office view that shows helpers as characters at desks.

It also carries the **device link**, an outbound WebSocket to the brain. Tools marked `runs_on="device"` (shell, files, browser, screen, desktop control) are sent down that link and run on the person's own computer, so the brain can live on a server while the hands stay local.

## Many users on one server

`AANYA_DEPLOYMENT=production` turns on multi-user mode:

- every tool is classified (platform, credentialed, device-only, owner-only), and anything unclassified is owner-only by default;
- credentials live in an encrypted per-user vault;
- each person gets a private workspace, and coding agents run there inside a sandbox;
- usage is metered against a monthly allowance.

Development mode (the default) is single-user and behaves exactly as before.

## Conventions

- **Best-effort storage.** Every database module creates its own tables (`CREATE TABLE IF NOT EXISTS`) and degrades to a no-op when Postgres is down; a storage failure never breaks a conversation.
- **Providers stay symmetric.** A capability added to one adapter is added to the others.
- **Prompts are data.** Behaviour rules live in `orchestrator/prompts/*.md`, not in code.
- **Ask before outward actions.** Sending, paying, deleting and publishing go through the confirmation gate in `tools/registry.py`.
- **Tests with a scratch database.** Run the suite against `agent_test`, never the real database.
