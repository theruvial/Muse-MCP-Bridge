# Setup: Muse → your PC → Unity, over Tailscale

This guide takes you from nothing to your Muse agent reading your Unity
console and running approved commands in your Editor, through this bridge.
It is written for you and your Muse together: some steps are yours (installs,
clicks, approvals), some are Muse's (it has a Tailscale connector, a secure
credential vault, and a custom-connector system — tell it to follow this file).

The shape of the thing:

```
Muse (cloud VM) ──Tailscale──► your PC
                                 ├─ Tailscale Serve (HTTPS, tailnet-only)
                                 ├─ Muse-MCP-Bridge (127.0.0.1:13387)
                                 │    ├─ Unity relay (stdio) ──► Unity Editor
                                 │    └─ any other MCP servers you add
                                 └─ approval dialog pops here for writes
```

Security in one paragraph: nothing is exposed to the public internet. The
bridge listens on loopback only; Tailscale Serve fronts it with HTTPS that
only devices on your tailnet can reach; every request needs a bearer token
that lives in Muse's secure vault, never in chat or in this repo; read-only
tools run immediately, and anything that changes state waits for you to click
Approve in a dialog on the PC itself. Muse cannot approve its own writes.

## 1. Tailscale, and adding Muse to it

1. Create a free Tailscale account at <https://tailscale.com> and install
   Tailscale on the PC that runs Unity. Sign in. Note the PC's MagicDNS name
   (Tailscale admin console → Machines, e.g. `my-pc.tail1234.ts.net`) — you
   will need it below. Enable MagicDNS and HTTPS certificates in the admin
   console (DNS page) if they are not already on; Serve needs them.
2. In Muse, connect the **Tailscale connector** (ask Muse: "connect
   Tailscale"). Muse gives you a link; open it and approve Muse's VM joining
   your tailnet. It appears as a new machine in the admin console.
3. Verify: ask Muse to check it can see your PC on the tailnet (it can list
   tailnet devices through the connector). If Muse cannot see the PC, stop
   here and fix that first — everything else rides on it.

Optional but recommended: in the Tailscale admin console, restrict Muse's
device with an ACL so it can only reach the bridge port on your PC. The
bridge token and approval dialog are the real gates, but least-privilege
never hurts.

## 2. Unity side

1. Open your project in Unity 6. Install the **AI Assistant** package
   (`com.unity.ai.assistant`) via Package Manager if it is not already in the
   project; its MCP relay ships with it.
2. Find the relay binary: on Windows it is
   `%USERPROFILE%\.unity\relay\relay_win.exe`. (macOS/Linux equivalents live
   under `~/.unity/relay/`.) If it is missing, open the AI Assistant window
   in the Editor once so Unity provisions it.
3. Leave the Editor open with your project loaded whenever you want Muse to
   use Unity tools. The bridge does not start Unity or wake your PC.

## 3. The bridge on your PC

Requirements: Python 3.11+, git.

```powershell
git clone https://github.com/theruvial/Muse-MCP-Bridge.git
cd Muse-MCP-Bridge
py -3 -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python -m pytest -q   # optional sanity check; all should pass
```

(macOS/Linux: `python3 -m venv .venv`, `.venv/bin/python`, same idea.)

### Configure your MCP servers

Edit `config/servers.json`. Every entry is one MCP server the bridge will
launch over stdio, lazily, on first use. For Unity:

```json
{
  "unity": {
    "command": "C:\\Users\\YOU\\.unity\\relay\\relay_win.exe",
    "args": ["--mcp"],
    "read_only_tools": [
      "Unity_GetConsoleLogs",
      "Unity_Camera_Capture",
      "Unity_SceneView_Capture2DScene",
      "Unity_SceneView_CaptureMultiAngleSceneView",
      "Unity_AssetGeneration_GetModels"
    ]
  }
}
```

`Unity_RunCommand` and `Unity_AssetGeneration_GenerateAsset` are deliberately
*not* in `read_only_tools`, so they wait for your approval dialog. Add other
MCP servers the same way (any stdio server: filesystem, a local agent's chat,
your own tools). Restart the bridge after editing this file; tool lists are
cached per session.

### Token

Generate a long random token and keep it somewhere private — you will paste
it into Muse's secure entry in step 5, and nowhere else:

```powershell
.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set it for the bridge process (the bridge reads `MUSE_BRIDGE_TOKEN`):

```powershell
$env:MUSE_BRIDGE_TOKEN = "<paste token>"
```

Better: put it in a local `.env`-style file your start script reads, or set it
as a user environment variable. Never commit it.

### Run it

```powershell
.venv\Scripts\python -m muse_bridge.http_bridge
```

(or `run_http_bridge.bat` on Windows). It binds `127.0.0.1:13387` — loopback
only, by design. Check locally: `curl http://127.0.0.1:13387/health` should
answer `{"ok": true, "servers": ["unity"]}`.

### Expose it to your tailnet (only your tailnet)

```powershell
tailscale serve --bg --https=8443 http://127.0.0.1:13387
```

Port 8443 is arbitrary; pick any free HTTPS port. This publishes
`https://<your-pc>.<your-tailnet>.ts.net:8443/` to devices on your tailnet
and nothing else. `tailscale serve status` shows the mapping;
`tailscale serve --https=8443 off` removes it.

## 4. Muse side: credential + connector

Tell Muse: "Set up the Muse-MCP-Bridge connector for
`https://<your-pc>.<your-tailnet>.ts.net:8443`." Muse will:

1. Show you a **secure entry card** for the token from step 3. Paste it there
   — it goes into Muse's secure vault and is injected as a bearer header on
   requests to your PC's hostname only. Never paste the token into chat.
2. Install `client/bridge_client.py` from this repo as a custom connector
   (Muse's `custom_connector_setup` flow), pointed at your MagicDNS host.
   The client reads the host from `MUSE_BRIDGE_HOST` or a default Muse sets
   in its installed copy; the repo copy stays generic.

## 5. Verify, in order

Ask Muse to run these through the connector; each proves one layer:

1. `health` → `{"ok": true, "servers": ["unity"]}` — tailnet + Serve + bridge.
2. `tools unity` → 7 Unity tools with read-only flags — bridge spawned the
   relay and listed its tools.
3. Call `Unity_GetConsoleLogs` → your real Editor logs, no approval needed
   (read-only).
4. Call `Unity_RunCommand` with a harmless log line → an **approval dialog
   pops on your PC** showing the exact C#; click Approve; Muse reports the
   command executed and the log line. Deny once too, and confirm Muse gets a
   clean refusal and nothing ran.

If all four pass, you are done. From here Muse can read console/scene state
freely and propose Editor changes that only happen when you approve them.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Muse cannot see your PC | Tailscale connector not approved, or PC signed into a different tailnet. Check the admin console machine list. |
| `health` times out | Bridge not running, or Serve mapping missing. `tailscale serve status` on the PC; `curl http://127.0.0.1:13387/health` locally. |
| 401 from the bridge | Token mismatch: the vault token and `MUSE_BRIDGE_TOKEN` differ. Re-enter via a fresh secure entry card; restart the bridge after changing its env. |
| `tools unity` errors / hangs | Editor not open, project not loaded, or relay path wrong. Open the project, confirm `relay_win.exe` exists, restart the bridge. |
| Approval dialog never appears | Bridge running in a session without a desktop (service/SSH), the tool was marked read-only, or `approval_mode` is `"chat"` (decisions happen in Muse instead — see HTTP_BRIDGE.md "Approval modes"). |
| Write tool "timed out" | Dialog auto-denies after its countdown. That is fail-closed by design; ask Muse to retry and approve promptly. |
| Long tool call killed at 600s | The bridge's `call_timeout_seconds` default. Design long-running tools to return a still-running status and let Muse poll. |

## Operating notes

- The bridge must be running, the PC awake, and Unity open for Unity tools.
  Nothing here wakes the PC or starts the Editor.
- Every approval decision is audit-logged on the PC
  (`logs/bridge-audit.jsonl`) with argument keys and sizes only — never the
  token or full arguments.
- Session allow-listing exists in the dialog ("allow this tool for the
  session") for repetitive safe writes; it resets when the bridge restarts.
- Adding a server = one entry in `config/servers.json` + bridge restart.
  Anything with an MCP stdio server can join: local agents, home automation,
  databases. Keep the read-only list honest — it is your auto-approve list.

## License

MIT. The bridge and this guide come from
<https://github.com/theruvial/Muse-MCP-Bridge>; issues and improvements
welcome there.
