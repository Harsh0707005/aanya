"""A minimal, synchronous-facing client for MCP servers spoken over stdio.

Why this exists: aanya's tools are plain synchronous Python callables
(`Tool.handler`), but the ecosystem of ready-made capabilities — Playwright
for browsers, and the hundreds of other MCP servers people publish — speaks
MCP, an async JSON-RPC protocol over a subprocess's stdin/stdout. This bridges
the two so any MCP server can be mounted as ordinary aanya tools (see
tools/browser_mcp.py for the first one) instead of re-implementing each
capability by hand.

Design:
  - ONE background thread per server runs an asyncio loop that owns the
    subprocess and the MCP session. Handlers on any thread submit work to it
    and block on a Future. The session is never touched from another thread —
    the `mcp` SDK's transports are not thread-safe and the `async with`
    contexts must be entered and exited on the loop that created them.
  - Lazy: nothing is spawned until the first call. Tool registration at
    startup works off a checked-in schema cache (the mount module's job), so
    a process start costs nothing even if the server is never used.
  - Self-healing: if the subprocess dies (crash, killed, npx hiccup) the next
    call restarts it once and retries, instead of every later call failing.
  - Best-effort like the rest of this project: a server that can't start
    returns an `error: ...` string from each call, never an exception into the
    tool loop.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_DEFAULT_CALL_TIMEOUT = 120.0
_START_TIMEOUT = 60.0   # first start includes an `npx` download
_STOP_TIMEOUT = 5.0


@dataclass
class MCPToolSpec:
    name: str
    description: str
    input_schema: dict


@dataclass
class CallOutcome:
    text: str
    is_error: bool = False
    files: list[str] = field(default_factory=list)


class MCPServerError(RuntimeError):
    pass


class _Request:
    __slots__ = ("kind", "name", "arguments", "timeout", "future")

    def __init__(self, kind: str, name: str | None, arguments: dict | None, timeout: float):
        self.kind = kind
        self.name = name
        self.arguments = arguments
        self.timeout = timeout
        self.future: "asyncio.Future | None" = None


class MCPServer:
    """One stdio MCP server, started lazily, driven from a private thread."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        call_timeout: float = _DEFAULT_CALL_TIMEOUT,
    ):
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = env
        self.cwd = cwd
        self.call_timeout = call_timeout

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: "asyncio.Queue[_Request | None] | None" = None
        self._ready = threading.Event()
        self._dead = threading.Event()
        self._start_error: str | None = None
        self._tools: list[MCPToolSpec] = []
        atexit.register(self.stop)

    # ------------------------------------------------------------------ public

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._dead.is_set()

    def tools(self) -> list[MCPToolSpec]:
        """Live tool list from the server (starts it if needed)."""
        self._ensure_started()
        return list(self._tools)

    def call(self, name: str, arguments: dict | None = None, timeout: float | None = None) -> CallOutcome:
        """Call a tool. Returns a CallOutcome; never raises for server-side
        failures (those come back as is_error=True). Raises MCPServerError only
        if the server cannot be started at all."""
        arguments = arguments or {}
        timeout = timeout or self.call_timeout
        # One restart-and-retry if the server died underneath us.
        for attempt in (1, 2):
            self._ensure_started()
            try:
                return self._submit("call", name, arguments, timeout)
            except MCPServerError as exc:
                if attempt == 2 or not self._dead.is_set():
                    raise
                print(
                    f"[mcp:{self.name}] server died ({exc}); restarting once",
                    file=sys.stderr,
                )
                self.stop()

    def stop(self) -> None:
        with self._lock:
            loop, queue, thread = self._loop, self._queue, self._thread
            self._loop = self._queue = self._thread = None
            self._ready.clear()
        if loop is not None and queue is not None and thread is not None and thread.is_alive():
            try:
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except RuntimeError:
                pass
            thread.join(_STOP_TIMEOUT)
        self._tools = []

    # ---------------------------------------------------------------- internal

    def _ensure_started(self) -> None:
        if self.running and self._ready.is_set():
            return
        with self._lock:
            if self.running and self._ready.is_set():
                return
            self._dead.clear()
            self._ready.clear()
            self._start_error = None
            self._thread = threading.Thread(
                target=self._thread_main, name=f"mcp-{self.name}", daemon=True
            )
            self._thread.start()
        if not self._ready.wait(_START_TIMEOUT):
            self._dead.set()
            raise MCPServerError(f"{self.name}: server did not start within {_START_TIMEOUT:.0f}s")
        if self._start_error:
            self._dead.set()
            raise MCPServerError(f"{self.name}: {self._start_error}")

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except Exception as exc:  # noqa: BLE001 — report, never propagate into a thread death
            self._start_error = self._start_error or str(exc)
        finally:
            self._dead.set()
            self._ready.set()  # unblock a waiter if we failed before signalling
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = dict(os.environ)
        if self.env:
            env.update(self.env)
        params = StdioServerParameters(command=self.command, args=self.args, env=env, cwd=self.cwd)
        self._queue = asyncio.Queue()
        try:
            async with stdio_client(params, errlog=sys.stderr) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), _START_TIMEOUT)
                    listed = await asyncio.wait_for(session.list_tools(), _START_TIMEOUT)
                    self._tools = [
                        MCPToolSpec(
                            name=t.name,
                            description=t.description or "",
                            input_schema=_attr(t, "input_schema", "inputSchema") or {"type": "object", "properties": {}},
                        )
                        for t in listed.tools
                    ]
                    self._ready.set()
                    while True:
                        req = await self._queue.get()
                        if req is None:
                            return
                        try:
                            result = await asyncio.wait_for(
                                session.call_tool(req.name, req.arguments), req.timeout
                            )
                            outcome = _flatten(result)
                        except asyncio.TimeoutError:
                            outcome = CallOutcome(
                                text=f"error: {req.name} timed out after {req.timeout:.0f}s",
                                is_error=True,
                            )
                        except Exception as exc:  # noqa: BLE001
                            outcome = CallOutcome(text=f"error: {_exc_text(exc)}", is_error=True)
                        if req.future is not None and not req.future.done():
                            req.future.set_result(outcome)
        except Exception as exc:  # noqa: BLE001
            self._start_error = f"could not start `{self.command} {' '.join(self.args)}`: {exc}"
            raise

    def _submit(self, kind: str, name: str, arguments: dict, timeout: float) -> CallOutcome:
        loop, queue = self._loop, self._queue
        if loop is None or queue is None or self._dead.is_set():
            raise MCPServerError(f"{self.name}: server is not running")
        req = _Request(kind, name, arguments, timeout)
        done = threading.Event()
        holder: dict[str, Any] = {}

        def _enqueue():
            req.future = loop.create_future()
            req.future.add_done_callback(lambda f: (holder.__setitem__("result", f), done.set()))
            queue.put_nowait(req)

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError as exc:
            raise MCPServerError(f"{self.name}: event loop closed ({exc})")
        # Generous outer wait: the inner asyncio.wait_for enforces the real
        # timeout; this only guards against the loop dying mid-call.
        deadline = time.monotonic() + timeout + 10
        while not done.wait(0.25):
            if self._dead.is_set() or time.monotonic() > deadline:
                raise MCPServerError(f"{self.name}: server died during call to {name}")
        fut = holder["result"]
        if fut.cancelled():
            raise MCPServerError(f"{self.name}: call to {name} was cancelled")
        return fut.result()


def _attr(obj: Any, *names: str) -> Any:
    for n in names:
        v = getattr(obj, n, None)
        if v is not None:
            return v
    return None


def _exc_text(exc: BaseException) -> str:
    """The exception's message plus the one it wraps. The MCP SDK raises a
    generic "Error executing tool X" around the server's real reason, which
    is the part the model (and a person reading the log) needs."""
    parts: list[str] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(parts) < 4:
        seen.add(id(cur))
        text = str(cur).strip()
        if text and all(text not in p for p in parts):
            parts.append(text)
        cur = cur.__cause__ or cur.__context__
    return ": ".join(parts) or type(exc).__name__


def _flatten(result: Any) -> CallOutcome:
    """Reduce an MCP CallToolResult to text + any files it produced.

    Image/binary blocks are written to disk and referred to by path, because
    handlers return strings and most providers here are text-only anyway.
    """
    is_error = bool(_attr(result, "is_error", "isError") or False)
    parts: list[str] = []
    files: list[str] = []
    for block in _attr(result, "content") or []:
        btype = _attr(block, "type") or ""
        if btype == "text":
            parts.append(str(_attr(block, "text") or ""))
        elif btype in ("image", "audio"):
            path = _save_blob(block)
            if path:
                files.append(path)
                parts.append(f"[{btype} saved to {path}]")
        elif btype == "resource":
            res = _attr(block, "resource")
            text = _attr(res, "text") if res is not None else None
            if text:
                parts.append(str(text))
            else:
                parts.append(f"[resource {_attr(res, 'uri') or ''}]")
        else:
            parts.append(f"[{btype or 'unknown'} block]")
    text = "\n".join(p for p in parts if p).strip()
    if is_error:
        # Normalize to the lowercase `error: …` prefix every other aanya tool
        # uses — core's failure detection and the terminal's red ✗ line both
        # key on exactly that. Servers phrase it their own way ("Error
        # executing tool x: …"), so strip any leading variant first.
        body = text or "tool reported an error"
        if body[:6].lower() == "error:":
            body = body[6:].lstrip()
        elif body[:5].lower() == "error" and (len(body) == 5 or body[5] in " -"):
            body = body[5:].lstrip(" -")
        text = f"error: {body}"
    return CallOutcome(text=text, is_error=is_error, files=files)


def _save_blob(block: Any) -> str | None:
    import base64
    import uuid

    data = _attr(block, "data")
    if not data:
        return None
    mime = str(_attr(block, "mime_type", "mimeType") or "application/octet-stream")
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime, ".bin")
    out_dir = Path.home() / ".aanya" / "mcp_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{uuid.uuid4().hex}{ext}"
    try:
        path.write_bytes(base64.b64decode(data))
    except Exception:
        return None
    return str(path)
