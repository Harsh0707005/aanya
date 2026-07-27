"""manage_projects — the registry behind multi-project awareness.

Registered projects appear as a "Known projects" list in every run's prompt, so
"make this change in <project> and push it" resolves straight to the right
workspace for cursor_agent/claude_code. This tool is how entries get added,
listed, corrected, and removed."""

from .. import projects
from .base import Tool
from .registry import register


def _manage_projects(action: str = "", name: str = "", path: str = "",
                     aliases=None, default_branch: str = "", notes: str = "") -> str:
    action = (action or "").strip().lower()

    if action == "list":
        rows = projects.all_projects()
        if not rows:
            return "No projects registered yet."
        return "Registered projects:\n" + projects.prompt_block()

    if action == "add":
        if not name or not path:
            return "error: 'add' needs both name and path."
        alias_list = aliases if isinstance(aliases, list) else ([aliases] if aliases else [])
        pid, err = projects.add(name, path, [str(a) for a in alias_list],
                                default_branch or None, notes or None)
        if err:
            return err
        return f"Registered project '{name}' -> {path}. It's now known in every future request."

    if action == "remove":
        if not name:
            return "error: 'remove' needs the project name."
        if projects.remove(name):
            return f"Removed project '{name}' from the registry."
        return f"error: no registered project named '{name}'."

    return "error: action must be one of: add, list, remove."


register(Tool(
    name="manage_projects",
    description=(
        "Manage the registry of the user's code projects (name -> folder path, plus aliases, "
        "default branch, notes). Registered projects appear in your 'Known projects' context, so "
        "any future request naming a project resolves to its workspace instantly. Use action='add' "
        "to register a project the first time you locate it on disk (include spoken-variant aliases "
        "so voice references match, e.g. a repo 'fleetline' with alias 'fleet line'), "
        "action='list' to show what's registered, action='remove' to drop one. Re-adding an "
        "existing name updates it (e.g. the path moved or the default branch changed)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "list", "remove"],
                       "description": "What to do."},
            "name": {"type": "string",
                     "description": "Project name (add/remove). Use the name the user calls it."},
            "path": {"type": "string",
                     "description": "Absolute path to the project's root folder (add). Must exist."},
            "aliases": {"type": "array", "items": {"type": "string"},
                        "description": "Other ways the user refers to it, incl. likely voice-transcription variants (add)."},
            "default_branch": {"type": "string",
                               "description": "The branch pushes/PRs target by default, e.g. 'main' (add, optional)."},
            "notes": {"type": "string",
                      "description": "Anything future work should know — stack, run/test commands, deploy notes (add, optional)."},
        },
        "required": ["action"],
    },
    handler=_manage_projects,
))
