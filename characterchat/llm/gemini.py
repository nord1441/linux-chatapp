"""Gemini API (`streamGenerateContent?alt=sse`). The key goes only in the `x-goog-api-key` header.

ToolResult -> functionResponse named after the tool ({"result": …} / {"error": …}); same-role messages are merged.
thoughtSignature is read from the call part (or a preceding non-call part) and replayed next to functionCall.
Calls get ids `<name>_<n>`. Tool schemas are reduced by [sanitize_schema] to the OpenAPI subset Gemini accepts.
"""

import json
import urllib.parse

from .http_streaming import fetch_text, sse_data, stream_call
from .types import (Assistant, Capabilities, Done, INVALID_KEY, LlmException, OTHER, RATE_LIMIT, TextDelta, ToolCall,
                    ToolResultMsg, User, model_list_unreadable, parse_object)

MAX_ERROR_MESSAGE = 300
MAX_PAGES = 5
ALLOWED = ("type", "properties", "required", "items", "enum", "description", "format", "nullable")


def _s(v):
    return v if isinstance(v, str) else None


class GeminiClient:
    capabilities = Capabilities(streaming=True, tools=True, images=True)

    def __init__(self, api_key, base_url="https://generativelanguage.googleapis.com"):
        self._key = api_key
        self.base = base_url.rstrip("/")

    def _headers(self):
        return {"x-goog-api-key": self._key}

    def stream(self, request, cancel=None):
        model = request.model[len("models/"):] if request.model.startswith("models/") else request.model
        url = f"{self.base}/v1beta/models/{urllib.parse.quote(model + ':streamGenerateContent', safe=':')}?alt=sse"
        return stream_call("POST", url, self._headers(), self._body(request), self._read_stream, cancel)

    def _read_stream(self, resp):
        stop_reason = None
        call_index = 0
        pending_signature = None
        for data in sse_data(resp.lines()):
            try:
                ev = json.loads(data.strip())
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            if isinstance(ev.get("error"), dict):
                raise self._stream_error(ev["error"])
            pf = ev.get("promptFeedback")
            if isinstance(pf, dict) and _s(pf.get("blockReason")):
                stop_reason = pf["blockReason"]
            cands = ev.get("candidates")
            cand = cands[0] if isinstance(cands, list) and cands and isinstance(cands[0], dict) else None
            if cand is None:
                continue
            content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
            for p in content.get("parts") or []:
                if not isinstance(p, dict) or p.get("thought") is True:
                    continue
                text = _s(p.get("text"))
                if text:
                    yield TextDelta(text)
                part_sig = _s(p.get("thoughtSignature")) or None
                fc = p.get("functionCall") if isinstance(p.get("functionCall"), dict) else None
                name = _s(fc.get("name")) if fc else None
                if fc is not None and name is not None:
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    sig = part_sig or pending_signature
                    pending_signature = None
                    yield ToolCall(f"{name}_{call_index}", name, json.dumps(args, ensure_ascii=False), sig)
                    call_index += 1
                elif part_sig is not None:
                    pending_signature = part_sig
            if _s(cand.get("finishReason")):
                stop_reason = cand["finishReason"]
        yield Done(stop_reason)

    @staticmethod
    def _stream_error(err):
        status, code, msg = _s(err.get("status")), err.get("code"), _s(err.get("message"))
        if status in ("UNAUTHENTICATED", "PERMISSION_DENIED") or code in (401, 403) or (msg and "API key not valid" in msg):
            kind = INVALID_KEY
        elif status == "RESOURCE_EXHAUSTED" or code == 429:
            kind = RATE_LIMIT
        else:
            kind = OTHER
        return LlmException(kind, "サーバーエラー" + (f": {msg[:MAX_ERROR_MESSAGE]}" if msg else ""))

    def list_models(self):
        try:
            return self.list_models_or_throw()
        except Exception:
            return []

    def list_models_or_throw(self):
        out = []
        token = None
        for _ in range(MAX_PAGES):
            q = {"pageSize": "1000"}
            if token:
                q["pageToken"] = token
            text = fetch_text(f"{self.base}/v1beta/models?{urllib.parse.urlencode(q)}", self._headers())
            try:
                root = json.loads(text)
                for m in root["models"]:
                    methods = [x for x in (m.get("supportedGenerationMethods") or []) if isinstance(x, str)]
                    if "generateContent" in methods and _s(m.get("name")):
                        n = m["name"]
                        out.append(n[len("models/"):] if n.startswith("models/") else n)
                token = _s(root.get("nextPageToken")) or None
            except Exception:
                raise model_list_unreadable() from None
            if token is None:
                break
        return out

    def _body(self, r):
        body = {}
        if r.system.strip():
            body["systemInstruction"] = {"parts": [{"text": r.system}]}
        body["contents"] = self._merged(r.messages)
        if r.tools:
            decls = []
            for t in r.tools:
                d = {"name": t.name, "description": t.description}
                try:
                    params = sanitize_schema(json.loads(t.input_schema_json))
                except Exception:
                    params = None
                # Gemini rejects an object schema without properties, so omit `parameters` then.
                if isinstance(params, dict) and isinstance(params.get("properties"), dict) and params["properties"]:
                    d["parameters"] = params
                decls.append(d)
            body["tools"] = [{"functionDeclarations": decls}]
        return body

    @staticmethod
    def _merged(messages):
        out = []

        def add(role, parts):
            if not parts:
                return
            if out and out[-1][0] == role:
                out[-1][1].extend(parts)
            else:
                out.append((role, list(parts)))

        for m in messages:
            if isinstance(m, User):
                parts = [{"inline_data": {"mime_type": i.mime_type, "data": i.data_base64}} for i in m.images]
                if m.text or not parts:
                    parts.append({"text": m.text})
                add("user", parts)
            elif isinstance(m, Assistant):
                parts = [{"text": m.text}] if m.text else []
                for c in m.tool_calls:
                    part = {"functionCall": {"name": c.name, "args": parse_object(c.args_json)}}
                    if c.signature:
                        part["thoughtSignature"] = c.signature
                    parts.append(part)
                add("model", parts)
            elif isinstance(m, ToolResultMsg):
                add("user", [{"functionResponse": {"name": m.name, "response": {("error" if m.is_error else "result"): m.content}}}])
        return [{"role": role, "parts": parts} for role, parts in out]


def sanitize_schema(el):
    """Reduces a JSON Schema to Gemini's subset (see the Android GeminiClient.sanitizeSchema for the full rules)."""
    if not isinstance(el, dict):
        return el
    return _node(el, top=True, finalize=True)


def _node(o, top, finalize):
    m = {}
    for k, v in o.items():
        if k not in ALLOWED:
            continue
        if k == "type":
            if isinstance(v, list):
                types = [x for x in v if isinstance(x, str)]
                first = next((t for t in types if t != "null"), None)
                if first is not None:
                    m["type"] = first
                if "null" in types:
                    m["nullable"] = True
            else:
                m[k] = v
        elif k == "properties":
            if isinstance(v, dict):
                m[k] = {name: _node(sub if isinstance(sub, dict) else {}, False, True) for name, sub in v.items()}
        elif k == "items":
            m[k] = _node(v if isinstance(v, dict) else {}, False, True)
        elif k == "nullable":
            if "nullable" not in m:
                m[k] = v
        else:
            m[k] = v
    for key in ("anyOf", "oneOf"):
        branches = [b for b in (o.get(key) or []) if isinstance(b, dict)] if isinstance(o.get(key), list) else None
        if branches is None:
            continue
        is_null = lambda b: b.get("type") == "null"  # noqa: E731
        first = next((b for b in branches if not is_null(b)), None)
        if first is not None:
            _merge_into(m, _node(first, False, False))
        if any(is_null(b) for b in branches):
            m["nullable"] = True
    if isinstance(o.get("allOf"), list):
        for b in o["allOf"]:
            if isinstance(b, dict):
                _merge_into(m, _node(b, False, False))
    if not finalize:
        return m
    if not top:
        enum = m.get("enum") if isinstance(m.get("enum"), list) else None
        typ = m.get("type") if isinstance(m.get("type"), str) else None
        non_string_enum = enum is not None and any(not isinstance(x, str) for x in enum)
        if enum is not None and (typ in ("integer", "number", "boolean") or (typ is None and non_string_enum)):
            m["enum"] = [x if isinstance(x, str) else json.dumps(x) for x in enum]
            m["type"] = "string"
        no_props = not (isinstance(m.get("properties"), dict) and m["properties"])
        if m.get("type") is None or (typ == "object" and no_props):
            m["type"] = "string"
            for k in ("properties", "required", "items"):
                m.pop(k, None)
        if m.get("type") == "array" and m.get("items") is None:
            m["items"] = {"type": "string"}
    names = set(m["properties"].keys()) if isinstance(m.get("properties"), dict) else set()
    if isinstance(m.get("required"), list):
        kept = [x for x in m["required"] if isinstance(x, str) and x in names]
        if kept:
            m["required"] = kept
        else:
            m.pop("required")
    return m


def _merge_into(m, src):
    for k, v in src.items():
        cur = m.get(k)
        if cur is None:
            m[k] = v
        elif k == "properties" and isinstance(cur, dict) and isinstance(v, dict):
            merged = dict(v)
            merged.update(cur)
            m[k] = merged
        elif k == "required" and isinstance(cur, list) and isinstance(v, list):
            m[k] = list(dict.fromkeys(cur + v))
