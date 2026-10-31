"""Wraps a hub so the Notion server's tools (`<serverId>__<tool>`) are filtered and audited; others pass through."""

import re

from ..mcp.tool_host import ToolHost, ToolResult, UNVERIFIED
from .scope_policy import GENERIC_REASON

SERVER_ID = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,39}")
DENIED_PREFIX = "この操作は許可されていません"


class PolicyToolHost(ToolHost):
    def __init__(self, inner, policy, notion_server_id):
        if not SERVER_ID.fullmatch(notion_server_id):
            raise ValueError("invalid notion server id")
        self._inner = inner
        self._policy = policy
        self._prefix = notion_server_id + "__"

    def _bare(self, name):
        return name[len(self._prefix):] if name.lower().startswith(self._prefix.lower()) else None

    def list_tools(self):
        out = []
        for t in self._inner.list_tools():
            bare = self._bare(t.name)
            if bare is None or self._policy.is_exposed(bare):
                out.append(t)
        return out

    def call(self, name, args_json):
        bare = self._bare(name)
        if bare is None:
            return self._inner.call(name, args_json)
        try:
            verdict = self._policy.audit(bare, args_json)
        except Exception:
            verdict = ("deny", GENERIC_REASON, UNVERIFIED)
        if verdict[0] == "allow":
            return self._inner.call(name, verdict[1])
        return ToolResult(f"{DENIED_PREFIX}: {verdict[1]}", True, verdict[2])
