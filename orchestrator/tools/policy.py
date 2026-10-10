"""Who may run which tool, per deployment mode.

In `dev` (the owner's own Mac, today's behaviour) this module allows
everything and changes nothing.

In `production` the server is SHARED. Most tools are fine for any signed-in
user, but a few act on the SERVER ITSELF — its filesystem, its processes, its
code — and would let one user read another's (or the platform's) secrets or
modify the running service. A shell tool is the obvious one, but so is
`read_file` (`/opt/aanya/.env` holds every API key) and `cursor_agent` (a
coding agent with --force in the server's repo). So in production every tool
belongs to exactly one class:

  PLATFORM      runs on the server for any user; touches only that user's own
                scoped data or public services (memory, schedules, tasks,
                search, notes, workflows, run_workflow's steps — each of
                which is policy-checked again when it runs).
  CREDENTIALED  an integration that acts with the USER'S OWN account. Safe on
                a shared server only because credentials.py isolates the
                process environment and token files per user (a non-owner can
                never see the owner's secrets; with nothing connected the
                tool just reports "not configured"). Interactive `login`
                actions that open a browser or a callback port ON the server
                are refused for non-owners — they connect from the desktop's
                Connectors tab (paste-back flow) instead.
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
    # memory + notes
    "remember", "search_memory", "update_memory", "forget", "site_note", "app_note", "query_actions",
    # read-only shared know-how (orchestrator/global_memory), the same for everyone
    "global_knowledge",
    # learn mode: drives the caller's OWN Mac over their device link; sessions are user-scoped
    "learn_mode",
    # tasks, schedules, workflows (steps are re-checked individually)
    "start_task", "list_tasks", "task_status", "cancel_task", "resume_task", "send_thought",
    "task_note", "task_progress",
    "schedule_task", "list_schedules", "cancel_schedule", "update_schedule",
    "save_workflow", "list_workflows", "forget_workflow", "run_workflow",
    # public-service lookups
    "web_search", "wikipedia_revision", "currency_converter", "base64_codec",
    # model-side helpers
    "consult", "get_tool_schema",
    # polls a check command — for non-owners each poll is routed to THEIR device
    "wait_for",
}
_CREDENTIALED = {
    "aws_integration", "github_integration", "godaddy_dns", "google_integration",
    "notion_integration", "outlook_integration", "render_integration", "trello_integration",
    # Composio: every call runs as the caller's own Composio user (composio_link)
    "composio_search_tools", "composio_get_tool_schemas", "composio_manage_connections",
    "composio_multi_execute_tool", "composio_remote_bash_tool", "composio_remote_workbench",
}
# Device-class tools are discovered from Tool.runs_on ("device" / "either"),
# not listed here, so a new Mac tool needs no edit in this file.
_OWNER_ONLY = {
    # the server's own filesystem / processes / code
    "read_file", "send_file", "word_count_file", "audio_transcribe", "meetings",
    "create_tool", "cursor_agent", "claude_code", "manage_projects", "manage_watchers",
    # unmetered platform spend / heavy compute
    "image_harvester", "instagram_profiles", "captcha_solve", "whatsapp_tone_analysis",
    # per-user credential isolation cannot cover these (verified in the vault audit):
    # zerodha keeps a process-global webhook server/config; entity_research uses the
    # owner's cloud storage settings; device_remote falls back to the master token.
    "zerodha_integration", "entity_research", "device_remote",
}

# Actions that open a browser or a callback PORT on the server host: fine for
# the owner (it IS their machine), never for a shared-server user.
_SERVER_SIDE_LOGIN = {"login"}
_LOGIN_TOOLS = {
    "google_integration", "outlook_integration", "notion_integration",
    "zerodha_integration",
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
    if cls == CREDENTIALED and name in _LOGIN_TOOLS:
        action = str((arguments or {}).get("action") or "").strip().lower()
        if action in _SERVER_SIDE_LOGIN:
            return (
                f"error: `{name}` sign-in cannot be started from chat on a shared server (it would "
                "open a browser on the server). Tell the user to open the Connectors tab in the aanya "
                "desktop app and connect the account there. Nothing was run."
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
