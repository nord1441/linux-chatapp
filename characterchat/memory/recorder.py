"""Long-term memory: one Notion page per session, one summary bullet per turn, through a persistent queue
(SQLite pending_ops) so failures never block the chat and ops replay in order (at-least-once)."""

import json
import threading
import time
from datetime import datetime

from ..util import log
from . import ids, text as notion_text
from .tool_call import NotionWriteError, PERMANENT

MAX_ATTEMPTS = 8
FALLBACK_PART = 120
FALLBACK_MAX = 300
ERROR_MAX = 160
DEPENDENT_ERROR = "ページを作成できなかったため実行できません"
DONE, RETRY = "DONE", "RETRY"


def _ellipsize(s, n):
    return s if len(s) <= n else s[:n] + "…"


class MemoryRecorder:
    def __init__(self, writer, summarizer, chats, pending, database_id, scheduler, clock_ms=lambda: int(time.time() * 1000)):
        self._writer = writer
        self._summarizer = summarizer
        self._chats = chats
        self._pending = pending
        self._db = database_id
        self._scheduler = scheduler
        self._clock = clock_ms
        self._flush_lock = threading.Lock()
        self._turn_lock = threading.Lock()

    def on_turn_complete(self, session, character_name, llm_label, user_text, assistant_text, now_ms):
        """Records one finished turn (blocking: call off the UI thread). Never raises."""
        try:
            with self._turn_lock:
                was_empty = self._enqueue_turn(session, character_name, llm_label, user_text, assistant_text, now_ms)
            if was_empty is None:
                return
            self._schedule()
            if was_empty and self.flush() == RETRY:
                self._schedule()
        except Exception as e:
            log("MemoryRecorder", f"turn not recorded: {type(e).__name__}")

    def _enqueue_turn(self, session, character_name, llm_label, user_text, assistant_text, now_ms):
        db = (self._db() or "").strip()
        if not db:
            return None
        current = self._chats.get(session.id) or session
        needs_page = current.notion_page_id is None
        summary = self._summarizer.summarize(user_text, assistant_text, needs_page)
        text = notion_text.summary(summary[1]) if summary else ""
        if not text.strip():
            text = self._fallback(user_text, assistant_text)
        created = self._clock()
        create = None
        if needs_page:
            title = notion_text.title(summary[0]) if summary else ""
            if not title.strip():
                title = notion_text.title(f"{character_name} {datetime.fromtimestamp(now_ms / 1000).strftime('%Y-%m-%d %H:%M')}")
            payload = {"databaseId": db, "title": title, "characterName": notion_text.title(character_name),
                       "llmLabel": notion_text.title(llm_label), "startedAt": current.started_at}
            create = {"sessionId": session.id, "kind": "CREATE_PAGE", "payloadJson": json.dumps(payload, ensure_ascii=False),
                      "createdAt": created}
        append = {"sessionId": session.id, "kind": "APPEND",
                  "payloadJson": json.dumps({"summaryText": text, "at": now_ms}, ensure_ascii=False), "createdAt": created}
        return self._pending.enqueue_turn(create, append)

    def _schedule(self):
        try:
            self._scheduler.schedule()
        except Exception:
            pass

    @staticmethod
    def _fallback(user_text, assistant_text):
        n = notion_text.summary(f"ユーザー: {_ellipsize(user_text, FALLBACK_PART)}\nキャラ: {_ellipsize(assistant_text, FALLBACK_PART)}")
        return n if len(n) <= FALLBACK_MAX else n[:FALLBACK_MAX - 1] + "…"

    def flush(self):
        """Runs PENDING ops in id order; a session with a transient failure stops for this pass."""
        with self._flush_lock:
            blocked, seen = set(), set()
            while True:
                op = next((o for o in self._pending.list_pending() if o["sessionId"] not in blocked and o["id"] not in seen), None)
                if op is None:
                    break
                seen.add(op["id"])
                if not self._execute(op):
                    blocked.add(op["sessionId"])
            return RETRY if blocked else DONE

    def _execute(self, op):
        try:
            try:
                p = json.loads(op["payloadJson"])
            except Exception:
                raise NotionWriteError(PERMANENT, "corrupt payload") from None
            if op["kind"] == "CREATE_PAGE":
                pid = self._writer.create_session_page(p["databaseId"], p["title"], p["characterName"], p["llmLabel"], p["startedAt"])
                page_id = ids.normalize(pid) if pid else None
                if page_id is None:
                    raise NotionWriteError(PERMANENT, "invalid page id")
                self._pending.complete_create_page(op["id"], op["sessionId"], page_id, p["title"], ids.normalize(p["databaseId"]))
            else:
                row = self._chats.get(op["sessionId"])
                if row is None or row.notion_page_id is None:
                    raise NotionWriteError(PERMANENT, "page not created")
                self._writer.append_summary(row.notion_page_id, p["summaryText"], p["at"])
                self._pending.delete(op["id"])
            return True
        except Exception as e:
            return self._failed(op, e)

    def _failed(self, op, e):
        attempts = op["attempts"] + 1
        if isinstance(e, NotionWriteError):
            error = notion_text.title(f"{e.kind}: {e.message}")[:ERROR_MAX]
        else:
            error = type(e).__name__[:ERROR_MAX]
        permanent = (isinstance(e, NotionWriteError) and e.kind == PERMANENT) or attempts >= MAX_ATTEMPTS
        if not permanent:
            self._pending.update_state(op["id"], "PENDING", attempts, error)
            return False
        self._pending.fail(op["id"], op["sessionId"], attempts, error, op["kind"] == "CREATE_PAGE", DEPENDENT_ERROR)
        return True

    def retry_failed(self):
        return self._pending.retry_failed()


class FlushScheduler:
    """Background flush with exponential backoff (the WorkManager job of the Android app). Coalesces requests."""

    BACKOFF_START = 30
    BACKOFF_MAX = 30 * 60

    def __init__(self, run):
        self._run = run
        self._wake = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    def schedule(self):
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="notion-flush", daemon=True)
                self._thread.start()
        self._wake.set()

    def _loop(self):
        backoff = self.BACKOFF_START
        while True:
            self._wake.wait()
            self._wake.clear()
            try:
                result = self._run()
            except Exception:
                result = RETRY
            if result == DONE:
                backoff = self.BACKOFF_START
                continue
            # Retry later (or sooner when a new turn asks for a flush).
            self._wake.wait(backoff)
            backoff = min(backoff * 2, self.BACKOFF_MAX)
            self._wake.set()
