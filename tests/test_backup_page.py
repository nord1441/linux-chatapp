import tempfile
import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from characterchat import util  # noqa: E402
from characterchat.character import Character  # noqa: E402
from characterchat.container import AppContainer  # noqa: E402
from characterchat.data.secrets import MemorySecretStore  # noqa: E402
from characterchat.memory.backup import restorer  # noqa: E402
from characterchat.memory.backup.writer import SAME_AS_MEMORY, BackupError, BackupSessionSummary  # noqa: E402
from characterchat.memory.tool_call import TRANSIENT  # noqa: E402
from characterchat.ui import backup_logic  # noqa: E402
from characterchat.ui import common
from characterchat.ui import backup_page, notion_page, restore_page  # noqa: E402

A, B = "a" * 32, "b" * 32


class Window:
    def __init__(self):
        self.toasts = []

    def toast(self, text):
        self.toasts.append(text)

    def open_restore(self):
        pass

    def open_backup_settings(self):
        pass


def inline(work, on_done=None, on_error=None):
    """run_async without the thread (GTK objects are touched only from the test's thread)."""
    try:
        r = work()
    except Exception as e:  # noqa: BLE001
        if on_error:
            on_error(e)
        return None
    if on_done:
        on_done(r)


class FakeWriter:
    def __init__(self, shares=False, error=None):
        self.shares, self.error = shares, error
        self.checked, self.ensured = [], []

    def shares_data_with_memory(self, db):
        self.checked.append(db)
        if self.error:
            raise self.error
        return self.shares

    def ensure_database_properties(self, db):
        self.ensured.append(db)


class FakeOverlap:
    def __init__(self, overlap=False, error=None):
        self.overlap, self.error, self.calls = overlap, error, []

    def shares_data_with_database(self, candidate, other):
        self.calls.append((candidate, other))
        if self.error:
            raise self.error
        return self.overlap


def texts(w):
    out = []
    c = w.get_first_child()
    while c is not None:
        if isinstance(c, Gtk.Label):
            out.append(c.get_label())
        out.extend(texts(c))
        c = c.get_next_sibling()
    return out


@unittest.skipUnless(Gtk.init_check(), "no GTK display")
class BackupPagesTest(unittest.TestCase):
    def setUp(self):
        Adw.init()
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        self.win = Window()
        for mod in (backup_page, restore_page, notion_page):
            p = mock.patch.object(mod, "run_async", inline)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.c.backup_poller.stop()
        self.tmp.cleanup()

    def test_backup_page_builds_and_refreshes(self):
        p = backup_page.BackupPage(self.win, self.c)
        p.refresh()
        self.c.settings.set_backup_database_id(B)
        self.c.settings.set_backup_enabled(True)
        p.refresh()

    def test_confirming_a_check_does_not_rebuild_the_page(self):
        """The poller stamps backup.lastCheckedAt every ~20 s; rebuilding then would wipe a half-typed URL."""
        p = backup_page.BackupPage(self.win, self.c)
        with mock.patch.object(p, "refresh") as refresh:
            self.c.settings.set_backup_last_checked_at(123)
            refresh.assert_not_called()
            self.c.settings.set_backup_enabled(True)
            refresh.assert_called()

    def test_invalid_input_shows_fixed_text_and_saves_nothing(self):
        p = backup_page.BackupPage(self.win, self.c)
        p.db_entry.set_text("not a database")
        p._submit()
        self.assertIsNone(self.c.settings.backup_database_id())

    def test_memory_database_is_refused_as_backup(self):
        self.c.settings.set_notion_database_id(A)
        p = backup_page.BackupPage(self.win, self.c)
        p.db_entry.set_text(A)
        p._submit()
        self.assertIsNone(self.c.settings.backup_database_id())

    def test_switch_without_database_does_not_enable(self):
        p = backup_page.BackupPage(self.win, self.c)
        p.switch.set_active(True)
        self.assertFalse(self.c.settings.backup_enabled())
        self.assertFalse(p.switch.get_active())

    def _fake(self, **kw):
        w = FakeWriter(**kw)
        self.c.current_backup_writer = lambda: w
        return w

    def test_shared_data_source_saves_nothing_and_shows_fixed_text(self):
        self.c.settings.set_backup_database_id(A)
        w = self._fake(shares=True)
        p = backup_page.BackupPage(self.win, self.c)
        p.db_entry.set_text(B)
        p._submit()
        self.assertEqual(self.c.settings.backup_database_id(), A)  # never even temporarily changed
        self.assertEqual(w.ensured, [])
        self.assertEqual(p.status, "SAME_AS_MEMORY")
        self.assertIn(backup_logic.DB_SAME_AS_MEMORY, texts(p.box))

    def test_transient_lookup_failure_saves_nothing(self):
        self._fake(error=BackupError(TRANSIENT, "Notion secret text"))
        p = backup_page.BackupPage(self.win, self.c)
        p.db_entry.set_text(B)
        p._submit()
        self.assertIsNone(self.c.settings.backup_database_id())
        self.assertEqual(p.status, "TRANSIENT")
        shown = texts(p.box)
        self.assertIn(backup_logic.db_status_text("TRANSIENT"), shown)
        self.assertFalse(any("secret" in t for t in shown))

    def test_checked_database_is_saved_then_ensured(self):
        w = self._fake()
        p = backup_page.BackupPage(self.win, self.c)
        p.db_entry.set_text(B)
        p._submit()
        self.assertEqual((self.c.settings.backup_database_id(), w.ensured, p.status, p.ready_for), (B, [B], "READY", B))

    def test_double_submit_runs_one_check(self):
        w = self._fake()
        jobs = []
        p = backup_page.BackupPage(self.win, self.c)
        with mock.patch.object(backup_page, "run_async", lambda work, done=None, err=None: jobs.append((work, done))):
            p.db_entry.set_text(B)
            p._submit()
            p._submit()  # Enter pressed again while checking
            self.assertEqual(len(jobs), 1)
            work, done = jobs[0]
            done(work())
        self.assertEqual((w.checked, w.ensured, p.status, self.c.settings.backup_database_id()), ([B], [B], "READY", B))

    def _confirm(self, answer, include_past):
        self._fake()
        self.c.settings.set_backup_database_id(B)
        p = backup_page.BackupPage(self.win, self.c)
        p.status, p.ready_for = "READY", B
        shown = []
        with mock.patch.object(Adw.AlertDialog, "present", lambda d, parent=None: shown.append(d)):
            p._confirm_enable()
        d = shown[0]
        self.assertEqual(d.get_extra_child().get_label(), "過去の会話もバックアップする")
        d.get_extra_child().set_active(include_past)
        self.c.settings.set_backup_not_before(123)
        d.emit("response", answer)

    def test_enable_with_past_conversations(self):
        self._confirm("ok", True)
        self.assertTrue(self.c.settings.backup_enabled())
        self.assertEqual(self.c.settings.backup_not_before(), 0)

    def test_enable_without_past_conversations(self):
        import time
        before = int(time.time() * 1000)
        self._confirm("ok", False)
        self.assertTrue(self.c.settings.backup_enabled())
        self.assertGreaterEqual(self.c.settings.backup_not_before(), before)

    def test_cancel_leaves_backup_off(self):
        self._confirm("cancel", True)
        self.assertFalse(self.c.settings.backup_enabled())
        self.assertEqual(self.c.settings.backup_not_before(), 123)

    def test_notion_page_refuses_the_backup_database(self):
        self.c.settings.set_backup_database_id(B)
        p = notion_page.NotionPage(self.win, self.c)
        p.db_entry.set_text(B)
        p._submit()
        self.assertIsNone(self.c.settings.notion_database_id())
        self.assertEqual(len(self.win.toasts), 1)
        self.use_writer(FakeOverlap(False))
        p.db_entry.set_text(A)
        with mock.patch.object(p, "_run_ensure"):
            p._submit()
        self.assertEqual(self.c.settings.notion_database_id(), A)

    def use_writer(self, w):
        self.c.current_backup_writer = lambda: w

    def memory_submit(self, writer, text=A):
        p = notion_page.NotionPage(self.win, self.c)
        self.use_writer(writer)
        p.db_entry.set_text(text)
        with mock.patch.object(p, "_run_ensure") as ensure:
            p._submit()
        return p, ensure

    def test_notion_page_refuses_a_database_overlapping_the_backup(self):
        self.c.settings.set_backup_database_id(B)
        w = FakeOverlap(True)
        _p, ensure = self.memory_submit(w)
        self.assertEqual([(A, B)], w.calls)
        self.assertIsNone(self.c.settings.notion_database_id())
        ensure.assert_not_called()
        self.assertEqual([backup_logic.DB_SAME_AS_BACKUP], self.win.toasts)

    def test_notion_page_saves_nothing_when_the_check_cannot_be_made(self):
        self.c.settings.set_backup_database_id(B)
        _p, ensure = self.memory_submit(FakeOverlap(error=BackupError(TRANSIENT, "x")))
        self.assertIsNone(self.c.settings.notion_database_id())
        ensure.assert_not_called()
        self.assertEqual([backup_logic.DB_CHECK_FAILED], self.win.toasts)
        self.win.toasts.clear()
        self.c.current_backup_writer = lambda: None  # Notion not connected
        p = notion_page.NotionPage(self.win, self.c)
        p.db_entry.set_text(A)
        p._submit()
        self.assertIsNone(self.c.settings.notion_database_id())
        self.assertEqual([backup_logic.DB_CHECK_FAILED], self.win.toasts)

    def test_notion_page_without_a_backup_database_needs_no_check(self):
        w = FakeOverlap(True)
        _p, ensure = self.memory_submit(w)
        self.assertEqual([], w.calls)
        self.assertEqual(A, self.c.settings.notion_database_id())
        ensure.assert_called_once()

    def test_notion_page_ignores_a_second_submit_while_checking(self):
        self.c.settings.set_backup_database_id(B)
        p = notion_page.NotionPage(self.win, self.c)
        w = FakeOverlap(False)
        self.use_writer(w)
        p.db_entry.set_text(A)
        p._submitting = True
        p._submit()
        self.assertEqual([], w.calls)

    def test_untrusted_titles_do_not_become_markup(self):
        evil = "<span size='99999'>a&b</span>"
        row = common.plain_row(Adw.ActionRow, evil, evil)
        self.assertFalse(row.get_use_markup())
        self.assertEqual(evil, row.get_title())
        self.assertEqual(evil, row.get_subtitle())
        cid = self.c.characters.save(Character(0, evil, None, "x", (), {}))
        s = BackupSessionSummary("p" * 32, "sid", evil, evil, 3, 1_700_000_000_000, 1)

        class Fake:
            def list(self, cursor):
                return [restorer.RestoreCandidate(s, False, [cid])], None

        self.c.backup_restorer = Fake()
        p = restore_page.RestorePage(self.win, self.c)
        found = []

        def walk(w):
            c = w.get_first_child()
            while c is not None:
                if isinstance(c, Adw.ActionRow):
                    found.append(c)
                walk(c)
                c = c.get_next_sibling()

        walk(p.box)
        self.assertTrue(found)
        self.assertTrue(all(not r.get_use_markup() for r in found))
        self.assertEqual(evil, found[0].get_title())

    def test_restore_page_lists_and_marks(self):
        cid = self.c.characters.save(Character(0, "ミク", None, "x", (), {}))
        s = BackupSessionSummary("p" * 32, "sid", "題", "ミク", 3, 1_700_000_000_000, 1)
        calls = []

        class Fake:
            def list(self, cursor):
                return [restorer.RestoreCandidate(s, False, [cid])], None

            def restore(self, cand, character_id):
                calls.append(character_id)
                return restorer.Imported(1)

        self.c.backup_restorer = Fake()
        p = restore_page.RestorePage(self.win, self.c)
        self.assertEqual(len(p.items), 1)
        p.select(p.items[0])
        self.assertEqual(calls, [None])
        self.assertTrue(p.items[0].already_imported)
        self.assertIn("取り込みました", texts(p.box))
        self.assertIn("取り込み済み", texts(p.box))


if __name__ == "__main__":
    unittest.main()
