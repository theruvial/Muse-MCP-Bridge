"""Decide which tool calls need a human click."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from .mcp_client import ToolInfo


class Decision(Enum):
    AUTO = "auto"
    ASK = "ask"


@dataclass
class ApprovalPolicy:
    auto_approve_read_only: bool = True
    #: Tools the user chose "always allow" for, this session only (never persisted).
    session_allowed: set[str] = field(default_factory=set)

    def decide(self, tool: ToolInfo) -> Decision:
        if tool.name in self.session_allowed:
            return Decision.AUTO
        if tool.read_only and self.auto_approve_read_only:
            return Decision.AUTO
        return Decision.ASK

