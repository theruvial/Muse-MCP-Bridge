# HTTP MCP bridge

Lets Muse (cloud) use MCP servers that only exist on this PC — starting
with Unity's official MCP relay, which is stdio-only and talks to the Editor
over a local named pipe. The bridge owns the stdio sessions and exposes them
over HTTP on loopback; Tailscale Serve puts tailnet-only HTTPS in front.

```
Muse (cloud VM, on the tailnet)
    │  HTTPS + bearer token, via Tailscale
    ▼
tailscale serve  https://<your-pc>.<your-tailnet>.ts.net:8443
    │  plain HTTP, loopback only
    ▼
muse_bridge.http_bridge   127.0.0.1:13387
    │  approval dialog (tkinter) for non-read-only tools
    │  one asyncio loop thread owns all MCP sessions
    ├── stdio ──▶ Unity relay (~/.unity/relay/relay_win.exe --mcp) ──▶ Unity Editor
    └── stdio ──▶ any other server in config/servers.json
```

Standalone repo: the stdio MCP client and approval logic were vendored from
theruvial/Muse-Chat-Wrapper, whose GUI app is not needed here.

## Setup on your PC

1. Clone this repo on the PC that runs your MCP servers.

2. Install dependencies (the bridge needs only `mcp`):

```powershell
cd Muse-MCP-Bridge
py -3 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest tests\test_http_bridge.py -q
```

3. Open Unity with your project (the relay needs the Editor running and
   the AI Assistant package installed), then start the bridge:

```powershell
.\run_http_bridge.bat
```

   First run generates a bearer token, writes it to
   `config\bridge.local.json` (already gitignored via `config/*.local.json`),
   and prints it once in that console window. That token is what Muse
   needs — it goes into Muse's secure credential entry, never into chat,
   code, or a commit. Later runs load it silently. To rotate: stop the
   bridge, delete the `"token"` line from `config\bridge.local.json` (or set
   `$env:MUSE_BRIDGE_TOKEN` before starting), restart, and give Muse the
   new token.

4. Expose it to the tailnet (one time; `--bg` persists across reboots):

```powershell
tailscale serve --bg --https=8443 http://127.0.0.1:13387
tailscale serve status
```

   Port 8443 keeps 443 free for anything else you serve from that PC. If
   Tailscale complains that HTTPS/Serve is not enabled, enable **HTTPS
   Certificates** for the tailnet in the Tailscale admin console (DNS page)
   and run it again; the first `serve` may also print a link to enable
   Serve for this node. Use `serve`, never `funnel` — funnel is public
   internet, serve is tailnet-only.

5. Check it from the PC itself:

```powershell
Invoke-RestMethod http://127.0.0.1:13387/health
```

   Expect `{"ok": true, "servers": ["unity"]}`. Then Muse can verify from
   its side and register the token as the `custom.muse-mcp-bridge`
   credential for host `<your-pc>.<your-tailnet>.ts.net`.

Optional settings live in `config\bridge.local.json` next to the token:
`host`, `port`, `approval_timeout_seconds` (default 300),
`connect_timeout_seconds` (60), `call_timeout_seconds` (600), `audit_log`.
CLI flags `--host/--port/--config-dir` override the file. Leave `host` at
`127.0.0.1` unless you know why not — Tailscale Serve is the front door.

## API

All endpoints except `GET /health` require `Authorization: Bearer <token>`.

| Method | Path | Returns |
| --- | --- | --- |
| GET | `/health` | `{"ok": true, "servers": [names]}` (no auth) |
| GET | `/v1/servers` | per-server `connected`, `tool_count`, last `error` (lazy: nothing connects until used) |
| GET | `/v1/servers/{name}/tools` | tools with `description`, `input_schema`, `read_only`; connects the server if needed |
| POST | `/v1/servers/{name}/call` | read-only: `200 {"ok", "content", "error", "images"?}`. Non-read-only: `202 {"approval_id", "status": "pending", "expires_in_seconds"}` and a dialog appears on the PC |
| GET | `/v1/approvals/{id}` | `status`: `pending` / `running` / `done` / `denied` / `expired`, plus `result` and deny `reason` |
| POST | `/v1/approvals/{id}/approve` | chat-side approval (approval_mode `chat`/`both` only; 403 in `dialog` mode). Body: `{"allow_session": bool}` |
| POST | `/v1/approvals/{id}/deny` | chat-side denial. Body: `{"reason": "..."}` |
| POST | `/v1/allow-all` | open/close the allow-all-writes window (chat/both only). Body: `{"hours": 5}`; `0` revokes, max 24 |

Errors are JSON `{"ok": false, "error": "..."}`: 401 bad/missing token, 404
unknown server or approval, 400 unknown tool or non-object `arguments`,
502 the MCP server could not be started, 504 timeout.

Images (scene captures) come back as `images: [{mime_type, data}]` base64
when the total is under 2 MB, otherwise `images_omitted` explains.

From the PC itself, for a smoke test:

```powershell
$token = (Get-Content config\bridge.local.json | ConvertFrom-Json).token
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod http://127.0.0.1:13387/v1/servers -Headers $headers
Invoke-RestMethod http://127.0.0.1:13387/v1/servers/unity/tools -Headers $headers
$body = @{ tool = "Unity_GetConsoleLogs"; arguments = @{} } | ConvertTo-Json
Invoke-RestMethod -Method Post http://127.0.0.1:13387/v1/servers/unity/call -Headers $headers -Body $body -ContentType "application/json"
```

## Approval flow

Read-only means: listed in that server's `read_only_tools` in
`config/servers.json`, or the server itself annotates the tool read-only.
Everything else creates a pending approval and pops a native dialog on
the PC showing the server, tool, and arguments (multi-line strings like
`Unity_RunCommand`'s C# are shown raw so you can actually read the code),
with Approve / Deny, an optional deny reason that is sent back to Muse,
and an "allow this tool for the rest of the session" checkbox. Session
allowances are per (server, tool), memory-only, and reset when the bridge
restarts. No click within `approval_timeout_seconds` (default 300) means
denied/expired — a late Approve after the deadline does not execute.
Dialogs queue one at a time.

### Approval modes

`approval_mode` in `config/bridge.local.json` (default `"dialog"`):

- `"dialog"` — as above; the decision happens only on this PC, so Muse
  cannot approve its own calls. Chat-side decision endpoints return 403.
- `"chat"` — no dialog. Muse shows you the exact call in chat, you approve
  or deny there, and Muse relays it via the approve/deny endpoints
  (`bridge_client.py approve|deny <id>`). Convenient when you are not at
  the PC, but understand the trade: the bridge now trusts Muse to relay
  only real decisions you made in chat. The audit log records
  `decision_source: "chat"` so you can tell the paths apart.
- `"both"` — dialog and chat race; first decision wins.

In chat mode the flow is: Muse calls the write tool (gets `202` +
`approval_id`), presents the call to you, waits for your explicit yes/no
for that exact call, relays it, then polls `GET /v1/approvals/{id}`.

The chat approval card offers four choices: **Approve** (this call),
**Always allow** (this tool for the bridge session, `allow_session`),
**Allow all commands for 5 hours** (`allow_all_hours: 5` — every write
auto-executes until the window closes; revoke any time with
`bridge_client.py allow-all 0`, and `GET /health` shows the remaining
window), and **Deny**. Allow-all is audited (`allow_all_window_set`, and
each auto-executed call logs `decision: "allow_all_window"`).

Every request is audit-logged to `logs\bridge-audit.jsonl` (gitignored):
timestamp, server, tool, decision (`auto_read_only`, `session_allowed`,
`approved`, `denied`, `expired`), outcome, argument keys and byte size.
Argument values and the token are never logged.

## Security model

- **Network:** loopback bind + Tailscale Serve = reachable only from your
  tailnet, over HTTPS with a real certificate. Anything on the tailnet can
  *reach* the port; the token decides who can *use* it. Never `funnel`,
  never bind `0.0.0.0` to skip Serve.
- **Token:** one bearer token, constant-time compared, stored only in
  `config\bridge.local.json` (gitignored) or `$env:MUSE_BRIDGE_TOKEN` on
  your PC, and in Muse's credential store on the other side.
- **Approval gate:** the token alone cannot run a write. ⚠
  `Unity_RunCommand` is arbitrary C# execution inside the Editor — treat
  its dialog like a UAC prompt and read the code. The same goes for any
  future server whose "write" tools can run code or touch files; when in
  doubt, leave a tool out of `read_only_tools`.
- **Fail closed:** no display, no tkinter, dialog closed, timeout, approver
  crash — all deny.

## Adding another MCP server

Add an entry to `config/servers.json`; it is picked up on bridge restart and
connected lazily on first use:

```json
{
  "unity": { "command": "auto", "args": ["--mcp"], "env": {}, "read_only_tools": ["Unity_GetConsoleLogs"] },
  "filesystem": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\path\\to\\your\\projects"],
    "env": {},
    "read_only_tools": ["read_file", "list_directory"]
  }
}
```

`"command": "auto"` is special: it finds Unity's relay in `~/.unity/relay/`.
Any other command is expanded (`~`, env vars) and run as-is. Calls serialize
per server; different servers run in parallel. If a server process dies, the
next call respawns it (a read-only call that hits a dead session retries
once on the fresh session; a write never auto-retries, since it may have
already run).

## Troubleshooting

- **502 on tools/call, "could not start MCP server":** the command failed to
  spawn or initialize. For Unity: is the Editor open with the project, and
  does `%USERPROFILE%\.unity\relay\relay_win.exe` exist? The AI Assistant
  package installs it. Check `GET /v1/servers` for the recorded error.
- **Tools list works, Unity calls hang or error:** Editor is probably
  compiling, in Play mode, or showing a modal dialog. The bridge waits up
  to `call_timeout_seconds`; check the Editor window.
- **Approval expired before you saw it:** dialogs queue one at a time and
  the 300s clock starts at request time. Raise `approval_timeout_seconds`
  in `config\bridge.local.json` if you step away a lot.
- **401 from Muse but curl works locally:** token mismatch after a
  rotation, or Muse's credential is registered for the wrong host. The
  credential host must be the full MagicDNS name
  (`<your-pc>.<your-tailnet>.ts.net`), and requests must go over HTTPS — the
  credential is never swapped into plain HTTP or an IP address.
- **Serve URL 502s:** bridge not running, or bound somewhere other than
  `127.0.0.1:13387`. `tailscale serve status` shows the mapping;
  `Invoke-RestMethod http://127.0.0.1:13387/health` checks the bridge.
- **Tool list looks stale:** tools are cached per session. Restart the
  bridge (or let the session die) to re-list.
