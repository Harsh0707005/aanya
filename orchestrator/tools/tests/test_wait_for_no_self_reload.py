"""A real deadlock from live use: after editing panel.py (a HUD icon fix), a
background task called wait_for(check="ps -p <old pid>", expect="dead") to
confirm the reload took effect. But the reloader deliberately defers
restarting for as long as the task counts as busy (no cap since 2026-08-16),
so the old pid can never die while that exact wait_for call is the thing
keeping the task busy — a guaranteed hang, not a slow check. wait_for's own
LLM-based extension logic then kept judging "still looks like normal
progress" (the pid staying alive is indistinguishable from a slow boot) and
extended repeatedly instead of failing fast, so the task churned for minutes.

Not runtime-testable end to end (it's an LLM decision not to attempt this
pattern in the first place), so these tests pin the actual steering text —
in the tool description the model reads before calling it, and in the base
system prompt — plus the structural fact that the reload defer has no cap.
"""

import inspect

from orchestrator.system_prompt import load_system_prompt
from orchestrator.tools import all_schemas, load_tools


def test_wait_for_schema_warns_against_polling_its_own_process_restart():
    load_tools()
    schemas = {s["name"]: s for s in all_schemas()}
    desc = schemas["wait_for"]["description"].lower()
    assert "reload" in desc or "restart" in desc
    assert "pid" in desc or "process" in desc
    assert "defer" in desc


def test_system_prompt_tells_it_not_to_wait_for_its_own_reload():
    prompt = load_system_prompt()
    assert "wait or poll for the running aanya process itself to restart" in prompt
    marker = "wait or poll for the running aanya process itself to restart"
    tail = prompt.split(marker, 1)[1][:800]
    assert "defer" in tail
    assert "wait_for" in tail


def test_reloader_defer_has_no_cap_confirming_the_hazard_is_real():
    """Structural fact behind the guidance above: the reloader's restart
    defer loop has nothing that forces a restart through while the process
    still reports busy, so a self-referential wait genuinely never resolves
    on its own."""
    from orchestrator import reloader

    src = inspect.getsource(reloader)
    assert "No cap on how long a restart defers" in src
    # run_reloader's real signature no longer accepts a defer cap — the old
    # parameter is only mentioned in a historical comment now, not live code.
    sig = inspect.signature(reloader.run_reloader)
    assert "max_defer_s" not in sig.parameters
