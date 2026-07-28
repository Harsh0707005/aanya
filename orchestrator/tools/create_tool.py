from pathlib import Path

from .base import Tool
from .cursor_agent import _cursor_agent
from .registry import register, registered_names

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "orchestrator" / "tools"
_TEMPLATE_PATH = _TOOLS_DIR / "read_file.py"
_VENV_PYTHON = _REPO_ROOT / ".venv" / "bin" / "python"


def _build_prompt(name: str, description: str, specification: str, example_requests: list[str]) -> str:
    template = _TEMPLATE_PATH.read_text()
    examples_block = "\n".join(f"{i}. {req}" for i, req in enumerate(example_requests, 1))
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
- `parameters` is a JSON Schema object of type "object" describing the arguments, with a "required" list — and the "required" list must be accurate: if your handler unconditionally needs a value to do anything useful, it belongs in "required", not left optional. A caller only has the schema to go on; an optional-looking parameter that's actually mandatory will get called incorrectly.
- If the tool takes no arguments, use an empty properties object and an empty required list.
- `Tool(...)` also accepts `parallel_safe` (defaults to True). Several tool calls from one model response are executed CONCURRENTLY, which is what makes fan-out fast — so leave the default for ordinary independent work (HTTP/API calls, reads, lookups). Pass `parallel_safe=False` ONLY if two calls running at the same time could corrupt something: the tool spawns a long autonomous agent or subprocess that mutates a shared workspace, does a read-modify-write on shared state (reads current values, then writes them back), or drives a single exclusive resource (an interactive prompt, the screen). Most tools should keep the default.
- If your handler spawns a subprocess that can run for more than a few seconds (a build, an install, another CLI agent), it should support cancellation: add an optional `cancel_event=None` parameter to the handler function (do NOT add it to the JSON parameters schema — it's runtime plumbing, never something the model passes). The caller may inject a `threading.Event`; poll `cancel_event.is_set()` periodically (e.g. every 0.25s in a small watchdog thread alongside your subprocess, not just at the top of the function) and kill the subprocess promptly if it's set, returning the literal string `"(cancelled)"` (not an `"error:"`/`"refused:"` string — that would be read as a failure, not a deliberate stop). Short/fast handlers don't need this at all.
- `description` is what the LLM reads to decide when to use the tool — make it clear and specific.
- Import `Tool` from `.base` and `register` from `.registry`, exactly as the template does.
- Multi-account or multi-resource integrations (OAuth accounts, boards, workspaces, etc.) MUST expose a live inventory action — conventionally `list_accounts` for named accounts, or `list_boards` / equivalent for resources — that discovers current state from env/tokens/API at call time. Never hardcode an account/resource list in the tool or its description; the orchestrator will call this action whenever the user asks what's available.

## The tool to build

- File path: `orchestrator/tools/{name}.py`
- Tool name (must match the `name=` in register and be a valid python module name): `{name}`
- Description (the `description=` value): {description}
- Behavior specification:
{specification}

## Concrete requests this tool must actually satisfy

These are the real (or representative) requests that prompted building this tool — not just an abstract capability description. Before you consider this done, walk through EACH one below and confirm your implementation actually handles it end-to-end. If satisfying one requires a capability you hadn't otherwise planned for — e.g. the spec talks about looking up one specific item, but an example here asks for "all of them" or "a list of everything" — add that as its own explicit action now. A tool that covers the abstract spec but misses one of these concrete examples is not done.

{examples_block}

## Scope: for an API/service integration, build comprehensive coverage — not just today's ask

If this tool integrates with an external API or service (a REST/HTTP API, a cloud platform, a SaaS product, etc.) — as opposed to a self-contained utility with no broader "service" behind it — do NOT limit it to only the specific action(s) implied by the example requests above. Research that service's actual API (its official docs; use web search if you need to) and implement the FULL set of its commonly-useful, reasonable operations for its main resource types: listing/getting/searching, creating/updating/deleting, and any other standard actions it exposes — not just the one narrow operation that happened to trigger this build right now. The example requests above are the MINIMUM bar to satisfy, not the ceiling on what to build.

Follow the same pattern this project already uses for other multi-action integrations: one tool, one `action` parameter (an enum of operation names) that dispatches to many operations, rather than a narrow single-purpose tool built one request at a time. The goal is that a future related request (e.g. "delete that", "update X", "list all Y", "search for Z") is already supported instead of needing this tool rebuilt or another one created.

Use judgement on "reasonable": cover the service's standard, documented capabilities for its main resource types — you don't need every obscure or rarely-used endpoint, but don't stop at just today's one action. If the service needs credentials, read them from clearly-named environment variables per this project's existing convention (never hardcode a secret or ask the user for its value in conversation).

This comprehensiveness requirement does NOT apply to a simple, self-contained utility with no external API/service behind it (e.g. a text/encoding transform, a local file operation) — for those, the example requests above already define the right scope.

## Requirements

1. Create `orchestrator/tools/{name}.py` implementing the tool per the contract above.
2. DEPENDENCIES — strongly prefer the Python standard library (e.g. use `urllib.request` for HTTP, not `requests`; `json`, `hashlib`, `datetime`, etc.). Do NOT add a third-party package if the standard library can do the job. Only if a third-party package is genuinely required:
   a. Add it to the `dependencies` array in `{_REPO_ROOT}/pyproject.toml` (this is the ONE existing file you may edit, and only for this purpose).
   b. Install it into this project's virtualenv: `{_VENV_PYTHON} -m pip install <package>`.
   A tool that imports a package which isn't recorded in pyproject.toml is broken — it will silently fail to load whenever the virtualenv is rebuilt. Recording the dependency is mandatory, not optional.
3. Create a test at `orchestrator/tools/tests/test_{name}.py` that imports the handler function directly and includes at least one case per concrete request above (not just generic happy-path cases), PLUS at least one case per additional action you built for comprehensive coverage per the Scope section above, asserting on the returned string. Also create `orchestrator/tools/tests/__init__.py` if it does not exist. Keep tests hermetic — use temp files/dirs, avoid network or external state unless the tool's entire purpose requires it.
4. Before running tests, re-read the "Concrete requests" section above one more time and confirm your action list actually covers each one — add anything missing now, not after.
5. Run the test and make it pass, using this project's virtualenv:
   `{_VENV_PYTHON} -m pytest orchestrator/tools/tests/test_{name}.py -q`
   Iterate until it passes.
6. Besides the pyproject.toml dependency edit allowed in step 2, do NOT modify any other existing files. Tools are auto-discovered from the folder, so you otherwise only ADD your new tool file and its test. Do not touch `__init__.py`, `registry.py`, `base.py`, `core.py`, `cursor_agent.py`, or any provider file.
7. When done, briefly report what you built, which concrete request each action maps to, whether you added any dependency, and confirm the test passed.
"""


def _create_tool(name: str, description: str, specification: str, example_requests: list[str]) -> str:
    name = name.strip()
    if not name.isidentifier():
        return f"error: '{name}' is not a valid tool/module name (must be a valid Python identifier)"
    if not example_requests:
        return "error: at least one example_requests entry is required — the specific request that prompted building this tool"

    # Guard: never rebuild an existing tool from scratch. create_tool is only
    # for brand-NEW tools. If a tool with this name already exists, the caller
    # wants to CHANGE it (refactor, add/adjust an action, change its env-var
    # scheme, fix a bug) — that must go through cursor_agent editing the
    # existing file, which is faster, cheaper, and preserves the working code.
    if name in registered_names():
        return (
            f"refused: a tool named '{name}' already exists — do NOT rebuild it with create_tool. "
            f"To change, extend, refactor, or fix it, use the cursor_agent tool to edit the existing "
            f"file orchestrator/tools/{name}.py (pass workspace='{_REPO_ROOT}') with a precise "
            f"description of the change. create_tool is only for building a tool that does not exist yet."
        )

    output = _cursor_agent(_build_prompt(name, description, specification, example_requests), workspace=str(_REPO_ROOT))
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
            "This is ONLY for a tool that does not exist yet: to change, refactor, extend, or fix a tool "
            "that already exists, use cursor_agent to edit its file instead — create_tool will refuse a "
            "name that is already registered. "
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
                    "description": "Detailed spec of the tool's behavior: what it should do, its input parameters (names, types, meaning), what string it returns, and important edge cases. If this is an API/service integration, do NOT scope it to only today's request — describe it as covering that service's full set of commonly-useful operations (list/get/search, create/update/delete, etc. for its main resource types), so related future requests don't need a rebuild. (The build itself is also separately instructed to research and cover the service comprehensively, but a broader specification here helps it build the right thing.)",
                },
                "example_requests": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "1-3 concrete example requests, ideally close to the user's own words, that this tool "
                        "must actually be able to satisfy. ALWAYS include the specific request that made you "
                        "decide to build this tool right now — not a paraphrase or generalization of it. Add 1-2 "
                        "more plausible nearby requests if you can think of them (e.g. if the triggering request "
                        "was 'get board X's cards', also consider 'list all my boards' — don't build a tool that "
                        "only covers the one narrow case if related, equally-obvious cases exist). These are used "
                        "to verify the tool actually works for real use, not just an abstract spec."
                    ),
                },
            },
            "required": ["name", "description", "specification", "example_requests"],
        },
        handler=_create_tool,
        # Not concurrency-safe: builds a tool via a long agent run and mutates the tool registry.
        parallel_safe=False,
    )
)
