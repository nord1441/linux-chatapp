"""One conversation turn: LLM streaming plus the tool-execution loop.

Events (yielded by [ChatEngine.send]): ("emotion", e) at most once and before the first ("text", delta);
("tool_running", name) / ("tool_finished", name, is_error); exactly one terminal ("complete", text, emotion) or
("failed", LlmException). Never raises except [Cancelled]. Up to MAX_TOOL_ROUNDS tool rounds, then one final forced
text answer; a turn never completes empty (FALLBACK_REPLY).
"""

import json
import os
from datetime import datetime

from ..avatar.emotion import NEUTRAL, TROUBLED
from ..llm.types import (Assistant, INVALID_KEY, LlmException, LlmRequest, OTHER, TextDelta, ToolCall,
                         ToolResultMsg, User)
from ..mcp.tool_host import ToolResult
from ..util import Cancelled, log
from . import prompt
from .emotion_tag_stream import EmotionTagStream

MAX_TOOL_ROUNDS = 8
FINAL_ANSWER_ADDENDUM = "これ以上ツールは使えません。ここまでの結果だけで、キャラクターとして返事を文章で答えてください。"
FALLBACK_REPLY = "うまく答えを出せなかったよ。もう一度聞いてくれる？"


class _Turn:
    def __init__(self):
        self.text = []
        self.emotion = None
        self.out = []

    @property
    def full(self):
        return "".join(self.text)

    def show(self, o, round_text, from_finish):
        text, e = o
        candidate = e if (not from_finish or text) else None
        if self.emotion is None and (candidate is not None or text):
            self.emotion = candidate or NEUTRAL
            self.out.append(("emotion", self.emotion))
        if text:
            sep = "\n" if (not round_text and self.text) else ""
            self.out.append(("text", sep + text))
            round_text.append(text)
            self.text.append(sep + text)

    def fallback(self):
        if self.emotion is None:
            self.emotion = TROUBLED
            self.out.append(("emotion", TROUBLED))
        self.out.append(("text", FALLBACK_REPLY))
        self.text.append(FALLBACK_REPLY)

    def drain(self):
        out, self.out = self.out, []
        return out


def local_now():
    """The device clock as an aware datetime whose tzinfo carries the IANA zone name when it can be found."""
    now = datetime.now().astimezone()
    try:
        from zoneinfo import ZoneInfo
        name = os.environ.get("TZ") or os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
        if name and "/" in name or name == "UTC":
            return now.astimezone(ZoneInfo(name))
    except Exception:
        pass
    return now


class ChatEngine:
    def __init__(self, client, tools, history_turns=20, notion_database_id=lambda: None, now=None):
        self._client = client
        self._tools = tools
        self._history_turns = history_turns
        self._db = notion_database_id
        # The device's current date and time, read once per turn (tests pass a fixed one).
        self._now = now or (local_now)

    def send(self, character, history, user_text, model, cancel=None, images=()):
        try:
            yield from self._send(character, history, user_text, model, cancel, images)
        except Cancelled:
            raise
        except LlmException as e:
            yield ("failed", e)
        except Exception as e:  # never the original message: it may carry secrets
            log("ChatEngine", f"turn failed: {type(e).__name__}")
            yield ("failed", LlmException(OTHER, "予期しないエラー"))

    def _send(self, character, history, user_text, model, cancel, images=()):
        llm = self._client()
        if llm is None:
            raise LlmException(INVALID_KEY, "APIキーが設定されていません")
        offered = self._list_tools() if llm.capabilities.tools else []
        system = prompt.system(character, self._db(), tools_available=bool(offered))
        stamped = prompt.time_note(self._now()) + "\n" + user_text
        messages = self._trim(history) + [User(stamped, tuple(images))]
        turn = _Turn()
        rounds = 0
        empty_after_tools = False
        while True:
            forced = rounds == MAX_TOOL_ROUNDS or empty_after_tools
            tag = EmotionTagStream()
            round_text = []
            calls = []
            sys_text = system + "\n\n" + FINAL_ANSWER_ADDENDUM if forced else system
            for ev in llm.stream(LlmRequest(model, sys_text, tuple(messages), tuple(offered)), cancel):
                if cancel is not None and cancel.cancelled:
                    raise Cancelled()
                if isinstance(ev, TextDelta):
                    turn.show(tag.push(ev.text), round_text, False)
                    yield from turn.drain()
                elif isinstance(ev, ToolCall):
                    calls.append(ev)
            turn.show(tag.finish(), round_text, True)
            yield from turn.drain()
            if forced:
                if not turn.text:
                    turn.fallback()
                    yield from turn.drain()
                break
            if not calls or not offered:
                if not turn.text and rounds > 0:
                    empty_after_tools = True
                    continue
                if not turn.text:
                    turn.fallback()
                    yield from turn.drain()
                break
            rounds += 1
            messages.append(Assistant("".join(round_text), tuple(calls)))
            for call in calls:
                yield ("tool_running", call.name)
                result = self._execute(call, offered)
                yield ("tool_finished", call.name, result.is_error)
                messages.append(ToolResultMsg(call.id, call.name, result.content, result.is_error))
        yield ("complete", turn.full, turn.emotion or NEUTRAL)

    def _list_tools(self):
        try:
            return list(self._tools.list_tools())
        except Exception:
            return []  # MCP trouble must not stop the chat

    def _execute(self, call, offered):
        if not any(t.name == call.name for t in offered):
            return ToolResult("未知のツールです", True)
        try:
            if not isinstance(json.loads(call.args_json), dict):
                raise ValueError
        except Exception:
            return ToolResult("引数が不正です", True)
        try:
            r = self._tools.call(call.name, call.args_json)
            log("ChatEngine", f"tool {call.name}: args={len(call.args_json)}B result={len(r.content)}B error={r.is_error}")
            return r
        except Cancelled:
            raise
        except Exception:
            return ToolResult("ツールの実行に失敗しました", True)

    def _trim(self, history):
        starts = [i for i, m in enumerate(history) if isinstance(m, User)]
        if not starts or self._history_turns == 0:
            return []
        return list(history[starts[-self._history_turns:][0]:])


