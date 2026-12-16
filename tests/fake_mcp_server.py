"""Fake stdio MCP server for HTTP bridge tests.

Run as a subprocess by the bridge, exactly like the Unity relay:
    python tests/fake_mcp_server.py

Tools:
  get_status      read-only via server annotation hint
  config_readonly read-only only if listed in servers.json read_only_tools
  write_thing     not read-only; appends to $FAKE_MCP_STATE so tests can
                  prove whether (and when) it actually executed
  get_image       read-only; returns a tiny PNG
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer("fake")

# 1x1 transparent PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _record(entry: str) -> None:
    state = os.environ.get("FAKE_MCP_STATE")
    if state:
        with Path(state).open("a", encoding="utf-8") as fh:
            fh.write(entry + "\n")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_status() -> str:
    """Report fake server status."""
    return json.dumps({"status": "ok"})


@mcp.tool()
def config_readonly() -> str:
    """Read-only only through the bridge config allowlist."""
    return "config-readonly-result"


@mcp.tool()
def write_thing(value: str) -> str:
    """A write: records that it ran, so tests can check approval gating."""
    _record(f"write_thing:{value}")
    return f"wrote {value}"


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_image() -> Image:
    """Return a tiny PNG."""
    return Image(data=_PNG, format="png")


if __name__ == "__main__":
    mcp.run(transport="stdio")
