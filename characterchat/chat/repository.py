"""Chat sessions and messages. Only user/assistant final texts are stored (tool turns are not)."""

import time
from dataclasses import dataclass

import base64

from ..llm.types import Assistant, LlmImage, User
from ..memory import ids as notion_ids
from .attachments import AttachmentRow, NewAttachment
from .photo_text import placeholder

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
    branched_from_session_id: int = None


@dataclass(frozen=True)
class MessageRow:
    id: int
    session_id: int
    role: str
    text: str
    emotion: str
    created_at: int
    llm_label: str = None
    attachments: tuple = ()


def _session(r):
    return SessionRow(r["id"], r["characterId"], r["startedAt"], r["lastActivityAt"], r["notionPageId"], r["title"],
                      r["branchedFromSessionId"])


def _message(r, attachments=()):
    return MessageRow(r["id"], r["sessionId"], r["role"], r["text"], r["emotion"], r["createdAt"], r["llmLabel"],
                      tuple(attachments))


class ChatRepository:
    def __init__(self, db, files):
        self.db = db
        self.files = files

    def start_session(self, character_id, now):
        cur = self.db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title) VALUES (?,?,?,NULL,'')",
                              (character_id, now, now), table="sessions")
        return SessionRow(cur.lastrowid, character_id, now, now, None, "")

    def append(self, session_id, role, text, emotion, now, llm_label=None, attachments=()):
        """Appends (with its photos, in one transaction) and bumps lastActivityAt; ignored for unknown or locally deleted sessions."""
        if role not in ("user", "assistant"):
            raise ValueError("role")

        def tx(db):
            n = db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ? AND deletedLocally = 0", (now, session_id)).rowcount
            if n:
                mid = db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel) VALUES (?,?,?,?,?,?)",
                                 (session_id, role, text, emotion, now, llm_label)).lastrowid
                for i, a in enumerate(attachments):
                    db.execute("INSERT INTO attachments (messageId, ordinal, path, mimeType, width, height) VALUES (?,?,?,?,?,?)",
                               (mid, i, a.path, a.mime_type, a.width, a.height))

        self.db.transaction(tx, tables=("sessions", "messages"))

    def load_images(self, attachments):
        """Base64 images for the attachments; missing or unreadable files are skipped."""
        out = []
        for a in attachments:
            try:
                out.append(LlmImage(a.mime_type, base64.b64encode(self.files.read(a.path)).decode("ascii")))
            except (OSError, ValueError):
                continue
        return out

    def sweep_orphan_attachments(self, older_than_ms):
        """Deletes files that no message references and that were last modified before older_than_ms."""
        referenced = {r["path"] for r in self.db.query("SELECT path FROM attachments")}
        for name in self.files.list():
            if name not in referenced and self.files.mtime_ms(name) < older_than_ms:
                try:
                    self.files.delete(name)
                except (OSError, ValueError):
                    pass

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
        rows = self.db.query("SELECT * FROM messages WHERE sessionId = ? ORDER BY createdAt, id", (session_id,))
        by_message = {}
        for a in self.db.query("SELECT a.* FROM attachments a JOIN messages m ON m.id = a.messageId WHERE m.sessionId = ? "
                               "ORDER BY a.messageId, a.ordinal", (session_id,)):
            by_message.setdefault(a["messageId"], []).append(AttachmentRow(a["id"], a["path"], a["mimeType"], a["width"], a["height"]))
        return [_message(r, by_message.get(r["id"], ())) for r in rows]

    def resume(self, session_id, now):
        n = self.db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ? AND deletedLocally = 0", (now, session_id),
                            table="sessions").rowcount
        return self.live_session(session_id) if n else None

    def delete_local(self, session_id):
        paths = [r["path"] for r in self.db.query(
            "SELECT a.path FROM attachments a JOIN messages m ON m.id = a.messageId WHERE m.sessionId = ?", (session_id,))]

        def tx(db):
            db.execute("UPDATE sessions SET deletedLocally = 1 WHERE id = ?", (session_id,))
            db.execute("DELETE FROM messages WHERE sessionId = ?", (session_id,))

        self.db.transaction(tx, tables=("sessions", "messages"))
        for p in paths:
            try:
                self.files.delete(p)
            except (OSError, ValueError):
                pass

    def to_history(self, session_id, images_allowed=False, recent_image_turns=2):
        """Real images go only to the last recent_image_turns user messages (and only when images_allowed); every other
        photo, and any photo whose file is gone, becomes a "[写真N枚]" text placeholder."""
        out = []
        msgs = self.messages(session_id)
        recent = set()
        if images_allowed and recent_image_turns > 0:
            recent = {m.id for m in [x for x in msgs if x.role == "user"][-recent_image_turns:]}
        for m in msgs:
            if m.role == "user":
                images = self.load_images([NewAttachment(a.path, a.mime_type, a.width, a.height) for a in m.attachments]) \
                    if m.id in recent else []
                if m.attachments and not images:
                    out.append(User(placeholder(len(m.attachments), m.text)))
                else:
                    out.append(User(m.text, tuple(images)))
            elif m.role == "assistant":
                # The stored text is untagged; the LLM history shows the tag so the model keeps using it.
                out.append(Assistant((f"[emotion:{m.emotion}]" if m.emotion else "") + m.text, ()))
        return out
