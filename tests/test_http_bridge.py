"""HTTP bridge tests against a fake stdio MCP server (tests/fake_mcp_server.py)."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from muse_bridge.http_bridge import (
    ApprovalDecision,
    Bridge,
    BridgeSettings,
    build_server,
    format_arguments_for_display,
    load_settings,
)
from muse_bridge.mcp_client import ServerConfig

FAKE_SERVER = Path(__file__).parent / "fake_mcp_server.py"
TOKEN = "test-token-not-a-real-secret"


class FakeApprover:
    """Injectable approver: optionally blocks until the test releases it."""

    def __init__(self) -> None:
        self.calls: list = []
        self.decision = ApprovalDecision(True)
        self.block = False
        self.release = threading.Event()
        self.entered = threading.Event()

    def __call__(self, request, timeout_seconds):
        self.calls.append(request)
        self.entered.set()
        if self.block:
            assert self.release.wait(timeout=10), "test never released the approver"
        return self.decision


def make_env(tmp_path, approval_mode="dialog"):
    state_file = tmp_path / "fake-state.txt"
    servers = {
        "fake": ServerConfig(
            command=sys.executable,
            args=[str(FAKE_SERVER)],
            env={"FAKE_MCP_STATE": str(state_file)},
            read_only_tools={"config_readonly"},
        )
    }
    settings = BridgeSettings(
        host="127.0.0.1", port=0, token=TOKEN,
        approval_timeout_seconds=30,
        approval_mode=approval_mode,
        audit_log=tmp_path / "logs" / "bridge-audit.jsonl",
    )
    approver = FakeApprover()
    bridge = Bridge(settings, servers, approver=approver)
    httpd = build_server(bridge)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return base, approver, state_file, settings, httpd, bridge


@pytest.fixture()
def bridge_env(tmp_path):
    state_file = tmp_path / "fake-state.txt"
    servers = {
        "fake": ServerConfig(
            command=sys.executable,
            args=[str(FAKE_SERVER)],
            env={"FAKE_MCP_STATE": str(state_file)},
            read_only_tools={"config_readonly"},
        )
    }
    settings = BridgeSettings(
        host="127.0.0.1",
        port=0,  # ephemeral
        token=TOKEN,
        approval_timeout_seconds=30,
        audit_log=tmp_path / "logs" / "bridge-audit.jsonl",
    )
    approver = FakeApprover()
    bridge = Bridge(settings, servers, approver=approver)
    httpd = build_server(bridge)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, approver, state_file, settings
    httpd.shutdown()
    httpd.server_close()
    bridge.shutdown()


def request(base, method, path, body=None, token=TOKEN):
    req = urllib.request.Request(base + path, method=method)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def poll_approval(base, approval_id, want=("done", "denied", "expired"), timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, payload = request(base, "GET", f"/v1/approvals/{approval_id}")
        assert status == 200
        if payload["status"] in want:
            return payload
        time.sleep(0.05)
    raise AssertionError(f"approval {approval_id} never reached {want}")


def test_health_needs_no_auth(bridge_env):
    base, _approver, _state, _settings = bridge_env
    status, payload = request(base, "GET", "/health", token=None)
    assert status == 200
    assert payload == {"ok": True, "servers": ["fake"], "approval_mode": "dialog",
                       "allow_all_remaining_seconds": 0}


def test_unauthorized_without_or_with_wrong_token(bridge_env):
    base, _approver, _state, _settings = bridge_env
    assert request(base, "GET", "/v1/servers", token=None)[0] == 401
    assert request(base, "GET", "/v1/servers", token="wrong")[0] == 401
    assert request(base, "POST", "/v1/servers/fake/call", {"tool": "get_status"}, token=None)[0] == 401


def test_servers_lazy_then_tools_with_read_only_flags(bridge_env):
    base, _approver, _state, _settings = bridge_env
    status, payload = request(base, "GET", "/v1/servers")
    assert status == 200
    assert payload["servers"] == [
        {"name": "fake", "connected": False, "tool_count": None, "error": None}
    ]

    status, payload = request(base, "GET", "/v1/servers/fake/tools")
    assert status == 200
    tools = {t["name"]: t for t in payload["tools"]}
    assert tools["get_status"]["read_only"] is True       # server hint
    assert tools["config_readonly"]["read_only"] is True  # config allowlist
    assert tools["write_thing"]["read_only"] is False
    assert tools["write_thing"]["input_schema"]["type"] == "object"

    status, payload = request(base, "GET", "/v1/servers")
    assert payload["servers"][0]["connected"] is True
    assert payload["servers"][0]["tool_count"] == 4


def test_read_only_call_executes_immediately(bridge_env):
    base, approver, _state, _settings = bridge_env
    status, payload = request(
        base, "POST", "/v1/servers/fake/call", {"tool": "get_status", "arguments": {}}
    )
    assert status == 200
    assert payload["ok"] is True
    assert payload["content"] == {"status": "ok"}
    assert approver.calls == []


def test_image_content_rides_along_when_small(bridge_env):
    base, _approver, _state, _settings = bridge_env
    status, payload = request(
        base, "POST", "/v1/servers/fake/call", {"tool": "get_image", "arguments": {}}
    )
    assert status == 200
    assert payload["ok"] is True
    assert payload["images"][0]["mime_type"] == "image/png"
    assert payload["images"][0]["data"]  # base64 present


def test_write_call_waits_for_approval_then_executes(bridge_env):
    base, approver, state_file, _settings = bridge_env
    approver.block = True
    approver.decision = ApprovalDecision(True)

    status, payload = request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "write_thing", "arguments": {"value": "hello"}},
    )
    assert status == 202
    assert payload["status"] == "pending"
    approval_id = payload["approval_id"]

    assert approver.entered.wait(timeout=10)
    # Not executed while the dialog is still open.
    assert not state_file.exists() or state_file.read_text() == ""
    status, payload = request(base, "GET", f"/v1/approvals/{approval_id}")
    assert payload["status"] == "pending"

    approver.release.set()
    final = poll_approval(base, approval_id)
    assert final["status"] == "done"
    assert final["result"]["ok"] is True
    assert final["result"]["content"] == "wrote hello"
    assert state_file.read_text().strip() == "write_thing:hello"


def test_deny_path_never_executes(bridge_env):
    base, approver, state_file, _settings = bridge_env
    approver.decision = ApprovalDecision(False, reason="not now")

    status, payload = request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "write_thing", "arguments": {"value": "nope"}},
    )
    assert status == 202
    final = poll_approval(base, payload["approval_id"])
    assert final["status"] == "denied"
    assert final["reason"] == "not now"
    assert final["result"] is None
    assert not state_file.exists() or state_file.read_text() == ""


def test_session_allow_list_skips_future_dialogs(bridge_env):
    base, approver, state_file, _settings = bridge_env
    approver.decision = ApprovalDecision(True, allow_session=True)

    status, payload = request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "write_thing", "arguments": {"value": "first"}},
    )
    assert status == 202
    assert poll_approval(base, payload["approval_id"])["status"] == "done"
    assert len(approver.calls) == 1

    status, payload = request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "write_thing", "arguments": {"value": "second"}},
    )
    assert status == 200  # executed at once, no second dialog
    assert payload["content"] == "wrote second"
    assert len(approver.calls) == 1
    assert state_file.read_text().splitlines() == [
        "write_thing:first",
        "write_thing:second",
    ]


def test_unknown_server_tool_and_bad_arguments(bridge_env):
    base, _approver, _state, _settings = bridge_env
    assert request(base, "GET", "/v1/servers/nope/tools")[0] == 404
    assert request(
        base, "POST", "/v1/servers/nope/call", {"tool": "get_status"}
    )[0] == 404
    assert request(
        base, "POST", "/v1/servers/fake/call", {"tool": "no_such_tool"}
    )[0] == 400
    assert request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "get_status", "arguments": ["not", "an", "object"]},
    )[0] == 400
    assert request(base, "GET", "/v1/approvals/deadbeef")[0] == 404


def test_audit_log_records_decisions_without_secrets(bridge_env):
    base, approver, _state, settings = bridge_env
    approver.decision = ApprovalDecision(True)
    request(base, "POST", "/v1/servers/fake/call", {"tool": "get_status", "arguments": {}})
    status, payload = request(
        base, "POST", "/v1/servers/fake/call",
        {"tool": "write_thing", "arguments": {"value": "sensitive-value"}},
    )
    poll_approval(base, payload["approval_id"])

    lines = settings.audit_log.read_text().strip().splitlines()
    records = [json.loads(line) for line in lines]
    events = [r["event"] for r in records]
    assert "approval_requested" in events
    assert events.count("call_executed") == 2
    executed = [r for r in records if r["event"] == "call_executed"]
    assert {r["decision"] for r in executed} == {"auto_read_only", "approved"}
    raw = settings.audit_log.read_text()
    assert TOKEN not in raw
    assert "sensitive-value" not in raw  # arg keys + size only, never values


def test_format_arguments_keeps_csharp_readable():
    code = "internal class CommandScript : IRunCommand\n{\n    public void Execute() {}\n}"
    shown = format_arguments_for_display({"code": code, "count": 3})
    assert code in shown  # raw, not \n-escaped
    assert "count: 3" in shown


def test_load_settings_generates_and_reuses_token(tmp_path):
    first = load_settings(tmp_path, environ={})
    assert first.token_generated is True
    assert first.token
    saved = json.loads((tmp_path / "bridge.local.json").read_text())
    assert saved["token"] == first.token

    second = load_settings(tmp_path, environ={})
    assert second.token == first.token
    assert second.token_generated is False

    env = load_settings(tmp_path, environ={"MUSE_BRIDGE_TOKEN": "from-env"})
    assert env.token == "from-env"


def test_chat_approval_mode_approve_and_deny(tmp_path):
    base, approver, state_file, settings, httpd, bridge = make_env(tmp_path, "chat")
    try:
        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "hi"}})
        assert status == 202
        aid = payload["approval_id"]
        # No dialog in chat mode.
        assert approver.calls == []
        status, _ = request(base, "POST", f"/v1/approvals/{aid}/approve", {})
        assert status == 200
        done = poll_approval(base, aid)
        assert done["status"] == "done"
        # Second decision loses.
        status, _ = request(base, "POST", f"/v1/approvals/{aid}/deny", {})
        assert status == 409

        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "no"}})
        aid2 = payload["approval_id"]
        status, _ = request(base, "POST", f"/v1/approvals/{aid2}/deny",
                            {"reason": "not now"})
        assert status == 200
        denied = poll_approval(base, aid2)
        assert denied["status"] == "denied"
        assert denied["reason"] == "not now"
    finally:
        httpd.shutdown(); httpd.server_close(); bridge.shutdown()


def test_dialog_mode_refuses_chat_decisions(bridge_env):
    base, approver, state_file, settings = bridge_env
    approver.block = True
    status, payload = request(base, "POST", "/v1/servers/fake/call",
                              {"tool": "write_thing", "arguments": {"value": "hi"}})
    assert status == 202
    aid = payload["approval_id"]
    status, payload = request(base, "POST", f"/v1/approvals/{aid}/approve", {})
    assert status == 403
    approver.release.set()
    assert poll_approval(base, aid)["status"] == "done"


def test_allow_all_window_and_session_allow(tmp_path):
    base, approver, state_file, settings, httpd, bridge = make_env(tmp_path, "chat")
    try:
        # Approve with allow-all for 5 hours: this call runs, later writes
        # execute immediately with no approval round-trip.
        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "a"}})
        aid = payload["approval_id"]
        status, _ = request(base, "POST", f"/v1/approvals/{aid}/approve",
                            {"allow_all_hours": 5})
        assert status == 200
        assert poll_approval(base, aid)["status"] == "done"
        status, payload = request(base, "GET", "/health", token=None)
        assert payload["allow_all_remaining_seconds"] > 4 * 3600
        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "b"}})
        assert status == 200  # executed immediately, no 202

        # Revoke: writes need approval again. Session-allow then covers
        # this tool for the rest of the bridge session.
        status, _ = request(base, "POST", "/v1/allow-all", {"hours": 0})
        assert status == 200
        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "c"}})
        assert status == 202
        aid = payload["approval_id"]
        status, _ = request(base, "POST", f"/v1/approvals/{aid}/approve",
                            {"allow_session": True})
        assert status == 200
        assert poll_approval(base, aid)["status"] == "done"
        status, payload = request(base, "POST", "/v1/servers/fake/call",
                                  {"tool": "write_thing", "arguments": {"value": "d"}})
        assert status == 200
    finally:
        httpd.shutdown(); httpd.server_close(); bridge.shutdown()
