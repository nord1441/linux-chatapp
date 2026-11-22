import os
import sqlite3
import tempfile
import unittest

from characterchat.data.db import Database

LEGACY = """
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    characterId INTEGER NOT NULL,
    startedAt INTEGER NOT NULL,
    lastActivityAt INTEGER NOT NULL,
    notionPageId TEXT,
    title TEXT NOT NULL,
    deletedLocally INTEGER NOT NULL DEFAULT 0,
    notionDatabaseId TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sessionId INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    emotion TEXT,
    createdAt INTEGER NOT NULL,
    llmLabel TEXT
);
INSERT INTO sessions (characterId, startedAt, lastActivityAt, title) VALUES (1, 10, 20, 'old');
INSERT INTO messages (sessionId, role, text, createdAt) VALUES (1, 'user', 'hello', 10);
"""


def columns(db, table):
    return [r["name"] for r in db.query(f"PRAGMA table_info({table})")]


class DbUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "c.db")

    def tearDown(self):
        self.tmp.cleanup()

    def make_legacy(self):
        conn = sqlite3.connect(self.path)
        conn.executescript(LEGACY)
        conn.commit()
        conn.close()

    def test_legacy_database_is_upgraded_keeping_data(self):
        self.make_legacy()
        db = Database(self.path)
        row = db.one("SELECT * FROM sessions WHERE id = 1")
        self.assertEqual(row["title"], "old")
        self.assertIsNone(row["branchedFromSessionId"])
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM messages"), 1)
        db.execute("UPDATE sessions SET branchedFromSessionId = 1, branchedFromMessageId = 1 WHERE id = 1")
        self.assertEqual(db.scalar("SELECT branchedFromMessageId FROM sessions WHERE id = 1"), 1)

    def test_upgrade_is_idempotent(self):
        self.make_legacy()
        for _ in range(3):
            db = Database(self.path)
        cols = columns(db, "sessions")
        self.assertEqual(cols.count("branchedFromSessionId"), 1)
        self.assertEqual(cols.count("branchedFromMessageId"), 1)

    def test_fresh_database_has_branch_columns_and_attachments(self):
        db = Database()
        self.assertIn("branchedFromSessionId", columns(db, "sessions"))
        self.assertIn("branchedFromMessageId", columns(db, "sessions"))
        self.assertEqual(columns(db, "attachments"),
                         ["id", "messageId", "ordinal", "path", "mimeType", "width", "height"])

    def test_attachments_cascade_with_message(self):
        db = Database()
        db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, title) VALUES (1, 1, 1, '')")
        db.execute("INSERT INTO messages (sessionId, role, text, createdAt) VALUES (1, 'user', 'x', 1)")
        db.execute("INSERT INTO attachments (messageId, ordinal, path, mimeType, width, height) VALUES (1, 0, 'a.jpg', 'image/jpeg', 1, 1)")
        db.execute("DELETE FROM messages WHERE id = 1")
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM attachments"), 0)


    def make_big_legacy(self, n=400):
        self.make_legacy()
        conn = sqlite3.connect(self.path)
        conn.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, title) VALUES (1, 11, 21, 'two')")
        conn.executemany("INSERT INTO messages (sessionId, role, text, createdAt) VALUES (?, 'user', ?, ?)",
                         [(1 + i % 2, f"m{i}", 100 + i) for i in range(n)])
        conn.commit()
        conn.close()

    def seqs(self):
        conn = sqlite3.connect(self.path)
        try:
            return conn.execute("SELECT id, seq FROM messages ORDER BY id").fetchall(), \
                conn.execute("SELECT syncId FROM sessions ORDER BY id").fetchall()
        finally:
            conn.close()

    def test_backfill_of_a_big_legacy_history_is_complete_and_idempotent(self):
        self.make_big_legacy()
        Database(self.path)
        first = self.seqs()
        self.assertTrue(all(s is not None for _, s in first[0]))
        self.assertEqual(len({s[0] for s in first[1]}), 2)
        self.assertTrue(all(s[0] for s in first[1]))
        for sid in (1, 2):
            conn = sqlite3.connect(self.path)
            got = [r[0] for r in conn.execute("SELECT seq FROM messages WHERE sessionId = ? ORDER BY createdAt, id", (sid,))]
            conn.close()
            self.assertEqual(list(range(len(got))), got)
        Database(self.path)
        self.assertEqual(first, self.seqs())

    def test_a_failure_midway_leaves_no_partial_backfill(self):
        self.make_big_legacy()
        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE messages ADD COLUMN seq INTEGER")
        conn.execute("CREATE TRIGGER boom BEFORE UPDATE OF seq ON messages WHEN NEW.id = 300 "
                     "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        conn.commit()
        conn.close()
        with self.assertRaises(sqlite3.Error):
            Database(self.path)
        rows, syncs = self.seqs()
        self.assertTrue(all(s is None for _, s in rows))
        self.assertTrue(all(s[0] is None for s in syncs))


if __name__ == "__main__":
    unittest.main()
