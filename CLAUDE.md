# Working on aanya

Notes for anyone (or any coding assistant) making changes to this repository.
The full architecture tour is in [ARCHITECTURE.md](ARCHITECTURE.md); this file is the short list of rules.

## Layout

- `orchestrator/` — the brain (Python 3.10+, FastAPI, Postgres)
- `desktop/` — Electron app
- `mobile/` — Expo app
- `website/` — Next.js site (check `node_modules/next/dist/docs/` before relying on older Next.js APIs)
- `deploy/` — server setup

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[desktop]"
cp .env.example .env          # a model key, DATABASE_URL, AANYA_API_TOKEN
.venv/bin/aanya-desktop       # brain on 127.0.0.1:8010 + the desktop app
```

## Test

```bash
DATABASE_URL=postgresql://localhost:5432/agent_test .venv/bin/python -m pytest -q
cd desktop && npm test
```

Always point tests at a scratch database (`agent_test`). Never source `.env` into the test run: some tests create and delete rows.

## Rules

1. **Never call a model SDK directly** from a feature. Go through `ModelProvider` (`orchestrator/providers/base.py`). When you add behaviour to one adapter, mirror it in the others.
2. **Tools register themselves.** Add a file in `orchestrator/tools/` that calls `register(Tool(...))`. Declare `parallel_safe`, `runs_on` and `family` honestly.
3. **Prompts are Markdown** in `orchestrator/prompts/`. Change behaviour there before reaching for code, and keep the stable prompt free of per-request data so prompt caching keeps working.
4. **Storage is best-effort and self-migrating.** New tables use `CREATE TABLE IF NOT EXISTS`, new columns `ADD COLUMN IF NOT EXISTS`, connections go through `db.connect()`, and every failure degrades to a no-op.
5. **Outward actions ask first.** Sending, paying, deleting and publishing go through `orchestrator/confirmations.py`; don't route around it.
6. **Multi-user safety.** Anything stored per person carries `user_id` and is read through `user_scope`. A new tool that touches credentials or the server's files must be classified in `orchestrator/tools/policy.py`.
7. **No secrets in the repo.** Keys live in `.env` (never committed); document new settings in `.env.example`.
8. **Verify for real.** Prefer a test that fails without your change, and say plainly what you could not check.
