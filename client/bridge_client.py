#!/usr/bin/env python3
"""Muse-side client for the Muse MCP Bridge.

Talks to https://<your-pc>.<your-tailnet>.ts.net:8443 (Tailscale Serve in
front of the bridge on your PC's loopback :13387) through Muse's Tailscale
proxy. Set MUSE_BRIDGE_HOST to your PC's full MagicDNS name; it must match
the host registered for the custom connector credential.
The bearer token never appears here: it lives in the registered connection
custom.muse-mcp-bridge and Muse swaps the surrogate in on the wire.

Usage:
    bridge_client.py health
    bridge_client.py servers
    bridge_client.py tools <server>
    bridge_client.py call <server> <tool> '<json arguments>' [--wait]
                     [--wait-timeout SECONDS] [--images-dir DIR]

Read-only tools return their result directly. Non-read-only tools return
202 + an approval_id (a dialog appears on your PC's desktop); --wait polls
until the call is done, denied, or expired.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response  # noqa: E402

HOST = os.environ.get("MUSE_BRIDGE_HOST", "your-pc.your-tailnet.ts.net")
BASE_URL = f"https://{HOST}:8443"
PROVIDER = "custom.muse-mcp-bridge"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("redirect refused; verify the bridge endpoint")


def _opener() -> urllib.request.OpenerDirector:
    # Ordinary networking does not reach the tailnet: reuse the runtime
    # proxy with only its port changed to 3130 (the Tailscale proxy).
    proxy = os.environ["HTTPS_PROXY"].rsplit(":", 1)[0] + ":3130"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy}), _NoRedirect()
    )


def _request(method: str, path: str, body: dict | None = None, auth: bool = True):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE_URL + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if auth:
        add_surrogate_to_request(request, PROVIDER, allowed_hosts=[HOST])
    try:
        with _opener().open(request, timeout=660) as response:
            return response.status, read_json_response(response)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {"ok": False, "error": f"HTTP {e.code}"}


def _save_images(payload: dict, images_dir: str | None) -> dict:
    """Optionally write result images to disk instead of dumping base64."""
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    images = result.get("images") if isinstance(result, dict) else None
    if not images or not images_dir:
        return payload
    out_dir = Path(images_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for i, image in enumerate(images):
        ext = image.get("mime_type", "image/png").split("/")[-1]
        path = out_dir / f"bridge-image-{int(time.time())}-{i}.{ext}"
        path.write_bytes(base64.b64decode(image["data"]))
        saved.append(str(path))
    result["images"] = [{"saved_to": p} for p in saved]
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health")
    sub.add_parser("servers")
    tools = sub.add_parser("tools")
    tools.add_argument("server")
    call = sub.add_parser("call")
    call.add_argument("server")
    call.add_argument("tool")
    call.add_argument("arguments", nargs="?", default="{}", help="JSON object")
    call.add_argument("--wait", action="store_true", help="poll approval to completion")
    call.add_argument("--wait-timeout", type=float, default=900.0)
    call.add_argument("--images-dir", default=None)
    approval = sub.add_parser("approval", help="show one approval's status/result")
    approval.add_argument("approval_id")
    approve = sub.add_parser(
        "approve", help="relay the user's chat approval (approval_mode chat/both). "
        "Only after the user explicitly approved this exact call in chat.")
    approve.add_argument("approval_id")
    approve.add_argument("--session", action="store_true",
                         help="also allow this tool for the bridge session (always allow)")
    approve.add_argument("--allow-all-hours", type=float, default=None,
                         help="also allow ALL write commands for this many hours")
    allow_all = sub.add_parser(
        "allow-all", help="allow all write commands for N hours (0 revokes). "
        "Only on the user's explicit instruction in chat.")
    allow_all.add_argument("hours", type=float)
    deny = sub.add_parser("deny", help="relay the user's chat denial")
    deny.add_argument("approval_id")
    deny.add_argument("reason", nargs="?", default=None)
    args = parser.parse_args(argv)

    if args.command == "health":
        status, payload = _request("GET", "/health", auth=False)
    elif args.command == "servers":
        status, payload = _request("GET", "/v1/servers")
    elif args.command == "tools":
        status, payload = _request("GET", f"/v1/servers/{args.server}/tools")
    elif args.command == "approval":
        status, payload = _request("GET", f"/v1/approvals/{args.approval_id}")
    elif args.command == "approve":
        body = {"allow_session": args.session}
        if args.allow_all_hours:
            body["allow_all_hours"] = args.allow_all_hours
        status, payload = _request(
            "POST", f"/v1/approvals/{args.approval_id}/approve", body)
    elif args.command == "allow-all":
        status, payload = _request("POST", "/v1/allow-all", {"hours": args.hours})
    elif args.command == "deny":
        status, payload = _request(
            "POST", f"/v1/approvals/{args.approval_id}/deny",
            {"reason": args.reason} if args.reason else {})
    else:
        try:
            arguments = json.loads(args.arguments)
        except json.JSONDecodeError as e:
            print(json.dumps({"ok": False, "error": f"arguments not JSON: {e}"}))
            return 2
        if not isinstance(arguments, dict):
            print(json.dumps({"ok": False, "error": "arguments must be a JSON object"}))
            return 2
        status, payload = _request(
            "POST",
            f"/v1/servers/{args.server}/call",
            {"tool": args.tool, "arguments": arguments},
        )
        if status == 202 and args.wait:
            approval_id = payload["approval_id"]
            deadline = time.monotonic() + args.wait_timeout
            while time.monotonic() < deadline:
                time.sleep(2)
                status, payload = _request("GET", f"/v1/approvals/{approval_id}")
                if payload.get("status") in ("done", "denied", "expired"):
                    break
            else:
                payload = {
                    "ok": False,
                    "error": f"still {payload.get('status')} after {args.wait_timeout}s",
                    "approval_id": approval_id,
                }
                print(json.dumps(payload, indent=2))
                return 1
        payload = _save_images(payload, args.images_dir)

    print(json.dumps(payload, indent=2))
    if status >= 400 or payload.get("ok") is False:
        return 1
    if payload.get("status") in ("denied", "expired"):
        return 1
    result = payload.get("result")
    if isinstance(result, dict) and result.get("ok") is False:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
