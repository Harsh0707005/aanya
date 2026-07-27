"""manage_projects — the registry behind multi-project awareness.

Registered projects appear as a "Known projects" list in every run's prompt, so
"make this change in <project> and push it" resolves straight to the right
workspace for cursor_agent/claude_code. This tool is how entries get added,
listed, corrected, and removed."""

from .. import projects
from .base import Tool
from .registry import register


def _manage_projects(action: str = "", name: str = "", path: str = "",
                     aliases=None, default_branch: str = "", notes: str = "",
                     hint_dir: str = "") -> str:
    action = (action or "").strip().lower()

    if action == "list":
        rows = projects.all_projects()
        if not rows:
            return "No projects registered yet."
        return "Registered projects:\n" + projects.prompt_block()

    if action == "find":
        if not name:
            return "error: 'find' needs the project name to search for."
        cands = projects.find_on_disk(name, hint_dir=hint_dir or None)
        if not cands:
            where = f" under {hint_dir}" if hint_dir else " in the usual project locations"
            return (f"No directory matching '{name}'{where}. Try a different hint_dir, "
                    "or ask the user where the project lives.")
        lines = [f"Candidates for '{name}' (best match first):"]
        for c in cands:
            lines.append(f"- {c['path']}  (name: {c['name']}, match {c['score']})")
        lines.append("\nRegister the right one with action='add' (path = its full path).")
        return "\n".join(lines)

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

    return "error: action must be one of: add, find, list, remove."


register(Tool(
    name="manage_projects",
    description=(
        "Manage the registry of the user's code projects (name -> folder path, plus aliases, "
        "default branch, notes). Registered projects appear in your 'Known projects' context, so "
        "any future request naming a project resolves to its workspace instantly. "
        "action='find' LOCATES a project on disk by name — use this instead of hand-writing "
        "ls/find/mdfind: it's a deterministic fuzzy search that is case-insensitive and tolerant "
        "of spelling drift (a spoken 'cadsync' finds a folder actually named 'Cadsynq'), and takes "
        "an optional rough hint_dir (even mis-cased, e.g. 'desktop/work') to scope the search; it "
        "returns ranked candidate paths. action='add' registers a project (use the full path from a "
        "find result); include spoken-variant aliases so voice references match, e.g. a repo "
        "'fleetline' with alias 'fleet line'. action='list' shows what's registered; "
        "action='remove' drops one. Re-adding an existing name updates it (path moved, branch "
        "changed). Typical first-time flow: find -> add."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "find", "list", "remove"],
                       "description": "What to do."},
            "name": {"type": "string",
                     "description": "Project name (add/find/remove). Use the name the user calls it; find tolerates mis-spelling/casing."},
            "path": {"type": "string",
                     "description": "Absolute path to the project's root folder (add). Must exist — use a path returned by find."},
            "hint_dir": {"type": "string",
                         "description": "Optional rough directory to scope a find, even mis-cased (e.g. 'desktop/work'). Omit to search the usual project locations."},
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
