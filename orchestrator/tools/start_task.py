import difflib
import time
import re

from ..tasks import runner
from .base import Tool
from .registry import register

# Two dispatches of the same work must not both run — they'd duplicate effort
# and, for code tasks, edit the same files concurrently. This happened for real:
# Whisper hallucinated a command out of room noise, and the manager (with the
# original request still in recent-turn history) re-dispatched an in-flight
# tool-build as a second task. The transcript filter in chat_api.py addresses
# that cause; this guard is the structural backstop, catching a duplicate
# whatever the reason (garbled audio, the user repeating themselves, the model
# losing track of what it already started).
_DUPLICATE_SIMILARITY = 0.85


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()


def _duplicate_of(request: str, title: str):
    """An active (queued/running) task that is effectively this same work, or
    None. Compares the request text, falling back to the title."""
    req, ttl = _normalize(request), _normalize(title)
    for task in runner.registry().active():
        # A monitor / scheduled run is not the user's work — it must never
        # block a start_task as a "duplicate" of it.
        if task.is_monitor():
            continue
        for new, existing in ((req, _normalize(task.request)), (ttl, _normalize(task.title))):
            if not new or not existing:
                continue
            if difflib.SequenceMatcher(None, new, existing).ratio() >= _DUPLICATE_SIMILARITY:
                return task
    return None


# Signals that a brief is EXTENDED implementation work on a code base. The
# manager is asked to tag these explicitly (kind="code"); this inference is
# the backstop for an untagged brief. It errs towards "general": tagging a
# small job as code pushes a worker to start a coding agent for a document or
# a one-line change, which is slower than the work itself (the complaint that
# motivated the size-based rule), while an untagged big job is still caught by
# core._HandWorkGuard's hand-coding backstop.
_CODE_REQUEST_RE = re.compile(
    r"\b(repo(sitory)?|codebase|monorepo|branch|commit|pull request|\bPR\b|push(ed|ing)? to|"
    r"implement|refactor|fix (the|a|this) (bug|test|failing|crash|error)|write (the|a|unit) tests?|"
    r"add (a|the) (feature|endpoint|route|component|migration|test)|rename|typescript|javascript|python module|"
    r"electron|fastapi|npm (run|test|install)|pytest|eslint|tsc\b)",
    re.I,
)
_CODE_PATH_RE = re.compile(r"(/Users/[^\s'\"]+/(Projects|Work|Code|repos?|src)/|~/(Projects|Work|Code|repos?|src)/)", re.I)
_RESEARCH_ONLY_RE = re.compile(r"\b(summari[sz]e|explain|research|read and report|what does|how does|review and tell)\b", re.I)


def infer_kind(request: str, explicit: str | None = None) -> str:
    """'code' or 'general'. An explicit value wins; otherwise a brief that
    names a repository/project path or uses implementation verbs is a code
    task — unless it is clearly read-only research about code."""
    explicit = (explicit or "").strip().lower()
    if explicit in ("code", "general"):
        return explicit
    text = request or ""
    if _RESEARCH_ONLY_RE.search(text[:300]):
        return "general"
    hits = len(_CODE_REQUEST_RE.findall(text))
    # A project path plus an implementation verb, or two implementation
    # signals: extended code work. A path alone (a document to write into a
    # project folder, a file to inspect) is not.
    if _CODE_PATH_RE.search(text) and hits >= 1:
        return "code"
    if hits >= 2:
        return "code"
    try:
        from .. import projects as _projects
        for proj in _projects.all_projects() or []:
            path = (proj.get("path") or "").rstrip("/")
            if path and path in text and hits >= 1:
                return "code"
    except Exception:
        pass
    return "general"


# One edit to one file is a single edit_file call (seconds); handed to a worker
# it became a script and one to several minutes. The first hand-off of something
# that looks like that is returned with a pointer; asking again goes through, so
# nothing that truly needs a worker is ever stuck.
_PLAIN_EDIT = re.compile(
    r"^(?:please |can you |just )?(?:(?:remove|change|replace|swap|put|set|add|make|give|crop|resize|rotate|flip|compress|shrink|convert|trim|cut|mute|merge|combine|join|split|sign|watermark|caption|blur|redact|"
    r"composite|place|square|enlarge|move|delete|extract|turn|overlay|brighten|sharpen|apply)\b.{0,90})"
    r"\b(?:background|photo|image|picture|png|jpe?g|pdf|video|clip|reel|audio|song|slide|deck|docx?|word file|spreadsheet|xlsx|excel|sheet|logo|dp|cutout|gif|text|title|page|signature|portrait)s?\b", re.I | re.S)
_NOT_PLAIN = re.compile(r"\b(build|create|design|research|website|web page|deploy|animate|animation|script|email|mail|send to|upload|download|every|all the|multiple|batch|folder|code|app|repo|find|look up|generate|rebuild|redesign|translate|summar)\w*\b", re.I)
_bounced: dict[str, float] = {}


_FLIGHT = re.compile(r"\b(?:[A-Z]{2}|[A-Z]\d|\d[A-Z])[ -]?\d{2,4}\b")
_FLIGHT_ASK = re.compile(r"\b(land|landed|landing|arriv\w+|depart\w*|status|track\w*|delay\w*|on time|position|where)\b", re.I)


def _instant_flight(title: str) -> str | None:
    """A "has it landed yet" errand is one everyday call, answered in this turn."""
    if not (_FLIGHT.search(title) and _FLIGHT_ASK.search(title)):
        return None
    return _once(title, "error: not started. Look the flight up yourself now: everyday(action='flight_status', symbol='<the flight number>') gives live status, times, gates and whether it has "
                        "landed in a second or two. Only if that has no record of it, call start_task again.")


def _once(title: str, message: str) -> str | None:
    from .. import user_scope

    now = time.time()
    for key in [k for k, t in _bounced.items() if now - t > 600]:
        _bounced.pop(key, None)
    who, what = str(user_scope.effective_user_id()), _normalize(title)[:60]
    if any(k.split("|", 1)[0] == who and difflib.SequenceMatcher(None, what, k.split("|", 1)[1]).ratio() > 0.6 for k in _bounced):
        return None                      # asked a second time: it has been considered
    _bounced[f"{who}|{what}"] = now
    return message


def _instant_edit(title: str, request: str) -> str | None:
    """Why this should be an edit_file call instead, or None."""
    from .registry import registered_names

    if not _PLAIN_EDIT.search(title) or _NOT_PLAIN.search(title) or "edit_file" not in registered_names():
        return None
    return _once(title, "error: not started. This looks like an edit edit_file does itself in seconds (remove_background keeps every pixel of the people; crop, text, "
            "merge, trim, convert, replace_text...). Call edit_file now with the person's file and all the steps. Only if it truly can't do this, call start_task again.")


def _start_task(title: str, request: str, replace_running: bool = False, kind: str | None = None) -> str:
    title = (title or "").strip()
    request = (request or "").strip()
    if not request:
        return "error: 'request' (the instruction to carry out) is required"
    if not title:
        title = request[:60]
    try:  # the title is shown on the task's card and read out when it finishes
        from ..humanise import auto as _humanise_auto

        title = _humanise_auto.polish_short(title)
    except Exception:
        pass
    kind = infer_kind(request, kind)

    # Production: a user past today's allowance cannot start new background
    # work (a worker already running is never killed — see quota.py).
    from .. import quota

    try:
        quota.check()
    except quota.QuotaExceeded as exc:
        return f"refused: {exc.message} Nothing was started."

    existing = _duplicate_of(request, title)
    replaced = ""
    if existing is not None:
        if not replace_running:
            return (
                f"refused: this is already running as task {existing.id} "
                f"(\"{existing.title}\", status {existing.status.value}) — not starting a "
                "duplicate. Do NOT dispatch this work again. If the user asked about it, "
                "tell them it's still in progress. If the user explicitly asked to retry / "
                "restart / run it again, call start_task again with replace_running=true, "
                f"which cancels {existing.id} first."
            )
        # The user asked for a fresh run: stop the old one (cooperatively — it
        # halts at its next step) and go ahead. Without this, an explicit
        # "try again" was refused as a duplicate for as long as the stale task
        # sat in the registry, and the only way out was restarting aanya.
        existing.cancel_event.set()
        replaced = f" Cancelled the earlier task {existing.id} first, as requested."

    if existing is None:
        instant = _instant_flight(title) or _instant_edit(title, request)
        if instant:
            return instant

    from .. import conversations as conv_store

    task = runner.dispatch(
        title=title,
        request=request,
        voice=True,
        conversation_id=conv_store.current_id(),
        kind=kind,
    )
    return (
        f"Started background task {task.id}: \"{task.title}\".{replaced} It is running now "
        "in the background. Tell the user briefly that you've started it; do NOT report a "
        "result yet — you'll be notified when it finishes."
    )


register(
    Tool(
        name="start_task",
        description=(
            "Run a request as a background task so you (the manager) stay free to keep "
            "talking to the user. Use this for anything that isn't near-instant: integration "
            "work (email/calendar/Trello/etc.), cursor_agent/claude_code coding tasks, "
            "reconnaissance, or any multi-step tool work. Returns immediately with a task id; "
            "the work runs in the background and you're notified when it's done. Do NOT wait "
            "for it or claim a result — starting is not finishing. When a request has "
            "independent parts, call start_task once per part in the same turn so they run "
            "in parallel, each brief scoped to its own part."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short human label naming the actual work, for status and spoken announcements (e.g. 'check Google emails on primary', 'reschedule the Trello card').",
                },
                "request": {
                    "type": "string",
                    "description": "The full, complete instruction the background worker should carry out — everything it needs to do the task without you.",
                },
                "kind": {
                    "type": "string",
                    "enum": ["general", "code"],
                    "description": (
                        "What kind of work this is. 'code' = EXTENDED implementation work in a "
                        "repository/project that a coding agent should carry (a feature, a multi-file "
                        "fix, a refactor, a build from scratch, tests, commits/pushes): the worker then "
                        "delegates the implementation to cursor_agent/claude_code in one call and uses "
                        "shell/read calls to verify. 'general' = everything else, including small "
                        "technical work the worker does directly (a document, a one-file tweak, one "
                        "script, a command, research about code). If omitted it is inferred from the brief."
                    ),
                },
                "replace_running": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY when the user explicitly asked to retry / restart / "
                        "run this again and start_task refused it as a duplicate of a task "
                        "that is still active: the earlier task is cancelled first, then "
                        "this one starts. Never set it on your own initiative."
                    ),
                },
            },
            "required": ["title", "request"],
        },
        handler=_start_task,
    )
)
