"""BackupRestorer (the manual restore, joining the same conversation) and the AppContainer wiring of the backup stack.

Port of Android's BackupRestorerTest plus the wiring cases of the Task 10 brief (AppContainerTest of commit 9b6f638).
"""

import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone

from characterchat import util
from characterchat.character import Character, CharacterRepository
from characterchat.chat.attachments import AttachmentFiles
from characterchat.chat.controller import ChatController
from characterchat.chat.repository import ChatRepository
from characterchat.container import AppContainer
from characterchat.data.db import BackupStateDao, Database
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, TextDelta
from characterchat.mcp.servers import McpServer, NONE
from characterchat.mcp.tool_host import ToolResult
from characterchat.memory import ids
from characterchat.memory.access import NotionAccess
from characterchat.memory.backup import transcript as tr
from characterchat.memory.backup.restorer import (AlreadyImported, BackupRestorer, CharacterRequired, Failed, Imported,
                                                  Rejected, RestoreCandidate)
from characterchat.memory.backup.sync import BackupConfig, BackupSync
from characterchat.memory.backup.writer import BackupError, BackupListPage, BackupSessionSummary, PERMANENT, TRANSIENT
from characterchat.memory.recorder import DONE, RETRY
from tests.test_backup_catchup import FakeBackupWriter
from tests.test_backup_writer import DB as HUB_DB, MEM_DB as HUB_MEM_DB, FakeHub

DB = "0123456789abcdef0123456789abcdef"
T0 = int(datetime(2026, 3, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
LISTED_UPDATED_MS = int(datetime(2026, 2, 1, tzinfo=timezone.utc).timestamp() * 1000)
SECRET = "secret_NotionText_0123456789"


def line(seq, role, text, emotion=None, at=None, llm=None):
    return tr.Line(seq, role, text, emotion, 1_000 + seq if at is None else at, llm)


THREE = [line(0, "user", "こんにちは", at=1_000),
         line(1, "assistant", "やあ", emotion="joy", at=2_000, llm="ANTHROPIC:claude"),
         line(2, "user", "元気?", at=3_000)]


class RestorerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database()
        self.chats = ChatRepository(self.db, AttachmentFiles(self.tmp.name))
        self.characters = CharacterRepository(self.db)
        self.dao = BackupStateDao(self.db)
        self.writer = FakeBackupWriter()
        self.database_id = DB
        self.config = BackupConfig(enabled=lambda: True, database_id=lambda: self.database_id, not_before=lambda: 0)
        self.imported = 0
        self.lock = threading.Lock()
        self.restorer = self.make()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def make(self, writer=None):
        def on_imported():
            self.imported += 1
        return BackupRestorer(writer or self.writer, self.chats, self.characters, self.config, state_dao=self.dao,
                              lock=self.lock, on_imported=on_imported, clock_ms=lambda: T0)

    def character(self, name):
        return self.characters.save(Character(0, name))

    def page(self, sync_id="src-1", page_id="a" * 32, body=None, lines=THREE, title="元のタイトル", character="Miku"):
        """Puts a page into the fake Notion and returns its listing summary."""
        self.writer.pages[page_id] = body if body is not None else tr.header(sync_id) + "\n" + tr.encode(lines)
        return BackupSessionSummary(page_id, sync_id, title, character, len(lines), LISTED_UPDATED_MS, 0)

    def candidate(self, s):
        return RestoreCandidate(s, self.chats.has_sync_id(s.sync_id), [])

    def all_sessions(self):
        return [self.chats.get(r["id"]) for r in self.db.query("SELECT id FROM sessions ORDER BY id")]

    def messages(self, sid):
        return sorted(self.chats.messages(sid), key=lambda m: m.seq)

    def count(self, table):
        return self.db.scalar(f"SELECT COUNT(*) FROM {table}")


class Restore(RestorerBase):
    def test_creates_the_session_with_all_messages_in_order_under_the_source_sync_id(self):
        miku = self.character("Miku")
        r = self.restorer.restore(self.candidate(self.page()), miku)
        self.assertIsInstance(r, Imported)
        s = self.chats.get(r.session_id)
        self.assertEqual(miku, s.character_id)
        self.assertEqual("元のタイトル", s.title)
        self.assertEqual(T0, s.started_at)
        self.assertEqual(3_000, s.last_activity_at)  # the last message's time, not the restore time
        self.assertEqual("src-1", s.sync_id)  # the same conversation, not a copy
        self.assertIsNone(s.restored_from_sync_id)
        self.assertIsNone(s.notion_page_id)
        m = self.messages(r.session_id)
        self.assertEqual(["こんにちは", "やあ", "元気?"], [x.text for x in m])
        self.assertEqual([0, 1, 2], [x.seq for x in m])
        self.assertEqual(["user", "assistant", "user"], [x.role for x in m])
        self.assertEqual([1_000, 2_000, 3_000], [x.created_at for x in m])
        self.assertEqual("joy", m[1].emotion)
        self.assertEqual("ANTHROPIC:claude", m[1].llm_label)
        self.assertTrue(all(not x.attachments for x in m))
        self.assertEqual(1, self.imported)

    def test_unknown_emotion_tag_becomes_none(self):
        r = self.restorer.restore(self.candidate(self.page(lines=[line(0, "assistant", "x", emotion="<script>")])),
                                  self.character("Miku"))
        self.assertIsNone(self.messages(r.session_id)[0].emotion)

    def test_blank_title_falls_back_to_character_name_long_title_is_cut(self):
        miku = self.character("Miku")
        a = self.restorer.restore(self.candidate(self.page(sync_id="s-a", page_id="a" * 32, title="  ")), miku)
        self.assertEqual("Mikuの会話", self.chats.get(a.session_id).title)
        b = self.restorer.restore(self.candidate(self.page(sync_id="s-b", page_id="b" * 32, title="あ" * 150)), miku)
        self.assertEqual(100, len(self.chats.get(b.session_id).title))

    def test_records_the_source_page_and_a_second_restore_is_already_imported(self):
        miku = self.character("Miku")
        s = self.page()
        r = self.restorer.restore(self.candidate(s), miku)
        st = self.dao.get(r.session_id)
        self.assertEqual(s.page_id, st.page_id)
        self.assertEqual(DB, st.database_id)
        self.assertEqual(2, st.written_seq)  # everything on the page is already written: nothing goes back
        self.assertEqual(LISTED_UPDATED_MS // 1000, st.known_updated)
        self.assertEqual(3, st.known_count)
        # a stale candidate (already_imported = False) is still refused, nothing is added
        self.assertEqual(AlreadyImported(), self.restorer.restore(RestoreCandidate(s, False, [miku]), miku))
        self.assertEqual(1, len(self.all_sessions()))
        self.assertEqual(1, self.imported)
        self.assertTrue(self.candidate(s).already_imported)

    def test_of_a_deleted_conversation_or_an_old_restored_copy_is_already_imported(self):
        miku = self.character("Miku")
        gone = self.chats.start_session(miku, T0)
        self.chats.delete_local(gone.id)
        self.assertEqual(AlreadyImported(), self.restorer.restore(self.candidate(self.page(sync_id=gone.sync_id)), miku))
        # a copy made by an old restore (its own syncId, restoredFromSyncId = the page's) stays a separate conversation
        self.db.execute("INSERT INTO sessions (characterId, startedAt, lastActivityAt, title, syncId, restoredFromSyncId) "
                        "VALUES (?,?,?,?,?,?)", (miku, T0, T0, "copy", "own-copy", "src-1"), table="sessions")
        self.assertEqual(AlreadyImported(),
                         self.restorer.restore(self.candidate(self.page(sync_id="src-1", page_id="b" * 32)), miku))
        self.assertEqual(2, len(self.all_sessions()))
        self.assertEqual([], self.dao.page_owners())

    def test_same_sync_id_on_this_device_is_already_imported(self):
        own = self.chats.start_session(1, T0)
        self.assertEqual(AlreadyImported(),
                         self.restorer.restore(self.candidate(self.page(sync_id=own.sync_id)), self.character("Miku")))
        self.assertEqual([own.id], [s.id for s in self.all_sessions()])
        self.assertEqual(0, self.imported)

    def test_page_header_sync_id_decides_already_imported_not_the_listed_one(self):
        own = self.chats.start_session(1, T0)
        s = self.page(sync_id=own.sync_id)
        listed = BackupSessionSummary(s.page_id, "listed-other", s.title, s.character_name, s.message_count,
                                      s.updated_at_ms, s.started_at_ms)
        self.assertEqual(AlreadyImported(), self.restorer.restore(self.candidate(listed), self.character("Miku")))
        self.assertEqual(1, len(self.all_sessions()))

    def test_auto_links_the_unique_same_name_character(self):
        miku = self.character("Miku")
        self.character("Rin")
        r = self.restorer.restore(self.candidate(self.page(character=" Miku ")), None)
        self.assertEqual(miku, self.chats.get(r.session_id).character_id)

    def test_requires_a_character_when_none_or_many_match_and_imports_nothing(self):
        s = self.page()
        self.assertEqual(CharacterRequired(), self.restorer.restore(self.candidate(s), None))  # none
        a = self.character("Miku")
        self.character("Miku")
        self.assertEqual(CharacterRequired(), self.restorer.restore(self.candidate(s), None))  # two
        self.assertEqual(CharacterRequired(), self.restorer.restore(self.candidate(s), 9999))  # unknown id
        self.assertEqual([], self.all_sessions())
        self.assertEqual([], self.writer.reads)  # nothing was even read
        self.assertIsInstance(self.restorer.restore(self.candidate(s), a), Imported)

    def test_rejected_page_leaves_no_session_and_no_messages(self):
        miku = self.character("Miku")
        good = tr.encode(THREE)
        bad = {
            "unknown version": '```txt\n{"v":2,"sync":"x"}\n```\n' + good,
            "broken line": tr.header("x") + '\n```txt\n{"seq":0,"p":0\n```',
            "bad role": tr.header("x") + '\n```txt\n'
                        '{"seq":0,"p":0,"n":1,"role":"system","text":"t","emotion":null,"at":1,"llm":null}\n```',
            "no header": "just text",
            "too many": tr.header("x") + "\n" + tr.encode([line(i, "user", "m") for i in range(tr.Limits().max_messages + 1)]),
        }
        for name, body in bad.items():
            r = self.restorer.restore(self.candidate(self.page(body=body)), miku)
            self.assertIsInstance(r, Rejected, name)
            self.assertIsInstance(r.reason, tr.Reject, name)
        self.assertEqual([], self.all_sessions())
        self.assertEqual(0, self.count("messages"))
        self.assertEqual([], self.dao.page_owners())
        self.assertEqual(0, self.imported)

    def test_page_with_a_seq_gap_or_another_header_identity_is_rejected_and_stores_nothing(self):
        miku = self.character("Miku")
        gap = tr.header("src-1") + "\n" + tr.encode([line(0, "user", "a"), line(1, "assistant", "b"), line(5, "user", "c")])
        self.assertEqual(Rejected(tr.Reject.CORRUPT), self.restorer.restore(self.candidate(self.page(body=gap)), miku))
        # the listing says "listed", the page header says another conversation: that is not what the user picked
        other = self.page(sync_id="listed", page_id="b" * 32, body=tr.header("someone-else") + "\n" + tr.encode(THREE))
        self.assertEqual(Rejected(tr.Reject.CORRUPT), self.restorer.restore(self.candidate(other), miku))
        self.assertEqual([], self.all_sessions())
        self.assertEqual([], self.dao.page_owners())

    def test_of_a_conversation_that_appeared_meanwhile_is_already_imported_not_a_duplicate(self):
        miku = self.character("Miku")
        s = self.page()
        real_read = self.writer.read_page

        def racing_read(db, page_id):
            content = real_read(db, page_id)
            # the catch-up imports it between the listing / the read and the insert
            self.chats.import_synced("src-1", miku, "t", T0, [line(0, "user", "x")], s.page_id, DB)
            return content

        self.writer.read_page = racing_read
        self.assertEqual(AlreadyImported(), self.restorer.restore(RestoreCandidate(s, False, [miku]), miku))
        self.assertEqual(1, len(self.all_sessions()))
        self.assertEqual(0, self.imported)

    def test_same_seq_written_twice_restores_once_first_wins(self):
        body = tr.header("src-1") + "\n" + tr.encode([line(0, "user", "first"), line(1, "assistant", "r")]) + "\n" + \
            tr.encode([line(0, "user", "second")])
        r = self.restorer.restore(self.candidate(self.page(body=body)), self.character("Miku"))
        self.assertEqual(["first", "r"], [m.text for m in self.messages(r.session_id)])

    def test_image_messages_become_placeholder_text_only(self):
        r = self.restorer.restore(self.candidate(self.page(lines=[line(0, "user", "[写真2枚]"), line(1, "assistant", "かわいい")])),
                                  self.character("Miku"))
        m = self.messages(r.session_id)
        self.assertEqual("[写真2枚]", m[0].text)
        self.assertTrue(all(not x.attachments for x in m))
        self.assertEqual(0, self.count("attachments"))

    def test_never_touches_an_existing_local_session(self):
        miku = self.character("Miku")
        local = self.chats.start_session(miku, T0 - 100_000)
        self.chats.append(local.id, "user", "local", None, T0 - 99_000)
        snapshot = self.chats.get(local.id)
        self.restorer.restore(self.candidate(self.page()), miku)
        self.assertEqual(["local"], [m.text for m in self.messages(local.id)])
        self.assertEqual(snapshot, self.chats.get(local.id))

    def test_then_sync_writes_nothing_until_there_is_something_new_then_appends_to_the_same_page(self):
        miku = self.character("Miku")
        src = self.page()
        before = self.writer.pages[src.page_id]
        sid = self.restorer.restore(self.candidate(src), miku).session_id
        sync = BackupSync(self.writer, self.chats, self.dao, self.config, clock_ms=lambda: T0, character_name=lambda _c: "Miku")
        self.assertEqual(DONE, sync.sync_all())
        self.assertEqual([], self.writer.writes)  # no echo, no copy
        self.assertEqual(before, self.writer.pages[src.page_id])
        self.chats.append(sid, "assistant", "続き", None, T0 + 6_000)
        self.assertEqual(DONE, sync.sync_all())
        self.assertEqual(["append"], [w[0] for w in self.writer.writes])
        _db, page_id, markdown, count, _at = self.writer.writes[0][1]
        self.assertEqual(src.page_id, page_id)
        self.assertEqual(4, count)
        d = tr.decode(before + "\n" + markdown)
        self.assertEqual("src-1", d.sync_id)
        self.assertEqual(["こんにちは", "やあ", "元気?", "続き"], [l.text for l in d.lines])  # the chain continues

    def test_restored_session_can_be_resumed_and_continued(self):
        sid = self.restorer.restore(self.candidate(self.page()), self.character("Miku")).session_id
        self.assertIsNotNone(self.chats.resume(sid, T0 + 5_000))
        self.chats.append(sid, "assistant", "続き", None, T0 + 6_000)
        self.assertEqual([0, 1, 2, 3], [m.seq for m in self.messages(sid)])

    def test_writer_failure_is_failed_nothing_is_stored_and_no_notion_text_is_logged(self):
        miku = self.character("Miku")
        s = BackupSessionSummary("c" * 32, "gone", "t", "Miku", 1, T0, 0)
        for err in (BackupError(TRANSIENT, "Notionとの通信に失敗しました"), RuntimeError(SECRET)):
            self.writer.read_error = err
            buf = io.StringIO()
            with redirect_stderr(buf):
                self.assertEqual(Failed(), self.restorer.restore(self.candidate(s), miku))
            self.assertNotIn(SECRET, buf.getvalue())
        self.assertEqual([], self.all_sessions())

    def test_without_backup_database_is_failed_and_list_raises_permanent(self):
        self.database_id = None
        self.assertEqual(Failed(), self.restorer.restore(self.candidate(self.page()), self.character("Miku")))
        with self.assertRaises(BackupError) as cm:
            self.restorer.list(None)
        self.assertEqual(PERMANENT, cm.exception.kind)

    def test_import_waits_for_the_sync_lock(self):
        miku = self.character("Miku")
        s = self.page()
        out = {}
        self.lock.acquire()
        try:
            t = threading.Thread(target=lambda: out.setdefault("r", self.restorer.restore(self.candidate(s), miku)))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())  # a pull / sync pass holds the lock: the import waits for it
            self.assertEqual([], self.all_sessions())
        finally:
            self.lock.release()
        t.join(5)
        self.assertIsInstance(out["r"], Imported)


class ListCandidates(RestorerBase):
    def test_marks_already_imported_lists_same_name_characters_and_keeps_the_cursor(self):
        miku = self.character("Miku")
        self.character("Miku")
        rin = self.character("Rin")
        own = self.chats.start_session(rin, T0)
        self.restorer.restore(self.candidate(self.page(sync_id="was-restored", page_id="d" * 32)), miku)
        fresh = BackupSessionSummary("e" * 32, "fresh", "t", "Miku", 3, T0, 0)
        mine = BackupSessionSummary("f" * 32, own.sync_id, "t", " Rin ", 3, T0, 0)
        restored = BackupSessionSummary("d" * 32, "was-restored", "t", "Miku", 3, T0, 0)
        self.writer.listing = lambda cursor: BackupListPage([fresh, mine, restored], "next-1" if cursor is None else None)
        items, nxt = self.restorer.list(None)
        self.assertEqual("next-1", nxt)
        self.assertEqual([False, True, True], [c.already_imported for c in items])
        self.assertEqual(2, len(items[0].matching_character_ids))
        self.assertEqual([rin], items[1].matching_character_ids)
        self.assertEqual(fresh, items[0].summary)
        self.assertIsNone(self.restorer.list("next-1")[1])


# ---- AppContainer wiring ----------------------------------------------------------------------------------------------


class FakeTimer:
    def __init__(self, seconds, fn):
        self.seconds, self.fn, self.cancelled = seconds, fn, False

    def cancel(self):
        self.cancelled = True


class InstantLlm:
    capabilities = Capabilities(True, True)

    def stream(self, req, cancel=None):
        return iter([TextDelta("[emotion:joy]ok"), Done()])


class WiringBase(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.timers = []
        self.cycles = []

        def timer(seconds, fn):
            t = FakeTimer(seconds, fn)
            self.timers.append(t)
            return t

        def runner(fn):
            self.cycles.append(fn)  # recorded, never run on its own: the test decides

        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True,
                              backup_timer_factory=timer, backup_runner=runner)
        self.c.character_assets.sweep_orphans = lambda: 0  # start()'s housekeeping is not under test (and logs)
        self.c.background_manager.sweep_orphans = lambda: 0
        self.hub = FakeHub()
        self.c._create_access = lambda sid: NotionAccess(self.hub, sid, self.c._database_id, self.c.chats, self.c.info_store)

    def tearDown(self):
        self.c.backup_poller.stop()
        self.c.backup_sync.wait_idle(5)
        time.sleep(0.05)  # start()'s housekeeping thread
        self.c.db.close()
        self.tmp.cleanup()

    def attach_stub_controller(self):
        class Signal:
            def connect(self, _fn):
                pass

        class Stub:
            turn_completed = Signal()

            def busy_session_ids(self):
                return set()

        self.c.attach_chat_controller(Stub())

    def connect_notion(self):
        self.c.mcp_servers.save(McpServer("notion", "Notion", "https://mcp.notion.com/mcp", NONE), None)

    def wait(self, cond):
        for _ in range(500):
            if cond():
                return
            time.sleep(0.01)
        self.fail("timed out")


class WriterWiring(WiringBase):
    def test_no_notion_connection_means_no_writer_and_everything_is_a_no_op(self):
        self.c.settings.set_backup_enabled(True)
        self.c.settings.set_backup_database_id(DB)
        self.assertIsNone(self.c.current_backup_writer())
        self.assertFalse(self.c.backup_config.enabled())  # Android: backup is on only with a Notion server
        sid = self.c.chats.start_session(self.c.characters.save(Character(0, "ミク")), T0).id
        self.c.chats.append(sid, "user", "hi", None, T0)
        self.assertEqual(DONE, self.c.backup_sync.sync_all())
        self.assertEqual(Failed(), self.c.backup_restorer.restore(
            RestoreCandidate(BackupSessionSummary("a" * 32, "x", "t", "ミク", 1, T0, 0), False, []), None))
        with self.assertRaises(BackupError) as cm:  # the delegating writer: TRANSIENT, as Android's
            self.c._backup_writer_proxy.list_sessions(DB, None)
        self.assertEqual(TRANSIENT, cm.exception.kind)

    def test_writer_is_built_from_the_raw_hub_and_rebuilt_when_notion_or_the_databases_change(self):
        self.connect_notion()
        w1 = self.c.current_backup_writer()
        self.assertIsNotNone(w1)
        self.assertIs(self.hub, w1._raw)
        self.assertIs(w1, self.c.current_backup_writer())
        self.assertIs(w1, self.c.backup_writer())
        self.c.on_notion_auth_changed()
        w2 = self.c.current_backup_writer()
        self.assertIsNot(w1, w2)
        self.c.settings.set_backup_database_id(DB)
        w3 = self.c.current_backup_writer()
        self.assertIsNot(w2, w3)
        self.c.settings.set_notion_database_id(HUB_MEM_DB)
        w4 = self.c.current_backup_writer()
        self.assertIsNot(w3, w4)
        self.c.delete_mcp_server("notion")
        self.assertIsNone(self.c.current_backup_writer())

    def test_backup_and_memory_isolation_info_providers_are_quiet(self):
        self.connect_notion()
        w = self.c.current_backup_writer()
        self.assertTrue(w._info._quiet)
        self.assertTrue(w._memory_info._quiet)
        # behaviourally: a Notion error text reaches neither the log nor the exception
        self.c.settings.set_backup_database_id(HUB_DB)
        self.c.settings.set_notion_database_id(HUB_MEM_DB)
        for failing in (HUB_DB, HUB_MEM_DB):
            self.c.on_notion_auth_changed()
            self.hub.override = lambda bare, args, f=failing: ToolResult(SECRET, True) \
                if bare == "notion-fetch" and ids.normalize(args["id"]) == f else None
            buf = io.StringIO()
            with redirect_stderr(buf):
                with self.assertRaises(BackupError) as cm:
                    self.c.current_backup_writer().create_session_page(HUB_DB, "t", "c", "", T0, tr.header("s"))
            self.assertNotIn(SECRET, buf.getvalue())
            self.assertNotIn(SECRET, str(cm.exception))

    def test_backup_database_equal_to_the_memory_database_writes_nothing(self):
        self.connect_notion()
        fake = FakeBackupWriter()
        real = self.c.current_backup_writer
        self.c.current_backup_writer = lambda: fake
        self.c.settings.set_backup_enabled(True)
        self.c.settings.set_backup_pull_enabled(False)
        self.c.settings.set_notion_database_id(DB)
        self.c.settings.set_backup_database_id(DB.upper())
        sid = self.c.chats.start_session(self.c.characters.save(Character(0, "ミク")), T0).id
        self.c.chats.append(sid, "user", "hi", None, T0)
        self.assertIsNone(self.c.backup_config.databaseId())
        self.assertEqual(DONE, self.c.backup_sync.sync_all())
        self.assertEqual([], fake.writes)
        # and the writer itself refuses too (defense in depth)
        self.c.current_backup_writer = real
        with self.assertRaises(BackupError) as cm:
            self.c.current_backup_writer().create_session_page(DB, "t", "c", "", T0, tr.header("s"))
        self.assertEqual(PERMANENT, cm.exception.kind)
        self.assertEqual([], [n for n, _a in self.hub.calls])  # refused before any Notion call

    def test_sync_passes_the_character_name(self):
        self.connect_notion()
        fake = FakeBackupWriter()
        self.c.current_backup_writer = lambda: fake
        self.c.settings.set_backup_enabled(True)
        self.c.settings.set_backup_pull_enabled(False)
        self.c.settings.set_backup_database_id(DB)
        sid = self.c.chats.start_session(self.c.characters.save(Character(0, "ミク")), T0).id
        self.c.chats.append(sid, "user", "hi", None, T0)
        self.assertEqual(DONE, self.c.backup_sync.sync_all())
        kind, args = fake.writes[0]
        self.assertEqual("create", kind)
        self.assertEqual("ミク", args[2])  # (db, title, character_name, llm, started_at, header)
        self.assertTrue(args[1].startswith("ミク "))
        self.assertEqual(0, self.c.pending.count_pending())  # the memory queue is untouched

    def test_restorer_uses_the_container_lock_and_requests_a_sync_after_an_import(self):
        self.connect_notion()
        fake = FakeBackupWriter()
        self.c.current_backup_writer = lambda: fake
        self.c.settings.set_backup_database_id(DB)
        cid = self.c.characters.save(Character(0, "ミク"))
        fake.pages["a" * 32] = tr.header("src-1") + "\n" + tr.encode(THREE)
        calls = []
        self.c.backup_sync.request_sync = lambda: calls.append(1)
        s = BackupSessionSummary("a" * 32, "src-1", "t", "ミク", 3, T0, 0)
        items, _ = self.c.backup_restorer.list(None)  # the fake lists nothing
        self.assertEqual([], items)
        self.assertIs(self.c.backup_sync.lock, self.c.backup_restorer._lock)
        r = self.c.backup_restorer.restore(RestoreCandidate(s, False, [cid]), None)
        self.assertIsInstance(r, Imported)
        self.assertEqual("src-1", self.c.chats.get(r.session_id).sync_id)
        self.assertEqual([1], calls)


class PollerWiring(WiringBase):
    def test_poller_follows_backup_enabled_only_after_start_and_runs_sync_all(self):
        self.c.settings.set_backup_enabled(True)
        self.assertEqual([], self.cycles)  # nothing before start()
        self.assertEqual([], self.timers)
        self.c.backup_sync.request_sync = lambda: None
        self.c.start()
        self.assertEqual([], self.cycles)  # not before the chat controller is attached
        self.attach_stub_controller()
        self.assertEqual(1, len(self.cycles))  # enabled: one cycle at once
        self.cycles.pop()()
        self.assertEqual(1, len(self.timers))  # the next one is armed after it ended
        self.c.settings.set_backup_enabled(False)
        self.assertTrue(self.timers[-1].cancelled)
        self.assertFalse(self.c.backup_poller._enabled)

    def test_pull_off_still_polls_so_retries_are_re_run(self):
        self.c.backup_sync.request_sync = lambda: None
        self.c.start()
        self.attach_stub_controller()
        self.assertEqual([], self.cycles)  # backup off
        self.c.settings.set_backup_pull_enabled(False)
        self.c.settings.set_backup_enabled(True)
        self.assertTrue(self.c.backup_poller._enabled)
        self.assertEqual(1, len(self.cycles))

    def test_the_cycle_is_sync_all(self):
        calls = []
        self.c.backup_sync.sync_all = lambda: calls.append(1) or RETRY
        self.c.settings.set_backup_enabled(True)
        self.c.backup_sync.request_sync = lambda: None
        self.c.start()
        self.attach_stub_controller()
        self.cycles.pop()()
        self.assertEqual([1], calls)

    def test_start_requests_one_sync_only_after_the_controller_is_attached(self):
        calls = []
        self.c.settings.set_backup_enabled(True)
        self.c.backup_sync.request_sync = lambda: calls.append(1)
        self.c.start()
        self.assertEqual([], calls)
        self.assertEqual([], self.cycles)
        self.assertEqual([], self.timers)
        self.attach_stub_controller()
        self.assertEqual([1], calls)
        self.assertEqual(1, len(self.cycles))
        self.attach_stub_controller()  # a second attach never starts it again
        self.assertEqual([1], calls)
        self.assertEqual(1, len(self.cycles))

    def test_attach_before_start_also_starts_exactly_once(self):
        calls = []
        self.c.backup_sync.request_sync = lambda: calls.append(1)
        self.attach_stub_controller()
        self.assertEqual([], calls)
        self.c.start()
        self.assertEqual([1], calls)

    def test_turning_pull_on_requests_one_sync(self):
        self.c.backup_sync.request_sync = lambda: None
        self.c.start()
        self.attach_stub_controller()
        calls = []
        self.c.backup_sync.request_sync = lambda: calls.append(1)
        self.c.settings.set_backup_pull_enabled(False)
        self.assertEqual([], calls)
        self.c.settings.set_backup_pull_enabled(True)
        self.assertEqual([1], calls)

    def test_last_checked_time_is_persisted_after_a_successful_catch_up(self):
        self.assertIsNone(self.c.settings.backup_last_checked_at())
        self.c.backup_catchup._writer = FakeBackupWriter()
        self.c.backup_catchup._clock = lambda: 4242
        self.c.backup_catchup.run(HUB_DB)
        self.assertEqual(4242, self.c.settings.backup_last_checked_at())


class ControllerWiring(WiringBase):
    def setUp(self):
        super().setUp()
        cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {}))
        self.c.settings.set_selected_character_id(cid)
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.c.registry.client = lambda p: InstantLlm()
        self.requests = []
        self.recorded = threading.Event()

    def controller(self):
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 0
        self.c.attach_chat_controller(ctl)
        return ctl

    def test_busy_session_ids_are_late_bound_to_the_controller(self):
        self.assertEqual(set(), self.c.backup_catchup._busy())
        ctl = self.controller()
        ctl._mark_busy(42)
        self.assertEqual({42}, self.c.backup_catchup._busy())

    def test_turn_completed_requests_one_sync_and_memory_recording_still_runs(self):
        self.c.backup_sync.request_sync = lambda: self.requests.append(1)
        self.c.recorder.on_turn_complete = lambda *a: self.recorded.set()
        ctl = self.controller()
        ctl.send("hi")
        self.wait(lambda: self.requests and self.recorded.is_set())
        time.sleep(0.05)
        self.assertEqual([1], self.requests)

    def test_a_failing_backup_never_blocks_memory_recording(self):
        def boom():
            raise RuntimeError(SECRET)
        self.c.backup_sync.request_sync = boom
        self.c.recorder.on_turn_complete = lambda *a: self.recorded.set()
        ctl = self.controller()
        buf = io.StringIO()
        with redirect_stderr(buf):
            ctl.send("hi")
            self.assertTrue(self.recorded.wait(5))
            self.wait(lambda: not ctl.busy_session_ids())
        self.assertNotIn(SECRET, buf.getvalue())

    def test_a_stuck_memory_recorder_never_blocks_the_backup(self):
        gate = threading.Event()
        self.c.backup_sync.request_sync = lambda: self.requests.append(1)
        self.c.recorder.on_turn_complete = lambda *a: gate.wait(5)
        ctl = self.controller()
        try:
            ctl.send("hi")
            self.wait(lambda: self.requests)
        finally:
            gate.set()


if __name__ == "__main__":
    unittest.main()
