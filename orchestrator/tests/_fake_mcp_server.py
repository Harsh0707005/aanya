"""A tiny stdio MCP server for hermetic tests of orchestrator.mcp_client.

Run as a subprocess by the tests (never imported by the tool loader — the
leading underscore keeps load_tools() away from it, and it lives under
tests/ which the loader skips anyway).

Tools:
  echo(text)      -> "echo: <text>"
  boom()          -> raises, so the result comes back flagged as an error
  slow(seconds)   -> sleeps, for timeout tests
  picture()       -> returns an image block (a 1x1 PNG) to exercise file saving
"""

from __future__ import annotations

import asyncio
import base64

from mcp.server.mcpserver import MCPServer, Image
from mcp.server.mcpserver.exceptions import ToolError

server = MCPServer("fake-for-tests")

_PNG_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@server.tool()
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo: {text}"


@server.tool()
def boom() -> str:
    """Always fails."""
    # A ToolError carries its message to the client; the SDK (mcp 2.x) masks
    # any other exception as "Error executing tool boom".
    raise ToolError("kaboom")


@server.tool()
async def slow(seconds: float) -> str:
    """Sleep then return."""
    await asyncio.sleep(seconds)
    return f"slept {seconds}"


@server.tool()
def picture() -> Image:
    """Return a 1x1 PNG."""
    return Image(data=_PNG_1x1, format="png")


if __name__ == "__main__":
    server.run("stdio")
