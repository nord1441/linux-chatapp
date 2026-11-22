"""App-initiated Notion tool calls and the failure classification shared by the writer and the schema discovery."""

import concurrent.futures

from ..mcp.tool_host import POLICY
from ..util import log
from . import text as notion_text
from .policy_host import DENIED_PREFIX

TRANSIENT, PERMANENT = "TRANSIENT", "PERMANENT"
MAX_ECHO = 80
PERMANENT_PATTERNS = ("validation", "invalid", "object_not_found", "could not find", "does not exist")
TRANSPORT_PREFIXES = ("MCPサーバーとの通信に失敗しました", "ツールがタイムアウトしました", "ツールの実行に失敗しました")

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="notion-call")


class NotionWriteError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


def call(host, name, args_json, timeout=60, quiet=False):
    """Result text, or raises [NotionWriteError] (messages short and secret-free). quiet: do not log the error text."""
    fut = _pool.submit(host.call, name, args_json)
    try:
        result = fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise NotionWriteError(TRANSIENT, "タイムアウト") from None
    except NotionWriteError:
        raise
    except Exception as e:
        raise NotionWriteError(TRANSIENT, f"通信に失敗しました（{type(e).__name__}）") from None
    if result.is_error:
        if not quiet:
            log("NotionToolCall", f"{name} failed: {result.content[:300]}")
        raise failure_of(result.content, result.denial)
    return result.content


def failure_of(content, denial=None):
    c = content.strip()
    if denial is not None or c.startswith(DENIED_PREFIX):
        reason = c[len(DENIED_PREFIX):] if c.startswith(DENIED_PREFIX) else c
        reason = reason.lstrip(":： ")
        kind = PERMANENT if denial == POLICY else TRANSIENT
        return NotionWriteError(kind, f"許可されませんでした: {echo(reason)}")
    lower = c.lower()
    if "認証が必要です" in c or "unauthorized" in lower:
        kind = TRANSIENT
    elif any(c.startswith(p) for p in TRANSPORT_PREFIXES):
        kind = TRANSIENT
    elif any(p in lower for p in PERMANENT_PATTERNS):
        kind = PERMANENT
    else:
        kind = TRANSIENT
    return NotionWriteError(kind, f"Notionエラー: {echo(c)}")


def echo(s):
    t = notion_text.title(s)
    return t if len(t) <= MAX_ECHO else t[:MAX_ECHO] + "…"


