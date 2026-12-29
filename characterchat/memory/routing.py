"""Which MCP servers the LLM may reach, and how. The single exact Notion MCP server is reachable only through the
policy host; every other Notion-like server is excluded; the rest pass through untouched."""

import re
import urllib.parse

from ..llm.types import ToolDef
from ..mcp.tool_host import POLICY, ToolHost, ToolResult

POLICY_ID = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,39}")
HOST = "mcp.notion.com"

# The chat only reads Notion. These short definitions of our own replace the server's, which are thousands of tokens
# and are re-sent with every request.
CHAT_NOTION_TOOLS = {t.name: t for t in (
    ToolDef("notion-search", "過去の会話の記録を検索する。",
            '{"type":"object","properties":{"query":{"type":"string","description":"検索する言葉"},'
            '"page_size":{"type":"integer","description":"件数（既定10）"}},"required":["query"]}'),
    ToolDef("notion-fetch", "検索で見つけた記録のページを読む。",
            '{"type":"object","properties":{"id":{"type":"string","description":"ページのIDまたはURL"}},'
            '"required":["id"]}'),
)}


def is_notion_mcp_url(url):
    """True only for https://mcp.notion.com[:443]/… (exact host, no userinfo)."""
    s = url.strip()
    if not s or any(c == "\\" or c.isspace() or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in s):
        return False
    if not s.lower().startswith("https://"):
        return False
    authority = re.split(r"[/?#]", s[len("https://"):], maxsplit=1)[0]
    if "@" in authority:
        return False
    try:
        u = urllib.parse.urlsplit(s)
        port = u.port or 443
    except ValueError:
        return False
    return u.scheme.lower() == "https" and (u.hostname or "") == HOST and port == 443 and not u.username and not u.password


def is_notion_like(url):
    s = url.strip()
    try:
        u = urllib.parse.urlsplit(s)
        host = u.hostname
        if u.scheme.lower() not in ("http", "https") or not host:
            return True
    except ValueError:
        return True
    if "notion" in host.lower():
        return True
    authority = re.split(r"[/?#]", s.split("://", 1)[1] if "://" in s else s, maxsplit=1)[0]
    return "notion" in authority.lower()


def is_excluded_from_llm(server):
    return is_notion_like(server.url) and not is_notion_mcp_url(server.url)


def choose_notion_server(servers):
    c = [s for s in servers if s.enabled and POLICY_ID.fullmatch(s.id) and is_notion_mcp_url(s.url)]
    return min(c, key=lambda s: s.id) if c else None


def unwrapped_servers(servers):
    return [s for s in servers if s.enabled and not is_notion_like(s.url)]


class NotionRoutedToolHost(ToolHost):
    """Sends the Notion server's tools to [notion] (the policy host) and everything else to [others]. Of Notion's
    tools only CHAT_NOTION_TOOLS can be listed or called; the app's writers (memory, backup) do not go through here."""

    def __init__(self, notion_server_id, notion, others):
        self._prefix = (notion_server_id + "__").lower()
        self._notion = notion
        self._others = others

    def _is_notion(self, name):
        return name.lower().startswith(self._prefix)

    def _compact(self, name):
        """Our definition for the Notion tool [name], or None when the chat does not use that tool."""
        d = CHAT_NOTION_TOOLS.get(name[len(self._prefix):]) if self._is_notion(name) else None
        return None if d is None else ToolDef(name, d.description, d.input_schema_json)

    def list_tools(self):
        return [d for t in self._notion.list_tools() if (d := self._compact(t.name)) is not None] + \
            [t for t in self._others.list_tools() if not self._is_notion(t.name)]

    def call(self, name, args_json):
        if not self._is_notion(name):
            return self._others.call(name, args_json)
        if self._compact(name) is None:
            return ToolResult("この操作は許可されていません", True, POLICY)
        return self._notion.call(name, args_json)
