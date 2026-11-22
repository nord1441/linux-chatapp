import tempfile
import threading
import time
import unittest

from characterchat import util
from characterchat.character import Character
from characterchat.chat.controller import ChatController
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, LlmException, NETWORK, TextDelta


class GatedLlm:
    """Blocks inside stream() until released, so a test can observe a turn mid-generation."""
    capabilities = Capabilities(True, True)

    def __init__(self, fail=False):
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.fail = fail

    def stream(self, req, cancel=None):
        self.entered.set()
        self.gate.wait(5)
        if self.fail:
            raise LlmException(NETWORK, "boom")
        return iter([TextDelta("[emotion:joy]ok"), Done()])


class BackupHooksTest(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {}))
        self.c.settings.set_selected_character_id(cid)
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.llm = GatedLlm()
        self.c.registry.client = lambda p: self.llm

    def tearDown(self):
        self.llm.gate.set()
        self.tmp.cleanup()

    def wait(self, cond):
        for _ in range(500):
            if cond():
                return
            time.sleep(0.01)
        self.fail("timed out")

    def test_busy_during_generation_and_released_after(self):
        ctl = ChatController(self.c)
        self.assertEqual(ctl.busy_session_ids(), set())
        ctl.send("hi")
        sid = ctl.state.session_id
        self.llm.entered.wait(5)
        self.assertEqual(ctl.busy_session_ids(), {sid})
        self.llm.gate.set()
        self.wait(lambda: not ctl.state.busy)
        self.wait(lambda: ctl.busy_session_ids() == set())

    def test_busy_before_the_user_message_is_stored(self):
        ctl = ChatController(self.c)
        seen = []
        real = self.c.chats.append

        def spy(*a, **k):
            seen.append(set(ctl.busy_session_ids()))
            return real(*a, **k)

        self.c.chats.append = spy
        ctl.send("hi")
        self.assertTrue(seen[0])  # the session was already busy at the first append

    def test_busy_while_waiting_for_a_delayed_reply(self):
        self.c.settings.set_delayed_reply_enabled(True)
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 0.3
        ctl.send("one")
        sid = ctl.state.session_id
        self.assertTrue(ctl.state.waiting)
        self.assertEqual(ctl.busy_session_ids(), {sid})
        ctl.send("two")
        self.assertEqual(ctl.busy_session_ids(), {sid})
        self.llm.gate.set()
        self.wait(lambda: not ctl.state.busy)
        self.wait(lambda: ctl.busy_session_ids() == set())

    def test_detached_turn_stays_busy_until_it_finishes(self):
        ctl = ChatController(self.c)
        ctl.send("hi")
        sid = ctl.state.session_id
        self.llm.entered.wait(5)
        ctl.new_conversation()
        self.assertEqual(ctl.busy_session_ids(), {sid})
        self.llm.gate.set()
        self.wait(lambda: ctl.busy_session_ids() == set())

    def test_detached_wait_stays_busy(self):
        self.c.settings.set_delayed_reply_enabled(True)
        ctl = ChatController(self.c)
        ctl.reply_delay = lambda: 0.3
        ctl.send("hi")
        sid = ctl.state.session_id
        ctl.new_conversation()
        self.assertEqual(ctl.busy_session_ids(), {sid})
        self.llm.gate.set()
        self.wait(lambda: ctl.busy_session_ids() == set())
        self.assertEqual([m.role for m in self.c.chats.messages(sid)], ["user", "assistant"])

    def test_turn_completed_emitted_once_after_the_reply_is_saved(self):
        ctl = ChatController(self.c)
        got = []
        ctl.turn_completed.connect(
            lambda sid: got.append((sid, [m.role for m in self.c.chats.messages(sid)], ctl.busy_session_ids())))
        ctl.send("hi")
        sid = ctl.state.session_id
        self.llm.gate.set()
        self.wait(lambda: len(got) == 1)
        time.sleep(0.1)
        self.assertEqual(got, [(sid, ["user", "assistant"], set())])

    def test_failed_turn_does_not_emit_and_is_released(self):
        self.llm.fail = True
        ctl = ChatController(self.c)
        got = []
        ctl.turn_completed.connect(got.append)
        ctl.send("hi")
        self.llm.gate.set()
        self.wait(lambda: ctl.state.error is not None)
        self.wait(lambda: ctl.busy_session_ids() == set())
        self.assertEqual(got, [])

    def test_failed_send_up_front_is_not_left_busy(self):
        ctl = ChatController(self.c)

        def boom(*a, **k):
            raise RuntimeError("disk full")

        self.c.chats.append = boom
        self.assertFalse(ctl.send("hi"))
        self.assertEqual(ctl.busy_session_ids(), set())


if __name__ == "__main__":
    unittest.main()
