from orchestrator import core
from orchestrator.tools.registry import all_schemas


def test_manager_inline_tools_are_small_and_exclude_workers_tools():
    names = {s["name"] for s in all_schemas()}
    for t in ("run_shell", "web_search", "read_file", "cursor_agent"):
        assert t in names and t not in core.MANAGER_INLINE_TOOLS


def test_manager_refuses_a_work_tool_and_says_to_dispatch():
    class C:
        name = "run_shell"
        arguments = {"command": "ls"}
        raw_arguments = None

    out = core._execute_call(C(), excluded={"run_shell"})
    assert "start_task" in out and "manager" in out
