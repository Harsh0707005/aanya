"""A tool edited at runtime must take effect without a restart.

create_tool always worked, because a brand-new module is a fresh import. An
EDITED module was not: importlib.import_module returns the sys.modules cache
without re-executing, so a fix on disk stayed invisible to the running process.

Measured on a real task. After cursor_agent correctly added "move card" and
"mark done" to the Trello tool, the running process still had the old code —
so the call failed with "unknown parameter", the retry hit the old handler,
and aanya then spent two investigation steps and a 79-second three-provider
consult working out how to escape her own runtime before falling back to a
subprocess. About 85 seconds and 7 model round trips, all after the work was
already done correctly on disk.
"""

import time
from pathlib import Path

import pytest

from orchestrator.tools import all_schemas, execute, load_tools
from orchestrator.tools.registry import _REGISTRY

_PROBE = Path(__file__).resolve().parents[1] / "hotreload_probe.py"


def _write(handler_body: str, properties: str = "{}") -> None:
    _PROBE.write_text(
        "from .base import Tool\n"
        "from .registry import register\n\n"
        f"def _h(**kw):\n    {handler_body}\n\n"
        "register(Tool(name='hotreload_probe', description='probe',\n"
        f"              parameters={{'type':'object','properties':{properties},'required':[]}},\n"
        "              handler=_h))\n"
    )
    # Filesystem mtime resolution is coarse enough that two writes in the same
    # instant can look identical; the reload decision is mtime-based.
    time.sleep(0.02)


@pytest.fixture
def probe():
    yield
    _PROBE.unlink(missing_ok=True)
    _REGISTRY.pop("hotreload_probe", None)
    load_tools()


def test_an_edited_tool_takes_effect_without_a_restart(probe):
    _write("return 'OLD'")
    load_tools()
    assert execute("hotreload_probe", {}) == "OLD"

    _write("return 'NEW'")
    load_tools()
    assert execute("hotreload_probe", {}) == "NEW", "edit did not take effect"


def test_a_new_parameter_becomes_callable_in_the_same_session(probe):
    """The exact failure: cursor added a parameter, and the call was rejected
    as 'unknown parameter' because the cached schema had not changed."""
    _write("return 'OLD'")
    load_tools()
    assert "error" in execute("hotreload_probe", {"mode": "x"}).lower()

    _write("return f\"NEW mode={kw.get('mode')}\"", "{'mode':{'type':'string'}}")
    load_tools()
    schema = next(s for s in all_schemas() if s["name"] == "hotreload_probe")
    assert "mode" in schema["parameters"]["properties"]
    assert execute("hotreload_probe", {"mode": "x"}) == "NEW mode=x"


def test_a_broken_edit_leaves_the_working_version_registered(probe):
    """Removing a tool mid-session because someone saved a half-finished file
    would be far worse than briefly running the previous version."""
    _write("return 'GOOD'")
    load_tools()
    _PROBE.write_text("def broken( \n")
    time.sleep(0.02)
    load_tools()
    assert execute("hotreload_probe", {}) == "GOOD"


def test_an_unchanged_module_is_not_re_executed(probe):
    """This runs every turn, so an unchanged tool must cost a stat() and
    nothing more — re-running module-level code repeatedly would be wasteful
    and could have side effects."""
    _PROBE.write_text(
        "from .base import Tool\n"
        "from .registry import register\n"
        "import orchestrator.tools.tests.test_tool_hot_reload as t\n"
        "t.IMPORTS += 1\n\n"
        "register(Tool(name='hotreload_probe', description='probe',\n"
        "              parameters={'type':'object','properties':{},'required':[]},\n"
        "              handler=lambda **kw: 'ok'))\n"
    )
    time.sleep(0.02)
    global IMPORTS
    IMPORTS = 0
    load_tools()
    assert IMPORTS == 1
    for _ in range(5):
        load_tools()
    assert IMPORTS == 1, f"module re-executed {IMPORTS} times without changing"


IMPORTS = 0


def test_core_refreshes_tools_every_turn():
    """The reload is useless if nothing calls it during a run — the tool list
    is rebuilt each turn, which is where a mid-run edit gets picked up."""
    import inspect

    from orchestrator import core

    assert "load_tools()" in inspect.getsource(core._build_tool_list)
