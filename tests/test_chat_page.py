import os
import tempfile
import unittest

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, GdkPixbuf, Gtk  # noqa: E402

from characterchat import util  # noqa: E402
from characterchat.character import Character  # noqa: E402
from characterchat.chat.attachments import NewAttachment  # noqa: E402
from characterchat.chat.controller import ChatController  # noqa: E402
from characterchat.container import AppContainer  # noqa: E402
from characterchat.data.secrets import MemorySecretStore  # noqa: E402
from characterchat.ui.chat_page import ChatPage  # noqa: E402


class Window:
    def toast(self, text):
        pass

    def open_settings(self):
        pass


def descendants(w):
    c = w.get_first_child()
    while c is not None:
        yield c
        yield from descendants(c)
        c = c.get_next_sibling()


@unittest.skipUnless(Gtk.init_check(), "no GTK display")
class ChatPageTest(unittest.TestCase):
    def setUp(self):
        Adw.init()
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        cid = self.c.characters.save(Character(0, "ミク", None, "x", (), {}))
        self.c.settings.set_selected_character_id(cid)
        os.makedirs(self.c.attachments.root, exist_ok=True)
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 40, 20)
        pb.fill(0x336699FF)
        pb.savev(os.path.join(self.c.attachments.root, "a.jpg"), "jpeg", [], [])
        row = self.c.chats.start_session(cid, 1)
        self.c.chats.append(row.id, "user", "これ", None, 2, attachments=[NewAttachment("a.jpg", "image/jpeg", 40, 20)])
        self.ctl = ChatController(self.c)
        self.page = ChatPage(Window(), self.ctl, Gtk.Box())

    def tearDown(self):
        self.tmp.cleanup()

    def test_reading_mode_is_sticky_until_back_to_latest(self):
        self.page._set_reading(True)
        self.assertEqual(self.page._distance_from_bottom(), 0)  # already at the bottom
        self.page._on_scrolled(self.page.scroller.get_vadjustment())
        self.assertTrue(self.page.reading)
        self.page._scroll_to_bottom()  # what "back to latest" and sending call
        self.assertFalse(self.page.reading)

    def test_streaming_does_not_rebuild_photo_bubbles(self):
        calls = []
        real = self.page._picture
        self.page._picture = lambda *a, **k: (calls.append(a), real(*a, **k))[1]
        self.ctl._set(streaming_text="あ")  # first delta: the streaming bubble appears
        before = len(calls)
        for text in ("あい", "あいう", "あいうえ"):
            self.ctl._set(streaming_text=text)
        self.assertEqual(len(calls), before)
        labels = [w.get_label() for w in descendants(self.page.list_box) if isinstance(w, Gtk.Label)]
        self.assertIn("あいうえ", labels)

    def test_photo_opens_viewer_only_on_primary_button(self):
        pics = [w for w in descendants(self.page.list_box) if isinstance(w, Gtk.Picture)]
        self.assertEqual(len(pics), 1)
        gestures = [g for g in pics[0].observe_controllers() if isinstance(g, Gtk.GestureClick)]
        self.assertEqual([g.get_button() for g in gestures], [1])


if __name__ == "__main__":
    unittest.main()
