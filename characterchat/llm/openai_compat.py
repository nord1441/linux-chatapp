"""OpenAI-compatible `/v1/chat/completions` (OpenAI, Sakana, FastMetal). ToolResult.is_error is sent as an "Error: " prefix."""

import json

from ..util import log
from .http_streaming import fetch_text, sse_data, stream_call
from .types import (Assistant, Capabilities, Done, LlmException, OTHER, TextDelta, ToolCall, ToolResultMsg, User,
                    model_list_unreadable)


class OpenAiCompatClient:
    def __init__(self, base_url, api_key, capabilities):
        self.base = base_url.rstrip("/")
        self._key = api_key
        self.capabilities = capabilities

    def _headers(self):
        return {"Authorization": f"Bearer {self._key}"}

    def stream(self, request, cancel=None):
        return stream_call("POST", self.base + "/v1/chat/completions", self._headers(), self._body(request),
                           self._read_stream if self.capabilities.streaming else self._read_single, cancel)

    def _read_stream(self, resp):
        calls = {}
        stop_reason = None
        chars = 0
        saw_done = False
        for data in sse_data(resp.lines()):
            payload = data.strip()
            if payload == "[DONE]":
                saw_done = True
                break
            if not payload:
                continue
            try:
                choices = json.loads(payload).get("choices") or []
                choice = choices[0] if choices else None
            except Exception:
                choice = None
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                chars += len(content)
                yield TextDelta(content)
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                index = tc.get("index") if isinstance(tc.get("index"), int) else 0
                p = calls.setdefault(index, {"id": None, "name": None, "args": []})
                if isinstance(tc.get("id"), str):
                    p["id"] = tc["id"]
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if isinstance(fn.get("name"), str):
                    p["name"] = fn["name"]
                if isinstance(fn.get("arguments"), str):
                    p["args"].append(fn["arguments"])
            if isinstance(choice.get("finish_reason"), str):
                stop_reason = choice["finish_reason"]
        log("LlmStream", f"stream end: finish_reason={stop_reason} done={saw_done} chars={chars} toolCalls={len(calls)}")
        for index in sorted(calls):
            p = calls[index]
            yield ToolCall(p["id"] or f"call_{index}", p["name"] or "", "".join(p["args"]) or "{}")
        yield Done(stop_reason)

    def _read_single(self, resp):
        try:
            choice = json.loads(resp.text(16 * 1024 * 1024))["choices"][0]
        except Exception:
            raise LlmException(OTHER, "レスポンスを解析できません") from None
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        if isinstance(message.get("content"), str) and message["content"]:
            yield TextDelta(message["content"])
        for i, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            yield ToolCall(tc.get("id") or f"call_{i}", fn.get("name") or "", fn.get("arguments") or "{}")
        yield Done(choice.get("finish_reason") if isinstance(choice.get("finish_reason"), str) else None)

    def list_models(self):
        try:
            return self.list_models_or_throw()
        except Exception:
            return []

    def list_models_or_throw(self):
        text = fetch_text(self.base + "/v1/models", self._headers())
        try:
            return [m["id"] for m in json.loads(text)["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)]
        except Exception:
            raise model_list_unreadable() from None

    def _body(self, r):
        msgs = [{"role": "system", "content": r.system}] + [self._message(m) for m in r.messages]
        body = {"model": r.model, "stream": self.capabilities.streaming, "messages": msgs}
        if r.tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": json.loads(t.input_schema_json)}} for t in r.tools]
        return body

    @staticmethod
    def _message(m):
        if isinstance(m, User):
            if not m.images:
                return {"role": "user", "content": m.text}
            parts = [{"type": "image_url", "image_url": {"url": f"data:{i.mime_type};base64,{i.data_base64}"}} for i in m.images]
            if m.text:
                parts.append({"type": "text", "text": m.text})
            return {"role": "user", "content": parts}
        if isinstance(m, Assistant):
            out = {"role": "assistant", "content": None if (not m.text and m.tool_calls) else m.text}
            if m.tool_calls:
                out["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.args_json}}
                                     for c in m.tool_calls]
            return out
        if isinstance(m, ToolResultMsg):
            return {"role": "tool", "tool_call_id": m.call_id, "content": f"Error: {m.content}" if m.is_error else m.content}
        raise TypeError("unknown message")


