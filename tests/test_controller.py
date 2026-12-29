import os
import tempfile
import threading
import time
import unittest

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

from characterchat import util
from characterchat.avatar import emotion as emo
from characterchat.character import Character
from characterchat.chat.controller import ChatController, NO_LLM
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, LlmException, NETWORK, OTHER, TextDelta, User


class FakeLlm:
    capabilities = Capabilities(True, True)

    def __init__(self, reply=None, error=None):
        self.reply, self.error = reply, error

    def stream(self, req, cancel=None):
        if self.error:
            raise self.error
        return iter([TextDelta(self.reply), Done()])


class Port:
    def __init__(self):
        self.calls = []

    def set_morph(self, n, w, f):
        self.calls.append(("morph", n, w))

    def clear_morphs(self, f):
        self.calls.append(("clear",))

    def play_action(self, v, f):
        self.calls.append(("action", v))


class ControllerTest(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {"joy": emo.EmotionAction((emo.MorphSpec("笑い", 0.9),))}))
        self.c.settings.set_selected_character_id(cid)

    def tearDown(self):
        self.tmp.cleanup()

    def wait_idle(self, ctl):
        for _ in range(200):
            if not ctl.state.busy:
                return
            time.sleep(0.01)
        self.fail("turn did not finish")

    def test_turn_stores_and_drives_avatar(self):
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.c.registry.client = lambda p: FakeLlm("[emotion:joy]やあ！")
        ctl = ChatController(self.c)
        port = Port()
        ctl.attach_avatar(port, None)
        ctl.send("こんにちは")
        self.wait_idle(ctl)
        self.assertEqual([(m.role, m.text, m.emotion) for m in ctl.state.messages],
                         [("user", "こんにちは", None), ("assistant", "やあ！", "joy")])
        self.assertIn(("morph", "笑い", 0.9), port.calls)
        self.assertEqual(ctl.state.messages[1].llm_label, "OPENAI:m")

    def test_no_llm(self):
        ctl = ChatController(self.c)
        ctl.send("x")
        self.assertEqual(ctl.state.error.message, NO_LLM)

    def test_failure_then_retry(self):
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.c.registry.client = lambda p: FakeLlm(error=LlmException(NETWORK, "ネットワークエラー: x"))
        ctl = ChatController(self.c)
        ctl.send("q")
        self.wait_idle(ctl)
        self.assertTrue(ctl.state.error.can_retry)
        self.c.registry.client = lambda p: FakeLlm("ok")
        ctl.retry()
        self.wait_idle(ctl)
        self.assertIsNone(ctl.state.error)
        self.assertEqual([m.text for m in ctl.state.messages], ["q", "ok"])  # user text stored once

    def test_new_conversation_and_resume(self):
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.c.registry.client = lambda p: FakeLlm("a")
        ctl = ChatController(self.c)
        ctl.send("1")
        self.wait_idle(ctl)
        first = ctl.state.session_id
        ctl.new_conversation()
        self.assertIsNone(ctl.state.session_id)
        ctl.send("2")
        self.wait_idle(ctl)
        self.assertNotEqual(ctl.state.session_id, first)
        self.assertTrue(ctl.resume_session(first))
        self.assertEqual([m.text for m in ctl.state.messages], ["1", "a"])


class RecordingLlm:
    """Records every request; fails with `error` when any user message carries an image and `fail_on_images` is set."""

    def __init__(self, images=True, reply="ok", errors=()):
        self.capabilities = Capabilities(True, True, images)
        self.reply = reply
        self.errors = list(errors)
        self.requests = []

    def stream(self, req, cancel=None):
        self.requests.append(req)
        if self.errors:
            raise self.errors.pop(0)
        return iter([TextDelta(self.reply), Done()])

    def users(self, n=-1):
        return [m for m in self.requests[n].messages if isinstance(m, User)]


class PhotoTurnTest(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {}))
        self.c.settings.set_selected_character_id(cid)
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.llm = RecordingLlm()
        self.c.registry.client = lambda p: self.llm
        self.ctl = ChatController(self.c)

    def tearDown(self):
        self.tmp.cleanup()

    def image(self, name="p.png", w=40, h=20):
        path = os.path.join(self.tmp.name, name)
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, w, h)
        pb.fill(0x336699FF)
        pb.savev(path, "png", [], [])
        return path

    def add(self, *paths):
        done = threading.Event()
        res = []
        self.ctl.add_photos(paths, lambda *r: (res.append(r), done.set()))
        self.assertTrue(done.wait(5))
        return res[0]

    def idle(self):
        for _ in range(300):
            if not self.ctl.state.busy:
                return
            time.sleep(0.01)
        self.fail("turn did not finish")

    def test_photo_message_sends_images_and_stores_attachments(self):
        self.add(self.image())
        self.ctl.send("これ")
        self.idle()
        u = self.llm.users()[-1]
        self.assertEqual((u.text.split("\n", 1)[1], len(u.images), u.images[0].mime_type), ("これ", 1, "image/jpeg"))
        self.assertEqual(len(self.ctl.state.messages[0].attachments), 1)
        self.assertEqual(self.ctl.state.draft_photos, ())

    def test_photo_only_send_is_allowed(self):
        self.add(self.image())
        self.ctl.send("")
        self.idle()
        self.assertEqual(self.ctl.state.messages[0].text, "")
        self.assertEqual(len(self.llm.users()[-1].images), 1)

    def test_empty_text_and_no_photos_is_ignored(self):
        self.ctl.send("  ")
        self.assertEqual(self.llm.requests, [])
        self.assertEqual(self.ctl.state.messages, ())

    def test_add_photos_caps_at_four(self):
        r = self.add(*[self.image(f"{i}.png") for i in range(6)])
        self.assertEqual(r, (4, 0, True))
        self.assertEqual(len(self.ctl.state.draft_photos), 4)

    def test_unreadable_photo_reported(self):
        bad = os.path.join(self.tmp.name, "t.txt")
        open(bad, "w").write("x")
        self.assertEqual(self.add(bad, self.image()), (1, 1, False))

    def test_remove_photo_deletes_file(self):
        self.add(self.image())
        name = self.ctl.state.draft_photos[0].path
        self.ctl.remove_photo(0)
        self.assertEqual(self.ctl.state.draft_photos, ())
        self.assertNotIn(name, self.c.attachments.list())

    def test_unsupported_provider_blocks_photo_send(self):
        self.add(self.image())
        self.llm.capabilities = Capabilities(True, True, False)
        self.ctl.send("これ")
        self.assertEqual(self.llm.requests, [])
        self.assertEqual(self.ctl.state.error.message, "いまのモデル（OpenAI）は画像に対応していません")
        self.assertEqual(len(self.ctl.state.draft_photos), 1)
        self.assertFalse(self.ctl.state.busy)

    def test_old_photos_are_placeholders_in_history(self):
        for i in range(4):
            self.add(self.image(f"{i}.png"))
            self.ctl.send(f"q{i}")
            self.idle()
        self.add(self.image("5.png"))
        self.ctl.send("q4")
        self.idle()
        self.assertEqual([len(u.images) for u in self.llm.users()], [0, 0, 1, 1, 1])
        self.assertEqual(self.llm.users()[0].text, "[写真1枚] q0")

    def test_retry_keeps_same_photos(self):
        self.llm.errors = [LlmException(NETWORK, "ネットワークエラー: x")]
        self.add(self.image())
        self.ctl.send("これ")
        self.idle()
        self.assertTrue(self.ctl.state.error.can_retry)
        self.ctl.retry()
        self.idle()
        self.assertEqual(len(self.llm.users()[-1].images), 1)
        self.assertEqual([m.role for m in self.ctl.state.messages], ["user", "assistant"])

    def test_photo_request_400_offers_retry_without_photos(self):
        self.llm.errors = [LlmException(OTHER, "サーバーエラー (HTTP 400)")]
        self.add(self.image())
        self.ctl.send("これ")
        self.idle()
        e = self.ctl.state.error
        self.assertTrue(e.photo_hint)
        self.assertEqual(e.message, "いまのモデルは画像に対応していないかもしれません")
        self.ctl.retry_without_photos()
        self.idle()
        self.assertTrue(all(u.images == () for u in self.llm.users()))
        self.assertEqual(self.llm.users()[-1].text.split("\n", 1)[1], "[写真1枚] これ")
        self.assertEqual(len(self.ctl.state.messages[0].attachments), 1)
        self.assertEqual(self.ctl.state.messages[-1].role, "assistant")

    def test_text_only_400_has_no_photo_hint(self):
        self.llm.errors = [LlmException(OTHER, "サーバーエラー (HTTP 400)")]
        self.ctl.send("こんにちは")
        self.idle()
        self.assertFalse(self.ctl.state.error.photo_hint)

    def test_memory_receives_photo_placeholder(self):
        got = threading.Event()
        seen = []
        self.c.recorder.on_turn_complete = lambda *a: (seen.append(a), got.set())
        self.add(self.image())
        self.ctl.send("これ")
        self.idle()
        self.assertTrue(got.wait(5))
        self.assertEqual(seen[0][3], "[写真1枚] これ")

    # ---- edit and branch --------------------------------------------------------------------------------------

    def converse(self):
        self.add(self.image())
        self.ctl.send("u1")
        self.idle()
        self.ctl.send("u2")
        self.idle()
        return self.ctl.state.session_id, list(self.ctl.state.messages)

    def test_branch_edit_flow(self):
        sid, msgs = self.converse()
        u2 = msgs[2]
        self.assertEqual(self.ctl.begin_branch_edit(u2.id), "u2")
        self.assertEqual(self.ctl.state.branch_message_id, u2.id)
        self.ctl.send("直した")
        self.idle()
        self.assertNotEqual(self.ctl.state.session_id, sid)
        self.assertEqual([m.text for m in self.ctl.state.messages], ["u1", "ok", "直した", "ok"])
        self.assertEqual(len(self.ctl.state.messages[0].attachments), 1)
        self.assertEqual([m.text for m in self.c.chats.messages(sid)], ["u1", "ok", "u2", "ok"])
        self.assertIsNone(self.ctl.state.branch_message_id)
        self.assertEqual(self.c.chats.get(self.ctl.state.session_id).branched_from_session_id, sid)

    def test_begin_branch_edit_copies_original_photos_into_draft(self):
        sid, msgs = self.converse()
        self.assertEqual(self.ctl.begin_branch_edit(msgs[0].id), "u1")
        self.assertEqual(len(self.ctl.state.draft_photos), 1)
        self.assertNotEqual(self.ctl.state.draft_photos[0].path, msgs[0].attachments[0].path)

    def test_cancel_branch_edit_discards_draft_files(self):
        sid, msgs = self.converse()
        before = set(self.c.attachments.list())
        self.ctl.begin_branch_edit(msgs[0].id)
        self.assertEqual(len(self.c.attachments.list()), len(before) + 1)
        self.ctl.cancel_branch_edit()
        self.assertEqual(set(self.c.attachments.list()), before)
        self.assertEqual((self.ctl.state.draft_photos, self.ctl.state.branch_message_id), ((), None))

    def test_begin_branch_edit_refuses_assistant_unknown_and_busy(self):
        sid, msgs = self.converse()
        self.assertIsNone(self.ctl.begin_branch_edit(msgs[1].id))
        self.assertIsNone(self.ctl.begin_branch_edit(99999))
        self.ctl._set(busy=True)
        self.assertIsNone(self.ctl.begin_branch_edit(msgs[0].id))

    def test_new_conversation_drops_branch_edit(self):
        sid, msgs = self.converse()
        self.ctl.begin_branch_edit(msgs[0].id)
        self.ctl.new_conversation()
        self.assertIsNone(self.ctl.state.branch_message_id)
        self.assertEqual(self.ctl.state.draft_photos, ())

    # ---- review fixes -----------------------------------------------------------------------------------------

    def test_send_reports_whether_it_was_accepted(self):
        self.assertFalse(self.ctl.send("  "))
        self.assertTrue(self.ctl.send("こんにちは"))
        self.idle()
        self.ctl._set(llm=None)
        self.assertFalse(self.ctl.send("もう一度"))  # no LLM: the UI must keep the typed text

    def test_failed_branch_send_leaves_state_untouched(self):
        sid, msgs = self.converse()
        self.ctl.begin_branch_edit(msgs[2].id)
        photos = self.ctl.state.draft_photos
        real = self.c.chats.append

        def boom(*a, **k):
            raise RuntimeError("disk full")

        self.c.chats.append = boom
        try:
            self.assertFalse(self.ctl.send("直した"))
        finally:
            self.c.chats.append = real
        s = self.ctl.state
        self.assertEqual((s.session_id, s.branch_message_id, s.draft_photos), (sid, msgs[2].id, photos))
        self.assertEqual([x.id for x in self.c.chats.sessions()], [sid])  # the half-made branch is gone
        self.assertEqual([m.text for m in s.messages], ["u1", "ok", "u2", "ok"])

    def test_history_photos_alone_offer_retry_without_photos(self):
        self.add(self.image())
        self.ctl.send("これ")
        self.idle()
        self.llm.errors = [LlmException(OTHER, "サーバーエラー (HTTP 400)")]
        self.ctl.send("で、どう思う？")  # text only, but the last turns still carry a photo
        self.idle()
        self.assertTrue(self.ctl.state.error.photo_hint)
        self.ctl.retry_without_photos()
        self.idle()
        self.assertTrue(all(u.images == () for u in self.llm.users()))
        self.assertEqual(self.ctl.state.messages[-1].role, "assistant")


if __name__ == "__main__":
    unittest.main()
