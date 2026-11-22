import dataclasses
import io
import re
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from datetime import timedelta, timezone

from characterchat.chat.attachments import AttachmentFiles
from characterchat.chat.repository import ChatRepository
from characterchat.data.db import BackupState, BackupStateDao, Database
from characterchat.data.settings import SettingsStore
from characterchat.memory.backup import transcript as tr
from characterchat.memory.backup.sync import BackupConfig, BackupSync, CatchUpOutcome, backup_config
from characterchat.memory.backup.writer import BackupError, PERMANENT, TRANSIENT
from characterchat.memory.recorder import DONE, RETRY

DB = "0123456789abcdef0123456789abcdef"
DB2 = "fedcba9876543210fedcba9876543210"
T0 = 1767268800000  # 2026-01-01T12:00:00Z
SECRET = "secret_NotionText_0123456789"
JST = timezone(timedelta(hours=9))


class FakeBackupWriter:
    """Records every call, can fail a call (script), and keeps the page bodies so tests can decode them."""

    def __init__(self):
        self.attempts = []
        self.done = []
        self.pages = {}
        self.script = lambda call: None
        self._next = 1

    def create_session_page(self, database_id, title, character_name, llm_label, started_at_ms, header):
        c = ("create", dict(database_id=database_id, title=title, character_name=character_name, llm_label=llm_label,
                            started_at_ms=started_at_ms, header=header))
        self.attempts.append(c)
        self.script(c)
        self.done.append(c)
        pid = "%032x" % self._next
        self._next += 1
        self.pages[pid] = header
        return pid

    def append_transcript(self, database_id, page_id, markdown, message_count, at_ms):
        c = ("append", dict(database_id=database_id, page_id=page_id, markdown=markdown, message_count=message_count, at_ms=at_ms))
        self.attempts.append(c)
        self.script(c)
        self.done.append(c)
        self.pages[page_id] += "\n" + markdown

    def list_sessions(self, database_id, cursor):
        raise AssertionError("unused")

    def read_page(self, database_id, page_id):
        raise AssertionError("unused")

    def ensure_database_properties(self, database_id):
        raise AssertionError("unused")


class FakeCatchUp:
    def __init__(self, outcome=None, error=None):
        self.outcome = outcome or CatchUpOutcome(set(), False)
        self.error = error
        self.calls = []
        self.locked = []
        self.sync = None

    def run(self, db):
        self.calls.append(db)
        if self.sync is not None:
            self.locked.append(self.sync.lock.locked())
        if self.error is not None:
            raise self.error
        return self.outcome


def transient(msg="Notionとの通信に失敗しました"):
    return BackupError(TRANSIENT, msg)


def permanent(msg="Notionの操作を実行できませんでした"):
    return BackupError(PERMANENT, msg)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database()
        self.chats = ChatRepository(self.db, AttachmentFiles(self.tmp.name))
        self.dao = BackupStateDao(self.db)
        self.writer = FakeBackupWriter()
        self.enabled = True
        self.database_id = DB
        self.not_before = 0
        self.pull = False
        self.config = BackupConfig(enabled=lambda: self.enabled, database_id=lambda: self.database_id,
                                   not_before=lambda: self.not_before, pull_enabled=lambda: self.pull)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def sync(self, catch_up=None, state=None, name=lambda _cid: "Miku", writer=None):
        return BackupSync(writer or self.writer, self.chats, state or self.dao, self.config, catch_up=catch_up,
                          clock_ms=lambda: T0, character_name=name, tz=JST)

    def session(self, at=T0):
        return self.chats.start_session(1, at)

    def say(self, s, *texts):
        for i, t in enumerate(texts):
            self.chats.append(s.id, "user" if i % 2 == 0 else "assistant", t, None, T0 + i * 1000,
                              llm_label="ANTHROPIC:claude" if i % 2 == 1 else None)

    def raw_message(self, sid, role, text, emotion=None, llm=None, at=T0):
        seq = self.db.scalar("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE sessionId = ?", (sid,))
        self.db.execute("INSERT INTO messages (sessionId, role, text, emotion, createdAt, llmLabel, seq) VALUES (?,?,?,?,?,?,?)",
                        (sid, role, text, emotion, at, llm, seq))

    def decoded(self, page_id):
        d = tr.decode(self.writer.pages[page_id])
        self.assertIsInstance(d, tr.Ok)
        return d.lines

    def appends(self):
        return [c for k, c in self.writer.done if k == "append"]

    def creates(self):
        return [c for k, c in self.writer.done if k == "create"]

    def st(self, sid):
        return self.dao.get(sid)


class WriteTest(Base):
    def test_creates_page_then_appends_all_messages_and_advances_written_seq(self):
        s = self.session()
        self.say(s, "こんにちは", "やあ", "元気?")
        self.assertEqual(DONE, self.sync().sync_all())
        c = self.creates()
        self.assertEqual(1, len(c))
        c = c[0]
        self.assertEqual(DB, c["database_id"])
        self.assertEqual(tr.header(s.sync_id), c["header"])
        self.assertEqual("Miku 2026-01-01 21:00", c["title"])
        self.assertEqual("Miku", c["character_name"])
        self.assertEqual("ANTHROPIC:claude", c["llm_label"])
        self.assertEqual(T0, c["started_at_ms"])
        a = self.appends()
        self.assertEqual(1, len(a))
        self.assertEqual(3, a[0]["message_count"])
        self.assertEqual(T0, a[0]["at_ms"])
        st = self.st(s.id)
        self.assertEqual(2, st.written_seq)
        self.assertEqual(list(self.writer.pages)[0], st.page_id)
        self.assertEqual(DB, st.database_id)
        self.assertEqual(["こんにちは", "やあ", "元気?"], [l.text for l in self.decoded(st.page_id)])
        self.assertEqual([], self.dao.dirty_session_ids(0, DB))
        # a second pass writes nothing
        n = len(self.writer.attempts)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(n, len(self.writer.attempts))

    def test_uses_session_title_when_present(self):
        s = self.session()
        self.db.execute("UPDATE sessions SET title = 'あいさつ' WHERE id = ?", (s.id,))
        self.say(s, "a")
        self.sync().sync_all()
        self.assertEqual("あいさつ", self.creates()[0]["title"])

    def test_cuts_long_title_and_labels_by_code_points(self):
        s = self.session()
        self.db.execute("UPDATE sessions SET title = ? WHERE id = ?", ("😀" * 150, s.id))
        self.chats.append(s.id, "user", "q", None, T0)
        self.chats.append(s.id, "assistant", "a", None, T0, llm_label="😀" * 300)
        self.sync().sync_all()
        c = self.creates()[0]
        self.assertEqual("😀" * 100, c["title"])
        self.assertEqual("😀" * 256, c["llm_label"])

    def test_cuts_character_name_at_one_hundred_code_points(self):
        s = self.session()
        self.say(s, "a")
        self.sync(name=lambda _: "😀" * 150).sync_all()
        self.assertEqual("😀" * 100, self.creates()[0]["character_name"])

    def test_unknown_character_name(self):
        s = self.session()
        self.say(s, "a")
        self.sync(name=lambda _: None).sync_all()
        self.assertEqual("不明", self.creates()[0]["character_name"])

    def test_second_run_appends_only_new_messages(self):
        s = self.session()
        self.say(s, "1", "2")
        sy = self.sync()
        sy.sync_all()
        self.chats.append(s.id, "user", "3", None, T0)
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual(1, len(self.creates()))
        self.assertEqual(2, len(self.appends()))
        self.assertEqual(3, self.appends()[-1]["message_count"])
        self.assertEqual(["1", "2", "3"], [l.text for l in self.decoded(list(self.writer.pages)[0])])

    def test_orders_by_seq_not_by_created_at(self):
        s = self.session()
        self.chats.append(s.id, "user", "first", None, T0 + 5000)
        self.chats.append(s.id, "assistant", "second", None, T0)  # older clock, later seq
        self.sync().sync_all()
        lines = self.decoded(list(self.writer.pages)[0])
        self.assertEqual([(0, "first"), (1, "second")], [(l.seq, l.text) for l in lines])

    def test_chunks_at_most_fifty_messages_per_append(self):
        s = self.session()
        self.say(s, *[f"m{i}" for i in range(120)])
        self.sync().sync_all()
        self.assertEqual([50, 100, 120], [a["message_count"] for a in self.appends()])
        self.assertEqual(119, self.st(s.id).written_seq)
        self.assertEqual(50, BackupSync.CHUNK)

    def test_chunk_failure_keeps_earlier_progress(self):
        s = self.session()
        self.say(s, *[f"m{i}" for i in range(120)])
        n = [0]

        def script(c):
            if c[0] == "append":
                n[0] += 1
                if n[0] == 2:
                    raise transient()

        self.writer.script = script
        self.assertEqual(RETRY, self.sync().sync_all())
        st = self.st(s.id)
        self.assertEqual(49, st.written_seq)
        self.assertEqual(1, st.attempts)
        self.assertEqual("PENDING", st.status)

    def test_disabled_or_no_database_does_nothing(self):
        s = self.session()
        self.say(s, "a")
        self.enabled = False
        self.assertEqual(DONE, self.sync().sync_all())
        self.enabled = True
        for v in (None, "  ", ""):
            self.database_id = v
            self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual([], self.writer.attempts)

    def test_session_without_messages_is_skipped(self):
        self.session()
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual([], self.writer.attempts)

    def test_crash_after_append_before_state_update_resends_and_decoder_dedups(self):
        s = self.session()
        self.say(s, "1", "2", "3")
        sy = self.sync()
        sy.sync_all()
        st = self.st(s.id)
        self.dao.upsert(dataclasses.replace(st, written_seq=0))  # the update after the append was lost
        sy.sync_all()
        page = self.writer.pages[st.page_id]
        self.assertEqual(2, len(re.findall(r'"seq":1,', page)))
        self.assertEqual([0, 1, 2], [l.seq for l in self.decoded(st.page_id)])
        self.assertEqual(["1", "2", "3"], [l.text for l in self.decoded(st.page_id)])

    def test_unnormalisable_database_id_does_not_create_a_page_on_every_pass(self):
        self.database_id = "not-a-notion-id"
        s = self.session()
        self.say(s, "1")
        sy = self.sync()
        sy.sync_all()
        self.chats.append(s.id, "user", "2", None, T0)
        sy.sync_all()
        self.assertEqual(1, len(self.creates()))
        self.assertEqual(2, len(self.appends()))

    def test_trims_the_database_id(self):
        self.database_id = "  " + DB + " "
        s = self.session()
        self.say(s, "1")
        self.sync().sync_all()
        self.assertEqual(DB, self.creates()[0]["database_id"])
        self.assertEqual(DB, self.st(s.id).database_id)

    def test_invalid_page_id_from_writer_is_permanent(self):
        s = self.session()
        self.say(s, "1")
        w = FakeBackupWriter()
        w.create_session_page = lambda *a: "not an id"
        self.assertEqual(DONE, self.sync(writer=w).sync_all())
        self.assertEqual("FAILED", self.st(s.id).status)


class FailureTest(Base):
    def test_transient_failure_keeps_other_sessions_going(self):
        a, b = self.session(), self.session()
        self.say(a, "a1")
        self.say(b, "b1")

        def script(c):
            if c[0] == "create" and len(self.writer.attempts) == 1:
                raise transient()

        self.writer.script = script
        self.assertEqual(RETRY, self.sync().sync_all())
        sa = self.st(a.id)
        self.assertEqual(1, sa.attempts)
        self.assertEqual("PENDING", sa.status)
        self.assertEqual(1, len(self.creates()))
        self.assertEqual(0, self.st(b.id).written_seq)
        self.writer.script = lambda c: None
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertEqual(0, self.st(a.id).attempts)

    def test_transient_failure_becomes_failed_at_max_attempts(self):
        s = self.session()
        self.say(s, "a")

        def script(c):
            raise transient()

        self.writer.script = script
        sy = self.sync()
        self.assertEqual(8, BackupSync.MAX_ATTEMPTS)
        for _ in range(BackupSync.MAX_ATTEMPTS - 1):
            self.assertEqual(RETRY, sy.sync_all())
        self.assertEqual("PENDING", self.st(s.id).status)
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual("FAILED", self.st(s.id).status)
        self.assertEqual(1, sy.failed_count())
        self.assertEqual(1, sy.retry_failed())
        self.assertEqual("PENDING", self.st(s.id).status)
        self.assertEqual(0, self.st(s.id).attempts)

    def test_permanent_failure_marks_failed_and_skips_until_retry(self):
        s = self.session()
        self.say(s, "a")

        def script(c):
            raise permanent()

        self.writer.script = script
        sy = self.sync()
        self.assertEqual(DONE, sy.sync_all())
        st = self.st(s.id)
        self.assertEqual("FAILED", st.status)
        self.assertIsNotNone(st.last_error)
        self.assertEqual(1, sy.failed_count())
        self.assertEqual(0, sy.pending_count())
        before = len(self.writer.attempts)
        sy.sync_all()
        self.assertEqual(before, len(self.writer.attempts))  # skipped
        self.writer.script = lambda c: None
        self.assertEqual(1, sy.retry_failed())
        self.assertEqual(1, sy.pending_count())
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual("PENDING", self.st(s.id).status)
        self.assertEqual(0, self.st(s.id).written_seq)
        self.assertEqual(0, sy.pending_count())

    def test_page_gone_fails_only_that_session(self):
        a, b = self.session(), self.session()
        self.say(a, "a1")
        self.say(b, "b1")
        sy = self.sync()
        sy.sync_all()
        self.chats.append(a.id, "assistant", "a2", None, T0)
        self.chats.append(b.id, "assistant", "b2", None, T0)
        page_a = self.st(a.id).page_id

        def script(c):
            if c[0] == "append" and c[1]["page_id"] == page_a:
                raise permanent()  # page gone / unshared

        self.writer.script = script
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual("FAILED", self.st(a.id).status)
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertEqual("PENDING", self.st(b.id).status)
        self.assertEqual(1, self.st(b.id).written_seq)

    def test_notion_not_connected_is_transient_and_does_not_raise(self):
        s = self.session()
        self.say(s, "a")

        def script(c):
            raise BackupError(TRANSIENT, "Notionが未接続です")

        self.writer.script = script
        self.assertEqual(RETRY, self.sync().sync_all())
        self.assertEqual("PENDING", self.st(s.id).status)

    def test_unencodable_message_fails_only_that_session(self):
        bad, good = self.session(), self.session()
        self.raw_message(bad.id, "system", "x" * 20_001)  # a role the encoder rejects
        self.say(good, "ok")
        self.assertEqual(DONE, self.sync().sync_all())
        st = self.st(bad.id)
        self.assertEqual("FAILED", st.status)
        self.assertTrue(all(ord(ch) < 128 for ch in st.last_error))
        self.assertNotIn("xxxx", st.last_error)
        self.assertEqual(0, self.st(good.id).written_seq)

    def test_bookkeeping_failure_of_one_session_does_not_abort_the_pass(self):
        a, b = self.session(), self.session()
        self.say(a, "a1")
        self.say(b, "b1")
        real = self.dao

        class Flaky:
            def __getattr__(self, name):
                return getattr(real, name)

            def upsert(self, e):
                if e.session_id == a.id:
                    raise RuntimeError("disk")
                real.upsert(e)

        def script(c):
            if len(self.writer.attempts) == 1:
                raise transient()

        self.writer.script = script
        self.assertEqual(RETRY, self.sync(state=Flaky()).sync_all())
        self.assertEqual(0, real.get(b.id).written_seq)

    def test_foreign_exception_text_is_never_stored_or_logged(self):
        a, b = self.session(), self.session()
        self.say(a, "a1")
        self.say(b, "b1")

        def script(c):
            if c[0] == "create" and len(self.writer.attempts) == 1:
                raise RuntimeError(SECRET)
            raise BackupError(TRANSIENT, "Notionとの通信に失敗しました")

        self.writer.script = script
        err = io.StringIO()
        with redirect_stderr(err), self.assertNoLogs(level="DEBUG"):
            self.assertEqual(RETRY, self.sync().sync_all())
            self.assertEqual("RuntimeError", self.st(a.id).last_error)
            self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(error=RuntimeError(SECRET))).sync_all())
            self.pull = True
            self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(error=RuntimeError(SECRET))).sync_all())
            sy = self.sync(catch_up=FakeCatchUp(error=RuntimeError(SECRET)))
            sy.request_sync()
            self.assertTrue(sy.wait_idle(5))
        self.assertNotIn(SECRET, err.getvalue())
        self.assertNotIn(SECRET, self.st(a.id).last_error)
        self.assertNotIn(SECRET, self.st(b.id).last_error)
        self.assertTrue(self.st(b.id).last_error.startswith("TRANSIENT: "))


class LocalDeleteTest(Base):
    def test_locally_deleted_session_is_not_written(self):
        s = self.session()
        self.say(s, "a")
        self.chats.delete_local(s.id)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual([], self.writer.attempts)

    def test_session_deleted_locally_midway_is_skipped_without_error(self):
        a, b = self.session(), self.session()
        self.say(a, "a1")
        self.say(b, "b1")

        def script(c):
            if c[0] == "create" and len(self.writer.attempts) == 1:
                self.chats.delete_local(a.id)

        self.writer.script = script
        self.assertEqual(DONE, self.sync().sync_all())
        first = list(self.writer.pages)[0]
        self.assertFalse(any(x["page_id"] == first for x in self.appends()))
        self.assertEqual(1, len(self.appends()))  # only b
        st = self.st(a.id)
        self.assertTrue(st is None or st.status != "FAILED")

    def test_session_deleted_between_chunks_stops_without_error(self):
        s = self.session()
        self.say(s, *[f"m{i}" for i in range(120)])

        def script(c):
            if c[0] == "append":
                self.chats.delete_local(s.id)

        self.writer.script = script
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(1, len(self.appends()))
        self.assertEqual("PENDING", self.st(s.id).status)


class NotBeforeTest(Base):
    def test_respects_not_before(self):
        old, new = self.session(T0 - 100_000), self.session(T0)
        self.say(old, "o")
        self.say(new, "n")
        self.not_before = T0
        self.sync().sync_all()
        self.assertEqual(1, len(self.creates()))
        self.assertIsNone(self.st(old.id))

    def test_re_enabled_without_past_sessions_keeps_syncing_a_session_that_already_has_a_page(self):
        s = self.session(T0)
        self.say(s, "1")
        self.sync().sync_all()
        self.not_before = T0 + 60_000
        self.chats.append(s.id, "assistant", "2", None, T0)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(1, len(self.creates()))
        self.assertEqual(2, len(self.appends()))
        self.assertEqual(["1", "2"], [l.text for l in self.decoded(list(self.writer.pages)[0])])
        old = self.session(T0)
        self.say(old, "x")
        self.sync().sync_all()
        self.assertIsNone(self.st(old.id))


class DatabaseSwitchTest(Base):
    def test_database_switched_creates_a_new_page_and_resends_everything(self):
        s = self.session()
        self.say(s, "1", "2")
        sy = self.sync()
        sy.sync_all()
        self.database_id = DB2
        self.chats.append(s.id, "user", "3", None, T0)
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual(2, len(self.creates()))
        self.assertEqual(DB2, self.creates()[-1]["database_id"])
        st = self.st(s.id)
        self.assertEqual(DB2, st.database_id)
        self.assertEqual(list(self.writer.pages)[-1], st.page_id)
        self.assertEqual(["1", "2", "3"], [l.text for l in self.decoded(st.page_id)])

    def test_switching_the_database_mid_pass_fails_no_session_and_the_next_pass_copies(self):
        s1, s2 = self.session(), self.session(T0 + 1)
        self.say(s1, "a", "b")
        self.say(s2, "c", "d")
        sy = self.sync()

        def script(call):
            if call[1]["database_id"] == DB:  # the user switches while this pass runs on the old database
                self.database_id = DB2
                raise permanent("バックアップ先のデータベースではありません")

        self.writer.script = script
        self.assertEqual(RETRY, sy.sync_all())
        self.assertEqual(0, self.dao.failed_count())
        for s in (s1, s2):
            st = self.st(s.id)
            self.assertTrue(st is None or (st.status != "FAILED" and st.attempts == 0))
        self.writer.script = lambda call: None
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual({DB2}, {c["database_id"] for c in self.creates()})
        for s in (s1, s2):
            self.assertEqual(DB2, self.st(s.id).database_id)

    def test_copies_fully_synced_sessions_and_leaves_the_old_page_alone(self):
        s = self.session()
        self.say(s, "1", "2")
        self.sync().sync_all()
        old_page = list(self.writer.pages)[0]
        old_body = self.writer.pages[old_page]
        self.database_id = DB2  # nothing new was said
        self.assertEqual(1, self.sync().pending_count())
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(2, len(self.creates()))
        self.assertEqual(DB2, self.creates()[-1]["database_id"])
        st = self.st(s.id)
        self.assertEqual(DB2, st.database_id)
        self.assertEqual(["1", "2"], [l.text for l in self.decoded(st.page_id)])
        self.assertEqual(old_body, self.writer.pages[old_page])
        self.assertFalse(any(a["page_id"] == old_page and a["database_id"] == DB2 for a in self.appends()))
        self.sync().sync_all()
        self.assertEqual(2, len(self.creates()))  # done: not copied again

    def test_db_switch_resets_the_pull_bookkeeping(self):
        s = self.session()
        self.say(s, "a")
        self.dao.upsert(BackupState(s.id, "p" * 32, DB2, written_seq=0, known_updated=5, rejected_updated=7, known_count=3))
        self.sync().sync_all()
        st = self.st(s.id)
        self.assertEqual(DB, st.database_id)
        self.assertEqual(0, st.known_updated)
        self.assertEqual(-1, st.rejected_updated)
        self.assertEqual(0, st.known_count)


class TruncationTest(Base):
    def test_over_long_message_is_backed_up_truncated_and_later_messages_still_sync(self):
        s = self.session()
        self.chats.append(s.id, "user", "a" * 250_000, None, T0)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual("PENDING", self.st(s.id).status)
        self.chats.append(s.id, "assistant", "later", None, T0)
        self.assertEqual(DONE, self.sync().sync_all())
        st = self.st(s.id)
        self.assertEqual("PENDING", st.status)
        self.assertEqual(1, st.written_seq)
        mx = tr.Limits().max_message_chars
        lines = self.decoded(st.page_id)
        self.assertEqual("a" * (mx - len(tr.TRUNCATION_MARKER)) + tr.TRUNCATION_MARKER, lines[0].text)
        self.assertEqual("later", lines[1].text)

    def test_message_exactly_at_the_limit_is_unchanged(self):
        s = self.session()
        text = "b" * tr.Limits().max_message_chars
        self.chats.append(s.id, "user", text, None, T0)
        self.sync().sync_all()
        self.assertEqual(text, self.decoded(list(self.writer.pages)[0])[0].text)

    def test_long_emotion_and_label_are_truncated_before_encoding(self):
        s = self.session()
        self.chats.append(s.id, "user", "q", None, T0)
        self.chats.append(s.id, "assistant", "a", None, T0, llm_label="L" * 300)
        self.sync().sync_all()
        self.assertEqual(256, len(self.decoded(list(self.writer.pages)[0])[-1].llm_label))

    def test_truncates_emotion_and_label_without_splitting_surrogates(self):
        s = self.session()
        self.raw_message(s.id, "assistant", "t", emotion="a" * 63 + "😀" + "b", llm="😀" * 300)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual("PENDING", self.st(s.id).status)
        line = self.decoded(list(self.writer.pages)[0])[0]
        self.assertEqual("a" * 63, line.emotion)
        self.assertEqual("😀" * 128, line.llm_label)  # 256 UTF-16 units
        self.assertEqual("😀" * 256, self.creates()[0]["llm_label"])

    def test_labels_full_of_escaped_characters_still_sync(self):
        for emotion, llm in (("`" * 64, "`" * 256), ("<" * 64, "&" * 256), ("&" * 64, "<" * 256)):
            s = self.session()
            self.raw_message(s.id, "assistant", "t", emotion=emotion, llm=llm)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(3, len(self.writer.pages))
        for page in self.writer.pages:
            line = self.decoded(page)[0]
            self.assertEqual("t", line.text)
            self.assertTrue(line.llm_label)
        self.assertEqual([], self.dao.dirty_session_ids(0, DB))


class ChainTest(Base):
    def assert_chain(self, lines, texts):
        self.assertEqual(texts, [l.text for l in lines])
        self.assertEqual(list(range(len(texts))), [l.seq for l in lines])
        self.assertEqual("", lines[0].prev_hash)
        for i in range(1, len(lines)):
            self.assertEqual(tr.chain_hash(lines[i - 1]), lines[i].prev_hash, f"seq {i}")

    def test_every_written_line_carries_h(self):
        s = self.session()
        self.say(s, "a", "b", "c")
        self.sync().sync_all()
        page = self.writer.pages[list(self.writer.pages)[0]]
        self.assertEqual(3, page.count('"h":'))

    def test_writes_a_chain_across_chunks_and_across_runs(self):
        s = self.session()
        self.say(s, *[f"m{i}" for i in range(120)])
        sy = self.sync()
        sy.sync_all()
        self.chats.append(s.id, "user", "late", None, T0 + 500_000)
        sy.sync_all()
        self.assert_chain(self.decoded(list(self.writer.pages)[0]), [f"m{i}" for i in range(120)] + ["late"])

    def test_chain_survives_restarts_failures_chunks_and_truncated_lines(self):
        s = self.session()
        long_text = "z" * 250_000
        texts = [f"m{i}" for i in range(120)]
        texts[49] = long_text  # last line of the first chunk is stored truncated: the next chunk chains to the stored text
        texts[50] = long_text
        for i, t in enumerate(texts):
            self.raw_message(s.id, "user" if i % 2 == 0 else "assistant", t, emotion="e" * 100 if i % 3 == 0 else None,
                             llm="L" * 400 if i % 2 else None, at=T0 + i)
        n = [0]

        def script(c):
            if c[0] == "append":
                n[0] += 1
                if n[0] == 3:
                    raise transient()

        self.writer.script = script
        self.assertEqual(RETRY, self.sync().sync_all())  # chunks 1, 2 written, 3 failed
        self.assertEqual(99, self.st(s.id).written_seq)
        self.writer.script = lambda c: None
        self.assertEqual(DONE, self.sync().sync_all())  # a new instance (restart): state comes from the DAO only
        for i in range(120, 175):
            self.raw_message(s.id, "user", f"m{i}", at=T0 + i)
            texts.append(f"m{i}")
        self.assertEqual(DONE, self.sync().sync_all())
        self.raw_message(s.id, "assistant", "last", at=T0)
        texts.append("last")
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual([50, 100, 120, 170, 175, 176], [a["message_count"] for a in self.appends()])
        expected = [tr.fit_text(t) for t in texts]
        self.assert_chain(self.decoded(list(self.writer.pages)[0]), expected)

    def test_a_write_leaves_the_page_unverified(self):
        s = self.session()
        self.say(s, "a", "b")
        self.dao.upsert(BackupState(s.id, None, None, known_updated=9, known_count=4))
        self.sync().sync_all()
        st = self.st(s.id)
        self.assertEqual(0, st.known_updated)
        self.assertEqual(0, st.known_count)


class EchoTest(Base):
    def test_imported_session_is_not_written_back(self):
        lines = [tr.Line(i, "user" if i % 2 == 0 else "assistant", f"t{i}", None, T0 + i, None) for i in range(3)]
        s = self.chats.import_synced("sync-1", 1, "t", T0, lines, "a" * 32, DB)
        self.assertIsNotNone(s)
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual([], self.writer.attempts)

    def test_pulled_lines_are_not_written_back(self):
        s = self.session()
        self.say(s, "1", "2")
        self.sync().sync_all()
        pulled = [tr.Line(2, "user", "from the other device", None, T0, None)]
        self.chats.append_pulled(s.id, pulled)
        n = len(self.writer.attempts)
        self.assertEqual(0, self.sync().pending_count())
        self.assertEqual(DONE, self.sync().sync_all())
        self.assertEqual(n, len(self.writer.attempts))
        self.chats.append(s.id, "assistant", "own", None, T0)
        self.sync().sync_all()
        self.assertEqual(1, self.appends()[-1]["markdown"].count('"seq":'))
        self.assertIn('"seq":3,', self.appends()[-1]["markdown"])


class CatchUpGateTest(Base):
    def paged_and_unpaged(self):
        a = self.session()
        self.say(a, "a1")
        self.sync().sync_all()  # page exists now
        self.chats.append(a.id, "user", "a2", None, T0)
        b = self.session()
        self.say(b, "b1")  # no page yet: always writable
        self.pull = True
        return a, b

    def test_pull_off_never_calls_catch_up(self):
        s = self.session()
        self.say(s, "a")
        c = FakeCatchUp()
        self.assertEqual(DONE, self.sync(catch_up=c).sync_all())
        self.assertEqual([], c.calls)
        self.assertEqual(1, len(self.appends()))

    def test_writes_a_paged_session_only_when_catch_up_confirmed_it(self):
        a, b = self.paged_and_unpaged()
        c = FakeCatchUp(CatchUpOutcome(set(), False))
        sy = self.sync(catch_up=c)
        c.sync = sy
        self.assertEqual(DONE, sy.sync_all())  # unconfirmed is not a retry
        self.assertEqual([DB], c.calls)
        self.assertEqual([True], c.locked)  # catch-up runs under the same lock
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertEqual(0, self.st(b.id).written_seq)
        c.outcome = CatchUpOutcome({a.id}, False)
        self.assertEqual(DONE, sy.sync_all())
        self.assertEqual(1, self.st(a.id).written_seq)

    def test_confirmed_a_writes_a_not_b(self):
        a = self.session()
        b = self.session()
        self.say(a, "a1")
        self.say(b, "b1")
        self.sync().sync_all()
        self.chats.append(a.id, "user", "a2", None, T0)
        self.chats.append(b.id, "user", "b2", None, T0)
        self.pull = True
        n = len(self.appends())
        self.assertEqual(DONE, self.sync(catch_up=FakeCatchUp(CatchUpOutcome({a.id}, False))).sync_all())
        self.assertEqual(1, self.st(a.id).written_seq)
        self.assertEqual(0, self.st(b.id).written_seq)
        self.assertEqual(n + 1, len(self.appends()))

    def test_transient_listing_failure_writes_no_paged_session_and_retries(self):
        a, b = self.paged_and_unpaged()
        n = len(self.appends())
        self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(CatchUpOutcome(set(), True))).sync_all())
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertFalse(any(x["page_id"] == self.st(a.id).page_id for x in self.appends()[n:]))

    def test_transient_failure_without_confirmed_set_fails_closed(self):
        a, b = self.paged_and_unpaged()
        page_a = self.st(a.id).page_id
        n = len(self.appends())
        self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(CatchUpOutcome(None, True))).sync_all())
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertFalse(any(x["page_id"] == page_a for x in self.appends()[n:]))
        self.assertEqual(0, self.st(b.id).written_seq)  # the page-less one is written (Android parity)
        self.assertEqual(2, len(self.creates()))

    def test_catch_up_failure_writes_no_paged_session_and_retries(self):
        a, b = self.paged_and_unpaged()
        self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(error=RuntimeError("boom"))).sync_all())
        self.assertEqual(0, self.st(a.id).written_seq)
        self.assertEqual(0, self.st(b.id).written_seq)  # the page-less one was written
        self.assertEqual(RETRY, self.sync(catch_up=FakeCatchUp(CatchUpOutcome({a.id}, True))).sync_all())
        self.assertEqual(1, self.st(a.id).written_seq)

    def test_a_catch_up_that_cannot_check_at_all_lets_every_write_through(self):
        a = self.session()
        self.say(a, "a1")
        self.sync().sync_all()
        self.chats.append(a.id, "user", "a2", None, T0)
        self.pull = True
        self.assertEqual(DONE, self.sync(catch_up=FakeCatchUp(CatchUpOutcome(None, False))).sync_all())
        self.assertEqual(1, self.st(a.id).written_seq)

    def test_a_session_whose_page_is_in_another_database_needs_no_confirmation(self):
        s = self.session()
        self.say(s, "a")
        self.dao.upsert(BackupState(s.id, "p" * 32, DB2, written_seq=0))
        self.pull = True
        self.assertEqual(DONE, self.sync(catch_up=FakeCatchUp()).sync_all())
        self.assertEqual(1, len(self.creates()))

    def test_disabled_never_calls_catch_up(self):
        self.pull = True
        self.enabled = False
        c = FakeCatchUp()
        self.assertEqual(DONE, self.sync(catch_up=c).sync_all())
        self.assertEqual([], c.calls)


class IsolationTest(Base):
    def test_backup_database_sharing_ids_with_the_memory_database_writes_nothing(self):
        from tests.test_backup_writer import DB as WDB, DS as WDS, MEM_DB, WriterCase

        # the memory database id is a data source of the backup database / the very same database
        for backup, memory in ((WDB, WDS.replace("-", "")), (MEM_DB, MEM_DB)):
            with self.subTest(memory=memory):
                case = WriterCase()
                case.setUp()
                case.backup, case.memory = backup, memory
                self.database_id = backup
                s = self.session()
                self.say(s, "1", "2")
                err = io.StringIO()
                with redirect_stderr(err):
                    result = self.sync(writer=case.writer()).sync_all()
                self.assertEqual(DONE, result)
                self.assertEqual(0, case.writes())
                self.assertEqual("FAILED", self.st(s.id).status)
                self.assertIsNone(self.st(s.id).page_id)
                self.assertEqual("", err.getvalue())


class ConcurrencyTest(Base):
    def test_sync_all_is_serialized(self):
        s = self.session()
        self.say(s, "a")
        entered = threading.Event()
        go = threading.Event()

        def script(c):
            if c[0] == "create":
                entered.set()
                go.wait(5)

        self.writer.script = script
        sy = self.sync()
        results = []
        t1 = threading.Thread(target=lambda: results.append(sy.sync_all()))
        t1.start()
        self.assertTrue(entered.wait(5))
        t2 = threading.Thread(target=lambda: results.append(sy.sync_all()))
        t2.start()
        time.sleep(0.05)
        self.assertTrue(sy.lock.locked())
        go.set()
        t1.join(5)
        t2.join(5)
        self.assertEqual([DONE, DONE], results)
        self.assertEqual(1, len(self.creates()))
        self.assertEqual(1, len(self.appends()))

    def test_request_sync_runs_in_the_background_and_coalesces(self):
        s = self.session()
        self.say(s, "a")
        sy = self.sync()
        real = sy.sync_all
        threads = []
        started = threading.Event()
        go = threading.Event()

        def counting():
            threads.append(threading.current_thread())
            started.set()
            go.wait(5)
            return real()

        sy.sync_all = counting
        sy.request_sync()
        self.assertTrue(started.wait(5))
        sy.request_sync()
        sy.request_sync()
        sy.request_sync()
        go.set()
        self.assertTrue(sy.wait_idle(5))
        self.assertEqual(2, len(threads))  # the running pass + one more for the overlapping requests
        self.assertTrue(all(t is not threading.current_thread() for t in threads))
        self.assertEqual(0, self.st(s.id).written_seq)
        sy.request_sync()
        self.assertTrue(sy.wait_idle(5))
        self.assertEqual(3, len(threads))

    def test_request_sync_swallows_errors(self):
        sy = self.sync()

        def boom():
            raise RuntimeError(SECRET)

        sy.sync_all = boom
        err = io.StringIO()
        with redirect_stderr(err):
            sy.request_sync()
            self.assertTrue(sy.wait_idle(5))
        self.assertNotIn(SECRET, err.getvalue())


class DirtyQueryTest(Base):
    def test_dirty_session_conditions(self):
        plain = self.session(T0)
        self.say(plain, "a")
        empty = self.session(T0)
        deleted = self.session(T0)
        self.say(deleted, "a")
        self.chats.delete_local(deleted.id)
        failed = self.session(T0)
        self.say(failed, "a")
        self.dao.upsert(BackupState(failed.id, status="FAILED"))
        old = self.session(T0 - 10)
        self.say(old, "a")
        old_paged = self.session(T0 - 10)
        self.say(old_paged, "a", "b")
        self.dao.upsert(BackupState(old_paged.id, "a" * 32, DB, written_seq=0))
        synced = self.session(T0)
        self.say(synced, "a")
        self.dao.upsert(BackupState(synced.id, "b" * 32, DB, written_seq=0))
        elsewhere = self.session(T0 - 10)
        self.say(elsewhere, "a")
        self.dao.upsert(BackupState(elsewhere.id, "c" * 32, DB2, written_seq=0))
        elsewhere_empty = self.session(T0)
        self.dao.upsert(BackupState(elsewhere_empty.id, "d" * 32, DB2))
        no_db_recorded = self.session(T0)
        self.say(no_db_recorded, "a")
        self.dao.upsert(BackupState(no_db_recorded.id, "e" * 32, None, written_seq=0))

        self.assertEqual([plain.id, old_paged.id, elsewhere.id, no_db_recorded.id], self.dao.dirty_session_ids(T0, DB))
        self.assertEqual(4, self.dao.pending_count(T0, DB))
        # no current database: the other-database clause is off
        self.assertEqual([plain.id, old_paged.id], self.dao.dirty_session_ids(T0, ""))
        self.assertEqual([plain.id, old.id, old_paged.id, elsewhere.id, no_db_recorded.id], self.dao.dirty_session_ids(0, DB))
        self.assertEqual(1, self.dao.failed_count())
        self.dao.upsert(BackupState(deleted.id, status="FAILED"))
        self.assertEqual(1, self.dao.failed_count())  # a soft-deleted session is not counted
        self.assertEqual(2, self.dao.retry_failed())
        self.assertEqual(0, self.dao.failed_count())
        self.assertEqual("PENDING", self.dao.get(failed.id).status)

    def test_pending_and_failed_counts_on_the_sync(self):
        a, b = self.session(), self.session()
        self.say(a, "a")
        self.say(b, "b")
        sy = self.sync()
        self.assertEqual(2, sy.pending_count())
        self.assertEqual(0, sy.failed_count())
        self.database_id = None
        self.assertEqual(2, sy.pending_count())
        self.not_before = T0 + 1
        self.assertEqual(0, sy.pending_count())


class ConfigTest(unittest.TestCase):
    def test_backup_config_reads_settings_on_every_call(self):
        st = SettingsStore()
        c = backup_config(st)
        self.assertFalse(c.enabled())
        self.assertIsNone(c.databaseId())
        self.assertEqual(0, c.notBefore())
        self.assertTrue(c.pullEnabled())
        st.set_backup_enabled(True)
        st.set_backup_database_id(DB)
        st.set_backup_not_before(123)
        st.set_backup_pull_enabled(False)
        self.assertTrue(c.enabled())
        self.assertEqual(DB, c.databaseId())
        self.assertEqual(123, c.notBefore())
        self.assertFalse(c.pullEnabled())

    def test_default_pull_is_off_for_a_bare_config(self):
        c = BackupConfig(enabled=lambda: True, database_id=lambda: DB, not_before=lambda: 0)
        self.assertFalse(c.pullEnabled())


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        st = SettingsStore()
        self.assertFalse(st.backup_enabled())
        self.assertIsNone(st.backup_database_id())
        self.assertEqual(0, st.backup_not_before())
        self.assertTrue(st.backup_pull_enabled())
        self.assertIsNone(st.backup_last_checked_at())

    def test_round_trip_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tmp + "/s.json"
            st = SettingsStore(path)
            st.set_backup_enabled(True)
            st.set_backup_database_id(DB)
            st.set_backup_not_before(1234)
            st.set_backup_pull_enabled(False)
            st.set_backup_last_checked_at(5678)
            st2 = SettingsStore(path)
            self.assertTrue(st2.backup_enabled())
            self.assertEqual(DB, st2.backup_database_id())
            self.assertEqual(1234, st2.backup_not_before())
            self.assertFalse(st2.backup_pull_enabled())
            self.assertEqual(5678, st2.backup_last_checked_at())
            st2.set_backup_database_id(None)
            st2.set_backup_last_checked_at(None)
            self.assertIsNone(st2.backup_database_id())
            self.assertIsNone(st2.backup_last_checked_at())

    def test_wrong_types_fall_back(self):
        st = SettingsStore()
        bad = {"backup.enabled": "yes", "backup.databaseId": 5, "backup.notBefore": "1", "backup.pullEnabled": 0,
               "backup.lastCheckedAt": True}
        st.set_many(bad)
        self.assertFalse(st.backup_enabled())
        self.assertIsNone(st.backup_database_id())
        self.assertEqual(0, st.backup_not_before())
        self.assertTrue(st.backup_pull_enabled())
        self.assertIsNone(st.backup_last_checked_at())
        st.set_many({"backup.notBefore": True, "backup.lastCheckedAt": 1.5})
        self.assertEqual(0, st.backup_not_before())
        self.assertIsNone(st.backup_last_checked_at())

    def test_clamped(self):
        st = SettingsStore()
        st.set_backup_not_before(-5)
        self.assertEqual(0, st.backup_not_before())
        st.set_many({"backup.notBefore": -9, "backup.lastCheckedAt": -1})
        self.assertEqual(0, st.backup_not_before())
        self.assertIsNone(st.backup_last_checked_at())
        st.set_backup_enabled(1)
        self.assertTrue(st.backup_enabled())
        self.assertIs(True, st.get("backup.enabled"))


if __name__ == "__main__":
    unittest.main()
