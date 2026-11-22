import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from characterchat.chat.attachments import AttachmentFiles, NewAttachment
from characterchat.chat.repository import ChatRepository
from characterchat.data.db import BackupState, BackupStateDao, Database
from characterchat.memory.backup.transcript import SyncLine as Line

OLD = """
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, characterId INTEGER NOT NULL, startedAt INTEGER NOT NULL,
    lastActivityAt INTEGER NOT NULL, notionPageId TEXT, title TEXT NOT NULL,
    deletedLocally INTEGER NOT NULL DEFAULT 0, notionDatabaseId TEXT,
    branchedFromSessionId INTEGER, branchedFromMessageId INTEGER);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sessionId INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL, text TEXT NOT NULL, emotion TEXT, createdAt INTEGER NOT NULL, llmLabel TEXT);
INSERT INTO sessions (characterId, startedAt, lastActivityAt, title) VALUES (1, 1, 1, 'a'), (1, 2, 2, 'b');
INSERT INTO messages (sessionId, role, text, createdAt) VALUES
 (1, 'user', 'late', 30), (1, 'assistant', 'early', 10), (2, 'user', 'x', 5), (1, 'user', 'mid', 20), (1, 'user', 'mid2', 20);
"""


def lines(n, start=0, t0=100):
    return [Line(start + i, "user" if i % 2 == 0 else "assistant", f"t{start + i}", None, t0 + i, None) for i in range(n)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "att")
        self.files = AttachmentFiles(self.root)
        self.db = Database()
        self.repo = ChatRepository(self.db, self.files)

    def tearDown(self):
        self.tmp.cleanup()

    def photo(self, name):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, name), "wb") as f:
            f.write(b"x")
        return NewAttachment(name, "image/jpeg", 1, 2)

    def seqs(self, sid):
        return [r["seq"] for r in self.db.query("SELECT seq FROM messages WHERE sessionId = ? ORDER BY seq", (sid,))]

    def counts(self):
        return [self.db.scalar(f"SELECT COUNT(*) FROM {t}") for t in ("sessions", "messages", "backup_state")]


class UpgradeTest(unittest.TestCase):
    def test_old_schema_gets_sync_ids_and_seqs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.db")
            c = sqlite3.connect(path)
            c.executescript(OLD)
            c.commit()
            c.close()
            db = Database(path)
            ids = [r["syncId"] for r in db.query("SELECT syncId FROM sessions ORDER BY id")]
            self.assertTrue(all(ids) and len(set(ids)) == 2)
            self.assertEqual([r["seq"] for r in db.query("SELECT seq FROM messages WHERE sessionId = 1 ORDER BY seq")], [0, 1, 2, 3])
            self.assertEqual([r["text"] for r in db.query("SELECT text FROM messages WHERE sessionId = 1 ORDER BY seq")],
                             ["early", "mid", "mid2", "late"])
            self.assertEqual(db.scalar("SELECT seq FROM messages WHERE sessionId = 2"), 0)
            before = (db.query("SELECT id, syncId FROM sessions"), db.query("SELECT id, seq FROM messages"))
            db.close()
            db2 = Database(path)
            self.assertEqual(before, (db2.query("SELECT id, syncId FROM sessions"), db2.query("SELECT id, seq FROM messages")))
            self.assertIn("backup_state", [r["name"] for r in db2.query("SELECT name FROM sqlite_master")])


class AppendTest(Base):
    def test_append_assigns_seq_per_session(self):
        a = self.repo.start_session(1, 1).id
        b = self.repo.start_session(1, 1).id
        for i in range(3):
            self.repo.append(a, "user", "x", None, 10 + i)
        self.repo.append(b, "user", "y", None, 10)
        self.assertEqual(self.seqs(a), [0, 1, 2])
        self.assertEqual(self.seqs(b), [0])
        self.assertEqual([m.seq for m in self.repo.messages(a)], [0, 1, 2])

    def test_append_to_deleted_session_ignored(self):
        a = self.repo.start_session(1, 1).id
        self.repo.delete_local(a)
        self.repo.append(a, "user", "x", None, 2)
        self.assertEqual(self.counts()[1], 0)

    def test_start_session_and_branch_have_unique_sync_ids(self):
        a = self.repo.start_session(1, 1)
        self.assertTrue(a.sync_id)
        self.repo.append(a.id, "user", "u", None, 2)
        self.repo.append(a.id, "assistant", "a", None, 3)
        self.repo.append(a.id, "user", "u2", None, 4)
        m = self.repo.messages(a.id)
        br = self.repo.branch(a.id, m[2].id, 9)
        self.assertTrue(br.sync_id and br.sync_id != a.sync_id)
        self.assertEqual(self.seqs(br.id), [0, 1])


class HasSyncIdTest(Base):
    def test_has_sync_id(self):
        s = self.repo.start_session(1, 1)
        self.assertTrue(self.repo.has_sync_id(s.sync_id))
        self.assertFalse(self.repo.has_sync_id("nope"))
        self.db.execute("UPDATE sessions SET restoredFromSyncId = 'old-id' WHERE id = ?", (s.id,))
        self.assertTrue(self.repo.has_sync_id("old-id"))
        self.repo.delete_local(s.id)
        self.assertTrue(self.repo.has_sync_id(s.sync_id))
        self.assertEqual(self.repo.get(s.id).restored_from_sync_id, "old-id")


class ImportSyncedTest(Base):
    def test_import(self):
        s = self.repo.import_synced("sid-1", 3, "T", 50, lines(3), "page", "dbid")
        self.assertEqual((s.sync_id, s.character_id, s.title, s.started_at), ("sid-1", 3, "T", 50))
        self.assertEqual(s.last_activity_at, 102)
        self.assertEqual(self.seqs(s.id), [0, 1, 2])
        st = BackupStateDao(self.db).get(s.id)
        self.assertEqual((st.written_seq, st.page_id, st.database_id, st.status, st.attempts), (2, "page", "dbid", "PENDING", 0))
        self.assertEqual((st.known_updated, st.rejected_updated, st.known_count), (0, -1, 0))
        self.assertTrue(self.repo.has_sync_id("sid-1"))

    def test_bad_input_leaves_nothing(self):
        bad = [lines(2), [Line(0, "system", "x", None, 1, None)], [Line(1, "user", "x", None, 1, None)],
               [Line(0, "user", "x", None, 1, None), Line(2, "user", "x", None, 1, None)]]
        bad[0][1] = Line(1, "tool", "x", None, 1, None)
        for ls in bad:
            with self.assertRaises(ValueError):
                self.repo.import_synced("s", 1, "T", 1, ls, "p", "d")
            self.assertEqual(self.counts(), [0, 0, 0])

    def test_duplicate_sync_id_imports_nothing(self):
        self.repo.import_synced("s", 1, "T", 1, lines(1), "p", "d")
        self.assertIsNone(self.repo.import_synced("s", 1, "T", 1, lines(2), "p", "d"))
        self.assertEqual(self.counts(), [1, 1, 1])


class AppendPulledTest(Base):
    def setUp(self):
        super().setUp()
        self.s = self.repo.import_synced("s", 1, "T", 1, lines(2), "p", "d")
        self.att = self.db.query("SELECT * FROM attachments")

    def test_appends_and_advances(self):
        self.repo.append_pulled(self.s.id, lines(2, start=2, t0=500))
        self.assertEqual(self.seqs(self.s.id), [0, 1, 2, 3])
        self.assertEqual(BackupStateDao(self.db).get(self.s.id).written_seq, 3)
        self.assertEqual(self.repo.get(self.s.id).last_activity_at, 501)
        self.assertEqual(self.db.query("SELECT * FROM attachments"), self.att)

    def test_non_contiguous_changes_nothing(self):
        for ls in (lines(1, start=3), lines(1, start=1), [Line(2, "user", "a", None, 1, None), Line(4, "user", "b", None, 1, None)],
                   [Line(2, "user", "a", None, 1, None), Line(3, "bot", "b", None, 1, None)]):
            with self.assertRaises(ValueError):
                self.repo.append_pulled(self.s.id, ls)
        self.assertEqual(self.seqs(self.s.id), [0, 1])
        self.assertEqual(BackupStateDao(self.db).get(self.s.id).written_seq, 1)


class DivergeTest(Base):
    def setUp(self):
        super().setUp()
        self.s = self.repo.start_session(1, 1)
        self.repo.append(self.s.id, "user", "u0", None, 10, attachments=[self.photo("p0.jpg")])
        self.repo.append(self.s.id, "assistant", "a1", None, 11)
        self.repo.append(self.s.id, "user", "u2", None, 12, attachments=[self.photo("p2.jpg")])
        self.repo.append(self.s.id, "assistant", "a3", None, 13)
        BackupStateDao(self.db).upsert(BackupState(self.s.id, "page", "dbid", written_seq=1))
        self.tail = [Line(2, "user", "P2", None, 200, None), Line(3, "assistant", "P3", "joy", 201, "L"), Line(4, "user", "P4", None, 202, None)]

    def test_diverge(self):
        br = self.repo.diverge_to_branch(self.s.id, 2, self.tail)
        self.assertNotEqual(br.sync_id, self.s.sync_id)
        self.assertEqual(br.branched_from_session_id, self.s.id)
        self.assertEqual([m.text for m in self.repo.messages(br.id)], ["u0", "a1", "u2", "a3"])
        self.assertEqual(self.seqs(br.id), [0, 1, 2, 3])
        self.assertEqual([m.text for m in self.repo.messages(self.s.id)], ["u0", "a1", "P2", "P3", "P4"])
        self.assertEqual(self.seqs(self.s.id), [0, 1, 2, 3, 4])
        self.assertEqual(BackupStateDao(self.db).get(self.s.id).written_seq, 4)
        self.assertIsNone(BackupStateDao(self.db).get(br.id))
        self.assertEqual(self.repo.messages(self.s.id)[3].emotion, "joy")
        self.assertNotIn("p2.jpg", self.files.list())
        self.assertIn("p0.jpg", self.files.list())
        brp = [a.path for m in self.repo.messages(br.id) for a in m.attachments]
        self.assertEqual(len(brp), 2)
        self.assertTrue(set(brp) <= set(self.files.list()))
        self.assertNotIn("p0.jpg", brp)

    def test_failure_rolls_back_and_removes_copies(self):
        before = self.files.list()
        orig = self.db.execute
        calls = {"n": 0}

        def boom(sql, *a, **k):
            if sql.startswith("DELETE FROM messages"):
                raise RuntimeError("x")
            return orig(sql, *a, **k)

        with mock.patch.object(self.db, "execute", boom):
            with self.assertRaises(RuntimeError):
                self.repo.diverge_to_branch(self.s.id, 2, self.tail)
        self.assertEqual(sorted(self.files.list()), sorted(before))
        self.assertEqual(len(self.repo.messages(self.s.id)), 4)
        self.assertEqual(self.counts()[0], 1)
        self.assertEqual(BackupStateDao(self.db).get(self.s.id).written_seq, 1)

    def test_created_at_out_of_seq_order(self):
        s = self.repo.start_session(1, 1)
        self.repo.append(s.id, "user", "u0", None, 50, attachments=[self.photo("q0.jpg")])
        self.repo.append(s.id, "assistant", "a1", None, 60, attachments=[self.photo("q1.jpg")])
        self.db.execute("UPDATE messages SET createdAt = 10 WHERE sessionId = ? AND seq = 1", (s.id,))  # seq 1 is older
        BackupStateDao(self.db).upsert(BackupState(s.id, "p", "d", written_seq=0))
        br = self.repo.diverge_to_branch(s.id, 1, [Line(1, "assistant", "P1", None, 70, None)])
        by_seq = lambda sid: [r["text"] for r in self.db.query("SELECT text FROM messages WHERE sessionId = ? ORDER BY seq", (sid,))]
        self.assertEqual(by_seq(br.id), ["u0", "a1"])
        self.assertEqual(by_seq(s.id), ["u0", "P1"])
        self.assertNotIn("q1.jpg", self.files.list())
        self.assertIn("q0.jpg", self.files.list())
        self.assertEqual(len(self.files.list()), 5)  # setUp p0,p2 + q0 + the branch copies of q0,q1

    def test_concurrent_append_aborts_cleanly(self):
        before = sorted(self.files.list())
        orig = self.repo.messages

        def racing(sid):
            out = orig(sid)
            self.repo.append(sid, "user", "late", None, 99)
            return out

        n_before = self.db.scalar("SELECT COUNT(*) FROM messages")
        with mock.patch.object(self.repo, "messages", racing):
            with self.assertRaises(ValueError):
                self.repo.diverge_to_branch(self.s.id, 2, self.tail)
        self.assertEqual(sorted(self.files.list()), before)
        self.assertEqual(self.counts()[0], 1)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM messages"), n_before + 1)
        self.assertEqual(self.seqs(self.s.id), [0, 1, 2, 3, 4])
        self.assertEqual(BackupStateDao(self.db).get(self.s.id).written_seq, 1)


class BackupStateDaoTest(Base):
    def test_crud(self):
        dao = BackupStateDao(self.db)
        self.assertIsNone(dao.get(1))
        dao.upsert(BackupState(1, None, None, last_error="e", known_count=4))
        dao.upsert(BackupState(2, "p", "d", written_seq=3, known_updated=9, rejected_updated=8))
        self.assertEqual(dao.get(1).known_count, 4)
        self.assertEqual(dao.get(1).written_seq, -1)
        self.assertEqual(len(dao.all()), 2)
        dao.upsert(BackupState(1, "p", "d"))
        self.assertEqual(dao.get(1).page_id, "p")
        dao.delete(1)
        self.assertEqual([s.session_id for s in dao.all()], [2])


if __name__ == "__main__":
    unittest.main()
