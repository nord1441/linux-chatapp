"""Provider-independent LLM request / event types and the shared error mapping."""

import json
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    input_schema_json: str


@dataclass(frozen=True)
class Capabilities:
    streaming: bool
    tools: bool
    images: bool = False


@dataclass(frozen=True)
class LlmImage:
    mime_type: str
    data_base64: str


@dataclass(frozen=True)
class User:
    text: str
    images: tuple = ()


@dataclass(frozen=True)
class ToolCall:
    """An LLM tool call; signature is Gemini's opaque thoughtSignature (replayed unchanged)."""
    id: str
    name: str
    args_json: str
    signature: str = None


@dataclass(frozen=True)
class Assistant:
    text: str
    tool_calls: tuple = ()


@dataclass(frozen=True)
class ToolResultMsg:
    call_id: str
    name: str
    content: str
    is_error: bool


@dataclass(frozen=True)
class LlmRequest:
    model: str
    system: str
    messages: tuple
    tools: tuple = ()


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class Done:
    stop_reason: str = None


INVALID_KEY, RATE_LIMIT, NETWORK, OTHER = "INVALID_KEY", "RATE_LIMIT", "NETWORK", "OTHER"


class LlmException(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


REDIRECT_MESSAGE = "サーバーがリダイレクトを返しました（対応していません）"
MAX_SERVER_MESSAGE = 300


def _extract_message(body):
    try:
        obj = json.loads(body)
    except Exception:
        return body
    if not isinstance(obj, dict):
        return body
    err = obj.get("error")
    if isinstance(err, dict) and isinstance(err.get("message"), str):
        return err["message"]
    if isinstance(err, str):
        return err
    if isinstance(obj.get("message"), str):
        return obj["message"]
    return body


def error_from_response(resp):
    """Maps a non-2xx response to an [LlmException]. Never includes request headers."""
    code = resp.status
    if 300 <= code <= 399:
        return LlmException(OTHER, REDIRECT_MESSAGE)
    try:
        raw = resp.read(4096 * 4)[:4096].decode("utf-8", errors="replace")
    except Exception:
        raw = None
    detail = _extract_message(raw)[:MAX_SERVER_MESSAGE].strip() if raw else ""
    if code in (401, 403):
        kind = INVALID_KEY
    elif code == 400 and raw and ("API_KEY_INVALID" in raw or "API key not valid" in raw):
        kind = INVALID_KEY
    elif code == 429:
        kind = RATE_LIMIT
    else:
        kind = OTHER
    label = {INVALID_KEY: "APIキーが無効です", RATE_LIMIT: "リクエストが多すぎます"}.get(kind, "サーバーエラー")
    return LlmException(kind, f"{label} (HTTP {code})" + (f": {detail}" if detail else ""))


def network_error(e):
    return LlmException(NETWORK, f"ネットワークエラー: {e}")


def model_list_unreadable():
    return LlmException(OTHER, "モデル一覧を読み取れませんでした")


def parse_object(s):
    try:
        v = json.loads(s)
    except Exception:
        return {}
    return v if isinstance(v, dict) else {}
