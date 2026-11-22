import dataclasses
import unittest

from characterchat.chat.repository import MessageRow
from characterchat.memory.backup import transcript
from characterchat.memory.backup.planner import Append, Diverge, Gap, Nothing, plan
from characterchat.memory.backup.transcript import Line


def local(*texts, start=0):
    return [MessageRow(id=100 + i, session_id=1, role="user" if (start + i) % 2 == 0 else "assistant", text=t,
                       emotion="joy", created_at=1000 + start + i, llm_label="P:long-label", seq=start + i)
            for i, t in enumerate(texts)]


def page(*texts, start=0):
    return [Line(start + i, "user" if (start + i) % 2 == 0 else "assistant", t, None, 1000 + start + i, None)
            for i, t in enumerate(texts)]


class PlannerTest(unittest.TestCase):
    def test_identical_or_shorter_page_is_nothing(self):
        self.assertEqual(Nothing(), plan(local("a", "b", "c"), page("a", "b", "c")))
        self.assertEqual(Nothing(), plan(local("a", "b", "c"), page("a", "b")))
        self.assertEqual(Nothing(), plan(local("a", "b", "c"), []))
        self.assertEqual(Nothing(), plan([], []))

    def test_longer_page_appends_only_missing_lines(self):
        p = page("a", "b", "c", "d", "e")
        self.assertEqual(Append(p[2:]), plan(local("a", "b"), p))
        self.assertEqual(Append(p), plan([], p))

    def test_any_differing_field_diverges_at_first_different_seq(self):
        p = page("a", "b", "c", "d")
        base = local("a", "b", "c", "d")

        def check(l, at, pg=p):
            self.assertEqual(Diverge(at, pg[at:]), plan(l, pg))

        check(local("a", "b", "X", "d"), 2)
        check([dataclasses.replace(m, role="user") if i == 1 else m for i, m in enumerate(base)], 1)
        check([dataclasses.replace(m, created_at=5) if i == 3 else m for i, m in enumerate(base)], 3)
        check(local("a", "X"), 1)
        check(local("a", "X", "c", "d", "e", "f"), 1)
        check(local("X", "b"), 0)

    def test_emotion_and_llm_label_not_compared(self):
        l = [dataclasses.replace(m, emotion="angry", llm_label=None) for m in local("a", "b")]
        self.assertEqual(Nothing(), plan(l, page("a", "b")))

    def test_overlong_local_text_compared_as_written(self):
        long = "a" * (transcript.Limits().max_message_chars + 500)
        written = transcript.fit_text(long)
        l = local(long)
        self.assertEqual(Nothing(), plan(l, page(written)))
        self.assertEqual(Diverge(0, page("a")), plan(l, page("a")))

    def test_non_contiguous_page_is_gap(self):
        missing = [Line(0, "user", "a", None, 1000, None), Line(1, "assistant", "b", None, 1001, None),
                   Line(3, "assistant", "d", None, 1003, None)]
        self.assertEqual(Gap(), plan(local("a"), missing))
        self.assertEqual(Gap(), plan(local("a"), page("b", "c", start=1)))
        self.assertEqual(Gap(), plan(local("zzz"), missing))

    def test_local_order_is_by_seq_not_list_position(self):
        l = local("a", "b", "c")
        shuffled = [l[2], l[0], l[1]]
        self.assertEqual(Nothing(), plan(shuffled, page("a", "b", "c")))
        self.assertEqual(Append(page("a", "b", "c", "d")[3:]), plan(shuffled, page("a", "b", "c", "d")))
        self.assertEqual(Diverge(2, page("a", "b", "Z")[2:]), plan(shuffled, page("a", "b", "Z")))


if __name__ == "__main__":
    unittest.main()
