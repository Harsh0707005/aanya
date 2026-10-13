"""Three real gaps from one live deployment transcript.

1. A task manager-titled "Cursor: implement..." dispatched right after the
   user said "finish that with cursor" called claude_code instead. Traced:
   the worker's prompt is built from `request` alone (tasks.runner.dispatch ->
   core_run(task.request, ...)) — `title` is display-only. The dispatched
   request never named an agent, so the general default rule was the only
   signal, and it lost. A later dispatch worked only because its request text
   happened to mention "Cursor" while describing prior context.

2. The same deploy burned its turn budget on manual AWS SSM polling —
   generic_call(send_command) followed by 10-20+ manual
   get_command_invocation calls, each costing a full model round trip —
   despite ssm_run_command already existing to do exactly this internally in
   one call (built for a near-identical earlier incident; its own docstring
   describes this failure). Used correctly once for a trivial check, then
   abandoned for the real work.

3. SSH to the box was proven reachable mid-transcript (cursor_agent used it
   directly), but the deploy kept going through SSM's per-command API instead
   of a persistent terminal session over that connection.

None of these are runtime-testable end to end (they're LLM decisions), so
these tests pin the actual steering text the model reads, and the structural
fact (title never reaching the worker) directly.
"""

import inspect

from orchestrator.system_prompt import load_system_prompt
from orchestrator.tools import all_schemas, load_tools


# --------------------------------------------------------- fix 1: title vs request

def test_the_worker_prompt_is_built_from_request_only():
    """The structural fact the manager_addendum fix depends on: title genuinely
    never reaches core.run()."""
    from orchestrator.tasks import runner

    src = inspect.getsource(runner._run_task_body)
    assert "core_run(" in src, "expected core_run to be called"
    call = src[src.index("core_run(") :].split(")", 1)[0]
    assert "brief" in call, "expected the worker to be started with the brief"
    brief_lines = [ln.strip() for ln in src.splitlines() if ln.strip().startswith("brief =")]
    assert brief_lines and all("task.request" in ln for ln in brief_lines), (
        "the worker's brief must be built from task.request"
    )
    assert all("task.title" not in ln for ln in brief_lines) and "task.title" not in call, (
        "the worker must not receive task.title as part of its query"
    )


def test_manager_addendum_tells_the_manager_title_is_invisible_to_the_worker():
    prompt = load_system_prompt(manager=True)
    assert "invisible to the worker" in prompt
    assert "request" in prompt.split("invisible to the worker")[1][:400]


def test_manager_addendum_gives_the_concrete_agent_choice_example():
    prompt = load_system_prompt(manager=True)
    assert "cursor_agent" in prompt and "claude_code" in prompt
    assert "picked claude_code instead" in prompt or "picked `claude_code`" in prompt.replace("**", "")


# --------------------------------------------------------- fix 2: ssm_run_command steering

def test_aws_integration_steers_away_from_manual_ssm_polling():
    load_tools()
    schema = next(s for s in all_schemas() if s["name"] == "aws_integration")
    desc = schema["description"]
    assert "ssm_run_command" in desc
    assert "generic_call(service=ssm, operation=send_command)" in desc
    assert "get_command_invocation" in desc
    assert "round trip PER CHECK" in desc or "round trip per check" in desc.lower()


def test_timeout_seconds_documents_the_1_hour_ceiling_and_why_to_use_it():
    load_tools()
    schema = next(s for s in all_schemas() if s["name"] == "aws_integration")
    ts_desc = schema["parameters"]["properties"]["timeout_seconds"]["description"]
    assert "3600" in ts_desc
    assert "polling" in ts_desc.lower()


def test_ssm_run_command_actually_accepts_up_to_3600s():
    """The steering text promises a 3600s ceiling — confirm the real cap
    matches, so the guidance isn't telling the model something untrue."""
    import inspect as _inspect

    from orchestrator.tools import aws_integration

    src = _inspect.getsource(aws_integration._ssm_run)
    assert "3600" in src


# --------------------------------------------------------- fix 3: persistent session (SSH or SSM) once proven

def test_system_prompt_prefers_a_persistent_session_once_proven_reachable():
    """Generalized 2026-08-16: the original guidance only mentioned SSH, but
    plenty of real instances (this project's own aanya-server included) have
    no port 22 open at all and rely entirely on SSM — that's a different
    persistent-session mechanism (ssm_session_command + terminal), not a dead
    end, so the guidance must not be SSH-only."""
    prompt = load_system_prompt()
    anchor = "persistent access to a box is confirmed reachable"
    assert anchor in prompt
    assert "ONE persistent" in prompt
    assert "SSM" in prompt
    assert "ssm_session_command" in prompt
    assert "terminal" in prompt.split(anchor)[1][:400]


def test_the_persistent_session_guidance_names_the_actual_cost_difference():
    prompt = load_system_prompt()
    anchor = "persistent access to a box is confirmed reachable"
    section = prompt[prompt.index(anchor):]
    section = section[:1000]
    assert "round trip" in section
    assert "poll" in section.lower()
