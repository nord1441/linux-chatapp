"""Aggregates the tools of all enabled MCP servers as `<serverId>__<toolName>` and routes calls back."""

import concurrent.futures
import re
import threading

from .tool_host import ToolHost, ToolResult

CALL_TIMEOUT = 60
LIST_TIMEOUT = 30
VALID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
INVALID_CHARS = re.compile(r"[^a-zA-Z0-9_-]")
UNKNOWN = ToolResult("未知のツールです", True)

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp")


def exposed_name(server_id, tool):
    raw = f"{server_id}__{tool}"
    return raw if VALID.fullmatch(raw) else INVALID_CHARS.sub("_", raw)[:64]


class McpHub(ToolHost):
    def __init__(self, servers, client_factory):
        """servers(): current server list (already filtered by the caller)."""
        self._servers = servers
        self._factory = client_factory
        self._lock = threading.Lock()
        self._clients = {}
        self._routes = None

    def client_for(self, s):
        key = (s.url, s.auth)
        with self._lock:
            cached = self._clients.get(s.id)
            if cached and cached[0] == key:
                return cached[1]
            c = self._factory(s)
            self._clients[s.id] = (key, c)
            return c

    def list_tools(self):
        enabled = [s for s in self._servers() if s.enabled]
        futures = [_pool.submit(lambda s=s: self.client_for(s).list_tools()) for s in enabled]
        per_server = []
        for f in futures:
            try:
                per_server.append(f.result(timeout=LIST_TIMEOUT))
            except Exception:
                per_server.append([])
        out = []
        routes = {}
        for s, tools in zip(enabled, per_server):
            for t in tools:
                if t.name in s.disabled_tools:
                    continue
                name = exposed_name(s.id, t.name)
                if name in routes:
                    continue
                routes[name] = (s.id, t.name)
                out.append(type(t)(name, t.description, t.input_schema_json))
        self._routes = routes
        return out

    def call(self, name, args_json):
        routes = self._routes
        if routes is None:
            self.list_tools()
            routes = self._routes
        route = (routes or {}).get(name)
        if route is None:
            return UNKNOWN
        server = next((s for s in self._servers() if s.id == route[0] and s.enabled), None)
        if server is None or route[1] in server.disabled_tools:
            return UNKNOWN
        fut = _pool.submit(lambda: self.client_for(server).call_tool(route[1], args_json))
        try:
            return fut.result(timeout=CALL_TIMEOUT)
        except concurrent.futures.TimeoutError:
            return ToolResult("ツールがタイムアウトしました", True)
        except Exception:
            return ToolResult("ツールの実行に失敗しました", True)


