"""Tool execution results and the ToolHost interface (implemented by McpHub and the Notion policy wrappers)."""

from dataclasses import dataclass

# Why the Notion policy refused a call: POLICY = never allowed; UNVERIFIED = scope could not be checked (retry may work).
POLICY, UNVERIFIED = "POLICY", "UNVERIFIED"


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool
    denial: str = None


class ToolHost:
    def list_tools(self):
        raise NotImplementedError

    def call(self, name, args_json):
        raise NotImplementedError


class SwitchingToolHost(ToolHost):
    """Resolves its delegate on every call, so server-list changes take effect at once."""

    def __init__(self, resolve):
        self._resolve = resolve

    def list_tools(self):
        return self._resolve().list_tools()

    def call(self, name, args_json):
        return self._resolve().call(name, args_json)
