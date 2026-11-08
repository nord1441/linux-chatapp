import tempfile
import unittest

from characterchat import util
from characterchat.avatar import emotion as emo
from characterchat.character import Character
from characterchat.chat.controller import ChatController
from characterchat.chat.repository import needs_new_session, now_ms
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.types import Capabilities, Done, TextDelta

HOUR_MS = 3600 * 1000


class FakeLlm:
    capabilities = Capabilities(True, True)

    def stream(self, req, cancel=None):
        return iter([TextDelta("ok"), Done()])


class NeedsNewSessionTest(unittest.TestCase):
    def test_no_gap_by_default(self):
        self.assertFalse(needs_new_session(0, 10 ** 12))

    def test_missing_activity_needs_session(self):
        self.assertTrue(needs_new_session(None, 1))

    def test_explicit_gap_still_splits(self):
        self.assertTrue(needs_new_session(0, 30 * 60 * 1000 + 1, gap_seconds=30 * 60))
        self.assertFalse(needs_new_session(0, 30 * 60 * 1000, gap_seconds=30 * 60))


class SessionContinuityTest(unittest.TestCase):
    def setUp(self):
        util.set_main_dispatcher(None)
        self.tmp = tempfile.TemporaryDirectory()
        self.c = AppContainer(MemorySecretStore(), data_root=self.tmp.name, in_memory=True)
        self.cid = self.c.characters.save(Character(0, "ミク", None, "元気", (), {}))
        self.c.settings.set_selected_character_id(self.cid)
        self.c.settings.set_llm_selection("OPENAI", "m")
        self.c.registry.client = lambda p: FakeLlm()

    def tearDown(self):
        self.tmp.cleanup()

    def test_session_survives_two_hours_idle(self):
        old = now_ms() - 2 * HOUR_MS
        row = self.c.chats.start_session(self.cid, old)
        self.c.chats.append(row.id, "user", "hi", None, old)
        ctl = ChatController(self.c)
        self.assertEqual(ctl.state.session_id, row.id)
        ctl.send("again")
        for _ in range(200):
            if not ctl.state.busy:
                break
            import time
            time.sleep(0.01)
        self.assertEqual(ctl.state.session_id, row.id)


if __name__ == "__main__":
    unittest.main()
