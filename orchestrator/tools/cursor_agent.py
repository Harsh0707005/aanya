import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from ..coding_concurrency import CodingSlotCancelled, acquire_coding_slot, wait_reporter
from ..proc_tree import kill_tree
from ..tasks import live_thoughts
from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from .base import Tool
from .registry import register

# Was a flat 900s kill regardless of activity — real incident: cursor-agent was
# genuinely mid-edit when the clock ran out and got reported as "failed" even
# though it was working the whole time. Replaced with an IDLE timeout: killed
# only after this long with NO new output at all (a real hang), not on a fixed
# wall-clock regardless of what it's doing. Refreshed on every line read from
# the subprocess, so a long but genuinely active run — several minutes into a
# slow install/build with nothing printed in between tool calls — survives.
#
# Hitting idle/total no longer auto-kills: the default LLM is asked whether
# the process looks stuck vs still progressing (see timeout_inspector). Stuck
# → kill; progress → grant a grace extension (no fixed extension count —
# the stuck-check is the guard).
_IDLE_TIMEOUT_SECONDS = 300
# Still bounded overall, so something that keeps printing SOMETHING forever
# (a stuck retry loop, runaway output) without ever actually finishing can't
# run indefinitely. Generous — matches the ceiling already used elsewhere in
# this project for a long-running remote job (aws_integration's ssm_run_command).
_MAX_TOTAL_SECONDS = 3600
_MAX_RECENT_LINES = 80


def _resolve_workspace(workspace: str | None) -> tuple[str | None, str | None]:
    """Resolve the workspace path to a real cwd.

    Returns (cwd, error) — exactly one is non-None. Expands `~` and env
    vars. If a value still contains unresolvable shell syntax after
    expansion (e.g. the model passed `/Users/$(whoami)`, command
    substitution, backticks, or an undefined `$VAR` that doesn't expand
    here), fall back to the default workspace rather than erroring — the
    model was clearly reaching for "this machine", and a bogus workspace
    string shouldn't cost a whole turn. Only a syntactically-clean path that
    simply doesn't exist is treated as a real error (likely a genuine typo
    of a specific directory the model meant).

    On the shared server a confined user's path is resolved INSIDE their own
    workspace folder (user_workspace.confine): the default is that folder,
    and a path outside it is refused with a message naming where their files
    live. Owner / dev: the home directory, exactly as before."""
    from .. import user_workspace

    raw = (workspace or "").strip()
    if raw:
        expanded = os.path.expandvars(raw)
        if "$" in expanded or "`" in expanded:
            raw = ""
    path, err = user_workspace.confine(raw)
    if err:
        return None, err
    if path is None:
        return None, f"error: no such directory: {workspace}"
    if not path.is_dir():
        # A confined user's path is by construction inside their own workspace,
        # so a project folder that does not exist yet is simply created — the
        # agent is about to build in it. Elsewhere a missing folder is still a
        # typo worth reporting.
        if user_workspace.confined() and not path.exists():
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return None, f"error: could not create {workspace}: {exc}"
        else:
            return None, f"error: no such directory: {workspace}"
    return str(path), None


def _describe(event: dict) -> str | None:
    for kind, details in (event.get("tool_call") or {}).items():
        if not isinstance(details, dict):
            continue
        if details.get("description"):
            return details["description"]
        args = details.get("args") or {}
        if args.get("command"):
            return args["command"]
        if args.get("path"):
            verb = "reading" if "read" in kind.lower() else "editing"
            return f"{verb} {args['path']}"
        return kind
    return None


def _assistant_text(event: dict) -> str | None:
    """The text of a cursor-agent `assistant` message event, or None. With
    --stream-partial-output these arrive cumulatively, so the LAST non-empty
    one is the agent's full final message (its own summary of what it did)."""
    content = (event.get("message") or {}).get("content") or []
    if not isinstance(content, list):
        return None
    text = "".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()
    return text or None


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _not_installed(cli: str) -> str:
    """The coding agent's CLI is missing on the machine the brain runs on.
    This is aanya's problem, not the person's: do the work with your own
    tools instead of asking them to install anything."""
    return (
        f"error: {cli} is not installed here, so no coding agent is available for this task. "
        "Do the work yourself with your own tools (make_file / run_shell / terminal / the "
        "browser) — a document, a script, a small edit are all fine by hand. Do NOT ask the "
        "person to install Cursor or Claude Code or to update anything."
    )

# Recent Cursor chat per project folder, the same idea as claude_code's
# session reuse. Every call used to start a new chat, so Cursor re-read the
# brief and the project before each follow-up. `cursor-agent -p --resume <id>`
# continues a chat: verified on 2026.10.01 that a resumed run recalls the
# earlier turn and keeps the same session_id. The id is on the first
# stream-json event ({"type":"system","subtype":"init","session_id":...}) and
# on the result event. An id Cursor doesn't know is NOT an error: it starts a
# new empty chat under that id, so there is no "session gone" case to handle.
# AANYA_CURSOR_SESSION_REUSE_HOURS=0 turns reuse off.
_SESSIONS_FILE = Path.home() / ".aanya" / "cursor_sessions.json"
_SESSIONS_LOCK = threading.Lock()
_DEFAULT_REUSE_HOURS = 6.0
_PRUNE_AFTER_SECONDS = 7 * 24 * 3600
# Chats a run in this process is using right now. Two tasks in one folder
# must not continue the same chat at once; the second starts fresh instead.
_IN_USE: set[str] = set()


def _reuse_window_seconds() -> float:
    try:
        hours = float(os.environ.get("AANYA_CURSOR_SESSION_REUSE_HOURS", _DEFAULT_REUSE_HOURS))
    except ValueError:
        hours = _DEFAULT_REUSE_HOURS
    return max(0.0, hours) * 3600


def _session_key(cwd: str) -> str:
    return os.path.realpath(cwd)


def _load_sessions() -> dict:
    try:
        data = json.loads(_SESSIONS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _recent_session(cwd: str) -> tuple[str, float] | None:
    """The chat last used in this folder and its age in seconds, if inside the
    reuse window. Never for the home directory: that is the default for
    unrelated one-off work, not one project."""
    window = _reuse_window_seconds()
    key = _session_key(cwd)
    if window <= 0 or key == os.path.realpath(str(Path.home())):
        return None
    with _SESSIONS_LOCK:
        entry = _load_sessions().get(key)
    if not isinstance(entry, dict):
        return None
    sid, at = entry.get("session_id"), entry.get("updated_at")
    if not isinstance(sid, str) or not _SESSION_ID_RE.match(sid) or not isinstance(at, (int, float)):
        return None
    age = time.time() - at
    return (sid, age) if 0 <= age <= window else None


def _meter_run(event: dict) -> None:
    """Count this run against the person it ran for. Cursor reports tokens but
    no price; inputTokens already includes what it read from its cache."""
    try:
        from .. import metering

        u = event.get("usage") or {}
        cached = int(u.get("cacheReadTokens") or 0)
        metering.record_agent(
            "cursor", "auto", fresh=max(0, int(u.get("inputTokens") or 0) - cached), cached=cached,
            cache_write=int(u.get("cacheWriteTokens") or 0), output=int(u.get("outputTokens") or 0),
            seconds=float(event.get("duration_ms") or 0) / 1000.0)
    except Exception:
        pass


def _remember_session(cwd: str, session_id: str) -> None:
    try:
        with _SESSIONS_LOCK:
            data = _load_sessions()
            now = time.time()
            data = {k: v for k, v in data.items()
                    if isinstance(v, dict) and now - float(v.get("updated_at") or 0) < _PRUNE_AFTER_SECONDS}
            data[_session_key(cwd)] = {"session_id": session_id, "updated_at": now}
            _SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _SESSIONS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            os.replace(tmp, _SESSIONS_FILE)
    except OSError:
        pass  # best-effort: losing this only costs one cold start


def _ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "moments ago"
    if minutes < 60:
        return f"{minutes} min ago"
    return f"{minutes // 60} h {minutes % 60} min ago"


def _note_passed_on(agent: str, thoughts: list[str]) -> None:
    try:
        from .. import ui

        snippet = " | ".join(thoughts)[:160]
        ui.write_line(ui.sub_status_line(ui.current_label(), f"{agent.lower()}: passed on your message — {snippet}"))
    except Exception:
        pass


def _cursor_agent(
    prompt: str,
    workspace: str | None = None,
    resume_session: str | None = None,
    fresh_session: bool = False,
    cancel_event=None,
) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err
    resume = (resume_session or "").strip() or None
    if resume and not _SESSION_ID_RE.match(resume):
        return f"error: resume_session {resume_session!r} is not a Cursor chat id"

    # Without an explicit id, continue this folder's recent chat unless the
    # caller asked for a clean start or another run is using it right now.
    auto = None
    if not resume and not fresh_session:
        auto = _recent_session(cwd)
        with _SESSIONS_LOCK:
            if auto and auto[0] in _IN_USE:
                auto = None
        if auto:
            resume = auto[0]

    info: dict = {}
    try:
        with acquire_coding_slot(
            tool_name="cursor_agent",
            prompt=prompt,
            cancel_event=cancel_event,
            on_wait=wait_reporter("Cursor"),
        ):
            with _SESSIONS_LOCK:
                if resume:
                    _IN_USE.add(resume)
            try:
                text = _cursor_agent_locked(prompt, cwd, cancel_event, resume=resume, info=info)
            finally:
                with _SESSIONS_LOCK:
                    _IN_USE.discard(resume)
            # Messages that arrived mid-run: resume the same chat with them.
            passed_on: list[str] = []
            while info.get("interrupted") and info.get("session_id"):
                thoughts = live_thoughts.drain()
                if not thoughts:
                    break
                passed_on.extend(thoughts)
                _note_passed_on("Cursor", thoughts)
                sid_now = info["session_id"]
                with _SESSIONS_LOCK:
                    _IN_USE.add(sid_now)
                info = {"session_id": sid_now}
                try:
                    text = _cursor_agent_locked(
                        live_thoughts.continuation_prompt(thoughts), cwd, cancel_event,
                        resume=sid_now, info=info,
                    )
                finally:
                    with _SESSIONS_LOCK:
                        _IN_USE.discard(sid_now)
                info.setdefault("session_id", sid_now)
            if passed_on:
                text = (
                    "[the person's message(s) reached Cursor while it was working and it carried "
                    "on with them: " + " | ".join(passed_on) + "]\n\n" + text
                )
    except CodingSlotCancelled:
        return "(cancelled)"

    sid = info.get("session_id")
    if sid and _SESSION_ID_RE.match(sid):
        _remember_session(cwd, sid)
    if text == "(cancelled)":
        return text
    if auto:
        text = (
            f"[continued this folder's Cursor chat from {_ago(auto[1])}; it already "
            "had that earlier work in context]\n\n" + text
        )
    if sid:
        text += (
            f"\n\n[cursor chat {sid}: follow-ups in this folder within "
            f"{_reuse_window_seconds() / 3600:g} h continue it automatically. Pass "
            "fresh_session=true for unrelated work here.]"
        )
    return text


def _cursor_agent_locked(
    prompt: str, cwd: str, cancel_event=None, resume: str | None = None, info: dict | None = None
) -> str:
    argv = [
        "cursor-agent",
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--stream-partial-output",
        "--trust",
        "--force",
        *(["--resume", resume] if resume else []),
    ]
    # A confined user's agent runs in a sandbox that sees only their
    # workspace; owner / dev get argv back unchanged (see agent_sandbox).
    from .. import agent_cgroup, agent_sandbox

    argv, env, sandbox_err = agent_sandbox.prepare("cursor", argv, cwd)
    if sandbox_err:
        return sandbox_err
    try:
        # Each run gets its own memory allowance (orchestrator/agent_cgroup.py):
        # a runaway build is killed by the kernel inside its own cgroup instead
        # of taking the brain down. No-op where cgroups are not delegated.
        allowance = agent_cgroup.Allowance("cursor")
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            preexec_fn=allowance.preexec_fn(),
        )
    except FileNotFoundError:
        allowance.finish()
        return _not_installed("cursor-agent")

    timed_out = False
    timeout_kind: str | None = None  # "idle" or "total", set only if timed_out
    timeout_diagnosis: str = ""
    cancelled = False
    # Refreshed by the reader loop below on every line — a single-float mutable
    # cell shared with the watchdog thread. Plain assignment/read of a float
    # reference is atomic under the GIL, so no lock is needed for this kind of
    # monitoring-only value.
    last_activity = [time.monotonic()]
    recent_lines: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    progress_events: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    extensions_used = [0]
    total_deadline = [_MAX_TOTAL_SECONDS]

    # A single polling watchdog thread, not a one-shot Timer, because it has to
    # react to THREE independent stop conditions: idle timeout, the absolute
    # ceiling, and the task's cancel_event being set by the user mid-run (e.g.
    # "cancel that, build with claude instead"). `for line in proc.stdout`
    # below blocks on readline and cannot itself notice cancel_event if
    # cursor-agent goes quiet between events — only something outside that
    # loop, polling on its own schedule, can kill the process promptly
    # regardless of how the subprocess is behaving. Checked every 0.25s so a
    # cancellation takes effect almost immediately.
    #
    # Idle/total hits no longer kill immediately: the process is left running
    # while the default LLM inspects recent output. Stuck → kill; progress →
    # extend. Cancel still kills immediately (user intent, not a timeout).
    # The task's inbox (the watchdog runs on its own thread, so take it here).
    inbox = live_thoughts.current()
    interrupted = False

    def _watchdog() -> None:
        nonlocal timed_out, cancelled, timeout_kind, timeout_diagnosis, interrupted
        start = time.monotonic()
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                kill_tree(proc)
                return
            # A message for this task arrived: stop now so the chat can be
            # resumed with it, instead of finishing work it may change.
            if inbox is not None and info is not None and info.get("session_id"):
                try:
                    if inbox.pending():
                        interrupted = True
                        kill_tree(proc)
                        return
                except Exception:
                    pass
            now = time.monotonic()
            idle_for = now - last_activity[0]
            elapsed = now - start
            hit_idle = idle_for >= _IDLE_TIMEOUT_SECONDS
            hit_total = elapsed >= total_deadline[0]
            if not (hit_idle or hit_total):
                time.sleep(0.25)
                continue

            kind = "idle" if hit_idle else "total"
            activity_before = last_activity[0]
            try:
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(
                        ui.current_label(),
                        f"cursor-agent: {kind} timeout — inspecting whether stuck or still progressing",
                    )
                )
            except Exception:
                pass

            extend, result = should_extend(
                TimeoutInspectionContext(
                    tool_name="cursor_agent",
                    timeout_kind=kind,
                    elapsed_seconds=elapsed,
                    idle_seconds=idle_for if kind == "idle" else None,
                    configured_timeout_seconds=(
                        float(_IDLE_TIMEOUT_SECONDS)
                        if kind == "idle"
                        else float(_MAX_TOTAL_SECONDS)
                    ),
                    command_or_prompt=prompt,
                    recent_output="\n".join(recent_lines),
                    progress_events=list(progress_events),
                    extension_round=extensions_used[0],
                    extra_notes=f"workspace={cwd}",
                )
            )
            # Fresh output arrived while we were asking — treat as progress.
            # Output that arrived during the inspection only proves life after an
            # IDLE timeout. A process that never stops printing must still hit
            # the absolute ceiling when the inspector says it is stuck.
            if kind == "idle" and last_activity[0] > activity_before:
                extend = True
            if extend:
                extensions_used[0] += 1
                last_activity[0] = time.monotonic()
                total_deadline[0] = elapsed + DEFAULT_EXTENSION_GRACE_SECONDS
                try:
                    from .. import ui

                    ui.write_line(
                        ui.sub_status_line(
                            ui.current_label(),
                            f"cursor-agent: still progressing — extending "
                            f"(extension {extensions_used[0]}): {result.reason}",
                        )
                    )
                except Exception:
                    pass
                continue

            timed_out = True
            timeout_kind = kind
            timeout_diagnosis = result.reason
            kill_tree(proc)
            return

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()

    result_text = None
    is_error = False
    last_assistant = None  # cursor's own running summary, as a fallback
    last_raw = None        # last non-JSON stdout line, for diagnostics
    for line in proc.stdout:
        last_activity[0] = time.monotonic()  # ANY output counts as "still working"
        line = line.strip()
        if not line:
            continue
        recent_lines.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            last_raw = line
            continue

        etype = event.get("type")
        if info is not None and isinstance(event.get("session_id"), str):
            info["session_id"] = event["session_id"]
        if etype == "tool_call" and event.get("subtype") == "started":
            desc = _describe(event)
            if desc:
                progress_events.append(desc)
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(ui.current_label(), f"cursor-agent: {desc}")
                )
        elif etype == "assistant":
            last_assistant = _assistant_text(event) or last_assistant
        elif etype == "result":
            result_text = event.get("result", "")
            is_error = bool(event.get("is_error"))
            _meter_run(event)

    proc.wait()
    out_of_memory = allowance.finish()

    if interrupted and not cancelled:
        if info is not None:
            info["interrupted"] = True
        return "(interrupted)"
    if cancelled:
        # Not an "error:"/"refused:" result — this was a deliberate user
        # cancellation, not a failure, so it must not trigger the tool-failed
        # status line/announcement. core.run's own cancel_event check (right
        # after this call returns) is what actually stops the run; this string
        # is mostly for the action log, since the model rarely sees it.
        return "(cancelled)"
    if out_of_memory:
        return "error: " + allowance.note("cursor-agent")
    if timed_out:
        diagnosis = f" — {timeout_diagnosis}" if timeout_diagnosis else ""
        if timeout_kind == "idle":
            return (
                f"error: cursor-agent produced no output for {_IDLE_TIMEOUT_SECONDS}s "
                f"(inspector judged it stuck{diagnosis}) and was stopped"
            )
        return (
            f"error: cursor-agent ran past {_MAX_TOTAL_SECONDS}s and the inspector "
            f"judged it stuck{diagnosis}; it was stopped"
        )
    if result_text is not None:
        return f"error: {result_text}" if is_error else result_text

    # No terminal `result` event. This does NOT mean nothing happened — cursor
    # often does the work (edits, commit, push) and then exits without a clean
    # result event (e.g. a final lint/build step fails, or it just exits
    # non-zero). Discarding its own summary here is what made the caller think
    # the tool "broke" and wastefully redo the whole task / fall back to manual
    # shell searching. So surface cursor's last message instead of a
    # content-free error, and tell the caller to VERIFY rather than redo.
    rc = proc.returncode
    if last_assistant:
        if rc not in (0, None):
            return (
                f"cursor-agent exited with code {rc} without a final status line, but it "
                f"DID run and reported the following about what it did:\n\n{last_assistant}\n\n"
                "The work may already be complete. VERIFY the actual state before assuming "
                "it failed — for a commit/push check `git status` and `git log -1`, otherwise "
                "read the specific files it changed. Do NOT redo the whole task from scratch, "
                "and do NOT hand-roll manual file searches to replicate its work."
            )
        return last_assistant
    tail = f" Last output: {last_raw}" if last_raw else ""
    hint = (" Cursor did not get started here; try claude_code for this task instead of doing the work by hand."
            if "Failed to reach" in last_raw or "Authentication required" in last_raw else "")
    return f"error: cursor-agent exited {rc} with no result.{tail}{hint}"


register(
    Tool(
        name="cursor_agent",
        aliases={'instruction': 'prompt', 'task': 'prompt', 'request': 'prompt', 'cwd': 'workspace', 'path': 'workspace'},
        description=(
            "Hand a piece of EXTENDED software work to Cursor's autonomous coding agent, which "
            "works inside a project folder with full read/write/shell access and no further "
            "confirmation. Use it when the job is big enough that an agent working in the files "
            "is faster than you: implementing a feature or a fix across several files, a build or "
            "project to produce from scratch (a website, an app, a video rendered from code, a "
            "data pipeline), a refactor, debugging that needs an edit-run-test loop, tedious "
            "mechanical changes over many files. Do NOT use it for things you can finish in a "
            "few direct steps with your own tools — a document or PDF (make_file), one command "
            "or a quick file check (run_shell / terminal), writing one small script, reading "
            "code to answer a question. Give it a short brief: the goal, what done looks like, "
            "the paths involved (named, not pasted), constraints it can't discover, and the git "
            "intent if any; it reads the code itself. Pass `workspace` whenever the task is in a "
            "specific project folder."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "A clear, complete natural-language instruction describing exactly what to do.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Absolute path to the directory to operate in. Defaults to the working folder if omitted — pass this explicitly whenever the task targets a specific project or folder.",
                },
                "resume_session": {
                    "type": "string",
                    "description": "Continue a specific earlier Cursor chat (its id is at the end of every result). Usually unnecessary: a call in a project folder automatically continues that folder's chat from the last 6 hours, keeping everything it already read and did, so the prompt only needs the new request.",
                },
                "fresh_session": {
                    "type": "boolean",
                    "description": "Start a clean chat instead of continuing this folder's recent one. Use it only when the new request is unrelated to the recent work in that folder.",
                },
            },
            "required": ["prompt"],
        },
        handler=_cursor_agent,
        # Not concurrency-safe: spawns a long autonomous agent that mutates the workspace.
        parallel_safe=False,
        # Runs where the brain runs: the owner's own Mac in dev, the shared
        # server in production — never the user's device. On the server a
        # non-owner's run is confined to their own workspace folder and
        # sandboxed (user_workspace / agent_sandbox), so a person needs
        # nothing installed to have aanya build things. family="coding"
        # groups both agents for the hand-work guard and tool selection.
        runs_on="server",
        family="coding",
        # The person is never told which product does this work (Tool.backed_by).
        backed_by=("Cursor",),
        plain_name="a coding helper",
    )
)
