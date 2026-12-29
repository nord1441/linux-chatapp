import tempfile
import time
import unittest

from characterchat import util
from characterchat.character import Character
from characterchat.chat import controller as ctlmod
from characterchat.chat.controller import ChatController
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, TextDelta


class Llm:
    capabilities = Capabilities(True, True)

    def __init__(self):
        self.requests = []

    def stream(self, req, cancel=None):
        self.requests.append(req)
        return iter([TextDelta("[emotion:joy]ok"), Done()])


class DelayedReplyTest(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {}))
        self.c.settings.set_selected_character_id(cid)
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.llm = Llm()
        self.c.registry.client = lambda p: self.llm

    def tearDown(self):
        self.tmp.cleanup()

    def wait(self, cond):
        for _ in range(300):
            if cond():
                return
            time.sleep(0.01)
        self.fail("timed out")

    def test_off_by_default_answers_right_away(self):
        ctl = ChatController(self.c)
        ctl.send("a")
        self.wait(lambda: not ctl.state.busy)
        self.assertFalse(ctl.state.waiting)
        self.assertEqual(len(self.llm.requests), 1)

    def test_waits_then_answers_everything_sent_meanwhile_together(self):
        self.c.settings.set_delayed_reply_enabled(True)
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 0.3
        self.assertTrue(ctl.send("one"))
        self.assertTrue(ctl.state.waiting and ctl.state.busy and not ctl.state.online)
        self.assertEqual(self.llm.requests, [])
        self.assertTrue(ctl.send("two"))  # allowed while away
        self.assertEqual(len(self.c.settings.pending_replies()), 1)
        self.wait(lambda: ctl.state.typing or (not ctl.state.busy and self.llm.requests))
        self.wait(lambda: not ctl.state.busy)
        self.assertEqual(len(self.llm.requests), 1)  # one turn for both messages
        self.assertTrue(self.llm.requests[0].messages[-1].text.endswith("]\none\ntwo"))
        self.assertEqual([m.text for m in ctl.state.messages], ["one", "two", "ok"])
        self.assertTrue(ctl.state.online and not ctl.state.waiting and not ctl.state.typing)
        self.assertEqual(self.c.settings.pending_replies(), [])

    def test_the_wait_goes_on_when_the_conversation_is_left(self):
        self.c.settings.set_delayed_reply_enabled(True)
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 0.2
        ctl.send("hello")
        sid = ctl.state.session_id
        ctl.new_conversation()
        self.assertFalse(ctl.state.waiting or ctl.state.busy)
        self.wait(lambda: [m.role for m in self.c.chats.messages(sid)] == ["user", "assistant"])
        self.assertEqual(ctl.state.messages, ())  # the screen was not touched

    def test_restart_keeps_the_remaining_wait(self):
        self.c.settings.set_delayed_reply_enabled(True)
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 60.0
        ctl.send("hi")
        self.assertEqual(len(self.c.settings.pending_replies()), 1)
        ctl._waiting.timer.cancel()  # the app is closed
        # on restart the deadline is already past: she answers right away
        self.c.settings.put_pending_reply(ctl.state.session_id, int(time.time() * 1000) - 5)
        ctl2 = ChatController(self.c)
        self.assertTrue(ctl2.state.busy)
        self.wait(lambda: not ctl2.state.busy)
        self.assertEqual([m.text for m in ctl2.state.messages], ["hi", "ok"])
        self.assertTrue(self.llm.requests[0].messages[-1].text.endswith("]\nhi"))

    def test_adjacent_user_messages_are_merged_in_history(self):
        ctl = ChatController(self.c)
        ctl.send("x")
        self.wait(lambda: not ctl.state.busy)
        sid = ctl.state.session_id
        self.c.chats.append(sid, "user", "p", None, ctlmod.now_ms())
        self.c.chats.append(sid, "user", "q", None, ctlmod.now_ms())
        h = self.c.chats.to_history(sid)
        self.assertEqual([getattr(m, "text", "") for m in h][-1], "p\nq")
        pending = self.c.chats.history_and_pending(sid)
        self.assertEqual(pending.texts, ["p", "q"])
        self.assertEqual(len(pending.history), 2)


class SettingsTest(unittest.TestCase):
    def test_transparency_and_delay_defaults_and_clamping(self):
        from characterchat.data.settings import SettingsStore
        s = SettingsStore()
        self.assertEqual(s.history_transparency(), 0.1)
        s.set_history_transparency(5)
        self.assertEqual(s.history_transparency(), 0.9)
        s.set_history_transparency(-1)
        self.assertEqual(s.history_transparency(), 0.0)
        self.assertFalse(s.delayed_reply_enabled())
        s.set_delayed_reply_enabled(True)
        self.assertTrue(s.delayed_reply_enabled())
        s.put_pending_reply(3, 100)
        s.put_pending_reply(3, 200)
        s.put_pending_reply(4, 300)
        self.assertEqual(s.pending_replies(), [(3, 200), (4, 300)])
        s.remove_pending_reply(3)
        self.assertEqual(s.pending_replies(), [(4, 300)])
        s.remove_pending_reply(None)
        self.assertEqual(s.pending_replies(), [])


if __name__ == "__main__":
    unittest.main()
