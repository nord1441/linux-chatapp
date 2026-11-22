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
from characterchat.memory.backup.writer import BackupSessionSummary  # noqa: E402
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

    def test_notion_page_refuses_the_backup_database(self):
        self.c.settings.set_backup_database_id(B)
        p = notion_page.NotionPage(self.win, self.c)
        p.db_entry.set_text(B)
        p._submit()
        self.assertIsNone(self.c.settings.notion_database_id())
        self.assertEqual(len(self.win.toasts), 1)
        p.db_entry.set_text(A)
        with mock.patch.object(p, "_run_ensure"):
            p._submit()
        self.assertEqual(self.c.settings.notion_database_id(), A)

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
