import tempfile
import threading
import time
import unittest

from characterchat import util
from characterchat.avatar import emotion as emo
from characterchat.character import Character
from characterchat.chat.controller import ChatController, NO_LLM
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, LlmException, NETWORK, TextDelta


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


if __name__ == "__main__":
    unittest.main()
