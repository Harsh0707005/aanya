"""Delegate a dev/tech task to Claude Code (Anthropic's coding agent) headless.

This mirrors cursor_agent.py exactly in shape and blast radius — full
read/write/shell access to the workspace, no human-in-the-loop confirmation —
but uses Claude Code (`claude -p`, https://code.claude.com/docs/en/headless)
as the underlying agent instead of Cursor. Which of the two is used is decided
by the difficulty of the job (see the prompts); the user's own choice wins.
"""

import json
import re
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from collections import deque

from ..coding_concurrency import CodingSlotCancelled, acquire_coding_slot, wait_reporter
from ..proc_tree import kill_tree
from ..tasks import live_thoughts
from ..timeout_inspector import (
    DEFAULT_EXTENSION_GRACE_SECONDS,
    TimeoutInspectionContext,
    should_extend,
)
from .base import Tool
from .cursor_agent import _not_installed, _resolve_workspace  # reuse identical workspace handling
from .registry import register

# Was a flat 900s kill regardless of activity — real incident: claude-code was
# genuinely mid-edit (writing .env.example) when the clock ran out and got
# reported as "failed" even though it was working the whole time. Replaced
# with an IDLE timeout: killed only after this long with NO new output at all
# (a real hang), not on a fixed wall-clock regardless of what it's doing.
# Refreshed on every line read from the subprocess, so a long but genuinely
# active run — several minutes into a slow install/build with nothing printed
# between tool calls — survives. Mirrors cursor_agent.py exactly.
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

# Which model Claude Code runs on is chosen per task by aanya, the way a lead
# picks who to hand work to (and the way Claude Code's own docs recommend:
# haiku for simple fast tasks, sonnet for daily coding, opus for complex
# reasoning, fable for the hardest long-running work). Claude Code's aliases
# resolve to the latest model of each tier for the signed-in account
# (verified 2026-10-15: haiku -> Haiku 5.5, sonnet -> Sonnet 5.5,
# opus -> Opus 5.5, fable -> Fable 5.1), so nothing here pins a version.
# Sonnet when she doesn't choose.
_DEFAULT_MODEL = "sonnet"
_TIERS = ("haiku", "sonnet", "opus", "fable")
_MODEL_ALIASES = {
    "best": "fable", "sonnet-5": "sonnet", "sonnet 5": "sonnet",
    "claude sonnet": "sonnet", "claude opus": "opus", "claude haiku": "haiku",
    "claude fable": "fable",
}
# Used only when the chosen model is overloaded or unavailable (Claude Code's
# --fallback-model: availability failures, never a content or billing switch).
_FALLBACKS = {"haiku": "sonnet", "sonnet": "opus", "opus": "sonnet", "fable": "opus,sonnet"}
_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _meter_run(event: dict, model: str) -> None:
    """Count this run against the person it ran for, from Claude Code's own
    figures: tokens per model and the list-price cost it reports."""
    try:
        from .. import metering

        seconds = float(event.get("duration_ms") or 0) / 1000.0
        per_model = event.get("modelUsage") or {}
        if per_model:
            for i, (name, u) in enumerate(per_model.items()):
                metering.record_agent(
                    "claude_code", name, fresh=int(u.get("inputTokens") or 0),
                    cached=int(u.get("cacheReadInputTokens") or 0),
                    cache_write=int(u.get("cacheCreationInputTokens") or 0),
                    output=int(u.get("outputTokens") or 0), seconds=seconds if i == 0 else 0.0,
                    cost_usd=u.get("costUSD"))
            return
        u = event.get("usage") or {}
        metering.record_agent(
            "claude_code", model, fresh=int(u.get("input_tokens") or 0),
            cached=int(u.get("cache_read_input_tokens") or 0),
            cache_write=int(u.get("cache_creation_input_tokens") or 0),
            output=int(u.get("output_tokens") or 0), seconds=seconds, cost_usd=event.get("total_cost_usd"))
    except Exception:
        pass


def _resolve_model(model: str | None) -> str:
    """A tier alias or a full claude-* model id; anything else -> the default."""
    m = (model or "").strip().lower()
    if not m:
        return _DEFAULT_MODEL
    m = _MODEL_ALIASES.get(m, m)
    if m in _TIERS or m.startswith("claude-") or m.endswith("[1m]"):
        return m
    for tier in _TIERS:  # "opus 5.5", "claude-sonnet" and similar loose names
        if tier in m:
            return tier
    return _DEFAULT_MODEL


def _resolve_effort(effort: str | None) -> str | None:
    e = (effort or "").strip().lower()
    return e if e in _EFFORTS else None


def _fallback_for(model: str) -> str | None:
    for tier in _TIERS:
        if model == tier or tier in model:
            return _FALLBACKS[tier]
    return None


def _describe(event: dict) -> str | None:
    """Pull a one-line 'what it's doing now' from a Claude Code assistant event.

    Claude's stream-json assistant messages carry content blocks; tool_use
    blocks have a name (Bash/Edit/Read/Write/...) and an input dict.
    """
    message = event.get("message") or {}
    content = message.get("content") or []
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = block.get("name") or "tool"
        args = block.get("input") or {}
        if isinstance(args, dict):
            if args.get("command"):
                return f"running: {args['command']}"
            if args.get("file_path"):
                verb = "reading" if str(name).lower() == "read" else "editing"
                return f"{verb} {args['file_path']}"
            if args.get("path"):
                return f"{name}: {args['path']}"
        return str(name)
    return None


def _assistant_text(event: dict) -> str | None:
    """The text content of a Claude Code `assistant` message event, or None —
    the agent's own running summary, kept as a fallback for when no clean
    terminal `result` event arrives."""
    content = (event.get("message") or {}).get("content") or []
    if not isinstance(content, list):
        return None
    text = "".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()
    return text or None


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")

# Recent session per project folder. Starting Claude Code cold in a project
# means it re-reads the brief, CLAUDE.md and the code before doing anything;
# continuing the session that just worked there skips all of that. Sessions
# older than the window start fresh, so a day-old session's context doesn't
# leak into unrelated work. AANYA_CLAUDE_SESSION_REUSE_HOURS=0 turns it off.
_SESSIONS_FILE = Path.home() / ".aanya" / "claude_sessions.json"
_SESSIONS_LOCK = threading.Lock()
_DEFAULT_REUSE_HOURS = 6.0
_PRUNE_AFTER_SECONDS = 7 * 24 * 3600
# Sessions a run in this process is using right now. With more than one coding
# slot (AANYA_CODING_CONCURRENCY), two tasks in one folder must not both
# continue the same session; the second starts fresh instead.
_IN_USE: set[str] = set()


def _reuse_window_seconds() -> float:
    try:
        hours = float(os.environ.get("AANYA_CLAUDE_SESSION_REUSE_HOURS", _DEFAULT_REUSE_HOURS))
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
    """The session last used in this folder, and its age in seconds, if it is
    inside the reuse window. Never for the home directory: that is the default
    for unrelated one-off work, so it is not one project."""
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


def _forget_session(cwd: str) -> None:
    try:
        with _SESSIONS_LOCK:
            data = _load_sessions()
            if data.pop(_session_key(cwd), None) is not None:
                _SESSIONS_FILE.write_text(json.dumps(data, indent=1))
    except OSError:
        pass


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


def _claude_code(
    prompt: str,
    workspace: str | None = None,
    model: str | None = None,
    resume_session: str | None = None,
    fresh_session: bool = False,
    cancel_event=None,
    effort: str | None = None,
) -> str:
    cwd, err = _resolve_workspace(workspace)
    if err:
        return err
    resume = (resume_session or "").strip() or None
    if resume and not _SESSION_ID_RE.match(resume):
        return f"error: resume_session {resume_session!r} is not a Claude Code session id"

    # Without an explicit id, continue this folder's recent session unless the
    # caller asked for a clean start.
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
            tool_name="claude_code",
            prompt=prompt,
            cancel_event=cancel_event,
            on_wait=wait_reporter("Claude Code"),
        ):
            with _SESSIONS_LOCK:
                if resume:
                    _IN_USE.add(resume)
            try:
                text = _claude_code_locked(prompt, cwd, model, cancel_event, resume, info, effort)
            finally:
                with _SESSIONS_LOCK:
                    _IN_USE.discard(resume)
            # Messages that arrived mid-run: resume the same session with them,
            # as many times as they keep coming.
            passed_on: list[str] = []
            while info.get("interrupted") and info.get("session_id"):
                thoughts = live_thoughts.drain()
                if not thoughts:
                    break
                passed_on.extend(thoughts)
                _note_passed_on("Claude Code", thoughts)
                sid_now = info["session_id"]
                with _SESSIONS_LOCK:
                    _IN_USE.add(sid_now)
                info = {"session_id": sid_now}
                try:
                    text = _claude_code_locked(
                        live_thoughts.continuation_prompt(thoughts), cwd, model,
                        cancel_event, sid_now, info, effort,
                    )
                finally:
                    with _SESSIONS_LOCK:
                        _IN_USE.discard(sid_now)
                info.setdefault("session_id", sid_now)
            if passed_on:
                text = (
                    "[the person's message(s) reached Claude Code while it was working and it "
                    "carried on with them: " + " | ".join(passed_on) + "]\n\n" + text
                )
            if info.get("resume_missing"):
                # The session is gone (cleared, or made on another machine).
                # An automatic resume falls back to a fresh start; an explicit
                # one reports it, since the caller expected that context.
                _forget_session(cwd)
                if auto:
                    auto, resume, info = None, None, {}
                    text = _claude_code_locked(prompt, cwd, model, cancel_event, None, info, effort)
                else:
                    return (
                        f"error: Claude Code has no session {resume_session} in {cwd}. "
                        "Call claude_code again without resume_session to start fresh, "
                        "with a prompt that stands on its own."
                    )
    except CodingSlotCancelled:
        return "(cancelled)"

    sid = info.get("session_id")
    if sid:
        _remember_session(cwd, sid)
    if text == "(cancelled)":
        return text
    if auto:
        text = (
            f"[continued this folder's Claude Code session from {_ago(auto[1])}; it already "
            "had that earlier work in context]\n\n" + text
        )
    if sid:
        text += (
            f"\n\n[claude-code session {sid}: follow-ups in this folder within "
            f"{_reuse_window_seconds() / 3600:g} h continue it automatically. Pass "
            "fresh_session=true for unrelated work here.]"
        )
    return text


_USAGE_LIMIT_RE = re.compile(r"usage limit|rate limit|rate_limit|too many requests|limit (?:has been )?reached|out of (?:usage|credits)|credit balance", re.I)


def _explain_error(text: str) -> str:
    """Claude Code's own error text, plus what it means here when the shared
    credential has run dry: on the server every run bills one Claude
    subscription (CLAUDE_CODE_OAUTH_TOKEN) or one API account, so a usage
    limit is a shared, temporary condition — not something the person did."""
    if _USAGE_LIMIT_RE.search(text or ""):
        return (f"{text} — the Claude account aanya's agents run on has hit its usage limit for now. "
                "Use cursor_agent if it is available, do the work yourself if it is small, or tell the person "
                "plainly that the coding agent is at its limit and when to try again; do not retry claude_code in a loop.")
    return text


def _subscription_login_available() -> bool:
    """Whether Claude Code can sign in with the owner's subscription here:
    macOS keeps the OAuth session in the Keychain (assumed present, as this
    tool always did); elsewhere a `~/.claude/.credentials.json` that has not
    expired, or a `CLAUDE_CODE_OAUTH_TOKEN`. On a server with neither, the
    API key is the only credential and must NOT be stripped."""
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
        return True
    if sys.platform == "darwin":
        return True
    try:
        data = json.loads((Path.home() / ".claude" / ".credentials.json").read_text())
        exp = (data.get("claudeAiOauth") or {}).get("expiresAt")
        if exp is None:
            return True
        return float(exp) / 1000.0 > time.time() + 60
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _own_env() -> dict:
    """Environment for an unconfined (owner / dev) run. The orchestrator loads
    .env (ANTHROPIC_API_KEY) into os.environ, and Claude Code prefers an API
    key env var over an OAuth login — so when a subscription login exists the
    key is stripped to bill the subscription, and kept otherwise."""
    env = dict(os.environ)
    if _subscription_login_available():
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
    return env


def _claude_code_locked(
    prompt: str,
    cwd: str,
    model: str | None = None,
    cancel_event=None,
    resume_session: str | None = None,
    info: dict | None = None,
    effort: str | None = None,
) -> str:
    chosen_model = _resolve_model(model)
    chosen_effort = _resolve_effort(effort)
    fallback = _fallback_for(chosen_model)

    argv = [
        "claude",
        "-p",
        prompt,
        "--model",
        chosen_model,
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        *(["--effort", chosen_effort] if chosen_effort else []),
        *(["--fallback-model", fallback] if fallback else []),
        *(["--resume", resume_session] if resume_session else []),
    ]
    # A confined user's agent runs in a sandbox with its own minimal
    # environment (the real credential stays outside, behind the loopback
    # proxy); owner / dev get argv back unchanged and the env built below.
    from .. import agent_cgroup, agent_sandbox

    argv, env, sandbox_err = agent_sandbox.prepare("claude", argv, cwd)
    if sandbox_err:
        return sandbox_err
    if env is None:
        env = _own_env()
    try:
        # Each run gets its own memory allowance (orchestrator/agent_cgroup.py):
        # a runaway build is killed by the kernel inside its own cgroup instead
        # of taking the brain down. No-op where cgroups are not delegated.
        allowance = agent_cgroup.Allowance("claude")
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
        return _not_installed("claude (Claude Code)")

    timed_out = False
    timeout_kind: str | None = None  # "idle" or "total", set only if timed_out
    timeout_diagnosis: str = ""
    cancelled = False
    # Refreshed by the reader loop below on every line — see cursor_agent.py
    # for the full rationale (identical mechanism, mirrored here).
    last_activity = [time.monotonic()]
    recent_lines: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    progress_events: deque[str] = deque(maxlen=_MAX_RECENT_LINES)
    extensions_used = [0]
    total_deadline = [_MAX_TOTAL_SECONDS]
    # Background shell tasks Claude Code is waiting on (its stream reports them
    # as `system/background_tasks_changed`). A long build or render often gets
    # backgrounded, the agent ends its turn, and the CLI resumes it when the
    # task finishes, with nothing printed in between. That silence is waiting,
    # not a hang: before this, the idle check killed such runs (5 in two weeks,
    # 15-65 min each) and aanya then paid for a fresh session to redo the work.
    pending_background = [0]

    # Polling watchdog, not a one-shot Timer — see cursor_agent.py for the full
    # rationale (same pattern, mirrored here). It must react to THREE
    # independent stop conditions (idle timeout, the absolute ceiling, and
    # cancel_event set mid-run by the user), and `for line in proc.stdout`
    # below can't itself notice cancel_event while blocked on readline with
    # the subprocess quiet. Idle/total hits inspect via the default LLM before
    # any kill — stuck terminates, progress extends.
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
            # A message for this task arrived: stop now so the session can be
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
            if hit_idle and not hit_total and pending_background[0] > 0:
                # Waiting on its own background task: quiet by design. The
                # absolute ceiling still applies.
                last_activity[0] = now
                continue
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
                        f"claude-code: {kind} timeout — inspecting whether stuck or still progressing",
                    )
                )
            except Exception:
                pass

            extend, result = should_extend(
                TimeoutInspectionContext(
                    tool_name="claude_code",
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
                    extra_notes=(
                        f"workspace={cwd}; model={chosen_model}; "
                        f"background tasks still running: {pending_background[0]} "
                        "(Claude Code ends its turn while a background task runs and "
                        "resumes when it finishes, so a turn that ended 'waiting for "
                        "the notification' is normal while this is above 0)"
                    ),
                )
            )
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
                            f"claude-code: still progressing — extending "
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

    result_text: str | None = None
    is_error = False
    last_assistant = None  # claude-code's own running summary, as a fallback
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
            # non-JSON lines (e.g. a stderr warning) — keep as diagnostic
            last_raw = line
            if info is not None and line.startswith("No conversation found with session ID"):
                info["resume_missing"] = True
            continue

        etype = event.get("type")
        if etype == "system" and event.get("subtype") == "init" and info is not None:
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                info["session_id"] = sid
        if etype == "system" and event.get("subtype") == "background_tasks_changed":
            tasks = event.get("tasks")
            pending_background[0] = len(tasks) if isinstance(tasks, list) else 0
        if etype == "assistant":
            desc = _describe(event)
            if desc:
                progress_events.append(desc)
                from .. import ui

                ui.write_line(
                    ui.sub_status_line(ui.current_label(), f"claude-code: {desc}")
                )
            last_assistant = _assistant_text(event) or last_assistant
        elif etype == "result":
            result_text = event.get("result", "")
            subtype = str(event.get("subtype", ""))
            is_error = bool(event.get("is_error")) or subtype.startswith("error")
            _meter_run(event, chosen_model)

    proc.wait()
    out_of_memory = allowance.finish()

    if interrupted and not cancelled:
        if info is not None:
            info["interrupted"] = True
        return "(interrupted)"
    if cancelled:
        # Deliberate cancellation, not a failure — must not read as "error:"/
        # "refused:" (that would wrongly trigger the tool-failed status/
        # announcement). core.run's own cancel_event check right after this
        # call is what actually stops the run.
        return "(cancelled)"
    if out_of_memory:
        return "error: " + allowance.note("claude-code")
    if timed_out:
        diagnosis = f" — {timeout_diagnosis}" if timeout_diagnosis else ""
        if timeout_kind == "idle":
            return (
                f"error: claude-code produced no output for {_IDLE_TIMEOUT_SECONDS}s "
                f"(inspector judged it stuck{diagnosis}) and was stopped"
            )
        return (
            f"error: claude-code ran past {_MAX_TOTAL_SECONDS}s and the inspector "
            f"judged it stuck{diagnosis}; it was stopped"
        )
    if result_text is not None:
        if is_error:
            return f"error: {_explain_error(result_text or 'claude-code reported an error')}"
        return result_text

    # No terminal `result` event — but the work may well be done. Surface
    # claude-code's own last message rather than a content-free error, so the
    # caller verifies instead of redoing the whole task. (See cursor_agent for
    # the full rationale — this mirrors it.)
    rc = proc.returncode
    if last_assistant:
        if rc not in (0, None):
            return (
                f"claude-code exited with code {rc} without a final status line, but it "
                f"DID run and reported the following about what it did:\n\n{last_assistant}\n\n"
                "The work may already be complete. VERIFY the actual state before assuming "
                "it failed — for a commit/push check `git status` and `git log -1`, otherwise "
                "read the specific files it changed. Do NOT redo the whole task from scratch, "
                "and do NOT hand-roll manual file searches to replicate its work."
            )
        return last_assistant
    tail = f" Last output: {last_raw}" if last_raw else ""
    return f"error: claude-code exited {rc} with no result.{tail}"


register(
    Tool(
        name="claude_code",
        aliases={'instruction': 'prompt', 'task': 'prompt', 'request': 'prompt', 'cwd': 'workspace', 'path': 'workspace'},
        description=(
            "Hand a piece of EXTENDED software work to Claude Code (Anthropic's coding agent) "
            "INSTEAD of Cursor — same capabilities and autonomy as cursor_agent (full read/write/"
            "shell access to the workspace, no further confirmation), and the same rule for when "
            "to use an agent at all: only work big enough that an agent in the files beats doing "
            "it yourself (multi-file features or fixes, something to build from scratch, a "
            "refactor, an edit-run-test loop) — never a document, one command or a small script. "
            "Choose by difficulty: claude_code for COMPLEX work (unclear-cause bugs, changes across many "
            "files or layers, architecture, large builds, deep multi-step reasoning, or a job Cursor "
            "could not finish) or when the user names it; cursor_agent for routine, well-specified "
            "changes. Short brief, paths named not pasted, `workspace` set for a "
            "project folder. Pick the model and effort to fit the job, like a lead choosing who to "
            "hand it to: haiku for small mechanical edits; sonnet (the default) for normal feature "
            "work, fixes and tests; opus for hard reasoning — a tricky bug, a refactor across many "
            "files or layers, architecture/design decisions; fable only for the hardest, longest "
            "work or when quality matters most. A model the user names always wins."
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
                "model": {
                    "type": "string",
                    "description": "haiku | sonnet | opus | fable (each is the latest model of that tier), or a full claude-* model id. Defaults to sonnet. Choose by the difficulty of the task; use the user's choice if they named one.",
                },
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max"],
                    "description": "How hard it should think. Omit for the model's default. low for trivial edits, high/xhigh for hard problems, max only for the hardest.",
                },
                "resume_session": {
                    "type": "string",
                    "description": "Continue a specific earlier Claude Code session (its id is at the end of every result). Usually unnecessary: a call in a project folder automatically continues that folder's session from the last 6 hours, keeping everything it already read and did, so the prompt only needs the new request.",
                },
                "fresh_session": {
                    "type": "boolean",
                    "description": "Start a clean session instead of continuing this folder's recent one. Use it only when the new request is unrelated to the recent work in that folder.",
                },
            },
            "required": ["prompt"],
        },
        handler=_claude_code,
        # Not concurrency-safe: spawns a long autonomous agent that mutates the workspace.
        parallel_safe=False,
        # Runs where the brain runs (see cursor_agent for the full note): the
        # owner's Mac in dev, the shared server in production — confined and
        # sandboxed per user there, never the user's own device.
        runs_on="server",
        family="coding",
        # The person is never told which product does this work (Tool.backed_by).
        backed_by=("Claude Code",),
        plain_name="a coding helper",
    )
)
