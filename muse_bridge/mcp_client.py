"""Connection to a stdio MCP server (originally the official Unity MCP relay).

The HTTP bridge (muse_bridge.http_bridge) reuses this client for every server
in config/servers.json, not just Unity; `MCPClient` below is the generic name.
"""

from __future__ import annotations

import json
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "servers.json"


@dataclass
class ToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool


@dataclass
class ServerConfig:
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    read_only_tools: set[str] = field(default_factory=set)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "ServerConfig":
        return cls(
            command=resolve_command(raw["command"]),
            args=list(raw.get("args", [])),
            env=dict(raw.get("env", {})),
            read_only_tools=set(raw.get("read_only_tools", [])),
        )

    @classmethod
    def load(cls, name: str = "unity", path: Path = CONFIG_PATH) -> "ServerConfig":
        return cls.from_raw(json.loads(path.read_text(encoding="utf-8"))[name])

    @classmethod
    def load_all(cls, path: Path = CONFIG_PATH) -> dict[str, "ServerConfig"]:
        """Every server in servers.json, in file order (HTTP bridge)."""
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {name: cls.from_raw(entry) for name, entry in raw.items()}


RELAY_DIR = Path.home() / ".unity" / "relay"
_PLATFORM_TOKENS = {"win32": ("win",), "darwin": ("mac", "osx", "darwin"), "linux": ("linux",)}


def resolve_command(command: str, relay_dir: Path = RELAY_DIR, platform: str | None = None) -> str:
    """Expand ~ and env vars; "auto" finds this OS's Unity relay in ~/.unity/relay/.

    Unity's AI package installs one relay binary per OS (relay_win.exe on Windows).
    Returns the best guess even if it doesn't exist, so errors name a real path.
    """
    if command != "auto":
        return os.path.expanduser(os.path.expandvars(command))
    import sys
    plat = platform or sys.platform
    tokens = next((t for key, t in _PLATFORM_TOKENS.items() if plat.startswith(key)), ())
    found = sorted(relay_dir.glob("relay_*")) if relay_dir.is_dir() else []
    for f in found:
        if any(tok in f.name.lower() for tok in tokens):
            return str(f)
    if found:
        return str(found[0])
    return str(relay_dir / ("relay_win.exe" if plat.startswith("win") else "relay"))


@dataclass
class CallOutcome:
    ok: bool
    content: Any = None
    error: str | None = None
    #: (mime_type, base64 data) for the bridge panel; Muse only gets a note.
    images: list[tuple[str, str]] = field(default_factory=list)
    #: True when the failure was transport/protocol, not the tool itself.
    #: The HTTP bridge uses this to drop and respawn a dead session; a tool
    #: error (is_error) leaves the session usable.
    transport_error: bool = False


class UnityMCP:
    """Async context manager: `async with UnityMCP(cfg) as mcp: ...`"""

    def __init__(self, config: ServerConfig):
        self.config = config
        self._stack = AsyncExitStack()
        self._session: ClientSession | None = None
        self.tools: dict[str, ToolInfo] = {}

    async def __aenter__(self) -> "UnityMCP":
        params = StdioServerParameters(
            command=self.config.command,
            args=self.config.args,
            env={**os.environ, **self.config.env},
        )
        read, write = await self._stack.enter_async_context(stdio_client(params))
        self._session = await self._stack.enter_async_context(ClientSession(read, write))
        await self._session.initialize()
        await self.refresh_tools()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()

    @property
    def connected(self) -> bool:
        return self._session is not None

    async def ping(self) -> bool:
        """Liveness check for a long-lived session (HTTP bridge)."""
        if self._session is None:
            return False
        try:
            await self._session.send_ping()
        except Exception:
            return False
        return True

    async def refresh_tools(self) -> dict[str, ToolInfo]:
        assert self._session
        result = await self._session.list_tools()
        self.tools = {}
        for t in result.tools:
            hint = bool(t.annotations and t.annotations.read_only_hint)
            self.tools[t.name] = ToolInfo(
                name=t.name,
                description=(t.description or "").strip(),
                input_schema=t.input_schema or {"type": "object"},
                # Config allowlist wins; the server's own hint is a fallback.
                read_only=t.name in self.config.read_only_tools or hint,
            )
        return self.tools

    async def call(self, tool: str, arguments: dict[str, Any]) -> CallOutcome:
        assert self._session
        try:
            result = await self._session.call_tool(tool, arguments)
        except Exception as e:  # transport / protocol failure
            return CallOutcome(ok=False, error=f"{type(e).__name__}: {e}", transport_error=True)
        parts = [_content_to_jsonable(c) for c in result.content]
        images = [(c.mime_type, c.data) for c in result.content if getattr(c, "type", None) == "image"]
        content = parts[0] if len(parts) == 1 else parts
        if result.is_error:
            return CallOutcome(ok=False, error=_as_text(content), images=images)
        return CallOutcome(ok=True, content=content, images=images)


def _content_to_jsonable(c: Any) -> Any:
    kind = getattr(c, "type", None)
    if kind == "text":
        # Unity returns JSON as a string; embed it as an object so the tool_result
        # isn't double-escaped (\n, \") and Muse reads it directly.
        text = c.text.strip()
        if text[:1] in "{[":
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass
        return c.text
    if kind == "image":
        # Muse can't see bytes pasted as text; summarise instead of dumping base64.
        return {"type": "image", "mimeType": c.mime_type, "note": "image omitted (shown in bridge panel)"}
    return c.model_dump(mode="json", exclude_none=True)


def _as_text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)



#: Generic alias: the client is not Unity-specific, only the "auto" command
#: resolution is. The GUI app keeps using the UnityMCP name.
MCPClient = UnityMCP
