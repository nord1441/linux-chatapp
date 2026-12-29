import tempfile
import unittest
from collections import namedtuple

from characterchat import util
from characterchat.avatar import emotion as emo
from characterchat.character import Character
from characterchat.chat.controller import ChatController
from characterchat.chat.repository import needs_new_session, now_ms
from characterchat.chat.session_groups import group_sessions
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

    def test_start_conversation_with_another_character_switches_to_it(self):
        other = self.c.characters.save(Character(0, "リン", None, "x", (), {}))
        row = self.c.chats.start_session(self.cid, now_ms())
        ctl = ChatController(self.c)
        ctl.start_conversation_with(other)
        self.assertEqual((ctl.state.character.id, ctl.state.session_id), (other, None))
        ctl.resume_session(row.id)
        ctl.start_conversation_with(self.cid)  # the current one: still a fresh conversation
        self.assertEqual((ctl.state.character.id, ctl.state.session_id), (self.cid, None))
        ctl.start_conversation_with(None)
        self.assertEqual(ctl.state.character.id, self.cid)


class GroupSessionsTest(unittest.TestCase):
    def test_grouped_by_character_in_order_of_latest_activity_with_deleted_ones_together(self):
        S = namedtuple("S", "id character_id")
        rows = [S(1, 7), S(2, 98), S(3, 5), S(4, 7), S(5, 99)]  # newest first
        groups = group_sessions(rows, {5: "リン", 7: "ミク", 8: "会話なし"})
        self.assertEqual([(k, n, [s.id for s in g]) for k, n, g in groups],
                         [(7, "ミク", [1, 4]), (None, None, [2, 5]), (5, "リン", [3])])


if __name__ == "__main__":
    unittest.main()
