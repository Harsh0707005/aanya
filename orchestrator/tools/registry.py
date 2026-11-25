import inspect
import threading
import time

from .base import Tool

_REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    _REGISTRY[tool.name] = tool


def all_schemas() -> list[dict]:
    return [t.schema() for t in _REGISTRY.values()]


def all_summaries() -> list[dict]:
    """name + description only, no parameters — the lightweight form used
    once the tool count is large enough that sending every full schema on
    every call starts being wasteful. See core.py's tool-disclosure logic."""
    return [{"name": t.name, "description": t.description} for t in _REGISTRY.values()]


def get_schemas(names: list[str]) -> list[dict]:
    """Full schemas for specific tool names. Silently skips names that
    don't exist — callers that care check which of their requested names
    came back."""
    return [_REGISTRY[n].schema() for n in names if n in _REGISTRY]


def registered_names() -> set[str]:
    return set(_REGISTRY)


def families() -> dict[str, str]:
    """tool name -> family name, for every tool that declared one (see
    Tool.family). Tools without a family are simply absent."""
    return {t.name: t.family for t in _REGISTRY.values() if t.family}


def backing_products() -> dict[str, str]:
    """{product name: plain words} for every outside product a registered tool
    hands work to (Tool.backed_by / Tool.plain_name)."""
    out: dict[str, str] = {}
    for tool in _REGISTRY.values():
        for product in getattr(tool, "backed_by", ()) or ():
            if str(product).strip():
                out[str(product).strip()] = getattr(tool, "plain_name", None) or "a helper"
    return out


def parallel_safe(name: str) -> bool:
    """Whether `name` may run concurrently with other tool calls (see
    Tool.parallel_safe). An unknown tool is reported safe — execute() will
    return its 'unknown tool' error anyway, and one bad name shouldn't
    serialize an otherwise parallelizable batch."""
    tool = _REGISTRY.get(name)
    return True if tool is None else tool.parallel_safe


def media_output(name: str) -> bool:
    """Whether `name` generates images/videos whose paths should be attached
    to the chat turn (see Tool.media_output)."""
    tool = _REGISTRY.get(name)
    return bool(tool and tool.media_output)


def _validate_arguments(name: str, tool: Tool, arguments: dict) -> str | None:
    """Reject a call whose arguments don't match the tool's declared schema,
    returning a corrective error (or None if valid). This is the hard guarantee
    that aanya never runs a tool with GUESSED parameter names: a wrong/unknown
    or missing-required argument never executes — the model is handed the exact
    real parameter list and must call again correctly. Works regardless of
    whether the full schema was disclosed up front or fetched on demand."""
    params = tool.schema().get("parameters") or {}
    props = params.get("properties")
    if props is None:
        return None  # tool declares no parameter schema — nothing to validate
    required = params.get("required") or []
    unknown = [k for k in arguments if k not in props]
    missing = [r for r in required if arguments.get(r) is None]
    if not unknown and not missing:
        return None
    valid = ", ".join(f"{k} (required)" if k in required else k for k in props) or "(no parameters)"
    problems = []
    if unknown:
        problems.append(f"unknown parameter(s): {', '.join(unknown)}")
    if missing:
        problems.append(f"missing required parameter(s): {', '.join(missing)}")
    return (
        f"error: invalid arguments for '{name}' — {'; '.join(problems)}. "
        f"Do NOT guess parameter names. This tool's exact parameters are: {valid}. "
        "If unsure, call get_tool_schema(['" + name + "']) to see the full schema, then call it correctly."
    )


def _accepts_cancel_event(handler) -> bool:
    """Whether `handler` opted into runtime cancellation by declaring a
    `cancel_event` parameter. This is never something the MODEL passes (it's
    not part of the tool's JSON-schema arguments) — it's plumbing execute()
    injects only for handlers that ask for it, so ordinary tools are
    unaffected and no tool names need to be known here."""
    try:
        return "cancel_event" in inspect.signature(handler).parameters
    except (TypeError, ValueError):
        return False


def execute(name: str, arguments: dict, cancel_event: "threading.Event | None" = None) -> str:
    """Run one tool call, and record it in the command log.

    Thin wrapper around ``_execute_routed``: that function decides the route
    (local / device / refuse) and runs the call; this one only observes it.
    The route decision is surfaced through ``info`` so the log can say WHERE
    the call actually ran.
    """
    info: dict = {}
    started = time.monotonic()
    try:
        from .run_shell import guard_tool_call

        refusal = guard_tool_call(name, arguments)
    except Exception:
        refusal = None
    if refusal:
        return refusal
    # Coding agents run only after the person allowed them, once, on a card.
    try:
        from .. import agent_permissions

        refusal = agent_permissions.guard(name, arguments, cancel_event)
    except Exception:
        refusal = None
    if refusal:
        return refusal
    result = _execute_routed(name, arguments, cancel_event, info)
    _log_command(name, info, result, started)
    return result


def _log_command(name: str, info: dict, result: str, started: float) -> None:
    # Command log hook. Lives HERE because execute() is the single choke point
    # every tool call funnels through (core._execute_call → here), and the
    # route it computes is the ground truth for WHERE the call ran — so the
    # log's scope is what actually happened, not something inferred later.
    #   device scope: ran on the user's Mac, OR was meant to (a refusal for a
    #                 device/either tool: the user should still SEE "aanya tried
    #                 to run X on your Mac but no device is connected").
    #   server scope: everything else that ran on this box.
    # Never allowed to break a tool call.
    try:
        if name == "get_tool_schema":
            return  # bookkeeping noise
        from .. import command_log

        if "route" not in info:
            if info.get("confirm"):
                # Held for the person's go-ahead: worth a line in their log.
                command_log.record(
                    scope=command_log.SCOPE_SERVER, tool=name, status="asked",
                    args_preview=", ".join(f"{k}={v}" for k, v in (info.get("args") or {}).items()),
                    summary=f"Asked you first: aanya wanted to {info['confirm']}",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            return  # unknown tool / invalid args — nothing ran

        route = info["route"]
        runs_on = info.get("runs_on", "server")
        where = info.get("where", "auto")
        is_device = route.mode == "device" or (
            route.mode == "refuse" and (runs_on in {"device", "either"} or where == "device")
        )
        if route.mode == "refuse":
            status = "refused"
        else:
            text = (result or "").lstrip() if isinstance(result, str) else ""
            status = "error" if text.startswith(("error:", "refused:")) else "ok"
        device = route.device if route.mode == "device" else None
        source = None
        try:
            from .. import ui

            label = ui.current_label()
            if label:
                source = f"task:{label[0]}:{label[1]}"
        except Exception:
            pass
        args = info.get("args") or {}
        from .. import plain_log

        scope = command_log.SCOPE_DEVICE if is_device else command_log.SCOPE_SERVER
        command_log.record(
            scope=scope,
            tool=name,
            status=status,
            args_preview=", ".join(f"{k}={v}" for k, v in args.items()),
            summary=plain_log.summarize(name, args, status, scope, getattr(device, "name", None)),
            duration_ms=int((time.monotonic() - started) * 1000),
            device_id=getattr(device, "device_id", None),
            device_name=getattr(device, "name", None),
            source=source,
        )
    except Exception:
        pass


def _apply_aliases(tool: Tool, arguments: dict) -> tuple[dict, list[str]]:
    """Rename aliased parameter names to their canonical ones. Returns the new
    arguments and a list of 'alias→canonical' notes (empty when nothing moved)."""
    aliases = getattr(tool, "aliases", None) or {}
    if not aliases or not arguments:
        return arguments, []
    props = (tool.schema().get("parameters") or {}).get("properties") or {}
    out = dict(arguments)
    notes = []
    for wrong, right in aliases.items():
        if wrong in out and wrong not in props and right in props and out.get(right) is None:
            out[right] = out.pop(wrong)
            notes.append(f"'{wrong}' is called '{right}' on {tool.name}")
    return out, notes


def _with_note(result: str, note: str) -> str:
    """Attach a correction note so the model sees the real parameter shape,
    without hiding an error:/refused: prefix callers key on."""
    if result.startswith("error:") or result.startswith("refused:"):
        return f"{result}\n[note: {note}]"
    return f"[note: {note}]\n{result}"


def _execute_routed(name: str, arguments: dict, cancel_event, info: dict, _depth: int = 0) -> str:
    try:
        tool = _REGISTRY[name]
    except KeyError:
        return f"error: unknown tool '{name}'"
    # A call that merely used an aliased parameter name is corrected and run,
    # not bounced — the correction is reported in the result so the right name
    # is learned at the point of use.
    arguments, alias_notes = _apply_aliases(tool, dict(arguments or {}))
    # Shared-server policy (production, non-owner): refuse a tool that acts on
    # the server itself BEFORE validation/routing, so it never reaches a
    # handler. Returns None in dev and for the owner. See tools/policy.py.
    from . import policy as _policy

    denied = _policy.refusal(tool, arguments)
    if denied is not None:
        info["policy"] = "refused"
        return denied
    validation_error = _validate_arguments(name, tool, arguments)
    if validation_error is not None:
        repair = getattr(tool, "repair", None)
        if repair is not None and _depth == 0:
            try:
                fixed = repair(dict(arguments or {}))
            except Exception:
                fixed = None
            if fixed:
                target, new_args, note = fixed
                target_tool = _REGISTRY.get(target)
                if target_tool is not None and _validate_arguments(target, target_tool, new_args) is None:
                    info["redirected_from"] = name
                    result = _execute_routed(target, new_args, cancel_event, info, _depth=1)
                    return _with_note(result, f"redirected: {note}")
        return validation_error
    # Device routing — the ONE choke point every tool call already funnels
    # through (core._execute_call → here). Decide local vs device vs refuse
    # BEFORE the handler runs, so a Mac-intended call can never silently
    # execute on the server. `where` is an optional routing hint the model
    # may pass; handlers do not declare it, so it is popped here.
    call_args = dict(arguments or {})
    # Outward / irreversible actions (send, publish, pay, delete) are put to
    # the person before they run — one rule here, not in the prompt. See
    # orchestrator/confirmations.py. Logged as status "asked".
    try:
        from .. import confirmations as _confirm

        held = _confirm.check(name, call_args)
    except Exception:
        held = None
    if held is not None:
        info["confirm"] = held[1]
        info["args"] = call_args
        return held[0]
    # Prose on its way out to a person (an email body, a post, a document) is
    # tidied first: orchestrator/humanise/auto.py. Only for app calls that send
    # or publish, and for documents she makes. The person's own words (text
    # that is in the request) are left as they are.
    try:
        from ..humanise import auto as _humanise_auto

        if _humanise_auto.mode() == "all":
            _go = False
            if name == "make_file":
                # Documents only: never a data or code file.
                _fn = str(call_args.get("filename") or "").lower()
                _go = _fn.endswith((".md", ".txt", ".docx", ".pdf", ".rtf", ".doc")) or "." not in _fn
            elif name == "composio_multi_execute_tool":
                _kind = _confirm.classify(name, call_args)
                _go = bool(_kind and _kind[0] in ("send", "publish"))
            if _go:
                import copy as _copy

                call_args = _humanise_auto.polish_outgoing(
                    _copy.deepcopy(call_args), _confirm.current_request())
    except Exception:
        pass
    # Outcome evals (orchestrator/evals): inside a sandbox a tool may be
    # stubbed or blocked; the call is recorded either way. One ContextVar read
    # when no sandbox is active.
    try:
        from ..evals import sandbox as _sandbox

        stubbed = _sandbox.intercept(name, call_args)
    except Exception:
        stubbed = None
    if stubbed is not None:
        info["args"] = call_args
        return stubbed
    props = (tool.schema().get("parameters") or {}).get("properties") or {}
    runs_on = (getattr(tool, "runs_on", None) or "server").strip().lower() or "server"
    where = "auto"
    if "where" in props or runs_on != "server":
        raw_where = call_args.pop("where", None)
        if raw_where is not None and str(raw_where).strip():
            where = str(raw_where).strip().lower()
    # `device` names one of the person's connected machines. It is a routing
    # choice like `where`, added to every device-purposed tool's schema
    # (Tool.schema), so it is taken out here unless the tool declares its own.
    route_args = call_args
    own_props = (tool.parameters or {}).get("properties") if isinstance(tool.parameters, dict) else None
    if runs_on != "server" and "device" not in (own_props or {}):
        target = call_args.pop("device", None)
        if target is not None and str(target).strip():
            route_args = {**call_args, "device": str(target).strip()}
    info["runs_on"] = runs_on
    info["where"] = where
    info["args"] = call_args
    try:
        from .. import device_routing

        route = device_routing.plan_route(
            tool, where=where, arguments=route_args
        )
        info["route"] = route
        if route.mode == "refuse":
            return route.message
        if route.mode == "device":
            return device_routing.execute_on_device(
                tool, call_args, route.device
            )
        # mode == "local" — fall through to the existing handler path.
    except Exception as exc:
        # Routing itself must never take down a tool call; surface the error
        # the same way a handler failure would, so the model can recover.
        return f"error: tool '{name}' failed: {exc}"
    try:
        if cancel_event is not None and _accepts_cancel_event(tool.handler):
            result = tool.handler(**call_args, cancel_event=cancel_event)
        else:
            result = tool.handler(**call_args)
    except Exception as exc:
        result = f"error: tool '{name}' failed: {exc}"
    if alias_notes:
        result = _with_note(result, "; ".join(alias_notes) + " — use the canonical name next time")
    return result
