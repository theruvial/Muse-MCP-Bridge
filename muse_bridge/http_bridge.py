"""Headless HTTP bridge to local stdio MCP servers, with approval gating.

Muse runs in the cloud and cannot spawn stdio MCP servers on this PC
(Unity's relay is stdio + a named pipe to the Editor). This bridge runs on
the PC, owns one long-lived stdio session per server in config/servers.json,
and exposes them over HTTP on loopback. `tailscale serve` puts HTTPS in
front of it for the tailnet; see HTTP_BRIDGE.md.

Safety model, in order:
  1. Bind loopback only by default; Tailscale Serve is the only way in.
  2. Every endpoint except GET /health needs a bearer token.
  3. Read-only tools (config allowlist or the server's own hint) run at once.
     Anything else waits for a human Approve click in a native dialog.
     Unity_RunCommand is arbitrary C# in the Editor: it is NOT read-only.

No Qt/PySide6 here: stdlib http.server + one asyncio loop thread that owns
all MCP sessions. HTTP handler threads never touch a session directly.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import queue
import secrets
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .mcp_client import CallOutcome, MCPClient, ServerConfig, ToolInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"
TOKEN_ENV = "MUSE_BRIDGE_TOKEN"
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024


class BridgeError(Exception):
    """An error that maps straight onto an HTTP status + JSON body."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------
# Settings + token
# --------------------------------------------------------------------------


@dataclass
class BridgeSettings:
    host: str = "127.0.0.1"
    port: int = 13387
    approval_timeout_seconds: float = 300.0
    connect_timeout_seconds: float = 60.0
    call_timeout_seconds: float = 600.0
    #: "dialog" (default): approval dialog on this PC only, Muse cannot
    #: approve its own calls. "chat": no dialog; the decision arrives via
    #: POST /v1/approvals/{id}/approve|deny, i.e. Muse asks the user in chat
    #: and relays their answer — convenient, but the bridge then trusts Muse
    #: to only relay real user decisions. "both": whichever decides first.
    approval_mode: str = "dialog"
    token: str = ""
    #: Where a generated token was written (for the one-time console print).
    token_written_to: Path | None = None
    token_generated: bool = False
    audit_log: Path = REPO_ROOT / "logs" / "bridge-audit.jsonl"


def load_settings(
    config_dir: Path = DEFAULT_CONFIG_DIR,
    host: str | None = None,
    port: int | None = None,
    environ: dict[str, str] | None = None,
) -> BridgeSettings:
    """bridge.local.json (gitignored) over defaults; CLI over both.

    Token precedence: $MUSE_BRIDGE_TOKEN, then bridge.local.json "token",
    then generate one and persist it to bridge.local.json so restarts and
    the Muse-side credential keep matching.
    """
    environ = os.environ if environ is None else environ
    local_path = config_dir / "bridge.local.json"
    local: dict[str, Any] = {}
    if local_path.is_file():
        local = json.loads(local_path.read_text(encoding="utf-8"))

    settings = BridgeSettings(
        host=host or local.get("host", "127.0.0.1"),
        port=int(port or local.get("port", 13387)),
        approval_timeout_seconds=float(local.get("approval_timeout_seconds", 300)),
        connect_timeout_seconds=float(local.get("connect_timeout_seconds", 60)),
        call_timeout_seconds=float(local.get("call_timeout_seconds", 600)),
        audit_log=Path(local.get("audit_log", REPO_ROOT / "logs" / "bridge-audit.jsonl")),
        approval_mode=str(local.get("approval_mode", "dialog")).lower(),
    )
    if settings.approval_mode not in ("dialog", "chat", "both"):
        raise ValueError(
            f'approval_mode must be "dialog", "chat" or "both", got {settings.approval_mode!r}'
        )

    token = environ.get(TOKEN_ENV) or local.get("token") or ""
    if not token:
        token = secrets.token_urlsafe(32)
        config_dir.mkdir(parents=True, exist_ok=True)
        local["token"] = token
        local_path.write_text(json.dumps(local, indent=2) + "\n", encoding="utf-8")
        settings.token_written_to = local_path
        settings.token_generated = True
    settings.token = token
    return settings


# --------------------------------------------------------------------------
# Audit log (never arguments in full, never the token)
# --------------------------------------------------------------------------


class AuditLog:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            **fields,
        }
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:  # auditing must never break a tool call
            print(f"[bridge] audit log write failed: {e}", file=sys.stderr)


def _args_fingerprint(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "arg_keys": sorted(arguments),
        "args_bytes": len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")),
    }


# --------------------------------------------------------------------------
# Approvals
# --------------------------------------------------------------------------


@dataclass
class ApprovalRequest:
    approval_id: str
    server: str
    tool: str
    arguments: dict[str, Any]
    expires_at_monotonic: float


@dataclass
class ApprovalDecision:
    approved: bool
    reason: str | None = None
    allow_session: bool = False
    timed_out: bool = False


#: Injectable so tests (and any future headless policy) don't need tkinter.
#: Called on a worker thread, never an HTTP or asyncio thread. Must return
#: within roughly `timeout_seconds`; the bridge also enforces the deadline.
Approver = Callable[[ApprovalRequest, float], ApprovalDecision]


@dataclass
class PendingApproval:
    approval_id: str
    server: str
    tool: str
    arguments: dict[str, Any]
    expires_at_monotonic: float
    status: str = "pending"  # pending | running | done | denied | expired
    result: dict[str, Any] | None = None
    reason: str | None = None
    decision: ApprovalDecision | None = None
    decision_source: str | None = None
    _decision_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _decision_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def decide(self, decision: ApprovalDecision, source: str) -> bool:
        """Record the first decision; later ones lose. Returns True if this
        call was the deciding one."""
        with self._decision_lock:
            if self.decision is not None or self.status != "pending":
                return False
            self.decision = decision
            self.decision_source = source
        self._decision_event.set()
        return True

    def public(self) -> dict[str, Any]:
        remaining = max(0.0, self.expires_at_monotonic - time.monotonic())
        return {
            "approval_id": self.approval_id,
            "server": self.server,
            "tool": self.tool,
            "status": self.status,
            "result": self.result,
            "reason": self.reason,
            "expires_in_seconds": round(remaining, 1) if self.status == "pending" else 0,
        }


def format_arguments_for_display(arguments: dict[str, Any]) -> str:
    """Pretty arguments for the approval dialog.

    Multi-line string values (Unity_RunCommand's C#) are shown raw under
    their key, not JSON-escaped onto one line — the human has to actually
    read the code before approving it.
    """
    if not arguments:
        return "(no arguments)"
    chunks: list[str] = []
    for key in sorted(arguments):
        value = arguments[key]
        if isinstance(value, str) and "\n" in value:
            chunks.append(f"{key}:\n{value}")
        else:
            chunks.append(f"{key}: {json.dumps(value, indent=2, ensure_ascii=False)}")
    return "\n\n".join(chunks)


# --------------------------------------------------------------------------
# MCP session ownership: one asyncio loop thread, lazy connect, respawn
# --------------------------------------------------------------------------


@dataclass
class _ServerHandle:
    name: str
    config: ServerConfig
    client: MCPClient | None = None
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ServerManager:
    """Owns every MCP session. All session work runs on its loop thread;

    callers on HTTP threads block on a concurrent Future. Calls serialize
    per server (one in flight); different servers run in parallel.
    """

    def __init__(
        self,
        servers: dict[str, ServerConfig],
        connect_timeout: float = 60.0,
        call_timeout: float = 600.0,
    ):
        self._handles = {name: _ServerHandle(name, cfg) for name, cfg in servers.items()}
        self._connect_timeout = connect_timeout
        self._call_timeout = call_timeout
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="mcp-bridge-loop", daemon=True
        )
        self._thread.start()

    # -- loop plumbing -----------------------------------------------------

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coro, timeout: float):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise BridgeError(504, f"timed out after {timeout:.0f}s") from None

    def shutdown(self) -> None:
        async def _close_all() -> None:
            for handle in self._handles.values():
                await self._drop(handle, "bridge shutting down")

        try:
            self._run(_close_all(), timeout=15)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)

    # -- introspection -----------------------------------------------------

    def server_names(self) -> list[str]:
        return list(self._handles)

    def describe(self) -> list[dict[str, Any]]:
        out = []
        for handle in self._handles.values():
            connected = bool(handle.client and handle.client.connected)
            out.append(
                {
                    "name": handle.name,
                    "connected": connected,
                    "tool_count": len(handle.client.tools) if connected else None,
                    "error": handle.error,
                }
            )
        return out

    def _handle(self, name: str) -> _ServerHandle:
        handle = self._handles.get(name)
        if handle is None:
            raise BridgeError(404, f"unknown server {name!r}; known: {self.server_names()}")
        return handle

    # -- session lifecycle (loop thread only) ------------------------------

    async def _drop(self, handle: _ServerHandle, why: str) -> None:
        client, handle.client = handle.client, None
        handle.error = why
        if client is not None:
            try:
                await asyncio.wait_for(client.__aexit__(None, None, None), timeout=10)
            except Exception:
                pass  # a dead stdio process may not exit cleanly; move on

    async def _ensure_connected(self, handle: _ServerHandle) -> MCPClient:
        """Caller must hold handle.lock."""
        if handle.client is not None and handle.client.connected:
            if await handle.client.ping():
                return handle.client
            await self._drop(handle, "session stopped answering ping; respawning")
        client = MCPClient(handle.config)
        try:
            await asyncio.wait_for(client.__aenter__(), timeout=self._connect_timeout)
        except Exception as e:
            handle.error = f"connect failed: {type(e).__name__}: {e}"
            try:
                await client.__aexit__(None, None, None)
            except Exception:
                pass
            raise BridgeError(
                502,
                f"could not start MCP server {handle.name!r} "
                f"({handle.config.command}): {type(e).__name__}: {e}",
            ) from None
        handle.client = client
        handle.error = None
        return client

    # -- operations (any thread) -------------------------------------------

    def tools(self, name: str) -> dict[str, ToolInfo]:
        """Connect if needed, then return the cached tool table."""
        handle = self._handle(name)
        if handle.client is not None and handle.client.connected and handle.client.tools:
            return dict(handle.client.tools)

        async def _tools() -> dict[str, ToolInfo]:
            async with handle.lock:
                client = await self._ensure_connected(handle)
                return dict(client.tools)

        return self._run(_tools(), timeout=self._connect_timeout + 30)

    def execute(
        self, name: str, tool: str, arguments: dict[str, Any], read_only: bool
    ) -> CallOutcome:
        handle = self._handle(name)

        async def _execute() -> CallOutcome:
            async with handle.lock:
                client = await self._ensure_connected(handle)
                outcome = await client.call(tool, arguments)
                if outcome.transport_error:
                    # Session is dead. Read-only calls are safe to retry on a
                    # fresh session; writes are not (the server may have done
                    # the work before the pipe broke), so they just report.
                    await self._drop(handle, f"transport error during {tool}: {outcome.error}")
                    if read_only:
                        client = await self._ensure_connected(handle)
                        outcome = await client.call(tool, arguments)
                        if outcome.transport_error:
                            await self._drop(handle, f"transport error during {tool}")
                return outcome

        return self._run(
            _execute(), timeout=self._connect_timeout + self._call_timeout
        )


def outcome_to_payload(outcome: CallOutcome) -> dict[str, Any]:
    """CallOutcome -> wire JSON. Images ride along only when small enough."""
    payload: dict[str, Any] = {
        "ok": outcome.ok,
        "content": outcome.content,
        "error": outcome.error,
    }
    if outcome.images:
        total = sum(len(data) * 3 // 4 for _mime, data in outcome.images)
        if total < MAX_IMAGE_BYTES:
            payload["images"] = [
                {"mime_type": mime, "data": data} for mime, data in outcome.images
            ]
        else:
            payload["images_omitted"] = (
                f"{len(outcome.images)} image(s), ~{total} bytes, "
                f"over the {MAX_IMAGE_BYTES}-byte bridge cap"
            )
    return payload


# --------------------------------------------------------------------------
# Native approval dialog (tkinter, stdlib). One UI thread, queued dialogs.
# --------------------------------------------------------------------------


class TkApprover:
    """Shows Approve/Deny dialogs on the host desktop.

    All Tk objects live on one dedicated thread (Tk is not thread-safe);
    approval worker threads enqueue a request and wait. Dialogs show one at
    a time. Fails closed: no display / no tkinter / dialog closed / timeout
    all deny. Unverified on Windows until run there — see HTTP_BRIDGE.md.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    def __call__(self, request: ApprovalRequest, timeout_seconds: float) -> ApprovalDecision:
        done = threading.Event()
        holder: dict[str, ApprovalDecision] = {}
        self._ensure_thread()
        self._queue.put((request, done, holder))
        # The dialog enforces the deadline itself; the extra grace covers a
        # dialog queued behind another one expiring before it is shown.
        if not done.wait(timeout=timeout_seconds + 30):
            return ApprovalDecision(False, "approval dialog did not answer", timed_out=True)
        return holder["decision"]

    def _ensure_thread(self) -> None:
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._ui_loop, name="mcp-bridge-approvals", daemon=True
                )
                self._thread.start()

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk
        except Exception as e:  # no tkinter: deny everything, loudly
            while True:
                _req, done, holder = self._queue.get()
                holder["decision"] = ApprovalDecision(
                    False, f"tkinter unavailable on this host: {e}"
                )
                done.set()
        root = tk.Tk()
        root.withdraw()
        while True:
            request, done, holder = self._queue.get()
            try:
                holder["decision"] = self._show_dialog(tk, root, request)
            except Exception as e:
                holder["decision"] = ApprovalDecision(
                    False, f"approval dialog failed: {type(e).__name__}: {e}"
                )
            done.set()

    def _show_dialog(self, tk, root, request: ApprovalRequest) -> ApprovalDecision:
        remaining = request.expires_at_monotonic - time.monotonic()
        if remaining <= 0:
            return ApprovalDecision(False, "expired before the dialog was shown", timed_out=True)

        from tkinter import scrolledtext

        decision: dict[str, ApprovalDecision] = {}
        win = tk.Toplevel(root)
        win.title(f"MCP bridge approval — {request.server} / {request.tool}")
        win.attributes("-topmost", True)
        win.geometry("760x560")

        header = (
            f"Muse wants to run a non-read-only MCP tool.\n\n"
            f"Server:  {request.server}\nTool:    {request.tool}\n\n"
            f"Arguments:"
        )
        tk.Label(win, text=header, justify="left", anchor="w").pack(
            fill="x", padx=12, pady=(12, 4)
        )
        body = scrolledtext.ScrolledText(win, wrap="none", font=("Consolas", 10))
        body.insert("1.0", format_arguments_for_display(request.arguments))
        body.configure(state="disabled")
        body.pack(fill="both", expand=True, padx=12, pady=4)

        allow_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            win,
            text=f"Allow {request.tool} on {request.server} for the rest of this session",
            variable=allow_var,
        ).pack(anchor="w", padx=12)

        tk.Label(win, text="Deny reason (optional, sent back to Muse):").pack(
            anchor="w", padx=12, pady=(8, 0)
        )
        reason_entry = tk.Entry(win)
        reason_entry.pack(fill="x", padx=12)

        countdown = tk.Label(win, text="")
        countdown.pack(anchor="w", padx=12, pady=(8, 0))

        def finish(result: ApprovalDecision) -> None:
            if "value" not in decision:
                decision["value"] = result
                win.destroy()

        buttons = tk.Frame(win)
        buttons.pack(fill="x", padx=12, pady=12)
        tk.Button(
            buttons,
            text="Approve",
            width=16,
            command=lambda: finish(
                ApprovalDecision(True, allow_session=bool(allow_var.get()))
            ),
        ).pack(side="right", padx=(8, 0))
        tk.Button(
            buttons,
            text="Deny",
            width=16,
            command=lambda: finish(
                ApprovalDecision(False, reason_entry.get().strip() or "denied by user")
            ),
        ).pack(side="right")
        win.protocol(
            "WM_DELETE_WINDOW",
            lambda: finish(ApprovalDecision(False, "dialog closed without a decision")),
        )

        def tick() -> None:
            left = request.expires_at_monotonic - time.monotonic()
            if left <= 0:
                finish(ApprovalDecision(False, "approval timed out", timed_out=True))
                return
            countdown.configure(text=f"Auto-deny in {int(left)}s")
            win.after(500, tick)

        tick()
        win.focus_force()
        root.wait_window(win)
        return decision.get(
            "value", ApprovalDecision(False, "dialog closed without a decision")
        )


# --------------------------------------------------------------------------
# Bridge core (transport-independent; the HTTP layer is a thin shell)
# --------------------------------------------------------------------------


class Bridge:
    def __init__(
        self,
        settings: BridgeSettings,
        servers: dict[str, ServerConfig],
        approver: Approver | None = None,
        manager: ServerManager | None = None,
    ):
        self.settings = settings
        self.manager = manager or ServerManager(
            servers,
            connect_timeout=settings.connect_timeout_seconds,
            call_timeout=settings.call_timeout_seconds,
        )
        self.approver: Approver = approver or TkApprover()
        self.audit = AuditLog(settings.audit_log)
        self._approvals: dict[str, PendingApproval] = {}
        self._approvals_lock = threading.Lock()
        #: (server, tool) pairs the user allowed for this bridge session.
        self._session_allowed: set[tuple[str, str]] = set()
        #: While monotonic time is before this, every write auto-executes
        #: (user-granted window, e.g. "allow all commands for 5 hours").
        self._allow_all_until: float = 0.0

    def shutdown(self) -> None:
        self.manager.shutdown()

    # -- endpoints ----------------------------------------------------------

    def health(self) -> dict[str, Any]:
        remaining = max(0.0, self._allow_all_until - time.monotonic())
        return {
            "ok": True,
            "servers": self.manager.server_names(),
            "approval_mode": self.settings.approval_mode,
            "allow_all_remaining_seconds": round(remaining),
        }

    def list_servers(self) -> list[dict[str, Any]]:
        return self.manager.describe()

    def list_tools(self, server: str) -> list[dict[str, Any]]:
        tools = self.manager.tools(server)
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
                "read_only": t.read_only,
            }
            for t in tools.values()
        ]

    def call_tool(
        self, server: str, tool: str, arguments: Any
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(arguments, dict):
            raise BridgeError(400, '"arguments" must be a JSON object')
        tools = self.manager.tools(server)  # 404 unknown server, 502 connect
        info = tools.get(tool)
        if info is None:
            raise BridgeError(
                400, f"unknown tool {tool!r} on server {server!r}; known: {sorted(tools)}"
            )

        if info.read_only or (server, tool) in self._session_allowed or \
                time.monotonic() < self._allow_all_until:
            decision = (
                "auto_read_only" if info.read_only
                else "session_allowed" if (server, tool) in self._session_allowed
                else "allow_all_window"
            )
            payload = self._execute(server, tool, arguments, info.read_only, decision)
            return 200, payload

        pending = PendingApproval(
            approval_id=uuid.uuid4().hex,
            server=server,
            tool=tool,
            arguments=arguments,
            expires_at_monotonic=time.monotonic()
            + self.settings.approval_timeout_seconds,
        )
        with self._approvals_lock:
            self._approvals[pending.approval_id] = pending
        self.audit.write(
            "approval_requested",
            server=server,
            tool=tool,
            read_only=False,
            approval_id=pending.approval_id,
            **_args_fingerprint(arguments),
        )
        threading.Thread(
            target=self._approval_worker,
            args=(pending,),
            name=f"approval-{pending.approval_id[:8]}",
            daemon=True,
        ).start()
        return 202, {
            "approval_id": pending.approval_id,
            "status": "pending",
            "expires_in_seconds": self.settings.approval_timeout_seconds,
        }

    def decide_approval(
        self,
        approval_id: str,
        approved: bool,
        reason: str | None = None,
        allow_session: bool = False,
        allow_all_hours: float | None = None,
    ) -> dict[str, Any]:
        """Relay a chat-side decision (approval_mode chat/both only)."""
        if self.settings.approval_mode == "dialog":
            raise BridgeError(
                403,
                "approval_mode is 'dialog'; decisions happen on this PC only. "
                "Set approval_mode to 'chat' or 'both' in bridge.local.json to "
                "allow chat-side decisions.",
            )
        with self._approvals_lock:
            pending = self._approvals.get(approval_id)
        if pending is None:
            raise BridgeError(404, f"unknown approval {approval_id!r}")
        if time.monotonic() > pending.expires_at_monotonic:
            raise BridgeError(409, "approval already expired")
        if not pending.decide(
            ApprovalDecision(approved, reason, allow_session), source="chat"
        ):
            raise BridgeError(409, f"approval already decided ({pending.status})")
        if approved and allow_all_hours:
            self.set_allow_all(allow_all_hours)
        return pending.public()

    def set_allow_all(self, hours: float) -> dict[str, Any]:
        """Open (or close, with hours=0) the allow-all-writes window."""
        if self.settings.approval_mode == "dialog":
            raise BridgeError(
                403,
                "approval_mode is 'dialog'; allow-all windows are a chat-side "
                "grant. Set approval_mode to 'chat' or 'both' first.",
            )
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            raise BridgeError(400, '"hours" must be a number') from None
        if not 0 <= hours <= 24:
            raise BridgeError(400, '"hours" must be between 0 and 24')
        self._allow_all_until = time.monotonic() + hours * 3600 if hours else 0.0
        self.audit.write(
            "allow_all_window_set", hours=hours,
            decision_source="chat",
        )
        return {"allow_all_hours": hours,
                "allow_all_until_in_seconds": round(hours * 3600)}

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        with self._approvals_lock:
            pending = self._approvals.get(approval_id)
        if pending is None:
            raise BridgeError(404, f"unknown approval {approval_id!r}")
        return pending.public()

    # -- internals ----------------------------------------------------------

    def _execute(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        read_only: bool,
        decision: str,
    ) -> dict[str, Any]:
        try:
            outcome = self.manager.execute(server, tool, arguments, read_only)
        except BridgeError as e:
            self.audit.write(
                "call_failed",
                server=server,
                tool=tool,
                read_only=read_only,
                decision=decision,
                ok=False,
                error=e.message,
                **_args_fingerprint(arguments),
            )
            raise
        payload = outcome_to_payload(outcome)
        self.audit.write(
            "call_executed",
            server=server,
            tool=tool,
            read_only=read_only,
            decision=decision,
            ok=outcome.ok,
            error=outcome.error,
            **_args_fingerprint(arguments),
        )
        return payload

    def _approval_worker(self, pending: PendingApproval) -> None:
        request = ApprovalRequest(
            approval_id=pending.approval_id,
            server=pending.server,
            tool=pending.tool,
            arguments=pending.arguments,
            expires_at_monotonic=pending.expires_at_monotonic,
        )
        mode = self.settings.approval_mode
        if mode == "both":
            # Dialog races the chat decision; first to decide wins.
            def _dialog() -> None:
                try:
                    d = self.approver(request, self.settings.approval_timeout_seconds)
                except Exception as e:
                    d = ApprovalDecision(False, f"approver failed: {type(e).__name__}: {e}")
                pending.decide(d, source="dialog")

            threading.Thread(target=_dialog, daemon=True).start()
        if mode in ("chat", "both"):
            remaining = max(0.0, pending.expires_at_monotonic - time.monotonic())
            if pending._decision_event.wait(timeout=remaining) and pending.decision:
                decision = pending.decision
            else:
                decision = ApprovalDecision(False, "approval timed out", timed_out=True)
        else:
            try:
                decision = self.approver(request, self.settings.approval_timeout_seconds)
            except Exception as e:  # an approver bug must fail closed, not hang
                decision = ApprovalDecision(False, f"approver failed: {type(e).__name__}: {e}")
            pending.decide(decision, source="dialog")

        if decision.timed_out or time.monotonic() > pending.expires_at_monotonic:
            # A late Approve click after the deadline does not execute.
            if decision.approved and not decision.timed_out:
                decision = ApprovalDecision(False, "approved after the deadline", timed_out=True)
            pending.status = "expired"
            pending.reason = decision.reason or "approval timed out"
            self.audit.write(
                "approval_expired",
                server=pending.server,
                tool=pending.tool,
                read_only=False,
                decision="expired",
                decision_source=pending.decision_source,
                approval_id=pending.approval_id,
                **_args_fingerprint(pending.arguments),
            )
            return
        if not decision.approved:
            pending.status = "denied"
            pending.reason = decision.reason or "denied by user"
            self.audit.write(
                "approval_denied",
                server=pending.server,
                tool=pending.tool,
                read_only=False,
                decision="denied",
                decision_source=pending.decision_source,
                reason=pending.reason,
                approval_id=pending.approval_id,
                **_args_fingerprint(pending.arguments),
            )
            return

        if decision.allow_session:
            self._session_allowed.add((pending.server, pending.tool))
        pending.status = "running"
        try:
            pending.result = self._execute(
                pending.server, pending.tool, pending.arguments, False, "approved"
            )
        except BridgeError as e:
            pending.result = {"ok": False, "content": None, "error": e.message}
        pending.status = "done"


# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------


def make_handler(bridge: Bridge) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "muse-mcp-bridge/1"

        # -- helpers --------------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[bridge] {self.address_string()} {fmt % args}")

        def _send(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            scheme, _, presented = header.partition(" ")
            if scheme.lower() != "bearer" or not presented:
                return False
            return hmac.compare_digest(
                presented.encode("utf-8"), bridge.settings.token.encode("utf-8")
            )

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                raise BridgeError(413, f"body over {MAX_BODY_BYTES} bytes")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BridgeError(400, "body is not valid JSON") from None
            if not isinstance(parsed, dict):
                raise BridgeError(400, "body must be a JSON object")
            return parsed

        def _route(self, method: str) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [unquote(p) for p in path.split("/") if p]
            try:
                if method == "GET" and path == "/health":
                    return self._send(200, bridge.health())
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": "unauthorized"})
                if method == "GET" and parts == ["v1", "servers"]:
                    return self._send(200, {"servers": bridge.list_servers()})
                if (
                    method == "GET"
                    and len(parts) == 4
                    and parts[:2] == ["v1", "servers"]
                    and parts[3] == "tools"
                ):
                    return self._send(200, {"tools": bridge.list_tools(parts[2])})
                if (
                    method == "POST"
                    and len(parts) == 4
                    and parts[:2] == ["v1", "servers"]
                    and parts[3] == "call"
                ):
                    body = self._read_json_body()
                    tool = body.get("tool")
                    if not isinstance(tool, str) or not tool:
                        raise BridgeError(400, '"tool" must be a non-empty string')
                    status, payload = bridge.call_tool(
                        parts[2], tool, body.get("arguments", {})
                    )
                    return self._send(status, payload)
                if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "approvals"]:
                    return self._send(200, bridge.get_approval(parts[2]))
                if (
                    method == "POST"
                    and len(parts) == 4
                    and parts[:2] == ["v1", "approvals"]
                    and parts[3] in ("approve", "deny")
                ):
                    body = self._read_json_body()
                    return self._send(
                        200,
                        bridge.decide_approval(
                            parts[2],
                            approved=parts[3] == "approve",
                            reason=body.get("reason") if isinstance(body.get("reason"), str) else None,
                            allow_session=bool(body.get("allow_session")),
                            allow_all_hours=body.get("allow_all_hours"),
                        ),
                    )
                if method == "POST" and parts == ["v1", "allow-all"]:
                    body = self._read_json_body()
                    return self._send(200, bridge.set_allow_all(body.get("hours", 0)))
                return self._send(
                    404, {"ok": False, "error": f"no route for {method} {path}"}
                )
            except BridgeError as e:
                return self._send(e.status, {"ok": False, "error": e.message})
            except BrokenPipeError:
                pass
            except Exception as e:  # never hang a handler thread on a bug
                print(f"[bridge] unhandled error: {type(e).__name__}: {e}", file=sys.stderr)
                try:
                    self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                except Exception:
                    pass

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

    return Handler


def build_server(bridge: Bridge) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(
        (bridge.settings.host, bridge.settings.port), make_handler(bridge)
    )
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="muse_bridge.http_bridge",
        description="Headless HTTP bridge to local stdio MCP servers.",
    )
    parser.add_argument("--host", default=None, help="bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="bind port (default 13387)")
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help="directory holding servers.json and bridge.local.json",
    )
    args = parser.parse_args(argv)

    settings = load_settings(args.config_dir, host=args.host, port=args.port)
    servers = ServerConfig.load_all(args.config_dir / "servers.json")
    bridge = Bridge(settings, servers)
    httpd = build_server(bridge)

    print(f"[bridge] MCP servers configured: {', '.join(servers) or '(none)'}")
    print(f"[bridge] listening on http://{settings.host}:{settings.port}")
    if settings.token_generated:
        # One-time setup print on the local console only; never logged again.
        print(f"[bridge] generated a bearer token and wrote it to {settings.token_written_to}")
        print(f"[bridge] token (paste into Muse's secure credential entry): {settings.token}")
    else:
        print("[bridge] bearer token loaded (env or bridge.local.json); not printed")
    print(
        "[bridge] expose to your tailnet with:\n"
        f"    tailscale serve --bg --https=8443 http://127.0.0.1:{settings.port}\n"
        "    (tailnet-only HTTPS; do NOT use tailscale funnel, that is public)"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[bridge] shutting down")
    finally:
        httpd.server_close()
        bridge.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
