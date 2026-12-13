"""ask_user and share_with_user — aanya talking to the person mid-work.

ask_user puts a question card in the chat (options as buttons, a box to type
your own answer). A background worker waits for the answer; the foreground
reply shows the card and ends its turn, and the answer arrives as the
person's next message. See orchestrator/user_input.py.

share_with_user posts a short update into the chat while she is still
working, optionally with images/videos/files, so the person sees progress
(a first draft, a screenshot, a found result) without waiting for the end.
"""

from __future__ import annotations

from .. import user_input
from ..memory import scratchpad
from .base import Tool
from .registry import register

_WORKER_PREFIXES = ("task:", "schedule:", "watcher:", "initiative:")


def _context() -> tuple[str | None, str | None, str | None]:
    """(source, task_id, conversation_id) of the run calling the tool."""
    source = scratchpad._current_key.get()
    task_id = None
    if source and source.startswith("task:"):
        task_id = source.split(":", 2)[1] or None
    conversation_id = None
    try:
        from .. import conversations

        conversation_id = conversations.current_id()
    except Exception:
        pass
    if task_id and not conversation_id:
        try:
            from ..tasks.runner import _registry

            t = _registry.get(task_id)
            conversation_id = getattr(t, "conversation_id", None)
        except Exception:
            pass
    return source, task_id, conversation_id


def _set_waiting(task_id: str | None, text: str | None) -> None:
    if not task_id:
        return
    try:
        from ..tasks.runner import _registry

        t = _registry.get(task_id)
        if t is not None:
            t.waiting_input = text
            if text:
                _registry.add_activity(task_id, f"note: Waiting for your answer: {text}")
    except Exception:
        pass


def _polished(question, header, details, options):
    """The card's words get the same cleanup as a reply."""
    try:
        from ..humanise import auto as _humanise_auto

        p = _humanise_auto.polish_short
        if isinstance(options, list):
            options = [
                {**o, **{k: p(o[k]) for k in ("label", "description") if isinstance(o.get(k), str)}}
                if isinstance(o, dict) else p(o)
                for o in options
            ]
        return p(question), p(header), p(details), options
    except Exception:
        return question, header, details, options


def _ask_user(question: str = "", options=None, kind: str = "choice", header: str = "",
              multi_select: bool = False, allow_other: bool = True, details: str = "",
              cancel_event=None, app: dict | None = None, grant: str | None = None,
              secret: dict | None = None) -> str:
    # `app` / `grant` / `secret` are set by aanya's own code (agent_permissions,
    # tools/machines.py), never by the model: the tool's schema doesn't offer them.
    question, header, details, options = _polished(question, header, details, options)
    try:
        payload = user_input.normalize(question, options, kind=kind, header=header,
                                       multi_select=multi_select, allow_other=allow_other,
                                       details=details, app=app, grant=grant, secret=secret)
    except ValueError as exc:
        return f"error: {exc}"
    source, task_id, conversation_id = _context()
    worker = bool(source and source.startswith(_WORKER_PREFIXES))
    if not grant and not secret:
        # Don't ask what they've already answered.
        # One question at a time: never a second card while one is still waiting.
        # (Approvals guard an action and are always asked.)
        waiting = payload["kind"] != "approval" and [
            r for r in user_input.pending(conversation_id)
            if r.get("kind") != "approval" and r.get("conversation_id") == conversation_id
            and (not task_id or r.get("task_id") == task_id)]
        if waiting:
            return ("Not asked: a question is already waiting for their answer here. Don't stack "
                    "another; decide the rest yourself with sensible defaults, or wait for that answer.")
        # Is it needed at all, given what she already knows?
        # A worker that asks then waits for a person, often far longer than this
        # check, so give the check room before it lets the question through.
        ask, instead = user_input.needs_person(payload, conversation_id,
                                               timeout_s=30.0 if worker else 8.0)
        if not ask:
            return (f"Not asked — you don't need to: go with {instead}. Carry on, and mention the "
                    "choice in a few words so they can correct you.")
    row = user_input.create(payload, conversation_id=conversation_id, task_id=task_id,
                            source=source, waiting=worker)
    if not worker:
        return (
            "Shown to the person as a card with those options and a box for their own answer. "
            "End your turn now with at most one short sentence (don't repeat the question or "
            "list the options again). Their answer arrives as their next message."
        )

    # A worker waits. While it waits it isn't working, so it must not hold off
    # a code reload or look stalled to the supervisor.
    from .. import busy_marker

    _set_waiting(task_id, payload["question"])
    # Step out of "busy" only if this run is counted as busy, so stepping back
    # in can never leave a count behind.
    import os as _os

    stepped_out = busy_marker.read(_os.getpid()) > 0
    if stepped_out:
        busy_marker.leave()
    try:
        got = user_input.wait(row, cancel_event=cancel_event)
    finally:
        if stepped_out:
            busy_marker.enter()
        _set_waiting(task_id, None)
    if cancel_event is not None and cancel_event.is_set():
        return "(cancelled)"
    if got is not None and secret:
        return "The person entered it; it is saved securely. Carry on."
    if got is None:
        return (
            "No answer came back (the person closed the question or didn't reply in time). "
            "Carry on with the most sensible choice and say plainly which one you made and why, "
            "or stop here if nothing sensible can be done without them."
        )
    return f"The person answered: {got['words']}"


def _share_with_user(message: str = "", files=None) -> str:
    message = (message or "").strip()
    try:
        from ..humanise import auto as _humanise_auto

        message = _humanise_auto.polish_short(message)
    except Exception:
        pass
    paths = [str(f).strip() for f in (files or []) if str(f).strip()]
    dropped_for_policy = False
    if paths:
        try:
            from . import policy

            if policy.enforced():  # shared server, not the owner: no server paths
                paths, dropped_for_policy = [], True
        except Exception:
            pass
    if not message and not paths:
        return "error: give a message, files, or both."
    from .. import outbound_files

    attachments, problems = [], []
    key = outbound_files._current_key.get()
    for p in paths[:8]:
        try:
            meta = outbound_files.save_outbound(p)
        except Exception as exc:
            problems.append(str(exc))
            continue
        attachments.append(meta)
        # Shown now, mid-work — don't attach the same file again at the end.
        if key is not None:
            lst = outbound_files._FILES.get(key) or []
            outbound_files._FILES[key] = [m for m in lst if m.get("id") != meta["id"]]
    source, task_id, conversation_id = _context()
    text = "note: " + (message or "Here's what I have so far.")
    event = {"type": "activity", "text": text}
    if attachments:
        event["attachments"] = attachments
    if conversation_id:
        event["conversation_id"] = conversation_id
    try:
        import sys

        from .. import activity

        # The terminal gets the line; the chat gets the line and the files.
        print(f"→ {text}" + (f" [{len(attachments)} file(s)]" if attachments else ""),
              file=sys.stderr, flush=True)
        activity.publish(event, task_id=task_id)
        if task_id:
            from ..tasks.runner import _registry

            _registry.add_activity(task_id, text)
    except Exception:
        pass
    shown = f"Shared with the person ({len(attachments)} file(s))." if attachments else "Shared with the person."
    if problems:
        shown += " Could not attach: " + "; ".join(problems)
    if dropped_for_policy:
        shown += " (Files can't be attached here; describe them instead.)"
    return shown


register(Tool(
    name="ask_user",
    aliases={"choices": "options", "prompt": "question", "title": "header", "multiple": "multi_select"},
    description=(
        "Ask the person something only they can answer, as a card in the chat: the options "
        "become buttons and there's always a box to type their own answer. Use it RARELY — only "
        "when you are truly blocked: the answer changes what you do, it isn't in your memory, "
        "the conversation or anything you can look up, and no sensible default exists. Otherwise "
        "pick the most likely option and say which you used. Questions that what you already know "
        "settles aren't shown (you're told what to go with instead), and only one can wait at a time. "
        "Use kind='approval' before anything "
        "you shouldn't do on your own: sending a message or email to someone else on their "
        "behalf, spending money, deleting or overwriting their data, publishing, or changing "
        "something hard to undo — unless they already told you to do exactly that. Don't use "
        "it for things with a sensible default (make the assumption and say it), and ask one "
        "focused question at a time. Give 2-4 concrete options with a short description each; "
        "put the one you recommend first. In the main reply the card is shown and your turn "
        "ends — the answer comes back as their next message. In a background task you wait "
        "for the answer and then continue."
    ),
    parameters={
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "The question, plain and short, ending with a question mark."},
            "options": {
                "type": "array",
                "description": "2-4 choices (max 6). Recommended one first.",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "1-5 words, the button text."},
                        "description": {"type": "string", "description": "One short line on what picking it means."},
                    },
                    "required": ["label"],
                },
            },
            "kind": {
                "type": "string",
                "enum": ["choice", "approval", "text"],
                "description": "choice (default) = pick from options; approval = OK before acting (options default to Approve / Don't do it; describe exactly what will happen in `details`); text = just a box to type into.",
            },
            "header": {"type": "string", "description": "Optional 1-3 word tag shown above the question, e.g. 'Account', 'Send email?'."},
            "details": {"type": "string", "description": "Optional context: for an approval, exactly what you will do (recipient, amount, what gets deleted)."},
            "multi_select": {"type": "boolean", "description": "Let them pick several options."},
            "allow_other": {"type": "boolean", "description": "Offer a box to type their own answer (default true)."},
        },
        "required": ["question"],
    },
    handler=_ask_user,
    parallel_safe=False,
))

register(Tool(
    name="share_with_user",
    aliases={"text": "message", "note": "message", "paths": "files", "images": "files", "attachments": "files"},
    description=(
        "Show the person something WHILE you're still working: a progress update worth seeing "
        "now, and optionally images, videos or files (a first draft, a screenshot, a chart you "
        "made, a found result). Appears in the chat at once, above your final answer. Use it "
        "for real milestones, not every step; your final answer still comes at the end. Files "
        "shown here are not attached again at the end."
    ),
    parameters={
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "One or two plain sentences for a non-technical reader."},
            "files": {"type": "array", "items": {"type": "string"}, "description": "Absolute paths of images, videos or documents to show (up to 8)."},
        },
        "required": ["message"],
    },
    handler=_share_with_user,
))
