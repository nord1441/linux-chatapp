"""Summarizes ONE exchange with a single tool-less LLM call. Never raises: any failure -> None (caller falls back)."""

import concurrent.futures
import re

from ..llm.types import LlmRequest, TextDelta, User
from ..util import CancelToken

MAX_INPUT_CHARS = 2000
TIMEOUT = 30
MAX_TITLE_CHARS = 20
MAX_LINES = 3
BOLD = re.compile(r"\*\*|__")
LEADING_MARKS = re.compile(r"^(?:#+\s*|[-*>]\s+|[・•]\s*|\d{1,2}[.)]\s+)")
LABEL = re.compile(r"^(?:タイトル|要約|題)\s*[:：]\s*")
RULES = "マークダウン、記号の装飾、リンク、URLは使わず、プレーンテキストだけで書いてください。"
SYSTEM = f"あなたは会話の記録係です。次のユーザーとキャラクターの1回のやり取りを、日本語で3行以内の短い要約にしてください。{RULES}"
SYSTEM_WITH_TITLE = ("あなたは会話の記録係です。次のユーザーとキャラクターの1回のやり取りについて、"
                     f"1行目に20文字以内のタイトル、2行目以降に日本語で3行以内の短い要約を書いてください。{RULES}")

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="summarizer")


class Summarizer:
    def __init__(self, client, model):
        self._client = client
        self._model = model

    def summarize(self, user_text, assistant_text, want_title):
        """(title, text) or None; title is '' unless requested. Raw LLM text: neutralize before writing."""
        try:
            c = self._client()
            if c is None:
                return None
            req = LlmRequest(self._model(), SYSTEM_WITH_TITLE if want_title else SYSTEM,
                             (User(f"ユーザー:\n{user_text[:MAX_INPUT_CHARS]}\n\nキャラクター:\n{assistant_text[:MAX_INPUT_CHARS]}"),), ())
            cancel = CancelToken()

            def run():
                return "".join(ev.text for ev in c.stream(req, cancel) if isinstance(ev, TextDelta))

            fut = _pool.submit(run)
            try:
                out = fut.result(timeout=TIMEOUT)
            except concurrent.futures.TimeoutError:
                cancel.cancel()
                return None
            return self._parse(out, want_title)
        except Exception:
            return None

    @staticmethod
    def _clean(line):
        s = BOLD.sub("", line.strip())
        s = LEADING_MARKS.sub("", s)
        return LABEL.sub("", s).strip()

    def _parse(self, raw, want_title):
        lines = [x for x in (self._clean(l) for l in raw.splitlines()) if x.strip()]
        if not lines:
            return None
        if not want_title:
            return ("", "\n".join(lines[:MAX_LINES]))
        title = lines[0][:MAX_TITLE_CHARS]
        body = lines[1:1 + MAX_LINES]
        return (title, "\n".join(body) if body else lines[0])
