from pathlib import Path

from .base import Tool
from .cursor_agent import _cursor_agent
from .registry import register, registered_names

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "orchestrator" / "tools"
_TEMPLATE_PATH = _TOOLS_DIR / "read_file.py"
_VENV_PYTHON = _REPO_ROOT / ".venv" / "bin" / "python"


def _build_prompt(name: str, description: str, specification: str) -> str:
    template = _TEMPLATE_PATH.read_text()
    return f"""\
You are extending a Python project: a self-extending LLM orchestrator located at {_REPO_ROOT}.

Your job is to create ONE NEW TOOL that the orchestrator's LLM can call. Follow the existing contract exactly.

## The tool contract

Every tool lives in its own file at `orchestrator/tools/<name>.py` and registers itself when the module is imported. Here is the complete, current pattern — the existing file `orchestrator/tools/read_file.py`:

```python
{template}
```

Rules the new tool MUST follow:
- Define a handler function that accepts the tool's parameters as keyword arguments and RETURNS A STRING (the text the LLM will see). Never return a non-string.
- Handle errors internally: catch exceptions and return them as a string starting with `error: ` — do NOT let the handler raise.
- Call `register(Tool(name=..., description=..., parameters=<JSON Schema dict>, handler=<your function>))` at module level (top level, runs on import).
- `parameters` is a JSON Schema object of type "object" describing the arguments, with a "required" list. If the tool takes no arguments, use an empty properties object and an empty required list.
- `description` is what the LLM reads to decide when to use the tool — make it clear and specific.
- Import `Tool` from `.base` and `register` from `.registry`, exactly as the template does.

## The tool to build

- File path: `orchestrator/tools/{name}.py`
- Tool name (must match the `name=` in register and be a valid python module name): `{name}`
- Description (the `description=` value): {description}
- Behavior specification:
{specification}

## Requirements

1. Create `orchestrator/tools/{name}.py` implementing the tool per the contract above.
2. DEPENDENCIES — strongly prefer the Python standard library (e.g. use `urllib.request` for HTTP, not `requests`; `json`, `hashlib`, `datetime`, etc.). Do NOT add a third-party package if the standard library can do the job. Only if a third-party package is genuinely required:
   a. Add it to the `dependencies` array in `{_REPO_ROOT}/pyproject.toml` (this is the ONE existing file you may edit, and only for this purpose).
   b. Install it into this project's virtualenv: `{_VENV_PYTHON} -m pip install <package>`.
   A tool that imports a package which isn't recorded in pyproject.toml is broken — it will silently fail to load whenever the virtualenv is rebuilt. Recording the dependency is mandatory, not optional.
3. Create a test at `orchestrator/tools/tests/test_{name}.py` that imports the handler function directly, calls it with representative inputs, and asserts on the returned string. Also create `orchestrator/tools/tests/__init__.py` if it does not exist. Keep tests hermetic — use temp files/dirs, avoid network or external state unless the tool's entire purpose requires it.
4. Run the test and make it pass, using this project's virtualenv:
   `{_VENV_PYTHON} -m pytest orchestrator/tools/tests/test_{name}.py -q`
   Iterate until it passes.
5. Besides the pyproject.toml dependency edit allowed in step 2, do NOT modify any other existing files. Tools are auto-discovered from the folder, so you otherwise only ADD your new tool file and its test. Do not touch `__init__.py`, `registry.py`, `base.py`, `core.py`, `cursor_agent.py`, or any provider file.
6. When done, briefly report what you built, whether you added any dependency, and confirm the test passed.
"""


def _create_tool(name: str, description: str, specification: str) -> str:
    name = name.strip()
    if not name.isidentifier():
        return f"error: '{name}' is not a valid tool/module name (must be a valid Python identifier)"

    output = _cursor_agent(_build_prompt(name, description, specification), workspace=str(_REPO_ROOT))
    if output.startswith("error:"):
        return f"error: tool build failed before registration: {output}"

    import importlib

    from . import load_tools

    before = registered_names()

    # Import the expected new module directly first, so a broken generated
    # file surfaces its exact error to the caller (load_tools swallows import
    # errors to keep other tools loading). Then load_tools() as a fallback in
    # case cursor named the module something other than `name`.
    target_module = f"{__package__}.{name}"
    try:
        importlib.import_module(target_module)
    except ModuleNotFoundError as exc:
        # Only treat "our target file simply doesn't exist" as recoverable
        # (cursor may have named it differently — load_tools will find it).
        # A ModuleNotFoundError for some OTHER module means the tool file
        # exists but its own imports are broken — surface that.
        if exc.name != target_module:
            return (
                f"error: cursor reported completion but the new tool '{name}' has a broken import: "
                f"{exc}. Cursor's report:\n{output}"
            )
    except Exception as exc:
        return (
            f"error: cursor reported completion but the new tool '{name}' failed to import: "
            f"{exc}. The generated file likely has an error. Cursor's report:\n{output}"
        )

    load_tools()
    newly_registered = sorted(registered_names() - before)

    if name in registered_names() and (name in newly_registered or not newly_registered):
        return (
            f"Successfully built, tested, and registered new tool '{name}'. "
            f"It is now available to call immediately to fulfill the user's request.\n\n"
            f"Build report:\n{output}"
        )
    if newly_registered:
        return (
            f"A new tool was registered under name(s) {newly_registered}, though '{name}' was expected. "
            f"Use the actual registered name. Build report:\n{output}"
        )
    return (
        f"error: cursor finished but no new tool registered — it likely did not follow the contract "
        f"(missing register(...) call, wrong file location, or an import error). Cursor's report:\n{output}"
    )


register(
    Tool(
        name="create_tool",
        description=(
            "Build a brand-new, permanent tool for yourself when NO existing tool can fulfill a "
            "request and the needed capability is a reusable one worth having as a first-class tool "
            "(for example a new API/service integration, or a reusable utility you'll want again). "
            "This delegates to Cursor to write the tool's code, write and run a test for it, and "
            "register it into this orchestrator's codebase; on success the new tool becomes available "
            "to call immediately and on every future run. Do NOT use this for one-off questions you "
            "can just answer, or for tasks an existing tool (like cursor_agent) already handles well. "
            "After successfully creating a tool, call it to actually complete the user's original request."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "snake_case name for the new tool; also its module filename and registered name. Must be a valid Python identifier.",
                },
                "description": {
                    "type": "string",
                    "description": "The description the new tool will expose to the LLM — what it does and when to use it. Make it clear and specific.",
                },
                "specification": {
                    "type": "string",
                    "description": "Detailed spec of the tool's behavior: what it should do, its input parameters (names, types, meaning), what string it returns, and important edge cases.",
                },
            },
            "required": ["name", "description", "specification"],
        },
        handler=_create_tool,
    )
)
