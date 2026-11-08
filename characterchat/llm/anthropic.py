"""Anthropic Messages API (`/v1/messages`, streaming).

Consecutive messages mapping to the same role are merged into one message (Anthropic requires alternating roles and
all tool_result blocks answering one assistant turn in a single user message).
"""

import json

from .http_streaming import fetch_text, sse_data, stream_call
from .types import (Assistant, Capabilities, Done, INVALID_KEY, LlmException, OTHER, RATE_LIMIT, TextDelta, ToolCall,
                    ToolResultMsg, User, model_list_unreadable, parse_object)

API_VERSION = "2023-06-01"
MAX_TOKENS = 4096
MAX_ERROR_MESSAGE = 300


class AnthropicClient:
    capabilities = Capabilities(streaming=True, tools=True, images=True)

    def __init__(self, api_key, base_url="https://api.anthropic.com"):
        self._key = api_key
        self.base = base_url.rstrip("/")

    def _headers(self):
        return {"x-api-key": self._key, "anthropic-version": API_VERSION}

    def stream(self, request, cancel=None):
        return stream_call("POST", self.base + "/v1/messages", self._headers(), self._body(request), self._read_stream, cancel)

    def _read_stream(self, resp):
        tools = {}
        stop_reason = None
        for data in sse_data(resp.lines()):
            try:
                ev = json.loads(data.strip())
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            index = ev.get("index") if isinstance(ev.get("index"), int) else 0
            t = ev.get("type")
            if t == "content_block_start":
                b = ev.get("content_block")
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tools[index] = {"id": b.get("id") or f"toolu_{index}", "name": b.get("name") or "", "args": []}
            elif t == "content_block_delta":
                d = ev.get("delta")
                if isinstance(d, dict):
                    if d.get("type") == "text_delta" and isinstance(d.get("text"), str) and d["text"]:
                        yield TextDelta(d["text"])
                    elif d.get("type") == "input_json_delta" and isinstance(d.get("partial_json"), str) and index in tools:
                        tools[index]["args"].append(d["partial_json"])
            elif t == "content_block_stop":
                p = tools.pop(index, None)
                if p is not None:
                    args = "".join(p["args"])
                    yield ToolCall(p["id"], p["name"], args if args.strip() else "{}")
            elif t == "message_delta":
                d = ev.get("delta")
                if isinstance(d, dict) and isinstance(d.get("stop_reason"), str):
                    stop_reason = d["stop_reason"]
            elif t == "message_stop":
                break
            elif t == "error":
                raise self._stream_error(ev.get("error"))
        if tools:
            raise LlmException(OTHER, "ストリームが途中で終了しました")
        yield Done(stop_reason)

    @staticmethod
    def _stream_error(err):
        err = err if isinstance(err, dict) else {}
        kind = {"authentication_error": INVALID_KEY, "permission_error": INVALID_KEY,
                "rate_limit_error": RATE_LIMIT}.get(err.get("type"), OTHER)
        msg = err.get("message") if isinstance(err.get("message"), str) else None
        return LlmException(kind, "サーバーエラー" + (f": {msg[:MAX_ERROR_MESSAGE]}" if msg else ""))

    def list_models(self):
        try:
            return self.list_models_or_throw()
        except Exception:
            return []

    def list_models_or_throw(self):
        text = fetch_text(self.base + "/v1/models?limit=1000", self._headers())
        try:
            return [m["id"] for m in json.loads(text)["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)]
        except Exception:
            raise model_list_unreadable() from None

    def _body(self, r):
        body = {"model": r.model, "max_tokens": MAX_TOKENS, "stream": True, "system": r.system,
                "messages": self._merged(r.messages)}
        if r.tools:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": json.loads(t.input_schema_json)}
                             for t in r.tools]
        return body

    @staticmethod
    def _merged(messages):
        out = []

        def add(role, blocks):
            if not blocks:
                return
            if out and out[-1][0] == role:
                out[-1][1].extend(blocks)
            else:
                out.append((role, list(blocks)))

        for m in messages:
            if isinstance(m, User):
                blocks = [{"type": "image", "source": {"type": "base64", "media_type": i.mime_type, "data": i.data_base64}}
                          for i in m.images]
                if m.text or not blocks:
                    blocks.append({"type": "text", "text": m.text})
                add("user", blocks)
            elif isinstance(m, Assistant):
                blocks = [{"type": "text", "text": m.text}] if m.text else []
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": parse_object(c.args_json)} for c in m.tool_calls]
                add("assistant", blocks)
            elif isinstance(m, ToolResultMsg):
                add("user", [{"type": "tool_result", "tool_use_id": m.call_id, "content": m.content, "is_error": m.is_error}])
        return [{"role": role, "content": blocks} for role, blocks in out]
