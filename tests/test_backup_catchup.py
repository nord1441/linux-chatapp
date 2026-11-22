"""BackupCatchUp: one pull cycle against the backup database (port of Android's BackupCatchUpTest + the brief's cases)."""

import dataclasses
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone

from characterchat.character import Character, CharacterRepository
from characterchat.chat.attachments import AttachmentFiles
from characterchat.chat.repository import ChatRepository
from characterchat.data.db import BackupStateDao, Database
from characterchat.memory.backup import transcript as tr
from characterchat.memory.backup.catchup import BackupCatchUp, PullConfig, PullStatus
from characterchat.memory.backup.sync import BackupConfig, BackupSync, CatchUpOutcome
from characterchat.memory.backup.writer import BackupError, BackupListPage, BackupSessionSummary, PERMANENT, TRANSIENT
from characterchat.memory.recorder import DONE, RETRY

DB = "0123456789abcdef0123456789abcdef"
T0 = int(datetime(2026, 3, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)  # the clock, epoch millis
T0_S = T0 // 1000
DAY_S = 86_400
SECRET = "secret_NotionText_0123456789"


def transient(msg="Notionとの通信に失敗しました"):
    return BackupError(TRANSIENT, msg)


def permanent(msg="Notionの操作を実行できませんでした"):
    return BackupError(PERMANENT, msg)


def at(i):
    return 1_000 + i


def line(i, text=None, emotion=None):
    return tr.Line(i, "user" if i % 2 == 0 else "assistant", f"m{i}" if text is None else text, emotion, at(i), None)


def lines(n):
    return [line(i) for i in range(n)]


class FakeBackupWriter:
    """Serves `rows` in pages of page_size (cursor = start index) and the page bodies in `pages`; counts every call."""

    def __init__(self):
        self.rows = []
        self.pages = {}
        self.page_size = 100
        self.list_calls = 0
        self.reads = []
        self.writes = []
        self.listing = None  # optional override: callable(cursor) -> BackupListPage (may raise)
        self.read_error = None  # optional: exception (or callable(page_id) -> exception|None) raised by read_page

    def list_sessions(self, database_id, cursor):
        self.list_calls += 1
        if self.listing is not None:
            return self.listing(cursor)
        start = 0 if cursor is None else int(cursor)
        items = self.rows[start:start + self.page_size]
        nxt = str(start + self.page_size) if start + self.page_size < len(self.rows) else None
        return BackupListPage(list(items), nxt)

    def read_page(self, database_id, page_id):
        self.reads.append(page_id)
        err = self.read_error(page_id) if callable(self.read_error) else self.read_error
        if err is not None:
            raise err
        return self.pages[page_id]

    def create_session_page(self, *a, **kw):
        self.writes.append(("create", a))
        return "%032x" % (900 + len(self.writes))

    def append_transcript(self, *a, **kw):
        self.writes.append(("append", a))

    def ensure_database_properties(self, database_id):
        raise AssertionError("unused")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database()
        self.chats = ChatRepository(self.db, AttachmentFiles(self.tmp.name))
        self.characters = CharacterRepository(self.db)
        self.dao = BackupStateDao(self.db)
        self.writer = FakeBackupWriter()
        self.busy = set()
        self.pull_config = PullConfig()
        self._pages = 0

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def catch_up(self, writer=None, busy=None):
        return BackupCatchUp(writer or self.writer, self.chats, self.characters, self.dao, None, self.pull_config,
                             busy or (lambda: set(self.busy)), clock_ms=lambda: T0)

    def _sync(self, cu):
        config = BackupConfig(enabled=lambda: True, database_id=lambda: DB, not_before=lambda: 0, pull_enabled=lambda: True)
        return BackupSync(self.writer, self.chats, self.dao, config, catch_up=cu, clock_ms=lambda: T0,
                          character_name=lambda _c: "Miku")

    def character(self, name):
        return self.characters.save(Character(0, name))

    def new_page_id(self):
        self._pages += 1
        return "%032x" % self._pages

    def publish(self, sync_id, ls, page_id=None, updated=T0_S, character="Miku", body=None, title="題", count=None):
        """Puts ls on a fake Notion page and lists it (updated in epoch seconds); returns the row."""
        page_id = page_id or self.new_page_id()
        self.writer.pages[page_id] = body if body is not None else tr.header(sync_id) + "\n" + tr.encode(ls)
        self.writer.rows = [r for r in self.writer.rows if r.page_id != page_id]
        row = BackupSessionSummary(page_id, sync_id, title, character, len(ls) if count is None else count,
                                   updated * 1000, T0)
        self.writer.rows.append(row)
        return row

    def local(self, sync_id, page_id, n, known_updated=100, character_id=1):
        """A local session that came from page_id with its first n lines, as a synced device holds it."""
        s = self.chats.import_synced(sync_id, character_id, "題", T0, lines(n), page_id, DB)
        self.dao.upsert(dataclasses.replace(self.dao.get(s.id), known_updated=known_updated, known_count=n))
        return s

    def texts(self, sid):
        return [m.text for m in sorted(self.chats.messages(sid), key=lambda m: m.seq)]

    def by_sync_id(self, sync_id, live=True):
        r = self.db.one("SELECT id FROM sessions WHERE syncId = ?" + (" AND deletedLocally = 0" if live else ""), (sync_id,))
        return None if r is None else self.chats.get(r["id"])

    def session_count(self):
        return self.db.scalar("SELECT COUNT(*) FROM sessions")

    def touch(self, sid, ms):
        self.db.execute("UPDATE sessions SET lastActivityAt = ? WHERE id = ?", (ms, sid))


class PullTest(Base):
    def test_pull_appends_the_missing_messages_and_never_writes_them_back(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(5), p, updated=200)
        out = self.catch_up().run(DB)
        self.assertEqual(["m0", "m1", "m2", "m3", "m4"], self.texts(s.id))
        self.assertIn(s.id, out.confirmed)
        self.assertFalse(out.transient_failure)
        self.assertEqual([], self.writer.writes)
        self.assertEqual([], self.dao.dirty_session_ids(0, DB))
        st = self.dao.get(s.id)
        self.assertEqual(200, st.known_updated)
        self.assertEqual(4, st.written_seq)
        self.assertEqual(5, st.known_count)

    def test_an_inflated_count_is_read_once_not_every_cycle(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(3), p, updated=100, count=99)  # the count column says more than the page holds
        cu = self.catch_up()
        self.assertIn(s.id, cu.run(DB).confirmed)
        self.assertEqual(1, len(self.writer.reads))
        for _ in range(3):
            self.assertIn(s.id, cu.run(DB).confirmed)
        self.assertEqual(1, len(self.writer.reads))
        # it is read again when the page really changes
        self.writer.rows[0] = dataclasses.replace(self.writer.rows[0], message_count=100)
        cu.run(DB)
        self.assertEqual(2, len(self.writer.reads))

    def test_the_read_budget_goes_to_the_most_recently_active_conversations_first(self):
        self.pull_config = PullConfig(max_reads=1)
        po, pr = self.new_page_id(), self.new_page_id()
        old = self.local("old", po, 3)
        recent = self.local("recent", pr, 3)
        self.touch(old.id, 1_000)
        self.touch(recent.id, 9_000)
        self.publish("old", lines(5), po, updated=200)
        self.publish("recent", lines(5), pr, updated=200)
        self.catch_up().run(DB)
        self.assertEqual(5, len(self.chats.messages(recent.id)))
        self.assertEqual(3, len(self.chats.messages(old.id)))

    def test_a_writer_that_wrote_second_on_a_dead_chain_is_found_out_by_the_verifying_read(self):
        # this device (B) has seq 0..11; the page holds A's 0..10, and B's later line 11 (chained to B's 10) is dropped
        p = self.new_page_id()
        b = self.local("s1", p, 12, known_updated=0)  # 0 = "written, not verified"
        a = [line(10, text="A-10") if i == 10 else line(i) for i in range(11)]
        chained = [dataclasses.replace(l, prev_hash="" if i == 0 else tr.chain_hash(a[i - 1])) for i, l in enumerate(a)]
        b11 = dataclasses.replace(line(11), prev_hash=tr.chain_hash(line(10)))
        self.publish("s1", [], p, updated=300, count=12,
                     body=tr.header("s1") + "\n" + tr.encode(chained) + "\n" + tr.encode([b11]))
        out = self.catch_up().run(DB)
        self.assertIn(b.id, out.confirmed)
        self.assertEqual([f"m{i}" for i in range(10)] + ["A-10"], self.texts(b.id))  # follows the page
        branch = self.chats.get(b.id + 1)
        self.assertEqual(b.id, branch.branched_from_session_id)
        self.assertEqual([f"m{i}" for i in range(12)], self.texts(branch.id))  # nothing of B's is lost

    def test_same_count_but_different_content_branches_and_follows_the_page(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(2) + [line(2, text="OTHER DEVICE")], p, updated=200)
        out = self.catch_up().run(DB)
        self.assertIn(s.id, out.confirmed)
        self.assertEqual(["m0", "m1", "OTHER DEVICE"], self.texts(s.id))
        branch = self.chats.get(s.id + 1)
        self.assertEqual(s.id, branch.branched_from_session_id)
        self.assertNotEqual("s1", branch.sync_id)
        self.assertEqual(["m0", "m1", "m2"], self.texts(branch.id))
        self.assertIsNone(self.dao.get(branch.id))  # written to a NEW page by the next sync
        self.assertIn(branch.id, self.dao.dirty_session_ids(0, DB))
        self.assertNotIn(s.id, self.dao.dirty_session_ids(0, DB))
        self.assertEqual(200, self.dao.get(s.id).known_updated)
        self.assertEqual([], self.writer.writes)

    def test_unchanged_page_is_not_read_even_when_local_is_ahead(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(3), p, updated=100)
        out = self.catch_up().run(DB)
        self.assertEqual(0, len(self.writer.reads))
        self.assertIn(s.id, out.confirmed)
        self.chats.append(s.id, "user", "ahead", None, T0)  # local is ahead of the page
        self.assertIn(s.id, self.catch_up().run(DB).confirmed)
        self.assertEqual(0, len(self.writer.reads))

    def test_rejected_page_imports_nothing_is_not_confirmed_and_is_not_read_again_until_it_changes(self):
        huge = '{"seq":0,"p":0,"n":1,"role":"user","text":"%s","emotion":null,"at":1000,"llm":null}' % ("x" * 200_001)
        bad = {
            "corrupt role": lambda sid: (tr.header(sid) + "\n" + tr.encode(lines(5))).replace('"role":"user"', '"role":"system"'),
            "gap": lambda sid: tr.header(sid) + "\n" + tr.encode([line(0), line(1), line(3)]),
            "other identity": lambda sid: tr.header("someone-else") + "\n" + tr.encode(lines(5)),
            "not json": lambda sid: tr.header(sid) + "\n```txt\n{nope\n```",
            "too large": lambda sid: tr.header(sid) + "\n```txt\n" + huge + "\n```",
        }
        updated = 200
        for name, body_of in bad.items():
            with self.subTest(name):
                p = self.new_page_id()
                sid = f"s1-{name}"
                s = self.local(sid, p, 3)
                self.publish(sid, lines(5), p, updated=updated, body=body_of(sid))
                reads = len(self.writer.reads)
                cu = self.catch_up()
                out = cu.run(DB)
                self.assertEqual(["m0", "m1", "m2"], self.texts(s.id))
                self.assertNotIn(s.id, out.confirmed)
                self.assertEqual(reads + 1, len(self.writer.reads))
                self.assertEqual(updated, self.dao.get(s.id).rejected_updated)
                cu.run(DB)
                self.assertEqual(reads + 1, len(self.writer.reads), "must not be read again at the same version")
                # the page changes (now valid): it is read again and caught up
                self.publish(sid, lines(5), p, updated=updated + 1)
                self.assertIn(s.id, cu.run(DB).confirmed)
                self.assertEqual(5, len(self.texts(s.id)))
                updated += 10

    def test_a_rejected_page_keeps_its_conversation_from_being_written(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.chats.append(s.id, "user", "local only", None, T0)  # something to write
        self.publish("s1", [], p, updated=200, body=tr.header("s1") + "\n```txt\n{nope\n```", count=5)
        sync = self._sync(self.catch_up())
        self.assertEqual(DONE, sync.sync_all())
        self.assertEqual([], self.writer.writes)

    def test_busy_session_is_left_alone_until_its_reply_is_done(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(5), p, updated=200)
        self.busy.add(s.id)
        cu = self.catch_up()
        out = cu.run(DB)
        self.assertNotIn(s.id, out.confirmed)
        self.assertEqual(3, len(self.chats.messages(s.id)))
        self.assertEqual(0, len(self.writer.reads))
        self.busy.clear()
        self.assertIn(s.id, cu.run(DB).confirmed)
        self.assertEqual(5, len(self.chats.messages(s.id)))

    def test_a_local_change_racing_the_pull_is_not_recorded_and_the_next_cycle_catches_up(self):
        """A message added locally between planning and append_pulled makes the repository refuse (ValueError). That is
        a race, not a bad page: nothing is recorded, the cycle goes on, and the next cycle re-plans (here: diverges)."""
        p, q = self.new_page_id(), self.new_page_id()
        s = self.local("s1", p, 3)
        s2 = self.local("s2", q, 3)
        self.touch(s.id, 9_000)
        self.publish("s1", lines(5), p, updated=200)
        self.publish("s2", lines(5), q, updated=200)
        calls = []

        def busy():
            calls.append(1)
            if len(calls) == 2:  # the re-check just before s1's append: a local message lands now
                self.chats.append(s.id, "user", "raced", None, T0)
            return set()

        cu = self.catch_up(busy=busy)
        err = io.StringIO()
        with redirect_stderr(err):
            out = cu.run(DB)
        self.assertNotIn(s.id, out.confirmed)
        self.assertFalse(out.transient_failure)
        self.assertEqual(["m0", "m1", "m2", "raced"], self.texts(s.id))
        self.assertEqual(-1, self.dao.get(s.id).rejected_updated)  # not a refused page version
        self.assertIn(s2.id, out.confirmed)  # the cycle went on
        self.assertEqual(5, len(self.chats.messages(s2.id)))
        self.assertNotIn("raced", err.getvalue())
        # the next cycle re-plans: the page wins from seq 3 on, the local message survives in the branch
        out = cu.run(DB)
        self.assertIn(s.id, out.confirmed)
        self.assertEqual(["m0", "m1", "m2", "m3", "m4"], self.texts(s.id))
        branch = self.chats.get(s.id + 2)
        self.assertEqual(s.id, branch.branched_from_session_id)
        self.assertEqual(["m0", "m1", "m2", "raced"], self.texts(branch.id))
        self.assertEqual(200, self.dao.get(s.id).known_updated)

    def test_a_repository_refusal_of_a_diverge_is_not_recorded(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(2) + [line(2, text="OTHER")], p, updated=200)
        real = self.chats.diverge_to_branch
        self.chats.diverge_to_branch = lambda *a: (_ for _ in ()).throw(ValueError("session changed"))
        cu = self.catch_up()
        with redirect_stderr(io.StringIO()):
            self.assertNotIn(s.id, cu.run(DB).confirmed)
        self.assertEqual(-1, self.dao.get(s.id).rejected_updated)
        self.chats.diverge_to_branch = real
        self.assertIn(s.id, cu.run(DB).confirmed)
        self.assertEqual(["m0", "m1", "OTHER"], self.texts(s.id))

    def test_read_failure_leaves_that_session_unconfirmed_and_flags_transient(self):
        p, other = self.new_page_id(), self.new_page_id()
        s = self.local("s1", p, 3)
        s2 = self.local("s2", other, 3)
        self.publish("s1", lines(5), p)
        self.publish("s2", lines(3), other, updated=100)
        self.writer.read_error = transient()
        out = self.catch_up().run(DB)
        self.assertTrue(out.transient_failure)
        self.assertNotIn(s.id, out.confirmed)
        self.assertIn(s2.id, out.confirmed)  # unchanged page: no read needed
        self.assertEqual(-1, self.dao.get(s.id).rejected_updated)  # transient: read again next cycle

    def test_a_permanent_read_failure_is_not_read_again_at_the_same_version(self):
        p, q = self.new_page_id(), self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(5), p, updated=200)
        self.character("Miku")
        self.publish("fresh", lines(2), q, updated=T0_S)
        self.writer.read_error = permanent("no body")
        cu = self.catch_up()
        out = cu.run(DB)
        self.assertNotIn(s.id, out.confirmed)
        self.assertEqual(2, len(self.writer.reads))  # the owned page and the import candidate, once each
        cu.run(DB)
        cu.run(DB)
        self.assertEqual(2, len(self.writer.reads))

    def test_truncated_listing_still_lets_unseen_sessions_write(self):
        self.writer.page_size = 1
        self.pull_config = PullConfig(max_list_pages=1)
        seen, unseen = self.new_page_id(), self.new_page_id()
        a = self.local("a", seen, 3)
        b = self.local("b", unseen, 3)
        self.publish("a", lines(3), seen, updated=100)
        self.publish("b", lines(3), unseen, updated=100)
        out = self.catch_up().run(DB)
        self.assertIn(a.id, out.confirmed)
        self.assertIn(b.id, out.confirmed)  # not pullable this cycle, but not locked out of writing either
        self.assertEqual(3, len(self.chats.messages(b.id)))

    def test_pages_in_another_database_are_not_matched(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.dao.upsert(dataclasses.replace(self.dao.get(s.id), database_id="f" * 32))
        self.publish("s1", lines(5), p, updated=200)
        out = self.catch_up().run(DB)
        self.assertEqual(3, len(self.chats.messages(s.id)))
        self.assertEqual(0, len(self.writer.reads))
        self.assertNotIn(s.id, out.confirmed)


class ImportFailureTest(Base):
    def test_on_checked_is_called_only_after_a_successful_cycle(self):
        seen = []
        cu = BackupCatchUp(self.writer, self.chats, self.characters, self.dao, clock_ms=lambda: T0,
                           on_checked=seen.append)
        cu.run(DB)
        self.assertEqual([T0], seen)
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(transient())
        cu.run(DB)
        self.assertEqual([T0], seen)

    def test_an_unexpected_import_error_fails_closed_and_shows_failed(self):
        """Like Android (the exception leaves run() and BackupSync fails closed): (set(), True), status failed."""
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(3), p, updated=100)
        cu = self.catch_up()
        cu.run(DB)
        self.assertEqual(PullStatus(T0, 0, False), cu.status())

        def boom():
            raise OSError(SECRET)

        self.characters.all = boom
        err = io.StringIO()
        with redirect_stderr(err):
            out = cu.run(DB)
        self.assertEqual(CatchUpOutcome(set(), True), out)
        self.assertEqual(PullStatus(T0, 0, True), cu.status())  # the last successful check stays
        self.assertNotIn(SECRET, err.getvalue())
        self.assertIn("OSError", err.getvalue())


class ListFailureTest(Base):
    def test_transient_list_failure_confirms_nothing_and_asks_for_a_retry(self):
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(5), p)
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(transient("429"))
        cu = self.catch_up()
        out = cu.run(DB)
        self.assertEqual(CatchUpOutcome(set(), True), out)
        self.assertIsNone(cu.status().last_checked_at_ms)
        self.assertTrue(cu.status().failed)
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(permanent("no"))
        out = cu.run(DB)
        self.assertFalse(out.transient_failure)
        self.assertIsNone(out.confirmed)  # permanent: no gate, the backup goes on
        self.assertEqual(3, len(self.chats.messages(s.id)))

    def test_a_permanent_list_failure_does_not_gate_writes_and_is_shown_as_failed(self):
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(permanent("cannot parse"))
        cu = self.catch_up()
        out = cu.run(DB)
        self.assertIsNone(out.confirmed)
        self.assertFalse(out.transient_failure)
        self.assertTrue(cu.status().failed)
        self.writer.listing = lambda cursor: BackupListPage([], None)
        cu.run(DB)
        self.assertFalse(cu.status().failed)
        self.assertEqual(T0, cu.status().last_checked_at_ms)
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(transient("429"))
        cu.run(DB)
        self.assertTrue(cu.status().failed)
        self.assertEqual(T0, cu.status().last_checked_at_ms)  # the last successful check stays

    def test_an_unexpected_list_error_fails_closed(self):
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(OSError(SECRET))
        cu = self.catch_up()
        err = io.StringIO()
        with redirect_stderr(err):
            out = cu.run(DB)
        self.assertEqual(CatchUpOutcome(set(), True), out)
        self.assertNotIn(SECRET, err.getvalue())

    def test_a_transient_listing_makes_the_sync_write_nothing_and_retry(self):
        """Review Focus 3: a rate-limited listing writes nothing that cycle and asks for a RETRY."""
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.chats.append(s.id, "user", "new here", None, T0)
        fresh = self.chats.start_session(1, T0)
        self.chats.append(fresh.id, "user", "no page yet", None, T0)
        self.writer.listing = lambda cursor: (_ for _ in ()).throw(transient("429"))
        sync = self._sync(self.catch_up())
        self.assertEqual(RETRY, sync.sync_all())
        self.assertEqual([], [w for w in self.writer.writes if w[0] == "append" and w[1][1] == p])
        self.assertEqual(3, self.dao.get(s.id).written_seq + 1)


class BudgetTest(Base):
    def test_call_budget_is_never_exceeded(self):
        self.writer.page_size = 1
        self.pull_config = PullConfig(max_calls=20, max_list_pages=2, max_reads=100)
        for i in range(12):
            p = self.new_page_id()
            self.local(f"s{i}", p, 3)
            self.publish(f"s{i}", lines(5), p, updated=200)
        cu = self.catch_up()
        cu.run(DB)
        calls = self.writer.list_calls + 2 * len(self.writer.reads)
        self.assertLessEqual(calls, 20)
        self.assertEqual(2, self.writer.list_calls)

    def test_call_budget_covers_imports_and_the_default_limits(self):
        self.character("Miku")
        for i in range(30):
            p = self.new_page_id()
            self.local(f"s{i}", p, 3)
            self.publish(f"s{i}", lines(5), p, updated=200)
        for i in range(10):
            self.publish(f"new{i}", lines(2), updated=T0_S - i)
        self.catch_up().run(DB)
        self.assertLessEqual(self.writer.list_calls + 2 * len(self.writer.reads), 20)
        self.assertLessEqual(len(self.writer.reads), 5)

    def test_list_pages_are_capped(self):
        self.writer.page_size = 1
        for i in range(10):
            self.publish(f"x{i}", lines(1), character="Nobody")
        self.catch_up().run(DB)
        self.assertEqual(5, self.writer.list_calls)

    def test_defaults(self):
        c = PullConfig()
        self.assertEqual((20, 5, 5, 30, 5), (c.max_calls, c.max_list_pages, c.max_reads, c.import_window_days, c.max_imports))
        self.assertEqual(PullStatus(None, 0, False), self.catch_up().status())


class ImportTest(Base):
    def test_new_conversation_is_imported_under_its_own_sync_id_and_not_written_back(self):
        miku = self.character("Miku")
        row = self.publish("new-1", [line(0), line(1, emotion="JOY"), line(2, emotion="<script>")], updated=T0_S)
        cu = self.catch_up()
        out = cu.run(DB)
        s = self.by_sync_id("new-1")
        self.assertEqual(miku, s.character_id)
        self.assertIsNone(s.restored_from_sync_id)
        self.assertEqual(["m0", "m1", "m2"], self.texts(s.id))
        self.assertEqual([None, "joy", None], [m.emotion for m in sorted(self.chats.messages(s.id), key=lambda m: m.seq)])
        self.assertEqual([], [a for m in self.chats.messages(s.id) for a in m.attachments])
        st = self.dao.get(s.id)
        self.assertEqual(row.page_id, st.page_id)
        self.assertEqual(DB, st.database_id)
        self.assertEqual(2, st.written_seq)
        self.assertEqual(T0_S, st.known_updated)
        self.assertEqual(3, st.known_count)
        self.assertEqual([], self.dao.dirty_session_ids(0, DB))
        self.assertEqual([], self.writer.writes)
        self.assertFalse(out.transient_failure)
        # the next cycle finds it already here: not read again
        reads = len(self.writer.reads)
        cu.run(DB)
        self.assertEqual(reads, len(self.writer.reads))
        self.assertEqual(0, cu.status().importable_count)
        # and a sync after it writes nothing back to Notion
        self.assertEqual(DONE, self._sync(cu).sync_all())
        self.assertEqual([], self.writer.writes)

    def test_not_auto_importable_are_counted_for_manual_restore(self):
        self.character("Miku")
        self.character("Dup")
        self.character("Dup")
        self.publish("old", lines(2), updated=T0_S - 31 * DAY_S)
        self.publish("nochar", lines(2), character="Nobody")
        self.publish("twochars", lines(2), character="Dup")
        self.publish("ok", lines(2))
        self.writer.rows.append(BackupSessionSummary(self.new_page_id(), "", "題", "Miku", 2, 200_000, T0))  # blank
        self.writer.rows.append(BackupSessionSummary(self.new_page_id(), "   ", "題", "Miku", 2, 200_000, T0))
        cu = self.catch_up()
        cu.run(DB)
        self.assertIsNotNone(self.by_sync_id("ok"))
        for sid in ("old", "nochar", "twochars", "", "   "):
            self.assertFalse(self.chats.has_sync_id(sid), sid)
        self.assertEqual(3, cu.status().importable_count)
        self.assertEqual(T0, cu.status().last_checked_at_ms)
        self.assertFalse(cu.status().failed)
        self.assertEqual(1, len(self.writer.reads))  # only "ok" was read

    def test_character_names_match_after_trimming(self):
        miku = self.character(" Miku ")
        self.publish("c1", lines(2), character="Miku  ")
        self.catch_up().run(DB)
        self.assertEqual(miku, self.by_sync_id("c1").character_id)

    def test_duplicate_sync_id_rows_the_longer_page_wins(self):
        self.character("Miku")
        self.publish("dup", lines(2), "a" * 32, updated=T0_S)
        big = self.publish("dup", lines(4), "b" * 32, updated=T0_S - 50)
        self.catch_up().run(DB)
        s = self.by_sync_id("dup")
        self.assertEqual(4, len(self.chats.messages(s.id)))
        self.assertEqual(big.page_id, self.dao.get(s.id).page_id)
        self.assertEqual(1, self.session_count())

    def test_duplicate_sync_id_rows_with_the_same_count_the_newer_page_wins(self):
        self.character("Miku")
        self.publish("dup", lines(3), "a" * 32, updated=T0_S - 50)
        newer = self.publish("dup", lines(3), "b" * 32, updated=T0_S)
        self.publish("dup", lines(3), "c" * 32, updated=T0_S - 10)
        self.catch_up().run(DB)
        s = self.by_sync_id("dup")
        self.assertEqual(newer.page_id, self.dao.get(s.id).page_id)
        self.assertEqual(["b" * 32], self.writer.reads)
        self.assertEqual(1, self.session_count())

    def test_an_existing_conversation_reads_only_its_own_page(self):
        self.character("Miku")
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.publish("s1", lines(3), p, updated=100)
        self.publish("s1", lines(9), updated=T0_S)  # a leftover page of the same conversation
        self.catch_up().run(DB)
        self.assertEqual([], self.writer.reads)
        self.assertEqual(3, len(self.chats.messages(s.id)))
        self.assertEqual(1, self.session_count())

    def test_deleted_conversation_never_comes_back(self):
        """Review Focus 1."""
        p = self.new_page_id()
        s = self.local("s1", p, 3)
        self.character("Miku")
        self.chats.delete_local(s.id)
        self.publish("s1", lines(5), p, updated=300)
        self.publish("s1", lines(5), updated=300)  # a second page of the same conversation
        cu = self.catch_up()
        for _ in range(3):
            self.assertNotIn(s.id, cu.run(DB).confirmed)
        self.assertIsNone(self.by_sync_id("s1"))
        self.assertIsNotNone(self.by_sync_id("s1", live=False))
        self.assertEqual(1, self.session_count())
        self.assertEqual(0, len(self.writer.reads))
        self.assertEqual(0, cu.status().importable_count)

    def test_a_deleted_restored_copy_keeps_its_source_from_coming_back(self):
        self.character("Miku")
        s = self.chats.start_session(1, T0)
        self.db.execute("UPDATE sessions SET restoredFromSyncId = 'orig' WHERE id = ?", (s.id,))
        self.chats.delete_local(s.id)
        self.publish("orig", lines(3))
        self.catch_up().run(DB)
        self.assertEqual(1, self.session_count())
        self.assertEqual([], self.writer.reads)

    def test_old_conversations_are_not_imported_but_recent_ones_are(self):
        self.character("Miku")
        self.publish("edge", lines(2), updated=T0_S - 30 * DAY_S)
        self.publish("old", lines(2), updated=T0_S - 30 * DAY_S - 1)
        cu = self.catch_up()
        cu.run(DB)
        self.assertTrue(self.chats.has_sync_id("edge"))
        self.assertFalse(self.chats.has_sync_id("old"))
        self.assertEqual(1, cu.status().importable_count)

    def test_auto_import_is_limited_per_cycle_and_the_rest_follows(self):
        self.character("Miku")
        for i in range(1, 7):
            self.publish(f"c{i}", lines(2), updated=T0_S - i)
        cu = self.catch_up()
        cu.run(DB)
        self.assertEqual(5, sum(self.chats.has_sync_id(f"c{i}") for i in range(1, 7)))
        self.assertFalse(self.chats.has_sync_id("c6"))  # the newest go first
        cu.run(DB)
        self.assertEqual(6, sum(self.chats.has_sync_id(f"c{i}") for i in range(1, 7)))
        self.assertEqual(0, cu.status().importable_count)  # waiting for the next cycle is not "manual"

    def test_max_imports_caps_the_imports_even_with_reads_left(self):
        self.character("Miku")
        self.pull_config = PullConfig(max_calls=100, max_reads=100, max_imports=2)
        for i in range(1, 5):
            self.publish(f"c{i}", lines(2), updated=T0_S - i)
        cu = self.catch_up()
        cu.run(DB)
        self.assertEqual(2, sum(self.chats.has_sync_id(f"c{i}") for i in range(1, 5)))
        self.assertEqual(2, len(self.writer.reads))
        self.assertEqual(0, cu.status().importable_count)

    def test_a_rejected_import_is_not_read_again_until_the_page_changes(self):
        self.character("Miku")
        row = self.publish("n1", [], body=tr.header("n1") + "\n" + tr.encode([line(0), line(2)]), count=2)
        cu = self.catch_up()
        cu.run(DB)
        cu.run(DB)
        self.assertEqual(1, len(self.writer.reads))
        self.assertFalse(self.chats.has_sync_id("n1"))
        self.publish("n1", lines(2), row.page_id, updated=T0_S + 1)
        cu.run(DB)
        self.assertEqual(2, len(self.writer.reads))
        self.assertTrue(self.chats.has_sync_id("n1"))

    def test_an_import_whose_page_names_another_conversation_is_refused(self):
        self.character("Miku")
        self.publish("n1", lines(2), body=tr.header("someone-else") + "\n" + tr.encode(lines(2)))
        self.catch_up().run(DB)
        self.assertFalse(self.chats.has_sync_id("n1"))
        self.assertFalse(self.chats.has_sync_id("someone-else"))
        self.assertEqual(0, self.session_count())

    def test_an_import_refused_by_the_repository_imports_nothing(self):
        self.character("Miku")
        self.publish("n1", lines(2))
        self.publish("n2", lines(2), updated=T0_S - 1)
        real = self.chats.import_synced

        def refuse(sync_id, *a):
            if sync_id == "n1":
                raise ValueError("bad")
            return real(sync_id, *a)

        self.chats.import_synced = refuse
        cu = self.catch_up()
        cu.run(DB)
        self.assertFalse(self.chats.has_sync_id("n1"))
        self.assertTrue(self.chats.has_sync_id("n2"))
        cu.run(DB)
        self.assertEqual(2, len(self.writer.reads))  # not read again at the same version

    def test_an_import_racing_with_a_manual_restore_of_the_same_conversation_creates_it_once(self):
        first = self.chats.import_synced("same", 1, "t", T0, [line(0)], self.new_page_id(), DB)
        second = self.chats.import_synced("same", 1, "t", T0, [line(0)], self.new_page_id(), DB)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(1, self.session_count())

    def test_titles_are_trimmed_cut_and_defaulted(self):
        self.character("Miku")
        self.publish("long", lines(1), title="  " + "あ" * 150 + "  ")
        self.publish("blank", lines(1), title="   ", updated=T0_S - 1)
        self.publish("emoji", lines(1), title="😀" * 120, updated=T0_S - 2)
        self.catch_up().run(DB)
        self.assertEqual("あ" * 100, self.by_sync_id("long").title)
        self.assertEqual("Mikuの会話", self.by_sync_id("blank").title)
        self.assertEqual("😀" * 100, self.by_sync_id("emoji").title)

    def test_notion_content_never_reaches_the_log(self):
        self.character("Miku")
        p = self.new_page_id()
        self.local("s1", p, 3)
        self.publish("s1", [], p, updated=200, count=5, body=tr.header("s1") + "\n```txt\n{" + SECRET + "\n```")
        self.publish("n1", [line(0, text=SECRET)], title=SECRET)
        self.publish("n2", lines(1), updated=T0_S - 1)
        self.writer.read_error = lambda pid: permanent(SECRET) if pid == self.writer.rows[-1].page_id else None
        err = io.StringIO()
        with redirect_stderr(err):
            self.catch_up().run(DB)
        self.assertNotIn(SECRET, err.getvalue())


if __name__ == "__main__":
    unittest.main()
