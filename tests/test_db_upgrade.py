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


if __name__ == "__main__":
    unittest.main()
