"""Who may run which tool, per deployment mode.

In `dev` (the owner's own Mac, today's behaviour) this module allows
everything and changes nothing.

In `production` the server is SHARED. Most tools are fine for any signed-in
user, but a few act on the SERVER ITSELF — its filesystem, its processes, its
code — and would let one user read another's (or the platform's) secrets or
modify the running service. A shell tool is the obvious one; so would be an
unconfined `read_file` (`/opt/aanya/.env` holds every API key). The coding
agents (`cursor_agent`/`claude_code`) and the file tools (`read_file`,
`send_file`, `make_file`) ARE allowed for every user, because they are
confined: each person has a workspace folder of their own on the server
(user_workspace.py), the file tools refuse any path outside it, and the
agents run in a sandbox that can see nothing else (agent_sandbox.py). So in
production every tool belongs to exactly one class:

  PLATFORM      runs on the server for any user; touches only that user's own
                scoped data or public services (memory, schedules, tasks,
                search, notes, workflows, run_workflow's steps — each of
                which is policy-checked again when it runs).
  CREDENTIALED  an integration that acts with the USER'S OWN account. Safe on
                a shared server only because credentials.py isolates the
                process environment and token files per user (a non-owner can
                never see the owner's secrets; with nothing connected the
                tool just reports "not configured"). Apps connect through
                Composio links the user opens in their own browser.
  DEVICE        runs on the user's own Mac via the device link. Already
                routed by device_routing; `either` tools (run_shell,
                terminal) must NEVER fall back to the server for a non-owner.
  OWNER_ONLY    acts on the server itself, or spends platform money with no
                meter, or manages server daemons. Refused (and hidden from the
                model) for everyone but the owner.

DEFAULT-DENY: a tool that is not listed here — including any tool created at
runtime by create_tool — is OWNER_ONLY in production. A new tool must be
classified deliberately before other users can run it.

The owner is `user_scope.is_owner()`, not "an admin": an admin of the product
is not an operator of the host.
"""

from __future__ import annotations

from .. import deployment, user_scope

PLATFORM = "platform"
CREDENTIALED = "credentialed"
DEVICE = "device"
OWNER_ONLY = "owner_only"

# ---- the classification table ---------------------------------------------
_PLATFORM = {
    "notify_user", "everyday",
    # memory + notes
    "remember", "search_memory", "update_memory", "forget", "site_note", "app_note", "query_actions",
    # a WhatsApp user saving their own name/email during onboarding
    "whatsapp_contact",
    # files: confined to the caller's own workspace folder for a non-owner
    # (user_workspace.confine inside each handler), attached via the per-user
    # outbound store
    "make_file", "read_file", "send_file",
    # pictures: own folder, metered, capped per person per day (tools/make_image.py)
    "make_image",
    # direct edits: files resolved inside the caller's folder, the work runs in their sandbox
    "edit_file",
    # the coding agents: run on the server, in the caller's workspace, sandboxed
    "cursor_agent", "claude_code",
    # a shell inside the caller's own server workspace, in the agents' sandbox
    "workspace_shell",
    # bring a file over from / write a file onto the person's own computer
    "fetch_from_device", "save_to_device",
    # the person's own servers: rows, notes and secrets are per user; SSH goes
    # out from this server and may not target it or its private network
    # (machines.host_refusal)
    "machines", "remote_shell",
    # read-only shared know-how (orchestrator/global_memory), the same for everyone
    "global_knowledge",
    # the caller's own list of what aanya keeps an eye out for (orchestrator/initiative.py)
    "interests",
    # learn mode: drives the caller's OWN Mac over their device link; sessions are user-scoped
    "learn_mode",
    # listening: records on the caller's OWN computer over their device link; conversations are user-scoped
    "listen",
    # bring memory over from another assistant: files confined to the caller's workspace, rows user-scoped
    "import_memory",
    # tasks, schedules, workflows (steps are re-checked individually)
    "start_task", "list_tasks", "task_status", "cancel_task", "resume_task", "send_thought",
    "task_note", "task_progress",
    # talking to the person mid-work (share_with_user attaches files only for
    # the owner — it reads server paths; see tools/ask_user.py)
    "ask_user", "share_with_user",
    "schedule_task", "list_schedules", "cancel_schedule", "update_schedule",
    "save_workflow", "list_workflows", "forget_workflow", "run_workflow",
    # public-service lookups
    "web_search", "lookup", "wikipedia_revision", "currency_converter", "base64_codec", "humanise",
    # model-side helpers
    "consult", "get_tool_schema",
    # polls a check command — for non-owners each poll is routed to THEIR device
    "wait_for",
}
_CREDENTIALED = {
    "aws_integration", "godaddy_dns",
    # Composio: every call runs as the caller's own Composio user (composio_link)
    "composio_search_tools", "composio_get_tool_schemas", "composio_manage_connections",
    "composio_multi_execute_tool", "composio_remote_bash_tool", "composio_remote_workbench",
    "app_accounts",
    # the person's own GitHub: token in their vault slot, git runs outside the sandbox (tools/git_repo.py)
    "git_repo",
}
# Device-class tools are discovered from Tool.runs_on ("device" / "either"),
# not listed here, so a new Mac tool needs no edit in this file.
_OWNER_ONLY = {
    # the server's own filesystem / processes / code (read_file / send_file /
    # the coding agents are PLATFORM: confined per user, see above)
    "word_count_file", "audio_transcribe", "meetings",
    "create_tool", "manage_projects", "manage_watchers",
    # unmetered platform spend / heavy compute
    "image_harvester", "instagram_profiles", "captcha_solve", "whatsapp_tone_analysis",
    # per-user credential isolation cannot cover these (verified in the vault audit):
    # zerodha keeps a process-global webhook server/config; entity_research uses the
    # owner's cloud storage settings; device_remote falls back to the master token.
    "zerodha_integration", "entity_research", "device_remote",
}

def classify(tool) -> str:
    name = getattr(tool, "name", "")
    runs_on = (getattr(tool, "runs_on", None) or "server").strip().lower()
    if runs_on in ("device", "either"):
        return DEVICE
    if name in _OWNER_ONLY:
        return OWNER_ONLY
    if name in _CREDENTIALED:
        return CREDENTIALED
    if name in _PLATFORM:
        return PLATFORM
    return OWNER_ONLY  # default-deny


def _is_owner() -> bool:
    try:
        return user_scope.is_owner(user_scope.effective_user_id())
    except Exception:
        return False


def enforced() -> bool:
    """Policy only bites in production, and never against the owner."""
    return deployment.is_production() and not _is_owner()


def refusal(tool, arguments: dict | None = None) -> str | None:
    """A refusal message when this call is not allowed for the current user in
    this mode; None when it may proceed. Called by the registry before any
    routing, so a refused call never reaches a handler."""
    if not enforced():
        return None
    name = getattr(tool, "name", "?")
    cls = classify(tool)
    if cls == OWNER_ONLY:
        return (
            f"error: `{name}` is not available on this shared aanya server — it acts on the "
            "server itself, so only the server's owner can run it. Nothing was run. "
            "Do not try to achieve the same thing another way on the server; if this is a task on "
            "the user's own computer, use their device (run_shell / terminal) instead."
        )
    return None


def must_not_fall_back_to_server(tool) -> bool:
    """True for a Mac-purposed tool in production for a non-owner: if no device
    can carry it, refuse — never run it on the shared server."""
    return enforced() and classify(tool) == DEVICE


def hidden_tools(tools) -> set[str]:
    """Names to leave out of the model's tool list for the current user (so
    the model is not even offered tools it cannot use — fewer tokens, fewer
    wasted calls). Empty in dev and for the owner."""
    if not enforced():
        return set()
    return {t.name for t in tools if classify(t) == OWNER_ONLY}


def describe_all(tools) -> dict[str, str]:
    """{tool_name: class} for every registered tool — used by tests and the
    admin overview to show what a new tool defaulted to."""
    return {t.name: classify(t) for t in tools}
