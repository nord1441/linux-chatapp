"""Chat sessions and messages. Only user/assistant final texts are stored (tool turns are not)."""

from collections import namedtuple
import time
from dataclasses import dataclass

import base64
import uuid

from ..llm.types import Assistant, LlmImage, User
from ..memory import ids as notion_ids
from ..data.db import BackupState, BackupStateDao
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
    sync_id: str = None
    restored_from_sync_id: str = None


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
    seq: int = None


def _session(r):
    return SessionRow(r["id"], r["characterId"], r["startedAt"], r["lastActivityAt"], r["notionPageId"], r["title"],
                      r["branchedFromSessionId"], r["syncId"], r["restoredFromSyncId"])


def _message(r, attachments=()):
    return MessageRow(r["id"], r["sessionId"], r["role"], r["text"], r["emotion"], r["createdAt"], r["llmLabel"],
                      tuple(attachments), r["seq"])


PendingTurn = namedtuple("PendingTurn", "history texts photos")


class ChatRepository:
    def __init__(self, db, files):
        self.db = db
        self.files = files

    def start_session(self, character_id, now):
        sync_id = str(uuid.uuid4())
        cur = self.db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title, syncId) "
                              "VALUES (?,?,?,NULL,'',?)", (character_id, now, now, sync_id), table="sessions")
        return SessionRow(cur.lastrowid, character_id, now, now, None, "", None, sync_id)

    def append(self, session_id, role, text, emotion, now, llm_label=None, attachments=()):
        """Appends (with its photos, in one transaction) and bumps lastActivityAt; ignored for unknown or locally deleted sessions."""
        if role not in ("user", "assistant"):
            raise ValueError("role")

        def tx(db):
            n = db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ? AND deletedLocally = 0", (now, session_id)).rowcount
            if n:
                seq = db.scalar("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE sessionId = ?", (session_id,))
                mid = db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel, seq) VALUES (?,?,?,?,?,?,?)",
                                 (session_id, role, text, emotion, now, llm_label, seq)).lastrowid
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

    def branch(self, source_session_id, at_message_id, now):
        """A new session holding the messages of the source before at_message_id (a user message of it): same character
        and title, photos copied to NEW files so deleting either conversation never removes the other's. A user message
        whose photos all failed to copy keeps a "[写真N枚]" text. ValueError for an unknown/deleted source or a message
        that is not a user message of it. The source is never modified."""
        source = self.live_session(source_session_id)
        if source is None:
            raise ValueError(f"No such session {source_session_id}")
        msgs = self.messages(source_session_id)
        idx = next((i for i, m in enumerate(msgs) if m.id == at_message_id), -1)
        if idx < 0 or msgs[idx].role != "user":
            raise ValueError(f"Not a user message of the session: {at_message_id}")
        copied = []
        committed = False
        try:
            rows = []
            for m in msgs[:idx]:
                atts = []
                for a in m.attachments:
                    try:
                        name = self.files.copy(a.path)  # a photo whose file is gone is dropped, the rest of the turn is kept
                    except (OSError, ValueError):
                        continue
                    copied.append(name)
                    atts.append(NewAttachment(name, a.mime_type, a.width, a.height))
                text = placeholder(len(m.attachments), m.text) if (m.attachments and not atts) else m.text
                rows.append((m, text, atts))

            def tx(db):
                sid = db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title, "
                                 "branchedFromSessionId, branchedFromMessageId, syncId) VALUES (?,?,?,NULL,?,?,?,?)",
                                 (source.character_id, now, now, source.title, source_session_id, at_message_id,
                                  str(uuid.uuid4()))).lastrowid
                for seq, (m, text, atts) in enumerate(rows):
                    mid = db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel, seq) VALUES (?,?,?,?,?,?,?)",
                                     (sid, m.role, text, m.emotion, m.created_at, m.llm_label, seq)).lastrowid
                    for i, a in enumerate(atts):
                        db.execute("INSERT INTO attachments (messageId, ordinal, path, mimeType, width, height) VALUES (?,?,?,?,?,?)",
                                   (mid, i, a.path, a.mime_type, a.width, a.height))
                return sid

            sid = self.db.transaction(tx, tables=("sessions", "messages"))
            committed = True
            return self.get(sid)
        finally:
            if not committed:
                for name in copied:
                    self.files.delete(name)

    def has_sync_id(self, sync_id):
        """True when a session (deleted ones included) carries sync_id as its own or its restored-from id."""
        return bool(self.db.scalar("SELECT EXISTS(SELECT 1 FROM sessions WHERE syncId = ? OR restoredFromSyncId = ?)", (sync_id, sync_id)))

    @staticmethod
    def _check_roles(lines):
        if any(l.role not in ("user", "assistant") for l in lines):
            raise ValueError("role must be user|assistant")

    @staticmethod
    def _insert_line(db, sid, l):
        db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel, seq) VALUES (?,?,?,?,?,?,?)",
                   (sid, l.role, l.text, l.emotion, l.created_at, l.llm_label, l.seq))

    def import_synced(self, sync_id, character_id, title, started_at, lines, page_id, database_id):
        """A session taken over from a backup page: its lines (seq 0.. contiguous) and its backup_state (writtenSeq = last
        seq), all or nothing, no photos. ValueError for a bad role or non-contiguous seq. None, changing nothing, when
        sync_id is already here (own, restored-from or deleted): two imports of the same conversation cannot both win."""
        lines = list(lines)
        self._check_roles(lines)
        if [l.seq for l in lines] != list(range(len(lines))):
            raise ValueError("seq must be 0.. contiguous")
        last = max((l.created_at for l in lines), default=started_at)

        def tx(db):
            if db.scalar("SELECT EXISTS(SELECT 1 FROM sessions WHERE syncId = ? OR restoredFromSyncId = ?)", (sync_id, sync_id)):
                return None
            sid = db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title, syncId) "
                             "VALUES (?,?,?,NULL,?,?)", (character_id, started_at, last, title, sync_id)).lastrowid
            for l in lines:
                self._insert_line(db, sid, l)
            BackupStateDao.upsert_in(db, BackupState(sid, page_id, database_id, written_seq=len(lines) - 1))
            return sid

        sid = self.db.transaction(tx, tables=("sessions", "messages", "backup_state"))
        return None if sid is None else self.get(sid)

    def append_pulled(self, session_id, lines):
        """Appends lines the page is ahead by (seq must continue the session's own, contiguously) and moves writtenSeq
        with them, so they are never written back. ValueError (nothing changes) for a bad role/seq or a session that is
        gone or has no backup_state."""
        lines = list(lines)
        self._check_roles(lines)

        def tx(db):
            if db.scalar("SELECT EXISTS(SELECT 1 FROM sessions WHERE id = ? AND deletedLocally = 0)", (session_id,)) != 1:
                raise ValueError(f"No such session {session_id}")
            st = BackupStateDao(db).get(session_id)
            if st is None:
                raise ValueError(f"Session {session_id} has no backup state")
            nxt = db.scalar("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE sessionId = ?", (session_id,))
            if [l.seq for l in lines] != list(range(nxt, nxt + len(lines))):
                raise ValueError(f"seq must continue at {nxt} contiguously")
            if not lines:
                return
            for l in lines:
                self._insert_line(db, session_id, l)
            db.execute("UPDATE sessions SET lastActivityAt = MAX(lastActivityAt, ?) WHERE id = ?",
                       (max(l.created_at for l in lines), session_id))
            BackupStateDao.upsert_in(db, BackupState(**{**st.__dict__, "written_seq": max(st.written_seq, lines[-1].seq)}))

        self.db.transaction(tx, tables=("sessions", "messages", "backup_state"))

    def diverge_to_branch(self, session_id, k, page_tail):
        """This device wrote second and the page holds other lines from seq k on. The whole local history becomes a new
        branch session (new sync_id, photos copied to new files, no page yet); the original follows the page: its
        messages from seq k are replaced by page_tail (seq k.. contiguous) and writtenSeq follows. The ONLY place where
        history is not append-only. The removed tail's own photo files go after the commit. ValueError for an unknown
        session, bad k/seq/role."""
        page_tail = list(page_tail)
        self._check_roles(page_tail)
        source = self.live_session(session_id)
        if source is None:
            raise ValueError(f"No such session {session_id}")
        msgs = sorted(self.messages(session_id), key=lambda m: (m.seq is None, m.seq))  # by seq, not createdAt
        if [m.seq for m in msgs] != list(range(len(msgs))) or not 0 <= k <= len(msgs):
            raise ValueError("bad divergence point")
        if [l.seq for l in page_tail] != list(range(k, k + len(page_tail))):
            raise ValueError("page tail must continue at k contiguously")
        tail_paths = [a.path for m in msgs if m.seq >= k for a in m.attachments]
        now = now_ms()
        copied = []
        committed = False
        try:
            rows = []
            for m in msgs:
                atts = []
                for a in m.attachments:
                    try:
                        name = self.files.copy(a.path)
                    except (OSError, ValueError):
                        continue
                    copied.append(name)
                    atts.append(NewAttachment(name, a.mime_type, a.width, a.height))
                text = placeholder(len(m.attachments), m.text) if (m.attachments and not atts) else m.text
                rows.append((m, text, atts))

            def tx(db):
                st = BackupStateDao(db).get(session_id)
                if st is None:
                    raise ValueError(f"Session {session_id} has no backup state")
                n = db.scalar("SELECT COUNT(*) FROM messages WHERE sessionId = ?", (session_id,))
                top = db.scalar("SELECT COALESCE(MAX(seq), -1) FROM messages WHERE sessionId = ?", (session_id,))
                if n != len(msgs) or top != len(msgs) - 1 or not db.scalar(
                        "SELECT EXISTS(SELECT 1 FROM sessions WHERE id = ? AND deletedLocally = 0)", (session_id,)):
                    raise ValueError("session changed while diverging")
                bid = db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, notionPageId, title, "
                                 "branchedFromSessionId, syncId) VALUES (?,?,?,NULL,?,?,?)",
                                 (source.character_id, now, now, source.title, session_id, str(uuid.uuid4()))).lastrowid
                for seq, (m, text, atts) in enumerate(rows):
                    mid = db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel, seq) VALUES (?,?,?,?,?,?,?)",
                                     (bid, m.role, text, m.emotion, m.created_at, m.llm_label, seq)).lastrowid
                    for i, a in enumerate(atts):
                        db.execute("INSERT INTO attachments (messageId, ordinal, path, mimeType, width, height) VALUES (?,?,?,?,?,?)",
                                   (mid, i, a.path, a.mime_type, a.width, a.height))
                db.execute("DELETE FROM messages WHERE sessionId = ? AND seq >= ?", (session_id, k))
                for l in page_tail:
                    self._insert_line(db, session_id, l)
                if page_tail:
                    db.execute("UPDATE sessions SET lastActivityAt = MAX(lastActivityAt, ?) WHERE id = ?",
                               (max(l.created_at for l in page_tail), session_id))
                BackupStateDao.upsert_in(db, BackupState(**{**st.__dict__, "written_seq": k + len(page_tail) - 1}))
                return bid

            bid = self.db.transaction(tx, tables=("sessions", "messages", "backup_state"))
            committed = True
        finally:
            if not committed:
                for name in copied:
                    try:
                        self.files.delete(name)
                    except (OSError, ValueError):
                        pass
        for p in tail_paths:
            try:
                self.files.delete(p)
            except (OSError, ValueError):
                pass
        return self.get(bid)

    def copy_attachments_for_draft(self, message_id):
        """Duplicates the photos of a message into new files for an edit draft; files that are gone are skipped."""
        out = []
        for a in self.db.query("SELECT * FROM attachments WHERE messageId = ? ORDER BY ordinal", (message_id,)):
            try:
                name = self.files.copy(a["path"])
            except (OSError, ValueError):
                continue
            out.append(NewAttachment(name, a["mimeType"], a["width"], a["height"]))
        return out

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
        photo, and any photo whose file is gone, becomes a "[写真N枚]" text placeholder. User messages that follow each
        other (sent while a reply was pending) are merged: not every provider accepts two user messages in a row."""
        return self._history_of(self.messages(session_id), images_allowed, recent_image_turns)

    def history_and_pending(self, session_id, images_allowed=False, recent_image_turns=2):
        """Splits a session into the history before its trailing user messages (not answered yet) and those messages'
        texts and photos, oldest first. Used to carry on a delayed reply after the app was restarted."""
        msgs = self.messages(session_id)
        n = 0
        while n < len(msgs) and msgs[len(msgs) - 1 - n].role == "user":
            n += 1
        pending = msgs[len(msgs) - n:]
        return PendingTurn(
            history=self._history_of(msgs[:len(msgs) - n], images_allowed, recent_image_turns),
            texts=[m.text for m in pending],
            photos=[NewAttachment(a.path, a.mime_type, a.width, a.height) for m in pending for a in m.attachments])

    def _history_of(self, msgs, images_allowed, recent_image_turns):
        out = []
        recent = set()
        if images_allowed and recent_image_turns > 0:
            recent = {m.id for m in [x for x in msgs if x.role == "user"][-recent_image_turns:]}
        for m in msgs:
            if m.role == "user":
                images = self.load_images([NewAttachment(a.path, a.mime_type, a.width, a.height) for a in m.attachments]) \
                    if m.id in recent else []
                if m.attachments and not images:
                    user = User(placeholder(len(m.attachments), m.text))
                else:
                    user = User(m.text, tuple(images))
                if out and isinstance(out[-1], User):
                    last = out[-1]
                    out[-1] = User(last.text + "\n" + user.text, tuple(last.images) + tuple(user.images))
                else:
                    out.append(user)
            elif m.role == "assistant":
                # The stored text is untagged; the LLM history shows the tag so the model keeps using it.
                out.append(Assistant((f"[emotion:{m.emotion}]" if m.emotion else "") + m.text, ()))
        return out
