"""SQLite storage (the Room database of the Android app): characters, sessions, messages, MCP servers, pending ops.

One connection guarded by a lock; every write emits [Database.changed] with the table name so screens can refresh.
"""

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass

from ..util import Observable

SCHEMA = """
CREATE TABLE IF NOT EXISTS characters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    displayName TEXT NOT NULL,
    modelPmx TEXT,
    persona TEXT NOT NULL,
    idleVmdsJson TEXT NOT NULL,
    emotionMapJson TEXT NOT NULL,
    x REAL NOT NULL, y REAL NOT NULL, scale REAL NOT NULL, rotYDeg REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    characterId INTEGER NOT NULL,
    startedAt INTEGER NOT NULL,
    lastActivityAt INTEGER NOT NULL,
    notionPageId TEXT,
    title TEXT NOT NULL,
    deletedLocally INTEGER NOT NULL DEFAULT 0,
    notionDatabaseId TEXT,
    branchedFromSessionId INTEGER,
    branchedFromMessageId INTEGER,
    syncId TEXT,
    restoredFromSyncId TEXT
);
CREATE INDEX IF NOT EXISTS index_sessions_characterId ON sessions(characterId);
CREATE INDEX IF NOT EXISTS index_sessions_lastActivityAt ON sessions(lastActivityAt);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sessionId INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    emotion TEXT,
    createdAt INTEGER NOT NULL,
    llmLabel TEXT,
    seq INTEGER
);
CREATE INDEX IF NOT EXISTS index_messages_session ON messages(sessionId, createdAt, id);
CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    messageId INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    path TEXT NOT NULL,
    mimeType TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS index_attachments_message ON attachments(messageId);
CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    auth TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    disabledToolsJson TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sessionId INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payloadJson TEXT NOT NULL,
    createdAt INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    lastError TEXT
);
CREATE INDEX IF NOT EXISTS index_pending_status ON pending_ops(status, id);
CREATE INDEX IF NOT EXISTS index_pending_session ON pending_ops(sessionId);
CREATE TABLE IF NOT EXISTS backup_state (
    sessionId INTEGER PRIMARY KEY NOT NULL,
    pageId TEXT,
    databaseId TEXT,
    writtenSeq INTEGER NOT NULL DEFAULT -1,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    lastError TEXT,
    knownUpdated INTEGER NOT NULL DEFAULT 0,
    rejectedUpdated INTEGER NOT NULL DEFAULT -1,
    knownCount INTEGER NOT NULL DEFAULT 0
);
"""


class Database:
    def __init__(self, path=":memory:"):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.changed = Observable()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._upgrade()

    def _upgrade(self):
        """Adds columns introduced after a database was created (CREATE TABLE IF NOT EXISTS leaves old tables as they are)."""
        have = {r["name"] for r in self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
        for col in ("branchedFromSessionId", "branchedFromMessageId"):
            if col not in have:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} INTEGER")
        for col in ("syncId", "restoredFromSyncId"):
            if col not in have:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT")
        have_m = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "seq" not in have_m:
            self._conn.execute("ALTER TABLE messages ADD COLUMN seq INTEGER")
        # backfill (rows that already have a value are left alone): one transaction, so a big history is fast and a
        # failure leaves nothing half-done
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for r in self._conn.execute("SELECT id FROM sessions WHERE syncId IS NULL").fetchall():
                self._conn.execute("UPDATE sessions SET syncId = ? WHERE id = ?", (str(uuid.uuid4()), r["id"]))
            for r in self._conn.execute("SELECT DISTINCT sessionId FROM messages WHERE seq IS NULL").fetchall():
                sid = r["sessionId"]
                nxt = self._conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE sessionId = ?", (sid,)).fetchone()[0]
                for i, m in enumerate(self._conn.execute(
                        "SELECT id FROM messages WHERE sessionId = ? AND seq IS NULL ORDER BY createdAt, id", (sid,)).fetchall()):
                    self._conn.execute("UPDATE messages SET seq = ? WHERE id = ?", (nxt + i, m["id"]))
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS index_sessions_syncId ON sessions(syncId) WHERE syncId IS NOT NULL")

    def query(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def scalar(self, sql, args=()):
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def execute(self, sql, args=(), table=None):
        with self._lock:
            cur = self._conn.execute(sql, args)
        if table:
            self.changed.emit(table)
        return cur

    def transaction(self, fn, tables=()):
        """Runs fn(db) atomically (BEGIN IMMEDIATE ... COMMIT); emits a change for each table afterwards."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
        for t in tables:
            self.changed.emit(t)
        return result

    def close(self):
        with self._lock:
            self._conn.close()


# ---- pending ops (PendingOpDao) ---------------------------------------------------------------------------------


class PendingOpDao:
    def __init__(self, db):
        self.db = db

    def count_pending(self):
        return self.db.scalar("SELECT COUNT(*) FROM pending_ops WHERE status = 'PENDING'")

    def failed(self):
        return self.db.query("SELECT * FROM pending_ops WHERE status = 'FAILED' ORDER BY id")

    def list_pending(self):
        return self.db.query("SELECT * FROM pending_ops WHERE status = 'PENDING' ORDER BY id")

    def list_all(self):
        return self.db.query("SELECT * FROM pending_ops ORDER BY id")

    def update_state(self, op_id, status, attempts, last_error):
        self.db.execute("UPDATE pending_ops SET status = ?, attempts = ?, lastError = ? WHERE id = ?",
                        (status, attempts, last_error, op_id), table="pending_ops")

    def delete(self, op_id):
        self.db.execute("DELETE FROM pending_ops WHERE id = ?", (op_id,), table="pending_ops")

    @staticmethod
    def _insert(db, op):
        cur = db.execute(
            "INSERT INTO pending_ops (sessionId, kind, payloadJson, createdAt, attempts, status, lastError) VALUES (?,?,?,?,?,?,?)",
            (op["sessionId"], op["kind"], op["payloadJson"], op["createdAt"], op.get("attempts", 0),
             op.get("status", "PENDING"), op.get("lastError")))
        return cur.lastrowid

    def insert(self, op):
        return self.db.transaction(lambda db: self._insert(db, op), tables=("pending_ops",))

    def enqueue_turn(self, create, append):
        """Queues one turn atomically (CREATE only if the session has no page and no PENDING CREATE). True when the queue was empty."""

        def tx(db):
            was_empty = db.scalar("SELECT COUNT(*) FROM pending_ops WHERE status = 'PENDING'") == 0
            sid = append["sessionId"]
            if create is not None:
                page = db.scalar("SELECT notionPageId FROM sessions WHERE id = ?", (sid,))
                has_create = db.scalar(
                    "SELECT EXISTS(SELECT 1 FROM pending_ops WHERE sessionId = ? AND kind = 'CREATE_PAGE' AND status = 'PENDING')",
                    (sid,))
                if page is None and not has_create:
                    self._insert(db, create)
            self._insert(db, append)
            return was_empty

        return self.db.transaction(tx, tables=("pending_ops",))

    def complete_create_page(self, op_id, session_id, page_id, title, database_id=None):
        def tx(db):
            db.execute("UPDATE sessions SET notionPageId = ?, notionDatabaseId = ?, title = ? WHERE id = ? AND notionPageId IS NULL",
                       (page_id, database_id, title, session_id))
            db.execute("DELETE FROM pending_ops WHERE id = ?", (op_id,))

        self.db.transaction(tx, tables=("pending_ops", "sessions"))

    def fail(self, op_id, session_id, attempts, last_error, cascade, cascade_error):
        def tx(db):
            db.execute("UPDATE pending_ops SET status = 'FAILED', attempts = ?, lastError = ? WHERE id = ?",
                       (attempts, last_error, op_id))
            if cascade:
                db.execute("UPDATE pending_ops SET status = 'FAILED', lastError = ? WHERE sessionId = ? AND status = 'PENDING' AND id > ?",
                           (cascade_error, session_id, op_id))

        self.db.transaction(tx, tables=("pending_ops",))

    def retry_failed(self):
        """Re-queues FAILED ops; drops CREATE_PAGE ops that would now be redundant. Returns how many FAILED ops were touched."""

        def tx(db):
            all_ops = db.query("SELECT * FROM pending_ops ORDER BY id")
            if not any(o["status"] == "FAILED" for o in all_ops):
                return 0
            kept = set()
            touched = 0
            for op in all_ops:
                if op["kind"] != "CREATE_PAGE":
                    continue
                page = db.scalar("SELECT notionPageId FROM sessions WHERE id = ?", (op["sessionId"],))
                redundant = page is not None or op["sessionId"] in kept
                if redundant:
                    if op["status"] == "FAILED" or op["sessionId"] in kept:
                        if op["status"] == "FAILED":
                            touched += 1
                        db.execute("DELETE FROM pending_ops WHERE id = ?", (op["id"],))
                else:
                    kept.add(op["sessionId"])
            n = db.execute("UPDATE pending_ops SET status = 'PENDING', attempts = 0, lastError = NULL WHERE status = 'FAILED'").rowcount
            return touched + n

        return self.db.transaction(tx, tables=("pending_ops",))


# ---- backup state (BackupStateDao) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class BackupState:
    """Notion backup progress of one session (no foreign key: soft-deleted sessions keep their state)."""
    session_id: int
    page_id: str = None
    database_id: str = None
    written_seq: int = -1  # highest message seq already written to the page (-1 = nothing)
    attempts: int = 0
    status: str = "PENDING"  # PENDING | FAILED
    last_error: str = None
    known_updated: int = 0  # the page's last-updated (epoch seconds) when this device last read/wrote it; 0 = never
    rejected_updated: int = -1  # last-updated of a page version whose import was refused; -1 = none
    known_count: int = 0  # the page's message count when this device last read it


_STATE_COLS = (("sessionId", "session_id"), ("pageId", "page_id"), ("databaseId", "database_id"), ("writtenSeq", "written_seq"),
               ("attempts", "attempts"), ("status", "status"), ("lastError", "last_error"), ("knownUpdated", "known_updated"),
               ("rejectedUpdated", "rejected_updated"), ("knownCount", "known_count"))


@dataclass(frozen=True)
class PageOwner:
    session_id: int
    page_id: str
    database_id: str
    deleted: bool
    last_activity_at: int


def _state(r):
    return BackupState(**{py: r[col] for col, py in _STATE_COLS})


class BackupStateDao:
    def __init__(self, db):
        self.db = db

    def get(self, session_id):
        r = self.db.one("SELECT * FROM backup_state WHERE sessionId = ?", (session_id,))
        return _state(r) if r else None

    def all(self):
        return [_state(r) for r in self.db.query("SELECT * FROM backup_state ORDER BY sessionId")]

    @staticmethod
    def upsert_in(db, state):
        db.execute("INSERT OR REPLACE INTO backup_state (%s) VALUES (%s)" % (
            ", ".join(c for c, _ in _STATE_COLS), ", ".join("?" for _ in _STATE_COLS)),
            tuple(getattr(state, py) for _, py in _STATE_COLS))

    def upsert(self, state):
        self.db.transaction(lambda db: self.upsert_in(db, state), tables=("backup_state",))

    def delete(self, session_id):
        self.db.execute("DELETE FROM backup_state WHERE sessionId = ?", (session_id,), table="backup_state")

    def dirty_session_ids(self, not_before, current_db):
        """Live, not FAILED sessions that need a backup pass, oldest id first: eligible when started at/after not_before
        OR already holding a page (re-enabling without past sessions must not orphan them), and dirty when they have
        messages beyond writtenSeq OR (with messages) their page is in another database than current_db (the normalized
        current backup database; '' = none) so they need a full copy there. Same conditions as Android's."""
        return [r["id"] for r in self.db.query("SELECT s.id " + _BACKUP_DIRTY + " ORDER BY s.id",
                                               {"notBefore": int(not_before), "currentDb": current_db or ""})]

    def pending_count(self, not_before, current_db):
        """How many sessions dirty_session_ids would return."""
        return self.db.scalar("SELECT COUNT(*) " + _BACKUP_DIRTY, {"notBefore": int(not_before), "currentDb": current_db or ""})

    def failed_count(self):
        """FAILED sessions that still exist locally (a soft-deleted session is no longer backed up)."""
        return self.db.scalar("SELECT COUNT(*) FROM backup_state b JOIN sessions s ON s.id = b.sessionId "
                              "WHERE s.deletedLocally = 0 AND b.status = 'FAILED'")

    def page_owners(self):
        """Every session that owns a backup page (deleted ones flagged), for matching the backup listing by page id."""
        return [PageOwner(r["sessionId"], r["pageId"], r["databaseId"], bool(r["deleted"]), r["lastActivityAt"])
                for r in self.db.query("SELECT b.sessionId AS sessionId, b.pageId AS pageId, b.databaseId AS databaseId, "
                                       "s.deletedLocally AS deleted, s.lastActivityAt AS lastActivityAt "
                                       "FROM backup_state b JOIN sessions s ON s.id = b.sessionId WHERE b.pageId IS NOT NULL")]

    def retry_failed(self):
        """Every FAILED session back to PENDING with no attempts; returns how many."""
        return self.db.execute("UPDATE backup_state SET status = 'PENDING', attempts = 0 WHERE status = 'FAILED'",
                               table="backup_state").rowcount


# FROM / WHERE shared by dirty_session_ids and pending_count (Android's BACKUP_DIRTY, verbatim).
_BACKUP_MAX_SEQ = "(SELECT COALESCE(MAX(m.seq), -1) FROM messages m WHERE m.sessionId = s.id)"
_BACKUP_DIRTY = (
    "FROM sessions s LEFT JOIN backup_state b ON b.sessionId = s.id "
    "WHERE s.deletedLocally = 0 AND COALESCE(b.status, 'PENDING') <> 'FAILED' "
    "AND (s.startedAt >= :notBefore OR b.pageId IS NOT NULL) "
    f"AND ({_BACKUP_MAX_SEQ} > COALESCE(b.writtenSeq, -1) "
    f"OR (:currentDb <> '' AND b.pageId IS NOT NULL AND COALESCE(b.databaseId, '') <> :currentDb AND {_BACKUP_MAX_SEQ} >= 0))")


def dumps(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
