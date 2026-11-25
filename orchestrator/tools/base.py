from dataclasses import dataclass
from typing import Callable


DEVICE_PARAM = {
    "type": "string",
    "description": (
        "Which connected machine to run this on, by name (see the connected devices list). "
        "Leave out for the computer the person is using."
    ),
}


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON schema for the tool's input
    handler: Callable[..., str]
    # Whether several calls to this tool (or a batch containing it) may execute
    # CONCURRENTLY. core.run runs the tool calls from one model response in
    # parallel, since they're independent by construction; a tool sets this
    # False to opt out and force that whole batch back to sequential.
    #
    # Set False when concurrent execution could corrupt something — a tool that
    # spawns a long autonomous agent mutating the workspace, does a
    # read-modify-write on shared state (read current values, then write back),
    # or drives a single exclusive resource (an interactive prompt, the screen).
    # Leave True for ordinary independent calls — fetching over HTTP, reading
    # files, querying an API — which is the common case and the whole point.
    # Declared per tool rather than listed in core.py deliberately: tools are
    # auto-discovered and can be machine-generated at runtime, so the core
    # cannot know their names in advance.
    parallel_safe: bool = True
    # The tool produces images or videos (a generator). Paths in its result are
    # attached to the chat turn so the user sees the media, not a file path.
    media_output: bool = False
    # Optional group name for tools that are DESIGNED TO BE USED TOGETHER —
    # e.g. every tool mounted from one MCP server (a browser session: navigate,
    # snapshot, click, type, select, upload...). Tool disclosure treats a family
    # as one unit: once any member earns a full parameter schema this turn, the
    # whole family gets one. Real incident: with 76 tools registered, only the
    # 3 most-used browser tools shipped their schemas; the other 5 the task
    # needed (select_option, wait_for, file_upload, type, evaluate) were sent
    # with EMPTY parameter lists, and every one of the 15 guessed-parameter
    # errors in that run was on exactly those tools. Declared per tool, like
    # parallel_safe, because tools are auto-discovered/machine-generated and
    # the core cannot know their names.
    family: str | None = None
    # Where this tool's PURPOSE lives, for the brain/hands device-routing
    # layer (orchestrator/device_routing.py). Declared per tool for the same
    # reason as parallel_safe/family: tools are auto-discovered and can be
    # machine-generated, so the core cannot know their names in advance.
    #
    #   "server"  — every existing tool's default. Stays on the aanya process
    #               regardless of whether a Mac is connected. Behaviour
    #               unchanged.
    #   "device"  — purpose is the user's own machine (macOS-only or
    #               local-machine-only: screen, desktop AX, local Contacts /
    #               WhatsApp / Teams DBs, native notifications). When the
    #               brain is remote and no Mac is connected, the call is
    #               REFUSED — never silently executed on the server.
    #   "either"  — meaningful on both; the user's Mac is preferred when a
    #               device is connected (run_shell / terminal).
    #
    # `bridgeable` is the second half of the same decision, for the LEGACY
    # reverse-SSH shell bridge only: True means that bridge can carry this call
    # (run_shell and terminal action='run'). The app-native device link instead
    # gates on the capabilities the Mac advertises in its hello frame — a tool
    # name, or `family:<name>` covering every tool that shares a `family` — and
    # finishes each Mac-purposed tool with a device_exec executor (the Mac
    # captures/reads/browses, the brain analyses). A device-purpose tool the
    # connected device cannot carry is refused with a clear "nothing was run on
    # the server" message rather than degraded.
    runs_on: str = "server"  # "server" | "device" | "either"
    bridgeable: bool = False
    # Parameter-name ALIASES: {wrong_name: canonical_name}. When a call arrives
    # with an alias and not the canonical name, the registry renames it and
    # runs the call, telling the model the right name in the result — instead
    # of bouncing a working call for a spelling the schema does not use. For
    # the names models actually reach for (file_path→path, id→task_id,
    # q→query, instruction→prompt). Declared per tool, like parallel_safe:
    # tools are auto-discovered, so the core cannot know them in advance.
    aliases: dict | None = None
    # REPAIR hook: called only when a call FAILS validation, with the raw
    # arguments. May return (target_tool_name, new_arguments, note) to run a
    # different-but-equivalent call instead (e.g. run_shell(timeout_seconds=…)
    # really means terminal(action="run", …)), or None to let the validation
    # error stand. The note is shown to the model so it learns the real shape.
    repair: Callable[[dict], tuple | None] | None = None
    # A device tool whose target can also live on the brain: called with the
    # call's arguments, returns True when THIS call is about something on the
    # brain itself (a file in the caller's own server workspace), so it runs
    # here instead of being sent to the person's computer. The hook does its
    # own confinement. Declared per tool, like parallel_safe.
    local_when: Callable[[dict], bool] | None = None
    # Outside products this tool hands its work to ("Cursor", "Claude Code").
    # How aanya is built is private, so a person other than the owner is never
    # told these names: a reply that says she used one is reworded to
    # `plain_name` (public_surface.scrub_answer reads both from the registry).
    # Declared here so a new backend is hidden by declaring it, not by editing
    # a word list somewhere else.
    backed_by: tuple = ()
    plain_name: str | None = None

    def schema(self) -> dict:
        """Canonical, provider-agnostic shape. Each adapter converts this to
        its own API's tool format."""
        params = self.parameters
        if self.runs_on in ("device", "either") and isinstance(params, dict):
            props = params.get("properties")
            if isinstance(props, dict) and "device" not in props:
                # Every tool that can run on a person's machine can be pointed
                # at one of them by name. The registry takes `device` out
                # before the handler runs (tools/registry.py).
                params = {**params, "properties": {**props, "device": DEVICE_PARAM}}
        return {
            "name": self.name,
            "description": self.description,
            "parameters": params,
        }
