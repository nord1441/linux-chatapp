"""Chat sessions and messages. Only user/assistant final texts are stored (tool turns are not)."""

import time
from dataclasses import dataclass

from ..llm.types import Assistant, User
from ..memory import ids as notion_ids

def now_ms():
    return int(time.time() * 1000)


def needs_new_session(last_activity_ms, now, gap_seconds=None):
    """A new session starts when there is none, or the idle time exceeds gap_seconds. No gap (the default) never splits
    by idle time: only "new conversation" or a character switch does."""
    return last_activity_ms is None or (gap_seconds is not None and (now - last_activity_ms) > gap_seconds * 1000)


@dataclass(frozen=True)
class SessionRow:
    id: int
    character_id: int
    started_at: int
    last_activity_at: int
    notion_page_id: str
    title: str


@dataclass(frozen=True)
class MessageRow:
    id: int
    session_id: int
    role: str
    text: str
    emotion: str
    created_at: int
    llm_label: str = None


def _session(r):
    return SessionRow(r["id"], r["characterId"], r["startedAt"], r["lastActivityAt"], r["notionPageId"], r["title"])


def _message(r):
    return MessageRow(r["id"], r["sessionId"], r["role"], r["text"], r["emotion"], r["createdAt"], r["llmLabel"])


class ChatRepository:
    def __init__(self, db):
        self.db = db

    def start_session(self, character_id, now):
        cur = self.db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title) VALUES (?,?,?,NULL,'')",
                              (character_id, now, now), table="sessions")
        return SessionRow(cur.lastrowid, character_id, now, now, None, "")

    def append(self, session_id, role, text, emotion, now, llm_label=None):
        """Appends and bumps lastActivityAt; ignored for unknown or locally deleted sessions."""
        if role not in ("user", "assistant"):
            raise ValueError("role")

        def tx(db):
            n = db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ? AND deletedLocally = 0", (now, session_id)).rowcount
            if n:
                db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel) VALUES (?,?,?,?,?,?)",
                           (session_id, role, text, emotion, now, llm_label))

        self.db.transaction(tx, tables=("sessions", "messages"))

    def has_notion_page_in(self, page_id, database_id):
        p, d = notion_ids.normalize(page_id), notion_ids.normalize(database_id)
        if p is None or d is None:
            return False
        return bool(self.db.scalar("SELECT EXISTS(SELECT 1 FROM sessions WHERE notionPageId = ? AND notionDatabaseId = ?)", (p, d)))

    def notion_database_of(self, page_id):
        p = notion_ids.normalize(page_id)
        if p is None:
            return None
        return self.db.scalar("SELECT notionDatabaseId FROM sessions WHERE notionPageId = ? AND notionDatabaseId IS NOT NULL LIMIT 1", (p,))

    def get(self, session_id):
        r = self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return _session(r) if r else None

    def live_session(self, session_id):
        r = self.db.one("SELECT * FROM sessions WHERE id = ? AND deletedLocally = 0", (session_id,))
        return _session(r) if r else None

    def sessions(self):
        return [_session(r) for r in self.db.query("SELECT * FROM sessions WHERE deletedLocally = 0 ORDER BY lastActivityAt DESC, id DESC")]

    def messages(self, session_id):
        return [_message(r) for r in self.db.query("SELECT * FROM messages WHERE sessionId = ? ORDER BY createdAt, id", (session_id,))]

    def resume(self, session_id, now):
        n = self.db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ? AND deletedLocally = 0", (now, session_id),
                            table="sessions").rowcount
        return self.live_session(session_id) if n else None

    def delete_local(self, session_id):
        def tx(db):
            db.execute("UPDATE sessions SET deletedLocally = 1 WHERE id = ?", (session_id,))
            db.execute("DELETE FROM messages WHERE sessionId = ?", (session_id,))

        self.db.transaction(tx, tables=("sessions", "messages"))

    def to_history(self, session_id):
        out = []
        for m in self.messages(session_id):
            if m.role == "user":
                out.append(User(m.text))
            elif m.role == "assistant":
                # The stored text is untagged; the LLM history shows the tag so the model keeps using it.
                out.append(Assistant((f"[emotion:{m.emotion}]" if m.emotion else "") + m.text, ()))
        return out
