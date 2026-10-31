"""MCP Streamable HTTP client (JSON-RPC 2.0 over POST, JSON or SSE responses). initialize may raise [McpError];
list_tools / call_tool never raise."""

import itertools
import json
import threading

from .. import net
from ..llm.http_streaming import sse_data
from ..llm.types import ToolDef
from .tool_host import ToolResult

PROTOCOL_VERSION = "2025-06-18"
CLIENT_VERSION = "1.0"
MAX_PAGES = 20
MAX_ERROR_CHARS = 300
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_SCHEMA = '{"type":"object"}'
REDIRECT_MESSAGE = "サーバーがリダイレクトを返しました（対応していません）"


class McpError(Exception):
    """Messages never contain header values or request bodies."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class McpUnauthorized(McpError):
    def __init__(self):
        super().__init__("認証が必要です")


class McpTooLarge(McpError):
    def __init__(self):
        super().__init__("サーバーの応答が大きすぎます")


class _NotFound(McpError):
    def __init__(self):
        super().__init__("HTTP 404")


_UNAUTHORIZED = object()


class McpClient:
    def __init__(self, server, auth, max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES):
        self.server = server
        self._auth = auth
        self._max = max_response_bytes
        self._init_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._session_id = None
        self._protocol = None
        self._initialized = False

    def initialize(self):
        with self._init_lock:
            self._do_initialize()

    def _ensure(self):
        if self._initialized:
            return
        with self._init_lock:
            if not self._initialized:
                self._do_initialize()

    def _do_initialize(self):
        self._initialized = False
        self._session_id = None
        self._protocol = None
        params = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                  "clientInfo": {"name": "CharacterChat", "version": CLIENT_VERSION}}
        resp, sid = self._exchange("initialize", params, with_protocol=False)
        result = self._result_of(resp)
        self._session_id = sid
        pv = result.get("protocolVersion")
        self._protocol = pv if isinstance(pv, str) and pv.strip() else PROTOCOL_VERSION
        self._post(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), None, True)
        self._initialized = True

    def list_tools(self):
        try:
            return self.list_tools_or_throw()
        except Exception:
            return []

    def list_tools_or_throw(self):
        out = []
        cursor = None
        for _ in range(MAX_PAGES):
            result = self._result_of(self._request("tools/list", {"cursor": cursor} if cursor else {}))
            for o in result.get("tools") or []:
                if not isinstance(o, dict) or not isinstance(o.get("name"), str) or not o["name"]:
                    continue
                desc = o.get("description") if isinstance(o.get("description"), str) else ""
                schema = json.dumps(o["inputSchema"], ensure_ascii=False) if isinstance(o.get("inputSchema"), dict) else DEFAULT_SCHEMA
                out.append(ToolDef(o["name"], desc, schema))
            nc = result.get("nextCursor")
            cursor = nc if isinstance(nc, str) and nc else None
            if cursor is None:
                break
        return out

    def call_tool(self, name, args_json):
        try:
            args = json.loads(args_json) if args_json.strip() else {}
            if not isinstance(args, dict):
                raise ValueError
        except Exception:
            return ToolResult("引数がJSONオブジェクトではありません", True)
        try:
            resp = self._request("tools/call", {"name": name, "arguments": args})
            err = resp.get("error")
            if isinstance(err, dict):
                msg = err.get("message") if isinstance(err.get("message"), str) else ""
                return ToolResult(f"MCPエラー: {msg[:MAX_ERROR_CHARS]}", True)
            result = self._result_of(resp)
            text = "\n".join(t for t in (self._block_text(b) for b in (result.get("content") or [])) if t is not None)
            return ToolResult(text, result.get("isError") is True)
        except McpTooLarge:
            return ToolResult("サーバーの応答が大きすぎます", True)
        except McpUnauthorized:
            return ToolResult("認証が必要です。設定からログインし直してください", True)
        except McpError as e:
            return ToolResult(f"MCPサーバーとの通信に失敗しました: {e.message}", True)
        except Exception:
            return ToolResult("MCPサーバーとの通信に失敗しました", True)

    @staticmethod
    def _block_text(b):
        if not isinstance(b, dict):
            return None
        t = b.get("type")
        if t == "text":
            return b.get("text") if isinstance(b.get("text"), str) else ""
        return {"image": "[image]", "audio": "[audio]", "resource": "[resource]", "resource_link": "[resource]"}.get(t, "[content]")

    def _request(self, method, params):
        self._ensure()
        try:
            return self._exchange(method, params, True)[0]
        except _NotFound:
            with self._init_lock:
                self._do_initialize()
            try:
                return self._exchange(method, params, True)[0]
            except _NotFound:
                raise McpError("HTTP 404") from None

    @staticmethod
    def _result_of(resp):
        err = resp.get("error")
        if isinstance(err, dict):
            m = err.get("message") if isinstance(err.get("message"), str) else ""
            raise McpError(f"MCPエラー: {m[:MAX_ERROR_CHARS]}")
        if not isinstance(resp.get("result"), dict):
            raise McpError("不正な応答")
        return resp["result"]

    def _exchange(self, method, params, with_protocol):
        rid = next(self._ids)
        body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, ensure_ascii=False)
        message, sid = self._post(body, rid, with_protocol)
        if message is None:
            raise McpError("応答がありません")
        return message, sid

    def _post(self, body, expect_id, with_protocol):
        retried = False
        while True:
            try:
                header = self._auth.authorization_header(self.server)
            except Exception:
                raise McpUnauthorized() from None
            if header is not None and not all(0x20 <= ord(c) <= 0x7E for c in header):
                raise McpUnauthorized()
            raw = self._execute(body, expect_id, header, with_protocol)
            if raw is _UNAUTHORIZED:
                if retried:
                    raise McpUnauthorized()
                retried = True
                try:
                    self._auth.on_unauthorized(self.server)
                except Exception:
                    pass
                continue
            return raw

    def _execute(self, body, expect_id, auth_header, with_protocol):
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if auth_header is not None:
            headers["Authorization"] = auth_header
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if with_protocol and self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        try:
            resp = net.open("POST", self.server.url, headers, body.encode("utf-8"), timeout=net.READ_TIMEOUT)
        except net.NetworkError:
            raise McpError("ネットワークエラー") from None
        with resp:
            if resp.status == 401:
                return _UNAUTHORIZED
            if resp.status == 404 and self._session_id is not None:
                raise _NotFound()
            if 300 <= resp.status <= 399:
                raise McpError(REDIRECT_MESSAGE)
            if not resp.ok:
                raise McpError(f"HTTP {resp.status}")
            sid = resp.header("Mcp-Session-Id")
            sid = sid if sid and sid.strip() else None
            if expect_id is None:
                return None, sid
            try:
                if resp.content_type() == "text/event-stream":
                    message = None
                    for data in sse_data(resp.lines(self._max, self._max * 2)):
                        o = self._parse(data)
                        if o is not None and self._is_response_for(o, expect_id):
                            message = o
                            break
                else:
                    o = self._parse(resp.text(self._max))
                    message = o if o is not None and self._is_response_for(o, expect_id) else None
            except net.LimitExceeded:
                raise McpTooLarge() from None
            except net.NetworkError:
                raise McpError("ネットワークエラー") from None
            if message is None:
                raise McpError("不正な応答")
            return message, sid

    @staticmethod
    def _parse(s):
        try:
            o = json.loads(s)
        except Exception:
            return None
        return o if isinstance(o, dict) else None

    @staticmethod
    def _is_response_for(o, rid):
        got = o.get("id")
        if isinstance(got, bool) or not isinstance(got, (int, float)) or got != rid:
            return False
        return "result" in o or "error" in o


